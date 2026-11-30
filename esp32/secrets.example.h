#pragma once

// Copy this file to secrets.h (same folder, gitignored) and fill in your
// real values before flashing the ESP32.

// 2.4 GHz Wi-Fi network (the classic ESP32 cannot join 5 GHz networks).
#define SYNAPSE_WIFI_SSID       "YOUR_WIFI_NAME"
#define SYNAPSE_WIFI_PASSWORD   "YOUR_WIFI_PASSWORD"

// No trailing slash. Use https:// for Render.
#define SYNAPSE_SERVER_URL      "https://synapsemusic.onrender.com"

// Must match DEVICE_KEY in the Render dashboard (and in .env locally).
// Generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"
#define SYNAPSE_DEVICE_KEY      "PASTE_YOUR_DEVICE_CODE_HERE"

// Name the earbuds/phone sees while pairing with the ESP32.
#define SYNAPSE_BT_LOCAL_NAME   "Synapse Music"
