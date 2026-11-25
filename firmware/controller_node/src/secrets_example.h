// Copy to secrets.h and fill in. secrets.h is gitignored -- never commit it.
#pragma once

#define HP_WIFI_SSID      "your-wifi-ssid"
#define HP_WIFI_PASSWORD  "your-wifi-password"

// The machine running the gateway and the Mosquitto broker. Must be reachable
// from the node's Wi-Fi network: "localhost" is the node itself, not your PC.
#define HP_MQTT_HOST      "192.168.1.10"
#define HP_MQTT_PORT      1883
#define HP_MQTT_USER      ""
#define HP_MQTT_PASSWORD  ""

// Must match the gateway's HOMEPILOT_DEVICE_ID. No '/', '+', '#' or
// spaces -- the contract rejects those because they break topic routing.
#define HP_DEVICE_ID      "esp32-controller-01"

// T14 demo environments only. Use the controller's own CoreIOT device token.
#define HP_OTA_HOST "app.coreiot.io"
#define HP_OTA_TOKEN ""
// Optional when the SDK includes its public CA bundle. Set in secrets.h
// if your server needs a different trust anchor (PEM, including boundaries).
// #define HP_OTA_CA_PEM R"PEM(-----BEGIN CERTIFICATE-----
// ...
// -----END CERTIFICATE-----)PEM"
