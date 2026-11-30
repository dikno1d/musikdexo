"""Manual smoke: fake events -> /api/home + /api/radio-mix via Flask test client.

Usage:  python scripts/smoke_recommender.py [username]
Live YTMusic calls are used when available; offline it falls back to
local library so the script still runs.
"""
import json
import sys
import time

sys.path.insert(0, ".")
import app as rec

USERNAME = sys.argv[1] if len(sys.argv) > 1 else "smoke_user"

rec.init_recommender_db()

client = rec.app.test_client()
with client.session_transaction() as sess:
    sess["username"] = USERNAME

now = int(time.time())
artists = ["Alan Walker", "Coldplay", "Daft Punk", "Ed Sheeran"]
for i in range(15):
    et = "complete" if i % 5 == 0 else "play"
    r = client.post("/api/event", json={
        "event_type": et, "videoId": f"smoke{i:02d}",
        "title": f"Smoke Title {i}", "artist": artists[i % 4],
        "position": 200 if et == "complete" else 120,
        "duration": 200, "context": "search" if i < 8 else "home",
        "query": "alan walker" if i < 8 else "",
    })
    print(f"event {i:02d} {et}: {r.status_code}")
client.post("/api/event", json={"event_type": "like", "videoId": "smoke00",
                                "title": "Smoke Title 0", "artist": "Alan Walker"})
client.post("/api/event", json={"event_type": "search", "query": "alan walker"})

t0 = time.time()
home = client.get("/api/home?refresh=1")
print(f"\nGET /api/home -> {home.status_code} in {time.time()-t0:.1f}s")
try:
    data = home.get_json() or {}
    print("cold_start:", data.get("cold_start"))
    print("quick_picks:", len(data.get("quick_picks", [])))
    for rail in data.get("rails", []):
        songs = rail.get("songs") or rail.get("items") or []
        print(f"  rail '{rail.get('title')}': {len(songs)} "
              f"e.g. {songs[0].get('title') + ' - ' + songs[0].get('artist') if songs else '-'}")
except Exception as e:
    print("home parse failed:", e)

t0 = time.time()
radio = client.get("/api/radio-mix?v=smoke00&title=Smoke%20Title%200&artist=Alan%20Walker")
print(f"\nGET /api/radio-mix -> {radio.status_code} in {time.time()-t0:.1f}s")
try:
    songs = (radio.get_json() or {}).get("songs", [])
    print("radio tracks:", len(songs))
    for s in songs[:10]:
        print(f"  - {s.get('title')} — {s.get('artist')} [{s.get('videoId')}] ({s.get('source')})")
    ids = [s.get("videoId") for s in songs]
    assert "smoke00" not in ids, "seed leaked into radio!"
    arts = [str(s.get("artist", "")).lower() for s in songs]
    bad = [i for i in range(len(arts)-1) if arts[i] and arts[i] == arts[i+1]]
    print("consecutive same-artist violations:", bad)
except Exception as e:
    print("radio parse failed:", e)

print("\nprofile:", json.dumps(
    {k: (len(v) if isinstance(v, dict) else v)
     for k, v in rec._build_taste_profile(USERNAME).items()
     if k in ("play_count", "like_count", "is_cold_start")}, indent=2))
