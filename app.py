from flask import Flask, render_template, request, jsonify, redirect, session, send_from_directory, Response
import concurrent.futures as _futures
import csv
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict, OrderedDict
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import time

try:
    from werkzeug.security import generate_password_hash, check_password_hash
    _HAS_PW_HASH = True
except ImportError:  # pragma: no cover — werkzeug ships with Flask
    generate_password_hash = None  # type: ignore
    check_password_hash = None  # type: ignore
    _HAS_PW_HASH = False

# Load local .env for dev convenience (Render uses real env vars instead).
# Guarded: works with or without python-dotenv installed.
try:
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except Exception:
    pass

# This server is metadata-only.
# - No yt-dlp, no googlevideo fetching, no audio bytes are served.
# - Websites play audio via the YouTube IFrame API (client-side).
# - The Android app uses its own on-device extractor.
# - Search, home, radio-mix, playlists, and history are metadata-only endpoints.

try:
    from ytmusicapi import YTMusic
    _ytmusic = YTMusic()
    print("[ytmusic] YouTube Music API ready")
except Exception as _e:
    _ytmusic = None
    print("[ytmusic] not available:", _e)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-to-a-random-secret-key")
if app.secret_key == "change-this-to-a-random-secret-key":
    # Sessions would be forgeable with the public default. Local dev is
    # fine; production (Render) must set SECRET_KEY (render.yaml generates one).
    if os.environ.get("RENDER"):
        app.logger.warning("SECRET_KEY is the insecure default on a production host!")
    else:
        print("[security] using default SECRET_KEY (dev only — set SECRET_KEY in prod)")
# Persistent login ("remember me"): Flask session cookie survives browser
# restarts for 30 days so Chrome/Edge password + session both persist.
# The login form also uses real <form> + autocomplete attributes so the
# browser password manager offers to save credentials.
app.permanent_session_lifetime = timedelta(days=30)
# LOAD_TEST_MODE=1 disables rate limiting for load tests. Never set in prod.
LOAD_TEST_MODE = os.environ.get("LOAD_TEST_MODE") == "1"
if LOAD_TEST_MODE:
    app.logger.warning("LOAD_TEST_MODE=1 — rate limiting DISABLED. Do not use in production.")
_BEHIND_HTTPS = bool(os.environ.get("RENDER") or os.environ.get("COOKIE_SECURE") == "1")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_BEHIND_HTTPS,  # True on Render (HTTPS), False locally
)

# Mobile JWT APIs (additive — website session routes unchanged).
# Blueprint lives in src/mobile_api.py; guarded so a bad import never
# breaks the website boot.
try:
    from src.mobile_api import mobile_api as _mobile_api
    app.register_blueprint(_mobile_api)
except Exception as _mobile_e:
    print("[mobile_api] not wired:", _mobile_e)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(BASE_DIR, "templates", "accounts.json")
USERS_FOLDER  = os.path.join(BASE_DIR, "users")
RENDERER_DIR  = os.path.join(BASE_DIR, "src", "renderer")
UPLOAD_DIR    = os.path.join(BASE_DIR, "img upload")
DATA_DIR      = os.path.join(BASE_DIR, "data")

os.makedirs(USERS_FOLDER, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)
if not os.path.exists(ACCOUNTS_FILE):
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump([], f, indent=4)

# =========================================================
# MongoDB Atlas (user-profile persistent store)
# =========================================================
# Enabled when MONGODB_URI is set, e.g.:
#   MONGODB_URI="mongodb+srv://<db_username>:<db_password>@hakbud.2p6sefa.mongodb.net/?appName=hakbud"
# All user-profile reads/writes below use Mongo as primary and mirror to
# the local file store (fallback when Mongo is unset/unreachable, so local
# dev + tests keep working with zero config). See src/mongo_store.py.
try:
    import sys as _mongo_sys
    _mongo_base = os.path.join(BASE_DIR, "src")
    if _mongo_base not in _mongo_sys.path:
        _mongo_sys.path.insert(0, os.path.join(BASE_DIR))
    from src import mongo_store as _mongo
except Exception as _mongo_e:
    _mongo = None
    print("[mongo] store module not available:", _mongo_e)

try:
    from src import shared_cache as _shared
except Exception as _shared_e:
    _shared = None
    print("[shared] cache module not available:", _shared_e)


def _use_shared() -> bool:
    try:
        return _shared is not None and _shared.shared_available()
    except Exception:
        return False


def _use_mongo() -> bool:
    try:
        return _mongo is not None and _mongo.mongo_enabled()
    except Exception:
        return False


def _log_mongo_status_once() -> None:
    try:
        if _use_mongo():
            info = _mongo.ping()
            if info.get("ok"):
                print(f"[mongo] Atlas connected (db={info.get('db')})")
            else:
                print(f"[mongo] Atlas configured but unreachable: {info.get('error')}")
        else:
            print("[mongo] disabled (set MONGODB_URI to enable Atlas user-profile store)")
    except Exception as e:
        print("[mongo] status check failed:", e)

# =========================================================
# Recommender infra: paths, caches, rate limiting
# =========================================================
REC_DB_PATH = os.path.join(DATA_DIR, "recommender.db")
REC_META_LOCK = os.path.join(DATA_DIR, ".recommender_migrated.lock")
_YT_SEMAPHORE = threading.Semaphore(3)
_YT_CACHE: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}
_YT_CACHE_TTL = 15 * 60
_YT_CACHE_LOCK = threading.Lock()
_HOME_CACHE: Dict[str, Tuple[float, float, Any]] = {}
_HOME_CACHE_TTL = 15 * 60
_HOME_STALE_TTL = 30 * 60
_HOME_CACHE_LOCK = threading.Lock()
_HOME_REFRESHING: set = set()


def _invalidate_user_caches(username: str) -> None:
    """Drop local + shared home caches after a user-data mutation."""
    try:
        with _HOME_CACHE_LOCK:
            _HOME_CACHE.pop(username, None)
    except Exception:
        pass
    try:
        if _use_shared():
            _shared.shared_delete("home:v1:" + str(username))
    except Exception:
        pass


    # Search singleflight: concurrent identical queries share one fetch
    # instead of each running its own ytmusic call.
_SEARCH_INFLIGHT: Dict[str, Dict[str, Any]] = {}
_SEARCH_INFLIGHT_LOCK = threading.Lock()
_YTMUSIC_TIMEOUT = 8


def _yt_cached(key: Tuple[Any, ...], fn):
    """In-memory TTL cache for YTMusic calls. Key = (func_name, args)."""
    now = time.time()
    with _YT_CACHE_LOCK:
        hit = _YT_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    with _YT_SEMAPHORE:
        try:
            val = fn()
        except Exception as e:
            app.logger.warning("[rec] ytmusic call failed %s: %s", key, e)
            raise
    with _YT_CACHE_LOCK:
        _YT_CACHE[key] = (now + _YT_CACHE_TTL, val)
    return val


# ---------- tiny TTL cache (search results, song metadata) ----------
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()

def _cache_get(key):
    with _CACHE_LOCK:
        v = _CACHE.get(key)
        if not v:
            return None
        val, exp = v
        if exp < time.time():
            _CACHE.pop(key, None)
            return None
        _CACHE.move_to_end(key)
        return val

def _cache_set(key, val, ttl=900):
    with _CACHE_LOCK:
        _CACHE[key] = (val, time.time() + ttl)
        if len(_CACHE) > 500:
            _CACHE.popitem(last=False)

# ---------- title/artist normalisation ----------
_JUNK_WORDS = (
    "cover", "remix", "karaoke", "instrumental", "sped up", "slowed",
    "nightcore", "8d", "reverb", "lyric", "lyrics", "live", "concert",
    "reaction", "mashup", "tribute", "parody", "ai cover", "edit",
)

def _norm(s: str) -> str:
    """Lowercase, strip punctuation and bracketed junk."""
    if not s:
        return ""
    s = str(s).lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)      # (Official Video) [HD] ...
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def _is_junk_version(title: str) -> bool:
    t = (title or "").lower()
    return any(w in t for w in _JUNK_WORDS)


# ---------- artist canonicalisation (same singer, different spelling) ----------
# image.png bug: "Mohammed Irfan" / "MOHAMMED IRFAN" / "Mohammad Irfan" /
# "Mohd. Irfan" are the same singer, but _norm() keeps them distinct so the
# per-artist cap (max 2), the same-artist demotion and the xa exclusions all
# missed — the queue filled with 7+ tracks from one artist family.
# _canon_artist() maps those variants to one key so diversity / exclusion /
# ranking treat them as ONE artist.
_CANON_TOKEN_MAP = {
    "mohammad": "mohammed",
    "mohd": "mohammed",
    "mhd": "mohammed",
    "md": "mohammed",
    "mohamed": "mohammed",
    "muhammad": "mohammed",
}
_FEAT_SPLIT_RE = re.compile(
    r"\s+(?:feat\.?|ft\.?|featuring|with|vs\.?|x|&|and)\s+|[,/+;|&]",
    re.IGNORECASE,
)


def _canon_artist(name: str) -> str:
    """Canonical artist key: main artist only, abbreviations expanded."""
    n = _norm(name)
    if not n:
        return ""
    # "Arijit Singh feat. Neha" -> "arijit singh" (main artist only)
    try:
        n = _FEAT_SPLIT_RE.split(n, maxsplit=1)[0].strip()
    except TypeError:  # very old Python without maxsplit kw
        n = _FEAT_SPLIT_RE.split(n)[0].strip()
    if not n:
        return ""
    toks = [_CANON_TOKEN_MAP.get(t, t) for t in n.split()]
    # drop stray single-LETTER initials ("a r rahman" -> "rahman"); keep
    # digits so "Fresh Artist 0" stays distinct from "Fresh Artist 1".
    toks = [t for t in toks if len(t) > 1 or not t.isalpha() or len(toks) == 1]
    return re.sub(r"\s+", " ", " ".join(toks)).strip()


# ---------- compilation-channel detection (never show as "artist") ----------
# Bug: Up Next showed artist = YouTube channel names like "Best Songs 2023",
# "Mega Hit Mix", "Top Hits" instead of the real singer (Weeknd, Dua Lipa,
# Honey Singh...). Those names leak in when code falls back to author/channel
# for tracks whose artists array is empty (compilation uploads, mixes,
# chart-video shapes). They also pollute song_stats/cooccurrence globally so
# all 300 users see the same junk. Real singers never look like this.
_CHANNEL_ARTIST_SUBSTRINGS = (
    "best songs", "mega hit", "top hit", "hit mix", "party mix", "dj mix",
    "nonstop", "jukebox", "compilation", "playlist", "collection",
    "all songs", "audio jukebox", "video jukebox", "back to back",
    "superhits", "super hits", "evergreen", "romantic songs", "sad songs",
    "punjabi songs", "hindi songs", "tamil songs", "telugu songs",
    "music channel", "music world", "music zone", "music club",
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def _is_channel_artist(name: str) -> bool:
    """True if `name` looks like a YouTube compilation channel, not a singer."""
    if not name:
        return True
    n = str(name).strip()
    if not n or n.lower() in ("unknown artist", "unknown", "various artists",
                              "various", "youtube", "youtube music"):
        return True
    low = n.lower()
    for sub in _CHANNEL_ARTIST_SUBSTRINGS:
        if sub in low:
            return True
    # whole-word "mix"/"hits"/"songs" + a year number = compilation channel
    # ("Mega Hit Mix", "Best Songs 2023", "Top Hits 2024"). Real singers
    # (The Weeknd, Billie Eilish, Dua Lipa, Honey Singh) never match.
    words = set(re.sub(r"[^a-z0-9\s]", " ", low).split())
    if words & {"mix", "megamix", "mashup"}:
        return True
    if _YEAR_RE.search(n) and words & {"songs", "song", "hits", "hit", "mix", "best", "top", "new"}:
        return True
    return False


def _clean_artist_name(name: str) -> str:
    """Real singer name, or "" when the value is a channel/compilation.

    Strips auto-generated suffixes: "The Weeknd - Topic" -> "The Weeknd",
    "DuaLipaVEVO" stays (real artist channel). Compilation channels return "".
    """
    if not name:
        return ""
    n = str(name).strip()
    # "Artist - Topic" auto-generated channels are the real artist
    if re.search(r"\s+-\s*topic\s*$", n, re.IGNORECASE):
        n = re.sub(r"\s+-\s*topic\s*$", "", n, flags=re.IGNORECASE).strip()
    if not n or _is_channel_artist(n):
        return ""
    return n


# ---------- compilation-title detection (never recommend playlists as songs) --
# Bug: Up Next showed entries like "Top 100 Songs 2026 (Billboard 2026 Top 100
# & Top Hits)" — those are playlist/compilation uploads, not songs. YT and
# Spotify autoplay real songs by real singers, never chart compilations.
# Real song titles never look like this.
_COMPILATION_TITLE_SUBSTRINGS = (
    "top 100", "top100", "top 50", "top50", "top 10", "top10",
    "billboard", "top hits", "tophits", "hit songs", "hits songs",
    "best songs", "new songs", "latest songs", "hindi songs",
    "punjabi songs", "tamil songs", "telugu songs",
    "compilation", "playlist", "jukebox", "nonstop",
    "back to back", "all songs", "audio jukebox", "video jukebox",
    "superhits", "super hits", "evergreen", "romantic songs", "sad songs",
    "collection", "dj mix",
)
_COMPILATION_TITLE_WORDS = frozenset(
    {"playlist", "compilation", "nonstop", "jukebox", "mixtape"})
_HOURS_RE = re.compile(r"\b\d+\s*(hour|hours|hr|hrs|min|minutes)\b")


def _is_compilation_title(title: str) -> bool:
    """True if `title` is a playlist/chart-compilation upload, not a song."""
    if not title:
        return False
    t = str(title)
    low = t.lower()
    for sub in _COMPILATION_TITLE_SUBSTRINGS:
        if sub in low:
            return True
    words = set(re.sub(r"[^a-z0-9\s]", " ", low).split())
    if words & _COMPILATION_TITLE_WORDS:
        return True
    # "Mega Mix 2024", "Party Mix", "3 Hour Mix" — whole-word mix plus a
    # compilation marker. Bare "mix" alone is not enough (rare real titles).
    if "mix" in words or "megamix" in words or "mashup" in words:
        if _YEAR_RE.search(t) or (words & {"top", "best", "hits", "hit",
                                           "songs", "song", "dj", "party",
                                           "hour", "hours", "nonstop",
                                           "collection", "playlist"}):
            return True
    if _HOURS_RE.search(low) and words & {"mix", "compilation", "playlist",
                                          "songs", "hits", "music", "hits"}:
        return True
    # year + two chart words ("Top 100 Songs 2026") — a real song never does this
    if _YEAR_RE.search(t):
        hits = words & {"songs", "song", "hits", "hit", "top", "best",
                        "billboard", "latest", "new", "100", "50", "10"}
        if len(hits) >= 2:
            return True
    return False


# ---------- radio-mix song-only gate (videoType + junk patterns) --------------
# Root cause of playlist/album rows in Up Next: get_watch_playlist() returns a
# HETEROGENEOUS mix — real songs (MUSIC_VIDEO_TYPE_ATV/OMV) alongside albums,
# playlists and UGC uploads. Only songs may enter the radio pool.
_REAL_SONG_TYPES = frozenset({"MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"})

_JUNK_ARTIST_PATTERN = re.compile(
    r"\b(top\s+(hits?|songs?|singers?|music)|popular\s+songs?|"
    r"best\s+(music|songs?)|trending\s+music|non[- ]?stop|jukebox|"
    r"playlist|compilation|megamix|mixtape|dj\s+mix|remix\s+collection|"
    r"full\s+album)\b",
    re.IGNORECASE,
)

_JUNK_TITLE_PATTERN = re.compile(
    r"(top\s+hits?|best\s+(english\s+)?songs?|new\s+popular\s+songs?|"
    r"trending\s+music|non[- ]?stop|full\s+album|jukebox|"
    r"\d{4}\s+(best|top|hits)|\bmix\b|\bplaylist\b|\bmegamix\b)",
    re.IGNORECASE,
)


def _artist_name(t: Dict[str, Any]) -> str:
    """First artists[] entry, else the plain artist field."""
    artists = (t or {}).get("artists") or []
    if artists and isinstance(artists[0], dict) and artists[0].get("name"):
        return str(artists[0].get("name") or "")
    return str((t or {}).get("artist") or "")


def _is_junk_artist(name: str) -> bool:
    """True for compilation-channel style artist/album names.

    Conservative on purpose: bare "DJ <name>" does NOT match (real DJs
    exist) — only compilation phrases do. Channel-like names are already
    covered by _is_channel_artist(); this is the second net.
    """
    if not name:
        return True
    return bool(_JUNK_ARTIST_PATTERN.search(str(name)))


def _is_junk_title(title: str) -> bool:
    """True for playlist/album-style titles ("Top Hits 8", "90's Flash Back
    Hits", "Top Hits 2026 Best English Songs..."). Superset of
    _is_compilation_title() with bare-mix / full-album / year patterns."""
    if not title:
        return False
    t = str(title)
    if _is_compilation_title(t):
        return True
    low = t.lower()
    # "90's Flash Back Hits" — flashback + chart words. A real song named
    # just "Flashback(s)" (no chart words) is left alone.
    if "flashback" in low or "flash back" in low:
        words = set(re.sub(r"[^a-z0-9\s]", " ", low).split())
        if words & {"hits", "hit", "mix", "collection", "playlist",
                    "nonstop", "top", "best", "megamix"}:
            return True
    return bool(_JUNK_TITLE_PATTERN.search(t))


def _is_real_song(track: Dict[str, Any]) -> bool:
    """Accept only actual playable songs from heterogeneous API responses.

    - videoType present (watch playlist): only ATV (audio track video) and
      OMV (official music video). Albums / playlists / UGC are rejected.
    - videoType absent (artist tops, related sections, search results): those
      sources only yield songs, so accept when the artist is a real singer
      (rejects compilation channels that slip through without a videoType).
    """
    if not isinstance(track, dict):
        return False
    if not track.get("videoId"):
        return False
    vt = str(track.get("videoType") or "").upper()
    if vt:
        return vt in _REAL_SONG_TYPES
    name = _artist_name(track)
    return bool(_clean_artist_name(name)) and not _is_junk_artist(name)


# ---------- language detection (script + roman lexicon, no API calls) ------
# YouTube Music gives no language field, so radio guesses it from title +
# artist text. Indic scripts decide instantly; most Indian tracks are
# Roman-script ("Tum Hi Ho" / Arijit Singh), so a word lexicon catches
# those — without it they read as English and the language journey leaks.
# Whole-word matching only ("kanye" never equals "ye"); English contraction
# fragments ("ve", "re", "ll" from I've/don't) are excluded. Strong words
# decide alone (2pts); weak words need a pair (1pt each, threshold 2).
_LANG_SCRIPT_RANGES = (
    ("hindi", 0x0900, 0x097F),      # Devanagari (Hindi/Marathi)
    ("bengali", 0x0980, 0x09FF),
    ("punjabi", 0x0A00, 0x0A7F),    # Gurmukhi
    ("gujarati", 0x0A80, 0x0AFF),
    ("tamil", 0x0B80, 0x0BFF),
    ("telugu", 0x0C00, 0x0C7F),
    ("kannada", 0x0C80, 0x0CFF),
    ("malayalam", 0x0D00, 0x0D7F),
)

_ROMAN_STRONG: Dict[str, frozenset] = {
    "hindi": frozenset(
        "tum tumhe tumne tujhe tujhse mujhe mujhse humein hamari tumhare tumhara tumhari "
        "pyaar pyar mohabbat ishq sanam dard judaa judai bewafa wafa zindagi khwab khwabon "
        "baarish yaadein yaadon intezaar chahat arzoo aarzoo mehboob deewana deewani dhadkan "
        "dil mere meri mera tere teri tera apna apni apne saath saathiya piya saiyaan saiyan "
        "sajan sajna balam goriya goriye chandni chanda raatein raaton subah shaam mausam dhun "
        "naghma tarana qawwali ghazal sufi bhajan kirtan kesariya naina naino nain akhiyan ankhiyan "
        "jhumka jhumke dulhan dulha mehandi mehndi baraat baraati dhol dholna morni "
        "rab maula allah khuda fanaa junoon mastani sajda sajde rani "
        "arijit atif rahat jubin".split()
    ),
    "punjabi": frozenset(
        "soniye soneya mahiya mahi kudi kudiye kudiyan munda mundiya gabru patola jatti jatt "
        "sardar pendu pind chak balle nachdi nachde nachna nach gallan gall yaaran yaara sohniye "
        "heer heeriye ranjha channa kamleya pasoori bijlee bijli lagdi bhangra giddha "
        "diljit dhillon aujla shubh ammy sidhu".split()
    ),
    "tamil": frozenset(
        "kadhal kaadhal ullam uyire uyir nenjam nenjil kanave kanavil vazhka vazhkai vanakkam "
        "illai illa enna unna unnai aval avan naan pogiren pogattum sandhosham santhosham "
        "isai paadal paattu kutty thala chozhan anirudh yuvan harris dhanush".split()
    ),
    "telugu": frozenset(
        "prema prematho manasu manasa hrudayam cheliya cheli ninnu nenu nuvvu raava kalalu "
        "jeevitham paata andham andala gundelo gunde oohalu chinni bangaram dsp thaman keeravani".split()
    ),
    "bengali": frozenset(
        "bhalobasa bhalobashi tumi tomake tomay amake shopno shopner jibon jiboner brishti "
        "hridoy hridoye esho bhalo moner gaaner gaan premer chokhe chokh priyo rupam".split()
    ),
    "malayalam": frozenset(
        "sneham ninne enne njan ente mazha kinavu pranayam mizhikal ambili hridayam".split()
    ),
    "spanish": frozenset(
        "despacito baila bailando amor amores quiero quieres corazon fiesta dale fuego vida "
        "noche noches beso besos lento lenta mueve chica chico mami papi sol danza gasolina "
        "suave bonita hermosa miamor senorita shakira enrique balvin ozuna karol maluma "
        "yankee rosalia rauw".split()
    ),
}
_ROMAN_WEAK: Dict[str, frozenset] = {
    "hindi": frozenset("geet sangeet sur taal ankh baraat shaadi dulhan lehenga chunari dupatta holi diwali rabba".split()),
    "punjabi": frozenset("desi mela sohna changa".split()),
    "telugu": frozenset("amma".split()),
}
# English contraction fragments + noise tokens: never language evidence.
_ROMAN_SKIP = frozenset({"ve", "re", "ll", "d", "m", "s", "t", "don", "ain", "ya"})


def _detect_lang(*texts: str) -> str:
    """Guess song language: Indic scripts first, then roman lexicon.

    'english' = Latin script with no Indic markers. 'other' = empty/nonalpha.
    """
    seen_latin = False
    for text in texts:
        for ch in str(text or ""):
            o = ord(ch)
            if o < 128:
                if ch.isalpha():
                    seen_latin = True
                continue
            for lang, lo, hi in _LANG_SCRIPT_RANGES:
                if lo <= o <= hi:
                    return lang
            # other non-Latin script (Arabic, Cyrillic, CJK, ...): keep scanning
            # an Indic script so mixed titles still resolve correctly
    if not seen_latin:
        return "other"
    words = [w for w in re.sub(r"[^a-z0-9\s]", " ", " ".join(
        str(t or "") for t in texts).lower()).split()
        if len(w) > 1 and w not in _ROMAN_SKIP]
    if words:
        best, best_score = "", 0
        for lang, strong in _ROMAN_STRONG.items():
            s = 2 * sum(1 for w in words if w in strong)
            weak = _ROMAN_WEAK.get(lang)
            if weak:
                s += sum(1 for w in words if w in weak)
            if s >= 2 and s > best_score:
                best, best_score = lang, s
        if best:
            return best
    return "english"

def _same_song(a: dict, b: dict) -> bool:
    """True if two track dicts look like the same recording."""
    if a.get("videoId") and a["videoId"] == b.get("videoId"):
        return True
    return _norm(a.get("title")) == _norm(b.get("title")) and \
           _canon_artist(a.get("artist")) == _canon_artist(b.get("artist"))


def _atomic_write_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        app.logger.warning("[rec] atomic write failed %s: %s", path, e)

def yt_thumb(vid: str) -> str:
    """16:9 thumbnail without pillar bars (mqdefault 320x180, not hqdefault 4:3)."""
    return f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg"

# ---------- lightweight per-IP rate limiter (flask-limiter equivalent) ----------
# No new dependency: sliding-window in memory. Thread-safe.
_RATE_BUCKETS: Dict[str, List[float]] = {}
_RATE_LOCK = threading.Lock()

def _rate_check(key: str, limit: int, window_sec: int = 60) -> Tuple[bool, float]:
    if LOAD_TEST_MODE:
        return True, 0.0  # bypass — do not touch the rest of the function
    # Shared first: one fleet-wide budget when Redis is up (multi-instance
    # safe). Fixed-window approx; falls back to precise local sliding window.
    if _use_shared():
        try:
            n = _shared.shared_incr(f"rl:v1:{key}", window_sec)
            if n > limit:
                return False, float(window_sec)
            return True, 0.0
        except Exception:
            pass
    now = time.time()
    with _RATE_LOCK:
        bucket = _RATE_BUCKETS.get(key, [])
        bucket = [t for t in bucket if t > now - window_sec]
        if len(bucket) >= limit:
            retry_after = max(1.0, (bucket[0] + window_sec) - now)
            _RATE_BUCKETS[key] = bucket
            return False, retry_after
        bucket.append(now)
        _RATE_BUCKETS[key] = bucket
        return True, 0.0

def rate_limit(per_minute: int, endpoint: str):
    """Decorator: 429 JSON + Retry-After when per-IP budget is exceeded."""
    def deco(fn):
        @wraps(fn)
        def _w(*a, **kw):
            ip = (request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                  or request.remote_addr or "unknown")
            ok, retry_after = _rate_check(f"{endpoint}:{ip}", per_minute, 60)
            if not ok:
                app.logger.warning("rate_limited ip=%s endpoint=%s", ip, endpoint)
                resp = jsonify({"error": "rate limited"})
                resp.status_code = 429
                resp.headers["Retry-After"] = str(int(retry_after) + 1)
                return resp
            return fn(*a, **kw)
        return _w
    return deco

def is_mobile_request():
    ua = (request.headers.get("User-Agent") or "").lower()
    return any(p in ua for p in ["android","iphone","ipod","ipad","mobile",
                                 "webos","blackberry","opera mini","iemobile"])

# =========================================================
# Accounts (Mongo Atlas primary, local JSON fallback/mirror)
# =========================================================
def load_accounts():
    if _use_mongo():
        try:
            got = _mongo.mongo_load_accounts()
            if got:
                return got
            # Empty Atlas (fresh DB) but local file has accounts -> fall
            # through to file read so we can migrate them up below.
        except Exception as e:
            app.logger.warning("[mongo] load_accounts failed, file fallback: %s", e)
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            file_accts = d if isinstance(d, list) else []
    except (FileNotFoundError, json.JSONDecodeError):
        file_accts = []
    if _use_mongo() and file_accts:
        # One-way migrate local accounts to Atlas (best-effort, once).
        try:
            for a in file_accts:
                if a.get("username") and "password" in a:
                    _mongo.mongo_upsert_account(a["username"], a["password"])
        except Exception as e:
            app.logger.warning("[mongo] account migrate failed: %s", e)
    return file_accts

def save_accounts(a):
    with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
        json.dump(a, f, indent=4)
    if _use_mongo():
        try:
            for acct in (a or []):
                if isinstance(acct, dict) and acct.get("username") and "password" in acct:
                    _mongo.mongo_upsert_account(acct["username"], acct["password"])
        except Exception as e:
            app.logger.warning("[mongo] save_accounts mirror failed: %s", e)

def username_exists(u):
    try:
        u = str(u or "")
    except Exception:
        return False
    if not u:
        return False
    if _use_mongo():
        try:
            if _mongo.mongo_find_account(u) is not None:
                return True
        except Exception as e:
            app.logger.warning("[mongo] username_exists fallback: %s", e)
    try:
        return any(isinstance(a, dict) and isinstance(a.get("username"), str)
                   and a["username"].lower() == u.lower() for a in load_accounts())
    except Exception:
        return False

def valid_username(u):
    return isinstance(u, str) and re.fullmatch(r"[A-Za-z0-9_-]{3,32}", u) is not None

# =========================================================
# Passwords: scrypt hashes (werkzeug), legacy plaintext auto-upgrade
# =========================================================
# New accounts store a one-way hash — a stolen DB/file never reveals
# passwords. Old plaintext entries keep working and are transparently
# re-hashed on the next successful login.
_MAX_PASSWORD_LEN = 200


def _looks_like_hash(stored: Any) -> bool:
    return isinstance(stored, str) and stored.count("$") >= 2 and len(stored) > 20


def _hash_password(pw: str) -> str:
    if _HAS_PW_HASH:
        return generate_password_hash(pw)
    return pw  # fallback: plaintext (only if werkzeug missing)


def _verify_password(stored: Any, provided: str) -> bool:
    if not isinstance(stored, str) or not isinstance(provided, str):
        return False
    if _looks_like_hash(stored):
        if not _HAS_PW_HASH:
            return False
        try:
            return check_password_hash(stored, provided)
        except Exception:
            return False
    # legacy plaintext entry — constant-time compare, caller upgrades to hash
    return hmac.compare_digest(stored, provided)


def _upgrade_account_password(accounts: List[Dict[str, Any]], username: str, pw: str) -> bool:
    """Re-hash a legacy plaintext password after a successful login."""
    if not _HAS_PW_HASH:
        return False
    changed = False
    for a in accounts:
        try:
            if isinstance(a, dict) and a.get("username", "").lower() == username.lower():
                if not _looks_like_hash(a.get("password")):
                    a["password"] = _hash_password(pw)
                    changed = True
        except Exception:
            continue
    if changed:
        try:
            save_accounts(accounts)
        except Exception as e:
            app.logger.warning("[security] password upgrade save failed: %s", e)
            return False
    return changed

# =========================================================
# Per-user CSV storage
# =========================================================
HISTORY_FIELDS = ["videoId","title","artist","thumbnail","duration","playedAt","durationPlayed","completed"]
LIKED_FIELDS   = ["videoId","title","artist","thumbnail","duration"]
SEARCH_FIELDS  = ["query","searchedAt"]

def user_folder(u):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", u)
    f = os.path.join(USERS_FOLDER, safe); os.makedirs(f, exist_ok=True); return f

def history_path(u):  return os.path.join(user_folder(u), "history.csv")
def liked_path(u):    return os.path.join(user_folder(u), "liked.csv")
def search_path(u):   return os.path.join(user_folder(u), "searches.csv")
def profile_path(u):  return os.path.join(user_folder(u), "profile.json")
def events_path(u):   return os.path.join(user_folder(u), "events.jsonl")
def rewind_read_path(u): return os.path.join(user_folder(u), "rewind_read.json")
def rewind_folder(u):
    f = os.path.join(user_folder(u), "rewind"); os.makedirs(f, exist_ok=True); return f
def rewind_cache_path(u, pid): return os.path.join(rewind_folder(u), f"{pid}.json")
def rewind_playlist_path(u, pid): return os.path.join(rewind_folder(u), f"{pid}-playlist.csv")

def _read_csv(path, fields):
    if not os.path.exists(path): return []
    rows = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                rows.append({k: (r.get(k) or "") for k in fields})
    except Exception as e:
        print(f"[csv] read failed {path}: {e}"); return []
    return rows

def _write_csv(path, fields, rows):
    try:
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            w.writeheader()
            for r in rows: w.writerow({k: (r.get(k) or "") for k in fields})
    except Exception as e:
        print(f"[csv] write failed {path}: {e}")

def _append_csv_row(path, fields, row):
    new_file = not os.path.exists(path) or os.path.getsize(path) == 0
    try:
        with open(path, "a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            if new_file: w.writeheader()
            w.writerow({k: (row.get(k) or "") for k in fields})
    except Exception as e:
        print(f"[csv] append failed {path}: {e}")

def ensure_user_files(u):
    if not os.path.exists(history_path(u)): _write_csv(history_path(u), HISTORY_FIELDS, [])
    if not os.path.exists(liked_path(u)):   _write_csv(liked_path(u), LIKED_FIELDS, [])
    if not os.path.exists(search_path(u)):  _write_csv(search_path(u), SEARCH_FIELDS, [])
    if not os.path.exists(profile_path(u)):
        _atomic_write_json(profile_path(u), {
            "liked": {}, "disliked": {}, "artist_affinity": {},
            "genre_affinity": {}, "updated_at": 0,
        })
    if not os.path.exists(events_path(u)):
        try:
            open(events_path(u), "a", encoding="utf-8").close()
        except Exception as e:
            app.logger.warning("[rec] events init failed: %s", e)
    if _use_mongo():
        # Best-effort one-way migration: push local file data into Atlas
        # for fields Atlas doesn't have yet (first login after enabling).
        # Never overwrites Atlas data with empty local files.
        try:
            import json as _js
            if _mongo.mongo_load_profile(u) is None:
                try:
                    with open(profile_path(u), "r", encoding="utf-8") as f:
                        _pd = _js.load(f)
                    if isinstance(_pd, dict) and any(_pd.get(k) for k in ("liked", "disliked", "artist_affinity")):
                        _mongo.mongo_save_profile(u, _pd)
                except Exception:
                    pass
            if _mongo.mongo_get_liked(u) is None:
                _lr = _read_csv(liked_path(u), LIKED_FIELDS)
                if _lr:
                    _mongo.mongo_set_liked(u, _lr)
            if _mongo.mongo_get_history(u) is None:
                _hr = _read_csv(history_path(u), HISTORY_FIELDS)
                if _hr:
                    _mongo.mongo_set_history(u, _hr)
            if _mongo.mongo_get_searches(u) is None:
                _sr = _read_csv(search_path(u), SEARCH_FIELDS)
                if _sr:
                    _mongo.mongo_set_searches(u, _sr)
            if _mongo.mongo_load_playlists(u) is None and os.path.exists(playlists_path(u)):
                try:
                    with open(playlists_path(u), "r", encoding="utf-8") as f:
                        _pl = _js.load(f)
                    if isinstance(_pl, list) and _pl:
                        _mongo.mongo_save_playlists(u, _pl)
                except Exception:
                    pass
        except Exception as e:
            app.logger.warning("[mongo] ensure migrate failed: %s", e)


# =========================================================
# Recommender: SQLite + per-user profile/events
# =========================================================
def db() -> sqlite3.Connection:
    """Per-call SQLite connection (thread-safe).

    WAL mode: readers never block writers, so gunicorn threads can serve
    recommendations while events stream in. busy_timeout rides out the
    brief writer lock instead of raising immediately. SQLite remains a
    per-host derived cache (rebuilt from Mongo on boot) — NOT shared
    across instances, which is fine because Mongo is the source of truth.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(REC_DB_PATH, check_same_thread=False, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA busy_timeout=10000;")
        con.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass
    return con


def init_recommender_db() -> None:
    con = db()
    try:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts INTEGER NOT NULL,
          username TEXT NOT NULL,
          type TEXT NOT NULL,
          video_id TEXT,
          title TEXT,
          artist TEXT,
          position REAL,
          duration REAL,
          context TEXT,
          query TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_events_video ON events(video_id);
        CREATE INDEX IF NOT EXISTS idx_events_user ON events(username, ts);
        CREATE TABLE IF NOT EXISTS song_stats (
          video_id TEXT PRIMARY KEY,
          title TEXT,
          artist TEXT,
          plays INTEGER DEFAULT 0,
          completes INTEGER DEFAULT 0,
          skips INTEGER DEFAULT 0,
          likes INTEGER DEFAULT 0,
          dislikes INTEGER DEFAULT 0,
          last_played INTEGER
        );
        CREATE TABLE IF NOT EXISTS cooccurrence (
          a TEXT NOT NULL,
          b TEXT NOT NULL,
          count INTEGER DEFAULT 0,
          weight REAL DEFAULT 0,
          last_updated INTEGER,
          PRIMARY KEY (a, b)
        );
        CREATE INDEX IF NOT EXISTS idx_cooc_a ON cooccurrence(a);
        CREATE TABLE IF NOT EXISTS meta (
          key TEXT PRIMARY KEY,
          value TEXT
        );
        """)
        con.commit()
    finally:
        con.close()


def _meta_get(key: str) -> Optional[str]:
    try:
        con = db()
        try:
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None
        finally:
            con.close()
    except Exception:
        return None


def _meta_set(key: str, value: str) -> None:
    con = db()
    try:
        con.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        con.commit()
    finally:
        con.close()


def load_profile(username: str) -> Dict[str, Any]:
    ensure_user_files(username)
    if _use_mongo():
        try:
            got = _mongo.mongo_load_profile(username)
            if got is not None:
                return got
        except Exception as e:
            app.logger.warning("[mongo] load_profile fallback: %s", e)
    try:
        with open(profile_path(username), "r", encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("liked", {})
                d.setdefault("disliked", {})
                d.setdefault("artist_affinity", {})
                d.setdefault("genre_affinity", {})
                d.setdefault("updated_at", 0)
                return d
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"liked": {}, "disliked": {}, "artist_affinity": {},
            "genre_affinity": {}, "updated_at": 0}


def save_profile(username: str, profile: Dict[str, Any]) -> None:
    profile["updated_at"] = int(time.time())
    _atomic_write_json(profile_path(username), profile)
    if _use_mongo():
        try:
            _mongo.mongo_save_profile(username, profile)
        except Exception as e:
            app.logger.warning("[mongo] save_profile mirror failed: %s", e)


def read_user_events(username: str, limit: int = 500) -> List[Dict[str, Any]]:
    """Most recent `limit` events, newest first. JSONL append-only."""
    if _use_mongo():
        try:
            got = _mongo.mongo_read_events(username, limit=limit)
            if got is not None:
                return got
        except Exception as e:
            app.logger.warning("[mongo] read events fallback: %s", e)
    p = events_path(username)
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception as e:
        app.logger.warning("[rec] events read failed: %s", e)
        return []
    out: List[Dict[str, Any]] = []
    for line in lines[-limit:]:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            if isinstance(d, dict):
                out.append(d)
        except json.JSONDecodeError:
            continue
    out.reverse()  # newest first
    return out


def _append_user_event(username: str, event: Dict[str, Any]) -> None:
    ensure_user_files(username)
    try:
        with open(events_path(username), "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as e:
        app.logger.warning("[rec] events append failed: %s", e)
    if _use_mongo():
        try:
            _mongo.mongo_append_event(username, event)
        except Exception as e:
            app.logger.warning("[mongo] events append mirror failed: %s", e)


def _recent_play_sequence(username: str, before_ts: int, limit: int = 5,
                          window_sec: int = 1800) -> List[str]:
    """Last `limit` played videoIds before `before_ts` within window."""
    seq: List[str] = []
    for ev in read_user_events(username, limit=200):
        if ev.get("ts", 0) >= before_ts:
            continue
        if ev.get("type") not in ("play", "complete"):
            continue
        vid = ev.get("videoId") or ev.get("video_id") or ""
        ts = int(ev.get("ts") or 0)
        if vid and (before_ts - ts) <= window_sec:
            if vid not in seq:
                seq.append(vid)
        if len(seq) >= limit:
            break
    seq.reverse()  # oldest first so distance works
    return seq


def log_event(username: str, event_type: str, **fields: Any) -> Dict[str, Any]:
    """Append to users/{u}/events.jsonl and insert into SQLite events table.
       Update song_stats and cooccurrence when type in {play, complete, skip, like, dislike}."""
    ts = int(fields.pop("ts", 0) or time.time())
    video_id = str(fields.get("videoId") or fields.get("video_id") or "")
    title = str(fields.get("title") or "")
    # Clean compilation-channel names at write time so one polluted client
    # can never poison the GLOBAL song_stats/cooccurrence tables that all
    # 300 users share. The per-user event keeps the raw value (history shows
    # what played); SQLite + profile affinity use the cleaned singer name.
    raw_artist = str(fields.get("artist") or "")
    artist = _clean_artist_name(raw_artist) if raw_artist else ""
    position = fields.get("position", fields.get("durationPlayed", 0))
    duration = fields.get("duration", 0)
    try:
        position = float(position or 0)
    except (TypeError, ValueError):
        position = 0.0
    try:
        duration = float(duration or 0)
    except (TypeError, ValueError):
        duration = 0.0
    context = str(fields.get("context") or "")
    query = str(fields.get("query") or "")
    thumbnail = str(fields.get("thumbnail") or "")

    event: Dict[str, Any] = {"ts": ts, "type": event_type}
    if video_id:
        event["videoId"] = video_id
    if title:
        event["title"] = title
    if raw_artist:
        event["artist"] = raw_artist
    if thumbnail:
        event["thumbnail"] = thumbnail
    if position:
        event["position"] = position
    if duration:
        event["duration"] = duration
    if context:
        event["context"] = context
    if query:
        event["query"] = query
    # keep playedAt compat
    event.setdefault("playedAt", ts * 1000 if ts < 10**12 else ts)
    _append_user_event(username, event)

    # --- SQLite mirror ---
    try:
        con = db()
        try:
            con.execute(
                "INSERT INTO events(ts,username,type,video_id,title,artist,position,duration,context,query)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (ts, username, event_type, video_id or None, title or None,
                 artist or None, position, duration, context or None, query or None))
            if event_type in ("play", "complete", "skip", "like", "dislike") and video_id:
                con.execute(
                    "INSERT INTO song_stats(video_id,title,artist,plays,completes,skips,likes,dislikes,last_played)"
                    " VALUES(?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(video_id) DO UPDATE SET"
                    " title=excluded.title, artist=excluded.artist, last_played=excluded.last_played",
                    (video_id, title, artist,
                     1 if event_type == "play" else 0,
                     1 if event_type == "complete" else 0,
                     1 if event_type == "skip" else 0,
                     1 if event_type == "like" else 0,
                     1 if event_type == "dislike" else 0, ts))
                if event_type == "play" and not position and not duration:
                    pass
                # co-occurrence on meaningful listens
                meaningful = (event_type == "complete") or (
                    event_type == "play" and position > 30)
                if meaningful:
                    seq = _recent_play_sequence(username, ts, limit=5)
                    pairs = 0
                    for dist, prev in enumerate(reversed(seq), start=1):
                        if prev == video_id or pairs >= 5:
                            continue
                        w = 1.0 / dist
                        con.execute(
                            "INSERT INTO cooccurrence(a,b,count,weight,last_updated)"
                            " VALUES(?,?,?,?,?)"
                            " ON CONFLICT(a,b) DO UPDATE SET"
                            " count=count+1, weight=weight+excluded.weight, last_updated=excluded.last_updated",
                            (prev, video_id, 1, w, ts))
                        pairs += 1
                        if pairs >= 5:
                            break
            con.commit()
        finally:
            con.close()
    except Exception as e:
        app.logger.warning("[rec] log_event db failed: %s", e)

    # --- profile.json affinities ---
    try:
        prof = load_profile(username)
        changed = False
        if event_type == "like" and video_id:
            prof["liked"][video_id] = {"title": title, "artist": artist, "ts": ts}
            if artist:
                prof["artist_affinity"][artist] = float(prof["artist_affinity"].get(artist, 0)) + 8.0
            changed = True
        elif event_type == "unlike" and video_id:
            if video_id in prof["liked"]:
                old = prof["liked"].pop(video_id)
                a = old.get("artist") or artist
                if a and a in prof["artist_affinity"]:
                    prof["artist_affinity"][a] = max(0.0, float(prof["artist_affinity"][a]) - 8.0)
                changed = True
        elif event_type == "dislike" and video_id:
            prof["disliked"][video_id] = {"ts": ts}
            if artist:
                prof["artist_affinity"][artist] = float(prof["artist_affinity"].get(artist, 0)) - 10.0
            changed = True
        if changed:
            save_profile(username, prof)
    except Exception as e:
        app.logger.warning("[rec] profile update failed: %s", e)
    # invalidate home cache for this user (local + shared)
    _invalidate_user_caches(username)
    return event


def _infer_event_type(payload: Dict[str, Any]) -> Tuple[str, float, float]:
    """Backwards compat: infer event_type/position/duration from old history payload."""
    if payload.get("event_type"):
        et = str(payload["event_type"])
        pos = float(payload.get("position", payload.get("durationPlayed", 0)) or 0)
        dur = float(payload.get("duration", 0) or 0)
        return et, pos, dur
    completed = _int_or(payload.get("completed"))
    dur_played = _int_or(payload.get("durationPlayed"))
    dur = float(payload.get("duration", 0) or 0)
    if completed:
        return "complete", float(dur_played), dur
    if dur_played <= 5:
        return "skip", float(dur_played), dur
    return "play", float(dur_played), dur

def _int_or(v, d=0):
    try: return int(float(v or 0))
    except (ValueError, TypeError): return d

def _track_to_dict(r):
    return {
        "videoId": r.get("videoId",""), "title": r.get("title",""),
        "artist": r.get("artist",""), "thumbnail": r.get("thumbnail",""),
        "duration": _int_or(r.get("duration")), "playedAt": _int_or(r.get("playedAt")),
        "durationPlayed": _int_or(r.get("durationPlayed")), "completed": _int_or(r.get("completed")),
    }

# =========================================================
# Liked (Mongo primary, CSV mirror/fallback)
# =========================================================
def get_liked(u):
    if _use_mongo():
        try:
            got = _mongo.mongo_get_liked(u)
            if got is not None:
                return [_track_to_dict(r) for r in got]
        except Exception as e:
            app.logger.warning("[mongo] get_liked fallback: %s", e)
    return [_track_to_dict(r) for r in _read_csv(liked_path(u), LIKED_FIELDS)]

def add_liked(u, song):
    ensure_user_files(u)
    rows = _read_csv(liked_path(u), LIKED_FIELDS)
    vid = song.get("videoId","")
    rows = [r for r in rows if r.get("videoId") != vid]
    rows.insert(0, {"videoId":vid, "title":song.get("title",""),
                    "artist":song.get("artist",""), "thumbnail":song.get("thumbnail",""),
                    "duration":str(song.get("duration",0))})
    _write_csv(liked_path(u), LIKED_FIELDS, rows)
    if _use_mongo():
        try:
            # Atomic ops: pull the old copy then insert the fresh one. A
            # whole-array rewrite here would clobber another device's likes.
            _mongo.mongo_remove_liked(u, vid)
            _mongo.mongo_add_liked(u, rows[0])
        except AttributeError:
            try: _mongo.mongo_set_liked(u, rows)
            except Exception as e: app.logger.warning("[mongo] add_liked mirror failed: %s", e)
        except Exception as e:
            app.logger.warning("[mongo] add_liked mirror failed: %s", e)
    _invalidate_user_caches(u)

def remove_liked(u, vid):
    rows = [r for r in _read_csv(liked_path(u), LIKED_FIELDS) if r.get("videoId") != vid]
    _write_csv(liked_path(u), LIKED_FIELDS, rows)
    if _use_mongo():
        try:
            _mongo.mongo_remove_liked(u, vid)
        except AttributeError:
            try: _mongo.mongo_set_liked(u, rows)
            except Exception as e: app.logger.warning("[mongo] remove_liked mirror failed: %s", e)
        except Exception as e:
            app.logger.warning("[mongo] remove_liked mirror failed: %s", e)
    _invalidate_user_caches(u)

# =========================================================
# History (Mongo primary, CSV mirror/fallback)
# =========================================================
def get_history_raw(u, limit=2000):
    if _use_mongo():
        try:
            got = _mongo.mongo_get_history(u, limit=limit)
            if got is not None:
                return got[:limit]
        except Exception as e:
            app.logger.warning("[mongo] get_history_raw fallback: %s", e)
    return _read_csv(history_path(u), HISTORY_FIELDS)[:limit]

def get_history(u, limit=200):
    if _use_mongo():
        try:
            got = _mongo.mongo_get_history(u, limit=2000)
            if got is not None:
                seen, unique = set(), []
                for r in got:
                    vid = (r or {}).get("videoId","")
                    if not vid or vid in seen: continue
                    seen.add(vid); unique.append(r)
                    if len(unique) >= limit: break
                return [_track_to_dict(r) for r in unique]
        except Exception as e:
            app.logger.warning("[mongo] get_history fallback: %s", e)
    rows = _read_csv(history_path(u), HISTORY_FIELDS)
    seen, unique = set(), []
    for r in rows:
        vid = r.get("videoId","")
        if not vid or vid in seen: continue
        seen.add(vid); unique.append(r)
        if len(unique) >= limit: break
    return [_track_to_dict(r) for r in unique]

def add_history(u, song):
    ensure_user_files(u)
    row = {
        "videoId": song.get("videoId",""), "title": song.get("title",""),
        "artist": song.get("artist",""), "thumbnail": song.get("thumbnail",""),
        "duration": str(song.get("duration",0)),
        "playedAt": str(_int_or(song.get("playedAt"), int(time.time()*1000))),
        "durationPlayed": str(song.get("durationPlayed",0)),
        "completed": str(song.get("completed",0)),
    }
    _append_csv_row(history_path(u), HISTORY_FIELDS, row)
    rows = _read_csv(history_path(u), HISTORY_FIELDS)
    if len(rows) > 2000:
        _write_csv(history_path(u), HISTORY_FIELDS, rows[:2000])
        rows = rows[:2000]
    if _use_mongo():
        try:
            # $push + $slice is atomic: concurrent plays from other devices
            # are appended instead of overwriting each other.
            _mongo.mongo_push_history(u, row)
        except AttributeError:
            try: _mongo.mongo_set_history(u, rows)
            except Exception as e: app.logger.warning("[mongo] add_history mirror failed: %s", e)
        except Exception as e:
            app.logger.warning("[mongo] add_history mirror failed: %s", e)
    _invalidate_user_caches(u)

# =========================================================
# Playlists (server-persisted per user)
# =========================================================
def playlists_path(u):
    return os.path.join(user_folder(u), "playlists.json")

def load_playlists(u):
    ensure_user_files(u)
    if _use_mongo():
        try:
            got = _mongo.mongo_load_playlists(u)
            if got is not None:
                out = []
                for pl in got:
                    if not isinstance(pl, dict):
                        continue
                    out.append({
                        "id": str(pl.get("id") or ""),
                        "name": str(pl.get("name") or "Playlist"),
                        "createdAt": int(pl.get("createdAt") or 0),
                        "songs": [s for s in (pl.get("songs") or []) if isinstance(s, dict)],
                    })
                return [pl for pl in out if pl["id"]]
        except Exception as e:
            app.logger.warning("[mongo] load_playlists fallback: %s", e)
    p = playlists_path(u)
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, list):
                # normalise shape
                out = []
                for pl in d:
                    if not isinstance(pl, dict):
                        continue
                    out.append({
                        "id": str(pl.get("id") or ""),
                        "name": str(pl.get("name") or "Playlist"),
                        "createdAt": int(pl.get("createdAt") or 0),
                        "songs": [s for s in (pl.get("songs") or []) if isinstance(s, dict)],
                    })
                return [pl for pl in out if pl["id"]]
    except (json.JSONDecodeError, OSError) as e:
        app.logger.warning("[playlists] load failed %s: %s", u, e)
    return []

def save_playlists(u, pls):
    ensure_user_files(u)
    _atomic_write_json(playlists_path(u), pls)
    if _use_mongo():
        try:
            _mongo.mongo_save_playlists(u, pls)
        except Exception as e:
            app.logger.warning("[mongo] save_playlists mirror failed: %s", e)
    _invalidate_user_caches(u)

def _new_playlist_id():
    import uuid as _uuid
    return "pl_" + _uuid.uuid4().hex[:12]

# =========================================================
# Searches (Mongo primary, CSV mirror/fallback)
# =========================================================
def get_searches(u, limit=500):
    if _use_mongo():
        try:
            got = _mongo.mongo_get_searches(u, limit=limit)
            if got is not None:
                return got[:limit]
        except Exception as e:
            app.logger.warning("[mongo] get_searches fallback: %s", e)
    return _read_csv(search_path(u), SEARCH_FIELDS)[:limit]

def add_search(u, q):
    ensure_user_files(u)
    row = {"query": q, "searchedAt": str(int(time.time()*1000))}
    _append_csv_row(search_path(u), SEARCH_FIELDS, row)
    rows = _read_csv(search_path(u), SEARCH_FIELDS)
    if len(rows) > 500: _write_csv(search_path(u), SEARCH_FIELDS, rows[:500])
    if _use_mongo():
        try:
            _mongo.mongo_push_search(u, row)
        except AttributeError:
            try: _mongo.mongo_set_searches(u, rows[:500])
            except Exception as e: app.logger.warning("[mongo] add_search mirror failed: %s", e)
        except Exception as e:
            app.logger.warning("[mongo] add_search mirror failed: %s", e)
    _invalidate_user_caches(u)

# =========================================================
# Artist info cache
# =========================================================
ARTIST_INFO_FILE = os.path.join(DATA_DIR, "artist_info.json")
_artist_info = {}

def load_artist_info():
    global _artist_info
    if os.path.exists(ARTIST_INFO_FILE):
        try:
            with open(ARTIST_INFO_FILE, "r", encoding="utf-8") as f: _artist_info = json.load(f)
        except Exception: _artist_info = {}

def save_artist_info():
    try:
        with open(ARTIST_INFO_FILE, "w", encoding="utf-8") as f:
            json.dump(_artist_info, f, indent=2, ensure_ascii=False)
    except Exception as e: print(f"[artist_info] save failed: {e}")

def get_artist_info(name):
    if not name: return {"genres":[],"image":"","name":name or ""}
    key = name.lower().strip()
    if key in _artist_info: return _artist_info[key]
    info = {"genres":[], "image":"", "name":name}
    if _ytmusic is not None:
        # Cached + time-boxed: uncached artist lookups used to run a live
        # search + get_artist on EVERY /api/home + /api/radio-mix. On Render
        # that meant 10-30s pages when YouTube was slow. Now 4s max each,
        # shared via _CACHE for 24h.
        cache_key = f"artistinfo::{key}"
        hit = _cache_get(cache_key)
        if hit is not None:
            _artist_info[key] = hit
            return hit
        try:
            ex = _futures.ThreadPoolExecutor(max_workers=1)
            try:
                fut = ex.submit(_fetch_artist_info_uncached, name)
                info = fut.result(timeout=4) or info
            except Exception:
                pass
            finally:
                try:
                    ex.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    ex.shutdown(wait=False)
        except Exception as e:
            print(f"[artist_info] failed '{name}': {e}")
    _artist_info[key] = info
    try:
        _cache_set(cache_key, info, ttl=86400)
    except Exception:
        pass
    # best-effort disk persist (throttled: only every 20 inserts to avoid
    # rewriting JSON on every new artist during a cold start)
    try:
        if len(_artist_info) % 20 == 0:
            save_artist_info()
    except Exception:
        pass
    return info


def _fetch_artist_info_uncached(name):
    """Blocking artist fetch run inside a timeout wrapper above."""
    results = _ytmusic.search(name, filter="artists", limit=3)
    if not results:
        return {"genres": [], "image": "", "name": name}
    best = results[0]
    thumbs = best.get("thumbnails") or []
    image = ""
    if thumbs:
        s = sorted(thumbs, key=lambda t: t.get("width", 0), reverse=True)
        image = s[0].get("url", "")
    genres = []
    bid = best.get("browseId")
    if bid:
        try:
            genres = _ytmusic.get_artist(bid).get("genres") or []
        except Exception:
            pass
    return {"genres": genres, "image": image, "name": best.get("artist") or name}

# =========================================================
# =========================================================
# RECOMMENDATION ENGINE
# =========================================================
# =========================================================

def _recency_weight(played_at_ms, now_ms):
    """Legacy 1/(days+1) weight — kept for backwards compat."""
    days = (now_ms - played_at_ms) / (1000 * 60 * 60 * 24)
    if days < 0: days = 0
    return 1.0 / (days + 1.0)


def _event_decay(ts_sec: int, now_sec: Optional[int] = None) -> float:
    """Time decay: w = 1 / (1 + days_since / 7)."""
    if now_sec is None:
        now_sec = int(time.time())
    days = max(0.0, (now_sec - ts_sec) / 86400.0)
    return 1.0 / (1.0 + days / 7.0)


def _build_taste_profile(username: str) -> Dict[str, Any]:
    """Event-based taste profile (reads events.jsonl, last 500 events).

    Weights: like +15 song/+8 artist, complete +3, play>30s +1,
      play<=5s -5, play 5-30s -2, dislike -20 song/-10 artist.
    Artist weight = song weight x 0.6 for play/complete paths.
    Returns dict with song_scores/artist_scores/genre_scores,
      play_count, like_count, is_cold_start, disliked set.
    """
    now_sec = int(time.time())
    events = read_user_events(username, limit=500)
    # oldest first for stable accumulation
    events = list(reversed(events))

    song_scores: Dict[str, float] = defaultdict(float)
    artist_scores: Dict[str, float] = defaultdict(float)
    genre_scores: Dict[str, float] = defaultdict(float)
    song_meta: Dict[str, Dict[str, str]] = {}
    disliked: set = set()
    play_count = 0
    like_count = 0

    # Seed likes/dislikes from profile.json (survives event trimming).
    # Compilation-channel names never become taste — they would make every
    # user's profile look identical ("Best Songs 2023" fans everywhere).
    try:
        prof = load_profile(username)
        for vid, info in (prof.get("liked") or {}).items():
            if not vid:
                continue
            like_count += 1
            song_scores[vid] += 15.0
            a = _clean_artist_name(str((info or {}).get("artist") or "").strip())
            if a:
                artist_scores[a] += 8.0
            t = str((info or {}).get("title") or "")
            if vid not in song_meta:
                song_meta[vid] = {"title": t, "artist": a}
        for vid in (prof.get("disliked") or {}):
            if vid:
                disliked.add(vid)
    except Exception as e:
        app.logger.warning("[rec] profile seed failed: %s", e)

    # Fall back to legacy CSV stores when no events exist yet
    # (get_liked/get_history_raw are Mongo-aware: Atlas first, CSV fallback)
    if not events:
        try:
            for r in get_liked(username):
                vid = r.get("videoId", "")
                if not vid or vid in song_scores:
                    continue
                like_count += 1
                song_scores[vid] += 15.0
                a = _clean_artist_name((r.get("artist") or "").strip())
                if a:
                    artist_scores[a] += 8.0
                song_meta.setdefault(vid, {"title": r.get("title", ""), "artist": a})
        except Exception as e:
            app.logger.warning("[rec] legacy liked fallback failed: %s", e)
        try:
            for r in get_history_raw(username, limit=2000):
                vid = r.get("videoId", "")
                if not vid:
                    continue
                play_count += 1
                try:
                    ts = int(int(r.get("playedAt") or 0) / 1000)
                except (TypeError, ValueError):
                    ts = now_sec
                w = _event_decay(ts, now_sec)
                song_scores[vid] += w * 1.0
                a = _clean_artist_name((r.get("artist") or "").strip())
                if a:
                    artist_scores[a] += w * 0.6
                song_meta.setdefault(vid, {"title": r.get("title", ""), "artist": a})
        except Exception as e:
            app.logger.warning("[rec] legacy history fallback failed: %s", e)

    for ev in events:
        et = str(ev.get("type") or "")
        vid = str(ev.get("videoId") or ev.get("video_id") or "")
        artist = _clean_artist_name(str(ev.get("artist") or "").strip())
        title = str(ev.get("title") or "")
        ts = int(ev.get("ts") or now_sec)
        w = _event_decay(ts, now_sec)
        pos = ev.get("position", ev.get("durationPlayed", 0))
        try:
            pos = float(pos or 0)
        except (TypeError, ValueError):
            pos = 0.0
        if vid and title and vid not in song_meta:
            song_meta[vid] = {"title": title, "artist": artist}

        if et in ("play", "complete", "skip"):
            play_count += 1
        if et == "like":
            like_count += 1
            if vid:
                song_scores[vid] += 15.0 * w + 15.0 * 0.0  # likes barely decay; keep strong
                song_scores[vid] = song_scores[vid]  # noqa
                if artist:
                    artist_scores[artist] += 8.0
            continue
        if et == "unlike":
            if vid and vid in song_scores:
                song_scores[vid] = max(0.0, song_scores[vid] - 15.0)
            continue
        if et == "dislike":
            if vid:
                disliked.add(vid)
                song_scores[vid] += -20.0
                if artist:
                    artist_scores[artist] += -10.0
            continue
        if et == "complete":
            if vid:
                song_scores[vid] += 3.0 * w
                if artist:
                    artist_scores[artist] += 3.0 * 0.6 * w
            continue
        if et == "play":
            if vid:
                if pos > 30:
                    song_scores[vid] += 1.0 * w
                    if artist:
                        artist_scores[artist] += 0.6 * w
                elif pos <= 5:
                    song_scores[vid] += -5.0 * w
                else:
                    song_scores[vid] += -2.0 * w
            continue
        if et == "skip":
            if vid:
                song_scores[vid] += -2.0 * w
            continue

    # Genre affinity via cached artist info (top 5 artists only — each miss
    # is a network call, so unbounded loops made /api/home take 20s+).
    top_artists = sorted(artist_scores.items(), key=lambda kv: kv[1], reverse=True)[:5]
    for artist_name, asc in top_artists:
        if asc <= 0 or not artist_name:
            continue
        try:
            info = get_artist_info(artist_name)
            for g in info.get("genres") or []:
                genre_scores[str(g).lower()] += asc * 0.3
        except Exception:
            continue

    is_cold = (play_count < 10 and like_count == 0)
    return {
        "song_scores": dict(song_scores),
        "artist_scores": dict(artist_scores),
        "genre_scores": dict(genre_scores),
        "song_meta": song_meta,
        "disliked": set(disliked),
        "play_count": play_count,
        "like_count": like_count,
        "is_cold_start": is_cold,
    }


def _is_cold_start(profile: Dict[str, Any]) -> bool:
    return bool(profile.get("is_cold_start", False))


def _legacy_taste_tuple(username: str) -> Tuple[Dict[str, float], Dict[str, float]]:
    """Backwards-compat shim returning (song_score, artist_score)."""
    p = _build_taste_profile(username)
    return p["song_scores"], p["artist_scores"]

def _build_cooccurrence(username, window=5):
    """
    Layer 2 (session co-occurrence).
    For each pair of plays within `window` tracks of each other, add
    a distance-weighted co-occurrence score. Closer tracks get more weight.
    """
    history = get_history_raw(username, limit=2000)
    plays = []
    for r in history:
        t = _int_or(r.get("playedAt"))
        vid = r.get("videoId", "")
        if vid and t > 0: plays.append((t, vid))
    plays.sort()  # oldest first

    cooc = {}
    for i in range(len(plays)):
        _, vid_i = plays[i]
        for j in range(i + 1, min(i + window + 1, len(plays))):
            _, vid_j = plays[j]
            if vid_i == vid_j: continue
            dist = j - i
            w = 1.0 / dist
            cooc.setdefault(vid_i, {})
            cooc.setdefault(vid_j, {})
            cooc[vid_i][vid_j] = cooc[vid_i].get(vid_j, 0) + w
            cooc[vid_j][vid_i] = cooc[vid_j].get(vid_i, 0) + w

    return cooc

def _user_song_library(username):
    """Every song this user has ever played or liked, keyed by videoId."""
    known = {}
    for r in get_history_raw(username, limit=2000) + get_liked(username):
        vid = (r or {}).get("videoId", "")
        if not vid or vid in known: continue
        known[vid] = {
            "videoId": vid, "title": r.get("title",""),
            "artist": r.get("artist",""), "thumbnail": r.get("thumbnail",""),
            "duration": _int_or(r.get("duration")),
        }
    return known

def _search_history_queries(username, limit=200):
    return [(r.get("query") or "").strip().lower()
            for r in get_searches(username, limit=limit)
            if r.get("query")]


# =========================================================
# Recommender: candidates, ranking, diversity
# =========================================================
def _norm_candidate(d: Dict[str, Any], source: str) -> Optional[Dict[str, Any]]:
    vid = str(d.get("videoId") or d.get("video_id") or d.get("id") or "")
    if not vid or len(vid) < 5:
        return None
    title = str(d.get("title") or "Unknown title")
    # Playlist/chart-compilation uploads ("Top 100 Songs 2026 (Billboard...)")
    # are never songs — drop them so Up Next holds real tracks like YT/Spotify.
    if _is_compilation_title(title):
        return None
    # Prefer the real artists array; NEVER fall back to uploader/channel names
    # like "Best Songs 2023" / "Mega Hit Mix" — those are compilation channels,
    # not singers. Channel-like values are dropped (None) so they can never
    # render as the artist nor pollute global stats for all users.
    raw_artist = str(d.get("artist") or "")
    if not raw_artist.strip():
        # author/channel are uploader names, not singers — only accept them
        # when they survive the compilation-channel filter (e.g. "X - Topic").
        raw_artist = str(d.get("author") or d.get("channel") or "")
    artist = _clean_artist_name(raw_artist)
    if not artist:
        return None
    thumb = str(d.get("thumbnail") or d.get("thumbnailUrl") or "")
    if not thumb:
        thumb = yt_thumb(vid)
    try:
        dur = d.get("duration", 0)
        dur = int(float(dur or 0))
    except (TypeError, ValueError):
        dur = 0
    out = {"videoId": vid, "title": title, "artist": artist,
           "thumbnail": thumb, "duration": dur, "source": source}
    if d.get("album"):
        out["album"] = d.get("album")
    return out


def _watch_tracks(video_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Raw tracks from ytmusic.get_watch_playlist (no text search involved)."""
    if _ytmusic is None or not video_id:
        return []
    def _call():
        try:
            data = _ytmusic.get_watch_playlist(video_id, limit=limit)
        except TypeError:
            data = _ytmusic.get_watch_playlist(video_id)
        tracks = data.get("tracks") if isinstance(data, dict) else None
        return tracks or []
    try:
        return _yt_cached(("watch", video_id, limit), _call) or []
    except Exception:
        return []


def _watch_related_id(video_id: str) -> str:
    """The `related` browseId from the full watch response (feeds get_song_related)."""
    if _ytmusic is None or not video_id:
        return ""
    def _call():
        try:
            data = _ytmusic.get_watch_playlist(video_id, limit=5)
        except TypeError:
            data = _ytmusic.get_watch_playlist(video_id)
        return data if isinstance(data, dict) else {}
    try:
        data = _yt_cached(("watch_full", video_id), _call) or {}
    except Exception:
        return ""
    return str(data.get("related") or "")


def _related_song_tracks(related_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    """Song-focused 'You might also like' contents via get_song_related.

    Only entries carrying a videoId are kept — the "Recommended playlists"
    section (playlistId, no videoId) and artist/album cards drop out here.
    Guarded by hasattr so pinned-version drift or test doubles without the
    method simply yield [] and the watch playlist stays the source.
    """
    if _ytmusic is None or not related_id:
        return []
    if not hasattr(_ytmusic, "get_song_related"):
        return []
    try:
        sections = _yt_cached(("song_related", related_id),
                              lambda: _ytmusic.get_song_related(related_id))
    except Exception as e:
        app.logger.warning("[rec] get_song_related failed: %s", e)
        return []
    out: List[Dict[str, Any]] = []
    for sec in sections or []:
        if not isinstance(sec, dict):
            continue
        for t in sec.get("contents") or []:
            if isinstance(t, dict) and t.get("videoId"):
                out.append(t)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    return out


def _yt_track_to_candidate(t: Dict[str, Any], source: str) -> Optional[Dict[str, Any]]:
    artists = t.get("artists") or []
    name = ""
    if artists and isinstance(artists[0], dict):
        name = artists[0].get("name") or ""
    if not name:
        # second artist entry sometimes holds the real singer when [0] is empty
        for a in artists[1:2]:
            if isinstance(a, dict) and a.get("name"):
                name = a.get("name") or ""
                break
    if not name:
        name = str(t.get("artist") or "")
    # NOTE: no author/channel fallback — uploader names ("Best Songs 2023")
    # are not singers. _norm_candidate drops channel-like values anyway.
    if not _clean_artist_name(name):
        return None
    return _norm_candidate({
        "videoId": t.get("videoId"), "title": t.get("title"),
        "artist": name,
        "thumbnail": _best_thumbnail(t.get("thumbnails")),
        "duration": _fmt_duration(t.get("duration_seconds") or t.get("length") or t.get("duration")),
    }, source)


def _candidates_from_yt_related(video_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Primary autoplay source: ytmusic.get_watch_playlist(video_id)['tracks']."""
    out: List[Dict[str, Any]] = []
    for t in _watch_tracks(video_id, limit=limit):
        c = _yt_track_to_candidate(t, "yt_related")
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out


def _artist_top_results(artist_id: str) -> List[Dict[str, Any]]:
    """Raw get_artist(artist_id)['songs']['results'] (no search)."""
    if _ytmusic is None or not artist_id:
        return []
    try:
        data = _yt_cached(("artist_top", artist_id), lambda: _ytmusic.get_artist(artist_id))
    except Exception as e:
        app.logger.warning("[rec] get_artist failed %s: %s", artist_id, e)
        return []
    if not isinstance(data, dict):
        return []
    songs = data.get("songs") or {}
    if isinstance(songs, dict):
        results = songs.get("results") or []
    elif isinstance(songs, list):
        results = songs
    else:
        results = []
    return results if isinstance(results, list) else []


def _related_artist_ids(artist_id: str, max_artists: int = 5) -> List[Tuple[str, str]]:
    """(browseId, name) pairs from get_artist(artist_id) related section (no search)."""
    if _ytmusic is None or not artist_id:
        return []
    try:
        data = _yt_cached(("artist", artist_id), lambda: _ytmusic.get_artist(artist_id))
    except Exception as e:
        app.logger.warning("[rec] related lookup failed '%s': %s", artist_id, e)
        return []
    if not isinstance(data, dict):
        return []
    rel = []
    for key in ("related", "related_artists", "similar artists"):
        v = data.get(key)
        if isinstance(v, dict):
            v = v.get("results") or v.get("artists") or []
        if isinstance(v, list):
            rel = v
            break
    out: List[Tuple[str, str]] = []
    for r in (rel or [])[:max_artists]:
        if not isinstance(r, dict):
            continue
        bid = r.get("browseId")
        name = r.get("artist") or r.get("name") or r.get("title") or ""
        if bid:
            out.append((str(bid), str(name)))
    return out


def _candidates_from_artist_top(artist_id: str, limit: int = 15) -> List[Dict[str, Any]]:
    """Artist top songs via ytmusic.get_artist(artistId)['songs']['results'] (no search)."""
    out: List[Dict[str, Any]] = []
    for t in _artist_top_results(artist_id):
        if not isinstance(t, dict):
            continue
        c = _yt_track_to_candidate(t, "same_artist")
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    return out


def _candidates_from_related_artist_tops(artist_id: str, per_artist: int = 3,
                                         max_artists: int = 3) -> List[Dict[str, Any]]:
    """Top songs of related artists, resolved purely by browseId (no search)."""
    out: List[Dict[str, Any]] = []
    for bid, _name in _related_artist_ids(artist_id, max_artists=max_artists):
        try:
            n = 0
            for t in _artist_top_results(bid):
                if not isinstance(t, dict):
                    continue
                c = _yt_track_to_candidate(t, "similar_artist")
                if c:
                    out.append(c)
                    n += 1
                if n >= per_artist:
                    break
        except Exception as e:
            app.logger.warning("[rec] related-artist songs failed '%s': %s", bid, e)
            continue
    return out


def get_song_meta(video_id: str) -> dict:
    """Return {videoId, title, artist, artistId, thumbnail, duration}."""
    vid = str(video_id or "")
    key = f"meta::{vid}"
    cached = _cache_get(key)
    if cached:
        return cached

    meta = {"videoId": vid, "title": "", "artist": "", "artistId": None,
            "thumbnail": yt_thumb(vid),
            "duration": None}
    if _ytmusic is None or not vid:
        _cache_set(key, meta, ttl=3600)
        return meta
    try:
        song = _ytmusic.get_song(vid)
        vd = (song or {}).get("videoDetails", {}) or {}
        meta["title"] = vd.get("title") or ""
        # videoDetails.author is the UPLOADER channel (often "Best Songs 2023"),
        # not the singer — only keep it when it survives the channel filter.
        meta["artist"] = _clean_artist_name(vd.get("author") or "")
        meta["duration"] = vd.get("lengthSeconds")
        # artistId from watch playlist (song endpoint doesn't give it).
        # The artists array holds the real singer — it always wins over author.
        try:
            for t in _watch_tracks(vid, limit=5):
                if (t or {}).get("videoId") == vid:
                    artists = t.get("artists") or []
                    if artists and isinstance(artists[0], dict):
                        real = _clean_artist_name(artists[0].get("name") or "")
                        if real:
                            meta["artist"] = real
                        meta["artistId"] = artists[0].get("id")
                    break
            else:
                # seed not echoed back; take the head track's artist if same-titled
                for t in _watch_tracks(vid, limit=5):
                    artists = (t or {}).get("artists") or []
                    if artists and artists[0].get("id"):
                        meta["artistId"] = artists[0].get("id")
                        break
        except Exception:
            pass
    except Exception as e:
        app.logger.warning("get_song_meta failed for %s: %s", vid, e)

    _cache_set(key, meta, ttl=3600)
    return meta


def _candidates_from_cooccurrence(video_ids: List[str], limit: int = 20) -> List[Dict[str, Any]]:
    """SQL: SELECT b, weight FROM cooccurrence WHERE a IN (...) ORDER BY weight DESC."""
    vids = [v for v in (video_ids or []) if v][:50]
    if not vids:
        return []
    try:
        con = db()
        try:
            q = f"SELECT b, MAX(weight) AS w FROM cooccurrence WHERE a IN ({','.join('?' * len(vids))}) GROUP BY b ORDER BY w DESC LIMIT ?"
            rows = con.execute(q, (*vids, limit)).fetchall()
            bids = [r["b"] for r in rows if r["b"] and r["b"] not in set(vids)]
        finally:
            con.close()
    except Exception as e:
        app.logger.warning("[rec] cooccurrence query failed: %s", e)
        return []
    if not bids:
        return []
    # resolve metadata from song_stats
    try:
        con = db()
        try:
            out: List[Dict[str, Any]] = []
            for b in bids:
                r = con.execute("SELECT title,artist FROM song_stats WHERE video_id=?", (b,)).fetchone()
                title = r["title"] if r and r["title"] else b
                artist = r["artist"] if r and r["artist"] else "Unknown artist"
                c = _norm_candidate({"videoId": b, "title": title, "artist": artist}, "cooccurrence")
                if c:
                    out.append(c)
            return out
        finally:
            con.close()
    except Exception as e:
        app.logger.warning("[rec] cooccurrence meta failed: %s", e)
        return []


def _get_charts_compat(region: str = "US") -> Dict[str, Any]:
    """Call ytmusic.get_charts across library versions.

    ytmusicapi has always used ``country=`` (never ``region=``). Older code
    called it with ``region=`` which raises TypeError on every version.
    This helper tries ``country=`` first, then no-arg, so Render never 500s
    on a signature mismatch again. Results go through _yt_cached upstream.
    """
    if _ytmusic is None:
        return {}
    try:
        return _ytmusic.get_charts(country=region) or {}
    except TypeError:
        pass
    except Exception:
        raise
    try:
        return _ytmusic.get_charts() or {}
    except Exception:
        raise
    return {}


def _extract_chart_items(charts: Any) -> List[Dict[str, Any]]:
    """Tolerate old + new ytmusicapi charts shapes.

    Old: {"songs": {"items": [...]}}. New (1.11+): {"videos": [...],
    "artists": [...]} or {"countries": {...}}. Return whichever list exists.
    """
    if not isinstance(charts, dict):
        return []
    for key in ("songs", "videos", "trending", "tracks"):
        node = charts.get(key)
        if isinstance(node, dict):
            items = node.get("items") or node.get("results") or []
            if items:
                return items if isinstance(items, list) else []
        elif isinstance(node, list) and node:
            return node
    countries = charts.get("countries")
    if isinstance(countries, dict):
        for _k, v in countries.items():
            if isinstance(v, list) and v:
                return v
    return []


def _candidates_from_trending(region: str = "US", limit: int = 20) -> List[Dict[str, Any]]:
    """ytmusic.get_charts(country)['songs'/'videos'] with search fallback."""
    if _ytmusic is not None:
        try:
            def _call():
                charts = _get_charts_compat(region)
                return _extract_chart_items(charts)
            items = _yt_cached(("charts", region), _call)
            out: List[Dict[str, Any]] = []
            for t in items or []:
                artists = t.get("artists") or []
                c = _norm_candidate({
                    "videoId": t.get("videoId"), "title": t.get("title"),
                    "artist": artists[0].get("name") if artists else "",
                    "thumbnail": _best_thumbnail(t.get("thumbnails")),
                    "duration": 0,
                }, "trending")
                if c:
                    out.append(c)
                if len(out) >= limit:
                    break
            if out:
                return out
        except Exception as e:
            app.logger.warning("[rec] charts failed: %s", e)
    try:
        fb = ytmusic_search("top hits", limit=limit)
        return [c for s in (fb or []) if (c := _norm_candidate(s, "trending"))][:limit]
    except Exception as e:
        app.logger.warning("[rec] trending fallback failed: %s", e)
        return []


def _candidates_from_taste(profile: Dict[str, Any], limit: int = 20) -> List[Dict[str, Any]]:
    """Top scored songs from the user's own library (re-listen). No outbound search."""
    out: List[Dict[str, Any]] = []
    song_scores = profile.get("song_scores", {})
    song_meta = profile.get("song_meta", {})
    for vid, _sc in sorted(song_scores.items(), key=lambda kv: kv[1], reverse=True):
        m = song_meta.get(vid, {})
        if m.get("title"):
            c = _norm_candidate({"videoId": vid, "title": m.get("title"),
                                 "artist": m.get("artist")}, "taste_song")
            if c:
                out.append(c)
        if len(out) >= limit:
            break
    return out[:limit]


def _recent_plays(username: str, limit: int = 20) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    seen = set()
    for ev in read_user_events(username, limit=200):
        if ev.get("type") not in ("play", "complete"):
            continue
        vid = str(ev.get("videoId") or ev.get("video_id") or "")
        if not vid or vid in seen:
            continue
        seen.add(vid)
        c = _norm_candidate(ev, "recent")
        if c:
            out.append(c)
        if len(out) >= limit:
            break
    if len(out) < limit:
        # backfill from history store (Mongo-aware)
        try:
            rows = sorted(get_history_raw(username, limit=2000),
                          key=lambda x: _int_or(x.get("playedAt")), reverse=True)
            for r in rows:
                vid = r.get("videoId", "")
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                c = _norm_candidate(r, "recent")
                if c:
                    out.append(c)
                if len(out) >= limit:
                    break
        except Exception:
            pass
    return out


def _top_n(d: Dict[str, float], n: int) -> List[str]:
    return [k for k, _v in sorted(d.items(), key=lambda kv: kv[1], reverse=True)[:n] if k]


DEFAULT_RANK_WEIGHTS: Dict[str, float] = {
    "yt_related": 1.0, "same_artist": 0.8, "similar_artist": 0.6,
    "cooccurrence": 0.7, "trending": 0.4, "taste_song": 1.2,
    "taste_artist": 0.9, "recent": 0.5, "popularity": 0.3, "freshness": 0.2,
}


def _song_popularity() -> Dict[str, float]:
    try:
        con = db()
        try:
            rows = con.execute("SELECT video_id,artist,plays,completes,likes,skips FROM song_stats").fetchall()
        finally:
            con.close()
    except Exception:
        return {}
    pop: Dict[str, float] = {}
    for r in rows:
        try:
            # Skip compilation-channel rows left over from before the channel
            # filter — they must never boost junk for all users globally.
            try:
                if r["artist"] and _is_channel_artist(str(r["artist"] or "")):
                    continue
            except Exception:
                pass
            pop[r["video_id"]] = float(r["plays"] or 0) + 2.0 * float(r["completes"] or 0) \
                + 3.0 * float(r["likes"] or 0) - 1.0 * float(r["skips"] or 0)
        except Exception:
            continue
    if not pop:
        return {}
    mx = max(1.0, max(pop.values()))
    return {k: v / mx for k, v in pop.items()}


def _rank_candidates(candidates: List[Dict[str, Any]], profile: Dict[str, Any],
                     seed: Optional[Dict[str, Any]] = None,
                     weights: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
    """Score each candidate. Multiply by user taste, add popularity, subtract dislikes."""
    w = dict(DEFAULT_RANK_WEIGHTS)
    if weights:
        w.update(weights)
    song_scores = profile.get("song_scores", {})
    artist_scores = profile.get("artist_scores", {})
    genre_scores = profile.get("genre_scores", {}) or {}
    disliked = profile.get("disliked") or set()
    pop = _song_popularity()
    seed_artist = _canon_artist((seed or {}).get("artist")) if seed else ""
    # Canonical lookup: "Mohd. Irfan" history must boost "Mohammed Irfan"
    # candidates (and vice versa) instead of missing on spelling.
    canon_artist_scores = {_canon_artist(k): float(v) for k, v in (artist_scores or {}).items()}

    def _base(c: Dict[str, Any]) -> Tuple[float, str]:
        src = str(c.get("source") or "trending")
        base = float(w.get(src, 0.5))
        taste = float(song_scores.get(c["videoId"], 0))
        a = str(c.get("artist") or "")
        asc = float(artist_scores.get(a, artist_scores.get(a.strip(), 0)) or 0)
        if asc == 0 and a:
            asc = float(canon_artist_scores.get(_canon_artist(a), 0) or 0)
        score = base * 2.0 + taste * 0.4 + max(0.0, asc) * 0.25
        score += float(pop.get(c["videoId"], 0)) * float(w.get("popularity", 0.3)) * 2.0
        if seed_artist and a and _canon_artist(a) == seed_artist:
            score += 0.5
        if c["videoId"] in disliked:
            score -= 50.0
        return score, a

    # Phase 1: cheap base score for everything (no network).
    based: List[Tuple[float, Dict[str, Any], str]] = []
    for c in candidates:
        if not c.get("videoId"):
            continue
        s, a = _base(c)
        based.append((s, c, a))
    based.sort(key=lambda x: x[0], reverse=True)

    if not genre_scores:
        # Fast path: no genre affinities (cold/new user) → zero artist-info
        # network lookups. Previously this loop did 1-2 ytmusic calls per
        # unique artist on every home load.
        return [c for _s, c, _a in based]

    # Phase 2: genre boost only for the top slice that can actually render.
    TOP = 60
    head, tail = based[:TOP], based[TOP:]
    rescored: List[Tuple[float, Dict[str, Any]]] = []
    for s, c, a in head:
        if a and a != "Unknown artist":
            try:
                info = get_artist_info(a)
                for g in info.get("genres") or []:
                    s += float(genre_scores.get(str(g).lower(), 0)) * 0.05
            except Exception:
                pass
        rescored.append((s, c))
    rescored.sort(key=lambda x: x[0], reverse=True)
    return [c for _s, c in rescored] + [c for _s, c, _a in tail]


def _dedupe_tracks(tracks, exclude_ids=None, exclude_titles=None):
    exclude_ids = set(exclude_ids or [])
    seen_ids = set()
    seen_keys = set()
    out = []
    for t in tracks or []:
        vid = (t or {}).get("videoId")
        if not vid or vid in exclude_ids or vid in seen_ids:
            continue
        key = (_norm((t or {}).get("title")), _canon_artist((t or {}).get("artist")))
        if key in seen_keys:
            continue
        seen_ids.add(vid)
        seen_keys.add(key)
        out.append(t)
    return out


def _diversify(tracks: List[Dict[str, Any]], max_per_artist: int = 2,
               max_per_title_artist: int = 1,
               max_consecutive_same_artist: int = 1) -> List[Dict[str, Any]]:
    """Enforce no dup ids/titles, per-artist caps, avoid back-to-back same artist.

    Per-artist counting uses _canon_artist() so spelling variants
    ("Mohammed Irfan" vs "Mohammad Irfan" vs "Mohd. Irfan") share ONE
    budget instead of each getting a full allowance.
    """
    # pass 1: dedup + per-artist cap, keep ranking order
    pool: List[Dict[str, Any]] = []
    seen_ids: set = set()
    seen_ta: set = set()
    per_artist: Dict[str, int] = defaultdict(int)
    for t in tracks:
        vid = str(t.get("videoId") or "")
        ta = (_norm(t.get("title")), _canon_artist(t.get("artist")))
        if not vid or vid in seen_ids:
            continue
        if ta in seen_ta:
            continue
        if per_artist[ta[1]] >= max_per_artist:
            continue
        seen_ids.add(vid)
        seen_ta.add(ta)
        per_artist[ta[1]] += 1
        pool.append(t)
    if max_consecutive_same_artist > 1 or len(pool) <= 1:
        return pool
    # pass 2: greedy reorder to avoid same-artist neighbours, keep rank otherwise
    out: List[Dict[str, Any]] = []
    remaining = list(pool)
    while remaining:
        last_a = _canon_artist(out[-1].get("artist")) if out else ""
        pick_idx = -1
        for i, t in enumerate(remaining):
            if _canon_artist(t.get("artist")) != last_a or not last_a:
                pick_idx = i
                break
        if pick_idx < 0:
            # only same-artist tracks left: accept consecutive as last resort
            pick_idx = 0
        out.append(remaining.pop(pick_idx))
    return out


def _filter_disliked(tracks: List[Dict[str, Any]], profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    dis = set(profile.get("disliked") or set())
    if not dis:
        return list(tracks)
    return [t for t in tracks if str(t.get("videoId") or "") not in dis]


def _remove_seed(tracks: List[Dict[str, Any]], seed_video_id: str,
                 seed_title: str = "", seed_artist: str = "") -> List[Dict[str, Any]]:
    out = [t for t in tracks if str(t.get("videoId") or "") != str(seed_video_id or "")]
    if seed_title or seed_artist:
        out = _remove_same_title_artist(out, seed_title, seed_artist)
    return out


def _remove_same_title_artist(tracks: List[Dict[str, Any]], title: str,
                               artist: str) -> List[Dict[str, Any]]:
    ta = (_norm(title), _canon_artist(artist))
    if not ta[0] and not ta[1]:
        return list(tracks)
    return [t for t in tracks
            if (_norm(t.get("title")), _canon_artist(t.get("artist"))) != ta]


def _rail(title: str, songs: List[Dict[str, Any]]) -> Dict[str, Any]:
    # keep BOTH keys: existing clients read `songs`, spec examples use `items`
    return {"title": title, "songs": songs, "items": songs}

def get_home(username: str, limit_per_rail: int = 12) -> Dict[str, Any]:
    """Personalized Home feed. Keeps {quick_picks, rails[].songs} + additive items/cold_start."""
    profile = _build_taste_profile(username)
    if _is_cold_start(profile):
        return _cold_start_home()
    recent = _recent_plays(username, limit=20)
    # Fan-out: local sources (taste/cooc) and network (trending/charts) run
    # concurrently so home latency ~= slowest source, not the sum. Each join
    # has a timeout so one hung source can't stall the page.
    _song_keys = list(profile.get("song_scores", {}))[:50]
    _jobs = [
        ("taste", lambda: _candidates_from_taste(profile, limit=20)),
        ("cooc", lambda: _candidates_from_cooccurrence(_song_keys, limit=20)),
        ("trending", lambda: _candidates_from_trending(limit=15)),
    ]
    candidates: List[Dict[str, Any]] = []
    _pool = _futures.ThreadPoolExecutor(max_workers=3)
    try:
        _futs = [(label, _pool.submit(fn)) for label, fn in _jobs]
        for label, _f in _futs:
            try:
                candidates += _f.result(timeout=12) or []
            except _futures.TimeoutError:
                app.logger.warning("[rec] %s candidates timeout", label)
                _f.cancel()
            except Exception as e:
                app.logger.warning("[rec] %s candidates failed: %s", label, e)
    except Exception as e:
        app.logger.warning("[rec] fanout failed: %s", e)
    finally:
        # wait=False: never let one hung source stall the page at pool teardown.
        try:
            _pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            _pool.shutdown(wait=False)
    if not candidates:
        # offline fallback: re-listen to own library
        try:
            known = _user_song_library(username)
            for s in list(known.values())[:40]:
                c = _norm_candidate(s, "taste_song")
                if c:
                    candidates.append(c)
        except Exception:
            pass
    ranked = _rank_candidates(candidates, profile)
    ranked = _filter_disliked(ranked, profile)
    diversified = _diversify(ranked, max_per_artist=2)
    quick = diversified[:8]
    if len(quick) < 8:
        for r in recent:
            if r["videoId"] not in {x["videoId"] for x in quick}:
                quick.append(r)
            if len(quick) >= 8:
                break
    # Most-listened rail: global song_stats top (what everybody plays most).
    try:
        most = _most_played(limit_per_rail)
    except Exception:
        most = []
    # Fresh related rail: brand-new radio for the most recent play, so home
    # always shows new songs related to what is being played right now.
    # Bounded (12s) so one slow upstream can't stall the whole home feed.
    related: List[Dict[str, Any]] = []
    related_title = "Related to your recent plays"
    try:
        if recent:
            seed = recent[0] or {}
            sv = str(seed.get("videoId") or "")
            if sv:
                related_title = f"Related to “{(seed.get('title') or 'your recent')[:40]}”"
                _rel_pool = _futures.ThreadPoolExecutor(max_workers=1)
                try:
                    _rel_fut = _rel_pool.submit(
                        get_radio, sv, username, limit_per_rail,
                        str(seed.get("title") or ""),
                        str(seed.get("artist") or ""),
                    )
                    related = _rel_fut.result(timeout=12) or []
                except _futures.TimeoutError:
                    app.logger.warning("[rec] home related rail timeout")
                    related = []
                finally:
                    try:
                        _rel_pool.shutdown(wait=False, cancel_futures=True)
                    except TypeError:
                        _rel_pool.shutdown(wait=False)
    except Exception as e:
        app.logger.warning("[rec] home related rail failed: %s", e)
        related = []
    rails = [
        _rail("Listen again", recent[:limit_per_rail]),
        _rail("Recommended for you", diversified[:20]),
        _rail("More of what you like", diversified[20:40]),
        _rail("Quick picks", quick),
    ]
    if most:
        rails.insert(2, _rail("Most listened right now", most))
    if related:
        rails.insert(3, _rail(f"New related — {related_title}", related))
    return {
        "cold_start": False,
        "quick_picks": quick,
        "rails": rails,
    }


def get_recommendations(username, limit_per_rail=12):
    """Legacy wrapper — same shape as before plus additive cold_start/items keys."""
    try:
        data = get_home(username, limit_per_rail=limit_per_rail)
    except Exception as e:
        app.logger.warning("[rec] get_home failed, legacy fallback: %s", e)
        return _cold_start_home()
    # map new rail titles back to the exact legacy titles clients already render,
    # while keeping the new rails too (additive).
    by_title = {r["title"]: r["songs"] for r in data.get("rails", [])}
    rec = by_title.get("Recommended for you", [])
    more = by_title.get("More of what you like", [])
    recent = by_title.get("Listen again", [])
    quick = data.get("quick_picks", [])
    data["rails"] = [
        _rail("Quick picks", quick),
        _rail("Recently played", recent if recent else quick),
        _rail("Recommended for you", rec),
        _rail("More of what you like", more),
    ]
    # Carry the new discovery rails through (additive — old clients ignore
    # unknown titles, the web UI renders every rail generically).
    for title, songs in by_title.items():
        if title in ("Recommended for you", "More of what you like",
                     "Listen again", "Quick picks"):
            continue
        if songs:
            data["rails"].append(_rail(title, songs))
    return data


def _cold_start_home() -> Dict[str, Any]:
    """Charts + top-hits search mix, diversified, 3 rails. No personalization."""
    trending: List[Dict[str, Any]] = []
    hits: List[Dict[str, Any]] = []
    try:
        trending = _candidates_from_trending(limit=20)
    except Exception as e:
        app.logger.warning("[rec] cold trending failed: %s", e)
    try:
        raw = ytmusic_search("top hits 2025", limit=20)
        for s in raw or []:
            c = _norm_candidate(s, "trending")
            if c:
                hits.append(c)
    except Exception as e:
        app.logger.warning("[rec] cold hits failed: %s", e)
    mixed = _diversify(_rank_candidates(
        trending + hits,
        {"song_scores": {}, "artist_scores": {}, "genre_scores": {}, "disliked": set()},
    ), max_per_artist=2)
    if not mixed:
        mixed = trending + hits
    songs = mixed[:30]
    qp = songs[:8]
    rails = [
        _rail("Trending", songs[:12]),
        _rail("New releases", songs[8:22]),
        _rail("Popular right now", songs[12:30] or songs),
        _rail("Quick picks", qp),
        _rail("Trending now", songs[4:16] or songs),
        _rail("Popular", songs[8:20] or songs),
    ]
    # Cold accounts still get the global most-listened rail when the DB has
    # any engagement yet — real listening data beats generic charts.
    try:
        most = _most_played(12)
        if most:
            rails.insert(1, _rail("Most listened right now", most))
    except Exception:
        pass
    return {
        "cold_start": True,
        "quick_picks": qp,
        "rails": rails,
    }

def _pick_thumb(t: dict, vid: str) -> str:
    """Best thumbnail across ytmusic response shapes, else i.ytimg fallback."""
    try:
        thumbs = t.get("thumbnail") or []
        if isinstance(thumbs, list) and thumbs:
            url = (thumbs[-1] or {}).get("url")
            if url:
                return str(url)
        return _best_thumbnail(t.get("thumbnails"))
    except Exception:
        pass
    return yt_thumb(vid)


def _charts_songs(region: str = "US", limit: int = 15) -> List[Dict[str, Any]]:
    """Trending songs from ytmusic charts, tolerating both response shapes."""
    if _ytmusic is None:
        return []
    try:
        charts = _yt_cached(("charts", region), lambda: _get_charts_compat(region))
    except Exception as e:
        app.logger.warning("[rec] charts failed: %s", e)
        return []
    items: Any = _extract_chart_items(charts)
    # Newer ytmusicapi returns videos/artists charts without song videoIds.
    # Fall back to search so radio/home never go empty on Render.
    if not items:
        try:
            fb = ytmusic_search("top hits", limit=limit)
            return [c for s in (fb or []) if (c := _norm_candidate(s, "trending"))][:limit]
        except Exception:
            return []
    out: List[Dict[str, Any]] = []
    for t in (items or [])[:limit]:
        if not isinstance(t, dict):
            continue
        artists = t.get("artists") or []
        raw = ""
        if artists and isinstance(artists[0], dict):
            raw = artists[0].get("name") or ""
        # No author/channel fallback: uploader names are compilation channels
        # ("Best Songs 2023"), not singers. _norm_candidate drops them anyway.
        cleaned = _clean_artist_name(raw)
        if not cleaned:
            continue
        c = _norm_candidate({
            "videoId": t.get("videoId"),
            "title": t.get("title"),
            "artist": cleaned,
            "thumbnail": _pick_thumb(t, t.get("videoId") or ""),
            "duration": _fmt_duration(t.get("duration_seconds")),
        }, "trending")
        if c:
            out.append(c)
    return out


def _most_played(limit: int = 12) -> List[Dict[str, Any]]:
    """Global most-listened tracks from song_stats (all users combined).

    Ordered by weighted engagement (plays + 2*completes + 2*likes) so the
    rail reflects what is actually listened most, not just what charted.
    Compilation-channel artists and junk titles are dropped. song_stats has
    no thumbnail/duration columns, so artwork falls back to i.ytimg and
    duration is 0 (the client thumb() helper handles both).
    """
    try:
        limit = max(1, min(30, int(limit or 12)))
    except (TypeError, ValueError):
        limit = 12
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT video_id, title, artist,"
                " (plays + 2*completes + 2*likes) AS score,"
                " last_played FROM song_stats"
                " WHERE video_id IS NOT NULL AND video_id != ''"
                " ORDER BY score DESC, last_played DESC LIMIT ?",
                (limit * 3,),
            ).fetchall()
        finally:
            con.close()
    except Exception as e:
        app.logger.warning("[rec] most-played query failed: %s", e)
        return []
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for r in rows or []:
        try:
            vid = str((r["video_id"] if "video_id" in r.keys() else "") or "")
            title = str((r["title"] if "title" in r.keys() else "") or "")
            artist = str((r["artist"] if "artist" in r.keys() else "") or "")
        except Exception:
            continue
        if not vid or vid in seen:
            continue
        if not title:
            continue
        try:
            if _is_channel_artist(artist) or _is_junk_artist(artist):
                continue
            if _is_junk_title(title):
                continue
        except Exception:
            pass
        seen.add(vid)
        out.append({
            "videoId": vid,
            "title": title,
            "artist": artist or "Unknown artist",
            "thumbnail": yt_thumb(vid),
            "duration": 0,
        })
        if len(out) >= limit:
            break
    return out


def _radio_rotation_offset(seed_video_id: str, n: int, bucket_sec: int = 600) -> int:
    """Deterministic time-bucketed rotation so the same seed doesn't always
    surface the identical head track. The bucket (default 10 min) keeps the
    order stable inside one listening session but varies it across plays —
    fixing 'everytime it shows and plays same song next'. md5 (not hash())
    so every gunicorn worker rotates identically."""
    try:
        if n <= 1:
            return 0
        bucket = int(time.time() // bucket_sec)
        digest = hashlib.md5(f"{seed_video_id}:{bucket}".encode()).hexdigest()
        return int(digest[:8], 16) % min(n, 5)
    except Exception:
        return 0


def _personalized_fallback_queries(username: str | None, seed_artist: str,
                                     seed_title: str) -> List[str]:
    """Search queries for radio last-resort fill, most-personal first.

    Old code always led with the global "top hits" query, so every one of the
    300 users got the SAME compilation-channel tracks when watch/charts were
    blocked. Personal artist queries first mean a Weeknd listener fills from
    Weeknd/Dua Lipa searches while a Honey Singh listener fills from Honey
    Singh searches — different users, different queues. Generic "top hits"
    stays only as the final dead-end.
    """
    queries: List[str] = []
    seen: set = set()

    def _add(q: str) -> None:
        q = str(q or "").strip()
        if not q or q.lower() in seen:
            return
        # never search a compilation channel name — it only returns more junk
        if _is_channel_artist(q.replace(" top songs", "").replace(" hits", "")):
            return
        seen.add(q.lower())
        queries.append(q)

    # 1. this user's own heavy-rotation singers (Weeknd for one user,
    #    Honey Singh for another → different fill results per user)
    if username:
        try:
            prof = _build_taste_profile(username)
            for name, _sc in sorted((prof.get("artist_scores") or {}).items(),
                                    key=lambda kv: kv[1], reverse=True)[:3]:
                cleaned = _clean_artist_name(name)
                if cleaned and float(_sc or 0) > 0:
                    _add(f"{cleaned} top songs")
        except Exception:
            pass
    # 2. the seed's own singer (same-type music as what's playing now)
    cleaned_seed = _clean_artist_name(seed_artist)
    if cleaned_seed:
        _add(f"{cleaned_seed} top songs")
    # 3. global dead-end only
    _add("top hits")
    return queries or ["top hits"]


def _fetch_radio_pool(seed_video_id: str, artist_id: str | None,
                      artist: str, limit: int = 20) -> List[Dict[str, Any]]:
    """RAW candidate pool for one seed: network fetches only, no exclusions.

    Stages (song-only — every stage enforces _is_real_song / junk gates):
      0. get_song_related "You might also like" (PRIMARY song source)
      1. get_watch_playlist up-next (SECONDARY, videoType-filtered)
      2. seed artist's own top songs (capped at 3)
      3. related artists' tops (6 artists x 5, the similar-artist core)
      3b. same-genre search fill (only when the related pool is thin)
      4. trending top-up (only when still short)
    No per-request state (exclude_ids/artists, taste) enters here, so the
    result is safe to cache per seed. Callers apply _ok + ranking after.
    """
    candidates: List[Dict[str, Any]] = []

    # 0. Song radio (PRIMARY): individual songs most similar to the seed.
    # get_song_related needs the `related` browseId from the watch response;
    # its "You might also like" contents carry videoIds (songs) while the
    # "Recommended playlists" section (playlistId, no videoId) drops out.
    try:
        related_id = _watch_related_id_shared(seed_video_id)
        for t in _related_song_tracks(related_id, limit=20):
            if not isinstance(t, dict) or not _is_real_song(t):
                continue
            if _is_junk_title(str(t.get("title") or "")):
                continue
            raw = _artist_name(t)
            real = _clean_artist_name(raw)
            if not real or _is_junk_artist(real):
                continue
            candidates.append({
                "videoId": t.get("videoId"),
                "title": t.get("title"),
                "artist": real,
                "thumbnail": _pick_thumb(t, t.get("videoId") or ""),
                "duration": _fmt_duration(t.get("duration_seconds")),
                "_src": "related_songs",
            })
    except Exception as e:
        app.logger.warning("[rec] related-songs failed for %s: %s", seed_video_id, e)

    # 1. YouTube's own up-next (SECONDARY). videoType gate first: the watch
    # playlist mixes real songs (ATV/OMV) with albums/playlists/UGC uploads
    # ("Top Hits 8", "90's Flash Back Hits") — only songs enter the pool.
    # Real singer only: the artists array holds the singer; author/uploader
    # would be a compilation channel — never use it as artist.
    try:
        for t in _watch_tracks_shared(seed_video_id, limit=25):
            if not isinstance(t, dict) or not _is_real_song(t):
                continue
            if _is_junk_title(str(t.get("title") or "")):
                continue
            artists = t.get("artists") or []
            raw = ""
            if artists and isinstance(artists[0], dict):
                raw = artists[0].get("name") or ""
            if not raw:
                raw = str(t.get("artist") or "")
            real = _clean_artist_name(raw)
            if not real or _is_junk_artist(real):
                continue
            candidates.append({
                "videoId": t.get("videoId"),
                "title": t.get("title"),
                "artist": real,
                "thumbnail": _pick_thumb(t, t.get("videoId") or ""),
                "duration": _fmt_duration(t.get("length") or t.get("duration_seconds")),
                "_src": "upnext",
            })
    except Exception as e:
        app.logger.warning("watch_playlist failed for %s: %s", seed_video_id, e)

    # 2. Artist's own top songs (by artistId, NOT by name) — capped at 3.
    # YouTube plays 1-2 same-artist tracks per radio, not 6-12; the old cap
    # flooded the queue and, via re-seeding, locked it onto one artist
    # (image.png: 7+ "Mohammed Irfan" variants in a 10-song queue).
    if artist_id:
        try:
            for t in _artist_top_results_shared(artist_id)[:3]:
                if not isinstance(t, dict):
                    continue
                if _is_junk_title(str(t.get("title") or "")):
                    continue
                artists = t.get("artists") or []
                raw = ""
                if artists and isinstance(artists[0], dict):
                    raw = artists[0].get("name") or ""
                real = _clean_artist_name(raw) or _clean_artist_name(artist)
                if not real or _is_junk_artist(real):
                    continue
                candidates.append({
                    "videoId": t.get("videoId"),
                    "title": t.get("title"),
                    "artist": real,
                    "thumbnail": _pick_thumb(t, t.get("videoId") or ""),
                    "duration": _fmt_duration(t.get("duration_seconds")),
                    "_src": "artist",
                })
        except Exception as e:
            app.logger.warning("get_artist failed for %s: %s", artist_id, e)

    # 3. Similar artists (ytmusic related, by browseId — no search).
    # Widened to 6 artists x 5 so similar artists OUTNUMBER same-artist
    # candidates; this is the core of the YouTube-like mix.
    similar_count = 0
    if artist_id:
        try:
            for bid, rname in _related_artist_ids_shared(artist_id, max_artists=6):
                try:
                    for t in _artist_top_results_shared(bid)[:5]:
                        if not isinstance(t, dict):
                            continue
                        if _is_junk_title(str(t.get("title") or "")):
                            continue
                        artists = t.get("artists") or []
                        raw = ""
                        if artists and isinstance(artists[0], dict):
                            raw = artists[0].get("name") or ""
                        real = _clean_artist_name(raw) or _clean_artist_name(rname)
                        if not real or _is_junk_artist(real):
                            continue
                        candidates.append({
                            "videoId": t.get("videoId"),
                            "title": t.get("title"),
                            "artist": real,
                            "thumbnail": _pick_thumb(t, t.get("videoId") or ""),
                            "duration": _fmt_duration(t.get("duration_seconds")),
                            "_src": "similar_artist",
                        })
                        similar_count += 1
                except Exception:
                    continue
        except Exception as e:
            app.logger.warning("related artists failed: %s", e)

    # 3b. Same-genre fill (same TYPE of music, like YT) when the
    # related-artist pool is thin or missing (no related section, blocks).
    # Cached artist genres, one bounded search — cheap on Render.
    if similar_count < 6 and artist:
        try:
            genres = []
            try:
                genres = (get_artist_info(artist) or {}).get("genres") or []
            except Exception:
                genres = []
            if genres:
                g = str(genres[0])
                seen_ids = {c.get("videoId") for c in candidates}
                seen_ids.add(seed_video_id)
                for s in yt_search(f"{g} hits", limit=limit) or []:
                    c = _norm_candidate(s, "genre")
                    if c and c.get("videoId") not in seen_ids:
                        c["_src"] = "genre"
                        candidates.append(c)
                        seen_ids.add(c["videoId"])
                    if len(candidates) >= limit + 10:
                        break
        except Exception as e:
            app.logger.warning("genre fill failed: %s", e)

    # 4. Trending top-up only if short
    if len(candidates) < limit:
        try:
            for t in _charts_songs_shared(limit=15):
                t["_src"] = "trending"
                candidates.append(t)
        except Exception as e:
            app.logger.warning("charts failed: %s", e)

    return candidates


def get_radio(seed_video_id: str, username: str | None = None,
               limit: int = 20, seed_title: str = "", seed_artist: str = "",
               seed_meta: dict | None = None,
               exclude_ids: set | None = None,
               exclude_artists: set | None = None) -> list:
    """
    YouTube-style radio (songs only — never playlists/albums):
      0. get_song_related "You might also like" (PRIMARY song source)
      1. get_watch_playlist up-next (SECONDARY, videoType-filtered to
         MUSIC_VIDEO_TYPE_ATV/OMV; albums/playlists/UGC never enter)
      2. seed artist's own top songs by artistId (capped at 3, demoted:
         endless same-artist queues are what users complain about)
      3. related artists' tops by browseId (6 artists x 5 — the
         SIMILAR-artist core, outnumbers same-artist)
      3b. same-genre search fill (only when the related pool is thin)
      4. trending top-up (only to fill gaps)
      5. rank by source + capped taste + diversity (max 2 per artist)
    NEVER searches by title. Title is only used to reject duplicates.
    exclude_ids / exclude_artists: the client's queue already holds these
    (endless-refill mode). They are rejected in _ok so EVERY fill stage —
    watch, similar, trending, search, library — replaces them with fresh
    artists instead of stacking 7-9 of the same one across refills.
    """
    seed = seed_meta or _get_song_meta_shared(seed_video_id)
    title  = seed_title or seed.get("title") or ""
    artist = seed_artist or seed.get("artist") or ""
    artist_id = seed.get("artistId")
    # Canonicalised once: compared against _canon_artist(candidate) in _ok,
    # so "Mohammed Irfan" exclusions also block "Mohd. Irfan" variants.
    _x_ids = {str(v) for v in (exclude_ids or set()) if v}
    _x_artists = {_canon_artist(a) for a in (exclude_artists or set()) if a}
    _x_artists.discard("")

    # Per-seed raw pool cache (5 min, key radio:v2:{seed}:{artist_id}):
    # repeat plays reuse the fetched pool instead of re-hitting YouTube.
    # Only RAW tracks are cached — _ok exclusions, taste ranking and
    # diversification stay per-request so users never share personalization.
    # In-memory (not Redis): single Render free instance, and every
    # underlying fetch is TTL-cached anyway.
    _pool_key = "radio:v2:%s:%s" % (seed_video_id, artist_id or "")
    try:
        _pool_hit = _cache_get(_pool_key)
    except Exception:
        _pool_hit = None
    if isinstance(_pool_hit, list) and _pool_hit:
        candidates = [dict(c) for c in _pool_hit]
    else:
        candidates = _fetch_radio_pool(seed_video_id, artist_id, artist, limit)
        try:
            _cache_set(_pool_key, [dict(c) for c in candidates], ttl=300)
        except Exception:
            pass

    # --- HARD FILTERS (this is what kills "another song called Alone") ---
    # Clean the seed artist first: when the seed itself came from a
    # compilation upload, its stored artist may be the channel name
    # ("Best Songs 2023") — never seed exclusions/ranking off that.
    artist = _clean_artist_name(artist)
    nt_seed = _norm(title)
    na_seed = _canon_artist(artist)

    def _ok(t):
        if not (t or {}).get("videoId"):
            return False
        if t["videoId"] == seed_video_id:
            return False
        # Compilation-channel artists are never real singers — drop them so
        # Up Next shows Weeknd/Dua Lipa/Honey Singh, never "Mega Hit Mix".
        try:
            if _is_channel_artist(str(t.get("artist") or "")):
                return False
        except Exception:
            return False
        # Chart/playlist compilations are uploads, not songs — never autoplay
        # them ("Top 100 Songs 2026 (Billboard...)", "Top Hits 8",
        # "90's Flash Back Hits"). YT/Spotify play tracks.
        try:
            if _is_junk_title(str(t.get("title") or "")):
                return False
        except Exception:
            return False
        # Compilation-style artist/album names ("Top Hits Playlist —
        # Popular Songs", "Lumivox") are playlists, not singers.
        try:
            if _is_junk_artist(str(t.get("artist") or "")):
                return False
        except Exception:
            return False
        # endless-refill exclusions: ids / artists the client's queue
        # already holds (stops 7-9 stacking across refills). Canonical so
        # spelling variants ("Mohd. Irfan") can't slip past ("Mohammed Irfan").
        if _x_ids and str(t.get("videoId") or "") in _x_ids:
            return False
        if _x_artists and _canon_artist(t.get("artist")) in _x_artists:
            return False
        # same title (normalised) as the seed => reject, whoever the artist
        if nt_seed and _norm(t.get("title")) == nt_seed:
            return False
        # same artist AND same title-ish => reject (dup)
        if na_seed and _canon_artist(t.get("artist")) == na_seed and _norm(t.get("title")) == nt_seed:
            return False
        if _is_junk_version(t.get("title", "")):
            return False
        return True

    candidates = [c for c in candidates if _ok(c)]
    candidates = _dedupe_tracks(candidates)

    # --- rank: language journey + source + taste (single profile build) ---
    # YouTube-like behavior: the queue follows the seed's LANGUAGE
    # (Hindi seed -> Hindi next), rewards what you play most, buries what
    # you skip, and still slips in an occasional cross-language pick.
    seed_lang = _detect_lang(title, artist)
    for c in candidates:
        c["_lang"] = _detect_lang(c.get("title"), c.get("artist"))
        base = {
            "upnext": 3.0, "related_songs": 2.9, "similar_artist": 2.6,
            "genre": 2.2, "artist": 1.6, "trending": 1.0, "search": 0.8,
            "library": 0.5,
        }.get(c.get("_src"), 1.0)
        # Language journey: same language floats up hard (Hindi seed ->
        # Hindi next, relaxing -> relaxing via genre below); cross-language
        # is only demoted (never banned) so the mix still breathes.
        if seed_lang != "other":
            base += 1.5 if c["_lang"] == seed_lang else -0.7
        # Demote same-as-seed-artist tracks (canonical: spelling variants
        # count as the same singer). Non-upnext sources are pushed down
        # hard so DIFFERENT artists outrank them; YouTube's own up-next
        # picks keep a mild demotion so at most 1-2 familiar tracks survive
        # per 20-song queue instead of 7+.
        if na_seed and _canon_artist(c.get("artist")) == na_seed:
            base -= 1.2 if c.get("_src") != "upnext" else 0.4
        c["_score"] = base

    profile = None
    if username:
        try:
            profile = _build_taste_profile(username)
            raw_scores = profile.get("artist_scores", {}) or {}
            norm_scores = {_canon_artist(k): v for k, v in raw_scores.items()}
            song_scores = profile.get("song_scores", {}) or {}
            genre_scores = profile.get("genre_scores", {}) or {}
            # Heavy rotation: your top-5 artists get an extra push, like YT
            # mixing known favorites into the journey. Canonical so variant
            # spellings share one slot instead of each boosting separately.
            top_artists = { _canon_artist(k) for k, _v in
                            sorted(raw_scores.items(), key=lambda kv: kv[1],
                                   reverse=True)[:5] if _v > 0 }
            top_artists.discard("")
            top_genres = { str(g).lower() for g, _v in
                           sorted(genre_scores.items(), key=lambda kv: kv[1],
                                  reverse=True)[:3] if _v > 0 }
            genre_lookups = 0
            # Seed-type match: same TYPE of music as what's playing now
            # (relaxing seed -> relaxing next), independent of user history.
            # One cached lookup; empty when the seed singer is unknown.
            seed_genres: set = set()
            try:
                if artist:
                    seed_genres = {str(g).lower() for g in (
                        get_artist_info(artist) or {}).get("genres") or []}
            except Exception:
                seed_genres = set()
            # Genre lookups are cache-first and bounded: at most 5 fresh
            # network fetches per radio call, top candidates first.
            by_base = sorted(candidates, key=lambda x: x["_score"], reverse=True)
            for c in by_base[:25]:
                akey = _canon_artist(c.get("artist"))
                info = _artist_info.get(akey)
                if info is None and genre_lookups < 5 and akey:
                    try:
                        info = get_artist_info(c.get("artist"))
                        genre_lookups += 1
                    except Exception:
                        info = None
                if info:
                    try:
                        cg = {str(g).lower() for g in (info.get("genres") or [])}
                    except Exception:
                        cg = set()
                    if cg & top_genres:
                        c["_score"] += 0.5
                    if seed_genres and (cg & seed_genres):
                        c["_score"] += 0.6
            kept = []
            for c in candidates:
                akey = _canon_artist(c.get("artist"))
                ta = raw_scores.get(c.get("artist"), norm_scores.get(akey, 0))
                try:
                    ta = min(float(ta or 0), 8.0)  # capped: personalizes strongly, never runaway
                except (TypeError, ValueError):
                    ta = 0.0
                # Personal taste must OUTWEIGH the global source ordering
                # (upnext 3.0 vs trending 1.0 = 2.0 gap), otherwise two users
                # playing the same seed get the identical queue. 0.5*8+1.0 =
                # up to +5.0 for your heavy-rotation singers, so a Weeknd fan
                # and a Honey Singh fan see different orders from the same seed.
                c["_score"] += 0.5 * ta
                if akey in top_artists:
                    c["_score"] += 1.0
                # Beloved replay: a track you play on repeat may resurface.
                try:
                    ss = float(song_scores.get(str(c.get("videoId") or ""), 0) or 0)
                except (TypeError, ValueError):
                    ss = 0.0
                if ss > 8:
                    c["_score"] += 1.0
                # Skip victim: you keep skipping this exact track -> drop it.
                if ss < -3:
                    continue
                kept.append(c)
            candidates = kept
            candidates.sort(key=lambda x: x["_score"], reverse=True)
        except Exception:
            profile = None
            candidates.sort(key=lambda x: x["_score"], reverse=True)
    else:
        candidates.sort(key=lambda x: x["_score"], reverse=True)

    candidates = _diversify(candidates, max_per_artist=2)

    # Serendipity slot (YT-style "sometimes mixed"): if the top 8 are all
    # seed-language, pull the best cross-language pick up to position ~6.
    if seed_lang != "other" and len(candidates) > 7:
        try:
            top_langs = {c.get("_lang") for c in candidates[:8] if c.get("_lang")}
            if top_langs == {seed_lang}:
                best_i = -1
                for i in range(8, len(candidates)):
                    if candidates[i].get("_lang") not in (seed_lang, None):
                        best_i = i
                        break
                if best_i > 0:
                    candidates.insert(6, candidates.pop(best_i))
        except Exception:
            pass

    # --- if STILL short, get trending with different artists ---
    # Canonical cap: trending fill must not push an artist family past 2.
    if len(candidates) < limit:
        try:
            fill = _charts_songs(limit=15)
            fill = [f for f in fill if _ok(f)]
            have = {c.get("videoId") for c in candidates}
            have_canon_counts: Dict[str, int] = defaultdict(int)
            for c in candidates:
                have_canon_counts[_canon_artist(c.get("artist"))] += 1
            for f in _dedupe_tracks(fill):
                if f.get("videoId") not in have:
                    ak = _canon_artist(f.get("artist"))
                    if ak and have_canon_counts[ak] >= 2:
                        continue
                    candidates.append(f)
                    have.add(f.get("videoId"))
                    if ak:
                        have_canon_counts[ak] += 1
        except Exception:
            pass

    # --- last-resort: search fallbacks so radio NEVER returns empty on Render.
    # YouTube datacenter blocks kill watch/charts; search usually still works.
    # PERSONAL-FIRST order: the listener's own top singers, then the seed's
    # singer, generic "top hits" only as the final dead-end. The old code led
    # with "top hits" for everyone, which is exactly why all 300 users saw the
    # same compilation-channel tracks. The canonical cap still enforces max 2
    # per artist family on this path.
    if len(candidates) < limit:
        try:
            have = {c.get("videoId") for c in candidates}
            have.add(seed_video_id)
            have_canon_counts = defaultdict(int)
            for c in candidates:
                have_canon_counts[_canon_artist(c.get("artist"))] += 1
            queries = _personalized_fallback_queries(username, artist, title)
            for q in queries:
                try:
                    for s in yt_search(q, limit=limit) or []:
                        c = _norm_candidate(s, "search")
                        if not c or c.get("videoId") in have or not _ok(c):
                            continue
                        ak = _canon_artist(c.get("artist"))
                        if ak and have_canon_counts[ak] >= 2:
                            continue
                        c["_src"] = "search"
                        candidates.append(c)
                        have.add(c["videoId"])
                        if ak:
                            have_canon_counts[ak] += 1
                        if len(candidates) >= limit:
                            break
                except Exception:
                    continue
                if len(candidates) >= limit:
                    break
        except Exception:
            pass

    # --- final fallback: user's own library (offline-proof) ---
    if not candidates and username:
        try:
            known = _user_song_library(username)
            for s in list(known.values())[:limit]:
                c = _norm_candidate(s, "library")
                if c and _ok(c):
                    candidates.append(c)
                if len(candidates) >= limit:
                    break
        except Exception:
            pass

    if profile is not None:
        try:
            candidates = _filter_disliked(candidates, profile)
        except Exception:
            pass
    elif username:
        try:
            candidates = _filter_disliked(candidates, _build_taste_profile(username))
        except Exception:
            pass

    # Final variety pass: fill stages append AFTER the first _diversify, so
    # re-enforce max-2-per-artist-family + no back-to-back same artist here.
    # This is the guarantee behind "20 songs, different artists".
    try:
        candidates = _diversify(candidates, max_per_artist=2)
    except Exception:
        pass

    # Time-bucketed head rotation: without this the same seed deterministically
    # yields the identical head track on every play ("same song next every
    # time"). The rotation stays INSIDE the leading same-language run, so the
    # language journey guarantee (Hindi seed -> Hindi next) is never broken —
    # only WHICH related song leads varies, on a 10-minute bucket that keeps
    # one session's queue stable while varying the next-up head across plays.
    try:
        if len(candidates) > 1:
            head_lang = (candidates[0] or {}).get("_lang")
            run = 0
            for c in candidates:
                if (c or {}).get("_lang") == head_lang and run < 5:
                    run += 1
                else:
                    break
            if run > 1:
                off = _radio_rotation_offset(seed_video_id, run) % run
                if off:
                    candidates = candidates[off:run] + candidates[:off] + candidates[run:]
    except Exception:
        pass

    # strip internal fields
    for c in candidates:
        c.pop("_src", None)
        c.pop("_score", None)
        c.pop("_lang", None)

    return candidates[:limit]


def get_up_next(username, current_video_id, current_title, current_artist, limit=20):
    """Legacy wrapper kept for backwards compat — delegates to get_radio."""
    try:
        return get_radio(current_video_id, username, limit=limit,
                         seed_title=current_title or "", seed_artist=current_artist or "")
    except Exception as e:
        app.logger.warning("[rec] get_radio failed: %s", e)
        return []

# =========================================================
# XML → CSV migration
# =========================================================
def migrate_xml_to_csv():
    if not os.path.isdir(USERS_FOLDER): return
    for fn in sorted(os.listdir(USERS_FOLDER)):
        if not fn.endswith(".xml"): continue
        p = os.path.join(USERS_FOLDER, fn)
        if not os.path.isfile(p): continue
        username = fn[:-4]
        try:
            tree = ET.parse(p); root = tree.getroot()
            hist_rows, liked_rows = [], []
            hn = root.find("listening/history")
            if hn is not None:
                for t in hn.findall("track"):
                    hist_rows.append({"videoId":t.get("videoId",""), "title":t.get("title",""),
                                      "artist":t.get("artist",""), "thumbnail":t.get("thumbnail",""),
                                      "duration":t.get("duration","0"), "playedAt":t.get("playedAt","0"),
                                      "durationPlayed":"0", "completed":"0"})
            ln = root.find("liked_tracks")
            if ln is not None:
                for t in ln.findall("track"):
                    liked_rows.append({"videoId":t.get("videoId",""), "title":t.get("title",""),
                                       "artist":t.get("artist",""), "thumbnail":t.get("thumbnail",""),
                                       "duration":t.get("duration","0")})
            _write_csv(history_path(username), HISTORY_FIELDS, hist_rows)
            _write_csv(liked_path(username), LIKED_FIELDS, liked_rows)
            if not os.path.exists(search_path(username)):
                _write_csv(search_path(username), SEARCH_FIELDS, [])
            os.rename(p, p + ".migrated")
            print(f"[migrate] {username}: {len(hist_rows)} history, {len(liked_rows)} liked")
        except Exception as e:
            print(f"[migrate] failed on {fn}: {e}")

# =========================================================
# ytmusic helpers (metadata only — playback is client-side IFrame)
# =========================================================
def _fmt_duration(sec):
    if not sec: return 0
    if isinstance(sec, int): return sec
    try:
        p = str(sec).split(':')
        if len(p) == 2: return int(p[0])*60 + int(p[1])
        if len(p) == 3: return int(p[0])*3600 + int(p[1])*60 + int(p[2])
    except (ValueError, IndexError): pass
    return 0

def _best_thumbnail(thumbnails):
    if not thumbnails: return ''
    try:
        s = sorted(thumbnails, key=lambda t: t.get('width',0), reverse=True)
        # w500 (not w1000): halves image bytes, still retina-crisp in 148px rails.
        url = next((t.get('url','') for t in s if (t.get('width',0) or 0) <= 640), s[0].get('url',''))
        return re.sub(r'=w\d+-h\d+', '=w500-h500', url)
    except Exception:
        url = thumbnails[0].get('url','') if thumbnails else ''
        return re.sub(r'=w\d+-h\d+', '=w500-h500', url)

def ytmusic_search(q, limit=20):
    if _ytmusic is None: return None
    try:
        results = _ytmusic.search(q, filter='songs', limit=limit)
    except Exception as e:
        print(f"[ytmusic] search failed: {e}"); return None
    out = []
    for r in results:
        vid = r.get('videoId')
        if not vid: continue
        artists = r.get('artists') or []
        artist = artists[0].get('name','Unknown artist') if artists else 'Unknown artist'
        album = r.get('album') or {}
        out.append({
            "videoId": vid,
            "title": r.get('title') or 'Unknown title',
            "artist": artist,
            "thumbnail": _best_thumbnail(r.get('thumbnails')),
            "duration": _fmt_duration(r.get('duration_seconds') or r.get('duration')),
            "album": album.get('name',''),
        })
    return out

def _score_raw(item: dict, query: str = None) -> float:
    """Rank a raw search result so official/high-view recordings sort above
    covers, remixes, karaoke, slowed/sped-up edits and live cuts."""
    score = 0.0
    title  = (item.get("title") or "").lower()
    artist = (item.get("artist") or item.get("uploader") or "").lower()
    channel = (item.get("channel") or item.get("uploader") or "").lower()
    q = _norm(query) if query else ""

    # --- title match quality ---
    nt = _norm(title)
    if q and nt == q:
        score += 100
    elif q and nt.startswith(q + " "):
        score += 40
    elif q and q in nt:
        score += 15

    # --- penalise bad versions hard ---
    if _is_junk_version(title):
        score -= 80

    # --- chart/playlist compilations sink below everything: they are uploads,
    # not songs ("Top 100 Songs 2026 (Billboard...)", "Top Hits 8").
    # Stronger than the junk penalty so a real track always outranks them.
    try:
        if _is_junk_title(item.get("title") or ""):
            score -= 120
    except Exception:
        pass

    # --- channel quality ---
    if channel.endswith("- topic"):
        score += 60
    if "vevo" in channel:
        score += 35
    if "official" in channel:
        score += 20
    if "records" in channel or "music" in channel:
        score += 10

    # --- duration sanity: 90s..10min ---
    dur = item.get("duration") or item.get("duration_seconds") or 0
    if isinstance(dur, str) and ":" in dur:
        try:
            m, s = dur.split(":")[-2:]
            dur = int(m) * 60 + int(s)
        except Exception:
            dur = 0
    try:
        dur = float(dur or 0)
    except (TypeError, ValueError):
        dur = 0.0
    if dur and (dur < 90 or dur > 600):
        score -= 30

    # --- popularity ---
    vc = item.get("view_count") or item.get("viewCount") or item.get("views") or 0
    if isinstance(vc, str):
        vc = 0
    try:
        score += min(float(vc or 0) / 1_000_000, 20)
    except (TypeError, ValueError):
        pass

    return score

def _search_cache_key(q: str, limit: int) -> str:
    norm = re.sub(r"\s+", " ", (q or "").strip().lower())
    return f"search::{norm}::{limit}"


def _ytmusic_search_guarded(q: str, limit: int) -> List[Dict[str, Any]]:
    """ytmusic.search with a hard timeout so one slow upstream can't stall typing."""
    if _ytmusic is None:
        return []
    ex = _futures.ThreadPoolExecutor(max_workers=1)
    try:
        fut = ex.submit(ytmusic_search, q, limit)
        return fut.result(timeout=_YTMUSIC_TIMEOUT) or []
    except _futures.TimeoutError:
        app.logger.warning("ytmusic_search timeout q=%s", (q or "")[:60])
        return []
    except Exception as e:
        app.logger.warning("ytmusic_search failed: %s", e)
        return []
    finally:
        # NOTE: shutdown(wait=False) — a `with` block would wait for the hung
        # call on exit and defeat the timeout above. The stray worker finishes
        # on its own; its result is ignored.
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=False)


def yt_search(q: str, limit: int = 20):
    if not q or not q.strip():
        return []
    q = q.strip()
    key = _search_cache_key(q, limit)
    shared_key = "search:v2:" + q.lower() + ":" + str(int(limit))
    # Shared tier first: with more than one worker/instance, a hit here
    # avoids repeating upstream YouTube work in every process.
    if _use_shared():
        try:
            hit = _shared.shared_get(shared_key)
            if hit is not None:
                _cache_set(key, hit, ttl=300)
                return hit
        except Exception:
            pass
    # NOTE: `is not None` — empty lists are valid cached results (no-match).
    # A truthiness check would re-fetch no-match queries on every keystroke.
    cached = _cache_get(key)
    if cached is not None:
        return cached

    # Singleflight: concurrent identical queries share one fetch.
    with _SEARCH_INFLIGHT_LOCK:
        inflight = _SEARCH_INFLIGHT.get(key)
        if inflight is None:
            inflight = {"event": threading.Event()}
            _SEARCH_INFLIGHT[key] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        try:
            inflight["event"].wait(timeout=_YTMUSIC_TIMEOUT + 10)
        except Exception:
            pass
        hit = _cache_get(key)
        return hit if hit is not None else []

    try:
        results = _ytmusic_search_guarded(q, limit * 2)

        # drop junk versions unless nothing else exists
        clean = [r for r in results if not _is_junk_version(r.get("title", ""))]
        if not clean:
            clean = results

        # drop chart/playlist compilations ("Top 100 Songs 2026...") unless
        # nothing else exists — Up Next/search hold real songs, not uploads
        no_comp = [r for r in clean if not _is_compilation_title(r.get("title", ""))]
        if no_comp:
            clean = no_comp

        for r in clean:
            r["_score"] = _score_raw(r, q)
        clean.sort(key=lambda r: r["_score"], reverse=True)

        out = clean[:limit]
        for r in out:
            r.pop("_score", None)
        # Cache hits hard (user-approved stale tolerance); empties briefly so
        # repeated no-match queries don't refetch in a loop.
        _cache_set(key, out, ttl=(300 if not out else 3600))
        if _use_shared():
            try:
                _shared.shared_set(shared_key, out, 300 if not out else 3600)
            except Exception:
                pass
        return out
    finally:
        with _SEARCH_INFLIGHT_LOCK:
            _SEARCH_INFLIGHT.pop(key, None)
        try:
            inflight["event"].set()
        except Exception:
            pass



# =========================================================
# Auth routes
# =========================================================
@app.route("/log-in")
def login_page():
    # Already signed in → skip login so the browser session feels "remembered".
    if "username" in session:
        return redirect("/m/")
    return render_template("login.html")

@app.route("/login", methods=["POST"])
@rate_limit(10, "login")
def login():
    data = request.get_json()
    if not isinstance(data, dict): return jsonify({"success":False,"message":"Invalid request"})
    # str() coercion: non-string JSON (e.g. {"username": {"$gt": ""}}) must
    # never reach DB queries or .strip() — blocks NoSQL-operator injection
    # and TypeError 500s from crafted payloads.
    u = str(data.get("username") or "").strip()
    p = str(data.get("password") or "")
    if not u or not p: return jsonify({"success":False,"message":"Enter username and password"})
    if len(u) > 32 or len(p) > _MAX_PASSWORD_LEN:
        return jsonify({"success":False,"message":"Wrong credentials"})
    accounts = load_accounts()
    for a in accounts:
        if not isinstance(a, dict) or not isinstance(a.get("username"), str):
            continue
        if a["username"].lower() == u.lower():
            if _verify_password(a.get("password"), p):
                # auto-upgrade legacy plaintext -> scrypt hash
                if not _looks_like_hash(a.get("password")):
                    _upgrade_account_password(accounts, a["username"], p)
                session["username"] = a["username"]
                # Remember login across browser restarts (30-day cookie).
                # data.get("remember") is honoured when present; default True
                # so plain logins also persist.
                session.permanent = bool(data.get("remember", True))
                ensure_user_files(a["username"])
                return jsonify({"success":True})
            return jsonify({"success":False,"message":"Wrong credentials"})
    return jsonify({"success":False,"message":"No account found. Create one."})

@app.route("/register", methods=["POST"])
@rate_limit(10, "register")
def register():
    data = request.get_json()
    if not isinstance(data, dict): return jsonify({"success":False,"message":"Invalid request"})
    u = str(data.get("username") or "").strip()
    p = str(data.get("password") or "")
    if not u or not p: return jsonify({"success":False,"message":"Username and password required"})
    if not valid_username(u): return jsonify({"success":False,"message":"3-32 chars: letters, numbers, _ or -"})
    if len(p) < 4: return jsonify({"success":False,"message":"Password must be at least 4 characters"})
    if len(p) > _MAX_PASSWORD_LEN: return jsonify({"success":False,"message":"Password too long"})
    if username_exists(u): return jsonify({"success":False,"message":"Username already exists"})
    accounts = load_accounts(); accounts.append({"username":u, "password":_hash_password(p)})
    save_accounts(accounts); ensure_user_files(u)
    session["username"] = u
    session.permanent = True  # new accounts stay signed in
    return jsonify({"success":True})

@app.route("/logout")
def logout():
    session.clear(); return redirect("/log-in")

@app.route("/")
def home():
    if "username" not in session:
        return redirect("/log-in")
    return send_from_directory(RENDERER_DIR, "mobile.html")


@app.route("/logo.jpg")
def brand_logo():
    """Original Synapse Music artwork from the root `img upload` folder."""
    return send_from_directory(UPLOAD_DIR, "logo.jpg")


@app.route("/favicon.ico")
def favicon():
    """Use the real Synapse mark as the favicon."""
    return send_from_directory(RENDERER_DIR, "logo-mark.png", mimetype="image/png")


@app.after_request
def _add_perf_headers(resp):
    """Fast repeat loads: cache static JS long, never cache personalized APIs."""
    try:
        path = request.path or ""
        if path == "/m/sw.js":
            resp.headers["Cache-Control"] = "no-cache, max-age=0"
        elif path.startswith("/m/") or path in ("/favicon.ico", "/logo.jpg"):
            # send_from_directory defaults to `no-cache`; setdefault() was a
            # no-op here. Assign explicitly. JS must revalidate so a deployed
            # player fix is not hidden behind a year-long immutable cache.
            if path.endswith(".js"):
                resp.headers["Cache-Control"] = "no-cache, max-age=0, must-revalidate"
            else:
                resp.headers["Cache-Control"] = "public, max-age=86400"
        elif path.startswith("/api/home") or path.startswith("/api/radio-mix") \
                or path.startswith("/api/search-music") or path == "/api/profile" \
                or path.startswith("/api/lyrics"):
            # personalized but cheap to revalidate; SWR cache lives server-side
            resp.headers["Cache-Control"] = "private, max-age=60"
            resp.headers["Vary"] = "Cookie"
        elif path.startswith("/api/stream/") or path.startswith("/api/audio/"):
            # Audio streams are deliberately cacheable by the browser.
            resp.headers.setdefault("Cache-Control", "public, max-age=1800")
        elif path.startswith("/api/") or path in ("/log-in", "/log-out"):
            # Auth, playlists, liked songs, history: never cached by a proxy.
            resp.headers["Cache-Control"] = "no-store"
            resp.headers["Vary"] = "Cookie"
    except Exception:
        pass
    return resp
# =========================================================
# Player routes (web-only: single mobile.html UI for PC + mobile)
# =========================================================
def _req(): return "username" in session

@app.route("/app/")
def player_index():
    # Legacy desktop path: the Electron/desktop UI was removed.
    if not _req():
        return redirect("/log-in")
    return redirect("/")

@app.route("/app/<path:f>")
def player_static(f):
    # Legacy desktop path: redirect to the web player.
    if not _req(): return redirect("/log-in")
    return redirect("/")

@app.route("/m/")
def mobile_index():
    if not _req(): return redirect("/log-in")
    return send_from_directory(RENDERER_DIR, "mobile.html")

@app.route("/m/<path:f>")
def mobile_static(f):
    # PWA assets must be reachable before sign-in so the app stays installable.
    if f in ("manifest.webmanifest", "sw.js", "icon-192.png", "icon-512.png",
             "apple-touch-icon.png", "logo-mark.png"):
        resp = send_from_directory(RENDERER_DIR, f)
        if f.endswith("webmanifest"):
            resp.headers["Content-Type"] = "application/manifest+json"
        if f == "sw.js":
            resp.headers["Service-Worker-Allowed"] = "/"
        return resp
    if not _req(): return redirect("/log-in")
    return send_from_directory(RENDERER_DIR, f)

# =========================================================
# Music API
# =========================================================
@app.route("/api/search-music")
@rate_limit(30, "search-music")
def api_search():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    q = request.args.get("q","").strip()
    # Encoding debug (&-audit): if a client forgot encodeURIComponent, a raw
    # '&' in the value (e.g. 'Tamiga & 2Bad') would split into separate
    # params. Log raw vs decoded so that class of bug is visible server-side.
    try:
        raw_qs = request.query_string.decode("utf-8", "ignore") if hasattr(request, "query_string") else ""
        if ("&" in q) or ("%26" in raw_qs.lower()) or ("2Bad" in raw_qs and "artist" not in raw_qs):
            app.logger.debug("[api/search] raw=%r decoded_q=%r", raw_qs[:200], q[:200])
    except Exception:
        pass
    if not q: return jsonify({"songs":[], "has_more": False, "offset": 0})
    try:
        limit = max(1, min(60, int(request.args.get("limit") or 20)))
        offset = max(0, min(240, int(request.args.get("offset") or 0)))
        # One larger cached pool serves every page of the same query, so
        # "Load more" never repeats an upstream YouTube call.
        pool_size = min(300, max(100, offset + limit + 20))
        pool = yt_search(q, limit=pool_size)
        page = pool[offset:offset + limit]
        return jsonify({"songs": page, "offset": offset, "limit": limit,
                        "has_more": len(pool) > offset + limit})
    except Exception as e:
        print("[api/search] crashed:", e)
        return jsonify({"songs":[],"error":str(e)}), 500


_LYRICS_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_LYRICS_INFLIGHT: Dict[str, Dict[str, Any]] = {}
_LYRICS_INFLIGHT_LOCK = threading.Lock()


def _lyrics_cache_get(vid: str) -> Optional[Dict[str, Any]]:
    """Cached lyrics payload or None. Shared Redis first, local LRU fallback."""
    if _use_shared():
        try:
            raw = _shared.shared_get(f"lyrics:v2:{vid}")
            if raw:
                d = json.loads(raw)
                if isinstance(d, dict) and "lyrics" in d:
                    return d
        except Exception:
            pass
    try:
        hit = _cache_get(f"lyrics:v2:{vid}")
        if isinstance(hit, dict) and "lyrics" in hit:
            return hit
    except Exception:
        pass
    return None


def _lyrics_cache_set(vid: str, payload: Dict[str, Any], ttl: int) -> None:
    if _use_shared():
        try:
            _shared.shared_set(f"lyrics:v2:{vid}", json.dumps(payload), ttl)
        except Exception:
            pass
    try:
        _cache_set(f"lyrics:v2:{vid}", payload, ttl=ttl)
    except Exception:
        pass


def _parse_lyric_lines(raw: Any) -> Optional[List[Dict[str, Any]]]:
    """Timed-lyrics list -> [{"t": seconds, "text": line}] or None."""
    if not isinstance(raw, list) or not raw:
        return None
    out: List[Dict[str, Any]] = []
    for l in raw:
        try:
            if isinstance(l, dict):
                tx = l.get("text")
                st = l.get("start_time", l.get("startTime", 0))
            else:
                tx = getattr(l, "text", None)
                st = getattr(l, "start_time", 0)
            tx = str(tx or "").strip()
            if not tx:
                continue
            try:
                tsec = float(st or 0) / 1000.0
            except (TypeError, ValueError):
                tsec = 0.0
            out.append({"t": round(max(0.0, tsec), 2), "text": tx})
        except Exception:
            continue
    return out or None


def _normalise_lyrics_data(data: Any) -> Dict[str, Any]:
    """yt get_lyrics payload -> {"lyrics", "source", "lines"} (lines optional)."""
    empty: Dict[str, Any] = {"lyrics": None, "source": None, "lines": None}
    if not isinstance(data, dict):
        return empty
    raw = data.get("lyrics") or None
    lines = _parse_lyric_lines(raw)
    if lines is not None:
        text: Optional[str] = "\n".join(p["text"] for p in lines)
    elif isinstance(raw, str) and raw.strip():
        text = raw
    else:
        text = None
    src = data.get("source") or None
    if isinstance(src, str):
        src = re.sub(r"^\s*source\s*:\s*", "", src, flags=re.IGNORECASE).strip() or None
    else:
        src = None
    return {"lyrics": text, "source": src, "lines": lines}


def _fetch_lyrics_uncached(video_id: str) -> Dict[str, Any]:
    """Upstream fetch: watch playlist -> lyrics browseId -> get_lyrics.

    Timed lines first (one call with timestamps=True; falls back to plain
    when YouTube has no timed data, then to an untimed call). Returns
    {"lyrics": str|None, "source": str|None, "lines": [...]|None}.
    Raises on transport failure (caller maps to 502).
    """
    if _ytmusic is None:
        raise RuntimeError("ytmusic unavailable")
    watch = _ytmusic.get_watch_playlist(video_id, limit=5)
    lyrics_id = (watch or {}).get("lyrics") if isinstance(watch, dict) else None
    if not lyrics_id:
        return {"lyrics": None, "source": None, "lines": None}
    try:
        return _normalise_lyrics_data(_ytmusic.get_lyrics(lyrics_id, timestamps=True))
    except Exception:
        pass
    return _normalise_lyrics_data(_ytmusic.get_lyrics(lyrics_id))


@app.route("/api/lyrics")
@rate_limit(30, "lyrics")
def api_lyrics():
    """Lyrics for one track: {"lyrics": str|null, "source": str|null,
    "lines": [{t, text}]|null} (lines = timed sync data when available).

    Positive results cache 24h (lyrics never change); "no lyrics" caches
    30min so skipped songs don't hammer YouTube. Concurrent identical
    requests share one upstream fetch (singleflight)."""
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    v = (request.args.get("v") or "").strip()
    if not _LYRICS_ID_RE.fullmatch(v):
        return jsonify({"error": "bad_video_id"}), 400
    hit = _lyrics_cache_get(v)
    if hit is not None:
        return jsonify({"lyrics": hit.get("lyrics"), "source": hit.get("source"),
                        "lines": hit.get("lines")})
    # Singleflight: concurrent identical requests share one fetch.
    with _LYRICS_INFLIGHT_LOCK:
        inflight = _LYRICS_INFLIGHT.get(v)
        if inflight is None:
            inflight = {"event": threading.Event()}
            _LYRICS_INFLIGHT[v] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        try:
            inflight["event"].wait(timeout=_YTMUSIC_TIMEOUT + 10)
        except Exception:
            pass
        hit2 = _lyrics_cache_get(v)
        if hit2 is not None:
            return jsonify({"lyrics": hit2.get("lyrics"), "source": hit2.get("source"),
                            "lines": hit2.get("lines")})
        return jsonify({"error": "fetch_failed"}), 502
    try:
        # Hard timeout so one slow upstream can't stall the panel.
        ex = _futures.ThreadPoolExecutor(max_workers=1)
        try:
            fut = ex.submit(_fetch_lyrics_uncached, v)
            payload = fut.result(timeout=_YTMUSIC_TIMEOUT * 2)
        finally:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                ex.shutdown(wait=False)
        _lyrics_cache_set(v, payload, 86400 if payload.get("lyrics") else 1800)
        return jsonify({"lyrics": payload.get("lyrics"), "source": payload.get("source"),
                        "lines": payload.get("lines")})
    except Exception as e:
        app.logger.warning("lyrics fetch failed v=%s err=%s", v, str(e)[:200])
        return jsonify({"error": "fetch_failed"}), 502
    finally:
        with _LYRICS_INFLIGHT_LOCK:
            _LYRICS_INFLIGHT.pop(v, None)
        try:
            inflight["event"].set()
        except Exception:
            pass


@app.route("/healthz")
def healthz():
    """Liveness probe. Playback is client-side (YouTube IFrame API), so the
    server reports only that it is up — no extractor state to check."""
    return jsonify({"ok": True})


@app.route("/healthz/details")
def healthz_details():
    """Signed-in diagnostics: Atlas + shared-cache health, no secrets."""
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    details = {"ok": True}
    try:
        details["mongo"] = _mongo.ping() if _use_mongo() else {"enabled": False}
    except Exception as e:
        details["mongo"] = {"enabled": bool(_use_mongo()), "error": type(e).__name__}
    try:
        details["cache"] = _shared.ping() if _shared else {"enabled": False}
    except Exception as e:
        details["cache"] = {"error": type(e).__name__}
    resp = jsonify(details)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/health")
def health():
    """Uptime-monitor probe (e.g. UptimeRobot, every 5 min).

    Tiny + unauthenticated, no DB / API / file I/O so it can never block.
    Render's own probe uses /healthz; this alias exists because monitors
    conventionally expect /health."""
    resp = jsonify({"status": "ok"})
    resp.headers["Cache-Control"] = "no-store"
    return resp

def login_required(fn):
    @wraps(fn)
    def _w(*a, **kw):
        if not _req():
            return jsonify({"error": "unauthorized"}), 401
        return fn(*a, **kw)
    return _w


def _refresh_home_async(username: str) -> None:
    """Recompute home in the background and refresh the cache (SWR)."""
    with _HOME_CACHE_LOCK:
        if username in _HOME_REFRESHING:
            return
        _HOME_REFRESHING.add(username)

    def _run():
        try:
            data = get_recommendations(username)
            now = time.time()
            with _HOME_CACHE_LOCK:
                _HOME_CACHE[username] = (now + _HOME_CACHE_TTL, now + _HOME_STALE_TTL, data)
        except Exception as e:
            app.logger.warning("[api/home] background refresh failed: %s", e)
        finally:
            with _HOME_CACHE_LOCK:
                _HOME_REFRESHING.discard(username)

    try:
        threading.Thread(target=_run, daemon=True).start()
    except Exception:
        with _HOME_CACHE_LOCK:
            _HOME_REFRESHING.discard(username)


# =========================================================
# Shared (Redis w/ local fallback) upstream cache — v1 keys.
# Strictly additive: new wrappers only; no existing function
# modified here. Every path fails open to uncached behavior.
# =========================================================
# Cache TTLs (all v1-prefixed keys)
#   search:hits   1h   (existing — unchanged)
#   search:empty  5m   (existing — unchanged)
#   lyrics:hits   24h  (existing — unchanged)
#   lyrics:empty  30m  (existing — unchanged)
#   radio:watch   15m  (new)
#   artist:top    1h   (new)
#   artist:related 1h  (new)
#   artist:full   1h   (new — raw get_artist, same TTL as tops)
#   charts        30m  (new)
#   song          24h  (new)
#   home:user     60s  (new)
_RADIO_INFLIGHT: Dict[str, Dict[str, Any]] = {}
_RADIO_INFLIGHT_LOCK = threading.Lock()


def _shared_json_get(key: str):
    """Parsed JSON from shared cache, or None. Never raises."""
    if _shared is None:
        return None
    try:
        raw = _shared.shared_get(key)
    except Exception:
        return None
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None  # corrupt entry — caller falls through


def _shared_json_set(key: str, obj: Any, ttl: int) -> None:
    """Best-effort shared write. Never raises, never logs values."""
    if _shared is None:
        return
    try:
        _shared.shared_set(key, json.dumps(obj), ttl)
    except Exception:
        pass


def _radio_singleflight(key: str, fn):
    """Same owner/event pattern as search singleflight: concurrent
    identical upstream fetches share one call. Never raises."""
    with _RADIO_INFLIGHT_LOCK:
        inflight = _RADIO_INFLIGHT.get(key)
        if inflight is None:
            inflight = {"event": threading.Event(), "result": None}
            _RADIO_INFLIGHT[key] = inflight
            owner = True
        else:
            owner = False
    if not owner:
        try:
            inflight["event"].wait(timeout=_YTMUSIC_TIMEOUT + 10)
        except Exception:
            pass
        return inflight.get("result")
    try:
        inflight["result"] = fn()
        return inflight["result"]
    finally:
        with _RADIO_INFLIGHT_LOCK:
            _RADIO_INFLIGHT.pop(key, None)
        try:
            inflight["event"].set()
        except Exception:
            pass


def _get_watch_playlist_cached(video_id: str, limit: int = 25):
    """Raw get_watch_playlist dict ({tracks, related}), shared-cached 15m.

    Only the upstream result is cached — downstream filtering/ranking
    re-runs every request, so filter fixes apply without invalidation.
    Delegates to the existing helpers (never calls yt directly) so their
    behavior — and test doubles — stay in effect.
    """
    lim = int(limit or 25)
    key = f"radio:v1:watch:{video_id}:{lim}"
    hit = _shared_json_get(key)
    if isinstance(hit, dict):
        return hit

    def _fetch():
        try:
            tracks = _watch_tracks(video_id, limit=lim) or []
        except Exception:
            tracks = []
        related = ""
        if lim == 5:
            try:
                related = _watch_related_id(video_id) or ""
            except Exception:
                related = ""
        return {"tracks": tracks, "related": related}

    result = _radio_singleflight(f"radio:v1:sf:{video_id}:{lim}", _fetch)
    if isinstance(result, dict) and (result.get("tracks") or result.get("related")):
        _shared_json_set(key, result, 900)  # 15 minutes
    return result if isinstance(result, dict) else {}


def _watch_tracks_shared(video_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    """Raw watch tracks via shared cache (pre-filter upstream list)."""
    try:
        data = _get_watch_playlist_cached(video_id, limit=limit)
        tracks = data.get("tracks") if isinstance(data, dict) else None
        return tracks or []
    except Exception:
        return []


def _watch_related_id_shared(video_id: str) -> str:
    """The `related` browseId via shared cache (limit 5 like original)."""
    try:
        data = _get_watch_playlist_cached(video_id, limit=5)
        return str(data.get("related") or "")
    except Exception:
        return ""


def _artist_top_results_shared(artist_id: str) -> List[Dict[str, Any]]:
    """Raw get_artist songs.results via shared cache (1h)."""
    if not artist_id:
        return []
    key = f"artist:v1:top:{artist_id}"
    hit = _shared_json_get(key)
    if isinstance(hit, list):
        return hit

    def _fetch():
        try:
            return _artist_top_results(artist_id) or []
        except Exception as e:
            app.logger.warning("[rec] get_artist failed %s: %s", artist_id, e)
            return []

    result = _radio_singleflight(f"artist:v1:sf:{artist_id}", _fetch)
    if isinstance(result, list) and result:
        _shared_json_set(key, result, 3600)  # 1 hour
    return result if isinstance(result, list) else []


def _related_artist_ids_shared(artist_id: str, max_artists: int = 5) -> List[Tuple[str, str]]:
    """Related (browseId, name) pairs via shared cache (1h)."""
    if not artist_id:
        return []
    key = f"artist:v1:related:{artist_id}:{int(max_artists)}"
    hit = _shared_json_get(key)
    if isinstance(hit, list):
        try:
            return [(str(a[0]), str(a[1])) for a in hit if isinstance(a, (list, tuple)) and len(a) >= 2]
        except Exception:
            pass

    def _fetch():
        try:
            return _related_artist_ids(artist_id, max_artists=max_artists) or []
        except Exception as e:
            app.logger.warning("[rec] related lookup failed '%s': %s", artist_id, e)
            return []

    result = _fetch()
    if result:
        try:
            _shared_json_set(key, [list(p) for p in result], 3600)  # 1 hour
        except Exception:
            pass
    return result if isinstance(result, list) else []


def _get_artist_raw_shared(artist_id: str) -> Dict[str, Any]:
    """Raw get_artist dict via shared cache (1h). Same upstream response
    (and TTL) as the tops wrapper; kept for direct metadata callers."""
    if not artist_id or _ytmusic is None:
        return {}
    key = f"artist:v1:full:{artist_id}"
    hit = _shared_json_get(key)
    if isinstance(hit, dict):
        return hit
    try:
        data = _ytmusic.get_artist(artist_id)
    except Exception as e:
        app.logger.warning("[rec] get_artist failed %s: %s", artist_id, e)
        return {}
    if isinstance(data, dict) and data:
        _shared_json_set(key, data, 3600)  # 1 hour
    return data if isinstance(data, dict) else {}


def _charts_songs_shared(region: str = "US", limit: int = 15) -> List[Dict[str, Any]]:
    """Trending candidates via shared cache (30m)."""
    key = f"charts:v1:{region}:{int(limit)}"
    hit = _shared_json_get(key)
    if isinstance(hit, list):
        return hit
    try:
        result = _charts_songs(region=region, limit=limit) or []
    except Exception as e:
        app.logger.warning("[rec] charts failed: %s", e)
        return []
    if result:
        _shared_json_set(key, result, 1800)  # 30 minutes
    return result


def _get_song_meta_shared(video_id: str) -> dict:
    """Seed/song metadata dict via shared cache (24h, like song TTL)."""
    vid = str(video_id or "")
    if not vid:
        return {"videoId": vid, "title": "", "artist": "", "artistId": None,
                "thumbnail": yt_thumb(vid), "duration": None}
    key = f"song:v1:{vid}"
    hit = _shared_json_get(key)
    if isinstance(hit, dict) and hit.get("videoId") == vid:
        return hit
    try:
        meta = get_song_meta(vid)
    except Exception:
        return {"videoId": vid, "title": "", "artist": "", "artistId": None,
                "thumbnail": yt_thumb(vid), "duration": None}
    if isinstance(meta, dict) and meta.get("videoId") == vid:
        _shared_json_set(key, meta, 86400)  # 24 hours
    return meta if isinstance(meta, dict) else {}


def _home_shared_get(username: str):
    """Per-user home dict from shared cache, or None. Never raises."""
    try:
        u = re.sub(r"[^A-Za-z0-9_-]", "_", str(username or ""))
        hit = _shared_json_get(f"home:v1:{u}")
        return hit if isinstance(hit, dict) else None
    except Exception:
        return None


def _home_shared_set(username: str, data: Any) -> None:
    """Best-effort per-user home write (60s). Never raises."""
    try:
        u = re.sub(r"[^A-Za-z0-9_-]", "_", str(username or ""))
        _shared_json_set(f"home:v1:{u}", data, 60)
    except Exception:
        pass


@app.route("/api/home")
def api_home():
    """Personalized Home page. ?refresh=1 bypasses cache.

    Stale-while-revalidate: fresh cache returns instantly; stale cache
    returns instantly AND triggers a background refresh; miss computes."""
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    u = session["username"]
    refresh = str(request.args.get("refresh") or "") == "1"
    if not refresh:
        with _HOME_CACHE_LOCK:
            hit = _HOME_CACHE.get(u)
        if hit:
            try:
                fresh_until, stale_until = hit[0], hit[1]
                data = hit[2]
            except (IndexError, TypeError):
                fresh_until, stale_until, data = 0, 0, None
            now = time.time()
            if data is not None and fresh_until > now:
                return jsonify(data)
            if data is not None and stale_until > now:
                _refresh_home_async(u)
                return jsonify(data)
        # Shared per-user cache (60s): survives restarts, shared across
        # instances. In-memory SWR above stays the first check.
        shared_hit = _home_shared_get(u)
        if shared_hit is not None:
            now = time.time()
            with _HOME_CACHE_LOCK:
                _HOME_CACHE[u] = (now + _HOME_CACHE_TTL, now + _HOME_STALE_TTL, shared_hit)
            return jsonify(shared_hit)
    try:
        data = get_recommendations(u)
        now = time.time()
        with _HOME_CACHE_LOCK:
            _HOME_CACHE[u] = (now + _HOME_CACHE_TTL, now + _HOME_STALE_TTL, data)
        _home_shared_set(u, data)
        return jsonify(data)
    except Exception as e:
        app.logger.warning("[api/home] crashed: %s", e)
        return jsonify({"quick_picks": [], "rails": [], "error": str(e)}), 500

@app.route("/api/search-log", methods=["POST"])
def api_search_log():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    d = request.get_json(silent=True) or {}
    q = (d.get("query") or "").strip()
    if q:
        add_search(session["username"], q)
        try:
            log_event(session["username"], "search", query=q)
        except Exception as e:
            app.logger.warning("[api/search-log] event failed: %s", e)
    return jsonify({"success":True})

@app.route("/api/search-history")
def api_search_history():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    return jsonify({"searches": get_searches(session["username"])})



@app.route("/api/liked-songs", methods=["GET"])
def api_liked_get():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    return jsonify({"songs": get_liked(session["username"])})

@app.route("/api/liked-songs", methods=["POST"])
def api_liked_post():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    s = request.get_json(silent=True) or {}
    if not s.get("videoId"): return jsonify({"error":"missing videoId"}), 400
    add_liked(session["username"], s)
    try:
        log_event(session["username"], "like", videoId=s.get("videoId", ""),
                  title=s.get("title", ""), artist=s.get("artist", ""),
                  thumbnail=s.get("thumbnail", ""), duration=s.get("duration", 0))
    except Exception as e:
        app.logger.warning("[api/liked] event failed: %s", e)
    return jsonify({"success":True})

@app.route("/api/liked-songs/<vid>", methods=["DELETE"])
def api_liked_delete(vid):
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    remove_liked(session["username"], vid)
    try:
        log_event(session["username"], "unlike", videoId=vid)
    except Exception as e:
        app.logger.warning("[api/unlike] event failed: %s", e)
    return jsonify({"success":True})

@app.route("/api/history", methods=["GET"])
def api_history_get():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    return jsonify({"songs": get_history(session["username"])})

@app.route("/api/history", methods=["POST"])
def api_history_post():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    s = request.get_json(silent=True) or {}
    if not s.get("videoId"): return jsonify({"error":"missing videoId"}), 400
    # keep legacy CSV write (backwards compat)
    add_history(session["username"], s)
    # richer event log (backwards compat inference)
    try:
        et, pos, dur = _infer_event_type(s)
        ts_raw = s.get("playedAt") or s.get("ts") or 0
        try:
            ts = int(int(ts_raw) / 1000) if int(ts_raw) > 10**12 else int(ts_raw or time.time())
        except (TypeError, ValueError):
            ts = int(time.time())
        log_event(session["username"], et, videoId=s.get("videoId", ""),
                  title=s.get("title", ""), artist=s.get("artist", ""),
                  thumbnail=s.get("thumbnail", ""), duration=s.get("duration", dur),
                  position=s.get("position", pos),
                  context=s.get("context", ""), query=s.get("query", ""), ts=ts)
    except Exception as e:
        app.logger.warning("[api/history] event failed: %s", e)
    return jsonify({"success":True})


@app.post("/api/event")
@login_required
def api_event():
    """Generic sink for like/unlike/dislike/search/play/complete/skip events."""
    d = request.get_json(silent=True) or {}
    et = str(d.get("event_type") or d.get("type") or "").strip().lower()
    allowed = {"play", "complete", "skip", "like", "unlike", "dislike", "dislike_remove",
               "search", "queue", "radio"}
    if et not in allowed:
        return jsonify({"error": "unknown event_type"}), 400
    u = session["username"]
    try:
        if et == "search":
            q = str(d.get("query") or "").strip()
            if not q:
                return jsonify({"error": "missing query"}), 400
            add_search(u, q)
            log_event(u, "search", query=q)
            return jsonify({"success": True})
        if et in ("like", "unlike", "dislike", "dislike_remove"):
            vid = str(d.get("videoId") or d.get("video_id") or "")
            if not vid and et != "search":
                return jsonify({"error": "missing videoId"}), 400
            if et == "like":
                add_liked(u, {"videoId": vid, "title": d.get("title", ""),
                              "artist": d.get("artist", ""),
                              "thumbnail": d.get("thumbnail", ""),
                              "duration": d.get("duration", 0)})
                log_event(u, "like", videoId=vid, title=str(d.get("title", "")),
                          artist=str(d.get("artist", "")),
                          thumbnail=str(d.get("thumbnail", "")),
                          duration=d.get("duration", 0))
            elif et == "unlike":
                remove_liked(u, vid)
                log_event(u, "unlike", videoId=vid)
            elif et == "dislike":
                log_event(u, "dislike", videoId=vid, title=str(d.get("title", "")),
                          artist=str(d.get("artist", "")))
            else:  # dislike_remove
                try:
                    prof = load_profile(u)
                    if vid in prof.get("disliked", {}):
                        prof["disliked"].pop(vid, None)
                        save_profile(u, prof)
                except Exception as e:
                    app.logger.warning("[api/event] undislike failed: %s", e)
            return jsonify({"success": True})
        # play / complete / skip / queue / radio
        vid = str(d.get("videoId") or d.get("video_id") or "")
        if not vid:
            return jsonify({"error": "missing videoId"}), 400
        if et in ("queue", "radio"):
            et = "play"
        add_history(u, {"videoId": vid, "title": d.get("title", ""),
                        "artist": d.get("artist", ""),
                        "thumbnail": d.get("thumbnail", ""),
                        "duration": d.get("duration", 0),
                        "playedAt": d.get("playedAt", int(time.time() * 1000)),
                        "durationPlayed": d.get("position", d.get("durationPlayed", 0)),
                        "completed": 1 if et == "complete" else 0})
        log_event(u, et, videoId=vid, title=str(d.get("title", "")),
                  artist=str(d.get("artist", "")), thumbnail=str(d.get("thumbnail", "")),
                  duration=d.get("duration", 0), position=d.get("position", d.get("durationPlayed", 0)),
                  context=str(d.get("context", "")), query=str(d.get("query", "")))
        return jsonify({"success": True})
    except Exception as e:
        app.logger.warning("[api/event] failed: %s", e)
        return jsonify({"error": "event failed"}), 500

@app.route("/api/history/raw")
def api_history_raw():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    return jsonify({"events": get_history_raw(session["username"])})

# =========================================================
# Rewind API
# =========================================================
def _rewind_periods(now=None):
    if now is None: now = datetime.now()
    periods = []
    for year in range(now.year - 3, now.year + 1):
        periods += [
            {"id": f"{year}-Q1", "label": f"Q1 {year}", "short": f"Jan – Mar {year}",
             "start": datetime(year,1,1), "end": datetime(year,3,31,23,59,59),
             "release": datetime(year,4,1)},
            {"id": f"{year}-Q2", "label": f"Q2 {year}", "short": f"Apr – Jun {year}",
             "start": datetime(year,4,1), "end": datetime(year,6,30,23,59,59),
             "release": datetime(year,7,1)},
            {"id": f"{year}-Q3", "label": f"Q3 {year}", "short": f"Jul – Sep {year}",
             "start": datetime(year,7,1), "end": datetime(year,9,30,23,59,59),
             "release": datetime(year,10,1)},
            {"id": f"{year}-Q4", "label": f"Q4 {year}", "short": f"Oct – Dec {year}",
             "start": datetime(year,10,1), "end": datetime(year,12,31,23,59,59),
             "release": datetime(year,12,31)},
            {"id": f"{year}-Y", "label": f"{year} Rewind", "short": f"All of {year}",
             "start": datetime(year,1,1), "end": datetime(year,12,31,23,59,59),
             "release": datetime(year+1,1,1)},
        ]
    return periods

def get_available_rewind_periods(now=None):
    if now is None: now = datetime.now()
    avail = [p for p in _rewind_periods(now) if p["release"] <= now]
    avail.sort(key=lambda p: p["release"], reverse=True)
    return avail

def load_rewind_read(u):
    if _use_mongo():
        try:
            got = _mongo.mongo_load_rewind_read(u)
            if got is not None:
                return got
        except Exception as e:
            app.logger.warning("[mongo] load_rewind_read fallback: %s", e)
    p = rewind_read_path(u)
    if not os.path.exists(p): return {}
    try:
        with open(p, "r", encoding="utf-8") as f: return json.load(f)
    except Exception: return {}

def save_rewind_read(u, d):
    try:
        with open(rewind_read_path(u), "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except Exception as e: print(f"[rewind_read] save failed: {e}")
    if _use_mongo():
        try:
            _mongo.mongo_save_rewind_read(u, d)
        except Exception as e:
            app.logger.warning("[mongo] save_rewind_read mirror failed: %s", e)

def compute_rewind(u, period_id):
    now = datetime.now()
    all_p = _rewind_periods(now)
    period = next((p for p in all_p if p["id"] == period_id), None)
    if not period: return None
    start_ms = int(period["start"].timestamp()*1000)
    end_ms   = int(period["end"].timestamp()*1000)

    rows = get_history_raw(u, limit=2000)
    in_period = []
    for r in rows:
        t = _int_or(r.get("playedAt"))
        if start_ms <= t <= end_ms: in_period.append(r)

    future = sorted([p for p in all_p if p["release"] > now], key=lambda p: p["release"])
    next_period = None
    if future:
        n = future[0]
        next_period = {"label": n["label"], "release_date": n["release"].strftime("%b %d, %Y")}

    base = {
        "id": period["id"], "label": period["label"], "short": period["short"],
        "start_date": period["start"].strftime("%b %d, %Y"),
        "end_date": period["end"].strftime("%b %d, %Y"),
        "next_period": next_period,
    }

    if not in_period:
        base.update({"empty": True, "total_seconds":0, "total_plays":0,
                     "unique_songs":0, "genres":[], "artists":[], "top_songs":[]})
        return base

    total_seconds = 0
    by_song, by_artist = {}, {}
    for r in in_period:
        secs = _int_or(r.get("durationPlayed"))
        vid  = r.get("videoId","")
        artist = (r.get("artist") or "").strip()
        total_seconds += secs
        if vid:
            by_song.setdefault(vid, {"videoId":vid,"title":r.get("title",""),
                                     "artist":artist,"thumbnail":r.get("thumbnail",""),
                                     "duration":_int_or(r.get("duration")),
                                     "plays":0,"seconds":0})
            by_song[vid]["plays"]   += 1
            by_song[vid]["seconds"] += secs
        if artist:
            by_artist.setdefault(artist, {"name":artist,"plays":0,"seconds":0,"image":""})
            by_artist[artist]["plays"]   += 1
            by_artist[artist]["seconds"] += secs

    sorted_songs = [s for s in sorted(by_song.values(), key=lambda x: x["seconds"], reverse=True) if s["seconds"] > 0]
    top_songs      = sorted_songs[:5]
    playlist_songs = sorted_songs[:25]

    sorted_artists = sorted(by_artist.items(), key=lambda kv: kv[1]["seconds"], reverse=True)
    top_artists = []
    for name, a in sorted_artists:
        if a["seconds"] <= 0: continue
        info = get_artist_info(name)
        a["image"] = info.get("image","")
        a["display_name"] = info.get("name") or name
        top_artists.append(a)
        if len(top_artists) >= 5: break

    genre_secs, unknown_secs = {}, 0
    for i, (name, a) in enumerate(sorted_artists):
        if a["seconds"] <= 0: continue
        if i >= 30: unknown_secs += a["seconds"]; continue
        info = get_artist_info(name)
        genres = info.get("genres") or []
        if not genres: unknown_secs += a["seconds"]; continue
        share = a["seconds"] / len(genres)
        for g in genres: genre_secs[g] = genre_secs.get(g, 0) + share

    total_genre = sum(genre_secs.values()) + unknown_secs
    if total_genre <= 0: total_genre = 1
    genre_list, others = [], unknown_secs
    for g, s in sorted(genre_secs.items(), key=lambda kv: kv[1], reverse=True):
        pct = (s / total_genre) * 100
        if pct < 5: others += s
        else: genre_list.append({"name":g, "percent": round(pct,1), "seconds": int(s)})
    if others > 0:
        genre_list.append({"name":"Others",
                           "percent": round((others/total_genre)*100, 1),
                           "seconds": int(others)})

    base.update({
        "empty": False, "total_seconds": total_seconds, "total_plays": len(in_period),
        "unique_songs": len(by_song), "genres": genre_list,
        "artists": top_artists, "top_songs": top_songs,
        "_playlist_songs": playlist_songs,
    })
    return base

def save_rewind_playlist(u, pid, songs):
    rows = [{"videoId":s.get("videoId",""), "title":s.get("title",""),
             "artist":s.get("artist",""), "thumbnail":s.get("thumbnail",""),
             "duration": str(s.get("duration",0) or 0)} for s in songs]
    _write_csv(rewind_playlist_path(u, pid), LIKED_FIELDS, rows)

def get_rewind_playlist(u, pid):
    return [_track_to_dict(r) for r in _read_csv(rewind_playlist_path(u, pid), LIKED_FIELDS)]

def ensure_rewind_generated(u, pid):
    cache = rewind_cache_path(u, pid)
    if os.path.exists(cache):
        try:
            with open(cache, "r", encoding="utf-8") as f: return json.load(f)
        except Exception: pass
    data = compute_rewind(u, pid)
    if data is None: return None
    if not data.get("empty"):
        playlist = data.pop("_playlist_songs", [])
        save_rewind_playlist(u, pid, playlist)
        data["playlist_saved"] = True
        data["playlist_name"]  = f"{data['label']} Rewind"
        data["playlist_count"] = len(playlist)
    else:
        data.pop("_playlist_songs", None)
        if not os.path.exists(rewind_playlist_path(u, pid)): save_rewind_playlist(u, pid, [])
    try:
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e: print(f"[rewind cache] write failed: {e}")
    return data

@app.route("/api/rewind/available")
def api_rewind_available():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    u = session["username"]
    rs = load_rewind_read(u)
    periods = get_available_rewind_periods()
    out = []
    for p in periods:
        try: ensure_rewind_generated(u, p["id"])
        except Exception as e: print(f"[rewind auto-gen] {p['id']}: {e}")
        out.append({"id": p["id"], "label": p["label"], "short": p["short"],
                    "released_at": p["release"].strftime("%b %d, %Y"),
                    "unread": not rs.get(p["id"], False)})
    return jsonify({"periods": out})

@app.route("/api/rewind/latest")
def api_rewind_latest():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    u = session["username"]; rs = load_rewind_read(u)
    periods = get_available_rewind_periods()
    if not periods: return jsonify({"period": None})
    latest = periods[0]
    try: ensure_rewind_generated(u, latest["id"])
    except Exception: pass
    return jsonify({"period": {
        "id": latest["id"], "label": latest["label"], "short": latest["short"],
        "released_at": latest["release"].strftime("%b %d, %Y"),
        "unread": not rs.get(latest["id"], False),
    }})

@app.route("/api/rewind/<pid>")
def api_rewind_get(pid):
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    u = session["username"]
    data = ensure_rewind_generated(u, pid)
    if data is None: return jsonify({"error":"period not found"}), 404
    rs = load_rewind_read(u); rs[pid] = True; save_rewind_read(u, rs)
    return jsonify(data)

@app.route("/api/rewind/<pid>/playlist")
def api_rewind_playlist(pid):
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    return jsonify({"songs": get_rewind_playlist(session["username"], pid)})

# =========================================================
# Playlists API (create + add/remove songs, server-persisted)
# =========================================================
def _norm_playlist_song(s):
    if not isinstance(s, dict):
        return None
    vid = str(s.get("videoId") or s.get("id") or "").strip()
    if not vid:
        return None
    thumb = str(s.get("thumbnail") or s.get("thumbnailUrl") or "")
    if not thumb and len(vid) >= 5:
        thumb = yt_thumb(vid)
    try:
        dur = int(float(s.get("duration", 0) or 0))
    except (TypeError, ValueError):
        dur = 0
    raw = str(s.get("artist") or "")
    if not raw.strip():
        raw = str(s.get("author") or s.get("channel") or "")
    cleaned = _clean_artist_name(raw)
    return {
        "videoId": vid,
        "title": str(s.get("title") or s.get("name") or "Unknown title"),
        # Playlists keep the raw value when cleaning fails (user's explicit
        # save), but prefer the real singer over compilation-channel names.
        "artist": cleaned or raw.strip() or "Unknown artist",
        "thumbnail": thumb,
        "duration": dur,
    }

@app.route("/api/playlists", methods=["GET"])
def api_playlists_list():
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    return jsonify({"playlists": load_playlists(session["username"])})

@app.route("/api/playlists", methods=["POST"])
def api_playlists_create():
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    d = request.get_json(silent=True) or {}
    name = str(d.get("name") or "").strip()[:80]
    if not name:
        return jsonify({"error": "name required"}), 400
    u = session["username"]
    pls = load_playlists(u)
    pl = {"id": _new_playlist_id(), "name": name,
          "createdAt": int(time.time() * 1000), "songs": []}
    pls.insert(0, pl)
    save_playlists(u, pls)
    return jsonify({"success": True, "playlist": pl})

@app.route("/api/playlists/<pid>", methods=["GET"])
def api_playlist_get(pid):
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    for pl in load_playlists(session["username"]):
        if pl["id"] == pid:
            return jsonify({"playlist": pl})
    return jsonify({"error": "not found"}), 404

@app.route("/api/playlists/<pid>", methods=["PUT"])
def api_playlist_rename(pid):
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    d = request.get_json(silent=True) or {}
    name = str(d.get("name") or "").strip()[:80]
    if not name:
        return jsonify({"error": "name required"}), 400
    u = session["username"]
    pls = load_playlists(u)
    for pl in pls:
        if pl["id"] == pid:
            pl["name"] = name
            save_playlists(u, pls)
            return jsonify({"success": True, "playlist": pl})
    return jsonify({"error": "not found"}), 404

@app.route("/api/playlists/<pid>", methods=["DELETE"])
def api_playlist_delete(pid):
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    u = session["username"]
    pls = [p for p in load_playlists(u) if p["id"] != pid]
    save_playlists(u, pls)
    return jsonify({"success": True})

@app.route("/api/playlists/<pid>/songs", methods=["POST"])
def api_playlist_add_song(pid):
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    s = _norm_playlist_song(request.get_json(silent=True) or {})
    if not s:
        return jsonify({"error": "missing videoId"}), 400
    u = session["username"]
    pls = load_playlists(u)
    for pl in pls:
        if pl["id"] == pid:
            if any(x.get("videoId") == s["videoId"] for x in pl["songs"]):
                return jsonify({"success": True, "playlist": pl, "existed": True})
            pl["songs"].append(s)
            save_playlists(u, pls)
            return jsonify({"success": True, "playlist": pl})
    return jsonify({"error": "not found"}), 404

@app.route("/api/playlists/<pid>/songs/<vid>", methods=["DELETE"])
def api_playlist_remove_song(pid, vid):
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    u = session["username"]
    pls = load_playlists(u)
    for pl in pls:
        if pl["id"] == pid:
            pl["songs"] = [x for x in pl["songs"] if x.get("videoId") != vid]
            save_playlists(u, pls)
            return jsonify({"success": True, "playlist": pl})
    return jsonify({"error": "not found"}), 404

# =========================================================
# Misc
# =========================================================
@app.route("/api/current-user")
def api_current_user():
    if "username" not in session: return jsonify({"user": None})
    return jsonify({"user": {"username": session["username"]}})


@app.route("/api/profile")
def api_profile():
    """Single-call profile payload: counts + top artists/songs + recent.

    One round-trip instead of liked+history+playlists+rewind separately,
    which is what makes the profile page feel instant even on Render free.
    """
    if not _req():
        return jsonify({"error": "unauthorized"}), 401
    u = session["username"]
    try:
        liked = get_liked(u) or []
    except Exception:
        liked = []
    try:
        history = get_history_raw(u, limit=200) or []
    except Exception:
        history = []
    try:
        playlists = load_playlists(u) or []
    except Exception:
        playlists = []
    top_artists: List[Dict[str, Any]] = []
    top_songs: List[Dict[str, Any]] = []
    try:
        prof = _build_taste_profile(u)
        ascores = sorted((prof.get("artist_scores") or {}).items(),
                         key=lambda kv: kv[1], reverse=True)[:5]
        for name, score in ascores:
            if not name or score <= 0:
                continue
            try:
                info = get_artist_info(name)
                img = info.get("image", "")
            except Exception:
                img = ""
            top_artists.append({"name": name, "score": round(float(score), 1), "image": img})
        sscores = sorted((prof.get("song_scores") or {}).items(),
                         key=lambda kv: kv[1], reverse=True)[:6]
        meta = prof.get("song_meta") or {}
        for vid, _sc in sscores:
            m = meta.get(vid) or {}
            if not m.get("title"):
                continue
            top_songs.append({"videoId": vid, "title": m.get("title", ""),
                              "artist": m.get("artist", ""),
                              "thumbnail": yt_thumb(vid)})
        play_count = int(prof.get("play_count") or len(history))
        like_count = int(prof.get("like_count") or len(liked))
    except Exception as e:
        app.logger.warning("[api/profile] taste failed: %s", e)
        play_count, like_count = len(history), len(liked)
    total_seconds = 0
    try:
        for r in history[:100]:
            try:
                total_seconds += int(float(r.get("durationPlayed") or 0))
            except (TypeError, ValueError):
                pass
    except Exception:
        pass
    resp = jsonify({
        "user": {"username": u},
        "stats": {
            "plays": play_count,
            "likes": like_count,
            "playlists": len(playlists),
            "minutes": round(total_seconds / 60),
        },
        "top_artists": top_artists,
        "top_songs": top_songs,
        "recent": [
            {"videoId": r.get("videoId", ""), "title": r.get("title", ""),
             "artist": r.get("artist", ""),
             "thumbnail": r.get("thumbnail") or yt_thumb(r.get("videoId", ""))}
            for r in history[:8]
        ],
    })
    resp.headers["Cache-Control"] = "private, max-age=60"
    return resp

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear(); return jsonify({"success":True})

@app.route("/api/internet-status")
def api_internet_status(): return jsonify({"online": True})

@app.route("/api/offline-songs")
def api_offline_songs(): return jsonify({"songs": []})

# Audio streaming endpoints (/api/stream, /api/get-audio-url) were removed:
# this server is metadata-only. Websites play via the YouTube IFrame API
# (client-side); the Android app uses its own on-device extractor.





# =========================================================
# Radio / Up Next — recommender v2 (get_radio)
# =========================================================
@app.route("/api/radio-mix")
def api_radio_mix():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    v = request.args.get("v","")
    if not v:
        return jsonify({"error": "missing v"}), 400
    username = session.get("username")
    title = request.args.get("title","")
    artist = request.args.get("artist","")
    # Encoding debug (&-audit): artist/title travel as query params, so a
    # raw '&' (e.g. 'Tamiga & 2Bad') must arrive as %26. Log raw vs decoded
    # when & is involved so a truncation bug is visible server-side.
    try:
        raw_qs = request.query_string.decode("utf-8", "ignore") if hasattr(request, "query_string") else ""
        if ("%26" in raw_qs.lower()) or ("&" in (title + artist)):
            app.logger.debug("[radio] raw=%r decoded_title=%r decoded_artist=%r",
                             raw_qs[:300], title[:200], artist[:200])
    except Exception:
        pass
    try:
        # Queue auto-extend asks for more near the end (?limit=20); clamp so
        # one client can't force a 100-song fan-out on Render free tier.
        try:
            limit = int(request.args.get("limit") or request.args.get("n") or 20)
        except (TypeError, ValueError):
            limit = 20
        limit = max(5, min(30, limit))
        # Endless-refill exclusions: ids/artists the client's queue already
        # holds. Repeated `xa` params (preferred) or pipe-separated
        # `exclude_artists`; same for `xi` / `exclude` videoIds.
        x_ids = set(request.args.getlist("xi"))
        for chunk in request.args.get("exclude", "").split(","):
            chunk = chunk.strip()
            if chunk:
                x_ids.add(chunk)
        x_artists = set(request.args.getlist("xa"))
        for chunk in request.args.get("exclude_artists", "").split("|"):
            chunk = chunk.strip()
            if chunk:
                x_artists.add(chunk)
        tracks = get_radio(v, username=username, limit=limit,
                           seed_title=title, seed_artist=artist,
                           exclude_ids=x_ids, exclude_artists=x_artists)
    except Exception as e:
        app.logger.warning("[radio] algorithm failed: %s", e)
        tracks = []
    try:
        app.logger.info(
            "radio-mix seed=%s returned=%d sample=%s",
            v, len(tracks),
            [(str(m.get("title") or "")[:40], str(m.get("artist") or "")[:30])
             for m in (tracks or [])[:5]])
    except Exception:
        pass
    # `songs` is the mobile/desktop contract; `tracks`/`seed` are additive.
    return jsonify({"songs": tracks, "tracks": tracks, "seed": v})

@app.route("/api/up-next")
def api_up_next():
    """Same as radio-mix but a cleaner name."""
    return api_radio_mix()

@app.route("/api/most-played")
@rate_limit(30, "most-played")
def api_most_played():
    """Global most-listened tracks (all users, song_stats engagement order)."""
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    try:
        limit = int(request.args.get("limit") or 12)
    except (TypeError, ValueError):
        limit = 12
    limit = max(1, min(30, limit))
    try:
        songs = _most_played(limit)
    except Exception as e:
        app.logger.warning("[most-played] failed: %s", e)
        songs = []
    return jsonify({"songs": songs, "tracks": songs})

@app.route("/api/similar", methods=["POST"])
def api_similar():
    if not _req(): return jsonify({"error":"unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    v = data.get("videoId") or data.get("v") or (data.get("song") or {}).get("videoId", "")
    if not v:
        return jsonify({"error": "missing videoId"}), 400
    try:
        tracks = get_radio(v, username=session.get("username"), limit=10)
    except Exception as e:
        app.logger.warning("[similar] failed: %s", e)
        tracks = []
    return jsonify({"songs": tracks, "tracks": tracks})


# =========================================================
# ESP32 Bluetooth (A2DP) player bridge
# =========================================================
# The browser fails commands into a queue; the ESP32 polls
# GET /api/device/command (X-Device-Key) about every 1.5 s. Audio is
# resolved with yt-dlp + ffmpeg on first request and cached under
# cache/esp32 so retries are instant.
#
# Queue + state use the existing SQLite file instead of process memory:
# gunicorn runs 2 workers by default, and an in-process queue would make
# browser commands randomly invisible to the ESP32 (whichever worker got
# the poll). SQLite gives us an atomic cross-worker queue for free.
ESP32_CACHE_DIR = os.path.join(BASE_DIR, "cache", "esp32")
ESP32_QUEUE_MAX = 50
ESP32_SCAN_STALE_SEC = 35
# The board posts a full status every 5 s, but command polling (~2 s) is the
# lighter heartbeat. Allow a few missed check-ins so a Render cold start or a
# slow TLS handshake doesn't flip the UI to "offline" for a live board.
ESP32_STATUS_ONLINE_SEC = 30
_ESP32_INIT_LOCK = threading.Lock()
_ESP32_INIT_DONE = False
_ESP32_STREAM_GUARD = threading.Lock()
_ESP32_STREAM_LOCKS: Dict[str, threading.Lock] = {}
_ESP32_STREAM_ACTIVE: set = set()
_ESP32_VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_ESP32_ADDR_RE = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
_ESP32_FFMPEG_MSG = (
    "ffmpeg is not available on the server. Install it and put it on PATH "
    "(Windows: winget install Gyan.FFmpeg; Debian/Ubuntu: "
    "sudo apt-get install -y ffmpeg), run `pip install imageio-ffmpeg`, "
    "or set FFMPEG_BINARY to its full path."
)
_ESP32_YTDLP_MSG = (
    "yt-dlp was not found on the server. Run `pip install yt-dlp`, put it "
    "on PATH, vendor it at resources/bin/yt-dlp(.exe), or set YTDLP_BINARY "
    "to its full path."
)


def _esp32_init() -> None:
    """Create the tiny device queue/state tables once per process."""
    global _ESP32_INIT_DONE
    if _ESP32_INIT_DONE:
        return
    with _ESP32_INIT_LOCK:
        if _ESP32_INIT_DONE:
            return
        con = db()
        try:
            con.executescript("""
            CREATE TABLE IF NOT EXISTS device_commands (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at INTEGER NOT NULL,
              payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS device_state (
              id INTEGER PRIMARY KEY CHECK (id = 1),
              json TEXT NOT NULL,
              updated_at INTEGER NOT NULL
            );
            """)
            con.commit()
        finally:
            con.close()
        os.makedirs(ESP32_CACHE_DIR, exist_ok=True)
        _ESP32_INIT_DONE = True


def _esp32_default_state() -> Dict[str, Any]:
    return {
        "status": {"state": "idle", "connected_to": "", "message": "Waiting for ESP32", "updated": 0},
        "scan": {"scanning": False, "devices": [], "updated": 0},
        "device": {"last_seen": 0},
        "now_playing": None,
        "queue": [],
        "volume": 100,
    }


def _esp32_parse_state(raw: Any) -> Dict[str, Any]:
    st = _esp32_default_state()
    if isinstance(raw, str) and raw:
        try:
            loaded = json.loads(raw)
        except Exception:
            loaded = None
        if isinstance(loaded, dict):
            for key in st:
                if key in loaded:
                    st[key] = loaded[key]
    if not isinstance(st.get("status"), dict):
        st["status"] = _esp32_default_state()["status"]
    if not isinstance(st.get("scan"), dict):
        st["scan"] = _esp32_default_state()["scan"]
    if not isinstance(st.get("scan", {}).get("devices"), list):
        st["scan"]["devices"] = []
    if not isinstance(st.get("device"), dict):
        st["device"] = _esp32_default_state()["device"]
    if not isinstance(st.get("queue"), list):
        st["queue"] = []
    try:
        st["volume"] = max(0, min(100, int(st.get("volume") or 0)))
    except (TypeError, ValueError):
        st["volume"] = 100
    return st


def _esp32_state() -> Dict[str, Any]:
    _esp32_init()
    con = db()
    try:
        row = con.execute("SELECT json FROM device_state WHERE id=1").fetchone()
    finally:
        con.close()
    return _esp32_parse_state(row["json"] if row else None)


def _esp32_mark_seen(st: Dict[str, Any], now: Optional[int] = None) -> None:
    """Record that the board just called any device endpoint.

    Status POSTs are the primary heartbeat, but they can be delayed behind a
    slow TLS handshake on the board. Command polls hit the server every ~2 s,
    so counting them keeps the website from showing a false "offline".
    """
    if not isinstance(st.get("device"), dict):
        st["device"] = _esp32_default_state()["device"]
    st["device"]["last_seen"] = int(now if now is not None else time.time())


def _esp32_store_state(con: sqlite3.Connection, st: Dict[str, Any],
                       now: Optional[int] = None) -> None:
    con.execute(
        "INSERT INTO device_state(id, json, updated_at) VALUES(1, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET json=excluded.json, updated_at=excluded.updated_at",
        (json.dumps(st), int(now if now is not None else time.time())),
    )


def _esp32_tx(fn):
    """Serialized read-modify-write of the shared state (+ queued commands).

    BEGIN IMMEDIATE makes concurrent gunicorn workers take turns, so a
    command can never be lost between separate SELECT/UPDATE calls.
    """
    _esp32_init()
    con = db()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT json FROM device_state WHERE id=1").fetchone()
        st = _esp32_parse_state(row["json"] if row else None)
        result = fn(con, st)
        _esp32_store_state(con, st)
        con.commit()
        return result
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _esp32_enqueue_con(con: sqlite3.Connection, cmd: Dict[str, Any]) -> None:
    con.execute(
        "INSERT INTO device_commands(created_at, payload) VALUES(?, ?)",
        (int(time.time()), json.dumps(cmd)),
    )
    con.execute(
        "DELETE FROM device_commands WHERE id NOT IN "
        "(SELECT id FROM device_commands ORDER BY id DESC LIMIT ?)",
        (ESP32_QUEUE_MAX,),
    )


def _esp32_pop_command() -> Dict[str, Any]:
    _esp32_init()
    con = db()
    now = int(time.time())
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT id, payload FROM device_commands ORDER BY id ASC LIMIT 1"
        ).fetchone()
        cmd = {"cmd": "none"}
        if row:
            con.execute("DELETE FROM device_commands WHERE id=?", (row["id"],))
            try:
                loaded = json.loads(row["payload"])
            except Exception:
                loaded = None
            if isinstance(loaded, dict):
                cmd = loaded

        # Every poll is a heartbeat, even when the queue is empty.
        state_row = con.execute("SELECT json FROM device_state WHERE id=1").fetchone()
        st = _esp32_parse_state(state_row["json"] if state_row else None)
        _esp32_mark_seen(st, now)
        _esp32_store_state(con, st, now)

        con.commit()
        return cmd
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _esp32_device_key() -> str:
    return (os.environ.get("DEVICE_KEY") or "").strip()


def _esp32_require_key(fn):
    """Shared-secret auth for endpoints the ESP32 (not the browser) calls."""
    @wraps(fn)
    def _w(*args, **kwargs):
        expected = _esp32_device_key()
        if not expected:
            return jsonify({
                "error": "DEVICE_KEY is not configured on the server. "
                         "Set it in .env / the Render dashboard and flash the same value."
            }), 503
        got = request.headers.get("X-Device-Key", "")
        try:
            ok = hmac.compare_digest(expected, got)
        except Exception:
            ok = False
        if not ok:
            return jsonify({"error": "forbidden"}), 403
        return fn(*args, **kwargs)
    return _w


def _esp32_pair_fingerprint(key: str) -> str:
    """Non-reversible marker stored in the signed session cookie."""
    secret = (app.secret_key or "synapse").encode("utf-8")
    payload = ("esp32-pair:" + key).encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()[:24]


def _esp32_browser_paired() -> bool:
    """True only while the session's marker matches the current DEVICE_KEY."""
    expected = _esp32_device_key()
    if not expected:
        return False
    marker = session.get("esp_authorized") or ""
    try:
        return hmac.compare_digest(marker, _esp32_pair_fingerprint(expected))
    except Exception:
        return False


def _esp32_require_pair(fn):
    """Browser-facing ESP32 API auth: signed-in + paired with the device code."""
    @wraps(fn)
    def _w(*args, **kwargs):
        if not _req():
            return jsonify({"error": "unauthorized"}), 401
        if not _esp32_browser_paired():
            return jsonify({
                "error": "pair_required",
                "pair_required": True,
                "configured": bool(_esp32_device_key()),
                "detail": "Enter the device code from the ESP32 sketch to control the player.",
            }), 403
        return fn(*args, **kwargs)
    return _w


def _esp32_stream_token(vid: str) -> str:
    secret = _esp32_device_key() or app.secret_key or "synapse"
    return hmac.new(secret.encode("utf-8"), vid.encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def _esp32_public_base_url() -> str:
    explicit = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    render_url = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if render_url:
        return render_url
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http")
    proto = proto.split(",")[0].strip()
    host = request.headers.get("X-Forwarded-Host") or request.host
    return f"{proto}://{host}".rstrip("/")


def _esp32_ffmpeg() -> Optional[str]:
    explicit = (os.environ.get("FFMPEG_BINARY") or "").strip()
    if explicit and os.path.exists(explicit):
        return explicit
    local = os.path.join(BASE_DIR, "resources", "bin",
                         "ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if os.path.exists(local):
        return local
    found = shutil.which("ffmpeg")
    if found:
        return found
    # Render has no system ffmpeg. imageio-ffmpeg ships a static binary in
    # its wheel, so requirements.txt makes the bridge work there without
    # apt-get or a persistent disk.
    try:
        import imageio_ffmpeg
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if bundled and os.path.exists(bundled):
            return bundled
    except Exception:
        pass
    return None


def _esp32_ytdlp_cmd() -> Optional[List[str]]:
    explicit = (os.environ.get("YTDLP_BINARY") or "").strip()
    if explicit and os.path.exists(explicit):
        return [explicit]
    local = os.path.join(BASE_DIR, "resources", "bin",
                         "yt-dlp.exe" if os.name == "nt" else "yt-dlp")
    if os.path.exists(local):
        return [local]
    found = shutil.which("yt-dlp")
    if found:
        return [found]
    # Optional Python-module fallback (pip install yt-dlp). Not required by
    # requirements.txt: the website can still be metadata-only without it.
    try:
        import importlib.util
        if importlib.util.find_spec("yt_dlp") is not None:
            import sys as _sys
            return [_sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


def _esp32_resolve_audio_url(vid: str) -> str:
    cmd = _esp32_ytdlp_cmd()
    if not cmd:
        raise RuntimeError(_ESP32_YTDLP_MSG)
    full = cmd + [
        "--no-playlist", "--no-warnings", "--no-cache-dir",
        # Prefer m4a so Safari/iOS can play it directly; the ESP32 bridge
        # transcodes either format to MP3, so it is unaffected.
        "-f", "bestaudio[ext=m4a]/bestaudio/best", "-g", "--",
        f"https://www.youtube.com/watch?v={vid}",
    ]
    try:
        proc = subprocess.run(full, capture_output=True, text=True, timeout=75)
    except subprocess.TimeoutExpired:
        raise RuntimeError("yt-dlp timed out resolving the track")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"yt-dlp could not resolve the track: {detail or 'unknown error'}")
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("http://") or line.startswith("https://"):
            return line
    raise RuntimeError("yt-dlp returned no audio URL")


def _esp32_claim_stream(vid: str) -> bool:
    with _ESP32_STREAM_GUARD:
        if vid in _ESP32_STREAM_ACTIVE:
            return False
        lock = _ESP32_STREAM_LOCKS.setdefault(vid, threading.Lock())
        if not lock.acquire(blocking=False):
            return False
        _ESP32_STREAM_ACTIVE.add(vid)
        return True


def _esp32_release_stream(vid: str) -> None:
    with _ESP32_STREAM_GUARD:
        _ESP32_STREAM_ACTIVE.discard(vid)
        lock = _ESP32_STREAM_LOCKS.get(vid)
    if lock is not None:
        try:
            if lock.locked():
                lock.release()
        except RuntimeError:
            pass


def _esp32_wait_for_cache(path: str, timeout: float = 60.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                return True
        except OSError:
            pass
        time.sleep(0.5)
    return False


def _esp32_mp3_response(vid: str, audio_url: str, final_path: str, ffmpeg: str):
    """Transcode on the fly, tee the bytes to disk, and stream them out."""
    part_path = f"{final_path}.part.{os.getpid()}.{threading.get_ident()}"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10",
        "-i", audio_url, "-vn", "-map_metadata", "-1",
        "-acodec", "libmp3lame", "-ar", "44100", "-ac", "2",
        "-b:a", "128k", "-f", "mp3", "pipe:1",
    ]
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except Exception as e:
        _esp32_release_stream(vid)
        app.logger.warning("[esp32] ffmpeg spawn failed: %s", e)
        return jsonify({"error": "could not start ffmpeg", "detail": str(e)}), 500

    err_tail: List[bytes] = []

    def _read_err():
        try:
            for line in iter(proc.stderr.readline, b""):
                if sum(len(x) for x in err_tail) < 8192:
                    err_tail.append(line)
        except Exception:
            pass

    threading.Thread(target=_read_err, name="esp32-ffmpeg-err", daemon=True).start()

    try:
        first = proc.stdout.read1(65536)
    except Exception:
        first = b""
    if not first:
        try:
            proc.wait(timeout=8)
        except Exception:
            try: proc.kill()
            except Exception: pass
        detail = b"".join(err_tail).decode("utf-8", "ignore").strip()[-500:]
        _esp32_release_stream(vid)
        try: proc.stdout.close()
        except Exception: pass
        try: proc.stderr.close()
        except Exception: pass
        return jsonify({
            "error": "ffmpeg could not decode the audio stream",
            "detail": detail or "no output produced",
        }), 502

    try:
        cache_file = open(part_path, "wb")
    except Exception as e:
        try: proc.kill()
        except Exception: pass
        _esp32_release_stream(vid)
        return jsonify({"error": "could not open the stream cache", "detail": str(e)}), 500

    done = {"ok": False}

    def generate():
        chunk = first
        try:
            while chunk:
                try:
                    cache_file.write(chunk)
                except Exception:
                    pass
                yield chunk
                try:
                    chunk = proc.stdout.read1(65536)
                except Exception:
                    chunk = b""
            try:
                cache_file.flush()
                os.fsync(cache_file.fileno())
            except Exception:
                pass
            try:
                cache_file.close()
            except Exception:
                pass
            try:
                rc = proc.wait(timeout=15)
            except Exception:
                rc = -1
            if rc == 0:
                try:
                    os.replace(part_path, final_path)
                except Exception as e:
                    app.logger.warning("[esp32] cache rename failed: %s", e)
            else:
                try: os.remove(part_path)
                except Exception: pass
            done["ok"] = True
        finally:
            if not done["ok"]:
                # Client disconnected (ESP32 retry / seek): keep draining
                # ffmpeg in the background so the cache still completes.
                def _drain(proc=proc, fh=cache_file, part=part_path, final=final_path):
                    try:
                        while True:
                            try:
                                c = proc.stdout.read1(65536)
                            except Exception:
                                c = b""
                            if not c:
                                break
                            try: fh.write(c)
                            except Exception: pass
                        try: fh.close()
                        except Exception: pass
                        try:
                            rc = proc.wait(timeout=20)
                        except Exception:
                            rc = -1
                        if rc == 0:
                            try: os.replace(part, final)
                            except Exception: pass
                        else:
                            try: os.remove(part)
                            except Exception: pass
                    finally:
                        _esp32_release_stream(vid)
                threading.Thread(target=_drain, name="esp32-ffmpeg-drain", daemon=True).start()
            else:
                _esp32_release_stream(vid)
            try: proc.stdout.close()
            except Exception: pass
            try: proc.stderr.close()
            except Exception: pass

    resp = Response(generate(), mimetype="audio/mpeg")
    resp.headers["Accept-Ranges"] = "none"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Accel-Buffering"] = "no"
    # The first play is chunked. Telling the ESP32 the body ends with the
    # connection lets the firmware report "track ended" as soon as the last
    # PCM frame has drained instead of waiting for a timeout.
    resp.headers["Connection"] = "close"
    return resp


@app.route("/api/device/pair", methods=["GET"])
def api_esp32_pair_status():
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    configured = bool(_esp32_device_key())
    return jsonify({
        "configured": configured,
        "paired": configured and _esp32_browser_paired(),
    })


@app.route("/api/device/pair", methods=["POST"])
@rate_limit(10, "esp32-pair")
def api_esp32_pair():
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    expected = _esp32_device_key()
    if not expected:
        return jsonify({
            "error": "DEVICE_KEY is not configured on the server. Set it in .env / "
                     "the Render dashboard, then flash the same value on the ESP32."
        }), 503
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "invalid JSON"}), 400
    code = str(data.get("code") or data.get("key") or "").strip()
    if not code:
        return jsonify({"error": "Enter the device code from the sketch."}), 400
    if len(code) > 256:
        return jsonify({"error": "That device code is too long."}), 400
    try:
        ok = hmac.compare_digest(expected, code)
    except Exception:
        ok = False
    if not ok:
        return jsonify({"error": "That device code doesn't match the ESP32."}), 403
    session["esp_authorized"] = _esp32_pair_fingerprint(expected)
    session.permanent = True
    return jsonify({"ok": True, "paired": True})


@app.route("/api/device/pair", methods=["DELETE"])
def api_esp32_unpair():
    if not _req(): return jsonify({"error": "unauthorized"}), 401
    session.pop("esp_authorized", None)
    return jsonify({"ok": True, "paired": False})


@app.route("/api/device/scan", methods=["POST"])
@_esp32_require_pair
@rate_limit(20, "esp32-scan")
def api_esp32_device_scan():
    def tx(con, st):
        st["scan"] = {"scanning": True, "devices": [], "updated": int(time.time())}
        st["status"]["message"] = "Scan requested — waiting for the ESP32"
        _esp32_enqueue_con(con, {"cmd": "scan"})
        return {"ok": True, "scanning": True}

    return jsonify(_esp32_tx(tx))


@app.route("/api/device/scan-results")
@_esp32_require_pair
def api_esp32_scan_results():
    st = _esp32_state()
    scan = st.get("scan") or {}
    updated = int(scan.get("updated") or 0)
    if scan.get("scanning") and (time.time() - updated) > ESP32_SCAN_STALE_SEC:
        def tx(con, st2):
            st2["scan"]["scanning"] = False
            st2["scan"]["updated"] = int(time.time())
            return st2["scan"]
        scan = _esp32_tx(tx)
    return jsonify({
        "scanning": bool(scan.get("scanning")),
        "devices": scan.get("devices") or [],
    })


@app.route("/api/device/scan-results", methods=["POST"])
@_esp32_require_key
def api_esp32_scan_results_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict): return jsonify({"error": "invalid JSON"}), 400
    raw = data.get("devices")
    if raw is None: raw = []
    if not isinstance(raw, list): return jsonify({"error": "devices must be a list"}), 400
    cleaned: List[Dict[str, str]] = []
    seen = set()
    for item in raw[:100]:
        if not isinstance(item, dict): continue
        name = str(item.get("name") or "").strip()[:80]
        addr = str(item.get("address") or "").strip().upper()
        if not _ESP32_ADDR_RE.match(addr) or addr in seen: continue
        seen.add(addr)
        cleaned.append({"name": name, "address": addr})
    done = bool(data.get("done"))

    def tx(con, st):
        scan = st.get("scan") or {}
        by_addr = {}
        for d in (scan.get("devices") or []):
            if isinstance(d, dict) and _ESP32_ADDR_RE.match(str(d.get("address") or "")):
                by_addr[str(d["address"]).upper()] = {
                    "name": str(d.get("name") or "")[:80],
                    "address": str(d["address"]).upper(),
                }
        for d in cleaned:
            by_addr[d["address"]] = d
        devices = list(by_addr.values())[:ESP32_QUEUE_MAX]
        st["scan"] = {
            "scanning": False if done else True,
            "devices": devices,
            "updated": int(time.time()),
        }
        _esp32_mark_seen(st)
        return {"ok": True, "count": len(devices), "scanning": st["scan"]["scanning"]}

    return jsonify(_esp32_tx(tx))


@app.route("/api/device/connect", methods=["POST"])
@_esp32_require_pair
@rate_limit(20, "esp32-connect")
def api_esp32_connect():
    data = request.get_json(silent=True)
    if not isinstance(data, dict): return jsonify({"error": "invalid JSON"}), 400
    name = str(data.get("name") or "").strip()[:80]
    addr = str(data.get("address") or "").strip().upper()
    if addr and not _ESP32_ADDR_RE.match(addr):
        return jsonify({"error": "address must look like AA:BB:CC:DD:EE:FF"}), 400
    if not name and not addr:
        return jsonify({"error": "name or address is required"}), 400

    def tx(con, st):
        st["status"]["message"] = f"Connecting to {name or addr}…"
        _esp32_enqueue_con(con, {"cmd": "connect", "name": name, "address": addr})
        return {"ok": True, "name": name, "address": addr}

    return jsonify(_esp32_tx(tx))


@app.route("/api/search")
@_esp32_require_pair
@rate_limit(30, "esp32-search")
def api_esp32_search():
    q = (request.args.get("q") or "").strip()[:200]
    if not q: return jsonify([])
    try:
        songs = yt_search(q, limit=25)
    except Exception as e:
        app.logger.warning("[esp32] search failed: %s", e)
        return jsonify([])
    out = []
    for s in songs or []:
        vid = str((s or {}).get("videoId") or (s or {}).get("id") or "")
        if not _ESP32_VID_RE.match(vid): continue
        out.append({
            "id": vid,
            "title": str(s.get("title") or "")[:200],
            "artist": str(s.get("artist") or "")[:200],
            "thumbnail": str(s.get("thumbnail") or yt_thumb(vid))[:500],
        })
    return jsonify(out)


@app.route("/api/play", methods=["POST"])
@_esp32_require_pair
@rate_limit(60, "esp32-play")
def api_esp32_play():
    data = request.get_json(silent=True)
    if not isinstance(data, dict): return jsonify({"error": "invalid JSON"}), 400
    vid = str(data.get("id") or "").strip()
    if not _ESP32_VID_RE.match(vid):
        return jsonify({"error": "id must be an 11-character YouTube video id"}), 400
    if not _esp32_ffmpeg():
        return jsonify({"error": _ESP32_FFMPEG_MSG}), 503
    if not _esp32_ytdlp_cmd():
        return jsonify({"error": _ESP32_YTDLP_MSG}), 503
    queue_only = bool(data.get("queue"))
    title = str(data.get("title") or "").strip()[:200]
    artist = str(data.get("artist") or "").strip()[:200]
    thumb = str(data.get("thumbnail") or "").strip()[:500]
    if not thumb.startswith("http"):
        thumb = yt_thumb(vid)
    if not title or not artist:
        try:
            meta = get_song_meta(vid) or {}
        except Exception:
            meta = {}
        title = title or str(meta.get("title") or "").strip()[:200] or "Unknown title"
        artist = artist or str(meta.get("artist") or "").strip()[:200] or "Unknown artist"
    track = {
        "id": vid,
        "title": title,
        "artist": artist,
        "thumbnail": thumb,
    }
    stream_url = f"{_esp32_public_base_url()}/api/stream/{vid}.mp3?t={_esp32_stream_token(vid)}"

    def tx(con, st):
        if queue_only:
            q = st.setdefault("queue", [])
            q.append(track)
            del q[:-ESP32_QUEUE_MAX]
            return {"ok": True, "queued": True, "position": len(q),
                    "now_playing": st.get("now_playing")}
        st["now_playing"] = track
        _esp32_enqueue_con(con, {
            "cmd": "play",
            "id": vid,
            "url": stream_url,
            "title": title,
            "artist": artist,
        })
        return {"ok": True, "queued": False,
                "position": len(st.get("queue") or []),
                "now_playing": track}

    return jsonify(_esp32_tx(tx))


# ---------------------------------------------------------------- web audio proxy
# A fast, same-origin audio source for embed-blocked tracks and background
# playback. It resolves the direct stream with yt-dlp (~7s, cached 30 min)
# and relays the bytes, so the browser never needs CORS or a special header.
_WEB_AUDIO_LOCKS: Dict[str, threading.Lock] = {}
_WEB_AUDIO_GUARD = threading.Lock()


def _web_audio_url(vid: str) -> str:
    """Resolve a playable audio URL.

    Fast path: ytmusicapi (the unofficial YouTube Music API) returns the
    player's `streamingData`. When a format carries a plain `url` we can use
    it immediately. Otherwise yt-dlp deciphers the signature cipher and
    gives us the direct media URL.
    """
    key = ("webaudio:v2", vid)
    hit = _cache_get(key)
    if hit:
        return hit
    with _WEB_AUDIO_GUARD:
        lock = _WEB_AUDIO_LOCKS.setdefault(vid, threading.Lock())
    with lock:
        hit = _cache_get(key)
        if hit:
            return hit
        url = None
        try:
            data = _ytmusic.get_song(vid) if _ytmusic is not None else None
            formats = ((data or {}).get("streamingData") or {}).get("adaptiveFormats") or []
            audio = [f for f in formats
                     if str(f.get("mimeType") or "").startswith("audio/")]
            audio.sort(key=lambda f: (0 if "mp4" in str(f.get("mimeType")) else 1,
                                      -int(f.get("bitrate") or 0)))
            for f in audio:
                if f.get("url"):
                    url = f["url"]
                    break
        except Exception:
            url = None
        if not url:
            url = _esp32_resolve_audio_url(vid)
        _cache_set(key, url, ttl=1800)
        return url


@app.route("/api/audio/<vid>", methods=["GET", "HEAD"])
@rate_limit(60, "audio-proxy")
def api_web_audio(vid):
    if not _req():
        return jsonify({"error": "unauthorized"}), 401
    if not _ESP32_VID_RE.match(vid or ""):
        return jsonify({"error": "not found"}), 404
    try:
        upstream_url = _web_audio_url(vid)
    except Exception as e:
        app.logger.warning("[web-audio] resolve failed %s: %s", vid, e)
        return jsonify({"error": "resolver-failed"}), 503
    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36"),
    }
    range_header = request.headers.get("Range")
    # Google's media endpoints sometimes send headers for a plain GET and then
    # stall forever. Requesting a byte range starts the body immediately;
    # `bytes=0-` is the whole file, so normal browser fetches still get 200.
    headers["Range"] = range_header or "bytes=0-"
    try:
        upstream = urllib.request.urlopen(
            urllib.request.Request(upstream_url, headers=headers), timeout=20)
    except Exception as e:
        app.logger.warning("[web-audio] upstream failed %s: %s", vid, e)
        return jsonify({"error": "upstream-failed"}), 502

    content_type = str(upstream.headers.get("Content-Type") or "audio/mpeg").split(";")[0]
    length = upstream.headers.get("Content-Length")
    content_range = upstream.headers.get("Content-Range")

    def stream():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    # The forced upstream range is invisible to the browser: a plain fetch
    # receives the whole file as 200, while a true Range request stays 206.
    resp = Response(stream() if request.method == "GET" else b"",
                    status=206 if range_header else 200, mimetype=content_type)
    if length:
        resp.headers["Content-Length"] = length
    if range_header and content_range:
        resp.headers["Content-Range"] = content_range
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "public, max-age=1800"
    return resp


@app.route("/api/stream/<vid>.mp3", methods=["GET", "HEAD"])
def api_esp32_stream(vid):
    if not _ESP32_VID_RE.match(vid or ""):
        return jsonify({"error": "not found"}), 404
    token = request.args.get("t", "")
    try:
        token_ok = hmac.compare_digest(token, _esp32_stream_token(vid))
    except Exception:
        token_ok = False
    if not (token_ok or _req()):
        return jsonify({"error": "forbidden"}), 403
    ffmpeg = _esp32_ffmpeg()
    if not ffmpeg:
        app.logger.warning("[esp32] %s", _ESP32_FFMPEG_MSG)
        return jsonify({"error": _ESP32_FFMPEG_MSG}), 503
    try:
        os.makedirs(ESP32_CACHE_DIR, exist_ok=True)
    except Exception:
        pass
    final_path = os.path.join(ESP32_CACHE_DIR, f"{vid}.mp3")
    if os.path.exists(final_path) and os.path.getsize(final_path) > 0:
        resp = send_from_directory(ESP32_CACHE_DIR, f"{vid}.mp3",
                                   mimetype="audio/mpeg", conditional=True)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        resp.headers["X-Synapse-Cached"] = "1"
        return resp
    if request.method == "HEAD":
        # 202 means "route works but the MP3 is not cached yet" — the web
        # player must not switch to it and mute working audio while a cold
        # transcode runs for minutes.
        return Response(status=202, mimetype="audio/mpeg",
                        headers={"Accept-Ranges": "none", "X-Synapse-Cached": "0"})

    if not _esp32_claim_stream(vid):
        if _esp32_wait_for_cache(final_path, timeout=60):
            resp = send_from_directory(ESP32_CACHE_DIR, f"{vid}.mp3",
                                       mimetype="audio/mpeg", conditional=True)
            resp.headers["Cache-Control"] = "public, max-age=86400"
            return resp
        return jsonify({"error": "stream is being prepared; retry shortly"}), 503

    try:
        audio_url = _esp32_resolve_audio_url(vid)
    except Exception as e:
        _esp32_release_stream(vid)
        app.logger.warning("[esp32] resolve failed for %s: %s", vid, e)
        return jsonify({"error": str(e)}), 503

    return _esp32_mp3_response(vid, audio_url, final_path, ffmpeg)


@app.route("/api/device/command", methods=["POST"])
@_esp32_require_pair
@rate_limit(120, "esp32-command")
def api_esp32_command_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict): return jsonify({"error": "invalid JSON"}), 400
    cmd = str(data.get("cmd") or "").strip().lower()
    if cmd not in ("pause", "resume", "next", "stop", "volume", "disconnect"):
        return jsonify({"error": "unknown command"}), 400
    value = None
    if cmd == "volume":
        try:
            value = int(data.get("value"))
        except (TypeError, ValueError):
            return jsonify({"error": "volume value must be 0-100"}), 400
        if value < 0 or value > 100:
            return jsonify({"error": "volume value must be 0-100"}), 400

    def tx(con, st):
        if cmd == "disconnect":
            st["now_playing"] = None
            st["queue"] = []
            st["status"]["message"] = "Disconnecting from Bluetooth…"
            st["status"]["connected_to"] = ""
            _esp32_enqueue_con(con, {"cmd": "disconnect"})
            return {"ok": True, "cmd": "disconnect", "queue": 0}
        if cmd == "next":
            q = st.get("queue") or []
            if q:
                nxt = q.pop(0)
                st["queue"] = q
                st["now_playing"] = nxt
                _esp32_enqueue_con(con, {
                    "cmd": "play",
                    "id": nxt.get("id"),
                    "url": f"{_esp32_public_base_url()}/api/stream/{nxt.get('id')}.mp3"
                           f"?t={_esp32_stream_token(str(nxt.get('id') or ''))}",
                    "title": nxt.get("title"),
                    "artist": nxt.get("artist"),
                })
                return {"ok": True, "cmd": "next", "playing": nxt, "queue": len(q)}
            st["now_playing"] = None
            _esp32_enqueue_con(con, {"cmd": "stop"})
            return {"ok": True, "cmd": "next", "playing": None, "queue": 0}
        if cmd == "stop":
            st["now_playing"] = None
        if cmd == "volume":
            st["volume"] = value
        payload = {"cmd": cmd}
        if cmd == "volume":
            payload["value"] = value
        _esp32_enqueue_con(con, payload)
        return {"ok": True, "cmd": cmd, "queue": len(st.get("queue") or [])}

    return jsonify(_esp32_tx(tx))


@app.route("/api/device/command")
@_esp32_require_key
def api_esp32_command_get():
    return jsonify(_esp32_pop_command())


@app.route("/api/device/status", methods=["POST"])
@_esp32_require_key
def api_esp32_status_post():
    data = request.get_json(silent=True)
    if not isinstance(data, dict): return jsonify({"error": "invalid JSON"}), 400
    state = str(data.get("state") or "").strip().lower()
    if state not in ("idle", "scanning", "connecting", "connected", "playing", "paused", "error"):
        return jsonify({"error": "invalid state"}), 400
    connected_to = str(data.get("connected_to") or "")[:80]
    message = str(data.get("message") or "")[:200]
    title = str(data.get("title") or "")[:200]
    now = int(time.time())

    def tx(con, st):
        st["status"] = {
            "state": state,
            "connected_to": connected_to,
            "message": message,
            "updated": now,
        }
        _esp32_mark_seen(st, now)
        advanced = False
        if message.strip().lower() == "track ended":
            np = st.get("now_playing")
            # Ignore duplicates / stale reports from the previous track.
            if isinstance(np, dict) and (not title or not np.get("title") or title == np.get("title")):
                q = st.get("queue") or []
                if q:
                    nxt = q.pop(0)
                    st["queue"] = q
                    st["now_playing"] = nxt
                    _esp32_enqueue_con(con, {
                        "cmd": "play",
                        "id": nxt.get("id"),
                        "url": f"{_esp32_public_base_url()}/api/stream/{nxt.get('id')}.mp3"
                               f"?t={_esp32_stream_token(str(nxt.get('id') or ''))}",
                        "title": nxt.get("title"),
                        "artist": nxt.get("artist"),
                    })
                    advanced = True
                else:
                    st["now_playing"] = None
        return {"ok": True, "advanced": advanced}

    return jsonify(_esp32_tx(tx))


@app.route("/api/device/status")
@_esp32_require_pair
def api_esp32_status_get():
    st = _esp32_state()
    status = dict(st.get("status") or {})
    updated = int(status.get("updated") or 0)
    last_seen = int((st.get("device") or {}).get("last_seen") or 0)
    last_seen = max(updated, last_seen)
    status["online"] = bool(last_seen and (time.time() - last_seen) <= ESP32_STATUS_ONLINE_SEC)
    status["last_seen"] = last_seen
    status["now_playing"] = st.get("now_playing")
    status["queue"] = st.get("queue") or []
    status["volume"] = int(st.get("volume") or 0)
    status["scanning"] = bool((st.get("scan") or {}).get("scanning"))
    status["devices"] = (st.get("scan") or {}).get("devices") or []
    return jsonify(status)


# =========================================================
# Recommender maintenance: rebuild + migration/backfill
# =========================================================
def _rebuild_song_stats() -> None:
    """Recompute song_stats from events so stats stay consistent."""
    try:
        con = db()
        try:
            con.execute("DELETE FROM song_stats")
            rows = con.execute(
                "SELECT video_id,title,artist,type,ts FROM events WHERE video_id IS NOT NULL"
            ).fetchall()
            agg: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                vid = r["video_id"]
                a = agg.setdefault(vid, {"title": r["title"] or "", "artist": r["artist"] or "",
                                         "plays": 0, "completes": 0, "skips": 0,
                                         "likes": 0, "dislikes": 0, "last": 0})
                if r["title"]:
                    a["title"] = r["title"]
                if r["artist"]:
                    a["artist"] = r["artist"]
                a["last"] = max(a["last"], int(r["ts"] or 0))
                t = r["type"]
                if t == "play":
                    a["plays"] += 1
                elif t == "complete":
                    a["completes"] += 1
                elif t == "skip":
                    a["skips"] += 1
                elif t == "like":
                    a["likes"] += 1
                elif t == "dislike":
                    a["dislikes"] += 1
            for vid, a in agg.items():
                con.execute(
                    "INSERT INTO song_stats(video_id,title,artist,plays,completes,skips,likes,dislikes,last_played)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (vid, a["title"], a["artist"], a["plays"], a["completes"],
                     a["skips"], a["likes"], a["dislikes"], a["last"]))
            con.commit()
        finally:
            con.close()
        app.logger.info("[rec] song_stats rebuilt")
    except Exception as e:
        app.logger.warning("[rec] rebuild failed: %s", e)


def _maybe_rebuild_stats() -> None:
    try:
        last = _meta_get("stats_rebuilt_at")
        now = int(time.time())
        if last and (now - int(last)) < 24 * 3600:
            return
        _rebuild_song_stats()
        _meta_set("stats_rebuilt_at", str(now))
    except Exception as e:
        app.logger.warning("[rec] rebuild check failed: %s", e)


def _backfill_from_mongo() -> int:
    """Fresh-deploy recovery: copy Atlas events into local SQLite.

    Render disks are ephemeral, so SQLite starts empty on every deploy.
    Atlas is the source of truth — pull its events into the local events
    table (direct SQL, no file/Mongo re-write to avoid duplicate loops).
    Returns number of events inserted.
    """
    if not _use_mongo():
        return 0
    try:
        con = db()
        try:
            n = con.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
            if n > 0:
                return 0
        finally:
            con.close()
    except Exception:
        pass
    try:
        usernames = _mongo.mongo_list_usernames()
    except Exception as e:
        app.logger.warning("[mongo] backfill list failed: %s", e)
        return 0
    inserted = 0
    try:
        con = db()
        try:
            for uname in usernames:
                try:
                    evs = _mongo.mongo_read_events_oldest(uname, limit=2000)
                except Exception:
                    continue
                for ev in evs or []:
                    try:
                        et = str(ev.get("type") or "")
                        if not et:
                            continue
                        vid = str(ev.get("videoId") or ev.get("video_id") or "") or None
                        con.execute(
                            "INSERT INTO events(ts,username,type,video_id,title,artist,position,duration,context,query)"
                            " VALUES(?,?,?,?,?,?,?,?,?,?)",
                            (int(ev.get("ts") or time.time()), uname, et, vid,
                             str(ev.get("title") or "") or None,
                             str(ev.get("artist") or "") or None,
                             float(ev.get("position") or 0), float(ev.get("duration") or 0),
                             str(ev.get("context") or "") or None,
                             str(ev.get("query") or "") or None))
                        inserted += 1
                    except Exception:
                        continue
            con.commit()
        finally:
            con.close()
    except Exception as e:
        app.logger.warning("[mongo] backfill insert failed: %s", e)
        return inserted
    if inserted:
        app.logger.info("[mongo] backfilled %d events from Atlas to SQLite", inserted)
        try:
            _rebuild_song_stats()
        except Exception:
            pass
    return inserted


def _backfill_from_csv() -> None:
    """Synthesize play/complete events from existing users/*/history.csv."""
    # Atlas first: on fresh Render deploys the disk is empty but Atlas has
    # the full event history — restore SQLite from there.
    try:
        if _backfill_from_mongo():
            try:
                _meta_set("schema_version", "1")
                _meta_set("backfilled_at", str(int(time.time())))
            except Exception:
                pass
            return
    except Exception as e:
        app.logger.warning("[rec] mongo backfill failed: %s", e)
    if not os.path.isdir(USERS_FOLDER):
        return
    try:
        con = db()
        n_events = con.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"]
        con.close()
        if n_events > 0:
            return
    except Exception:
        pass
    backfilled = 0
    for fn in sorted(os.listdir(USERS_FOLDER)):
        folder = os.path.join(USERS_FOLDER, fn)
        if not os.path.isdir(folder):
            continue
        hp = os.path.join(folder, "history.csv")
        if not os.path.exists(hp):
            continue
        # folder name is sanitized; recover display name best-effort
        username = fn
        try:
            rows = _read_csv(hp, HISTORY_FIELDS)
            for r in rows[:2000]:
                vid = r.get("videoId", "")
                if not vid:
                    continue
                try:
                    ts = int(int(r.get("playedAt") or 0) / 1000) or int(time.time())
                except (TypeError, ValueError):
                    ts = int(time.time())
                et = "complete" if _int_or(r.get("completed")) else (
                    "play" if _int_or(r.get("durationPlayed")) > 5 else "skip")
                try:
                    log_event(username, et, videoId=vid, title=r.get("title", ""),
                              artist=r.get("artist", ""), thumbnail=r.get("thumbnail", ""),
                              duration=_int_or(r.get("duration")),
                              position=_int_or(r.get("durationPlayed")), ts=ts)
                    backfilled += 1
                except Exception:
                    continue
        except Exception as e:
            app.logger.warning("[rec] backfill failed for %s: %s", fn, e)
    try:
        _meta_set("schema_version", "1")
        _meta_set("backfilled_at", str(int(time.time())))
    except Exception:
        pass
    app.logger.info("[rec] backfilled %d events from CSV", backfilled)


def init_recommender() -> None:
    """Idempotent startup init with lock file so workers don't race."""
    try:
        init_recommender_db()
        if os.path.exists(REC_META_LOCK):
            _maybe_rebuild_stats()
            return
        try:
            fd = os.open(REC_META_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(int(time.time())).encode())
            finally:
                os.close(fd)
            _backfill_from_csv()
        except FileExistsError:
            pass
        _maybe_rebuild_stats()
    except Exception as e:
        app.logger.warning("[rec] init failed: %s", e)

# =========================================================
load_artist_info()
migrate_xml_to_csv()
init_recommender()
try:
    _log_mongo_status_once()
except Exception:
    pass
print("[player] client-side YouTube IFrame API (no server audio pipeline)")

if __name__ == "__main__":
    print()
    print("========================================")
    print("       SYNAPSE MUSIC SERVER")
    print("========================================")
    print("Users folder:  ", USERS_FOLDER)
    print("Data folder:   ", DATA_DIR)
    print("ytmusicapi:    ", "ready" if _ytmusic else "NOT INSTALLED")
    print()
    print("========================================")
    print()
    _port = int(os.environ.get("PORT", 5000))
    _debug = not bool(os.environ.get("RENDER"))
    # threaded: one slow YouTube resolve must never wedge the whole server
    # (production uses gunicorn workers+threads; this is the dev fallback).
    app.run(host="0.0.0.0", port=_port, debug=_debug, threaded=True)