"""MongoDB Atlas store for user-profile data.

Primary persistent store for accounts + per-user profile artefacts
(profile.json, liked, history, searches, playlists, events, rewind_read).

Design:
- Enabled only when MONGODB_URI (or MONGO_URI / MONGODB_URL) is set.
  Never hardcode credentials; the Atlas connection string from the
  dashboard goes into the env var, e.g.:
    MONGODB_URI="mongodb+srv://<db_username>:<db_password>@hakbud.2p6sefa.mongodb.net/?appName=hakbud"
  URL-encode special chars in the password. Optional MONGODB_DB (default "musicfr").
- All helpers are best-effort: on any error they raise, and callers in
  app.py catch and fall back to the local file store. This keeps local dev
  and existing tests working with zero config.
- Schema: one doc per user in `users`, unbounded events in `events`.

users doc:
  {
    _id: <username.lower()>,
    username: <original case>,
    password: <scrypt hash; legacy plaintext auto-upgraded on next login>,
    profile: {liked, disliked, artist_affinity, genre_affinity, updated_at},
    liked: [...], history: [...], searches: [...], playlists: [...],
    rewind_read: {...}, updated_at: <epoch>
  }
events docs:
  { username_key, username, ts, type, videoId, title, artist, ... }
"""
import logging
import os
import time

log = logging.getLogger(__name__)

_client = None
_db = None

# Fail-fast circuit breaker: when Atlas is unreachable (bad creds, network
# down), every store call must NOT block ~5s on server selection — with
# dual read+write per request that would hang the whole server. After a
# failed connect, skip re-dialling for _COOLDOWN_SEC (reads fall back to
# local files instantly). A successful ping clears the breaker.
_last_connect_fail: float = 0.0
_COOLDOWN_SEC = 60.0
# Short timeout so the first failure is detected quickly, not after 30s.
_CONNECT_TIMEOUT_MS = 4000


def get_uri() -> str:
    return (
        os.environ.get("MONGODB_URI")
        or os.environ.get("MONGO_URI")
        or os.environ.get("MONGODB_URL")
        or ""
    ).strip().strip('"').strip("'")


def get_db_name() -> str:
    return (os.environ.get("MONGODB_DB") or "musicfr").strip() or "musicfr"


def mongo_enabled() -> bool:
    return bool(get_uri())


def get_db():
    """Lazy, cached MongoClient. Raises on failure (callers fall back).

    Fail-fast: while the breaker is tripped (recent connect failure),
    raises immediately without touching the network so requests never
    hang on an unreachable Atlas cluster.
    """
    global _client, _db, _last_connect_fail
    if _db is not None:
        return _db
    if _last_connect_fail and (time.time() - _last_connect_fail) < _COOLDOWN_SEC:
        raise RuntimeError("mongo cooldown: recent connect failure, using local fallback")
    try:
        from pymongo import MongoClient
    except ImportError as e:
        raise RuntimeError("pymongo not installed (pip install pymongo)") from e
    uri = get_uri()
    if not uri:
        raise RuntimeError("MONGODB_URI not set")
    try:
        # Pool sized for gunicorn threads (WEB_CONCURRENCY x WEB_THREADS):
        # threads block on sockets, so a modest pool is plenty; cap via
        # MONGO_MAX_POOL_SIZE (default 100) for big fleets.
        try:
            _pool_max = max(10, int(os.environ.get("MONGO_MAX_POOL_SIZE", "100") or 100))
        except Exception:
            _pool_max = 100
        _client = MongoClient(uri, serverSelectionTimeoutMS=_CONNECT_TIMEOUT_MS,
                              retryWrites=True, maxPoolSize=_pool_max,
                              minPoolSize=2, maxIdleTimeMS=60000)
        # Fail fast if unreachable / bad creds.
        _client.admin.command("ping")
        _db = _client[get_db_name()]
        _ensure_indexes(_db)
    except Exception:
        _last_connect_fail = time.time()
        try:
            if _client is not None:
                _client.close()
        except Exception:
            pass
        _client = None
        _db = None
        raise
    _last_connect_fail = 0.0
    return _db


def _ensure_indexes(db) -> None:
    try:
        db["events"].create_index([("username_key", 1), ("ts", -1)])
        db["events"].create_index([("ts", -1)])
    except Exception as e:
        log.warning("[mongo] index ensure failed: %s", e)


def reset_for_tests() -> None:
    """Clear cached client (used by tests)."""
    global _client, _db, _last_connect_fail
    try:
        if _client is not None:
            _client.close()
    except Exception:
        pass
    _client = None
    _db = None
    _last_connect_fail = 0.0


def breaker_tripped() -> bool:
    """True while connect retries are being skipped (for /healthz)."""
    return bool(_last_connect_fail and (time.time() - _last_connect_fail) < _COOLDOWN_SEC)


def ping() -> dict:
    """Health info for /healthz. Never raises, never leaks credentials."""
    if not mongo_enabled():
        return {"enabled": False}
    if breaker_tripped():
        return {"enabled": True, "ok": False, "error": "cooldown: recent connect failure",
                "cooldown": True}
    try:
        db = get_db()
        db.command("ping")
        return {"enabled": True, "ok": True, "db": get_db_name()}
    except Exception as e:
        # Scrub any chance of the URI/password leaking into the message.
        msg = str(e)[:200].replace(get_uri(), "<redacted>")
        return {"enabled": True, "ok": False, "error": msg}


# ---------------------------------------------------------------- accounts

def mongo_load_accounts() -> list:
    db = get_db()
    out = []
    for d in db["users"].find({"password": {"$exists": True}}, {"username": 1, "password": 1}):
        try:
            out.append({"username": d.get("username") or d.get("_id"), "password": d.get("password")})
        except Exception:
            continue
    return [a for a in out if a.get("username")]


def mongo_upsert_account(username: str, password: str) -> None:
    db = get_db()
    key = (username or "").lower()
    if not key:
        return
    db["users"].update_one(
        {"_id": key},
        {"$set": {"username": username, "password": password, "updated_at": int(time.time())},
         "$setOnInsert": {"created_at": int(time.time())}},
        upsert=True,
    )


def mongo_find_account(username: str):
    try:
        key = str(username or "").lower()
    except Exception:
        return None
    if not key:
        return None
    db = get_db()
    d = db["users"].find_one({"_id": key})
    if not d or "password" not in d:
        return None
    return {"username": d.get("username") or username, "password": d.get("password")}


# ---------------------------------------------------------------- generic user-doc helpers

def _user_doc(username: str) -> dict:
    db = get_db()
    d = db["users"].find_one({"_id": (username or "").lower()})
    return d or {}


def _save_user_fields(username: str, fields: dict) -> None:
    if not username:
        return
    db = get_db()
    key = username.lower()
    fields = dict(fields or {})
    fields["updated_at"] = int(time.time())
    db["users"].update_one(
        {"_id": key},
        {"$set": dict(fields, username=username),
         "$setOnInsert": {"created_at": int(time.time())}},
        upsert=True,
    )


# ---------------------------------------------------------------- profile.json

DEFAULT_PROFILE = {"liked": {}, "disliked": {}, "artist_affinity": {},
                   "genre_affinity": {}, "updated_at": 0}


def mongo_load_profile(username: str) -> dict | None:
    """Return profile dict or None if no mongo doc/field (caller falls back)."""
    d = _user_doc(username)
    if not d or "profile" not in d:
        return None
    p = d.get("profile") or {}
    if not isinstance(p, dict):
        return None
    out = dict(DEFAULT_PROFILE)
    out.update(p)
    out.setdefault("liked", {})
    out.setdefault("disliked", {})
    out.setdefault("artist_affinity", {})
    out.setdefault("genre_affinity", {})
    out.setdefault("updated_at", 0)
    return out


def mongo_save_profile(username: str, profile: dict) -> None:
    _save_user_fields(username, {"profile": profile})


# ---------------------------------------------------------------- liked

def mongo_get_liked(username: str) -> list | None:
    d = _user_doc(username)
    if not d or "liked" not in d:
        return None
    v = d.get("liked")
    return list(v) if isinstance(v, list) else None


def mongo_set_liked(username: str, rows: list) -> None:
    _save_user_fields(username, {"liked": list(rows or [])})


def _atomic_user_update(username: str, update: dict) -> None:
    """Apply atomic array operators to the user document.

    Whole-array `$set` from a local CSV lets one device silently overwrite
    changes made by another device or worker. Atomic operators keep every
    client's liked/history/search edits intact.
    """
    if not username:
        return
    db = get_db()
    upd = {}
    for k, v in (update or {}).items():
        upd[k] = dict(v) if isinstance(v, dict) else v
    setdoc = upd.get("$set", {})
    setdoc["updated_at"] = int(time.time())
    upd["$set"] = setdoc
    oninsert = upd.get("$setOnInsert", {})
    oninsert.setdefault("created_at", int(time.time()))
    oninsert.setdefault("username", username)
    upd["$setOnInsert"] = oninsert
    db["users"].update_one({"_id": username.lower()}, upd, upsert=True)


def mongo_add_liked(username: str, row: dict) -> None:
    """Add a liked track once, without rewriting the whole array."""
    if not row or not row.get("videoId"):
        return
    _atomic_user_update(username, {"$addToSet": {"liked": dict(row)}})


def mongo_remove_liked(username: str, video_id: str) -> None:
    if not video_id:
        return
    _atomic_user_update(username, {"$pull": {"liked": {"videoId": video_id}}})


# ---------------------------------------------------------------- history

def mongo_get_history(username: str, limit: int = 2000) -> list | None:
    d = _user_doc(username)
    if not d or "history" not in d:
        return None
    v = d.get("history")
    if not isinstance(v, list):
        return None
    return list(v)[:limit]


def mongo_set_history(username: str, rows: list) -> None:
    _save_user_fields(username, {"history": list(rows or [])})


def mongo_push_history(username: str, row: dict, cap: int = 2000) -> None:
    """Append one play without losing concurrent appends from other devices."""
    if not row:
        return
    _atomic_user_update(username, {
        "$push": {"history": {"$each": [dict(row)], "$slice": -max(1, int(cap))}}
    })


# ---------------------------------------------------------------- searches

def mongo_get_searches(username: str, limit: int = 500) -> list | None:
    d = _user_doc(username)
    if not d or "searches" not in d:
        return None
    v = d.get("searches")
    if not isinstance(v, list):
        return None
    return list(v)[:limit]


def mongo_set_searches(username: str, rows: list) -> None:
    _save_user_fields(username, {"searches": list(rows or [])})


def mongo_push_search(username: str, row: dict, cap: int = 500) -> None:
    _atomic_user_update(username, {
        "$push": {"searches": {"$each": [dict(row)], "$slice": -max(1, int(cap))}}
    })


# ---------------------------------------------------------------- playlists

def mongo_load_playlists(username: str) -> list | None:
    d = _user_doc(username)
    if not d or "playlists" not in d:
        return None
    v = d.get("playlists")
    return list(v) if isinstance(v, list) else None


def mongo_save_playlists(username: str, playlists: list) -> None:
    _save_user_fields(username, {"playlists": list(playlists or [])})


# ---------------------------------------------------------------- rewind_read

def mongo_load_rewind_read(username: str) -> dict | None:
    d = _user_doc(username)
    if not d or "rewind_read" not in d:
        return None
    v = d.get("rewind_read")
    return dict(v) if isinstance(v, dict) else None


def mongo_save_rewind_read(username: str, data: dict) -> None:
    _save_user_fields(username, {"rewind_read": dict(data or {})})


# ---------------------------------------------------------------- auto playlists
# Playlists the APP generates itself (most-listened, popular, because-you-played).
# Stored server-side so they follow an online account across phones and survive
# an app reinstall exactly like liked songs do.

def mongo_get_auto_playlists(username: str) -> list | None:
    d = _user_doc(username)
    if not d or "auto_playlists" not in d:
        return None
    v = d.get("auto_playlists")
    return list(v) if isinstance(v, list) else None


def mongo_save_auto_playlists(username: str, playlists: list) -> None:
    _save_user_fields(username, {"auto_playlists": list(playlists or [])})


def mongo_get_display_name(username: str) -> str:
    d = _user_doc(username) or {}
    return str(d.get("display_name") or "")


def mongo_save_display_name(username: str, name: str) -> None:
    _save_user_fields(username, {"display_name": str(name or "")[:32]})


# ---------------------------------------------------------------- events

def mongo_append_event(username: str, event: dict) -> None:
    db = get_db()
    doc = dict(event or {})
    doc.update({
        "username_key": (username or "").lower(),
        "username": username,
        "ts": int(doc.get("ts") or time.time()),
    })
    db["events"].insert_one(doc)


def mongo_read_events(username: str, limit: int = 500) -> list | None:
    """Newest-first, like read_user_events. None = no mongo data (fall back)."""
    db = get_db()
    # Distinguish "mongo reachable but user has no events" (return []) from
    # unreachable (raise -> caller falls back). An empty list is valid.
    cur = db["events"].find(
        {"username_key": (username or "").lower()},
        {"_id": 0},
    ).sort("ts", -1).limit(int(limit or 500))
    try:
        rows = list(cur)
    except Exception:
        raise
    # If the users doc doesn't exist either, treat as no-mongo-data so the
    # file store remains authoritative for never-migrated users.
    if not rows:
        d = db["users"].find_one({"_id": (username or "").lower()}, {"_id": 1})
        if not d:
            return None
    return rows


def mongo_list_usernames() -> list:
    """All usernames known to Atlas (for SQLite backfill on fresh deploys)."""
    db = get_db()
    out = []
    for d in db["users"].find({}, {"username": 1}):
        name = d.get("username") or d.get("_id")
        if name:
            out.append(name)
    # Also include users that only have events (edge case).
    try:
        for name in db["events"].distinct("username"):
            if name and name not in out:
                out.append(name)
    except Exception:
        pass
    return out


def mongo_read_events_oldest(username: str, limit: int = 2000) -> list:
    """Oldest-first events for backfill. Returns [] on no data."""
    db = get_db()
    cur = db["events"].find(
        {"username_key": (username or "").lower()},
        {"_id": 0},
    ).sort("ts", 1).limit(int(limit or 2000))
    return list(cur)


# ---------------------------------------------------------------- aggregates
# "Most listened" / "Popular" WITHOUT the SQLite cache.
#
# The website's recommender keeps song_stats in a local SQLite file, which is a
# per-host derived cache: on a free Render instance it starts empty on every
# cold deploy. These two pipelines compute the same numbers straight from the
# `events` collection, so an online account's "On repeat" playlist is real
# immediately after a reinstall instead of after a week of listens.

def _agg_top(db, match: dict, limit: int) -> list:
    """Group events by videoId. Same scoring as app.py song_stats:
    plays + 2*completes + 2*likes, skips penalised."""
    pipeline = [
        {"$match": match},
        {"$group": {
            "_id": "$videoId",
            "title": {"$last": "$title"},
            "artist": {"$last": "$artist"},
            "thumbnail": {"$last": "$thumbnail"},
            "duration": {"$last": "$duration"},
            "plays": {"$sum": 1},
            "completes": {"$sum": {"$cond": [{"$eq": ["$type", "complete"]}, 1, 0]}},
            "skips": {"$sum": {"$cond": [{"$eq": ["$type", "skip"]}, 1, 0]}},
            "likes": {"$sum": {"$cond": [{"$eq": ["$type", "like"]}, 1, 0]}},
            "last_ts": {"$max": "$ts"},
        }},
        {"$match": {"_id": {"$nin": [None, ""]}}},
        {"$addFields": {
            "videoId": "$_id",
            "score": {
                "$add": [
                    "$plays",
                    {"$multiply": [2, "$completes"]},
                    {"$multiply": [2, "$likes"]},
                    {"$multiply": [-1, "$skips"]},
                ]
            },
        }},
        {"$sort": {"score": -1, "last_ts": -1}},
        {"$limit": int(limit or 20)},
        {"$project": {
            "_id": 0, "videoId": 1, "title": 1, "artist": 1, "thumbnail": 1,
            "duration": 1, "score": 1, "plays": 1, "last_ts": 1,
        }},
    ]
    try:
        return list(db["events"].aggregate(pipeline, allowDiskUse=True))
    except Exception:
        return []


def mongo_top_songs(username: str, limit: int = 20, since_ts: int = 0) -> list:
    """Most-listened songs for ONE user, from Atlas (durable across reinstalls)."""
    match = {"username_key": (username or "").lower(), "videoId": {"$nin": [None, ""]}}
    if since_ts:
        match["ts"] = {"$gte": int(since_ts)}
    return _agg_top(get_db(), match, limit)


def mongo_popular_songs(limit: int = 20, exclude: set | None = None) -> list:
    """Popular songs across ALL users (the app's "Popular picks" auto playlist)."""
    match = {"videoId": {"$nin": [None, ""]}}
    if exclude:
        ex = [e for e in exclude if e]
        if ex:
            match["videoId"] = {"$nin": ex}
    return _agg_top(get_db(), match, limit)


def mongo_append_events_bulk(username: str, events: list) -> int:
    """Insert a batch of play/like events. Returns rows written (0 on any
    failure) — the client only advances its push watermark on a success, so a
    partial write is retried rather than silently dropped."""
    rows = []
    key = (username or "").lower()
    now = int(time.time())
    for ev in (events or []):
        if not isinstance(ev, dict):
            continue
        vid = str(ev.get("videoId") or ev.get("trackId") or "").strip()
        if not vid:
            continue
        doc = dict(ev)
        doc.pop("_id", None)
        try:
            played_at = int(float(doc.get("playedAt") or 0))
        except (TypeError, ValueError):
            played_at = 0
        doc.update({
            "username_key": key,
            "username": username,
            "videoId": vid,
            "type": str(doc.get("type") or "play")[:16],
            "title": str(doc.get("title") or "")[:200],
            "artist": str(doc.get("artist") or "")[:200],
            # ts is epoch SECONDS (matches log_event/mongo_append_event).
            "ts": int(played_at / 1000) if played_at > 10_000_000_000 else int(doc.get("ts") or now),
            "position": float(doc.get("position") or doc.get("durationPlayed") or 0),
            "duration": float(doc.get("duration") or 0),
        })
        rows.append(doc)
    if not rows:
        return 0
    get_db()["events"].insert_many(rows, ordered=False)
    return len(rows)
