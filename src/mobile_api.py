"""Synapse Music — Mobile JWT API extension (additive, no breakage).

Purpose
-------
JWT-secured REST APIs for the native mobile app, coexisting with the
existing session-cookie website routes in ``app.py``:

* Existing (unchanged): POST /login, POST /register (username + session),
  GET/POST /api/liked-songs, /api/playlists/*, /api/search-music, etc.
  (Server is metadata-only: /api/stream and /api/get-audio-url were
  removed; the app uses its own on-device extractor.)
* New (this blueprint): /api/auth/* + /api/mobile/* (username + JWT).

Why a separate namespace?
* ``/api/playlists`` already exists with session auth. Registering the same
  path twice would collide/shadow. ``/api/mobile/*`` reuses the SAME Mongo
  user storage as the website, so data stays compatible while auth differs.

Auth model (matches website code — username + password, NO email)
------------------------------------------------------------------
* Identity: ``username`` matching website ``valid_username``:
  3-32 chars, letters/numbers/``_``/``-``. Same accounts as the website:
  Atlas ``users`` collection (``_id = username.lower()``) with
  ``templates/accounts.json`` file fallback/mirror — identical to app.py.
* Passwords: werkzeug scrypt hashes (same as website). Legacy plaintext
  entries verify and auto-upgrade to hash on next login. No new deps.
* Tokens: HS256 JWT implemented with stdlib hmac/base64 (no PyJWT needed).
  Secret from ``SECRET_KEY`` env only. Expiry: access 7d, refresh 30d.
* Per-user liked/playlists reuse the website's storage shapes so the
  mobile app and website see the same library.
* All secrets via env vars. Never hardcode, never log.

Legal / ToS note
----------------
* ``POST /api/mobile/tracks/:id/resolve`` returns stream metadata
  (legacy ``/api/stream`` URL, now 404, + thumbnail) for content the user
  is authorized to access. The mobile app resolves audio on-device and
  downloads to its private cache, then plays from ``file://``
  (Download-First Local Playback).
* Only download/resolve content the user has rights to access. Respect
  YouTube Terms of Service, app-store rules, and rights-holder constraints.
  Prefer official APIs where possible.

Wiring (2 lines, in app.py — NOT done automatically to preserve /website):
    from src.mobile_api import mobile_api
    app.register_blueprint(mobile_api)

Security headers + CORS are applied at blueprint level via after_request.
Rate limiting for auth routes is in-memory sliding window (no new deps).
"""

import base64
import hashlib
import hmac
import json
import os
import re
import time
from functools import wraps
from pathlib import Path

from flask import Blueprint, jsonify, request

try:
    from werkzeug.security import generate_password_hash, check_password_hash
    _HAS_PW = True
except Exception:  # pragma: no cover
    generate_password_hash = None  # type: ignore
    check_password_hash = None  # type: ignore
    _HAS_PW = False

mobile_api = Blueprint("mobile_api", __name__)

BASE_DIR = Path(__file__).resolve().parent.parent
ACCOUNTS_FILE = BASE_DIR / "templates" / "accounts.json"
MOBILE_FALLBACK_DIR = BASE_DIR / "users" / "_mobile"
MOBILE_FALLBACK_DIR.mkdir(parents=True, exist_ok=True)

# Same rule as website valid_username(): 3-32 chars, letters/numbers/_/-
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
_TRACK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MAX_PASSWORD_LEN = 200

# --- in-memory auth rate limiter (per IP, sliding window) ---
_RATE: dict = {}
_RATE_LOCK = None
try:
    import threading as _th
    _RATE_LOCK = _th.Lock()
except Exception:
    pass


def _rate_ok(key: str, limit: int = 10, window: int = 60) -> bool:
    now = time.time()
    if _RATE_LOCK is not None:
        _RATE_LOCK.acquire()
    try:
        bucket = [t for t in _RATE.get(key, []) if t > now - window]
        if len(bucket) >= limit:
            _RATE[key] = bucket
            return False
        bucket.append(now)
        _RATE[key] = bucket
        return True
    finally:
        try:
            if _RATE_LOCK is not None:
                _RATE_LOCK.release()
        except Exception:
            pass


def _err(code: str, message: str, status: int = 400):
    return jsonify({"error": {"code": code, "message": message}}), status


def _secret() -> str:
    return os.environ.get("SECRET_KEY", "") or ""


# --- minimal HS256 JWT (stdlib only) ---

def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def jwt_encode(payload: dict, expires_in: int = 7 * 24 * 3600) -> str:
    secret = _secret()
    if not secret or secret == "change-this-to-a-random-secret-key":
        # Dev fallback: still signs, but wiring docs warn to set SECRET_KEY.
        secret = "dev-only-insecure-secret"
    header = {"alg": "HS256", "typ": "JWT"}
    body = dict(payload)
    body["exp"] = int(time.time()) + int(expires_in)
    body["iat"] = int(time.time())
    h = _b64url_encode(json.dumps(header, separators=(",", ":")).encode())
    p = _b64url_encode(json.dumps(body, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{_b64url_encode(sig)}"


def jwt_decode(token: str):
    secret = _secret()
    # Only fall back to the public dev secret when NO real secret is configured
    # (local development). Previously the dev secret was always in the candidate
    # list, so any token minted while SECRET_KEY was unset stayed a permanent
    # bypass after a real secret was added to the environment.
    real = bool(secret) and secret != "change-this-to-a-random-secret-key"
    candidates = [secret] if secret else []
    if not real:
        candidates.append("dev-only-insecure-secret")
    try:
        h, p, s = token.split(".")
    except ValueError:
        return None
    for sec in candidates:
        if not sec:
            continue
        expect = hmac.new(sec.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        try:
            if hmac.compare_digest(_b64url_encode(expect), s):
                body = json.loads(_b64url_decode(p).decode("utf-8"))
                if int(body.get("exp", 0)) < int(time.time()):
                    return None
                return body
        except Exception:
            continue
    return None


def _bearer_token():
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def jwt_required(fn):
    @wraps(fn)
    def _w(*a, **kw):
        payload = jwt_decode(_bearer_token())
        if not payload or not payload.get("sub"):
            return _err("unauthorized", "Valid Bearer token required.", 401)
        request.mobile_user = payload  # type: ignore[attr-defined]
        return fn(*a, **kw)
    return _w


# --- storage: SAME accounts as website (Mongo Atlas primary, file mirror) ---
# Mirrors app.py: load_accounts/save_accounts/username_exists/_verify_password.

def _mongo():
    try:
        from src import mongo_store as m
        if m.mongo_enabled():
            return m
    except Exception:
        pass
    return None


def _read_accounts_file() -> list:
    try:
        if not ACCOUNTS_FILE.exists():
            return []
        d = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _write_accounts_file(accounts: list) -> None:
    try:
        ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ACCOUNTS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(accounts, indent=4), encoding="utf-8")
        os.replace(tmp, ACCOUNTS_FILE)
    except Exception:
        pass


def _find_account(username: str):
    """Find {username, password} by case-insensitive username. Mongo first."""
    try:
        key = str(username or "").strip()
    except Exception:
        return None
    if not key:
        return None
    m = _mongo()
    if m is not None:
        try:
            got = m.mongo_find_account(key)
            if got is not None:
                return got
        except Exception:
            pass
    for a in _read_accounts_file():
        try:
            if isinstance(a, dict) and isinstance(a.get("username"), str) \
                    and a["username"].lower() == key.lower():
                return {"username": a["username"], "password": a.get("password")}
        except Exception:
            continue
    return None


def _username_exists(username: str) -> bool:
    return _find_account(username) is not None


def _looks_like_hash(stored) -> bool:
    return isinstance(stored, str) and stored.count("$") >= 2 and len(stored) > 20


def _verify_password(stored, provided: str) -> bool:
    if not isinstance(stored, str) or not isinstance(provided, str):
        return False
    if _looks_like_hash(stored):
        if not _HAS_PW:
            return False
        try:
            return check_password_hash(stored, provided)
        except Exception:
            return False
    return hmac.compare_digest(stored, provided)


def _save_new_account(username: str, hashed_pw: str) -> None:
    accounts = _read_accounts_file()
    accounts.append({"username": username, "password": hashed_pw})
    _write_accounts_file(accounts)
    m = _mongo()
    if m is not None:
        try:
            m.mongo_upsert_account(username, hashed_pw)
        except Exception:
            pass


def _upgrade_password(username: str, pw: str) -> None:
    """Re-hash legacy plaintext after successful login (website parity)."""
    if not _HAS_PW:
        return
    try:
        hashed = generate_password_hash(pw)
    except Exception:
        return
    accounts = _read_accounts_file()
    changed = False
    for a in accounts:
        try:
            if isinstance(a, dict) and str(a.get("username", "")).lower() == username.lower():
                if not _looks_like_hash(a.get("password")):
                    a["password"] = hashed
                    changed = True
        except Exception:
            continue
    if changed:
        _write_accounts_file(accounts)
    m = _mongo()
    if m is not None:
        try:
            m.mongo_upsert_account(username, hashed)
        except Exception:
            pass


def _public_user(username: str) -> dict:
    u = str(username or "")
    return {"id": u, "username": u, "name": u}


def _username_from_body(d: dict) -> str:
    # Preferred: username. Aliases: name. Reject email (not in website DB).
    for k in ("username", "name"):
        v = str(d.get(k) or "").strip()
        if v:
            return v[:32]
    em = str(d.get("email") or "").strip()
    if em:
        return ""  # signal email-not-supported
    return ""


# --- per-user liked/playlists: website shapes keyed by username ---
# Mongo primary via mongo_store (same fields the website uses), file fallback
# under users/_mobile/<safe>.json so mobile never touches website CSV layout.

def _safe_user(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", (s or "").lower())[:32] or "unknown"


def _fallback_path(username: str) -> Path:
    return MOBILE_FALLBACK_DIR / f"{_safe_user(username)}.json"


def _load_user_data(username: str) -> dict:
    m = _mongo()
    liked = None
    playlists = None
    if m is not None:
        try:
            liked = m.mongo_get_liked(username)
        except Exception:
            liked = None
        try:
            playlists = m.mongo_load_playlists(username)
        except Exception:
            playlists = None
    if liked is None or playlists is None:
        try:
            p = _fallback_path(username)
            if p.exists():
                d = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    if liked is None:
                        liked = d.get("liked") or []
                    if playlists is None:
                        playlists = d.get("playlists") or []
        except Exception:
            pass
    return {"liked": liked or [], "playlists": playlists or []}


def _save_user_data(username: str, liked=None, playlists=None) -> None:
    m = _mongo()
    if m is not None:
        try:
            if liked is not None:
                m.mongo_set_liked(username, liked)
        except Exception:
            pass
        try:
            if playlists is not None:
                m.mongo_save_playlists(username, playlists)
        except Exception:
            pass
    try:
        p = _fallback_path(username)
        cur = {}
        if p.exists():
            try:
                cur = json.loads(p.read_text(encoding="utf-8")) or {}
            except Exception:
                cur = {}
        if liked is not None:
            cur["liked"] = liked
        if playlists is not None:
            cur["playlists"] = playlists
        p.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _load_display_name(username: str) -> str:
    """Display name follows the account across devices (Atlas, else mirror)."""
    m = _mongo()
    if m is not None:
        try:
            v = m.mongo_get_display_name(username)
            if v:
                return v
        except Exception:
            pass
    try:
        p = _fallback_path(username)
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                v = str(d.get("display_name") or "")
                if v:
                    return v
    except Exception:
        pass
    return ""


def _save_display_name(username: str, name: str) -> None:
    clean = str(name or "").strip()[:32]
    if not clean:
        return
    m = _mongo()
    if m is not None:
        try:
            m.mongo_save_display_name(username, clean)
        except Exception:
            pass
    try:
        p = _fallback_path(username)
        p.parent.mkdir(parents=True, exist_ok=True)
        cur = {}
        if p.exists():
            try:
                cur = json.loads(p.read_text(encoding="utf-8")) or {}
            except Exception:
                cur = {}
        cur["display_name"] = clean
        p.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _norm_track(t: dict):
    if not isinstance(t, dict):
        return None
    tid = str(t.get("trackId") or t.get("videoId") or t.get("id") or "").strip()
    if not tid:
        return None
    thumb = str(t.get("thumbnail") or t.get("thumbnailUrl") or "")
    if not thumb and _TRACK_ID_RE.match(tid):
        thumb = f"https://i.ytimg.com/vi/{tid}/mqdefault.jpg"
    try:
        dur = int(float(t.get("duration", 0) or 0))
    except (TypeError, ValueError):
        dur = 0
    return {
        "trackId": tid,
        "videoId": tid,  # compat with website shapes
        "title": str(t.get("title") or t.get("name") or "Unknown title")[:200],
        "artist": str(t.get("artist") or t.get("author") or "Unknown artist")[:200],
        "thumbnail": thumb,
        "duration": max(0, dur),
        "sourceUrl": str(t.get("sourceUrl") or t.get("url") or ""),
    }


def _liked_key(row) -> str:
    """Id of a liked row under ANY shape.

    Rows written by the website/app.py only carry ``videoId``; rows written by
    this blueprint carry both. Deduping on ``trackId`` alone let the same song
    appear twice in a user's library.
    """
    if not isinstance(row, dict):
        return ""
    return str(row.get("trackId") or row.get("videoId") or row.get("id") or "").strip()


def _dedupe_liked(rows: list) -> list:
    """Newest-first, one row per track id."""
    seen, out = set(), []
    for r in rows or []:
        k = _liked_key(r)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(r)
    return out


# --- CORS + hardening headers (blueprint level, no new deps) ---

@mobile_api.after_request
def _headers(resp):
    try:
        resp.headers.setdefault("Access-Control-Allow-Origin", "*")
        resp.headers.setdefault("Access-Control-Allow-Headers",
                                "Authorization, Content-Type")
        resp.headers.setdefault("Access-Control-Allow-Methods",
                                "GET, POST, PATCH, PUT, DELETE, OPTIONS")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
    except Exception:
        pass
    return resp


@mobile_api.before_request
def _preflight():
    """Answer CORS preflights for the whole mobile namespace.

    A catch-all ``/api/mobile/<path>`` OPTIONS *rule* loses to Flask's automatic
    OPTIONS handling on the concrete routes (a static path outranks a converter
    path), so browsers got a 200 with no CORS headers on a real preflight.
    Intercepting before routing is the only way to win that match.
    """
    if request.method == "OPTIONS" and (
        request.path.startswith("/api/mobile") or request.path.startswith("/api/auth")
    ):
        return ("", 204)
    return None


# ================= AUTH (username + password — same DB as website) =================

@mobile_api.route("/api/auth/register", methods=["POST"])
def auth_register():
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "unknown")
    if not _rate_ok(f"mobile-register:{ip}", 10, 60):
        return _err("rate_limited", "Too many attempts. Try again later.", 429)
    d = request.get_json(silent=True) or {}
    if isinstance(d, dict) and d.get("email") and not d.get("username") and not d.get("name"):
        return _err("validation", "Use username (3-32 chars: letters, numbers, _ or -). "
                                  "This server stores username + password only, no email.")
    username = _username_from_body(d)
    pw = str(d.get("password") or "")
    if not username:
        return _err("validation", "username is required (3-32 chars: letters, numbers, _ or -).")
    if _USERNAME_RE.match(username) is None:
        return _err("validation", "3-32 chars: letters, numbers, _ or -.")
    if len(pw) < 4 or len(pw) > _MAX_PASSWORD_LEN:
        return _err("validation", "Password must be 4-200 characters.")
    if _username_exists(username):
        return _err("conflict", "Username already exists.", 409)
    if not _HAS_PW:
        return _err("server", "Password hashing unavailable.", 500)
    _save_new_account(username, generate_password_hash(pw))
    token = jwt_encode({"sub": username})
    return jsonify({"token": token, "user": _public_user(username)}), 201


@mobile_api.route("/api/auth/login", methods=["POST"])
def auth_login():
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "unknown")
    if not _rate_ok(f"mobile-login:{ip}", 10, 60):
        return _err("rate_limited", "Too many attempts. Try again later.", 429)
    d = request.get_json(silent=True) or {}
    if isinstance(d, dict) and d.get("email") and not d.get("username") and not d.get("name"):
        return _err("validation", "Use username + password (this server has no email field).")
    username = _username_from_body(d)
    pw = str(d.get("password") or "")
    if not username or not pw:
        return _err("validation", "username and password are required.")
    if len(username) > 32 or len(pw) > _MAX_PASSWORD_LEN:
        return _err("unauthorized", "Wrong credentials.", 401)
    acct = _find_account(username)
    if acct is None:
        return _err("unauthorized", "No account found. Create one.", 401)
    if not _verify_password(acct.get("password"), pw):
        return _err("unauthorized", "Wrong credentials.", 401)
    if not _looks_like_hash(acct.get("password")):
        try:
            _upgrade_password(acct.get("username") or username, pw)
        except Exception:
            pass
    canonical = acct.get("username") or username
    token = jwt_encode({"sub": canonical})
    return jsonify({"token": token, "user": _public_user(canonical)})


@mobile_api.route("/api/auth/me", methods=["GET"])
@jwt_required
def auth_me():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    acct = _find_account(username)
    if acct is None:
        return _err("unauthorized", "Account not found.", 401)
    return jsonify({"user": _public_user(acct.get("username") or username)})


@mobile_api.route("/api/auth/refresh", methods=["POST"])
@jwt_required
def auth_refresh():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    acct = _find_account(username)
    if acct is None:
        return _err("unauthorized", "Account not found.", 401)
    canonical = acct.get("username") or username
    token = jwt_encode({"sub": canonical})
    return jsonify({"token": token, "user": _public_user(canonical)})


@mobile_api.route("/api/auth/logout", methods=["POST"])
@jwt_required
def auth_logout():
    # Stateless JWT: client discards token. Endpoint exists for contract parity.
    return jsonify({"success": True})


# ================= LIKED (same library shapes as website) =================

@mobile_api.route("/api/mobile/liked", methods=["GET"])
@jwt_required
def mobile_liked_list():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    data = _load_user_data(username)
    return jsonify({"liked": _dedupe_liked(data["liked"])})


@mobile_api.route("/api/mobile/liked", methods=["POST"])
@jwt_required
def mobile_liked_add():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    track = _norm_track(request.get_json(silent=True) or {})
    if track is None:
        return _err("validation", "trackId is required.")
    data = _load_user_data(username)
    liked = [t for t in _dedupe_liked(data["liked"]) if _liked_key(t) != track["trackId"]]
    liked.insert(0, track)
    _save_user_data(username, liked=liked)
    return jsonify({"success": True, "liked": liked})


@mobile_api.route("/api/mobile/liked/<track_id>", methods=["DELETE"])
@jwt_required
def mobile_liked_remove(track_id):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    liked = [t for t in _dedupe_liked(data["liked"]) if _liked_key(t) != track_id]
    _save_user_data(username, liked=liked)
    return jsonify({"success": True, "liked": liked})


# ================= PLAYLISTS =================

def _find_playlist(playlists: list, pid: str):
    for pl in (playlists or []):
        if isinstance(pl, dict) and pl.get("id") == pid:
            return pl
    return None


@mobile_api.route("/api/mobile/playlists", methods=["GET"])
@jwt_required
def mobile_playlists_list():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    data = _load_user_data(username)
    return jsonify({"playlists": data["playlists"]})


@mobile_api.route("/api/mobile/playlists", methods=["POST"])
@jwt_required
def mobile_playlists_create():
    import uuid as _uuid
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    d = request.get_json(silent=True) or {}
    name = str(d.get("name") or "").strip()[:80]
    if not name:
        return _err("validation", "name is required.")
    data = _load_user_data(username)
    pl = {"id": "pl_" + _uuid.uuid4().hex[:12], "name": name,
          "description": str(d.get("description") or "")[:300],
          "createdAt": int(time.time() * 1000), "tracks": [], "songs": []}
    data["playlists"].insert(0, pl)
    _save_user_data(username, playlists=data["playlists"])
    return jsonify({"success": True, "playlist": pl}), 201


@mobile_api.route("/api/mobile/playlists/<pid>", methods=["GET"])
@jwt_required
def mobile_playlist_get(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    data = _load_user_data(username)
    pl = _find_playlist(data["playlists"], pid)
    if pl is None:
        return _err("not_found", "Playlist not found.", 404)
    return jsonify({"playlist": pl})


@mobile_api.route("/api/mobile/playlists/<pid>", methods=["PATCH", "PUT"])
@jwt_required
def mobile_playlist_update(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    pl = _find_playlist(data["playlists"], pid)
    if pl is None:
        return _err("not_found", "Playlist not found.", 404)
    d = request.get_json(silent=True) or {}
    if "name" in d:
        name = str(d.get("name") or "").strip()[:80]
        if not name:
            return _err("validation", "name cannot be empty.")
        pl["name"] = name
    if "description" in d:
        pl["description"] = str(d.get("description") or "")[:300]
    _save_user_data(username, playlists=data["playlists"])
    return jsonify({"success": True, "playlist": pl})


@mobile_api.route("/api/mobile/playlists/<pid>", methods=["DELETE"])
@jwt_required
def mobile_playlist_delete(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    data["playlists"] = [p for p in data["playlists"] if p.get("id") != pid]
    _save_user_data(username, playlists=data["playlists"])
    return jsonify({"success": True})


@mobile_api.route("/api/mobile/playlists/<pid>/tracks", methods=["POST"])
@jwt_required
def mobile_playlist_add_track(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    pl = _find_playlist(data["playlists"], pid)
    if pl is None:
        return _err("not_found", "Playlist not found.", 404)
    body = request.get_json(silent=True) or {}
    track = _norm_track(body.get("track", body))
    if track is None:
        return _err("validation", "track.trackId is required.")
    tracks = [t for t in (pl.get("tracks") or pl.get("songs") or [])
              if t.get("trackId") != track["trackId"]]
    tracks.append(track)
    pl["tracks"] = tracks
    pl["songs"] = tracks  # website shape compat
    _save_user_data(username, playlists=data["playlists"])
    return jsonify({"success": True, "playlist": pl})


@mobile_api.route("/api/mobile/playlists/<pid>/tracks/<track_id>", methods=["DELETE"])
@jwt_required
def mobile_playlist_remove_track(pid, track_id):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    pl = _find_playlist(data["playlists"], pid)
    if pl is None:
        return _err("not_found", "Playlist not found.", 404)
    tracks = [t for t in (pl.get("tracks") or pl.get("songs") or [])
              if t.get("trackId") != track_id]
    pl["tracks"] = tracks
    pl["songs"] = tracks
    _save_user_data(username, playlists=data["playlists"])
    return jsonify({"success": True, "playlist": pl})


# ================= SEARCH / TRACKS =================

def _yt_search(q: str, limit: int = 20):
    try:
        from ytmusicapi import YTMusic
        yt = YTMusic()
        res = yt.search(q, filter="songs", limit=limit)
        out = []
        for r in (res or [])[:limit]:
            vid = str(r.get("videoId") or "")
            if not vid:
                continue
            artists = r.get("artists") or []
            artist = ", ".join(a.get("name", "") for a in artists if a.get("name")) or "Unknown artist"
            thumbs = r.get("thumbnails") or []
            thumb = ""
            if thumbs:
                try:
                    thumb = sorted(thumbs, key=lambda t: t.get("width", 0), reverse=True)[0].get("url", "")
                except Exception:
                    thumb = ""
            dur = 0
            try:
                d = r.get("duration") or ""
                # "3:45" -> seconds
                parts = str(d).split(":")
                if len(parts) == 2:
                    dur = int(parts[0]) * 60 + int(parts[1])
                elif len(parts) == 3:
                    dur = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            except Exception:
                dur = 0
            out.append({"trackId": vid, "videoId": vid,
                        "title": str(r.get("title") or "Unknown title"),
                        "artist": artist, "thumbnail": thumb, "duration": dur,
                        "sourceUrl": f"/api/stream?v={vid}"})
        return out
    except Exception:
        return []


@mobile_api.route("/api/mobile/search", methods=["GET"])
@jwt_required
def mobile_search():
    q = (request.args.get("q") or "").strip()[:120]
    if not q:
        return jsonify({"tracks": [], "songs": []})
    tracks = _yt_search(q)
    return jsonify({"tracks": tracks, "songs": tracks})


@mobile_api.route("/api/mobile/tracks/<track_id>", methods=["GET"])
@jwt_required
def mobile_track_get(track_id):
    if not _TRACK_ID_RE.match(track_id or ""):
        return _err("validation", "Invalid trackId.", 400)
    tracks = _yt_search(track_id, limit=5)
    for t in tracks:
        if t.get("trackId") == track_id:
            return jsonify({"track": t})
    # Minimal metadata when search index misses; resolve still works.
    return jsonify({"track": {
        "trackId": track_id, "videoId": track_id,
        "title": "Unknown title", "artist": "Unknown artist",
        "thumbnail": f"https://i.ytimg.com/vi/{track_id}/mqdefault.jpg",
        "duration": 0, "sourceUrl": f"/api/stream?v={track_id}"}})


@mobile_api.route("/api/mobile/tracks/<track_id>/resolve", methods=["POST"])
@jwt_required
def mobile_track_resolve(track_id):
    """Authorized stream resolution for Download-First playback.

    Returns backend stream URL (Range-capable) + thumbnail. Mobile downloads
    to private cache and plays from file:// URI. Only for content the user
    is authorized to access.
    """
    if not _TRACK_ID_RE.match(track_id or ""):
        return _err("validation", "Invalid trackId.", 400)
    thumb = f"https://i.ytimg.com/vi/{track_id}/mqdefault.jpg"
    return jsonify({
        "trackId": track_id,
        "audioUrl": f"/api/stream?v={track_id}",
        "audioUrlAbsolute": None,
        "thumbnailUrl": thumb,
        "note": "Download to app cache (cache/songs/<id>.m4a) then play file:// URI. "
                "Only for content you have rights to access.",
    })


# ================= REWIND / HISTORY / RADIO (JWT proxies) =================
# These reuse the website's engine via lazy import (avoids circular import:
# app.py imports this blueprint at boot; by request time app is loaded).

def _app():
    import app as _a  # lazy: safe at request time
    return _a


@mobile_api.route("/api/mobile/rewind/latest", methods=["GET"])
@jwt_required
def mobile_rewind_latest():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    try:
        a = _app()
        periods = a.get_available_rewind_periods()
        if not periods:
            return jsonify({"period": None})
        latest = periods[0]
        try:
            a.ensure_rewind_generated(username, latest["id"])
        except Exception:
            pass
        rs = a.load_rewind_read(username)
        return jsonify({"period": {
            "id": latest["id"], "label": latest["label"], "short": latest["short"],
            "released_at": latest["release"].strftime("%b %d, %Y"),
            "unread": not rs.get(latest["id"], False),
        }})
    except Exception as e:
        return _err("server", f"Rewind failed: {str(e)[:120]}", 500)


@mobile_api.route("/api/mobile/rewind/<pid>", methods=["GET"])
@jwt_required
def mobile_rewind_get(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    try:
        a = _app()
        data = a.ensure_rewind_generated(username, pid)
        if data is None:
            return _err("not_found", "Period not found.", 404)
        rs = a.load_rewind_read(username)
        rs[pid] = True
        a.save_rewind_read(username, rs)
        return jsonify(data)
    except Exception as e:
        return _err("server", f"Rewind failed: {str(e)[:120]}", 500)


@mobile_api.route("/api/mobile/rewind/<pid>/playlist", methods=["GET"])
@jwt_required
def mobile_rewind_playlist(pid):
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    try:
        a = _app()
        songs = a.get_rewind_playlist(username, pid)
        tracks = [{
            "trackId": s.get("videoId", ""), "videoId": s.get("videoId", ""),
            "title": s.get("title", ""), "artist": s.get("artist", ""),
            "thumbnail": s.get("thumbnail", ""),
            "duration": s.get("duration", 0),
            "sourceUrl": f"/api/stream?v={s.get('videoId', '')}",
        } for s in (songs or [])]
        return jsonify({"tracks": tracks, "songs": tracks})
    except Exception as e:
        return _err("server", f"Rewind playlist failed: {str(e)[:120]}", 500)


@mobile_api.route("/api/mobile/history", methods=["POST"])
@jwt_required
def mobile_history_add():
    """Play-tracking for the recommender (mirrors website playStart/finishPlay)."""
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    d = request.get_json(silent=True) or {}
    if not str(d.get("videoId") or ""):
        return _err("validation", "videoId is required.")
    try:
        a = _app()
        song = {
            "videoId": str(d.get("videoId") or ""),
            "title": str(d.get("title") or ""),
            "artist": str(d.get("artist") or ""),
            "thumbnail": str(d.get("thumbnail") or ""),
            "duration": str(d.get("duration") or 0),
            "playedAt": str(d.get("playedAt") or int(time.time() * 1000)),
            "durationPlayed": str(d.get("durationPlayed") or 0),
            "completed": str(d.get("completed") or 0),
        }
        a.add_history(username, song)
        try:
            et, pos, dur = a._infer_event_type(song)
            a.log_event(username, et, videoId=song["videoId"], title=song["title"],
                        artist=song["artist"], thumbnail=song["thumbnail"],
                        duration=dur, position=pos, ts=int(time.time()))
        except Exception:
            pass
        return jsonify({"success": True})
    except Exception as e:
        return _err("server", f"History failed: {str(e)[:120]}", 500)


@mobile_api.route("/api/mobile/radio", methods=["GET"])
@jwt_required
def mobile_radio():
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    v = (request.args.get("v") or "").strip()
    if not v:
        return _err("validation", "Missing v.", 400)
    try:
        limit = int(request.args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(5, min(30, limit))
    # Queue exclusions (website refill parity): ids/artists the client's
    # queue already holds, so refills come back fresh instead of repeating
    # the same head tracks on every fetch.
    x_ids = set(request.args.getlist("xi"))
    for chunk in (request.args.get("exclude") or "").split(","):
        chunk = chunk.strip()
        if chunk:
            x_ids.add(chunk)
    x_artists = set(request.args.getlist("xa"))
    for chunk in (request.args.get("exclude_artists") or "").split("|"):
        chunk = chunk.strip()
        if chunk:
            x_artists.add(chunk)
    try:
        a = _app()
        tracks = a.get_radio(v, username=username, limit=limit,
                             seed_title=request.args.get("title", ""),
                             seed_artist=request.args.get("artist", ""),
                             exclude_ids=x_ids, exclude_artists=x_artists)
        out = [{
            "trackId": t.get("videoId", ""), "videoId": t.get("videoId", ""),
            "title": t.get("title", ""), "artist": t.get("artist", ""),
            "thumbnail": t.get("thumbnail", ""),
            "duration": t.get("duration", 0),
            "sourceUrl": f"/api/stream?v={t.get('videoId', '')}",
        } for t in (tracks or [])]
        return jsonify({"tracks": out, "songs": out})
    except Exception as e:
        return _err("server", f"Radio failed: {str(e)[:120]}", 500)


@mobile_api.route("/api/mobile/most-played", methods=["GET"])
@jwt_required
def mobile_most_played():
    """Global most-listened tracks (same engine as website /api/most-played)."""
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    try:
        limit = int(request.args.get("limit") or 12)
    except (TypeError, ValueError):
        limit = 12
    limit = max(1, min(30, limit))
    try:
        a = _app()
        songs = a._most_played(limit)
        tracks = [{
            "trackId": s.get("videoId", ""), "videoId": s.get("videoId", ""),
            "title": s.get("title", ""), "artist": s.get("artist", ""),
            "thumbnail": s.get("thumbnail", ""),
            "duration": s.get("duration", 0),
            "sourceUrl": f"/api/stream?v={s.get('videoId', '')}",
        } for s in (songs or [])]
        return jsonify({"tracks": tracks, "songs": tracks})
    except Exception as e:
        return _err("server", f"Most-played failed: {str(e)[:120]}", 500)


# ================= SYNC (one round trip, both directions) =================
#
# The phone keeps its own library (works in airplane mode, instant UI) and the
# account keeps a copy in Atlas (survives uninstall + a brand new phone).
# Sync merges both sides so neither can lose data:
#
#   liked       union, deduped by track id
#   playlists   union by playlist id
#   events      append-only, replayed through the recommender (log_event)
#   searches    union by query
#   rewind_read union
#   auto_pls    newest generatedAt wins (client can be a local account that
#               generated them on-device before signing up)
#
# Events are the only append-only stream, so the client sends a watermark
# (epoch ms of the newest event it has already uploaded) and receives every
# event newer than the watermark it reports back.

_MAX_PUSH_EVENTS = 400
_MAX_PULL_EVENTS = 500
_MAX_LIKED = 2000
_MAX_PLAYLISTS = 300
_MAX_SEARCHES = 200


def _norm_event(e: dict) -> dict | None:
    """Client play/like event → website event row."""
    if not isinstance(e, dict):
        return None
    vid = str(e.get("videoId") or e.get("trackId") or "").strip()
    if not vid:
        return None
    try:
        played_at = int(float(e.get("playedAt") or 0))
    except (TypeError, ValueError):
        played_at = 0
    if played_at <= 0:
        played_at = int(time.time() * 1000)
    etype = str(e.get("type") or "").strip()[:16]
    if etype not in ("play", "complete", "skip", "like", "unlike", "search"):
        try:
            dur_played = int(float(e.get("durationPlayed") or 0))
        except (TypeError, ValueError):
            dur_played = 0
        completed = bool(e.get("completed"))
        if etype == "like" or completed:
            etype = "complete" if completed else etype
        elif etype != "like":
            etype = "skip" if dur_played <= 5 else "play"
    try:
        dur = int(float(e.get("duration") or 0))
    except (TypeError, ValueError):
        dur = 0
    try:
        pos = int(float(e.get("durationPlayed") or 0))
    except (TypeError, ValueError):
        pos = 0
    return {
        "type": etype if etype in ("play", "complete", "skip", "like", "unlike") else "play",
        "videoId": vid,
        "title": str(e.get("title") or "")[:200],
        "artist": str(e.get("artist") or "")[:200],
        "thumbnail": str(e.get("thumbnail") or "")[:400],
        "duration": dur,
        "position": pos,
        "playedAt": played_at,
        "ts": played_at // 1000,
    }


def _event_to_client(e: dict) -> dict:
    return {
        "videoId": str(e.get("videoId") or ""),
        "title": str(e.get("title") or ""),
        "artist": str(e.get("artist") or ""),
        "thumbnail": str(e.get("thumbnail") or ""),
        "duration": int(e.get("duration") or 0) if str(e.get("duration") or "").isdigit() else 0,
        "playedAt": int(float(e.get("playedAt") or (int(e.get("ts") or 0) * 1000))),
        "durationPlayed": int(float(e.get("position") or 0)),
        "completed": e.get("type") == "complete",
    }


def _merge_playlists(server: list, client: list) -> list:
    """Union by id. Server rows are authoritative for metadata, client rows for
    membership that hasn't been uploaded yet."""
    out, idx = [], {}
    for row in (server or []):
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "")
        if not pid:
            continue
        if pid in idx:
            continue
        idx[pid] = len(out)
        out.append(row)
    for row in (client or []):
        if not isinstance(row, dict):
            continue
        pid = str(row.get("id") or "")
        if not pid:
            continue
        if pid in idx:
            merged = dict(out[idx[pid]])
            songs = list(merged.get("songs") or merged.get("tracks") or [])
            # Dedup on track id, not on the row object (rows are dicts, which
            # are unhashable).
            seen = {_liked_key(s) for s in songs}
            for s in (row.get("songs") or row.get("tracks") or []):
                k = _liked_key(s)
                if k and k not in seen:
                    seen.add(k)
                    songs.append(s)
            merged["songs"] = songs
            merged["tracks"] = songs
            out[idx[pid]] = merged
        else:
            songs = list(row.get("songs") or row.get("tracks") or [])
            clone = dict(row)
            clone["songs"] = songs
            clone["tracks"] = songs
            idx[pid] = len(out)
            out.append(clone)
    return out[:_MAX_PLAYLISTS]


def _norm_auto_playlists(rows: list) -> list:
    out = []
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        key = str(r.get("key") or "")[:64]
        if not key:
            continue
        songs = []
        seen = set()
        for s in (r.get("songs") or []):
            t = _norm_track(s) if isinstance(s, dict) else None
            if t is None or t["trackId"] in seen:
                continue
            seen.add(t["trackId"])
            songs.append(t)
        try:
            gen = int(float(r.get("generatedAt") or 0))
        except (TypeError, ValueError):
            gen = 0
        out.append({
            "key": key,
            "name": str(r.get("name") or "Playlist")[:80],
            "subtitle": str(r.get("subtitle") or "")[:120],
            "generatedAt": gen,
            "songs": songs[:40],
        })
    return out


def _load_auto_playlists(username: str) -> list:
    m = _mongo()
    rows = None
    if m is not None:
        try:
            rows = m.mongo_get_auto_playlists(username)
        except Exception:
            rows = None
    if rows is None:
        try:
            p = _fallback_path(username)
            if p.exists():
                d = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    rows = d.get("auto_playlists")
        except Exception:
            pass
    return _norm_auto_playlists(rows or [])


def _save_auto_playlists(username: str, rows: list) -> None:
    m = _mongo()
    if m is not None:
        try:
            m.mongo_save_auto_playlists(username, rows)
        except Exception:
            pass
    try:
        p = _fallback_path(username)
        p.parent.mkdir(parents=True, exist_ok=True)
        cur = {}
        if p.exists():
            try:
                cur = json.loads(p.read_text(encoding="utf-8")) or {}
            except Exception:
                cur = {}
        cur["auto_playlists"] = rows
        p.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _generate_auto_playlists(username: str) -> list:
    """The three playlists the app builds itself.

    "On repeat"        most listened by THIS user (Atlas events, durable)
    "Popular picks"    popular songs across all users, minus what you already
                       have in "On repeat"
    "Because you played X"  personalised radio seeded with the user's own top song

    Every source fails open, so a cold account still gets a usable playlist.
    """
    now_ms = int(time.time() * 1000)
    m = _mongo()
    liked_ids = {k for k in (_liked_key(r) for r in _load_user_data(username)["liked"]) if k}

    def as_track(row: dict) -> dict | None:
        return _norm_track(row)

    # ---- 1. On repeat -------------------------------------------------
    on_repeat = []
    try:
        if m is not None:
            for row in m.mongo_top_songs(username, limit=30):
                t = as_track(row)
                if t and t["trackId"] not in {x["trackId"] for x in on_repeat}:
                    on_repeat.append(t)
    except Exception:
        on_repeat = []
    if len(on_repeat) < 5:
        # Cold account / Atlas empty: the user's own liked songs still make a
        # meaningful "on repeat".
        for t in _load_user_data(username)["liked"]:
            n = as_track(t)
            if n and n["trackId"] not in {x["trackId"] for x in on_repeat}:
                on_repeat.append(n)
            if len(on_repeat) >= 20:
                break
    on_repeat = on_repeat[:20]

    # ---- 2. Popular picks --------------------------------------------
    popular, seen = [], {x["trackId"] for x in on_repeat}
    try:
        if m is not None:
            for row in m.mongo_popular_songs(limit=30, exclude=seen):
                t = as_track(row)
                if t and t["trackId"] not in seen:
                    seen.add(t["trackId"])
                    popular.append(t)
    except Exception:
        pass
    if len(popular) < 5:
        try:
            a = _app()
            for row in (a.yt_search("popular songs", 20) or []):
                t = as_track(row)
                if t and t["trackId"] not in seen:
                    seen.add(t["trackId"])
                    popular.append(t)
        except Exception:
            pass
    popular = popular[:20]

    # ---- 3. Because you played <artist> -------------------------------
    because, name = [], ""
    seed = on_repeat[0] if on_repeat else None
    if seed:
        name = seed["artist"] or "you"
        try:
            a = _app()
            rows = a.get_radio(seed["trackId"], username=username, limit=20,
                               seed_title=seed["title"], seed_artist=seed["artist"])
            bseen = set()
            for row in (rows or []):
                t = as_track(row)
                if t and t["trackId"] not in bseen and t["trackId"] != seed["trackId"]:
                    bseen.add(t["trackId"])
                    because.append(t)
        except Exception:
            because = []
    if len(because) < 3 and seed:
        # Radio unavailable: same-artist discovery, then the user's own songs
        # by that artist so the playlist is never empty.
        try:
            a = _app()
            for row in (a.yt_search(seed["artist"] or seed["title"], 15) or []):
                t = as_track(row)
                if t and t["trackId"] not in {x["trackId"] for x in because} \
                        and t["trackId"] != seed["trackId"]:
                    because.append(t)
        except Exception:
            pass
        for t in _load_user_data(username)["liked"]:
            n = as_track(t)
            if n and str(n["artist"]).lower() == str(seed["artist"]).lower() \
                    and n["trackId"] not in {x["trackId"] for x in because}:
                because.append(n)
    because = because[:20]

    def pl(key, pl_name, sub, songs):
        return {"key": key, "name": pl_name, "subtitle": sub,
                "generatedAt": now_ms, "songs": songs}

    out = []
    if on_repeat:
        out.append(pl("on_repeat", "On repeat",
                      f"Your {len(on_repeat)} most played songs", on_repeat))
    if popular:
        out.append(pl("popular", "Popular picks",
                      "What everyone is listening to", popular))
    if because:
        who = name if name and len(name) <= 24 else "you"
        out.append(pl(f"because_{who}".replace(" ", "_")[:64],
                      f"Because you played {who}",
                      "More in that direction", because))
    return out


def _sync_payload(username: str, since_ms: int) -> dict:
    """Everything the client needs to rebuild its on-device library."""
    data = _load_user_data(username)
    events, searches, rewind_read, display_name = [], [], [], ""
    # app.py's own accessors are Mongo-first with a file fallback, so the same
    # payload works whether or not Atlas is configured on this deployment.
    try:
        a = _app()
        events = a.read_user_events(username, limit=_MAX_PULL_EVENTS) or []
        searches = a.get_searches(username, limit=_MAX_SEARCHES) or []
        rr = a.load_rewind_read(username) or {}
        rewind_read = [k for k, v in rr.items() if v]
    except Exception:
        pass
    display_name = _load_display_name(username)
    if not display_name:
        display_name = username
    # events are newest-first server-side; the client wants them oldest-first
    # when it replays them into its own play log.
    client_events = [_event_to_client(e) for e in reversed(events)]
    if since_ms > 0:
        client_events = [e for e in client_events if e["playedAt"] > int(since_ms)]
    return {
        "liked": _dedupe_liked(data["liked"]),
        "playlists": data["playlists"] or [],
        "events": client_events[:_MAX_PULL_EVENTS],
        "searches": [{"query": str(s.get("query") or "")[:120],
                      "at": int(s.get("searchedAt") or s.get("at") or 0)}
                     for s in searches if isinstance(s, dict) and s.get("query")],
        "rewind_read": rewind_read,
        "auto_playlists": _load_auto_playlists(username),
        "display_name": display_name,
        "server_time": int(time.time() * 1000),
    }


@mobile_api.route("/api/mobile/sync", methods=["GET", "POST"])
@jwt_required
def mobile_sync():
    """Two-way library sync.

    POST merges the device's library into the account and returns the merged
    server copy; GET just returns the server copy (first login / reinstall).
    """
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    if not _rate_ok(f"mobile-sync:{_safe_user(username)}", 120, 60):
        return _err("rate_limited", "Too many syncs. Try again shortly.", 429)

    body = request.get_json(silent=True) or {} if request.method == "POST" else {}
    if not isinstance(body, dict):
        body = {}
    pushed_events = 0
    m = _mongo()

    try:
        since = int(float(body.get("since") or 0))
    except (TypeError, ValueError):
        since = 0

    if request.method == "POST":
        # ---- liked: union ----
        client_liked = _dedupe_liked(
            [t for t in (_norm_track(x) for x in (body.get("liked") or [])) if t]
        )
        if client_liked:
            merged = _dedupe_liked(client_liked + _load_user_data(username)["liked"])
            _save_user_data(username, liked=merged[:_MAX_LIKED])

        # ---- playlists: union by id ----
        client_pls = body.get("playlists") or []
        if isinstance(client_pls, list) and client_pls:
            merged_pls = _merge_playlists(_load_user_data(username)["playlists"], client_pls)
            _save_user_data(username, playlists=merged_pls)

        # ---- events: append-only, through the recommender ----
        raw_events = body.get("events") or []
        if isinstance(raw_events, list) and raw_events:
            rows = [r for r in (_norm_event(e) for e in raw_events[:_MAX_PUSH_EVENTS]) if r]
            if rows:
                try:
                    a = _app()
                    for r in rows:
                        try:
                            a.log_event(username, r["type"], videoId=r["videoId"],
                                        title=r["title"], artist=r["artist"],
                                        thumbnail=r["thumbnail"], duration=r["duration"],
                                        position=r["position"], ts=r["ts"],
                                        playedAt=r["playedAt"])
                            pushed_events += 1
                        except Exception:
                            break
                    if pushed_events == 0 and m is not None:
                        pushed_events = m.mongo_append_events_bulk(username, rows)
                except Exception:
                    pushed_events = 0

        # ---- searches: union by query ----
        client_searches = body.get("searches") or []
        if isinstance(client_searches, list) and client_searches:
            try:
                a = _app()
                # Written through the website's own writer so searches.csv AND
                # Atlas both stay in sync (this deployment may be file-only).
                have = {
                    str(s.get("query") or "").strip().lower()
                    for s in (a.get_searches(username, limit=_MAX_SEARCHES) or [])
                    if isinstance(s, dict)
                }
                for s in client_searches[:_MAX_SEARCHES]:
                    if not isinstance(s, dict):
                        continue
                    q = str(s.get("query") or "").strip()[:120]
                    if not q or q.lower() in have:
                        continue
                    have.add(q.lower())
                    a.add_search(username, q)
            except Exception:
                pass

        # ---- rewind_read: union ----
        client_read = body.get("rewind_read") or []
        if isinstance(client_read, list) and client_read:
            try:
                a = _app()
                rs = a.load_rewind_read(username) or {}
                for pid in client_read[:200]:
                    rs[str(pid)] = True
                a.save_rewind_read(username, rs)
            except Exception:
                pass

        # ---- auto playlists: newest generatedAt wins ----
        client_auto = _norm_auto_playlists(body.get("auto_playlists") or [])
        if client_auto:
            stored = _load_auto_playlists(username)
            newest = max([p["generatedAt"] for p in stored + client_auto] or [0])
            by_key = {p["key"]: p for p in stored}
            for p in client_auto:
                cur = by_key.get(p["key"])
                if cur is None or p["generatedAt"] > cur["generatedAt"]:
                    by_key[p["key"]] = p
            merged_auto = sorted(by_key.values(), key=lambda p: p["generatedAt"], reverse=True)
            _save_auto_playlists(username, merged_auto[:6])

        # ---- display name ----
        _save_display_name(username, str(body.get("display_name") or ""))

    payload = _sync_payload(username, since)
    return jsonify({
        "success": True,
        "pushed_events": pushed_events,
        "data": payload,
    })


@mobile_api.route("/api/mobile/auto-playlists", methods=["GET", "POST"])
@jwt_required
def mobile_auto_playlists():
    """Playlists the app generates itself.

    GET  returns the stored copy, generating it on the fly the first time.
    POST ?refresh=1 regenerates from the account's own listening data.
    """
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    want_refresh = (request.method == "POST") or \
        (request.args.get("refresh") in ("1", "true"))
    stored = _load_auto_playlists(username)
    if want_refresh or not stored:
        try:
            fresh = _generate_auto_playlists(username)
        except Exception as e:
            if not stored:
                return _err("server", f"Couldn't build playlists: {str(e)[:120]}", 500)
            fresh = []
        if fresh:
            by_key = {p["key"]: p for p in stored}
            for p in fresh:
                by_key[p["key"]] = p
            stored = sorted(by_key.values(), key=lambda p: p["generatedAt"], reverse=True)[:6]
            _save_auto_playlists(username, stored)
    return jsonify({"playlists": stored, "generated_at": int(time.time() * 1000)})


@mobile_api.route("/api/mobile/auto-playlists/pin", methods=["POST"])
@jwt_required
def mobile_auto_playlists_pin():
    """Save one generated playlist as a permanent user playlist."""
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    d = request.get_json(silent=True) or {}
    key = str(d.get("key") or "")[:64]
    name = str(d.get("name") or "").strip()[:80]
    # The phone reuses its own playlist id when it already created the local
    # copy, so the two merge on sync instead of becoming duplicates.
    pid = str(d.get("id") or "").strip()[:64]
    stored = _load_auto_playlists(username)
    src = next((p for p in stored if p.get("key") == key), None)
    songs = _norm_auto_playlists([src])[0]["songs"] if src else \
        [t for t in (_norm_track(x) for x in (d.get("songs") or [])) if t]
    if not name:
        name = (src or {}).get("name") or "Playlist"
    if not songs:
        return _err("validation", "Nothing to save yet.", 400)
    if not pid:
        import uuid as _uuid
        pid = "pl_" + _uuid.uuid4().hex[:12]
    pl = {"id": pid, "name": name,
          "description": str(d.get("description") or "")[:300],
          "createdAt": int(time.time() * 1000), "tracks": songs, "songs": songs}
    pls = _load_user_data(username)["playlists"] or []
    # Upsert by id: pinning twice (retry, or a second device) must update the
    # playlist, not stack a second copy of it on top.
    at = next((i for i, p in enumerate(pls)
               if isinstance(p, dict) and p.get("id") == pid), -1)
    if at >= 0:
        pl["createdAt"] = pls[at].get("createdAt") or pl["createdAt"]
        pls[at] = pl
    else:
        pls.insert(0, pl)
    _save_user_data(username, playlists=pls[:_MAX_PLAYLISTS])
    return jsonify({"success": True, "playlist": pl}), 201


@mobile_api.route("/api/mobile/account-check", methods=["POST"])
@mobile_api.route("/api/mobile/account_check", methods=["POST"])
def mobile_account_check():
    """Does this username already have an account, and what's in it?

    Deliberately UNauthenticated, and deliberately counts-only: no titles, no
    artists, nothing that would leak someone's listening history to a stranger
    who guesses a username. It exists so the app can answer "is my library
    already in the cloud?" on the sign-in screen BEFORE the user types a
    password, so they know what they're signing in to.

    Rate-limited harder than the auth routes because it is open: 20/min per IP.
    A username enumeration oracle is worth preventing, and 20/min still lets a
    real person type normally.
    """
    ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
          or request.remote_addr or "unknown")
    if not _rate_ok(f"mobile-acct-check:{ip}", 20, 60):
        return _err("rate_limited", "Too many lookups. Try again shortly.", 429)

    d = request.get_json(silent=True) or {}
    username = str(d.get("username") or d.get("name") or "").strip()
    if not username or len(username) > 32:
        return _err("validation", "username is required")
    if _USERNAME_RE.match(username) is None:
        return _err("validation", "3-32 chars: letters, numbers, _ or -.")

    if _find_account(username) is None:
        return jsonify({"exists": False, "liked": 0, "playlists": 0,
                        "plays": 0, "auto_playlists": 0})

    data = _load_user_data(username)
    plays = 0
    m = _mongo()
    if m is not None:
        try:
            from src.mongo_store import get_db as _get_db
            plays = _get_db()["events"].count_documents(
                {"username_key": username.lower()})
        except Exception:
            plays = 0
    if plays == 0:
        try:
            plays = len(_app().read_user_events(username, limit=2000) or [])
        except Exception:
            plays = 0
    return jsonify({
        "exists": True,
        "liked": len(_dedupe_liked(data["liked"])),
        "playlists": len(data["playlists"] or []),
        "plays": int(plays),
        "auto_playlists": len(_load_auto_playlists(username)),
    })


@mobile_api.route("/api/mobile/profile", methods=["GET"])
@jwt_required
def mobile_profile():
    """Counts + top artists for the profile header."""
    username = request.mobile_user.get("sub", "")  # type: ignore[attr-defined]
    if _find_account(username) is None:
        return _err("unauthorized", "Account not found.", 401)
    data = _load_user_data(username)
    top_artists, top_songs = [], []
    m = _mongo()
    if m is not None:
        try:
            for row in m.mongo_top_songs(username, limit=5):
                t = _norm_track(row)
                if t:
                    top_songs.append(t)
        except Exception:
            pass
    try:
        a = _app()
        prof = a._build_taste_profile(username) or {}
        scored = sorted((prof.get("artist_scores") or {}).items(),
                        key=lambda kv: kv[1], reverse=True)[:5]
        for name, score in scored:
            if not name or score <= 0:
                continue
            try:
                img = (a.get_artist_info(name) or {}).get("image", "")
            except Exception:
                img = ""
            top_artists.append({"name": name, "plays": int(score), "image": img})
    except Exception:
        pass
    return jsonify({
        "user": _public_user(username),
        "counts": {
            "liked": len(data["liked"] or []),
            "playlists": len(data["playlists"] or []),
            "auto_playlists": len(_load_auto_playlists(username)),
        },
        "top_artists": top_artists,
        "top_songs": top_songs,
        "server_time": int(time.time() * 1000),
    })
