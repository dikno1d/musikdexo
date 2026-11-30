# Gunicorn tuning (auto-loaded from the project root). All env-driven so
# Render can scale without code changes:
#   WEB_CONCURRENCY (default 2)  - worker processes. Scale with CPU/RAM:
#                                  free 512MB -> 2; 1c-2g -> 3-4.
#   WEB_THREADS     (default 8)  - threads per worker. Work is I/O-bound
#                                  (Mongo, Redis, ytmusic API), so threads
#                                  are cheap.
#   WEB_TIMEOUT     (default 120)- generous ceiling; requests are cheap
#                                  metadata/DB calls (no audio proxied).
import os
import threading
import urllib.request

workers = max(1, int(os.environ.get("WEB_CONCURRENCY", "2") or 2))
threads = max(1, int(os.environ.get("WEB_THREADS", "8") or 8))
timeout = max(60, int(os.environ.get("WEB_TIMEOUT", "120") or 120))
graceful_timeout = 30
keepalive = 30
bind = "0.0.0.0:" + str(os.environ.get("PORT", "5000") or 5000)
# Recycle workers periodically: long-lived Mongo/Redis clients fragment
# memory over days; staggered restarts keep tail latency flat. Jitter avoids
# recycling all workers at once.
max_requests = int(os.environ.get("WEB_MAX_REQUESTS", "2000") or 2000)
max_requests_jitter = 200
# Threads-first logging is noisy; keep access logs off (Render logs them).
accesslog = None

# ---------------------------------------------------------------------------
# Self-ping keep-alive (Render free tier sleeps after ~15 min without traffic).
# Deliberate choice by the service owner; no external monitor is used.
#
# Exactly-once guarantee: this thread starts in `on_starting`, which gunicorn
# runs ONCE in the master process per deploy — never in workers — and the
# master is never recycled (max_requests only recycles workers). So N workers
# can't multiply pings and worker restarts can't interrupt the cadence.
# Local dev / pytest never execute this file, and without RENDER_EXTERNAL_URL
# the hook is a logged no-op. Daemon thread: never blocks process exit.
# Pure stdlib (threading/urllib) — no new dependency.
# ---------------------------------------------------------------------------
KEEPALIVE_PATH = "/health"      # must stay public, tiny, no DB/IO (see app.py)
KEEPALIVE_INTERVAL = 600        # 10 min between pings (< 15 min idle sleep)
KEEPALIVE_TIMEOUT = 10          # seconds per ping attempt
KEEPALIVE_INITIAL_DELAY = 60    # let workers finish booting before first ping


def _self_ping_once(base_url, path=KEEPALIVE_PATH, timeout=KEEPALIVE_TIMEOUT):
    """One fire-and-forget self-ping. True on HTTP 200, False on anything else."""
    url = (base_url or "").rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _keepalive_worker(base_url, stop_event,
                      first_delay=KEEPALIVE_INITIAL_DELAY,
                      interval=KEEPALIVE_INTERVAL):
    """Ping loop. Sleeps in short slices so shutdown is prompt (daemon anyway)."""
    if stop_event.wait(first_delay):
        return
    while not stop_event.is_set():
        try:
            ok = _self_ping_once(base_url)
            print(f"[keepalive] self-ping {base_url}{KEEPALIVE_PATH} -> {'ok' if ok else 'miss'}")
        except Exception as e:  # never let the loop itself die
            print(f"[keepalive] loop error (swallowed): {e}")
        if stop_event.wait(interval):
            return


def on_starting(server):
    base = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not base:
        print("[keepalive] RENDER_EXTERNAL_URL unset — self-ping disabled (local dev)")
        return
    stop = threading.Event()
    t = threading.Thread(target=_keepalive_worker, args=(base, stop),
                         name="keepalive-self-ping", daemon=True)
    t.start()
    print(f"[keepalive] self-ping on: GET {base}{KEEPALIVE_PATH} every {KEEPALIVE_INTERVAL}s")
