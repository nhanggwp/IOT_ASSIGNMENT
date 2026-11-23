// Wi-Fi + MQTT transport with non-blocking reconnect.
//
// Design notes that matter on real hardware:
//
//  * Nothing here blocks for long. A node that stops reading its sensor while
//    the broker is down is worse than useless -- it looks alive and reports
//    nothing. loop() returns promptly whatever the link state is.
//
//  * Reconnect backs off exponentially to a ceiling. A tight reconnect loop
//    against a down broker floods the air and starves the other tasks.
//
//  * The last will is registered BEFORE connecting, which is the only time
//    MQTT allows it. Without it, a node that loses power stays "online" in the
//    gateway's registry forever, and the dashboard shows a stale state no one
//    can explain.
//
//  * The MQTT buffer is enlarged explicitly. PubSubClient defaults to 256
//    bytes, and a telemetry payload with all five metrics plus the envelope
//    exceeds that -- publish() then fails silently, which is a miserable bug
//    to find.
#pragma once

#include <Arduino.h>
#include <PubSubClient.h>
#include <WiFi.h>

#include "homepilot_protocol.h"

namespace homepilot {

// 1 kB covers the largest payload the contract can produce with headroom.
constexpr uint16_t MQTT_BUFFER_BYTES = 1024;

class Net {
 public:
  using MessageHandler = void (*)(const char* topic, const uint8_t* payload, unsigned int len);

  struct Config {
    const char* wifiSsid = "";
    const char* wifiPassword = "";
    const char* mqttHost = "";
    uint16_t mqttPort = 1883;
    const char* mqttUser = "";
    const char* mqttPassword = "";
    String clientId;
    String lastWillTopic;
    String lastWillPayload;
  };

  explicit Net(Config config) : cfg_(config), mqtt_(wifiClient_) {}

  void begin(MessageHandler handler) {
    handler_ = handler;
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    // Wi-Fi power save adds latency to inbound packets, which shows up as a
    // visible delay between tapping the dashboard and the light changing.
    WiFi.setSleep(false);
    mqtt_.setServer(cfg_.mqttHost, cfg_.mqttPort);
    mqtt_.setCallback(trampoline);
    mqtt_.setBufferSize(MQTT_BUFFER_BYTES);
    mqtt_.setKeepAlive(30);
    instance_ = this;
    startWifi();
  }

  // Call often. Returns true while MQTT is usable.
  bool loop() {
    if (WiFi.status() != WL_CONNECTED) {
      maintainWifi();
      return false;
    }
    if (!mqtt_.connected()) {
      maintainMqtt();
      return false;
    }
    mqtt_.loop();
    return true;
  }

  bool connected() const { return const_cast<PubSubClient&>(mqtt_).connected(); }
  bool wifiConnected() const { return WiFi.status() == WL_CONNECTED; }
  int rssi() const { return WiFi.RSSI(); }
  String ip() const { return WiFi.localIP().toString(); }

  bool publish(const String& topic, const char* payload, bool retain = false) {
    if (!mqtt_.connected()) {
      return false;
    }
    const size_t len = strlen(payload);
    if (len + topic.length() + 8 > MQTT_BUFFER_BYTES) {
      // Better to say so than to let PubSubClient drop it without a word.
      Serial.printf("[net] payload too large for the MQTT buffer: %u bytes\n",
                    (unsigned)len);
      return false;
    }
    const bool ok = mqtt_.publish(topic.c_str(), (const uint8_t*)payload, len, retain);
    if (ok) {
      published_++;
    } else {
      failed_++;
    }
    return ok;
  }

  bool subscribe(const String& topic) {
    return mqtt_.connected() && mqtt_.subscribe(topic.c_str(), QOS);
  }

  // Registered so they are re-applied on every reconnect: a subscription does
  // not survive a dropped session, and silently losing it means the node stops
  // responding to commands while still publishing telemetry.
  void addSubscription(const String& topic) {
    if (subCount_ < kMaxSubs) {
      subs_[subCount_++] = topic;
    }
  }

  void setOnConnect(void (*cb)()) { onConnect_ = cb; }

  uint32_t publishedCount() const { return published_; }
  uint32_t failedCount() const { return failed_; }
  uint32_t reconnectCount() const { return reconnects_; }

 private:
  static constexpr size_t kMaxSubs = 4;
  static constexpr uint32_t kBackoffStartMs = 500;
  static constexpr uint32_t kBackoffCeilMs = 30000;

  void startWifi() {
    Serial.printf("[net] wifi: connecting to %s\n", cfg_.wifiSsid);
    WiFi.begin(cfg_.wifiSsid, cfg_.wifiPassword);
    lastWifiAttempt_ = millis();
  }

  void maintainWifi() {
    const uint32_t now = millis();
    if (now - lastWifiAttempt_ < wifiBackoffMs_) {
      return;
    }
    lastWifiAttempt_ = now;
    wifiBackoffMs_ = min(wifiBackoffMs_ * 2, kBackoffCeilMs);
    Serial.println("[net] wifi: retrying");
    WiFi.disconnect();
    WiFi.begin(cfg_.wifiSsid, cfg_.wifiPassword);
  }

  void maintainMqtt() {
    const uint32_t now = millis();
    if (now - lastMqttAttempt_ < mqttBackoffMs_) {
      return;
    }
    lastMqttAttempt_ = now;

    Serial.printf("[net] mqtt: connecting to %s:%u as %s\n", cfg_.mqttHost,
                  cfg_.mqttPort, cfg_.clientId.c_str());

    const bool ok = mqtt_.connect(
        cfg_.clientId.c_str(),
        strlen(cfg_.mqttUser) ? cfg_.mqttUser : nullptr,
        strlen(cfg_.mqttPassword) ? cfg_.mqttPassword : nullptr,
        cfg_.lastWillTopic.length() ? cfg_.lastWillTopic.c_str() : nullptr,
        QOS,
        true,  // retained: the gateway must find "offline" waiting for it
        cfg_.lastWillPayload.length() ? cfg_.lastWillPayload.c_str() : nullptr,
        true);  // clean session

    if (!ok) {
      mqttBackoffMs_ = min(mqttBackoffMs_ * 2, kBackoffCeilMs);
      Serial.printf("[net] mqtt: failed, state=%d, retry in %u ms\n", mqtt_.state(),
                    (unsigned)mqttBackoffMs_);
      return;
    }

    mqttBackoffMs_ = kBackoffStartMs;
    wifiBackoffMs_ = kBackoffStartMs;
    reconnects_++;
    Serial.println("[net] mqtt: connected");

    for (size_t i = 0; i < subCount_; i++) {
      mqtt_.subscribe(subs_[i].c_str(), QOS);
      Serial.printf("[net] mqtt: subscribed to %s\n", subs_[i].c_str());
    }
    if (onConnect_ != nullptr) {
      onConnect_();
    }
  }

  static void trampoline(char* topic, uint8_t* payload, unsigned int len) {
    if (instance_ != nullptr && instance_->handler_ != nullptr) {
      instance_->handler_(topic, payload, len);
    }
  }

  Config cfg_;
  WiFiClient wifiClient_;
  PubSubClient mqtt_;
  MessageHandler handler_ = nullptr;
  void (*onConnect_)() = nullptr;

  String subs_[kMaxSubs];
  size_t subCount_ = 0;

  uint32_t lastWifiAttempt_ = 0;
  uint32_t lastMqttAttempt_ = 0;
  uint32_t wifiBackoffMs_ = kBackoffStartMs;
  uint32_t mqttBackoffMs_ = kBackoffStartMs;

  uint32_t published_ = 0;
  uint32_t failed_ = 0;
  uint32_t reconnects_ = 0;

  static Net* instance_;
};

inline Net* Net::instance_ = nullptr;

}  // namespace homepilot
