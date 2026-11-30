"""Mobile JWT API: auth, library sync, and the app's generated playlists.

Hermetic by construction — no network, and never the developer's real Atlas:
the blueprint's ``_mongo`` hook is stubbed out and the accounts/mirror files are
redirected into tmp_path for every test.
"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec  # noqa: E402  (import after sys.path fix)
from flask import Flask  # noqa: E402

from src import mobile_api as m  # noqa: E402


@pytest.fixture()
def api(tmp_path, monkeypatch):
    """A bare Flask app with only the mobile blueprint, file storage only."""
    monkeypatch.setenv("SECRET_KEY", "unit-test-secret-key")
    for var in ("MONGODB_URI", "MONGO_URI", "MONGODB_URL"):
        monkeypatch.delenv(var, raising=False)
    # No Atlas: force the file mirror.
    monkeypatch.setattr(m, "_mongo", lambda: None)
    accounts = tmp_path / "accounts.json"
    mirror = tmp_path / "mobile"
    mirror.mkdir()
    monkeypatch.setattr(m, "ACCOUNTS_FILE", accounts)
    monkeypatch.setattr(m, "MOBILE_FALLBACK_DIR", mirror)
    # The auth limiter is process-global by design (it protects a live
    # deployment), so tests must start from an empty bucket.
    m._RATE.clear()
    # The recommender runs against tmp paths too (log_event writes SQLite).
    users = tmp_path / "users"
    data = tmp_path / "data"
    users.mkdir()
    data.mkdir()
    monkeypatch.setattr(rec, "USERS_FOLDER", str(users))
    monkeypatch.setattr(rec, "DATA_DIR", str(data))
    monkeypatch.setattr(rec, "REC_DB_PATH", str(data / "recommender.db"))
    monkeypatch.setattr(rec, "REC_META_LOCK", str(data / ".lock"))
    rec.init_recommender_db()

    flask_app = Flask(__name__)
    flask_app.register_blueprint(m.mobile_api)
    flask_app.config.update(TESTING=True)
    return flask_app.test_client()


def _register(c, username="tester", password="secret123"):
    r = c.post("/api/auth/register", json={"username": username, "password": password})
    assert r.status_code == 201, r.get_json()
    return {"Authorization": "Bearer " + r.get_json()["token"]}


# ---------------------------------------------------------------- auth

def test_register_login_me_refresh(api):
    h = _register(api)
    assert api.get("/api/auth/me", headers=h).get_json()["user"]["username"] == "tester"

    bad = api.post("/api/auth/login", json={"username": "tester", "password": "nope"})
    assert bad.status_code == 401

    ok = api.post("/api/auth/login", json={"username": "tester", "password": "secret123"})
    assert ok.status_code == 200 and ok.get_json()["token"]

    dup = api.post("/api/auth/register", json={"username": "tester", "password": "secret123"})
    assert dup.status_code == 409


def test_email_only_payload_is_rejected(api):
    r = api.post("/api/auth/register", json={"email": "a@b.com", "password": "secret123"})
    assert r.status_code == 400
    assert r.get_json()["error"]["code"] == "validation"


def test_endpoints_require_a_valid_token(api):
    for path in ("/api/mobile/liked", "/api/mobile/playlists",
                 "/api/mobile/sync", "/api/mobile/auto-playlists",
                 "/api/mobile/profile"):
        assert api.get(path).status_code == 401, path
    assert api.get("/api/mobile/liked", headers={"Authorization": "Bearer a.b.c"}).status_code == 401


def test_dev_secret_token_rejected_once_real_secret_is_set(api, monkeypatch):
    """A token minted while SECRET_KEY was unset must not survive a real key."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    forged = m.jwt_encode({"sub": "tester"})
    monkeypatch.setenv("SECRET_KEY", "a-real-production-secret")
    assert m.jwt_decode(forged) is None


# ---------------------------------------------------------------- liked

def test_liked_dedupes_across_shapes(api):
    """Rows written by the website carry only videoId — no duplicate hearts."""
    h = _register(api)
    assert api.post("/api/mobile/liked", headers=h, json={
        "trackId": "aaaaaaaaaaa", "title": "One", "artist": "A"}).status_code == 200
    # Same song, website shape.
    r = api.post("/api/mobile/liked", headers=h, json={
        "videoId": "aaaaaaaaaaa", "title": "One", "artist": "A"})
    liked = r.get_json()["liked"]
    assert len(liked) == 1
    assert api.get("/api/mobile/liked", headers=h).get_json()["liked"][0]["trackId"] == "aaaaaaaaaaa"

    api.post("/api/mobile/liked", headers=h, json={
        "trackId": "bbbbbbbbbbb", "title": "Two", "artist": "B"})
    listed = api.get("/api/mobile/liked", headers=h).get_json()["liked"]
    assert [t["trackId"] for t in listed] == ["bbbbbbbbbbb", "aaaaaaaaaaa"]

    gone = api.delete("/api/mobile/liked/aaaaaaaaaaa", headers=h)
    assert [t["trackId"] for t in gone.get_json()["liked"]] == ["bbbbbbbbbbb"]


def test_liked_fills_missing_artwork(api):
    h = _register(api)
    api.post("/api/mobile/liked", headers=h, json={"trackId": "ccccccccccc", "title": "X"})
    row = api.get("/api/mobile/liked", headers=h).get_json()["liked"][0]
    assert row["thumbnail"] == "https://i.ytimg.com/vi/ccccccccccc/mqdefault.jpg"


# ---------------------------------------------------------------- sync

def _push(c, h, **over):
    body = {
        "liked": [{"trackId": "aaaaaaaaaaa", "title": "One", "artist": "A",
                   "duration": 200}],
        "playlists": [{"id": "pl_1", "name": "Mine",
                       "songs": [{"videoId": "aaaaaaaaaaa", "title": "One"}]}],
        "events": [
            {"videoId": "aaaaaaaaaaa", "title": "One", "artist": "A",
             "playedAt": 1_700_000_000_000, "durationPlayed": 200, "completed": True},
            {"videoId": "bbbbbbbbbbb", "title": "Two", "artist": "B",
             "playedAt": 1_700_000_060_000, "durationPlayed": 3, "completed": False},
        ],
        "searches": [{"query": "daft punk", "at": 1_700_000_000_000}],
        "rewind_read": ["2026-Q1"],
        "display_name": "Testy",
        "since": 0,
    }
    body.update(over)
    return c.post("/api/mobile/sync", headers=h, json=body)


def test_sync_pushes_and_returns_the_merged_copy(api):
    h = _register(api)
    r = _push(api, h)
    assert r.status_code == 200
    d = r.get_json()
    assert d["success"] is True
    assert d["pushed_events"] == 2

    data = d["data"]
    assert [t["trackId"] for t in data["liked"]] == ["aaaaaaaaaaa"]
    assert [p["id"] for p in data["playlists"]] == ["pl_1"]
    assert data["rewind_read"] == ["2026-Q1"]
    assert data["display_name"] == "Testy"
    # Both events come back (watermark 0).
    assert len(data["events"]) == 2


def test_sync_merges_instead_of_overwriting(api):
    h = _register(api)
    _push(api, h)
    # A second phone that liked something else and made a new playlist.
    r = _push(api, h,
              liked=[{"trackId": "ddddddddddd", "title": "Three", "artist": "C"}],
              playlists=[{"id": "pl_2", "name": "Second", "songs": []}],
              events=[], since=1_700_000_030_000)
    data = r.get_json()["data"]
    assert {t["trackId"] for t in data["liked"]} == {"aaaaaaaaaaa", "ddddddddddd"}
    assert {p["id"] for p in data["playlists"]} == {"pl_1", "pl_2"}


def test_sync_event_watermark_only_returns_new_events(api):
    h = _register(api)
    _push(api, h)
    r = _push(api, h, events=[], since=1_700_000_030_000)
    events = r.get_json()["data"]["events"]
    # Only the event newer than the watermark the client reported.
    assert [e["videoId"] for e in events] == ["bbbbbbbbbbb"]
    assert events[0]["completed"] is False


def test_sync_plays_reach_the_recommender(api):
    h = _register(api)
    _push(api, h)
    raw = rec.read_user_events("tester", limit=50)
    assert {e["videoId"] for e in raw} == {"aaaaaaaaaaa", "bbbbbbbbbbb"}
    types = {e.get("type") for e in raw}
    assert "complete" in types and "skip" in types


def test_sync_get_is_pull_only(api):
    h = _register(api)
    _push(api, h)
    r = api.get("/api/mobile/sync", headers=h)
    assert r.status_code == 200
    assert r.get_json()["pushed_events"] == 0
    assert r.get_json()["data"]["liked"]


# ---------------------------------------------------------------- auto playlists

def test_auto_playlists_are_generated_and_persisted(api):
    h = _register(api)
    _push(api, h)  # "aaaaaaaaaaa" has one complete play -> On repeat
    r = api.post("/api/mobile/auto-playlists", headers=h)
    assert r.status_code == 200
    pls = r.get_json()["playlists"]
    keys = {p["key"] for p in pls}
    assert "on_repeat" in keys, keys
    on_repeat = next(p for p in pls if p["key"] == "on_repeat")
    assert [s["trackId"] for s in on_repeat["songs"]] == ["aaaaaaaaaaa"]

    # Stored: a plain GET returns the same copy without regenerating.
    again = api.get("/api/mobile/auto-playlists", headers=h).get_json()["playlists"]
    assert {p["key"] for p in again} == keys


def test_auto_playlist_pin_creates_a_user_playlist(api):
    h = _register(api)
    _push(api, h)
    api.post("/api/mobile/auto-playlists", headers=h)
    r = api.post("/api/mobile/auto-playlists/pin", headers=h, json={"key": "on_repeat"})
    assert r.status_code == 201
    pl = r.get_json()["playlist"]
    assert pl["name"] == "On repeat"
    assert len(pl["songs"]) == 1
    saved = api.get("/api/mobile/playlists", headers=h).get_json()["playlists"]
    assert any(p["id"] == pl["id"] for p in saved)


def test_auto_playlist_pin_reuses_the_phone_playlist_id(api):
    """A pinned playlist must not come back as a duplicate after sync."""
    h = _register(api)
    _push(api, h)
    api.post("/api/mobile/auto-playlists", headers=h)
    r = api.post("/api/mobile/auto-playlists/pin", headers=h,
                 json={"key": "on_repeat", "id": "local-uuid-1234"})
    assert r.status_code == 201
    assert r.get_json()["playlist"]["id"] == "local-uuid-1234"
    # Re-pinning updates the same playlist rather than adding a second one.
    api.post("/api/mobile/auto-playlists/pin", headers=h,
             json={"key": "on_repeat", "id": "local-uuid-1234"})
    saved = api.get("/api/mobile/playlists", headers=h).get_json()["playlists"]
    assert [p["id"] for p in saved].count("local-uuid-1234") == 1


def test_auto_playlists_need_an_account(api):
    assert api.get("/api/mobile/auto-playlists").status_code == 401


# ---------------------------------------------------------------- profile + CORS

def test_account_check_reports_existing_data(api):
    """Username-only lookup so the app can show what's in the cloud."""
    h = _register(api)
    _push(api, h)

    r = api.post("/api/mobile/account-check", json={"username": "tester"})
    assert r.status_code == 200
    d = r.get_json()
    assert d["exists"] is True
    assert d["liked"] == 1
    assert d["playlists"] == 1
    assert d["plays"] == 2

    # Counts only: no titles or artists may leak without the password.
    assert "title" not in r.get_data(as_text=True)
    assert "One" not in r.get_data(as_text=True)


def test_account_check_unknown_username(api):
    r = api.post("/api/mobile/account-check", json={"username": "nobody_here"})
    assert r.status_code == 200
    assert r.get_json() == {"exists": False, "liked": 0, "playlists": 0,
                            "plays": 0, "auto_playlists": 0}


def test_account_check_rejects_bad_usernames(api):
    for bad in ("", "a" * 40, "has space", "has@at.com"):
        r = api.post("/api/mobile/account-check", json={"username": bad})
        assert r.status_code == 400, bad


def test_account_check_is_rate_limited(api):
    """Open endpoint: it must not become a username-enumeration oracle."""
    seen = set()
    for _ in range(30):
        r = api.post("/api/mobile/account-check", json={"username": "tester"})
        seen.add(r.status_code)
        if r.status_code == 429:
            break
    assert 429 in seen, "account-check never rate limited"


def test_profile_counts(api):
    h = _register(api)
    _push(api, h)
    r = api.get("/api/mobile/profile", headers=h)
    assert r.status_code == 200
    counts = r.get_json()["counts"]
    assert counts["liked"] == 1
    assert counts["playlists"] == 1


def test_cors_preflight_covers_both_namespaces(api):
    for path in ("/api/mobile/liked", "/api/mobile/sync", "/api/auth/login"):
        r = api.options(path)
        assert r.status_code == 204, path
        assert r.headers.get("Access-Control-Allow-Origin") == "*"
        assert "Authorization" in r.headers.get("Access-Control-Allow-Headers", "")
