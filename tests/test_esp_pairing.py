"""ESP32 bridge: device-code pairing, gating, shared-secret API.

Hermetic: SQLite, the audio cache and the device queue all live in tmp_path,
and no network/ffmpeg/yt-dlp call is ever made.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec  # noqa: E402

DEVICE_KEY = "unit-test-device-code-0123456789"
VID_A = "aaaaaaaaaaa"
VID_B = "bbbbbbbbbbb"


@pytest.fixture()
def esp(tmp_path, monkeypatch):
    """A signed-in browser client with its own SQLite DB and device key."""
    monkeypatch.setenv("DEVICE_KEY", DEVICE_KEY)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(rec, "DATA_DIR", str(data))
    monkeypatch.setattr(rec, "REC_DB_PATH", str(data / "recommender.db"))
    monkeypatch.setattr(rec, "ESP32_CACHE_DIR", str(tmp_path / "cache"))
    # The device tables live in the recommender DB; make _esp32_init run again
    # for the fresh database even if another test initialized the old one.
    monkeypatch.setattr(rec, "_ESP32_INIT_DONE", False)
    monkeypatch.setattr(rec, "_use_shared", lambda: False)
    rec._RATE_BUCKETS.clear()

    rec.app.config.update(TESTING=True, SECRET_KEY="esp32-pairing-test-secret")
    c = rec.app.test_client()
    with c.session_transaction() as s:
        s["username"] = "tester"
    return c


def _anon():
    return rec.app.test_client()


def _pair(c, code=DEVICE_KEY):
    return c.post("/api/device/pair", json={"code": code})


def _key_headers(key=DEVICE_KEY):
    return {"X-Device-Key": key}


def _drain_command(c, key=DEVICE_KEY):
    return c.get("/api/device/command", headers=_key_headers(key))


# ---------------------------------------------------------------- pairing

def test_pair_status_requires_login():
    assert _anon().get("/api/device/pair").status_code == 401
    assert _anon().post("/api/device/pair", json={"code": DEVICE_KEY}).status_code == 401
    assert _anon().delete("/api/device/pair").status_code == 401


def test_unconfigured_device_key(esp, monkeypatch):
    monkeypatch.delenv("DEVICE_KEY", raising=False)

    status = esp.get("/api/device/pair").get_json()
    assert status == {"configured": False, "paired": False}

    # Pairing cannot succeed without a server-side key.
    assert _pair(esp).status_code == 503

    # ESP32-facing endpoints say the same thing.
    assert esp.get("/api/device/command").status_code == 503
    assert esp.post("/api/device/status", json={"state": "idle"}).status_code == 503

    # Browser controls are blocked with the "not configured" detail.
    blocked = esp.get("/api/device/status")
    assert blocked.status_code == 403
    assert blocked.get_json()["pair_required"] is True
    assert blocked.get_json()["configured"] is False


def test_pair_wrong_correct_and_unpair(esp):
    status = esp.get("/api/device/pair").get_json()
    assert status == {"configured": True, "paired": False}

    assert _pair(esp, "not-the-code").status_code == 403
    assert _pair(esp, "").status_code == 400
    assert _pair(esp, "x" * 300).status_code == 400

    ok = _pair(esp)
    assert ok.status_code == 200
    assert ok.get_json() == {"ok": True, "paired": True}
    assert esp.get("/api/device/pair").get_json()["paired"] is True

    off = esp.delete("/api/device/pair")
    assert off.status_code == 200
    assert off.get_json() == {"ok": True, "paired": False}
    assert esp.get("/api/device/pair").get_json()["paired"] is False


def test_browser_endpoints_are_gated_until_paired(esp):
    gated = [
        ("post", "/api/device/scan"),
        ("get", "/api/device/scan-results"),
        ("post", "/api/device/connect"),
        ("get", "/api/search?q=test"),
        ("post", "/api/play"),
        ("post", "/api/device/command"),
        ("get", "/api/device/status"),
    ]
    for method, path in gated:
        r = getattr(esp, method)(path)
        assert r.status_code == 403, path
        body = r.get_json()
        assert body["pair_required"] is True, path
        assert body["configured"] is True, path

    assert _pair(esp).status_code == 200
    # A harmless paired command now gets through the gate.
    assert esp.post("/api/device/command", json={"cmd": "pause"}).status_code == 200


def test_key_rotation_invalidates_paired_session(esp, monkeypatch):
    assert _pair(esp).status_code == 200
    assert esp.get("/api/device/status").status_code == 200

    monkeypatch.setenv("DEVICE_KEY", "rotated-device-code-9876543210")
    assert esp.get("/api/device/status").status_code == 403
    assert esp.get("/api/device/pair").get_json()["paired"] is False

    # The old secret no longer works for the board either.
    assert _drain_command(esp, DEVICE_KEY).status_code == 403
    assert _drain_command(esp, "rotated-device-code-9876543210").status_code == 200


# ---------------------------------------------------------------- device API

def test_esp32_shared_secret_endpoints(esp):
    assert esp.get("/api/device/command").status_code == 403
    assert esp.get("/api/device/command",
                   headers=_key_headers("wrong")).status_code == 403
    fresh = _drain_command(esp)
    assert fresh.status_code == 200
    assert fresh.get_json() == {"cmd": "none"}

    posted = esp.post("/api/device/status", headers=_key_headers(), json={
        "state": "connected",
        "connected_to": "Redmi Buds 5C",
        "message": "Connected",
    })
    assert posted.status_code == 200

    bad = esp.post("/api/device/status", headers=_key_headers(),
                   json={"state": "exploded"})
    assert bad.status_code == 400

    # Browser status reflects the board's report.
    assert _pair(esp).status_code == 200
    status = esp.get("/api/device/status").get_json()
    assert status["state"] == "connected"
    assert status["connected_to"] == "Redmi Buds 5C"
    assert status["online"] is True


def test_command_poll_counts_as_a_heartbeat(esp):
    assert _pair(esp).status_code == 200
    fresh = esp.get("/api/device/status").get_json()
    assert fresh["online"] is False
    assert fresh["last_seen"] == 0

    # The board polls for work even when no status POST has arrived yet.
    assert _drain_command(esp).status_code == 200
    seen = esp.get("/api/device/status").get_json()
    assert seen["online"] is True
    assert seen["last_seen"] > 0


def test_scan_results_are_sanitized_and_deduped(esp):
    assert _pair(esp).status_code == 200
    assert esp.post("/api/device/scan").status_code == 200

    r = esp.post("/api/device/scan-results", headers=_key_headers(), json={
        "done": False,
        "devices": [
            {"name": "Redmi Buds 5C", "address": "aa:bb:cc:dd:ee:ff"},
            {"name": "Duplicate", "address": "AA:BB:CC:DD:EE:FF"},
            {"name": "Bad address", "address": "nope"},
            "not-a-dict",
        ],
    })
    assert r.status_code == 200
    assert r.get_json()["count"] == 1

    listing = esp.get("/api/device/scan-results").get_json()
    assert listing["scanning"] is True
    assert listing["devices"] == [
        {"name": "Redmi Buds 5C", "address": "AA:BB:CC:DD:EE:FF"},
    ]

    done = esp.post("/api/device/scan-results", headers=_key_headers(),
                    json={"done": True, "devices": []})
    assert done.status_code == 200
    assert done.get_json()["scanning"] is False
    assert esp.get("/api/device/scan-results").get_json()["scanning"] is False


def test_disconnect_clears_track_queue_and_command(esp, monkeypatch):
    monkeypatch.setattr(rec, "_esp32_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(rec, "_esp32_ytdlp_cmd", lambda: ["yt-dlp"])
    assert _pair(esp).status_code == 200

    first = esp.post("/api/play", json={
        "id": VID_A, "title": "Track A", "artist": "Artist A"})
    assert first.status_code == 200
    queued = esp.post("/api/play", json={
        "id": VID_B, "title": "Track B", "artist": "Artist B", "queue": True})
    assert queued.status_code == 200
    assert queued.get_json()["position"] == 1

    # Drain the play command for track A so the next pop is disconnect.
    assert _drain_command(esp).get_json()["cmd"] == "play"

    gone = esp.post("/api/device/command", json={"cmd": "disconnect"})
    assert gone.status_code == 200
    assert gone.get_json()["queue"] == 0

    status = esp.get("/api/device/status").get_json()
    assert status["now_playing"] is None
    assert status["queue"] == []

    cmd = _drain_command(esp).get_json()
    assert cmd == {"cmd": "disconnect"}


def test_track_ended_advances_the_queue(esp, monkeypatch):
    monkeypatch.setattr(rec, "_esp32_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(rec, "_esp32_ytdlp_cmd", lambda: ["yt-dlp"])
    assert _pair(esp).status_code == 200

    assert esp.post("/api/play", json={
        "id": VID_A, "title": "Track A", "artist": "Artist A"}).status_code == 200
    assert esp.post("/api/play", json={
        "id": VID_B, "title": "Track B", "artist": "Artist B",
        "queue": True}).status_code == 200
    assert _drain_command(esp).get_json()["cmd"] == "play"

    ended = esp.post("/api/device/status", headers=_key_headers(), json={
        "state": "connected", "connected_to": "Redmi Buds 5C",
        "message": "track ended", "title": "Track A"})
    assert ended.status_code == 200
    assert ended.get_json()["advanced"] is True

    status = esp.get("/api/device/status").get_json()
    assert status["now_playing"]["id"] == VID_B
    assert status["queue"] == []

    nxt = _drain_command(esp).get_json()
    assert nxt["cmd"] == "play"
    assert nxt["id"] == VID_B
    assert f"/api/stream/{VID_B}.mp3?t=" in nxt["url"]


def test_stream_token_is_required(esp):
    # No token and no browser session -> forbidden; a valid token is minted
    # per video id (the stream itself is not exercised here).
    r = _anon().get(f"/api/stream/{VID_A}.mp3")
    assert r.status_code == 403
    token = rec._esp32_stream_token(VID_A)
    assert token and token != rec._esp32_stream_token(VID_B)
