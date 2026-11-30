"""Speed-path tests: caching, singleflight, timeouts, SWR."""
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec

VALID = "dQw4w9WgXcQ"   # 11 chars
VALID2 = "9bZkp7q19f0"


@pytest.fixture()
def clean():
    with rec._CACHE_LOCK:
        rec._CACHE.clear()
    with rec._HOME_CACHE_LOCK:
        rec._HOME_CACHE.clear()
        rec._HOME_REFRESHING.clear()
    with rec._SEARCH_INFLIGHT_LOCK:
        rec._SEARCH_INFLIGHT.clear()
    with rec._RATE_LOCK:
        rec._RATE_BUCKETS.clear()
    yield
    with rec._CACHE_LOCK:
        rec._CACHE.clear()
    with rec._HOME_CACHE_LOCK:
        rec._HOME_CACHE.clear()
        rec._HOME_REFRESHING.clear()
    with rec._SEARCH_INFLIGHT_LOCK:
        rec._SEARCH_INFLIGHT.clear()
    with rec._RATE_LOCK:
        rec._RATE_BUCKETS.clear()


@pytest.fixture()
def authed_client(clean):
    rec.app.config.update(TESTING=True, SECRET_KEY="test")
    c = rec.app.test_client()
    with c.session_transaction() as s:
        s["username"] = "tester"
    return c


# ------------------------------------------------- empty results are cached
def test_search_empty_results_cached(monkeypatch, clean):
    calls = {"n": 0}
    def _empty(q, limit=20):
        calls["n"] += 1
        return []
    monkeypatch.setattr(rec, "ytmusic_search", _empty)
    assert rec.yt_search("some obscure query xyz", limit=10) == []
    assert rec.yt_search("some obscure query xyz", limit=10) == []
    assert calls["n"] == 1  # second hit served from cache (is-not-None)


def test_search_key_normalized(monkeypatch, clean):
    calls = {"n": 0}
    def _ytm(q, limit=20):
        calls["n"] += 1
        return [{"videoId": VALID, "title": "Hello World",
                 "artist": "A", "thumbnail": "", "duration": 200}]
    monkeypatch.setattr(rec, "ytmusic_search", _ytm)
    a = rec.yt_search("  Hello   World ", limit=10)
    b = rec.yt_search("hello world", limit=10)
    assert calls["n"] == 1
    assert [x["videoId"] for x in a] == [x["videoId"] for x in b] == [VALID]


def test_search_singleflight_dedupes(monkeypatch, clean):
    calls = {"n": 0}
    def _slow(q, limit=20):
        calls["n"] += 1
        time.sleep(0.4)
        return [{"videoId": VALID, "title": "T", "artist": "A",
                 "thumbnail": "", "duration": 200}]
    monkeypatch.setattr(rec, "ytmusic_search", _slow)
    out = []
    def _run():
        out.append(rec.yt_search("singleflight probe q", limit=5))
    ts = [threading.Thread(target=_run) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(timeout=10) for t in ts]
    assert calls["n"] == 1
    assert len(out) == 2 and all(o and o[0]["videoId"] == VALID for o in out)


def test_ytmusic_timeout_returns_empty_fast(monkeypatch, clean):
    monkeypatch.setattr(rec, "_YTMUSIC_TIMEOUT", 0.2)
    def _slow(q, limit=20):
        time.sleep(1.0)
        return [{"videoId": VALID, "title": "Slow", "artist": "A",
                 "thumbnail": "", "duration": 200}]
    monkeypatch.setattr(rec, "ytmusic_search", _slow)
    t0 = time.time()
    out = rec.yt_search("timeout probe", limit=5)
    assert time.time() - t0 < 5
    assert out == []


# ------------------------------------------------------- rank genre fast path
def test_rank_skips_artist_lookups_without_genres(monkeypatch):
    calls = {"n": 0}
    def _boom(name):
        calls["n"] += 1
        raise AssertionError("must not hit network without genre_scores")
    monkeypatch.setattr(rec, "get_artist_info", _boom)
    cands = [{"videoId": f"vid{i:08d}x", "title": f"t{i}", "artist": f"Artist{i}",
              "thumbnail": "", "duration": 200, "source": "trending"} for i in range(5)]
    prof = {"song_scores": {}, "artist_scores": {}, "genre_scores": {},
            "disliked": set()}
    out = rec._rank_candidates(cands, prof)
    assert len(out) == 5
    assert calls["n"] == 0


def test_rank_uses_genres_when_present(monkeypatch):
    monkeypatch.setattr(rec, "_song_popularity", lambda: {})
    monkeypatch.setattr(rec, "get_artist_info",
                        lambda a: {"genres": ["rock"] if a == "RockBand" else ["pop"],
                                   "image": "", "name": a})
    cands = [
        {"videoId": "a" * 11, "title": "t1", "artist": "PopStar",
         "thumbnail": "", "duration": 200, "source": "trending"},
        {"videoId": "b" * 11, "title": "t2", "artist": "RockBand",
         "thumbnail": "", "duration": 200, "source": "trending"},
    ]
    prof = {"song_scores": {}, "artist_scores": {}, "genre_scores": {"rock": 10.0},
            "disliked": set()}
    out = rec._rank_candidates(cands, prof)
    assert out[0]["artist"] == "RockBand"


# ------------------------------------------------------- home SWR
def test_home_fresh_cache_no_recompute(authed_client, monkeypatch):
    now = time.time()
    data = {"quick_picks": [{"videoId": VALID}], "rails": [], "cold_start": False}
    with rec._HOME_CACHE_LOCK:
        rec._HOME_CACHE["tester"] = (now + 900, now + 1800, data)
    def _boom(u, limit_per_rail=12):
        raise AssertionError("must not recompute on fresh hit")
    monkeypatch.setattr(rec, "get_recommendations", _boom)
    r = authed_client.get("/api/home")
    assert r.status_code == 200
    assert r.get_json()["quick_picks"][0]["videoId"] == VALID


def test_home_stale_serves_and_refreshes(authed_client, monkeypatch):
    now = time.time()
    stale = {"quick_picks": [{"videoId": VALID}], "rails": [], "cold_start": False}
    fresh = {"quick_picks": [{"videoId": VALID2}], "rails": [], "cold_start": False}
    with rec._HOME_CACHE_LOCK:
        rec._HOME_CACHE["tester"] = (now - 1, now + 1800, stale)
    refreshed = threading.Event()
    def _fresh(u, limit_per_rail=12):
        refreshed.set()
        return fresh
    monkeypatch.setattr(rec, "get_recommendations", _fresh)
    r = authed_client.get("/api/home")
    assert r.status_code == 200
    assert r.get_json()["quick_picks"][0]["videoId"] == VALID  # stale, instant
    assert refreshed.wait(timeout=5)  # background refresh fired
    deadline = time.time() + 5
    while time.time() < deadline:
        with rec._HOME_CACHE_LOCK:
            hit = rec._HOME_CACHE.get("tester")
        if hit and hit[2].get("quick_picks", [{}])[0].get("videoId") == VALID2:
            break
        time.sleep(0.05)
    else:
        pytest.fail("background refresh did not update cache")
