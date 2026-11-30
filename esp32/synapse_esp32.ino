/*
 * ============================================================================
 *  Synapse Music — ESP32 (classic) Bluetooth A2DP player
 * ============================================================================
 *  Board:      ESP32 Dev Module (classic ESP32 only, NOT S3/C3/C6)
 *  Partition:  Huge APP (3 MB No OTA/1 MB SPIFFS)
 *  Libraries:  ESP32-A2DP (newest version), DevLab_AudioTools,
 *              DevLab_LibHelix, ArduinoJson
 * ============================================================================
 */

// ----------------------------- USER SETTINGS --------------------------------
// Wi-Fi password + device code live in esp32/secrets.h, which is gitignored.
// Copy esp32/secrets.example.h to esp32/secrets.h and fill it in before
// flashing. Never commit the real values.
#include "secrets.h"

static const char* WIFI_SSID     = SYNAPSE_WIFI_SSID;
static const char* WIFI_PASSWORD = SYNAPSE_WIFI_PASSWORD;
static const char* SERVER_URL    = SYNAPSE_SERVER_URL;
static const char* DEVICE_KEY    = SYNAPSE_DEVICE_KEY;
static const char* BT_LOCAL_NAME = SYNAPSE_BT_LOCAL_NAME;

// Onboard blue LED (GPIO 2 on most ESP32 DevKit boards)
#define LED_PIN 2
// ----------------------------------------------------------------------------

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <esp_gap_bt_api.h>
#include <esp_bt.h>
#include <esp32-hal-bt.h>
#include <esp_heap_caps.h>
#include <BluetoothA2DPSource.h>

#if __has_include(<mbedtls/platform.h>)
#include <mbedtls/platform.h>
#define SYNAPSE_HAS_MBEDTLS_PLATFORM 1
#endif

#include "DevLab_AudioTools.h"   // exists only in DevLab_AudioTools\src
#include "AudioTools.h"
#include "MP3DecoderHelix.h"     // exists only in DevLab_LibHelix\src
#include "AudioTools/AudioCodecs/CodecMP3Helix.h"
#include "AudioTools/Communication/HTTP/URLStream.h"
#include "AudioTools/Concurrency/RTOS/BufferRTOS.h"

using namespace audio_tools;

// ------------------------------ TUNABLES ------------------------------------
// 8 KB is about 46 ms of 44.1 kHz stereo PCM: enough to smooth network
// jitter on a board without PSRAM. PSRAM boards get a deeper buffer below
// without spending any of the scarce internal heap.
static const size_t PCM_BUFFER_BYTES = 8 * 1024;
static const size_t PCM_BUFFER_BYTES_PSRAM = 32 * 1024;   // ~185 ms
static const uint32_t STATUS_EVERY_MS = 5000;    // must stay below the server's 30 s online window
static const uint32_t SCAN_WINDOW_MS  = 12000;
static const uint32_t SCAN_POST_MS    = 2000;
static const uint32_t CONNECT_TIMEOUT_MS = 20000;
static const int MAX_SCAN_DEVICES = 24;

// --------------------------- SHARED STATE -----------------------------------
static volatile bool g_btConnected   = false;
static volatile bool g_connecting    = false;
static volatile bool g_playing       = false;
static volatile bool g_paused        = false;
static volatile bool g_abort         = false;
static volatile bool g_decodeActive  = false;
static volatile bool g_decodeDone    = false;
static volatile bool g_decodeFailed  = false;
static volatile bool g_statusDue     = false;
static volatile bool g_stopRequested = false;
static volatile bool g_scanRunning   = false;
static volatile bool g_scanDirty     = false;

static uint32_t g_decodeDoneMs = 0;
static uint32_t g_connectStartMs = 0;
static uint32_t g_scanStartMs = 0;
static uint32_t g_scanPostMs = 0;

static char g_peerName[80] = "";
static char g_peerAddr[20] = "";
static char g_title[200]   = "";
static char g_artist[200]  = "";
static char g_error[180]   = "";
static esp_bd_addr_t g_peerBda = {0, 0, 0, 0, 0, 0};
static uint8_t g_volume = 100;

struct ScanDevice {
  char name[64];
  char addr[18];
};
static ScanDevice g_scanDevs[MAX_SCAN_DEVICES];
static int g_scanCount = 0;
static portMUX_TYPE g_scanMux = portMUX_INITIALIZER_UNLOCKED;

// Audio pipeline (allocated lazily on the first play command).
static BufferRTOS<uint8_t>* g_pcm = nullptr;
static URLStream* g_url = nullptr;
static MP3DecoderHelix* g_mp3 = nullptr;
static EncodedAudioStream* g_decoder = nullptr;
static StreamCopy* g_copier = nullptr;

struct PlayRequest {
  bool pending;
  char url[420];
  char title[200];
  char artist[200];
};
static PlayRequest g_request = {false, "", "", ""};
static SemaphoreHandle_t g_reqMux = nullptr;

// --------------------------- JSON COMPAT ------------------------------------
#if ARDUINOJSON_VERSION_MAJOR >= 7
#define SYNAPSE_JSON_DOC(name, capacity) JsonDocument name
#else
#define SYNAPSE_JSON_DOC(name, capacity) DynamicJsonDocument name(capacity)
#endif

// ============================================================================
//  A2DP source with controlled discovery
// ============================================================================
class SynapseA2DP : public BluetoothA2DPSource {
 public:
  void scanStart() {
    is_end = false;
    if (!is_discovery_active()) {
      esp_bt_gap_start_discovery(ESP_BT_INQ_MODE_GENERAL_INQUIRY, 10, 0);
    }
  }

  void scanStop() {
    is_end = true;
    esp_bt_gap_cancel_discovery();
    discovery_active = false;
  }

  bool connectPeer(esp_bd_addr_t peer) {
    scanStop();
    s_a2d_state = APP_AV_STATE_CONNECTING;
    return connect_to(peer);
  }

  void disconnectPeer(esp_bd_addr_t peer) {
    scanStop();
    s_a2d_state = APP_AV_STATE_DISCONNECTING;
    esp_a2d_source_disconnect(peer);
  }
};

static SynapseA2DP bt;

// ============================================================================
//  Memory helpers
// ============================================================================
// Prefer PSRAM for large, CPU-only buffers. That keeps the scarce internal
// heap free for Wi-Fi, Bluedroid, and the two TLS sessions (control + audio).
// On a plain WROOM board psramSize() is 0 and every helper falls back to the
// normal internal allocator.
static size_t psramSize() {
  size_t size = ESP.getPsramSize();
  return size;
}

static void logHeap(const char* tag) {
  Serial.printf("[heap] %-22s free=%6u largest=%6u internal=%6u psram=%6u\n",
                tag,
                (unsigned)ESP.getFreeHeap(),
                (unsigned)heap_caps_get_largest_free_block(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL),
                (unsigned)heap_caps_get_free_size(MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL),
                (unsigned)ESP.getFreePsram());
}

#ifdef SYNAPSE_HAS_MBEDTLS_PLATFORM
// mbedTLS uses these for the 16 KB + 16 KB record buffers of every TLS
// session. Putting them in PSRAM saves roughly 32 KB of internal RAM per
// connection, which is the difference between one and two HTTPS sessions.
static void* tlsPsramCalloc(size_t count, size_t size) {
  size_t bytes = count * size;
  if (size != 0 && bytes / size != count) return nullptr;   // overflow
  void* p = heap_caps_calloc(1, bytes,
                             MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
  if (!p) {
    p = heap_caps_calloc(1, bytes,
                         MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
  }
  return p;
}

static void tlsPsramFree(void* p) {
  heap_caps_free(p);
}
#endif

class PsramFirstAllocator : public audio_tools::Allocator {
 public:
  void* do_allocate(size_t size) override {
    if (size == 0) size = 1;
    void* p = heap_caps_calloc(1, size,
                               MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!p) {
      p = heap_caps_calloc(1, size,
                           MALLOC_CAP_8BIT | MALLOC_CAP_INTERNAL);
    }
    return p;
  }

  void free(void* p) override {
    if (p) heap_caps_free(p);
  }
};

static PsramFirstAllocator g_psramAllocator;

static void blinkOnce() {
  digitalWrite(LED_PIN, HIGH);
  delay(400);
  digitalWrite(LED_PIN, LOW);
}

static void copyStr(char* dst, size_t dstSize, const char* src) {
  if (!dst || dstSize == 0) return;
  if (!src) src = "";
  strncpy(dst, src, dstSize - 1);
  dst[dstSize - 1] = '\0';
}

static String jsonEsc(const char* s) {
  String out;
  if (!s) return out;
  out.reserve(strlen(s) + 8);
  for (const unsigned char* p = (const unsigned char*)s; *p; ++p) {
    switch (*p) {
      case '"':  out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\n': out += "\\n";  break;
      case '\r': break;
      case '\t': out += "\\t";  break;
      default:
        if (*p < 0x20) {
          char buf[8];
          snprintf(buf, sizeof(buf), "\\u%04X", (unsigned)*p);
          out += buf;
        } else {
          out += (char)*p;
        }
    }
  }
  return out;
}

static String apiUrl(const char* path) {
  String base = SERVER_URL;
  while (base.length() && base.endsWith("/")) base.remove(base.length() - 1);
  return base + path;
}

static void setError(const char* msg) {
  copyStr(g_error, sizeof(g_error), msg);
  g_statusDue = true;
}

static void clearError() {
  g_error[0] = '\0';
}

static String statusMessage() {
  if (g_error[0]) return String(g_error);
  if (g_scanRunning) return String("Scanning for Bluetooth devices...");
  if (g_connecting) return String("Connecting to ") + (g_peerName[0] ? g_peerName : "the earbuds") + "...";
  if (!g_btConnected) return String("Waiting for a Bluetooth connection");
  if (g_playing) {
    if (g_paused) return String("Paused");
    if (g_decodeDone) return String("Finishing track...");
    return String("Streaming audio");
  }
  return String("Connected - pick a song");
}

static const char* currentState() {
  if (g_error[0]) return "error";
  if (g_scanRunning) return "scanning";
  if (g_connecting) return "connecting";
  if (!g_btConnected) return "idle";
  if (g_playing) return g_paused ? "paused" : "playing";
  return "connected";
}

// ============================================================================
//  HTTP client (small JSON API)
// ============================================================================
static WiFiClientSecure g_tlsClient;
static WiFiClient g_plainClient;

static int httpCall(const char* method, const String& path,
                    const String& body, String& out) {
  HTTPClient http;
  String url = apiUrl(path.c_str());
  bool secure = url.startsWith("https://");

  // Always start from a clean socket. Reusing a half-closed TLS session after
  // a Render cold start is the usual reason status posts silently stop.
  if (secure) {
    g_tlsClient.stop();
    g_tlsClient.setInsecure();
  } else {
    g_plainClient.stop();
  }
  WiFiClient& client = secure ? (WiFiClient&)g_tlsClient : g_plainClient;

  http.setConnectTimeout(10000);
  http.setTimeout(15000);
  if (!http.begin(client, url)) {
    return -1000;
  }
  // One request per connection: the shared TLS client must not keep a stale
  // keep-alive session around between the status and command calls.
  http.setReuse(false);
  http.setUserAgent("SynapseESP32/1.0");
  http.addHeader("X-Device-Key", DEVICE_KEY);
  http.addHeader("Accept", "application/json");

  int code;
  if (strcmp(method, "POST") == 0) {
    http.addHeader("Content-Type", "application/json");
    code = http.POST(body);
  } else {
    code = http.GET();
  }
  if (code > 0) out = http.getString();
  http.end();
  return code;
}

static bool postJson(const String& path, const String& body, const char* what) {
  String reply;
  int code = httpCall("POST", path, body, reply);
  Serial.printf("[api] POST %s -> HTTP %d (%s)\n", path.c_str(), code, reply.c_str());
  if (code < 200 || code >= 300) {
    if (code == 403) {
      Serial.printf("[api] %s rejected: device code does not match DEVICE_KEY\n", what);
    } else {
      Serial.printf("[api] %s failed: HTTP %d %s\n", what, code, reply.c_str());
    }
    return false;
  }
  return true;
}

// ============================================================================
//  Bluetooth callbacks (run in the Bluetooth task)
// ============================================================================
static void formatBda(const esp_bd_addr_t bda, char* out, size_t outSize) {
  snprintf(out, outSize, "%02X:%02X:%02X:%02X:%02X:%02X",
           bda[0], bda[1], bda[2], bda[3], bda[4], bda[5]);
}

static bool onBtDevice(const char* name, esp_bd_addr_t address, int rssi) {
  (void)rssi;
  if (!g_scanRunning) return false;

  char addr[18];
  formatBda(address, addr, sizeof(addr));

  portENTER_CRITICAL(&g_scanMux);
  bool known = false;
  for (int i = 0; i < g_scanCount; i++) {
    if (strcmp(g_scanDevs[i].addr, addr) == 0) { known = true; break; }
  }
  if (!known && g_scanCount < MAX_SCAN_DEVICES) {
    copyStr(g_scanDevs[g_scanCount].addr, sizeof(g_scanDevs[0].addr), addr);
    copyStr(g_scanDevs[g_scanCount].name, sizeof(g_scanDevs[0].name),
            (name && name[0]) ? name : "Unknown device");
    g_scanCount++;
    g_scanDirty = true;
  }
  portEXIT_CRITICAL(&g_scanMux);

  return false;  // we connect explicitly to the address the user picks
}

static void onBtConnectionState(esp_a2d_connection_state_t state, void*) {
  if (state == ESP_A2D_CONNECTION_STATE_CONNECTED) {
    g_btConnected = true;
    g_connecting = false;
    g_statusDue = true;
  } else if (state == ESP_A2D_CONNECTION_STATE_DISCONNECTED) {
    if (g_btConnected || g_playing) g_stopRequested = true;
    g_btConnected = false;
    g_connecting = false;
    g_statusDue = true;
  }
}

// Called by the A2DP encoder for every block of PCM it needs.
static int32_t onA2dpData(uint8_t* data, int32_t len) {
  size_t filled = 0;
  if (data && len > 0) {
    if (g_pcm && g_playing && !g_paused) {
      int got = g_pcm->readArray(data, len);   // waits <= 5 ms
      if (got > 0) filled = (size_t)got;
    }
    if (filled < (size_t)len) {
      memset(data + filled, 0, (size_t)len - filled);
    }
  }
  return len;
}

// ============================================================================
//  Audio pipeline
// ============================================================================
class PcmSink : public Print {
 public:
  explicit PcmSink(BufferRTOS<uint8_t>& buffer) : buf(buffer) {}

  size_t write(uint8_t b) override { return write(&b, 1); }

  size_t write(const uint8_t* data, size_t len) override {
    size_t done = 0;
    while (done < len) {
      if (!g_playing || g_abort) break;
      int space = buf.availableForWrite();
      if (space <= 0) { delay(4); continue; }
      size_t chunk = len - done;
      if (chunk > (size_t)space) chunk = (size_t)space;
      if (chunk > 2048) chunk = 2048;
      int wrote = buf.writeArray(data + done, chunk);
      if (wrote <= 0) {
        delay(4);
        continue;
      }
      done += (size_t)wrote;
    }
    return len;
  }

  int availableForWrite() override { return buf.availableForWrite(); }

 private:
  BufferRTOS<uint8_t>& buf;
};

static PcmSink* g_sink = nullptr;

static void freeAudioPipeline() {
  delete g_copier;
  g_copier = nullptr;
  delete g_decoder;
  g_decoder = nullptr;
  delete g_mp3;
  g_mp3 = nullptr;
  delete g_url;
  g_url = nullptr;
  delete g_sink;
  g_sink = nullptr;
  delete g_pcm;
  g_pcm = nullptr;
}

static bool allocAudioPipeline() {
  if (g_pcm) return true;

  // Allocated on the first play command, not at boot. The website can show
  // the board online even before the user picks a song, and the ring buffer
  // is only charged against the heap while it is actually useful.
  size_t pcmBytes = psramSize() ? PCM_BUFFER_BYTES_PSRAM : PCM_BUFFER_BYTES;
  g_pcm = new BufferRTOS<uint8_t>(pcmBytes, 1,
                                  pdMS_TO_TICKS(100),   // writer wait
                                  pdMS_TO_TICKS(5),     // reader wait
                                  g_psramAllocator);
  if (!g_pcm || !*g_pcm) {
    Serial.println("[audio] could not allocate the PCM buffer");
    freeAudioPipeline();
    return false;
  }

  g_sink = new PcmSink(*g_pcm);
  g_mp3 = new MP3DecoderHelix();
  g_decoder = new EncodedAudioStream(g_sink, g_mp3);
  // The URL stream only needs a small byte buffer; MP3 frames are copied
  // through the decoder directly. Keeping this at 512 bytes saves heap.
  g_url = new URLStream(512);
  if (!g_sink || !g_mp3 || !g_decoder || !g_url) {
    Serial.println("[audio] out of memory");
    freeAudioPipeline();
    return false;
  }
  g_url->setTimeout(45000);
  g_copier = new StreamCopy(*g_decoder, *g_url);
  if (!g_copier) {
    Serial.println("[audio] out of memory");
    freeAudioPipeline();
    return false;
  }
  g_copier->setCheckAvailableForWrite(false);
  g_copier->setCheckAvailable(false);
  g_copier->setDelayOnNoData(5);
  g_copier->setMinCopySize(4);
  Serial.printf("[audio] PCM buffer: %u bytes (%s), free heap: %u\n",
                (unsigned)pcmBytes,
                psramSize() ? "PSRAM preferred" : "internal",
                (unsigned)ESP.getFreeHeap());
  logHeap("audio pipeline");
  return true;
}

// Runs on core 1. Pulls MP3 from the URL, decodes it, and blocks on the PCM
// ring buffer when it is full (natural network backpressure).
static void decodeTask(void*) {
  for (;;) {
    if (!g_request.pending) {
      vTaskDelay(pdMS_TO_TICKS(30));
      continue;
    }

    PlayRequest req;
    xSemaphoreTake(g_reqMux, portMAX_DELAY);
    req = g_request;
    g_request.pending = false;
    xSemaphoreGive(g_reqMux);

    g_abort = false;
    g_decodeActive = true;
    g_decodeDone = false;
    g_decodeDoneMs = 0;
    g_decodeFailed = false;

    bool naturalEnd = false;
    bool hadData = false;
    bool decoderStarted = false;
    uint32_t lastDataMs = millis();

    Serial.printf("[audio] opening stream for: %s\n", req.title);
    bool opened = g_url->begin(req.url, "audio/mpeg");
    if (!opened) {
      if (!g_abort) g_decodeFailed = true;
      Serial.printf("[audio] HTTP stream open failed (abort=%d)\n", (int)g_abort);
    } else if (!(decoderStarted = g_decoder->begin())) {
      if (!g_abort) g_decodeFailed = true;
      Serial.println("[audio] MP3 decoder start failed");
    } else {
      while (!g_abort && g_playing) {
        size_t n = g_copier->copy();
        if (n > 0) {
          hadData = true;
          lastDataMs = millis();
          continue;
        }

        int contentLen = g_url->contentLength();
        if (contentLen > 0 && g_url->totalRead() >= (size_t)contentLen) {
          naturalEnd = true;
          break;
        }
        if (!g_url->httpRequest().connected()) {
          naturalEnd = hadData;
          break;
        }
        uint32_t silence = millis() - lastDataMs;
        if (hadData && silence > 6000) {
          naturalEnd = true;
          break;
        }
        if (!hadData && silence > 75000) {
          g_decodeFailed = true;
          break;
        }
        delay(5);
      }
    }

    if (decoderStarted) g_decoder->end();
    g_url->end();

    if (g_abort) {
      Serial.println("[audio] decode cancelled");
    } else if (g_decodeFailed) {
      Serial.println("[audio] decode failed");
      g_statusDue = true;
    } else if (naturalEnd) {
      g_decodeDoneMs = millis();
      g_decodeDone = true;
      Serial.println("[audio] stream finished");
    } else if (!g_playing) {
      // stopped from the website
    } else {
      g_decodeFailed = true;
      g_statusDue = true;
    }

    g_decodeActive = false;
  }
}

// ============================================================================
//  Commands
// ============================================================================
static void stopScan(bool postDone);

static bool parseBda(const char* text, esp_bd_addr_t out) {
  unsigned int v[6];
  if (!text || sscanf(text, "%x:%x:%x:%x:%x:%x",
                      &v[0], &v[1], &v[2], &v[3], &v[4], &v[5]) != 6) {
    return false;
  }
  for (int i = 0; i < 6; i++) {
    if (v[i] > 0xFF) return false;
    out[i] = (uint8_t)v[i];
  }
  return true;
}

static void sendStatus(bool trackEnded) {
  const char* state = trackEnded ? (g_btConnected ? "connected" : "idle")
                                 : currentState();
  String msg = trackEnded ? String("track ended") : statusMessage();
  String payload = String("{\"state\":\"") + state +
                   "\",\"connected_to\":\"" + jsonEsc(g_peerName) +
                   "\",\"message\":\"" + jsonEsc(msg.c_str()) +
                   "\",\"title\":\"" + jsonEsc(g_title) + "\"}";
  postJson("/api/device/status", payload, "status");
}

static void stopPlayback() {
  g_playing = false;
  g_paused = false;
  g_abort = true;
  g_decodeDone = false;
  g_decodeDoneMs = 0;
  g_title[0] = '\0';
  g_artist[0] = '\0';

  uint32_t until = millis() + 250;
  while (g_decodeActive && millis() < until) delay(10);
  delay(10);
  if (g_pcm) g_pcm->reset();
  g_statusDue = true;
}

static void startPlayback(const char* url, const char* title, const char* artist) {
  if (!url || !url[0]) {
    setError("The server sent an empty stream URL.");
    return;
  }
  if (!g_btConnected) {
    setError("Connect the earbuds before playing a song.");
    return;
  }
  if (!allocAudioPipeline()) {
    setError("Not enough memory to start the audio stream.");
    return;
  }

  g_playing = false;
  g_paused = false;
  g_abort = true;
  g_decodeDone = false;
  g_decodeDoneMs = 0;
  uint32_t until = millis() + 250;
  while (g_decodeActive && millis() < until) delay(10);
  delay(10);
  if (g_pcm) g_pcm->reset();

  copyStr(g_title, sizeof(g_title), title);
  copyStr(g_artist, sizeof(g_artist), artist ? artist : "");
  clearError();

  xSemaphoreTake(g_reqMux, portMAX_DELAY);
  copyStr(g_request.url, sizeof(g_request.url), url);
  copyStr(g_request.title, sizeof(g_request.title), title ? title : "");
  copyStr(g_request.artist, sizeof(g_request.artist), artist ? artist : "");
  g_request.pending = true;
  xSemaphoreGive(g_reqMux);

  g_playing = true;
  g_statusDue = true;
  Serial.printf("[cmd] play: %s\n", g_title);
}

static void pausePlayback() {
  if (g_playing && !g_paused) {
    g_paused = true;
    g_statusDue = true;
    Serial.println("[cmd] pause");
  }
}

static void resumePlayback() {
  if (g_playing && g_paused) {
    g_paused = false;
    g_statusDue = true;
    Serial.println("[cmd] resume");
  } else if (g_decodeDone) {
    g_statusDue = true;
  }
}

static void setBtVolume(int value) {
  if (value < 0) value = 0;
  if (value > 100) value = 100;
  g_volume = (uint8_t)value;
  uint8_t v127 = (uint8_t)((value * 127 + 50) / 100);
  bt.set_volume(v127);
  Serial.printf("[cmd] volume: %d%% (%u/127)\n", value, (unsigned)v127);
  g_statusDue = true;
}

static void handleConnect(const char* name, const char* address) {
  stopScan(true);
  stopPlayback();
  clearError();

  esp_bd_addr_t bda;
  if (!parseBda(address, bda)) {
    setError("Invalid Bluetooth address from the website.");
    return;
  }

  if (g_btConnected && strcasecmp(g_peerAddr, address) == 0) {
    if (name && name[0]) copyStr(g_peerName, sizeof(g_peerName), name);
    g_statusDue = true;
    return;
  }

  if (g_btConnected || g_connecting) {
    bt.disconnectPeer(g_peerBda);
    uint32_t until = millis() + 2500;
    while ((g_btConnected || g_connecting) && millis() < until) delay(50);
    g_btConnected = false;
    g_connecting = false;
    g_stopRequested = false;
  }

  memcpy(g_peerBda, bda, sizeof(esp_bd_addr_t));
  copyStr(g_peerAddr, sizeof(g_peerAddr), address);
  copyStr(g_peerName, sizeof(g_peerName),
          (name && name[0]) ? name : "Bluetooth device");

  bt.set_auto_reconnect(false);
  g_connecting = true;
  g_connectStartMs = millis();
  g_statusDue = true;
  Serial.printf("[bt] connecting to %s (%s)\n", g_peerName, g_peerAddr);
  if (!bt.connectPeer(bda)) {
    g_connecting = false;
    setError("Could not start the Bluetooth connection.");
  }
}

static void handleDisconnect() {
  stopScan(true);
  stopPlayback();
  clearError();
  g_stopRequested = false;
  g_btConnected = false;
  g_connecting = false;
  g_peerName[0] = '\0';
  g_peerAddr[0] = '\0';
  bt.set_auto_reconnect(false);
  bt.disconnectPeer(g_peerBda);
  g_statusDue = true;
  Serial.println("[bt] disconnected by request");
}

static void startScan() {
  if (g_playing) {
    setError("Pause playback before scanning for Bluetooth devices.");
    stopScan(true);
    return;
  }
  clearError();
  portENTER_CRITICAL(&g_scanMux);
  g_scanCount = 0;
  g_scanDirty = false;
  portEXIT_CRITICAL(&g_scanMux);
  g_scanRunning = true;
  g_scanStartMs = millis();
  g_scanPostMs = millis();
  g_statusDue = true;
  Serial.println("[bt] scan started");
  bt.scanStart();
}

static void buildScanPayload(String& payload, bool done) {
  ScanDevice copy[MAX_SCAN_DEVICES];
  int count = 0;
  portENTER_CRITICAL(&g_scanMux);
  count = g_scanCount;
  if (count > MAX_SCAN_DEVICES) count = MAX_SCAN_DEVICES;
  memcpy(copy, g_scanDevs, sizeof(ScanDevice) * count);
  g_scanDirty = false;
  portEXIT_CRITICAL(&g_scanMux);

  payload = "{\"done\":";
  payload += done ? "true" : "false";
  payload += ",\"devices\":[";
  for (int i = 0; i < count; i++) {
    if (i) payload += ',';
    payload += "{\"name\":\"";
    payload += jsonEsc(copy[i].name);
    payload += "\",\"address\":\"";
    payload += jsonEsc(copy[i].addr);
    payload += "\"}";
  }
  payload += "]}";
}

static void stopScan(bool postDone) {
  if (!g_scanRunning) return;
  g_scanRunning = false;
  bt.scanStop();
  if (postDone) {
    String payload;
    buildScanPayload(payload, true);
    postJson("/api/device/scan-results", payload, "scan results");
  }
  g_statusDue = true;
  Serial.println("[bt] scan stopped");
}

static void handleCommand(JsonVariantConst doc) {
  const char* cmd = doc["cmd"] | "";
  if (!cmd || !cmd[0] || strcmp(cmd, "none") == 0) return;

  if (strcmp(cmd, "play") == 0) {
    startPlayback(doc["url"] | "", doc["title"] | "", doc["artist"] | "");
  } else if (strcmp(cmd, "pause") == 0) {
    pausePlayback();
  } else if (strcmp(cmd, "resume") == 0) {
    resumePlayback();
  } else if (strcmp(cmd, "stop") == 0) {
    Serial.println("[cmd] stop");
    stopPlayback();
  } else if (strcmp(cmd, "scan") == 0) {
    startScan();
  } else if (strcmp(cmd, "connect") == 0) {
    handleConnect(doc["name"] | "", doc["address"] | "");
  } else if (strcmp(cmd, "disconnect") == 0) {
    handleDisconnect();
  } else if (strcmp(cmd, "volume") == 0) {
    setBtVolume(doc["value"] | 100);
  } else {
    Serial.printf("[cmd] ignoring unknown command: %s\n", cmd);
  }
}

static void pollCommand() {
  String reply;
  int code = httpCall("GET", "/api/device/command", "", reply);
  if (code != 200) {
    if (code == 403) {
      Serial.println("[api] command poll rejected: device code mismatch");
    }
    return;
  }
  SYNAPSE_JSON_DOC(doc, 4096);
  DeserializationError err = deserializeJson(doc, reply);
  if (err) {
    Serial.printf("[api] bad command JSON: %s\n", err.c_str());
    return;
  }
  handleCommand(doc.as<JsonVariantConst>());
}

// ============================================================================
//  Wi-Fi
// ============================================================================
static uint32_t g_wifiFailCount = 0;

static const char* wifiStatusName(wl_status_t status) {
  switch (status) {
    case WL_IDLE_STATUS:     return "idle";
    case WL_NO_SSID_AVAIL:   return "network not found (2.4 GHz / SSID?)";
    case WL_SCAN_COMPLETED:  return "scan completed";
    case WL_CONNECTED:       return "connected";
    case WL_CONNECT_FAILED:  return "connection failed (wrong password?)";
    case WL_CONNECTION_LOST: return "connection lost";
    case WL_DISCONNECTED:    return "disconnected";
    default:                 return "unknown";
  }
}

// Only runs after a failed attempt, so it cannot slow down a normal boot.
// The classic ESP32 can only see 2.4 GHz networks; 5 GHz access points are
// invisible, which is the usual reason an SSID is missing from this list.
static void wifiScanDiagnostics() {
  Serial.println("[wifi] scanning for visible 2.4 GHz networks...");
  int count = WiFi.scanNetworks(false, true);   // sync, include hidden SSIDs
  if (count <= 0) {
    Serial.printf("[wifi] scan found no networks (%d)\n", count);
    return;
  }
  bool found = false;
  for (int i = 0; i < count; i++) {
    String ssid = WiFi.SSID(i);
    if (ssid == WIFI_SSID) found = true;
    Serial.printf("[wifi]  %-32s RSSI %4d dBm  ch %2d  %s\n",
                  ssid.length() ? ssid.c_str() : "(hidden)",
                  (int)WiFi.RSSI(i), (int)WiFi.channel(i),
                  WiFi.encryptionType(i) == WIFI_AUTH_OPEN ? "open" : "secured");
  }
  WiFi.scanDelete();
  if (!found) {
    Serial.printf("[wifi] \"%s\" is NOT visible. Check the SSID spelling and make sure "
                  "the router has a 2.4 GHz network enabled.\n", WIFI_SSID);
  }
}

static bool ensureWiFi(uint32_t timeoutMs) {
  if (WiFi.status() == WL_CONNECTED) return true;

  Serial.printf("[wifi] connecting to \"%s\"", WIFI_SSID);
  WiFi.persistent(false);        // do not write credentials to NVS on every boot
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.disconnect(true);         // drop any half-open/stale association
  delay(200);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

  uint32_t start = millis();
  wl_status_t last = WiFi.status();
  while (millis() - start < timeoutMs) {
    wl_status_t status = WiFi.status();
    if (status != last) {
      Serial.printf("\n[wifi] status: %s (%d)\n", wifiStatusName(status), (int)status);
      last = status;
    }
    if (status == WL_CONNECTED) break;
    delay(400);
    Serial.print('.');
  }
  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    g_wifiFailCount = 0;
    Serial.printf("[wifi] connected: %s  RSSI %d dBm  ch %d  BSSID %s\n",
                  WiFi.localIP().toString().c_str(), (int)WiFi.RSSI(),
                  (int)WiFi.channel(), WiFi.BSSIDstr().c_str());
    Serial.printf("[wifi] gateway: %s  dns: %s\n",
                  WiFi.gatewayIP().toString().c_str(),
                  WiFi.dnsIP().toString().c_str());
    WiFi.setAutoReconnect(true);
    digitalWrite(LED_PIN, HIGH);   // Blue LED ON = WiFi Connected
    return true;
  }

  g_wifiFailCount++;
  digitalWrite(LED_PIN, LOW);
  Serial.printf("[wifi] connection failed: %s (%d)\n",
                wifiStatusName(WiFi.status()), (int)WiFi.status());
  if (g_wifiFailCount == 1 || (g_wifiFailCount % 5) == 0) {
    wifiScanDiagnostics();
  }
  return false;
}

// ============================================================================
//  Control task (core 0)
// ============================================================================
static void controlTask(void*) {
  uint32_t lastPoll = 0;
  uint32_t lastStatus = 0;
  bool wifiWasUp = false;

  for (;;) {
    uint32_t now = millis();
    bool wifiUp = (WiFi.status() == WL_CONNECTED);

    if (!wifiUp) {
      if (wifiWasUp && g_playing) {
        setError("Wi-Fi connection lost.");
      }
      wifiWasUp = false;
      ensureWiFi(20000);
      lastPoll = 0;
      lastStatus = 0;   // force an immediate check-in once Wi-Fi is back
      wifiUp = (WiFi.status() == WL_CONNECTED);
    } else if (!wifiWasUp) {
      // Fresh boot or reconnect: check in right away so the website does not
      // wait for the first 5 s status tick (or a slow command poll).
      wifiWasUp = true;
      lastPoll = 0;
      lastStatus = 0;
      g_statusDue = true;
    }
    now = millis();

    if (g_stopRequested) {
      g_stopRequested = false;
      stopPlayback();
      g_peerName[0] = '\0';
      g_peerAddr[0] = '\0';
      clearError();
    }

    if (g_connecting && (now - g_connectStartMs > CONNECT_TIMEOUT_MS)) {
      g_connecting = false;
      bt.scanStop();
      setError("Could not connect. Put the earbuds in pairing mode and retry.");
      g_statusDue = true;
      Serial.println("[bt] connect timed out");
    }

    if (g_scanRunning) {
      if (now - g_scanStartMs >= SCAN_WINDOW_MS) {
        stopScan(true);
      } else if (g_scanDirty || now - g_scanPostMs >= SCAN_POST_MS) {
        String payload;
        buildScanPayload(payload, false);
        if (postJson("/api/device/scan-results", payload, "scan results")) {
          g_scanPostMs = now;
        }
      }
    }

    if (g_decodeDone && g_playing && !g_paused && g_btConnected) {
      bool drained = g_pcm && g_pcm->available() == 0;
      if (drained || (millis() - g_decodeDoneMs > 3000)) {
        g_playing = false;
        g_paused = false;
        g_decodeDone = false;
        if (g_pcm) g_pcm->reset();
        sendStatus(true);
        lastStatus = millis();
      }
    }

    if (g_decodeFailed) {
      g_decodeFailed = false;
      if (g_playing) {
        g_playing = false;
        g_paused = false;
        g_abort = true;
        setError("The audio stream stopped unexpectedly.");
      }
    }

    // Status goes BEFORE the command poll. A slow poll (Render cold start,
    // weak Wi-Fi) used to block for up to 12 s and could starve the heartbeat
    // that the website uses to decide whether the board is online.
    if (wifiUp &&
        (g_statusDue || lastStatus == 0 || now - lastStatus >= STATUS_EVERY_MS)) {
      g_statusDue = false;
      lastStatus = now;
      sendStatus(false);
    }

    uint32_t pollEvery = g_playing ? 1200 : 2000;
    if (wifiUp && now - lastPoll >= pollEvery) {
      lastPoll = now;
      pollCommand();
    }

    delay(20);
  }
}

// ============================================================================
//  Arduino entry points
// ============================================================================
void setup() {
  Serial.begin(115200);
  delay(300);
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);

  Serial.println();
  Serial.println("==========================================");
  Serial.println(" Synapse Music ESP32 A2DP player");
  Serial.println("==========================================");

  if (strlen(DEVICE_KEY) < 16) {
    Serial.println("[config] WARNING: set a long DEVICE_KEY in this sketch!");
  }
  if (strncmp(SERVER_URL, "http", 4) != 0) {
    Serial.println("[config] WARNING: SERVER_URL must start with http:// or https://");
  }

  Serial.printf("[boot] PSRAM: %u bytes (free %u)\n",
                (unsigned)psramSize(), (unsigned)ESP.getFreePsram());
  logHeap("boot");

#ifdef SYNAPSE_HAS_MBEDTLS_PLATFORM
  if (psramSize() > 0) {
    if (mbedtls_platform_set_calloc_free(tlsPsramCalloc, tlsPsramFree) == 0) {
      Serial.println("[boot] TLS record buffers will prefer PSRAM");
    } else {
      Serial.println("[boot] could not install the PSRAM TLS allocator");
    }
  }
#endif

  g_reqMux = xSemaphoreCreateMutex();
  if (!g_reqMux) {
    Serial.println("[boot] could not create the request mutex - rebooting");
    delay(2000);
    ESP.restart();
  }

  ensureWiFi(25000);
  logHeap("wifi ready");

  // The audio pipeline is allocated on the first play command, not here, so
  // the board can check in with the website before spending memory on PCM.

  bt.set_local_name(BT_LOCAL_NAME);
  bt.set_ssp_enabled(true);
  bt.set_auto_reconnect(false);
  // The Arduino core's btStart() enables dual-mode BT (BTDM), which keeps the
  // whole BLE controller + host resident even though this sketch only uses
  // Classic A2DP. Release BLE first and start a Classic-only controller.
  // This is the single biggest RAM saving on a plain ESP32.
  bt.set_reset_ble(false);
  Serial.println("[bt] releasing BLE memory and starting Classic-only controller...");
  esp_err_t bleReleased = esp_bt_mem_release(ESP_BT_MODE_BLE);
  Serial.printf("[bt] BLE memory release: %s\n", esp_err_to_name(bleReleased));
  if (!btStartMode(BT_MODE_CLASSIC_BT)) {
    Serial.println("[bt] WARNING: Classic-only controller start failed");
  }
  logHeap("classic bt controller");

  bt.set_ssid_callback(onBtDevice);
  bt.set_on_connection_state_changed(onBtConnectionState);
  bt.set_data_callback(onA2dpData);
  bt.set_volume((100 * 127 + 50) / 100);

  Serial.printf("[bt] starting A2DP source (heap before: %u)...\n", (unsigned)ESP.getFreeHeap());
  bt.start();

  // The library starts its own discovery ~10 s after start(). Wait for it,
  // cancel it, and keep the radio quiet until the website asks for a scan.
  uint32_t btWait = millis();
  while (!bt.is_discovery_active() && millis() - btWait < 15000) {
    delay(250);
  }
  delay(300);
  bt.scanStop();
  Serial.println("[bt] ready");
  logHeap("a2dp ready");

  Serial.printf("[tasks] creating tasks (heap before: %u)...\n", (unsigned)ESP.getFreeHeap());
  // HTTPClient + mbedTLS need far more than 3 KB of stack. The old 3072-byte
  // control task overflowed during the first HTTPS check-in and reset the
  // board (Wi-Fi reconnects, but the website stays "offline" forever).
  BaseType_t decodeOk = xTaskCreatePinnedToCore(
      decodeTask, "synapse-decode", 12288, nullptr, 2, nullptr, 1);
  BaseType_t controlOk = xTaskCreatePinnedToCore(
      controlTask, "synapse-control", 12288, nullptr, 1, nullptr, 0);
  if (decodeOk != pdPASS) {
    Serial.println("[tasks] WARNING: decode task could not be created");
  }
  if (controlOk != pdPASS) {
    Serial.println("[tasks] control task could not be created - rebooting in 5 s");
    delay(5000);
    ESP.restart();
  }

  Serial.printf("[boot] free heap after init: %u bytes\n", (unsigned)ESP.getFreeHeap());
}

void loop() {
  delay(1000);
}
