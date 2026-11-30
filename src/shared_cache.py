"""Shared cache + rate-limit backend for multi-instance scale.

- REDIS_URL set   -> Redis, shared across gunicorn workers AND instances.
- REDIS_URL unset -> process-local fallback (today's single-instance
  behavior, zero new infrastructure).

Never raises and never blocks requests: Redis errors trip a short
fail-fast breaker and calls degrade to local-only. All values are plain
strings; callers own (de)serialization.

API:
  shared_available() -> bool   (Redis configured AND recently healthy)
  shared_get(key) -> Optional[str]
  shared_set(key, value, ttl_sec) -> None
  shared_delete(key) -> None
  shared_incr(key, window_sec) -> int   (fixed-window counter for rates)
  ping() -> dict                       (booleans/strings only, for /healthz)
"""
import logging
import os
import threading
import time

log = logging.getLogger(__name__)

_client = None
_client_ok = False
_last_fail: float = 0.0
_COOLDOWN_SEC = 30.0
_FAIL_MSG = ""

# Process-local fallback stores (used when Redis is off or tripped).
_local_kv: dict = {}
_local_kv_lock = threading.Lock()
_local_ctr: dict = {}
_local_ctr_lock = threading.Lock()
_client_lock = threading.Lock()


def get_url() -> str:
    return (os.environ.get("REDIS_URL") or "").strip().strip('"').strip("'")


def configured() -> bool:
    return bool(get_url())


def reset_for_tests() -> None:
    """Drop cached client + local stores (tests)."""
    global _client, _client_ok, _last_fail, _FAIL_MSG
    try:
        if _client is not None:
            _client.close()
    except Exception:
        pass
    with _client_lock:
        _client = None
        _client_ok = False
        _last_fail = 0.0
        _FAIL_MSG = ""
    with _local_kv_lock:
        _local_kv.clear()
    with _local_ctr_lock:
        _local_ctr.clear()


def _breaker_tripped() -> bool:
    return bool(_last_fail and (time.time() - _last_fail) < _COOLDOWN_SEC)


def _note_fail(msg: str = "") -> None:
    global _last_fail, _FAIL_MSG, _client, _client_ok
    _last_fail = time.time()
    _FAIL_MSG = str(msg or "")[:120]
    _client_ok = False


def _client_or_none():
    """Live Redis client, or None (unconfigured/tripped/unreachable)."""
    global _client, _client_ok
    url = get_url()
    if not url or _breaker_tripped():
        return None
    with _client_lock:
        if _client is not None and _client_ok:
            return _client
        try:
            import redis as _redis
        except ImportError:
            _note_fail("redis package not installed")
            return None
        try:
            _client = _redis.Redis.from_url(
                url, socket_connect_timeout=2, socket_timeout=2,
                health_check_interval=30, decode_responses=True)
            _client.ping()
            _client_ok = True
            _last_fail = 0.0
            return _client
        except Exception as e:
            try:
                if _client is not None:
                    _client.close()
            except Exception:
                pass
            _client = None
            _note_fail(str(e))
            log.warning("[shared] redis unreachable, local fallback: %s",
                        str(e)[:120])
            return None


def shared_available() -> bool:
    return _client_or_none() is not None


def shared_get(key: str):
    c = _client_or_none()
    if c is not None:
        try:
            return c.get(key)
        except Exception as e:
            _note_fail(str(e))
    with _local_kv_lock:
        hit = _local_kv.get(key)
        if not hit:
            return None
        val, exp = hit
        if exp < time.time():
            _local_kv.pop(key, None)
            return None
        return val


def shared_set(key: str, value: str, ttl_sec: int) -> None:
    c = _client_or_none()
    if c is not None:
        try:
            c.set(key, value, ex=max(1, int(ttl_sec or 60)))
            return
        except Exception as e:
            _note_fail(str(e))
    with _local_kv_lock:
        _local_kv[key] = (value, time.time() + max(1, int(ttl_sec or 60)))
        if len(_local_kv) > 2000:
            oldest = sorted(_local_kv, key=lambda k: _local_kv[k][1])[:500]
            for k in oldest:
                _local_kv.pop(k, None)


def shared_delete(key: str) -> None:
    c = _client_or_none()
    if c is not None:
        try:
            c.delete(key)
        except Exception as e:
            _note_fail(str(e))
    with _local_kv_lock:
        _local_kv.pop(key, None)


def shared_incr(key: str, window_sec: int) -> int:
    """Fixed-window counter. Returns post-increment count.

    The TTL is set only when the counter is created. Re-setting it on every
    call means a client that keeps hammering a rate-limited endpoint pushes
    the expiry forward forever and locks itself out permanently.
    """
    window = max(1, int(window_sec or 60))
    c = _client_or_none()
    if c is not None:
        try:
            n = int(c.incr(key))
            if n == 1:
                c.expire(key, window)
            return n
        except Exception as e:
            _note_fail(str(e))
    now = time.time()
    with _local_ctr_lock:
        n, exp = _local_ctr.get(key, (0, 0))
        if exp < now:
            n = 0
            exp = now + window
        n += 1
        _local_ctr[key] = (n, exp)
        if len(_local_ctr) > 5000:
            for k in [k for k, (_, e) in _local_ctr.items() if e < now]:
                _local_ctr.pop(k, None)
        return n


def ping() -> dict:
    """Health info (no secrets). Never raises."""
    if not configured():
        return {"enabled": False}
    c = _client_or_none()
    if c is None:
        return {"enabled": True, "ok": False,
                "error": _FAIL_MSG or "unreachable",
                "fallback": "local"}
    try:
        c.ping()
        return {"enabled": True, "ok": True, "fallback": "local"}
    except Exception as e:
        _note_fail(str(e))
        return {"enabled": True, "ok": False,
                "error": str(e)[:120], "fallback": "local"}
