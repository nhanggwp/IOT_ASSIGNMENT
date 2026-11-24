// HomePilot sensor node -- DHT20 + LDR + PIR over MQTT, mirrored on ESP-NOW.
//
// Task layout, and why it is split this way:
//
//   task_dht20   (prio 3, 1 Hz)  blocks ~85 ms per read inside the driver. On
//                                its own task that delay costs nothing; in a
//                                single loop() it would jitter everything else.
//   task_light   (prio 2, 5 Hz)  oversamples the LDR and keeps a median, so one
//                                ADC glitch does not become a telemetry spike.
//   task_pir     (prio 4, ISR)   highest priority and interrupt-driven: motion
//                                is the one event a user notices being late.
//   task_mqtt    (prio 2)        owns the network. Nothing else touches Wi-Fi
//                                or MQTT, so there is no lock to get wrong.
//   task_espnow  (prio 1)        mirrors each sample to the controller.
//
// Sensor values cross tasks through a mutex-guarded struct rather than a queue:
// readers want the *latest* value, not a backlog, and a queue that nobody
// drains fast enough would hand the publisher stale samples.

#include <Arduino.h>
#include <Wire.h>
#include <esp_now.h>
#include <esp_wifi.h>

#include "homepilot_board.h"
#include "homepilot_dht20.h"
#include "homepilot_messages.h"
#include "homepilot_net.h"
#include "homepilot_protocol.h"

#if __has_include("secrets.h")
#include "secrets.h"
#else
#warning "src/secrets.h not found -- building with placeholders; copy secrets_example.h"
#define HP_WIFI_SSID "CHANGEME"
#define HP_WIFI_PASSWORD "CHANGEME"
#define HP_MQTT_HOST "192.168.1.10"
#define HP_MQTT_PORT 1883
#define HP_MQTT_USER ""
#define HP_MQTT_PASSWORD ""
#define HP_DEVICE_ID "esp32-sensor-01"
#endif

using namespace homepilot;

static constexpr const char* FIRMWARE_VERSION = "sensor-0.3.0";
static constexpr uint32_t TELEMETRY_PERIOD_MS = 5000;

// ESP-NOW peer: the controller node's MAC. FF:FF:... is broadcast, which works
// without pairing and is the right default for a two-node lab setup. Replace
// with the controller's real MAC (it prints its own at boot) to cut the noise.
static uint8_t controllerMac[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// -------------------------------------------------------------- shared state --
struct SharedSensors {
  float temperatureC = NAN;
  float humidityPct = NAN;
  int lightRaw = -1;
  bool motion = false;
  uint32_t motionLastMs = 0;

  const char* dhtHealth = HEALTH_MISSING;
  const char* ldrHealth = HEALTH_MISSING;
  const char* pirHealth = HEALTH_OK;

  uint32_t dhtFailures = 0;
  uint32_t dhtReads = 0;
};

static SharedSensors g_sensors;
static SemaphoreHandle_t g_sensorMutex = nullptr;
static volatile uint32_t g_motionIsrCount = 0;
static uint32_t g_seq = 0;

static String g_deviceId = HP_DEVICE_ID;
static DHT20 g_dht20;

static Net::Config makeNetConfig() {
  Net::Config cfg;
  cfg.wifiSsid = HP_WIFI_SSID;
  cfg.wifiPassword = HP_WIFI_PASSWORD;
  cfg.mqttHost = HP_MQTT_HOST;
  cfg.mqttPort = HP_MQTT_PORT;
  cfg.mqttUser = HP_MQTT_USER;
  cfg.mqttPassword = HP_MQTT_PASSWORD;
  cfg.clientId = String("homepilot-") + g_deviceId;
  cfg.lastWillTopic = statusTopic(g_deviceId);

  char will[256];
  buildLastWill(will, sizeof(will), g_deviceId, ROLE_SENSOR, FIRMWARE_VERSION);
  cfg.lastWillPayload = String(will);
  return cfg;
}

static Net g_net(makeNetConfig());

// A sensor node receives nothing; the handler exists because the transport
// requires one. Commands go to the controller node.
static void onMqttMessage(const char* topic, const uint8_t* payload, unsigned int len) {
  (void)payload;
  (void)len;
  Serial.printf("[mqtt] unexpected message on %s (a sensor node takes no commands)\n", topic);
}

static void publishOnline() {
  char buf[320];
  buildStatus(buf, sizeof(buf), g_deviceId, g_seq++, true, ROLE_SENSOR, "boot",
              g_net.ip().c_str(), FIRMWARE_VERSION);
  g_net.publish(statusTopic(g_deviceId), buf, /*retain=*/true);
}

// ------------------------------------------------------------------ PIR ISR --
// Counts edges only. Everything else happens on task_pir: an ISR that touched
// a mutex or printed would crash or stall the scheduler.
static void IRAM_ATTR pirIsr() { g_motionIsrCount++; }

// ------------------------------------------------------------------- tasks --
static void task_dht20(void* arg) {
  (void)arg;
  bool ready = g_dht20.begin();
  if (!ready) {
    Serial.printf("[dht20] not ready at boot: %s\n",
                  g_dht20.lastError() ? g_dht20.lastError() : "unknown");
  }

  for (;;) {
    if (!ready) {
      // Keep retrying: a sensor plugged in after boot should start working
      // without a power cycle, which is the common case on a breadboard.
      ready = g_dht20.begin();
      if (!ready) {
        if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
          g_sensors.dhtHealth = HEALTH_MISSING;
          g_sensors.temperatureC = NAN;
          g_sensors.humidityPct = NAN;
          xSemaphoreGive(g_sensorMutex);
        }
        vTaskDelay(pdMS_TO_TICKS(2000));
        continue;
      }
      Serial.println("[dht20] came online");
    }

    const DHT20::Reading r = g_dht20.read();
    if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
      if (r.valid) {
        g_sensors.temperatureC = r.temperatureC;
        g_sensors.humidityPct = r.humidityPct;
        g_sensors.dhtHealth = HEALTH_OK;
        g_sensors.dhtReads++;
      } else {
        // Deliberately NOT keeping the last good value: republishing it would
        // hide the fault from the anomaly detector, which is specifically
        // built to notice a sensor that has stopped changing.
        g_sensors.temperatureC = NAN;
        g_sensors.humidityPct = NAN;
        g_sensors.dhtHealth = HEALTH_FAULT;
        g_sensors.dhtFailures++;
      }
      xSemaphoreGive(g_sensorMutex);
    }
    if (!r.valid) {
      Serial.printf("[dht20] read failed: %s\n", r.error ? r.error : "unknown");
      if (g_sensors.dhtFailures % 10 == 0) {
        ready = false;  // periodically re-run begin() in case it was unplugged
      }
    }
    vTaskDelay(pdMS_TO_TICKS(1000));
  }
}

static void task_light(void* arg) {
  (void)arg;
  analogSetPinAttenuation(HP_PIN_LDR, ADC_11db);  // full 0-3.3 V range

  // A 5-sample median: an LDR on long breadboard wires picks up mains hum, and
  // a single sample turns that into a telemetry spike the detector would flag.
  static constexpr size_t kWindow = 5;
  int window[kWindow] = {0};
  size_t idx = 0;
  size_t filled = 0;

  for (;;) {
    const int raw = analogRead(HP_PIN_LDR);
    window[idx] = raw;
    idx = (idx + 1) % kWindow;
    if (filled < kWindow) filled++;

    int sorted[kWindow];
    memcpy(sorted, window, sizeof(sorted));
    for (size_t i = 1; i < filled; i++) {
      const int key = sorted[i];
      size_t j = i;
      while (j > 0 && sorted[j - 1] > key) {
        sorted[j] = sorted[j - 1];
        j--;
      }
      sorted[j] = key;
    }
    const int median = sorted[filled / 2];

    if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
      g_sensors.lightRaw = median;
      // A rail-pinned ADC means the divider is wrong or the LDR is
      // disconnected -- a real reading almost never sits exactly at either end.
      g_sensors.ldrHealth = (median <= 1 || median >= 4094) ? HEALTH_FAULT : HEALTH_OK;
      xSemaphoreGive(g_sensorMutex);
    }
    vTaskDelay(pdMS_TO_TICKS(200));
  }
}

static void task_pir(void* arg) {
  (void)arg;
  // INPUT_PULLDOWN, not INPUT. A bare INPUT leaves the pin floating whenever
  // the PIR is unplugged or wired to a different header, and a floating ESP32
  // pin reads HIGH as often as not -- which reports motion forever and makes
  // the RISING interrupt below fire on noise. A real PIR drives its output
  // push-pull, so it overrides the ~45k internal pull-down without trouble.
  // The practical effect: no sensor now reads false instead of a stuck true.
  pinMode(HP_PIN_PIR, INPUT_PULLDOWN);
  attachInterrupt(digitalPinToInterrupt(HP_PIN_PIR), pirIsr, RISING);

  // Hold motion true for a few seconds after the last edge. An HC-SR501 pulses
  // briefly, and a dashboard that showed motion for 40 ms would never render it.
  static constexpr uint32_t kHoldMs = 5000;
  uint32_t lastSeenCount = 0;

  for (;;) {
    const uint32_t count = g_motionIsrCount;
    const bool level = digitalRead(HP_PIN_PIR) == HIGH;
    const uint32_t now = millis();

    if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
      if (count != lastSeenCount || level) {
        g_sensors.motionLastMs = now;
        lastSeenCount = count;
      }
      g_sensors.motion =
          g_sensors.motionLastMs != 0 && (now - g_sensors.motionLastMs) < kHoldMs;
      xSemaphoreGive(g_sensorMutex);
    }
    vTaskDelay(pdMS_TO_TICKS(100));
  }
}

static void task_espnow(void* arg) {
  (void)arg;
  for (;;) {
    SensorSample s;
    if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
      s.temperatureC = g_sensors.temperatureC;
      s.humidityPct = g_sensors.humidityPct;
      s.lightRaw = g_sensors.lightRaw;
      s.motion = g_sensors.motion ? 1 : 0;
      xSemaphoreGive(g_sensorMutex);
    }
    // A fixed-size struct, not JSON: ESP-NOW's payload limit is 250 bytes and
    // both ends are built from this header, so there is no version skew to fear.
    esp_now_send(controllerMac, (const uint8_t*)&s, sizeof(s));
    vTaskDelay(pdMS_TO_TICKS(2000));
  }
}

static void task_mqtt(void* arg) {
  (void)arg;
  uint32_t lastPublish = 0;
  bool announced = false;

  for (;;) {
    const bool up = g_net.loop();

    if (up && !announced) {
      publishOnline();
      announced = true;
    } else if (!up) {
      announced = false;
    }

    const uint32_t now = millis();
    if (up && (now - lastPublish >= TELEMETRY_PERIOD_MS)) {
      lastPublish = now;

      SensorSample s;
      if (xSemaphoreTake(g_sensorMutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        s.temperatureC = g_sensors.temperatureC;
        s.humidityPct = g_sensors.humidityPct;
        s.lightRaw = g_sensors.lightRaw;
        s.motion = g_sensors.motion ? 1 : 0;
        s.tempHealth = g_sensors.dhtHealth;
        s.humidityHealth = g_sensors.dhtHealth;
        s.lightHealth = g_sensors.ldrHealth;
        s.motionHealth = g_sensors.pirHealth;
        xSemaphoreGive(g_sensorMutex);
      }

      // A rough lux estimate for the dashboard. The raw ADC count stays in the
      // payload because it is the honest measurement; this is a convenience.
      if (s.lightRaw >= 0) {
        s.lightLuxEst = (float)s.lightRaw * 1000.0f / 4095.0f;
      }

      char buf[640];
      const size_t len =
          buildTelemetry(buf, sizeof(buf), g_deviceId, g_seq++, s, g_net.rssi());
      if (len == 0 || len >= sizeof(buf)) {
        Serial.println("[mqtt] telemetry did not fit its buffer -- not publishing");
      } else if (!g_net.publish(telemetryTopic(g_deviceId), buf)) {
        Serial.println("[mqtt] telemetry publish failed");
      } else {
        Serial.printf("[mqtt] telemetry seq=%u t=%.2f h=%.2f light=%d motion=%d\n",
                      (unsigned)(g_seq - 1), s.temperatureC, s.humidityPct, s.lightRaw,
                      s.motion);
      }
    }

    digitalWrite(HP_PIN_STATUS_LED, up ? HIGH : ((millis() / 500) % 2));
    vTaskDelay(pdMS_TO_TICKS(20));
  }
}

// -------------------------------------------------------------------- setup --
void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.printf("HomePilot sensor node %s\n", FIRMWARE_VERSION);
  Serial.printf("device_id   : %s\n", g_deviceId.c_str());
  Serial.printf("board profile: HP_BOARD=%d\n", HP_BOARD);
  Serial.printf("pins        : SDA=%d SCL=%d LDR=%d PIR=%d\n", HP_PIN_I2C_SDA,
                HP_PIN_I2C_SCL, HP_PIN_LDR, HP_PIN_PIR);
  Serial.println("VERIFY THESE PINS against your board before trusting any reading.");

  pinMode(HP_PIN_STATUS_LED, OUTPUT);

  g_sensorMutex = xSemaphoreCreateMutex();
  configASSERT(g_sensorMutex != nullptr);

  Wire.begin(HP_PIN_I2C_SDA, HP_PIN_I2C_SCL);
  Wire.setClock(100000);  // 100 kHz: breadboard wiring is not good for 400 kHz

  g_net.begin(onMqttMessage);
  g_net.setOnConnect(publishOnline);

  // ESP-NOW shares the Wi-Fi radio, so it must be started after WiFi.mode()
  // and locked to the station channel or peers will not hear each other.
  if (esp_now_init() == ESP_OK) {
    esp_now_peer_info_t peer = {};
    memcpy(peer.peer_addr, controllerMac, 6);
    peer.channel = 0;  // follow the station channel
    peer.encrypt = false;
    if (esp_now_add_peer(&peer) != ESP_OK) {
      Serial.println("[espnow] could not add the controller peer");
    }
    uint8_t mac[6];
    esp_wifi_get_mac(WIFI_IF_STA, mac);
    Serial.printf("[espnow] this node's MAC: %02X:%02X:%02X:%02X:%02X:%02X\n", mac[0],
                  mac[1], mac[2], mac[3], mac[4], mac[5]);
  } else {
    Serial.println("[espnow] init failed -- MQTT still works, local fallback does not");
  }

  // Core pinning: the network task shares core 0 with the Wi-Fi driver, and the
  // sensor tasks get core 1, so a slow MQTT reconnect cannot delay a reading.
  xTaskCreatePinnedToCore(task_dht20, "dht20", 4096, nullptr, 3, nullptr, 1);
  xTaskCreatePinnedToCore(task_light, "light", 2560, nullptr, 2, nullptr, 1);
  xTaskCreatePinnedToCore(task_pir, "pir", 2560, nullptr, 4, nullptr, 1);
  xTaskCreatePinnedToCore(task_espnow, "espnow", 3072, nullptr, 1, nullptr, 1);
  xTaskCreatePinnedToCore(task_mqtt, "mqtt", 8192, nullptr, 2, nullptr, 0);
}

void loop() {
  // Everything runs in tasks. Yield rather than spin, so the idle task can run
  // and the watchdog stays fed.
  vTaskDelay(pdMS_TO_TICKS(1000));
}
