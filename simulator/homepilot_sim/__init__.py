"""Virtual ESP32 simulator -- a real MQTT client, not a backend mock."""

from .device import VirtualESP32
from .scenarios import SCENARIOS, Scenario
from .sensors import FaultInjector, RoomModel

__all__ = ["SCENARIOS", "FaultInjector", "RoomModel", "Scenario", "VirtualESP32"]
