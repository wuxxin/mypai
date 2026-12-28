"""Offline unit & syntax validation tests for GNOME Shell 51 companion extension."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
EXT_DIR = REPO_ROOT / "desktop" / "gnome-extension" / "mypai-dropdown@mypai"


def test_gnome_extension_metadata_and_stylesheet() -> None:
    meta_path = EXT_DIR / "metadata.json"
    css_path = EXT_DIR / "stylesheet.css"
    js_path = EXT_DIR / "extension.js"

    assert meta_path.is_file()
    assert css_path.is_file()
    assert js_path.is_file()

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uuid"] == "mypai-dropdown@mypai"
    assert "51" in meta["shell-version"]
    assert isinstance(meta["name"], str) and meta["name"].strip()

    css = css_path.read_text(encoding="utf-8")
    for cls in (
        ".mypai-indicator-box",
        ".mypai-led-dot",
        ".mypai-led-indigo",
        ".mypai-led-rose",
        ".mypai-led-amber",
        ".mypai-led-emerald",
        ".mypai-led-slate",
        ".mypai-badge-label",
    ):
        assert cls in css, f"Missing CSS class {cls} in stylesheet.css"


def test_gnome_extension_esm_syntax_and_contracts() -> None:
    js_path = EXT_DIR / "extension.js"
    js_text = js_path.read_text(encoding="utf-8")

    # 1. Valid ESM JS syntax via Node.js
    node = shutil.which("node")
    assert node is not None, "node is required to syntax-check extension.js"
    proc = subprocess.run(
        [node, "--input-type=module", "--check"],
        input=js_text,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"extension.js syntax error:\n{proc.stderr}"

    # 2. GNOME Shell 51 ESM extension structure & Mutter geometry positioning
    assert "resource:///org/gnome/shell/extensions/extension.js" in js_text
    assert "export default class" in js_text
    assert "org.mypai.Dropdown" in js_text
    assert "org.mypai.DesktopBridge" in js_text
    assert "move_resize_frame" in js_text
    assert "make_above" in js_text
    assert "Main.panel" in js_text
    assert "BUTTON_PRIMARY" in js_text
    assert "BUTTON_SECONDARY" in js_text
    assert "IndicatorStateChanged" in js_text

    # 3. Right-click menu actions match spec §1.2
    for label in (
        "Routing: Auto",
        "Routing: Desktop",
        "Routing: Mobile",
        "Routing: DND",
        "Dictate",
        "Voice Note",
        "Capture Screen",
        "Capture UI Wish",
        "Open Full Browser",
    ):
        assert label in js_text, f"Missing right-click menu action {label!r}"

    # 4. Strict zero-PII / zero-token / zero-HTTP boundary inside GNOME Shell JS
    for forbidden in (
        "MYPAI_GATEWAY_TOKEN",
        "MYPAI_TOKEN_",
        "PRINCIPAL_GATEWAY_TOKEN",
        "Authorization",
        "Bearer ",
        "gi://Soup",
        "fetch(",
        "127.0.0.1:22085",
        "mypai-attention",
    ):
        assert forbidden not in js_text, (
            f"Forbidden token/HTTP/legacy ref {forbidden!r} in extension.js"
        )


def test_gnome_extension_pure_geometry_and_badge_helpers_via_node() -> None:
    """Execute the extension's pure JS geometry/badge/non-PII sanitizer helpers under Node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    js_text = (EXT_DIR / "extension.js").read_text(encoding="utf-8")
    pure_chunk = (
        "const DEFAULT_HEIGHT_RATIO = 0.75;\n"
        "const MIN_HEIGHT_RATIO = 0.40;\n"
        "const MAX_HEIGHT_RATIO = 0.95;\n"
        "const LED_COLORS = ['indigo', 'rose', 'amber', 'emerald', 'slate', 'neutral'];\n"
        "const DROPDOWN_APP_ID = 'org.mypai.Dropdown';\n"
        "function clampHeightRatio"
        + js_text.split("function clampHeightRatio", 1)[1].split("const MyPaiTopBarIndicator", 1)[0]
    )

    test_script = (
        pure_chunk
        + """
const assert = await import('node:assert/strict');
const geom = computeQuakeGeometry({x: 0, y: 0, width: 2560, height: 1440}, 32, 0.75);
assert.equal(geom.x, 0);
assert.equal(geom.y, 32);
assert.equal(geom.width, 2560);
assert.equal(geom.height, Math.round((1440 - 32) * 0.75));

assert.equal(formatCompactBadge({ap_count: 0, ak_count: 0, urgent_count: 0}), '');
assert.equal(formatCompactBadge({ap_count: 3, ak_count: 1, urgent_count: 1}), '4 · 1⚡');

const clean = normalizeIndicatorState({
    led_color: 'indigo',
    ap_count: 2,
    ak_count: 1,
    in_count: 4,
    urgent_count: 1,
    routing_mode: 'mobile',
    mic_mode: 'voice_note',
    secret_title: 'PRIVATE_PII',
    token: 'SECRET_TOKEN',
});
assert.equal(clean.led_color, 'indigo');
assert.equal(clean.ap_count, 2);
assert.equal(clean.ak_count, 1);
assert.equal(clean.in_count, 4);
assert.equal(clean.routing_mode, 'mobile');
assert.equal(clean.mic_mode, 'voice_note');
assert.equal('secret_title' in clean, false);
assert.equal('token' in clean, false);
console.log('OK');
"""
    )

    proc = subprocess.run(
        [node, "--input-type=module"],
        input=test_script,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node helper check failed:\n{proc.stderr}"
    assert proc.stdout.strip() == "OK"
