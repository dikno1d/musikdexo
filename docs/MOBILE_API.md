# Mobile JWT API — wiring (additive, preserves website)

This folder adds JWT mobile APIs WITHOUT modifying existing website routes.
New file: `src/mobile_api.py` (Blueprint `mobile_api`).

## Endpoints (all JSON, errors as `{error:{code,message}}`)

Auth (username + password — SAME DB as website, no email field):

- `POST /api/auth/register` `{username,password}` → `201 {token,user}`
- `POST /api/auth/login` `{username,password}` → `{token,user}`
- `GET /api/auth/me` `Authorization: Bearer <token>` → `{user}`
- `POST /api/auth/refresh` (Bearer) → `{token,user}`
- `POST /api/auth/logout` (Bearer) → `{success:true}` (client discards token)

Mobile data (Bearer required, SAME Atlas `users` accounts + library shapes as website):

- `GET /api/mobile/liked` → `{liked:[Track]}`
- `POST /api/mobile/liked` `{trackId,title,artist,thumbnail,duration,sourceUrl}` → `{success,liked}`
- `DELETE /api/mobile/liked/:trackId` → `{success,liked}`
- `GET /api/mobile/playlists` → `{playlists}`
- `POST /api/mobile/playlists` `{name,description}` → `201 {success,playlist}`
- `GET /api/mobile/playlists/:id` → `{playlist}`
- `PATCH /api/mobile/playlists/:id` `{name?,description?}` → `{success,playlist}`
- `DELETE /api/mobile/playlists/:id` → `{success}`
- `POST /api/mobile/playlists/:id/tracks` `{track:{...}}` → `{success,playlist}`
- `DELETE /api/mobile/playlists/:id/tracks/:trackId` → `{success,playlist}`
- `GET /api/mobile/search?q=` → `{tracks,songs}` normalized
- `GET /api/mobile/tracks/:trackId` → `{track}`
- `POST /api/mobile/tracks/:trackId/resolve` → `{trackId,audioUrl,thumbnailUrl,note}`
- `GET /api/mobile/rewind/latest` → `{period}`
- `GET /api/mobile/rewind/:pid` → Rewind slides payload (marks read)
- `GET /api/mobile/rewind/:pid/playlist` → `{tracks,songs}`
- `POST /api/mobile/history` `{videoId,title,artist,thumbnail,duration,playedAt,durationPlayed,completed}` → `{success}` (recommender logging)
- `GET /api/mobile/radio?v=&title=&artist=` → `{tracks,songs}` (up-next refill)
- `GET /api/mobile/most-played?limit=` → `{tracks,songs}` (global most-listened)
- `GET /api/mobile/profile` → `{user,counts,top_artists,top_songs,server_time}`

### Account sync (what the Android app actually uses)

The phone keeps its own copy of the library (works offline, instant UI) and
syncs with the account in ONE round trip:

- `GET /api/mobile/sync` → `{success,pushed_events:0,data}` — pull only
- `POST /api/mobile/sync` → `{success,pushed_events,data}` — push then pull

Request: `{since, liked:[Track], playlists:[{id,name,createdAt,songs}],
events:[PlayEvent], searches:[{query,at}], rewind_read:[periodId],
auto_playlists:[AutoPlaylist], display_name}`

Response `data`: `{liked, playlists, events, searches, rewind_read,
auto_playlists, display_name, server_time}`

Merge rules (union, never destructive — a phone or the account can be offline):

| field | rule |
| --- | --- |
| `liked` | union by track id (`trackId` OR `videoId` — website rows carry only `videoId`) |
| `playlists` | union by playlist id; the other side's songs are added |
| `events` | append-only through `log_event` (so the recommender sees them); the client only re-sends events newer than the watermark it last confirmed |
| `searches` | union by query (lowercased) |
| `rewind_read` | union |
| `auto_playlists` | newest `generatedAt` wins |
| `display_name` | last writer wins (Atlas, else the `_mobile` mirror) |

Rate limit: 120/min per account.

### Playlists the app builds for you

- `GET /api/mobile/auto-playlists` → `{playlists:[AutoPlaylist]}` — returns the
  stored copy, generating it on first use
- `POST /api/mobile/auto-playlists` → regenerates and persists
- `POST /api/mobile/auto-playlists/pin` `{key,id?,name?,songs?}` → `201
  {success,playlist}` — saves one generated playlist as a real playlist.
  Send `id` (the phone's local playlist id) so the two merge on sync instead of
  duplicating; the endpoint upserts by id.

`AutoPlaylist = {key,name,subtitle,generatedAt,songs:[Track]}`.

Generated from Atlas `events` aggregations (not the per-host SQLite cache), so
they are correct on a brand-new phone: `on_repeat` (your most played),
`popular` (most played by everyone, minus On repeat) and `because_<artist>`
(radio seeded with your own top song). Each source fails open — a cold account
still gets something playable.

`Track = {trackId,videoId,title,artist,thumbnail,duration,sourceUrl}`.
`sourceUrl` is the legacy `/api/stream?v=<id>` value (endpoint removed,
returns 404 — the app resolves audio on-device and falls back to it).

Existing session routes are UNCHANGED: `/login`, `/register`,
`/api/liked-songs`, `/api/playlists/*`, `/api/search-music`.
Audio playback: the server is metadata-only and serves zero audio bytes.
The website plays via the YouTube IFrame API; the app uses on-device extraction.

## Wiring (2 lines in `app.py`, near other imports)

```python
from src.mobile_api import mobile_api
app.register_blueprint(mobile_api)
```

No new pip deps: JWT is stdlib hmac, hashing is werkzeug (already via Flask),
storage is pymongo (already) with file fallback.

## Env (names only — see `.env.example`, never commit values)

- `SECRET_KEY` — JWT signing secret (required in prod, render.yaml generates)
- `MONGODB_URI` / `MONGO_URI` / `MONGODB_URL` — Atlas connection string
- `MONGODB_DB` — default `musicfr`

## Security

- CORS `*` for mobile clients + hardening headers
  (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) at blueprint level.
  Preflights (`OPTIONS`) for both namespaces are answered in a `before_request`
  hook — a catch-all OPTIONS *rule* loses to Flask's automatic OPTIONS on the
  concrete routes, so browsers got a 200 without CORS headers.
- Auth routes rate-limited 10/min per IP (in-memory sliding window);
  `/api/mobile/sync` is 120/min per account.
- Passwords never stored plaintext; hashes only.
- The `dev-only-insecure-secret` JWT fallback is only accepted when `SECRET_KEY`
  is unset. Once a real secret exists, tokens minted under the dev secret are
  rejected (previously they stayed valid forever).
- `trackId`/`videoId` dedupe: liked rows written by the website carry only
  `videoId`, so deduping on `trackId` alone duplicated songs in a library.

## Legal / ToS

- Resolve/download only content the user is authorized to access.
- Respect YouTube ToS, app-store rules, rights-holder constraints.
- Prefer official APIs. Audio resolution happens on-device (e.g.
  `youtubedl-android`); mobile downloads to private cache (`cache/songs/`)
  and plays `file://` URIs (Download-First Local Playback). No audio bytes
  ever transit the server.

## Android client wiring

`BuildConfig.SYNAPSE_API_BASE` ← `synapse.apiBaseUrl` in `local.properties`
(gitignored), and the same value is editable at runtime in
Settings → Account, so one APK can point at any deployment:

```properties
synapse.apiBaseUrl=https://<your-deployment>.onrender.com
```

With no URL the app runs as a local account: everything works, nothing is
uploaded, and the online sign-in button stays disabled with an explanation.

Account types:

- **Local** — no sign-in. Library lives in `filesDir/synapse/library.json`.
  Survives reinstall via `res/xml/data_extraction_rules.xml` +
  `res/xml/backup_rules.xml` (Android cloud backup), plus a one-tap export to a
  user-chosen file (SAF) that can be restored on another phone.
- **Online** — JWT; the same library lives in Atlas and is merged on every
  change (debounced), on app start and when connectivity returns.
