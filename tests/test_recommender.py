"""Offline recommender tests — YTMusic is mocked, no network needed."""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec


# ---------------------------------------------------------------- fake YTMusic
def _mk_song(vid, title, artist, dur=200):
    return {"videoId": vid, "title": title, "artist": artist,
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "duration": dur, "album": ""}


class FakeYTM:
    def search(self, q, filter=None, limit=20):  # noqa: A002
        base = abs(hash(q)) % 1000
        artists = ["Alpha", "Beta", "Gamma", "Delta", "Epsilon"]
        return [
            {"videoId": f"vid{base}_{i:02d}", "title": f"{q} song {i}",
             "artists": [{"name": artists[(base + i) % 5]}],
             "thumbnails": [], "duration_seconds": 200 + i,
             "album": {"name": ""}}
            for i in range(limit)
        ]

    def get_watch_playlist(self, video_id, limit=25):
        return {"tracks": [
            {"videoId": f"rel{i:02d}", "title": f"Related {i}",
             "artists": [{"name": f"Artist{i % 4}"}],
             "thumbnails": [], "duration_seconds": 210}
            for i in range(10)
        ]}

    def get_charts(self, country="US"):
        return {"songs": [
            {"videoId": f"chart{i:02d}", "title": f"Chart {i}",
             "artists": [{"name": f"Star{i % 5}"}], "thumbnails": []}
            for i in range(20)
        ]}

    def get_artist(self, browse_id):
        return {"related": {"results": [{"artist": "SimA"}, {"artist": "SimB"}]}}

    def get_song(self, video_id):
        return {"videoDetails": {"title": "Seed Title", "author": "Seed Artist"}}


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    """Isolate filesystem (users + sqlite) and network per test."""
    users = tmp_path / "users"
    data = tmp_path / "data"
    users.mkdir()
    data.mkdir()
    monkeypatch.setattr(rec, "USERS_FOLDER", str(users))
    monkeypatch.setattr(rec, "DATA_DIR", str(data))
    monkeypatch.setattr(rec, "REC_DB_PATH", str(data / "recommender.db"))
    monkeypatch.setattr(rec, "REC_META_LOCK", str(data / ".lock"))
    monkeypatch.setattr(rec, "_ytmusic", FakeYTM())
    monkeypatch.setattr(rec, "get_artist_info", lambda name: {"genres": [], "image": "", "name": name})
    # Hermetic: tests must never touch the real Atlas cluster even when
    # MONGODB_URI is set in the developer's .env.
    for _var in ("MONGODB_URI", "MONGO_URI", "MONGODB_URL"):
        monkeypatch.delenv(_var, raising=False)
    rec._YT_CACHE.clear()
    with rec._HOME_CACHE_LOCK:
        rec._HOME_CACHE.clear()
    with rec._CACHE_LOCK:
        rec._CACHE.clear()
    rec.init_recommender_db()
    return tmp_path


def _seed_user(username, n_plays=12, n_complete=3, liked=True):
    now = int(time.time())
    for i in range(n_plays):
        rec.log_event(username, "play", videoId=f"song{i:02d}",
                      title=f"Title {i}", artist=f"Artist{i % 4}",
                      position=120, duration=200, context="search",
                      query="alan walker", ts=now - i * 100)
    for i in range(n_complete):
        rec.log_event(username, "complete", videoId=f"song{i:02d}",
                      title=f"Title {i}", artist=f"Artist{i % 4}",
                      position=200, duration=200, context="home", ts=now - i * 50)
    if liked:
        rec.log_event(username, "like", videoId="song00",
                      title="Title 0", artist="Artist0", ts=now)


def test_profile_not_cold_and_home_has_picks(iso):
    _seed_user("u1")
    prof = rec._build_taste_profile("u1")
    assert rec._is_cold_start(prof) is False
    home = rec.get_home("u1")
    assert home["cold_start"] is False
    qp = home["quick_picks"]
    assert len(qp) >= 5
    ids = [s["videoId"] for s in qp]
    assert len(ids) == len(set(ids))
    # rails keep legacy `songs` key + additive `items`
    for rail in home["rails"]:
        assert "songs" in rail and "items" in rail


def test_cooccurrence_candidates(iso):
    _seed_user("u2")
    con = rec.db()
    try:
        con.execute("INSERT INTO cooccurrence(a,b,count,weight,last_updated)"
                    " VALUES(?,?,?,?,?)"
                    " ON CONFLICT(a,b) DO UPDATE SET count=count+1, weight=weight+1",
                    ("song00", "songCO", 3, 2.5, int(time.time())))
        con.execute("INSERT INTO song_stats(video_id,title,artist,plays,last_played)"
                    " VALUES(?,?,?,?,?)"
                    " ON CONFLICT(video_id) DO UPDATE SET title=excluded.title",
                    ("songCO", "Co Title", "Co Artist", 5, int(time.time())))
        con.commit()
    finally:
        con.close()
    out = rec._candidates_from_cooccurrence(["song00"], limit=20)
    assert any(c["videoId"] == "songCO" for c in out)


def test_diversify_caps_per_artist():
    tracks = [{"videoId": f"a{i}", "title": f"t{i}", "artist": "Same"} for i in range(5)]
    out = rec._diversify(tracks, max_per_artist=2)
    assert len([t for t in out if t["artist"] == "Same"]) == 2


def test_remove_seed_covers_title_artist():
    tracks = [
        {"videoId": "v1", "title": "Faded", "artist": "Alan Walker"},
        {"videoId": "v2", "title": "Faded", "artist": "Alan Walker"},
        {"videoId": "v3", "title": "On My Way", "artist": "Alan Walker"},
    ]
    out = rec._remove_seed(tracks, "v1", seed_title="Faded", seed_artist="Alan Walker")
    assert all(t["videoId"] != "v1" for t in out)
    assert all((t["title"], t["artist"]) != ("Faded", "Alan Walker") for t in out)
    assert any(t["videoId"] == "v3" for t in out)


def test_radio_never_seed_no_consecutive(iso):
    _seed_user("u3")
    res = rec.get_radio("seed123", "u3", limit=10,
                        seed_title="Seed Title", seed_artist="Seed Artist")
    assert len(res) > 0
    assert all(t["videoId"] != "seed123" for t in res)
    assert all((t["title"], t["artist"]) != ("Seed Title", "Seed Artist") for t in res)
    arts = [str(t["artist"]).lower() for t in res]
    assert not any(a == b for a, b in zip(arts, arts[1:]))
    counts: dict = {}
    for t in res:
        counts[t["artist"]] = counts.get(t["artist"], 0) + 1
    assert all(v <= 2 for v in counts.values())


# ------------------------------------------------------- bug-fix regression
class SameTitleFake:
    """Watch playlist + artist tops stuffed with same-title lookalikes."""

    def search(self, q, filter=None, limit=20):  # noqa: A002
        return []

    def get_watch_playlist(self, video_id, limit=25):
        return {"tracks": [
            {"videoId": "seedVID", "title": "Faded",
             "artists": [{"name": "Alan Walker", "id": "UCseed"}],
             "thumbnails": [], "duration_seconds": 212},
            {"videoId": "dupVID1", "title": "Faded",
             "artists": [{"name": "Alan Walker"}], "thumbnails": [], "duration_seconds": 212},
            {"videoId": "covVID1", "title": "Faded (Cover)",
             "artists": [{"name": "Jane Cover"}], "thumbnails": [], "duration_seconds": 200},
            {"videoId": "okVID1", "title": "On My Way",
             "artists": [{"name": "Alan Walker"}], "thumbnails": [], "duration_seconds": 190},
            {"videoId": "okVID2", "title": "Alone",
             "artists": [{"name": "Alan Walker"}], "thumbnails": [], "duration_seconds": 150},
            {"videoId": "okVID3", "title": "Titanium",
             "artists": [{"name": "Sia"}], "thumbnails": [], "duration_seconds": 240},
        ]}

    def get_song(self, video_id):
        return {"videoDetails": {"title": "Faded", "author": "Alan Walker",
                                 "channelId": "UCseed"},
                "artists": [{"id": "UCseed", "name": "Alan Walker"}]}

    def get_artist(self, channelId):  # noqa: N803
        if channelId == "UCseed":
            return {"songs": {"results": [
                {"videoId": "dupVID2", "title": "Faded",
                 "artists": [{"name": "Alan Walker"}], "thumbnails": []},
                {"videoId": "okVID4", "title": "Darkside",
                 "artists": [{"name": "Alan Walker"}], "thumbnails": []},
            ]}, "related": {"results": [
                {"browseId": "UCfriend", "artist": "Friend"}]}}
        return {"songs": {"results": [
            {"videoId": "okVID5", "title": "Friend Song",
             "artists": [{"name": "Friend"}], "thumbnails": []},
        ]}, "related": {"results": []}}

    def get_charts(self, country="US"):
        return {"songs": []}


def test_radio_never_returns_same_title(iso, monkeypatch):
    monkeypatch.setattr(rec, "_ytmusic", SameTitleFake())
    rec._YT_CACHE.clear()
    _seed_user("u_same")
    res = rec.get_radio("seedVID", "u_same", limit=10,
                        seed_title="Faded", seed_artist="Alan Walker")
    assert len(res) > 0
    assert all(t["videoId"] != "seedVID" for t in res)
    for t in res:
        assert (str(t["title"]).strip().lower(),
                str(t["artist"]).strip().lower()) != ("faded", "alan walker")


def test_search_ranks_official_above_cover():
    official = {"title": "Faded", "channel": "Alan Walker - Topic",
                "view_count": 3_000_000_000, "duration": 212}
    cover = {"title": "Faded (Cover by Jane)", "channel": "JaneDoe Music",
             "view_count": 50000, "duration": 200}
    clean = {"title": "Faded", "channel": "JaneDoe Music",
             "view_count": 50000, "duration": 200}
    assert rec._score_raw(official, query="Faded") > rec._score_raw(cover, query="Faded")
    # the -80 junk penalty bites vs an otherwise identical clean upload
    assert rec._score_raw(cover, query="Faded") < rec._score_raw(clean, query="Faded")


# ------------------------------------------------- radio song-only gate
def test_is_real_song_gates_video_type():
    atv = {"videoId": "a" * 11, "title": "Payphone",
           "videoType": "MUSIC_VIDEO_TYPE_ATV",
           "artists": [{"name": "Maroon 5"}]}
    omv = {"videoId": "b" * 11, "title": "Sugar",
           "videoType": "MUSIC_VIDEO_TYPE_OMV",
           "artists": [{"name": "Maroon 5"}]}
    album = {"videoId": "c" * 11, "title": "Top Hits 2026",
             "videoType": "MUSIC_VIDEO_TYPE_ALBUM",
             "artists": [{"name": "Lumivox"}]}
    ugc = {"videoId": "d" * 11, "title": "Non-Stop Hits",
           "videoType": "MUSIC_VIDEO_TYPE_UGC",
           "artists": [{"name": "DJ Hornet"}]}
    assert rec._is_real_song(atv) is True
    assert rec._is_real_song(omv) is True
    assert rec._is_real_song(album) is False
    assert rec._is_real_song(ugc) is False
    # no videoType (artist tops / related sections): real singer passes,
    # compilation channel does not
    assert rec._is_real_song({"videoId": "e" * 11, "title": "Girls Like You",
                              "artists": [{"name": "Maroon 5"}]}) is True
    assert rec._is_real_song({"videoId": "f" * 11, "title": "Top Hits Mix",
                              "artists": [{"name": "Best Songs 2023"}]}) is False
    assert rec._is_real_song({"title": "NoId", "artists": [{"name": "X"}]}) is False


def test_junk_title_and_artist_patterns():
    for bad in ("Top Hits 2026 Best English Songs 2026 - Trending Music 2026",
                "Top Hits 8", "90's Flash Back Hits", "Non-Stop Hits",
                "Top Hits Playlist", "Full Album Playlist"):
        assert rec._is_junk_title(bad) is True, bad
    for good in ("Payphone", "Blinding Lights", "Dard Dilo Ke", "Smells Like Teen Spirit"):
        assert rec._is_junk_title(good) is False, good
    for bad in ("Popular Songs", "Top Hits", "Radio Top Singers", "Lumivox Top Hits Mix"):
        assert rec._is_junk_artist(bad) is True, bad
    # real DJs / artists must NOT match — only compilation phrases do
    for good in ("Maroon 5", "Arijit Singh", "Nirvana", "David Guetta", "DJ Snake"):
        assert rec._is_junk_artist(good) is False, good


class MixedWatchFake:
    """Watch playlist mixing real songs with playlist/album/UGC entries."""

    def search(self, q, filter=None, limit=20):  # noqa: A002
        return []

    def get_watch_playlist(self, video_id, limit=25):
        thumbs = [{"url": "https://i.ytimg.com/vi/x/mqdefault.jpg", "width": 320}]
        return {
            "tracks": [
                {"videoId": "vid_payphone", "title": "Payphone",
                 "videoType": "MUSIC_VIDEO_TYPE_ATV",
                 "artists": [{"name": "Maroon 5"}],
                 "thumbnails": thumbs, "length": "4:08"},
                {"videoId": "vid_tohits", "title": "Top Hits 2026 Best English Songs",
                 "videoType": "MUSIC_VIDEO_TYPE_ALBUM",
                 "artists": [{"name": "Lumivox"}],
                 "thumbnails": thumbs, "length": "1:00:00"},
                {"videoId": "vid_nonstop", "title": "Non-Stop Hits",
                 "videoType": "MUSIC_VIDEO_TYPE_UGC",
                 "artists": [{"name": "DJ Hornet"}],
                 "thumbnails": thumbs, "length": "30:00"},
            ],
            "related": "REL_browse_id",
        }

    def get_song_related(self, browse_id):
        assert browse_id == "REL_browse_id"
        thumbs = [{"url": "https://i.ytimg.com/vi/x/mqdefault.jpg", "width": 320}]
        return [
            {"title": "You might also like", "contents": [
                {"videoId": "vid_sugar", "title": "Sugar",
                 "artists": [{"name": "Maroon 5"}], "thumbnails": thumbs,
                 "duration_seconds": 300},
            ]},
            {"title": "Recommended playlists", "contents": [
                {"title": "Top Hits Playlist", "playlistId": "RDxxx",
                 "thumbnails": thumbs},
            ]},
        ]

    def get_song(self, video_id):
        return {"videoDetails": {"title": "Payphone", "author": "Maroon5VEVO",
                                 "lengthSeconds": "231"}}

    def get_charts(self, country="US"):
        return {"songs": []}


def test_radio_mix_filters_playlists(iso, monkeypatch):
    """Radio mix should never include playlist/album entries."""
    monkeypatch.setattr(rec, "_ytmusic", MixedWatchFake())
    rec._YT_CACHE.clear()
    mix = rec.get_radio("seedabc", "radio_user", limit=10,
                        seed_title="Payphone", seed_artist="Maroon 5")
    assert len(mix) > 0
    vids = {m["videoId"] for m in mix}
    assert "vid_tohits" not in vids
    assert "vid_nonstop" not in vids
    titles = [m["title"] for m in mix]
    assert all("Top Hits" not in t and "Non-Stop" not in t for t in titles)
    # every row is a complete song row — no nulls, no Various Artists
    for m in mix:
        assert m["videoId"] and m["title"] and m["artist"] \
            and m["thumbnail"] and m["duration"]
        assert m["artist"] != "Various Artists"
    # repeat call hits the per-seed pool cache: same list, no recompute
    mix2 = rec.get_radio("seedabc", "radio_user", limit=10,
                         seed_title="Payphone", seed_artist="Maroon 5")
    assert [m["videoId"] for m in mix2] == [m["videoId"] for m in mix]

