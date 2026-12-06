"""The set_lcd and blink_morse assistant tools, and the Morse encoder."""

from __future__ import annotations

import asyncio

import pytest
from homepilot_ai.llm import morse


class TestMorseEncoding:
    def test_vietnamese_diacritics_are_stripped(self):
        assert morse.to_ascii("Thằng chó đó") == "Thang cho do"

    def test_sos(self):
        assert morse.encode("sos") == ["...", "---", "..."]

    def test_words_are_separated_and_trailing_gaps_dropped(self):
        assert morse.encode("hi  ok ") == ["....", "..", "/", "---", "-.-"]

    def test_unknown_characters_are_reported_not_guessed(self):
        assert morse.encode("a#b") == [".-", "-..."]
        assert morse.unsupported("a#b") == ["#"]

    def test_standard_timing(self):
        # E (.) then word gap then T (-): 1 on, 7 off, 3 on
        assert morse.timeline(["." , "/", "-"], 1.0) == [(True, 1.0), (False, 7.0), (True, 3.0)]
        # A (.-): dot, intra-symbol gap, dash
        assert morse.timeline([".-"], 0.5) == [(True, 0.5), (False, 0.5), (True, 1.5)]


async def _light(client):
    r = await client.get("/api/devices")
    devices = r.json()
    devices = devices.get("devices", devices) if isinstance(devices, dict) else devices
    for d in devices if isinstance(devices, list) else devices.values():
        if d.get("light"):
            return d["light"]
    return None


class TestAssistantTools:
    async def test_set_lcd_strips_accents_and_truncates(self, app, virtual_device):
        tools = app.state.tool_registry
        out = await tools.call("set_lcd", {"line1": "Xin chào các bạn nhé", "line2": "Đèn"})
        assert out["shown"] == {"line1": "Xin chao cac ban", "line2": "Den"}
        assert "note" in out

    async def test_blink_morse_returns_at_once_and_restores_the_light(
        self, app, client, virtual_device
    ):
        tools = app.state.tool_registry
        out = await tools.call("blink_morse", {"text": "ê", "unit_ms": 150})
        assert out["status"] == "started"
        assert out["morse"] == "."
        assert out["text_sent"] == "e"

        task = tools._morse_task
        assert task is not None
        await asyncio.wait_for(task, timeout=10)
        await asyncio.sleep(0.5)
        light = await _light(client)
        assert light is not None and light["state"] == "off", "light back as it was (off)"

    async def test_only_one_morse_at_a_time(self, app, virtual_device):
        tools = app.state.tool_registry
        first = await tools.call("blink_morse", {"text": "sos", "unit_ms": 150})
        assert first["status"] == "started"
        second = await tools.call("blink_morse", {"text": "hi"})
        assert "error" in second
        await asyncio.wait_for(tools._morse_task, timeout=20)

    @pytest.mark.parametrize("text", ["###", "   "])
    async def test_nothing_blinkable_is_an_error(self, app, text):
        out = await app.state.tool_registry.call("blink_morse", {"text": text})
        assert "error" in out
