"""Scale-path tests: shared cache (Redis L2 + local fallback), SQLite WAL.
No network, no real Redis (faked)."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec
from src import shared_cache as shared


class FakeRedis:
    """Minimal redis-py surface used by shared_cache."""
    fail = False

    def __init__(self):
        self.kv = {}
        self.exp = {}

    def _check(self):
        if FakeRedis.fail:
            raise ConnectionError("redis down")

    def ping(self):
        self._check()
        return True

    def get(self, k):
        self._check()
        if k in self.exp and self.exp[k] < time.time():
            self.kv.pop(k, None)
            return None
        return self.kv.get(k)

    def set(self, k, v, ex=None):
        self._check()
        self.kv[k] = v
        if ex:
            self.exp[k] = time.time() + ex

    def delete(self, k):
        self._check()
        self.kv.pop(k, None)
        self.exp.pop(k, None)

    def incr(self, k):
        self._check()
        self.kv[k] = int(self.kv.get(k, 0)) + 1
        return self.kv[k]

    def expire(self, k, s):
        self._check()
        self.exp[k] = time.time() + s

    def pipeline(self):
        inner = self

        class Pipe:
            def __init__(self):
                self.ops = []

            def incr(self, k):
                self.ops.append(("incr", k))
                return self

            def expire(self, k, s):
                self.ops.append(("expire", k, s))
                return self

            def execute(self):
                out = []
                for op in self.ops:
                    if op[0] == "incr":
                        out.append(inner.incr(op[1]))
                    else:
                        inner.expire(op[1], op[2])
                        out.append(True)
                return out

        return Pipe()

    def close(self):
        pass


class FakeRedisModule:
    instance = None

    class Redis:
        @staticmethod
        def from_url(url, **kw):
            FakeRedisModule.instance = FakeRedis()
            return FakeRedisModule.instance


@pytest.fixture()
def iso_env(monkeypatch):
    """No real backends: strip backend env vars, reset module state."""
    for _var in ("REDIS_URL", "MONGODB_URI", "MONGO_URI", "MONGODB_URL"):
        monkeypatch.delenv(_var, raising=False)
    shared.reset_for_tests()
    FakeRedis.fail = False
    with rec._CACHE_LOCK:
        rec._CACHE.clear()
    yield
    shared.reset_for_tests()
    FakeRedis.fail = False
    with rec._CACHE_LOCK:
        rec._CACHE.clear()


def _use_fake_redis(monkeypatch, url="redis://localhost:6379/0"):
    monkeypatch.setitem(sys.modules, "redis", FakeRedisModule)
    monkeypatch.setenv("REDIS_URL", url)
    shared.reset_for_tests()


def test_shared_disabled_without_url(iso_env):
    assert shared.configured() is False
    assert shared.shared_available() is False
    assert shared.ping() == {"enabled": False}
    shared.shared_set("k", "v", 60)
    assert shared.shared_get("k") == "v"
    assert shared.shared_incr("n", 60) == 1
    assert shared.shared_incr("n", 60) == 2


def test_shared_redis_path_and_breaker(monkeypatch, iso_env):
    _use_fake_redis(monkeypatch)
    assert shared.shared_available() is True
    assert shared.ping()["ok"] is True
    shared.shared_set("k", "v", 60)
    assert shared.shared_get("k") == "v"
    assert shared.shared_incr("n", 60) == 1
    # Redis dies mid-flight: fail-fast breaker, local fallback keeps serving
    FakeRedis.fail = True
    shared.shared_set("k2", "v2", 60)
    assert shared.shared_get("k2") == "v2"
    assert shared.shared_incr("n2", 60) == 1
    p = shared.ping()
    assert p["enabled"] is True and p["fallback"] == "local"


def test_rate_check_shared_budget(monkeypatch, iso_env):
    _use_fake_redis(monkeypatch)
    for _ in range(5):
        ok, _ = rec._rate_check("t:127.0.0.1", 5, 60)
        assert ok is True
    ok, retry = rec._rate_check("t:127.0.0.1", 5, 60)
    assert ok is False and retry > 0


def test_sqlite_wal_mode(tmp_path, monkeypatch, iso_env):
    monkeypatch.setattr(rec, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rec, "REC_DB_PATH", str(tmp_path / "t.db"))
    con = rec.db()
    try:
        mode = con.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal"
    finally:
        con.close()
