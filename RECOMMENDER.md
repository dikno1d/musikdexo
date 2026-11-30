# Recommender v2 — pipeline, endpoints, weights, tuning

YouTube-Music-style personalization for the **web-only** app (`app.py` + `mobile.html` + `player.js`).
Playback is client-side (official YouTube IFrame player); the server only
serves metadata (search/charts/radio) plus auth, accounts and user data.

## Pipeline

```
frontend events ──► POST /api/history | POST /api/event
                        │ append users/{u}/events.jsonl + SQLite events
                        │ update song_stats + cooccurrence + profile.json
                        ▼
_build_taste_profile(u) ──► song_scores / artist_scores / genre_scores
                        ▼
radio: watch-playlist → artist tops (by artistId) → related-artist
       tops → trending fill; hard filters (seed id, same norm-title,
       junk) → taste rank → disliked filter
home:  taste (own library) + cooccurrence + trending + recent
                        ▼
_diversify (≤2/artist, no dup id/title, no back-to-back) ──► home / radio
```

## Event model

`users/{u}/events.jsonl` (append-only) mirrored in `data/recommender.db:events`.
Types: `play | complete | skip | like | unlike | dislike | search`.
`POST /api/history` accepts the old payload (`videoId,title,artist,thumbnail,
duration,playedAt,durationPlayed,completed`) **and** the rich payload
(`event_type,position,duration,context,query`); missing `event_type` is inferred:
`completed→complete`, `durationPlayed≤5→skip`, else `play`.
`POST /api/event` is the generic sink (like/unlike/dislike/search/play/complete/skip).

Frontend (`mobile.html`): fires `play` after 6 s,
`complete` on `ended`, `skip` when changing track with ≤30 s elapsed;
search box posts `search`; heart posts `like/unlike`; sheet/menu has
“Play less like this” → `dislike`.

## Taste profile (`_build_taste_profile`)

Last 500 events, decay `w = 1/(1+days/7)`:

| event | song | artist |
|---|---|---|
| like | +15 | +8 |
| complete | +3·w | +1.8·w |
| play pos>30 | +1·w | +0.6·w |
| play 5–30 | −2·w | — |
| play ≤5 / skip | −5·w / −2·w | — |
| dislike | −20 | −10 |

Genre affinity = artist score × 0.3 via `get_artist_info()` cache.
Cold start = `<10 plays and 0 likes`.

## Candidates (no text search in autoplay/home)

Radio/home seeding never uses `search("{title} {artist}")` or
`search("{artist} songs")` — text search is what surfaced same-title
covers/remixes and wrong recordings.

- `_candidates_from_yt_related` — `get_watch_playlist(seed, limit=25)["tracks"]` (radio primary)
- `_candidates_from_artist_top` — `get_artist(artistId)["songs"]["results"]`,
  artistId from `get_song(seed)`, no search
- `_candidates_from_related_artist_tops` — related browseIds from
  `get_artist(artistId)`, then each related artist's top songs, no search
- `_candidates_from_cooccurrence` — SQL `cooccurrence WHERE a IN (…) ORDER BY weight`
- `_candidates_from_trending` — `get_charts("US")`, fallback `search("top hits")`
- `_candidates_from_taste` — top scored songs from the user's own library only (re-listen)

Uniform shape: `{videoId,title,artist,thumbnail,duration,source}`.
TTL cache 15 min (`_yt_cached`), ≤3 concurrent YTM calls (`_YT_SEMAPHORE`);
failures log at WARNING and fall back silently.

## Search ranking (`_score_raw`)

`_score_raw(item, query)` (query passed through from `yt_search`):
+100 exact normalised-title match, +40 prefix match, +15 substring match;
−80 for any junk version (cover/remix/karaoke/instrumental/sped up/slowed/
nightcore/8d/reverb/lyric(s)/live/concert/reaction/mashup/tribute/parody/
ai cover/edit); +60 `- Topic` channel; +35 VEVO; +20 `official` channel;
+10 records/music channel; −30 for duration outside 90–600 s;
+viewCount/1e6 capped at +20. `yt_search` additionally drops junk versions
(unless nothing else exists), sorts by score, and caches 15 min.
Official/high-view recordings therefore rank above covers and edits.

## Playback (client-side)

No server audio: `src/renderer/player.js` drives one official YouTube
IFrame player (embed-blocked tracks fall back to direct audio in the same
module). The server only supplies metadata; play/skip/complete events
still flow through `/api/history` + `/api/event` below.

## Ranking (`DEFAULT_RANK_WEIGHTS`)

`yt_related 1.0, taste_song 1.2, taste_artist 0.9, same_artist 0.8,
cooccurrence 0.7, similar_artist 0.6, trending 0.4, popularity 0.3, freshness 0.2`.
Score ≈ `2·source_w + 0.4·taste + 0.25·artist_affinity + 2·0.3·popularity
+ genre + seed-artist bonus`, dislike −50.

## Diversity

`_diversify(max_per_artist=2)`: dedup id + (title,artist), cap per artist,
greedy reorder to avoid back-to-back same artist (accepted as last resort when
unavoidable). Radio additionally strips seed id and seed (title,artist).

## Endpoints (contract unchanged, additive fields only)

- `GET /api/home[?refresh=1]` → `{quick_picks, rails:[{title,songs,items}], cold_start}`
- `GET /api/radio-mix?v=&title=&artist=` → `{songs:[…20], tracks:[…20], seed}` (now `get_radio`)
- `POST /api/similar {videoId|v|song}` → `{songs:[…10], tracks:[…10]}`
- `POST /api/history` (old + rich payload), `POST /api/event`, `POST /api/search-log`

Home rails: `Listen again | Recommended for you | More of what you like | Quick picks`
(+ legacy aliases `Recently played`, `Trending…` for old clients).
Autoplay: when ≤2 tracks remain after `ended`, clients fetch `/api/radio-mix`
for the finished track and append. Search tap → queue `[picked, …radio]`.

## Storage / migration

- `data/recommender.db`: `events, song_stats, cooccurrence, meta` (+indexes).
- `users/{u}/profile.json`: `{liked, disliked, artist_affinity, genre_affinity}` (atomic tmp+replace).
- Startup `init_recommender()`: create tables, backfill `song_stats`/`cooccurrence`
  from `users/*/history.csv` once (lock file `.recommender_migrated.lock`,
  `meta.schema_version=1`), rebuild `song_stats` at most once/24 h.

## Tuning

- Weights: `DEFAULT_RANK_WEIGHTS` in `app.py`; boost `taste_song` for stronger
  personalization, `trending` for discovery.
- Diversity: `_diversify(..., max_per_artist=N)`; radio uses 2, home uses 2.
- Decay: `_event_decay` — smaller divisor = longer memory.
- Caches: `_YT_CACHE_TTL` (15 min), `_HOME_CACHE_TTL` (15 min fresh + 30 min
  stale-while-revalidate); bypass with `?refresh=1`. Search hits cache 1 h
  (empties 5 min), singleflight dedupes concurrent identical queries.
  Search/meta use the LRU `_CACHE` (`search::`, `meta::` keys).

## Offline testing

All YTMusic calls are wrapped in try/except with fallbacks.
`tests/test_recommender.py` monkeypatches `app._ytmusic` + `get_artist_info`,
so `pytest -q` runs offline. `scripts/smoke_recommender.py` uses live APIs when
reachable, otherwise local-library fallbacks still return a valid feed.
