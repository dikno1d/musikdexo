"""Language-aware radio: script detection + same-language preference."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as rec

DEV = chr(0x939) + chr(0x93F) + chr(0x902)  # Devanagari syllable
TA = chr(0xB85)  # Tamil letter


def test_detect_lang_scripts():
    assert rec._detect_lang("Shape of You", "Ed Sheeran") == "english"
    assert rec._detect_lang(DEV + " song", "Artist") == "hindi"
    assert rec._detect_lang("song", chr(0xA2E) + " artist") == "punjabi"  # Gurmukhi
    assert rec._detect_lang(TA + " song", "Artist") == "tamil"
    assert rec._detect_lang(chr(0xC05) + " song", "Artist") == "telugu"
    assert rec._detect_lang("", "") == "other"
    assert rec._detect_lang("123 !!") == "other"


def test_detect_lang_roman():
    # Roman-script Indian tracks must NOT read as English — otherwise the
    # language journey leaks Hindi queue slots to English pop.
    assert rec._detect_lang("Tum Hi Ho", "Arijit Singh") == "hindi"
    assert rec._detect_lang("Dard Dilo Ke", "Mohammed Irfan") == "hindi"
    assert rec._detect_lang("Kesariya", "Arijit Singh") == "hindi"
    assert rec._detect_lang("Apna Time Aayega", "Ranveer Singh") == "hindi"
    assert rec._detect_lang("Pasoori", "Ali Sethi") == "punjabi"
    assert rec._detect_lang("Bijlee Bijlee", "Hardy Sandhu") == "punjabi"
    assert rec._detect_lang("Heeriye", "Jasleen Royal") == "punjabi"
    assert rec._detect_lang("Despacito", "Luis Fonsi") == "spanish"
    assert rec._detect_lang("Bhalobasa", "Rupam") == "bengali"
    assert rec._detect_lang("Kadhal", "Anirudh") == "tamil"
    assert rec._detect_lang("Prema", "DSP") == "telugu"
    assert rec._detect_lang("Sneham", "Artist") == "malayalam"
    # English stays English — incl. contraction fragments and short words
    assert rec._detect_lang("Blinding Lights", "The Weeknd") == "english"
    assert rec._detect_lang("Save Your Tears", "The Weeknd") == "english"
    assert rec._detect_lang("Levitating", "Dua Lipa") == "english"
    assert rec._detect_lang("Blue Eyes", "Honey Singh") == "english"
    assert rec._detect_lang("Stereo Hearts", "Gym Class Heroes") == "english"
    assert rec._detect_lang("Na Na Na", "Artist") == "english"


def _mk(title, artist, vid):
    return {"videoId": vid, "title": title, "artists": [{"name": artist}],
            "thumbnails": [], "duration_seconds": 200}


def test_radio_prefers_seed_language(monkeypatch):
    hindi = [_mk(DEV + " %d" % i, "Hindi Artist", "H%09d" % i) for i in range(4)]
    eng = [_mk("English Song %d" % i, "English Artist", "E%09d" % i) for i in range(4)]
    monkeypatch.setattr(rec, "_watch_tracks", lambda vid, limit=25: hindi + eng)
    monkeypatch.setattr(rec, "_artist_top_results", lambda bid: [])
    monkeypatch.setattr(rec, "_related_artist_ids", lambda bid, max_artists=4: [])
    monkeypatch.setattr(rec, "_charts_songs", lambda region="US", limit=15: [])
    monkeypatch.setattr(rec, "get_song_meta",
                        lambda vid: {"videoId": vid, "title": DEV, "artist": "Arijit",
                                     "artistId": None, "thumbnail": "", "duration": 200})
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [])
    seed = DEV + " seed"
    out = rec.get_radio("SEEDVID0001", username=None, limit=8,
                        seed_title=seed, seed_artist="Arijit")
    assert len(out) == 4  # diversify: max 2 per artist x 2 artists
    assert out[0]["videoId"].startswith("H")  # Hindi leads the journey
    langs = [rec._detect_lang(t["title"], t["artist"]) for t in out]
    assert "hindi" in langs and "english" in langs  # ...but mixed, YT-style


def test_radio_prefers_roman_seed_language(monkeypatch):
    # Same journey as the script test, but Roman-script: a "Tum Hi Ho" seed
    # must lead with Hindi tracks, not English pop.
    roman_hindi = [
        _mk("Dard Dilo Ke", "Mohammed Irfan", "RH%06d" % 0),
        _mk("Kesariya", "Arijit Singh", "RH%06d" % 1),
        _mk("Apna Time Aayega", "Ranveer Singh", "RH%06d" % 2),
        _mk("Samjhawan", "Arijit Singh", "RH%06d" % 3),
    ]
    eng = [_mk("English Song %d" % i, "English Artist %d" % i, "RE%06d" % i)
           for i in range(4)]
    monkeypatch.setattr(rec, "_watch_tracks", lambda vid, limit=25: roman_hindi + eng)
    monkeypatch.setattr(rec, "_artist_top_results", lambda bid: [])
    monkeypatch.setattr(rec, "_related_artist_ids", lambda bid, max_artists=4: [])
    monkeypatch.setattr(rec, "_charts_songs", lambda region="US", limit=15: [])
    monkeypatch.setattr(rec, "get_song_meta",
                        lambda vid: {"videoId": vid, "title": "Tum Hi Ho",
                                     "artist": "Arijit Singh",
                                     "artistId": None, "thumbnail": "", "duration": 200})
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [])
    out = rec.get_radio("SEEDVID0004", username=None, limit=8,
                        seed_title="Tum Hi Ho", seed_artist="Arijit Singh")
    assert len(out) == 8
    assert out[0]["videoId"].startswith("RH")  # Hindi leads the journey
    langs = [rec._detect_lang(t["title"], t["artist"]) for t in out]
    assert "hindi" in langs and "english" in langs  # ...but mixed, YT-style


def test_radio_seed_genre_boost(monkeypatch):
    # Same TYPE of music: a rock seed pushes the rock candidate above an
    # otherwise identical pop candidate, with zero user history.
    monkeypatch.setattr(rec, "_watch_tracks", lambda vid, limit=25: [
        _mk("Rock Anthem", "RockBand", "GROCK00001"),
        _mk("Pop Anthem", "PopStar", "GPOPP00001"),
    ])
    monkeypatch.setattr(rec, "_artist_top_results", lambda bid: [])
    monkeypatch.setattr(rec, "_related_artist_ids", lambda bid, max_artists=4: [])
    monkeypatch.setattr(rec, "_charts_songs", lambda region="US", limit=15: [])
    monkeypatch.setattr(rec, "get_song_meta",
                        lambda vid: {"videoId": vid, "title": "Seed Song",
                                     "artist": "SeedArtist",
                                     "artistId": None, "thumbnail": "", "duration": 200})
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [])
    monkeypatch.setattr(rec, "get_artist_info", lambda name: {
        "SeedArtist": {"genres": ["Rock"], "image": "", "name": name},
        "RockBand": {"genres": ["Rock"], "image": "", "name": name},
        "PopStar": {"genres": ["Pop"], "image": "", "name": name},
    }.get(name, {"genres": [], "image": "", "name": name}))
    monkeypatch.setattr(rec, "_build_taste_profile", lambda u: {
        "song_scores": {}, "artist_scores": {}, "genre_scores": {},
        "song_meta": {}, "disliked": set(), "play_count": 50,
        "like_count": 0, "is_cold_start": False})
    out = rec.get_radio("SEEDVID0005", username="u_genre", limit=10,
                        seed_title="Seed Song", seed_artist="SeedArtist")
    assert [t["videoId"] for t in out] == ["GROCK00001", "GPOPP00001"]


def test_radio_drops_skip_victims(monkeypatch):
    nineteen = "SKIPVICTIM1"
    monkeypatch.setattr(rec, "_watch_tracks", lambda vid, limit=25: [
        _mk("Skipped Song", "Skipped Artist", nineteen),
        _mk("Good Song", "Good Artist", "GOODTRACK01"),
    ])
    monkeypatch.setattr(rec, "_artist_top_results", lambda bid: [])
    monkeypatch.setattr(rec, "_related_artist_ids", lambda bid, max_artists=4: [])
    monkeypatch.setattr(rec, "_charts_songs", lambda region="US", limit=15: [])
    monkeypatch.setattr(rec, "get_song_meta",
                        lambda vid: {"videoId": vid, "title": "Seed", "artist": "Seed Artist",
                                     "artistId": None, "thumbnail": "", "duration": 200})
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [])
    monkeypatch.setattr(rec, "_build_taste_profile", lambda u: {
        "song_scores": {nineteen: -10.0}, "artist_scores": {}, "genre_scores": {},
        "song_meta": {}, "disliked": set(), "play_count": 50,
        "like_count": 0, "is_cold_start": False})
    out = rec.get_radio("SEEDVID0002", username="u", limit=10,
                        seed_title="Seed", seed_artist="Seed Artist")
    assert all(t["videoId"] != nineteen for t in out)
    assert any(t["videoId"] == "GOODTRACK01" for t in out)


def test_radio_excludes_ids_and_artists(monkeypatch):
    # xi/xa = the no-repeat contract: ids/artists the client queue already
    # holds must never come back, from ANY fill stage.
    monkeypatch.setattr(rec, "_watch_tracks", lambda vid, limit=25: [
        _mk("Played Song", "Played Artist", "PLAYEDID001"),
        _mk("Dom Song", "Dom Artist", "DOMTRACK001"),
        _mk("Fresh Song", "Fresh Artist", "FRESHTRK001"),
    ])
    monkeypatch.setattr(rec, "_artist_top_results", lambda bid: [])
    monkeypatch.setattr(rec, "_related_artist_ids", lambda bid, max_artists=4: [])
    monkeypatch.setattr(rec, "_charts_songs", lambda region="US", limit=15: [])
    monkeypatch.setattr(rec, "get_song_meta",
                        lambda vid: {"videoId": vid, "title": "Seed", "artist": "Seed Artist",
                                     "artistId": None, "thumbnail": "", "duration": 200})
    monkeypatch.setattr(rec, "yt_search", lambda q, limit=20: [])
    out = rec.get_radio("SEEDVID0003", username=None, limit=10,
                        seed_title="Seed", seed_artist="Seed Artist",
                        exclude_ids={"PLAYEDID001"}, exclude_artists={"Dom Artist"})
    vids = {t["videoId"] for t in out}
    assert "PLAYEDID001" not in vids
    assert "DOMTRACK001" not in vids
    assert "FRESHTRK001" in vids
