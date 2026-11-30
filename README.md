# Synapse Music

Flask backend + single-page web player, plus a JWT API for the Android app.
Normal web/desktop playback is client-side through the YouTube IFrame API.
The optional ESP32 bridge is the one exception: the server transcodes a
requested track to MP3 and streams it to the board, which forwards it to a
Bluetooth A2DP device such as the Redmi Buds 5C.

## Project layout

| Path | Purpose |
| --- | --- |
| `app.py` | Main Flask app: auth, recommendations, metadata, web routes |
| `src/mobile_api.py` | JWT API used by the Android app |
| `src/mongo_store.py` | MongoDB user store (falls back to local files) |
| `src/shared_cache.py` | Shared Redis/local cache for scale-out |
| `src/renderer/` | Web player UI (`mobile.html`, `player.js`) |
| `templates/` | Login page + `accounts.json` (local account store) |
| `data/` | Recommender SQLite DB + artist-info cache |
| `users/` | Per-user listening history, playlists, rewind data |
| `tests/` | Offline pytest suite (no network required) |
| `scripts/` | One-shot Mongo migration + manual recommender smoke test |
| `esp32/` | Arduino sketch for the Bluetooth A2DP player |
| `resources/bin/` | Local-only `yt-dlp.exe` used by the ESP32 audio route |

## Run locally

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
python app.py
```

The app starts at `http://localhost:5000` (override with `PORT`). It runs
without MongoDB or Redis by falling back to local files and an in-process
cache.

## Tests

```bat
pip install pytest
python -m pytest -q
```

## Deploy

`render.yaml` + `build.sh` + `gunicorn.conf.py` are set up for Render.
`Procfile` (`gunicorn app:app`) covers other Procfile-based hosts.

The ESP32 bridge needs two extra Python packages (`yt-dlp`, `imageio-ffmpeg`),
both listed in `requirements.txt`, so a normal Render rebuild is enough.

## ESP32 Bluetooth player (Redmi Buds 5C)

The board is a Bluetooth **Classic** A2DP source. Use a classic ESP32
(ESP32-WROOM-32 / WROVER / DevKit). ESP32-S3, C3 and C6 do **not** support
Bluetooth Classic and will not work with the earbuds.

### 1. Server configuration

Generate a device code and set it in the Render dashboard (Environment) as
`DEVICE_KEY`. The same value goes into the sketch and into the website's
pairing form.

```bat
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

For local development put the same line in `.env`. Never commit the real code.

### 2. Flash the board

Copy `esp32/secrets.example.h` to `esp32/secrets.h` and fill in
`SYNAPSE_WIFI_SSID`, `SYNAPSE_WIFI_PASSWORD`, `SYNAPSE_SERVER_URL` and
`SYNAPSE_DEVICE_KEY`. `secrets.h` is gitignored, so the real values never reach
GitHub or Render. Then open `esp32/synapse_esp32.ino` in Arduino IDE.

Install these libraries from Library Manager:

| Library | Author |
| --- | --- |
| ESP32-A2DP | Phil Schatzmann |
| audio-tools | Phil Schatzmann |
| libhelix | Phil Schatzmann |
| ArduinoJson | Benoit Blanchon (6.x or 7.x) |

Select **ESP32 Dev Module** and the partition scheme **Huge APP (3 MB No
OTA/1 MB SPIFFS)**; the TLS + decoder build does not fit the default 1.2 MB app
partition. The first boot takes about 15 seconds while A2DP starts.

**PSRAM is strongly recommended.** Wi-Fi, Bluetooth Classic and two HTTPS
sessions (audio stream + status/commands) do not fit comfortably in the internal
RAM of a plain ESP32-WROOM. Use an ESP32-WROVER (4 MB PSRAM) and set
**Tools → PSRAM → Enabled**. The sketch prints `[boot] PSRAM: ...` at startup;
`0 bytes` means the board has no PSRAM or the option is disabled, in which case
playback may fail while status still works. The firmware puts the TLS record
buffers and the PCM ring buffer in PSRAM when it is available and falls back to
internal RAM otherwise.

### 3. Pair and play

1. Open the site, log in, and open the **ESP32** tab.
2. Enter the device code. The server stores a signed marker in your session;
   changing `DEVICE_KEY` invalidates every paired browser.
3. Put the buds in pairing mode (hold the case button until the LED blinks),
   tap **Scan**, then **Connect**.
4. Search for a song and tap play. Transport buttons, volume and disconnect
   are on the same page.

The board polls the server every ~2 s for commands and posts status every 5 s,
so it works from any browser while the board has power and Wi-Fi. Render's free
instance stays awake while the board polls; without the board it sleeps after
inactivity as usual.

If the page says the server has no `DEVICE_KEY`, set it in the Render dashboard
(or `.env` locally) and redeploy/restart. If pairing fails, the sketch and the
server have different codes. Browser-facing ESP32 endpoints return
`403 pair_required` until the session is paired; ESP32-facing endpoints use the
`X-Device-Key` header.
