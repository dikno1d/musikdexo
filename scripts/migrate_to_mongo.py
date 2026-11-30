"""One-shot migration: local files (users/*, accounts.json) -> MongoDB Atlas.

Usage:
    $env:MONGODB_URI="mongodb+srv://<user>:<pass>@hakbud.2p6sefa.mongodb.net/?appName=hakbud"
    python scripts/migrate_to_mongo.py

Safe to re-run (upserts only, never deletes). Prints per-user counts.
"""
import csv
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

try:  # pick up local .env for dev convenience
    from dotenv import load_dotenv
    load_dotenv(os.path.join(BASE_DIR, ".env"))
except Exception:
    pass

from src import mongo_store as mongo  # noqa: E402

ACCOUNTS_FILE = os.path.join(BASE_DIR, "templates", "accounts.json")
USERS_FOLDER = os.path.join(BASE_DIR, "users")


def _read_csv(path, fields):
    if not os.path.exists(path):
        return []
    rows = []
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                rows.append({k: (r.get(k) or "") for k in fields})
    except Exception as e:
        print(f"[csv] read failed {path}: {e}")
    return rows


HISTORY_FIELDS = ["videoId", "title", "artist", "thumbnail",
                  "duration", "playedAt", "durationPlayed", "completed"]
LIKED_FIELDS = ["videoId", "title", "artist", "thumbnail", "duration"]
SEARCH_FIELDS = ["query", "searchedAt"]


def main():
    if not mongo.mongo_enabled():
        print("MONGODB_URI not set. Set it first, e.g.:")
        print('  $env:MONGODB_URI="mongodb+srv://<db_username>:<db_password>@hakbud.2p6sefa.mongodb.net/?appName=hakbud"')
        sys.exit(1)
    info = mongo.ping()
    if not info.get("ok"):
        print("Mongo unreachable:", info.get("error"))
        sys.exit(1)
    print(f"[mongo] connected (db={info.get('db')})")

    # 1. accounts
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            accounts = json.load(f)
    except Exception:
        accounts = []
    for a in accounts or []:
        if isinstance(a, dict) and a.get("username") and "password" in a:
            mongo.mongo_upsert_account(a["username"], a["password"])
    print(f"accounts: {len(accounts or [])} upserted")

    # 2. per-user files
    if not os.path.isdir(USERS_FOLDER):
        print("no users/ folder, done")
        return
    for fn in sorted(os.listdir(USERS_FOLDER)):
        folder = os.path.join(USERS_FOLDER, fn)
        if not os.path.isdir(folder):
            continue
        username = fn  # sanitized folder name
        # recover display name from accounts list when possible
        for a in accounts or []:
            safe = "".join(c if c.isalnum() or c in "_-" else "_" for c in a.get("username", ""))
            if safe == fn:
                username = a["username"]
                break
        try:
            pp = os.path.join(folder, "profile.json")
            if os.path.exists(pp):
                with open(pp, "r", encoding="utf-8") as f:
                    mongo.mongo_save_profile(username, json.load(f))
            liked = _read_csv(os.path.join(folder, "liked.csv"), LIKED_FIELDS)
            if liked:
                mongo.mongo_set_liked(username, liked)
            hist = _read_csv(os.path.join(folder, "history.csv"), HISTORY_FIELDS)
            if hist:
                mongo.mongo_set_history(username, hist)
            searches = _read_csv(os.path.join(folder, "searches.csv"), SEARCH_FIELDS)
            if searches:
                mongo.mongo_set_searches(username, searches)
            plp = os.path.join(folder, "playlists.json")
            if os.path.exists(plp):
                with open(plp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, list) and d:
                    mongo.mongo_save_playlists(username, d)
            rrp = os.path.join(folder, "rewind_read.json")
            if os.path.exists(rrp):
                with open(rrp, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d:
                    mongo.mongo_save_rewind_read(username, d)
            # events.jsonl -> events collection
            evp = os.path.join(folder, "events.jsonl")
            n_ev = 0
            if os.path.exists(evp):
                with open(evp, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(ev, dict):
                            mongo.mongo_append_event(username, ev)
                            n_ev += 1
            print(f"user {username}: liked={len(liked)} history={len(hist)} "
                  f"searches={len(searches)} events={n_ev}")
        except Exception as e:
            print(f"user {username} FAILED: {e}")


if __name__ == "__main__":
    main()
