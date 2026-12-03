#ifdef HP_OTA_MINOR
#include "controller_ota.h"
#include <Arduino.h>
#include <algorithm>
#include <ArduinoJson.h>
#include <WiFi.h>
#include <Preferences.h>
#include <esp_http_client.h>
#include <esp_ota_ops.h>
#include <mbedtls/md.h>
#include <time.h>
#include <atomic>
#if __has_include("secrets.h")
#include "secrets.h"
#endif
#ifndef HP_OTA_TOKEN
#define HP_OTA_TOKEN ""
#endif
#ifndef HP_OTA_HOST
#define HP_OTA_HOST "app.coreiot.io"
#endif
#if CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
// Arduino 2.x shadows the IDF header with a WiFiClientSecure-specific copy.
// Use the ESP-IDF bundle linked into libmbedtls by this platform.
extern "C" esp_err_t esp_crt_bundle_attach(void* conf);
#endif

// Board tag baked into the package title and the identity marker, so a package
// built for one board can never be accepted by another (an ESP32 classic image
// does not boot on an ESP32-S3 and vice versa).
#ifndef HP_OTA_BOARD
#define HP_OTA_BOARD esp32dev
#endif
#define HP_OTA_BOARD_STR HP_OTA_STR(HP_OTA_BOARD)

namespace ota {
namespace {
constexpr char title[] = "HomePilot-controller-" HP_OTA_BOARD_STR;
// A persistent literal also permits verification of package labels before activation.
constexpr char identity[] = "HomePilot:T14:controller:" HP_OTA_BOARD_STR ":1." HP_OTA_STR(HP_OTA_MINOR) "!";
constexpr size_t blockSize = 2048;
uint8_t block[blockSize + 96];
Preferences pending;
std::atomic<bool> installedByOta{false};

class Request {
 public:
  esp_http_client_handle_t client = nullptr;
  ~Request() { if (client) esp_http_client_cleanup(client); }

  int open(const String& path, const String* body = nullptr) {
    String url = String("https://") + HP_OTA_HOST + "/api/v1/" + HP_OTA_TOKEN + "/" + path;
    esp_http_client_config_t cfg{};
    cfg.url = url.c_str();
    cfg.timeout_ms = 10000;
    cfg.disable_auto_redirect = true;
#ifdef HP_OTA_CA_PEM
    cfg.cert_pem = HP_OTA_CA_PEM;
#elif CONFIG_MBEDTLS_CERTIFICATE_BUNDLE
    cfg.crt_bundle_attach = esp_crt_bundle_attach;
#else
    Serial.println("[ota] configure HP_OTA_CA_PEM");
    return -1;
#endif
    client = esp_http_client_init(&cfg);
    if (!client) return -1;
    if (body) {
      esp_http_client_set_method(client, HTTP_METHOD_POST);
      esp_http_client_set_header(client, "Content-Type", "application/json");
    }
    esp_err_t opened = esp_http_client_open(client, body ? body->length() : 0);
    if (opened != ESP_OK) {
      Serial.printf("[ota] HTTPS connection: %s\n", esp_err_to_name(opened));
      return -1;
    }
    if (body && esp_http_client_write(client, body->c_str(), body->length()) != (int)body->length()) return -1;
    if (esp_http_client_fetch_headers(client) < 0 && !esp_http_client_is_chunked_response(client)) return -1;
    return esp_http_client_get_status_code(client);
  }
};

bool report(const char* state = nullptr, const char* error = nullptr) {
  JsonDocument doc;
  doc["current_fw_title"] = title;
  doc["current_fw_version"] = version;
  if (state) doc["fw_state"] = state;
  if (error) doc["fw_error"] = error;
  String body;
  serializeJson(doc, body);
  Request req;
  int status = req.open("telemetry", &body);
  Serial.printf("[ota] version=%s %s %s telemetry=%d\n", version, state ? state : "", error ? error : "", status);
  return status >= 200 && status < 300;
}

bool metadata(JsonDocument& doc) {
  Request req;
  int status = req.open("attributes?sharedKeys=fw_title,fw_version,fw_size,fw_checksum_algorithm,fw_checksum");
  if (status != 200) {
    Serial.printf("[ota] metadata HTTP %d\n", status);
    return false;
  }
  size_t used = 0;
  while (used < blockSize) {
    int n = esp_http_client_read(req.client, (char*)block + used, blockSize - used);
    if (n < 0) return false;
    if (!n) break;
    used += n;
  }
  return used < blockSize && !deserializeJson(doc, (const char*)block, used);
}

// Releases use canonical 1.N labels. Pin the major version to this compatible layout.
bool newer(const String& release) {
  if (!release.startsWith("1.") || release.length() < 3 || release.length() > 8) return false;
  if (release.length() > 3 && release[2] == '0') return false;
  for (unsigned i = 2; i < release.length(); ++i)
    if (release[i] < '0' || release[i] > '9') return false;
  return release.substring(2).toInt() > HP_OTA_MINOR;
}

const char* install(JsonObjectConst fw, const String& release) {
  const char* hex = fw["fw_checksum"] | "";
  const size_t size = fw["fw_size"] | 0U;
  const auto* slot = esp_ota_get_next_update_partition(nullptr);
  if (!slot || !size || size > slot->size) return "package does not fit OTA partition";
  if (strcmp(fw["fw_checksum_algorithm"] | "", "SHA256") || strlen(hex) != 64)
    return "SHA256 metadata required";
  for (int i = 0; i < 64; ++i) if (!isxdigit((unsigned char)hex[i])) return "invalid SHA256";

  report("DOWNLOADING");
  esp_ota_handle_t handle;
  {
    Request req;
    if (req.open(String("firmware?title=") + title + "&version=" + release) != 200)
      return "firmware GET failed";
    auto length = esp_http_client_get_content_length(req.client);
    if (length > 0 && (uint64_t)length != size) return "HTTP length mismatch";
    if (esp_ota_begin(slot, size, &handle) != ESP_OK) return "cannot open OTA partition";
    mbedtls_md_context_t hash;
    mbedtls_md_init(&hash);
    bool ok = mbedtls_md_setup(&hash, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 0) == 0 &&
              mbedtls_md_starts(&hash) == 0;
    String marker = String("HomePilot:T14:controller:" HP_OTA_BOARD_STR ":") + release + "!";
    bool matched = false;
    size_t received = 0, carry = 0;
    while (ok && received < size) {
      size_t want = std::min(blockSize, size - received);
      int n = esp_http_client_read(req.client, (char*)block + carry, want);
      if (n <= 0) { ok = false; break; }
      ok = mbedtls_md_update(&hash, block + carry, n) == 0 &&
           esp_ota_write(handle, block + carry, n) == ESP_OK;
      received += n;
      size_t available = carry + n;
      const uint8_t* pattern = (const uint8_t*)marker.c_str();
      matched |= std::search(block, block + available, pattern, pattern + marker.length()) != block + available;
      carry = std::min(available, (size_t)marker.length() - 1);
      memmove(block, block + available - carry, carry);
    }
    uint8_t digest[32];
    ok = ok && mbedtls_md_finish(&hash, digest) == 0;
    mbedtls_md_free(&hash);
    if (!ok || !matched) {
      esp_ota_abort(handle);
      return ok ? "wrong embedded board/version" : "download or flash write failed";
    }
    char actual[65];
    for (int i = 0; i < 32; ++i) snprintf(actual + 2*i, 3, "%02x", digest[i]);
    if (strcasecmp(actual, hex)) { esp_ota_abort(handle); return "SHA256 mismatch"; }
  }
  report("DOWNLOADED");
  if (esp_ota_end(handle) != ESP_OK) return "invalid ESP image";
  report("VERIFIED");
  if (!pending.putString("target", release)) return "cannot persist update target";
  if (esp_ota_set_boot_partition(slot) != ESP_OK) {
    pending.remove("target");
    return "boot partition selection failed";
  }
  report("UPDATING");
  ESP.restart();
  return nullptr;
}

void worker(void*) {
  if (!pending.begin("hp-ota", false)) {
    Serial.println("[ota] NVS unavailable");
    vTaskDelete(nullptr);
    return;
  }
  // NVS remembers the version and slot the last successful OTA installed. A
  // later USB flash leaves that record behind, so it only counts while the
  // running version AND the running slot both still match it.
  installedByOta = pending.getString("installed", "") == version &&
                   pending.getString("slot", "") == runningSlot();
  configTime(0, 0, "pool.ntp.org", "time.google.com");
  bool announced = false;
  bool waitingForTime = false;
  for (;;) {
    if (WiFi.status() != WL_CONNECTED) {
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    if (time(nullptr) < 1700000000) {
      if (!waitingForTime) Serial.println("[ota] waiting for NTP");
      waitingForTime = true;
      vTaskDelay(pdMS_TO_TICKS(2000));
      continue;
    }
    if (!announced) {
      String expected = pending.getString("target", "");
      const bool match = expected == version;
      announced = report(expected.isEmpty() ? nullptr : (match ? "UPDATED" : "FAILED"),
                         expected.length() && !match ? "unexpected version after boot" : nullptr);
      if (announced && expected.length()) {
        pending.remove("target");
        if (match) {
          pending.putString("installed", version);
          pending.putString("slot", runningSlot());
          installedByOta = true;
        }
      }
    }
    JsonDocument doc;
    if (announced && metadata(doc)) {
      JsonObjectConst fw = doc["shared"].as<JsonObjectConst>();
      String target = fw["fw_version"] | "";
      if (!strcmp(fw["fw_title"] | "", title) && newer(target)) {
        const char* failure = install(fw, target);
        if (failure) report("FAILED", failure);
        vTaskDelay(pdMS_TO_TICKS(120000));
      }
    }
    vTaskDelay(pdMS_TO_TICKS(30000));
  }
}
} // namespace

bool viaOta() { return installedByOta; }

const char* runningSlot() {
  const esp_partition_t* p = esp_ota_get_running_partition();
  return p ? p->label : "?";
}

void start() {
  Serial.printf("[ota] %s running from %s\n", identity, runningSlot());
  if (!strlen(HP_OTA_TOKEN)) { Serial.println("[ota] set HP_OTA_TOKEN in secrets.h"); return; }
  if (xTaskCreate(worker, "coreiot_ota", 10240, nullptr, 1, nullptr) != pdPASS)
    Serial.println("[ota] task allocation failed");
}
} // namespace ota
#endif
