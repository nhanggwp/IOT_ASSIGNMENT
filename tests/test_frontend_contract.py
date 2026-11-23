"""Checks that the dashboard and the backend agree on things neither can see.

The frontend is TypeScript and the backend is Python; nothing in either build
would notice if a hard-coded value in one drifted from the other. These tests
read the actual source of the React components and assert against the real
Python implementation, so a rename or a tweaked colour fails here rather than
in front of a user.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
CONTROLS = FRONTEND / "src" / "components" / "DeviceControls.tsx"
API_TS = FRONTEND / "src" / "lib" / "api.ts"

pytestmark = pytest.mark.skipif(not FRONTEND.exists(), reason="frontend/ is not checked out")


def _swatches() -> list[tuple[str, str]]:
    src = CONTROLS.read_text(encoding="utf-8")
    rows = re.findall(r'\{ name: "([^"]+)", label: "[^"]+", hex: "([^"]+)" \}', src)
    assert rows, "no colour swatches found in DeviceControls.tsx"
    return rows


def test_every_swatch_name_is_understood_by_the_backend():
    """A swatch the parser cannot resolve would silently do nothing."""
    from homepilot_ai.llm.colors import parse_color

    unknown = [name for name, _ in _swatches() if parse_color(name) is None]
    assert not unknown, f"the backend does not recognise these colour names: {unknown}"


def test_swatch_preview_matches_what_the_device_will_be_sent():
    """The circle the user sees must be the colour the LED actually gets.

    Caught a real mismatch: the UI previewed 'vàng' as #ffff00 while the parser
    resolves it to #ffdc00, so the swatch lied and its selected-state ring --
    which compares the device's reported hex against this value -- never lit.
    """
    from homepilot_ai.llm.colors import parse_color

    mismatched = {}
    for name, declared in _swatches():
        rgb = parse_color(name)
        assert rgb is not None
        if rgb.to_hex() != declared.lower():
            mismatched[name] = (declared, rgb.to_hex())
    assert not mismatched, f"swatch preview differs from the parsed colour: {mismatched}"


def test_swatch_hexes_are_lowercase_six_digit():
    """The active-swatch check compares against the registry's `color_hex`,
    which `RGB.to_hex()` emits lowercase; a shorthand or uppercase literal here
    would never compare equal."""
    for name, declared in _swatches():
        assert re.fullmatch(r"#[0-9a-f]{6}", declared), f"{name}: {declared!r} is not #rrggbb"


def _served_paths() -> tuple[set[str], set[str]]:
    """Every HTTP and WebSocket path the gateway serves.

    Read from the router modules rather than ``app.routes``: the app nests its
    routers lazily during lifespan, so a freshly constructed app exposes only
    ``/docs`` and friends and every comparison would trivially "pass" as a
    mismatch.
    """
    import importlib

    http: set[str] = set()
    ws: set[str] = set()
    for mod_name in (
        "routes_ai",
        "routes_automation",
        "routes_coreiot",
        "routes_devices",
        "routes_stt",
        "routes_system",
        "routes_telemetry",
        "ws",
    ):
        module = importlib.import_module(f"homepilot_gateway.api.{mod_name}")
        router = module.router
        for route in router.routes:
            # route.path already carries the router's prefix.
            path = getattr(route, "path", "")
            if route.__class__.__name__ in ("APIWebSocketRoute", "WebSocketRoute"):
                ws.add(path)
            else:
                http.add(path)
    return http, ws


def test_frontend_calls_only_routes_the_gateway_serves():
    """Every path in api.ts must exist on the gateway.

    A typo'd path is a 404 at runtime and nothing else would catch it; the
    deprecated-constant sweep earlier in this project also touched these
    modules, so this is a live risk rather than a theoretical one.
    """
    served, _ = _served_paths()
    assert served, "no routes discovered -- the router modules moved"

    src = API_TS.read_text(encoding="utf-8")
    used = set(re.findall(r'["`](/api/[^"`?]*)', src))
    assert used, "no API paths found in api.ts"

    # `/api/automations/${encodeURIComponent(id)}` -> `/api/automations/`
    normalise = lambda p: re.sub(r"\$\{[^}]*\}", "", p)
    served_norm = {re.sub(r"\{[^}]+\}", "", p) for p in served} | served

    missing = sorted(p for p in used if normalise(p) not in served_norm)
    assert not missing, (
        f"api.ts calls paths the gateway does not serve: {missing}\n"
        f"served: {sorted(served)}"
    )


def test_websocket_url_matches_the_gateway_route():
    """The hook builds its URL from API_BASE plus a literal path; `/api/ws`
    instead of `/ws` produced twelve failing tests earlier in this project."""
    _, ws_routes = _served_paths()
    assert ws_routes, "the gateway exposes no WebSocket route"

    hook = (FRONTEND / "src" / "lib" / "useLiveState.ts").read_text(encoding="utf-8")
    declared = re.search(r'WS_URL\s*=\s*`[^`]*\}(/[\w/]+)`', hook)
    assert declared, "could not find the WebSocket path in useLiveState.ts"
    assert declared.group(1) in ws_routes, (
        f"the dashboard connects to {declared.group(1)!r} "
        f"but the gateway serves {sorted(ws_routes)}"
    )


def test_static_export_is_configured():
    """The dashboard is served by Nginx, not by a Node process. If `output`
    stopped being "export" the compose stack would serve an empty directory."""
    cfg = (FRONTEND / "next.config.mjs").read_text(encoding="utf-8")
    assert '"export"' in cfg or "'export'" in cfg, "next.config.mjs no longer exports statically"


def test_no_secrets_in_the_frontend_bundle_config():
    """Anything named NEXT_PUBLIC_* is compiled into client JavaScript and is
    readable by anyone who loads the page. Only the API base belongs there."""
    allowed = {"NEXT_PUBLIC_API_BASE"}
    for path in (FRONTEND / "src").rglob("*.ts*"):
        for name in re.findall(r"process\.env\.(NEXT_PUBLIC_\w+)", path.read_text(encoding="utf-8")):
            assert name in allowed, f"{path.name} exposes {name} to the browser bundle"

    pkg = json.loads((FRONTEND / "package.json").read_text(encoding="utf-8"))
    assert "homepilot" in pkg["name"]
