#!/bin/sh
# Compose passes configuration as environment variables while the simulator CLI
# takes flags, so this bridges the two.
#
# `exec` keeps the simulator as PID 1 and therefore able to receive SIGTERM: it
# publishes a retained offline status on the way out, and a killed process would
# leave the dashboard showing a device that is not there.
set -eu
exec homepilot-sim \
    --host "${MQTT_HOST:-mosquitto}" \
    --port "${MQTT_PORT:-1883}" \
    --device-id "${SIM_DEVICE_ID:-esp32-controller-01}" \
    --interval "${SIM_INTERVAL_S:-5}" \
    --scenario "${SIM_SCENARIO:-normal}" \
    --log-level "${LOG_LEVEL:-INFO}"
