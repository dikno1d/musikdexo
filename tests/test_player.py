"""IFrame-player refactor compliance: no server audio, Player module served,
healthz slim. No network."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec

RENDERER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "src", "renderer")


@pytest.fixture()
def authed_client():
    rec.app.config.update(TESTING=True, SECRET_KEY="test")
    c = rec.app.test_client()
    with c.session_transaction() as s:
        s["username"] = "tester"
    return c


def _mobile_html():
    with open(os.path.join(RENDERER, "mobile.html"), encoding="utf-8") as f:
        return f.read()


def _player_js():
    with open(os.path.join(RENDERER, "player.js"), encoding="utf-8") as f:
        return f.read()


def test_healthz_is_bare_ok(authed_client):
    r = authed_client.get("/healthz")
    assert r.status_code == 200
    assert r.get_json() == {"ok": True}


def test_audio_routes_are_gone(authed_client):
    # Metadata-only server: streaming AND download endpoints are gone.
    assert authed_client.get("/api/download-mp3?v=dQw4w9WgXcQ").status_code == 404
    assert authed_client.get("/api/preresolve?v=dQw4w9WgXcQ").status_code == 404


def test_no_server_audio_surface():
    # No audio surface at all: no streaming endpoints, no resolver helpers,
    # no yt-dlp, no cookie handling; download/transcode must not exist either.
    for name in ("api_stream", "api_stream_head", "api_get_audio_url",
                 "_stream_resolve_url", "_stream_fetch_upstream",
                 "_stream_pick_audio", "_stream_cache_get", "_stream_cache_set",
                 "_stream_cache_del", "_stream_resolve_client",
                 "_stream_ydl_opts", "_stream_fail_reason", "_StreamResolveError",
                 "_yt_dlp", "COOKIES_PATH", "_COOKIES_PATH", "_init_cookies",
                 "stream_log", "rate_limit_user"):
        assert not hasattr(rec, name), name
    for name in ("api_download_mp3", "YTDLP", "FFMPEG",
                 "_JS_RUNTIME", "is_valid_video_id"):
        assert not hasattr(rec, name), name


def test_player_js_served(authed_client):
    r = authed_client.get("/m/player.js")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert "window.Player" in body
    assert "onYouTubeIframeAPIReady" in body


def test_player_js_api_surface():
    body = _player_js()
    for fn in ("play:", "pause:", "resume:", "stop:", "seek:",
               "getCurrentTime:", "getDuration:", "isPlaying:",
               "setVolume:", "on:", "preload:", "isPreloaded:"):
        assert fn in body, fn
    for ev in ("'ready'", "'play'", "'pause'", "'ended'", "'error'", "'timeupdate'"):
        assert ev in body, ev
    assert "PlayerState" in body and "ENDED" in body
    assert "250" in body  # timeupdate interval
    assert "loadVideoById" in body
    # direct-audio fallback for embed-blocked tracks (still zero server code)
    assert "audio-fallback" in body
    assert "tryAudioFallback" in body
    assert "latest_version" in body


def test_layout_loads_iframe_api_and_container():
    html = _mobile_html()
    assert '<script src="https://www.youtube.com/iframe_api"></script>' in html
    assert '<script src="/m/player.js"></script>' in html
    assert 'id="yt-player"' in html
    assert 'id="yt-player-preload"' in html
    assert "frame-src" in html and "youtube.com" in html


def test_preload_wiring():
    html = _mobile_html()
    body = _player_js()
    # standby swap machinery lives in the Player module…
    assert "cueVideoById" in body
    assert "standby" in body
    assert "unMute" in body
    assert "retry: function" in body
    # …and the app preloads the upcoming track + warms its artwork
    assert "maybePreload" in html
    assert "Player.preload" in html
    assert "new Image()" in html
    assert "i <= 20" in html
    # Next waits for the refill instead of replaying the current song
    assert "refillPromise" in html
    assert "Loading up next" in html
    # YT-Music style: no repeats — heard tracks excluded, refill reseeds
    assert "recentlyPlayed" in html
    assert "recentSet" in html
    assert "new Image()" in html
    # Errors wait + retry the same song — never auto-skip the queue
    assert "Skipping unavailable track" not in html
    assert "Connection hiccup" in html
    assert "Player.retry()" in html
    # Advance walks the loaded queue in place — never rebuilds/replays it
    assert "playQueueIndex" in html
    assert "never rebuilt" in html


def test_no_audio_elements_or_stream_urls():
    html = _mobile_html()
    # Exactly one <audio>: the Player module's direct-audio fallback for
    # embed-blocked tracks. No server-stream plumbing may remain.
    assert html.count("<audio") == 1
    assert 'id="audio-fallback"' in html
    assert "audioA" not in html and "audioB" not in html
    assert "/api/stream" not in html
    assert "activeAudio" not in html and "idleAudio" not in html


def test_search_route_still_wired(authed_client, monkeypatch):
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [
        {"videoId": "dQw4w9WgXcQ", "title": "Hello", "artist": "A",
         "thumbnail": "", "duration": 200}])
    r = authed_client.get("/api/search-music?q=hello")
    assert r.status_code == 200
    assert r.get_json()["songs"][0]["videoId"] == "dQw4w9WgXcQ"


def test_requirements_only_add_bridge_audio_tools():
    req = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "requirements.txt")
    with open(req, encoding="utf-8") as f:
        text = f.read().lower()
    # Normal web playback is still metadata-only. The optional ESP32 bridge is
    # the sole server-side audio exception: yt-dlp resolves the source and
    # imageio-ffmpeg supplies the encoder binary.
    assert "yt-dlp" in text
    assert "imageio-ffmpeg" in text
    # No unrelated audio stack may sneak in.
    for banned in ("youtube-dl", "pydub", "ffmpeg-python", "pytube"):
        assert banned not in text


def test_stream_removed(client=None):
    # Removed endpoints answer 404 (Flask has no route), for both
    # anonymous and authenticated callers, GET and HEAD.
    anon = rec.app.test_client()
    assert anon.get("/api/stream?v=dQw4w9WgXcQ").status_code == 404
    assert anon.open("/api/stream?v=dQw4w9WgXcQ", method="HEAD").status_code == 404
    assert anon.get("/api/get-audio-url?v=dQw4w9WgXcQ").status_code == 404
    rec.app.config.update(TESTING=True, SECRET_KEY="test")
    authed = rec.app.test_client()
    with authed.session_transaction() as s:
        s["username"] = "tester"
    assert authed.get("/api/stream?v=dQw4w9WgXcQ").status_code == 404
    assert authed.open("/api/stream?v=dQw4w9WgXcQ", method="HEAD").status_code == 404
    assert authed.get("/api/get-audio-url?v=dQw4w9WgXcQ").status_code == 404


def test_progress_desync_fix():
    # Bug 1: single source of truth + unified dispatcher so the bar can't
    # stick at the previous track's duration after an ACTIVE/STANDBY swap.
    body = _player_js()
    html = _mobile_html()
    assert "getActivePlayer" in body
    assert "ytHandlers" in body
    # reset emitted on every play/stop + on UNSTARTED/BUFFERING
    assert "emitReset" in body or "{ t: 0, d: 0 }" in body
    assert "UNSTARTED" in body
    assert "resetProgressUI" in html
    assert "paintProgress(0" in html or "resetProgressUI()" in html


def test_error_fallback_and_race_guards():
    # Bug 2: all YT errors fall through to audio once, then surface for
    # auto-skip; stall checks time advancement on either backend; rapid
    # Next abandons stale resolves.
    body = _player_js()
    html = _mobile_html()
    assert "playToken" in body
    assert "stallStartPos" in body or "stallStart" in body
    assert "stopYtSilently" in body or "stopVideo" in body
    # fallback resolves null (never throws) and app skips with a toast
    assert "resolve null" in body or "return null" in body
    assert "— skipping" in html
    assert "autoAdvance()" in html
    # Bug 3: idempotent preload + non-recursive advance
    assert "isPreloaded" in html
    assert "autoAdvanceRunning" in html
    assert "warmedArtwork" in html


def test_ampersand_search_and_radio_decode(authed_client, monkeypatch):
    # BUG A: 'Tamiga & 2Bad' must survive as one value (client sends %26,
    # server decodes to &). No network: capture what the handlers pass on.
    seen = {}
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: seen.update(q=q) or [])
    r = authed_client.get("/api/search-music?q=Fly%20with%20Me%20Tamiga%20%26%202Bad")
    assert r.status_code == 200
    assert seen.get("q") == "Fly with Me Tamiga & 2Bad"
    seen2 = {}
    def fake_radio(v, username=None, limit=20, seed_title="", seed_artist="", seed_meta=None,
                   exclude_ids=None, exclude_artists=None):
        seen2.update(v=v, title=seed_title, artist=seed_artist)
        return []
    monkeypatch.setattr(rec, "get_radio", fake_radio)
    r = authed_client.get("/api/radio-mix?v=QyYwyXHg4qQ&title=Fly%20with%20Me&artist=Tamiga%20%26%202Bad")
    assert r.status_code == 200
    assert seen2.get("artist") == "Tamiga & 2Bad"
    assert seen2.get("v") == "QyYwyXHg4qQ"
    # Plus-trap: %2B must decode to '+', not a space.
    seen3 = {}
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: seen3.update(q=q) or [])
    r = authed_client.get("/api/search-music?q=Florence%20%2B%20the%20Machine")
    assert r.status_code == 200
    assert seen3.get("q") == "Florence + the Machine"


def test_query_builders_use_urlsearchparams():
    # Step-2 contract: no hand-concatenated query params; the builder owns
    # escaping so &/+/unicode can't split values. (No bare encodeURI either.)
    html = _mobile_html()
    body = _player_js()
    assert "new URLSearchParams" in html
    assert "artist=${" not in html
    assert "title=${encodeURIComponent" not in html
    assert "search-music?q=' +" not in html
    assert "encodeURI(" not in html.replace("encodeURIComponent(", "")
    assert "encodeURI(" not in body.replace("encodeURIComponent(", "")
    # Step-1 debug probe exposure for devtools reproducer checks.
    assert "window.resolveAudioUrl" in body
    # Stall/retry escalation: first YT stall goes to the resolver (never a
    # YT retry loop), post-resolver failures skip at once with no hiccup.
    assert "triedFallbackFor" in body
    assert "[onError] code=" in body
    assert "escalating to resolver" in body
    assert "backend=audio, starting playback" in body
    assert "[player] skip reason=" in html
    assert "ruledOut" in html
    assert "mute()" in body
    # Resolver takes videoId only — artist/title must never appear in it.
    assert "artist" not in body.split("resolveAudioUrl(videoId)")[1].split("function stopYtSilently")[0].replace("Title/artist", "")


def test_embed_error_and_resolver_trail():
    # BUG B: explicit 101/150 immediate-fallback path, standby-bound
    # dispatcher, structured {videoId, errorCode} log.
    body = _player_js()
    html = _mobile_html()
    assert "101" in body and "150" in body
    assert "errorCode" in body
    assert "errorName" in body
    assert "tryAudioFallback(code" in body
    assert "standby cue error" in body
    # BUG C: per-host trail + itag priority + 60s failed marker.
    assert "picked_itag" in body
    assert "formatCount" in body
    assert "httpStatus" in body
    assert "contentLength" in body
    assert "isJson" in body
    assert "__lastResolveError" in body
    assert "[resolve] start videoId=" in body
    assert "[resolve] end result=" in body
    assert "exhausted" in body
    assert "resolveFailedUntil" in body
    assert "140, 141, 256, 258, 139, 251, 250, 249" in body or "INVIDIOUS_ITAGS" in body
    # Resolver sends videoId only (path segment) — never title/artist.
    assert "encodeURIComponent(videoId)" in body
    # Step-0 play-path logs at every requested point.
    assert "[playSong]" in html
    assert "[player] play" in body
    assert "[player] loadVideoById" in body
    assert "[watchdog] fired" in body
    assert "elapsedSinceLastProgress" in body
    assert "[retry]" in body
    assert "[play-error]" in html
    assert "[failCurrentTrack]" in html


class FakeLyricsYTM:
    """Minimal ytmusic double for /api/lyrics (counts upstream calls)."""

    def __init__(self, lyrics_id="MPLYt_fake123", text="line 1\nline 2",
                 source="Source: LyricFind"):
        self.calls = {"watch": 0, "lyrics": 0}
        self._lyrics_id = lyrics_id
        self._text = text
        self._source = source

    def get_watch_playlist(self, video_id, limit=5):
        self.calls["watch"] += 1
        if self._lyrics_id is None:
            return {"tracks": []}
        return {"tracks": [], "lyrics": self._lyrics_id}

    def get_lyrics(self, browse_id, timestamps=False):
        self.calls["lyrics"] += 1
        assert browse_id == self._lyrics_id
        return {"lyrics": self._text, "source": self._source,
                "hasTimestamps": False}


def test_lyrics_bad_video_id(authed_client):
    r = authed_client.get("/api/lyrics?v=short")
    assert r.status_code == 400
    assert r.get_json() == {"error": "bad_video_id"}
    r = authed_client.get("/api/lyrics")
    assert r.status_code == 400
    # unauthenticated callers never reach validation
    anon = rec.app.test_client()
    assert anon.get("/api/lyrics?v=LyricTest01").status_code == 401


def test_lyrics_fetch_and_cache(authed_client, monkeypatch):
    fake = FakeLyricsYTM()
    monkeypatch.setattr(rec, "_ytmusic", fake)
    r = authed_client.get("/api/lyrics?v=LyricTest01")
    assert r.status_code == 200
    d = r.get_json()
    assert d["lyrics"] == "line 1\nline 2" and d["source"] == "LyricFind"
    assert d["lines"] is None  # plain (untimed) shape
    # second call served from cache — no new upstream fetch
    r = authed_client.get("/api/lyrics?v=LyricTest01")
    assert r.status_code == 200
    assert r.get_json()["lyrics"] == "line 1\nline 2"
    assert fake.calls == {"watch": 1, "lyrics": 1}


def test_lyrics_absent_cached_negative(authed_client, monkeypatch):
    fake = FakeLyricsYTM(lyrics_id=None)
    monkeypatch.setattr(rec, "_ytmusic", fake)
    r = authed_client.get("/api/lyrics?v=LyricTest02")
    assert r.status_code == 200
    d = r.get_json()
    assert d["lyrics"] is None and d["source"] is None and d["lines"] is None
    # negative result cached too — upstream not re-hit
    r = authed_client.get("/api/lyrics?v=LyricTest02")
    d = r.get_json()
    assert d["lyrics"] is None and d["source"] is None and d["lines"] is None
    assert fake.calls["watch"] == 1 and fake.calls["lyrics"] == 0


def test_lyrics_fetch_failure_is_502(authed_client, monkeypatch):
    class _Boom:
        def get_watch_playlist(self, video_id, limit=5):
            raise RuntimeError("upstream down")
    monkeypatch.setattr(rec, "_ytmusic", _Boom())
    r = authed_client.get("/api/lyrics?v=LyricTest03")
    assert r.status_code == 502
    assert r.get_json() == {"error": "fetch_failed"}


def test_lyrics_timed_lines(authed_client, monkeypatch):
    from types import SimpleNamespace
    timed = [SimpleNamespace(text="hello", start_time=1500),
             SimpleNamespace(text="world", start_time=4200)]

    class _Timed:
        def __init__(self):
            self.calls = 0

        def get_watch_playlist(self, video_id, limit=5):
            return {"tracks": [], "lyrics": "MPLYt_timed"}

        def get_lyrics(self, browse_id, timestamps=False):
            self.calls += 1
            assert timestamps is True
            return {"lyrics": timed, "source": "Source: LyricFind",
                    "hasTimestamps": True}

    fake = _Timed()
    monkeypatch.setattr(rec, "_ytmusic", fake)
    r = authed_client.get("/api/lyrics?v=LyricTime01")
    assert r.status_code == 200
    d = r.get_json()
    assert d["lyrics"] == "hello\nworld" and d["source"] == "LyricFind"
    assert d["lines"] == [{"t": 1.5, "text": "hello"}, {"t": 4.2, "text": "world"}]
    # cached incl. lines — no second upstream call
    assert authed_client.get("/api/lyrics?v=LyricTime01").get_json() == d
    assert fake.calls == 1


def test_lyrics_rate_limited(authed_client, monkeypatch):
    monkeypatch.setattr(rec, "_ytmusic", FakeLyricsYTM())
    with rec._RATE_LOCK:
        rec._RATE_BUCKETS.clear()
    for _ in range(30):
        assert authed_client.get("/api/lyrics?v=LyricTest01").status_code == 200
    r = authed_client.get("/api/lyrics?v=LyricTest01")
    assert r.status_code == 429
    assert r.headers.get("Retry-After")
    with rec._RATE_LOCK:
        rec._RATE_BUCKETS.clear()


def test_single_fail_path():
    # Embed-blocked must try the fallback before skipping: the final toast
    # says resolver-unavailable, never embed-blocked.
    html = _mobile_html()
    body = _player_js()
    assert "failCurrentTrack" in html
    assert "failCurrentTrack(reason" in html
    assert "failCurrentTrack('embed-blocked'" not in html
    assert "failCurrentTrack('resolver-unavailable'" in html
    assert "[onError] falling back for" in body
    assert "resolver-unavailable" in html
    assert "audio-element-error" in html
    assert "shortReason" in html
    assert "reason: ${short}" in html or "reason:" in html
    assert "— skipping" in html
