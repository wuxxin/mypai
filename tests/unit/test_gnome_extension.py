"""Offline unit & syntax validation tests for unified GNOME Shell 51 extension mypai@mypai."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
EXT_DIR = REPO_ROOT / "src" / "gnome-extension"
LEGACY_EXT_DIR = REPO_ROOT / "desktop"


def test_gnome_extension_metadata_schema_and_stylesheet() -> None:
    assert not LEGACY_EXT_DIR.exists(), "Legacy desktop/ directory must be deleted"

    meta_path = EXT_DIR / "metadata.json"
    css_path = EXT_DIR / "stylesheet.css"
    js_path = EXT_DIR / "extension.js"
    runtime_path = EXT_DIR / "runtime.js"
    prefs_path = EXT_DIR / "prefs.js"
    schema_dir = EXT_DIR / "schemas"
    schema_path = schema_dir / "org.gnome.shell.extensions.mypai.gschema.xml"

    assert meta_path.is_file()
    assert css_path.is_file()
    assert js_path.is_file()
    assert runtime_path.is_file()
    assert prefs_path.is_file()
    assert schema_path.is_file()
    assert (REPO_ROOT / "assets" / "icons" / "mypai-symbolic.svg").is_file()
    assert not (EXT_DIR / "icons" / "mypai-symbolic.svg").exists(), (
        "Keep assets/icons/mypai-symbolic.svg as SSOT (copied at install time)"
    )

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uuid"] == "mypai@mypai"
    assert meta["shell-version"] == ["51"]
    assert meta["settings-schema"] == "org.gnome.shell.extensions.mypai"
    assert isinstance(meta["name"], str) and meta["name"].strip()

    compiler = shutil.which("glib-compile-schemas")
    assert compiler is not None, "glib-compile-schemas is required to validate GSettings XML"
    proc = subprocess.run(
        [compiler, "--strict", "--dry-run", str(schema_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"GSettings schema compile error:\n{proc.stderr}"

    css = css_path.read_text(encoding="utf-8")
    for cls in (
        ".mypai-myinfo-box",
        ".mypai-mem-calm",
        ".mypai-mem-amber",
        ".mypai-mem-rose",
        ".mypai-indicator-box",
        ".mypai-led-dot",
        ".mypai-led-indigo",
        ".mypai-led-rose",
        ".mypai-led-amber",
        ".mypai-led-emerald",
        ".mypai-led-slate",
        ".mypai-tok-label",
        ".mypai-agents-label",
        ".mypai-ap-badge",
        ".mypai-ak-badge",
        ".mypai-bauchbinde",
        ".mypai-bauchbinde-accent",
        ".mypai-bauchbinde-level-info",
        ".mypai-bauchbinde-level-success",
        ".mypai-bauchbinde-level-warning",
        ".mypai-bauchbinde-level-urgent",
    ):
        assert cls in css, f"Missing CSS class {cls} in stylesheet.css"


def test_gnome_extension_esm_syntax_and_contracts() -> None:
    loader_path = EXT_DIR / "extension.js"
    runtime_path = EXT_DIR / "runtime.js"
    prefs_path = EXT_DIR / "prefs.js"
    loader_text = loader_path.read_text(encoding="utf-8")
    js_text = runtime_path.read_text(encoding="utf-8")
    prefs_text = prefs_path.read_text(encoding="utf-8")

    # 1. Valid ESM JS syntax via Node.js for extension.js, runtime.js, and prefs.js
    node = shutil.which("node")
    assert node is not None, (
        "node is required to syntax-check extension.js, runtime.js, and prefs.js"
    )
    for name, content in (
        ("extension.js", loader_text),
        ("runtime.js", js_text),
        ("prefs.js", prefs_text),
    ):
        proc = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=content,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{name} syntax error:\n{proc.stderr}"

    # 2. Thin hot-reload loader in extension.js + zero GType registration in runtime.js
    assert "resource:///org/gnome/shell/extensions/extension.js" in loader_text
    assert "export default class" in loader_text
    assert "runtime.js" in loader_text
    assert "?rev=" in loader_text
    assert "createPanelButton" in loader_text
    assert "export class MyPaiRuntime" in js_text
    assert "GObject.registerClass" not in js_text, (
        "runtime.js must compose extension.js createPanelButton() with zero GObject.registerClass calls"
    )
    # Loader must have zero timers/polling/file monitors (0% steady-state CPU overhead)
    for forbidden_loader in ("timeout_add", "monitor_file", "FileMonitor", "setInterval"):
        assert forbidden_loader not in loader_text, (
            f"Hot-reload loader extension.js must not poll or watch files ({forbidden_loader!r})"
        )

    # 3. GNOME Shell 51 ESM runtime contracts: Mutter geometry, keybindings, Activities hide & GSConnect call hook
    assert "org.mypai.Console" in js_text
    assert "org.mypai.DesktopBridge" in js_text
    assert "move_resize_frame" in js_text
    assert "make_above" in js_text
    assert "Main.panel" in js_text
    assert "Main.wm.addKeybinding" in js_text
    assert "Main.wm.removeKeybinding" in js_text
    assert "Main.messageTray" in js_text
    assert "statusArea?.activities" in js_text
    assert "hide-activities-button" in js_text
    assert "myinfo-position" in js_text
    assert "mypai-position" in js_text
    assert "ReportPhoneCallState" in js_text
    assert "IndicatorStateChanged" in js_text
    assert "ShowBanner" in js_text
    assert "BannerTriggered" in js_text
    assert "BauchbindeOverlay" in js_text
    assert "bauchbinde-enabled" in js_text and "bauchbinde-enabled" in prefs_text
    assert "bauchbinde-source-file" in js_text and "bauchbinde-source-file" in prefs_text
    assert "bauchbinde-interval-sec" in js_text and "bauchbinde-interval-sec" in prefs_text
    assert "bauchbinde-duration-ms" in js_text and "bauchbinde-duration-ms" in prefs_text

    # 4. Right-click menu actions
    for label in (
        "Routing: Auto",
        "Routing: Desktop",
        "Routing: Mobile",
        "Routing: DND",
        "Toggle Half / Full Console",
        "Dictate",
        "Voice Note",
        "Capture Screen",
        "Capture UI Wish",
        "Open Full Browser",
    ):
        assert label in js_text, f"Missing right-click menu action {label!r}"

    # 5. Strict zero-PII / zero-token / zero-HTTP boundary across both extension.js and runtime.js
    combined_js = loader_text + "\n" + js_text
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
        "bannerBodyText",
        "notification.title",
        "notification.body",
    ):
        assert forbidden not in combined_js, (
            f"Forbidden token/HTTP/PII/legacy ref {forbidden!r} in mypai@mypai JS"
        )


def test_gnome_extension_pure_helpers_via_node() -> None:
    """Execute the extension's pure JS geometry, RAM/VRAM, call-detector & non-PII helpers under Node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    js_text = (EXT_DIR / "runtime.js").read_text(encoding="utf-8")
    pure_body = js_text.split("// Pure helper block (unit-tested offline under Node.js)", 1)[
        1
    ].split("// End pure helper block", 1)[0]
    preamble = (
        "const DEFAULT_HEIGHT_RATIO = 1.0;\n"
        "const MIN_HEIGHT_RATIO = 0.40;\n"
        "const MAX_HEIGHT_RATIO = 1.0;\n"
        "const LED_COLORS = ['indigo', 'rose', 'amber', 'emerald', 'slate', 'neutral'];\n"
        "const PANEL_POSITIONS = ['left', 'center', 'right'];\n"
        "const CONSOLE_MODES = ['half', 'full'];\n"
        "const HALF_CONSOLE_POSITIONS = ['left', 'center', 'right'];\n"
        "const DROPDOWN_APP_ID = 'org.mypai.Console';\n"
        "const BAUCHBINDE_MIN_DURATION_MS = 1000;\n"
        "const BAUCHBINDE_MAX_DURATION_MS = 60000;\n"
        "const BAUCHBINDE_DEFAULT_DURATION_MS = 6000;\n"
        "const BAUCHBINDE_LEVELS = ['info', 'success', 'warning', 'urgent'];\n"
        "const GIB = 1024 * 1024 * 1024;\n"
        "const WHOLE_DISK_RE = /^(?:nvme\\d+n\\d+|sd[a-z]+|vd[a-z]+|hd[a-z]+|mmcblk\\d+)$/;\n"
        "const IGNORED_NET_PREFIXES = ['lo', 'veth', 'docker', 'br-', 'virbr'];\n"
    )

    test_script = (
        preamble
        + pure_body
        + """
const assert = await import('node:assert/strict');

// 1. Half (50% left / middle 25-75% / right) and Full (100%) console geometry
const half = computeConsoleGeometry({x: 0, y: 0, width: 2560, height: 1440}, 32, 'half', 1.0);
assert.equal(half.x, 1280);
assert.equal(half.y, 32);
assert.equal(half.width, 1280);
assert.equal(half.height, 1408);
assert.equal(half.mode, 'half');
assert.equal(half.halfPosition, 'right');

const halfLeft = computeConsoleGeometry({x: 0, y: 0, width: 2560, height: 1440}, 32, 'half', 1.0, 'left');
assert.equal(halfLeft.x, 0);
assert.equal(halfLeft.width, 1280);
assert.equal(halfLeft.halfPosition, 'left');

const halfMid = computeConsoleGeometry({x: 0, y: 0, width: 2560, height: 1440}, 32, 'half', 1.0, 'center');
assert.equal(halfMid.x, 640);
assert.equal(halfMid.width, 1280);
assert.equal(halfMid.halfPosition, 'center');

const mons = [{x: 0, y: 0, width: 1920, height: 1080}, {x: 1920, y: 0, width: 2560, height: 1440}];
assert.equal(selectConsoleMonitor(mons, 1, 0, 'half', 'left').x, 0);
assert.equal(selectConsoleMonitor(mons, 1, 0, 'half', 'center').x, 1920);
assert.equal(selectConsoleMonitor(mons, 0, 0, 'half', 'right').x, 1920);

const full = computeConsoleGeometry({x: 1920, y: 0, width: 2560, height: 1440}, 32, 'full', 1.0);
assert.equal(full.x, 1920);
assert.equal(full.y, 32);
assert.equal(full.width, 2560);
assert.equal(full.height, 1408);
assert.equal(full.mode, 'full');

// 2. Inverse remaining-% color ramp
assert.equal(classifyRemainingPercent(55), 'calm');
assert.equal(classifyRemainingPercent(30.1), 'calm');
assert.equal(classifyRemainingPercent(25), 'amber');
assert.equal(classifyRemainingPercent(15), 'amber');
assert.equal(classifyRemainingPercent(10), 'rose');
assert.equal(classifyRemainingPercent(4.2), 'rose');

// 3. Reclaimable-free RAM = MemAvailable + max(0, arc.size - arc.c_min)
const meminfo = 'MemTotal:       67108864 kB\\nMemAvailable:   16777216 kB\\n';
const arcstats = 'size 4 21474836480\\nc_min 4 4294967296\\n';
const ramWithZfs = computeReclaimableRam(meminfo, arcstats);
assert.equal(ramWithZfs.zfsPresent, true);
assert.equal(ramWithZfs.freeGib, 32);
assert.equal(ramWithZfs.remainingPct, 50);
assert.equal(ramWithZfs.colorClass, 'calm');

const ramNoZfs = computeReclaimableRam(meminfo, null);
assert.equal(ramNoZfs.zfsPresent, false);
assert.equal(ramNoZfs.freeGib, 16);
assert.equal(ramNoZfs.remainingPct, 25);
assert.equal(ramNoZfs.colorClass, 'amber');

// 4. GPU remaining GiB & rose alert when <=10%
const dgpuLow = computeGpuRemaining(22 * GIB, 24 * GIB);
assert.equal(dgpuLow.remainingGib, 2);
assert.equal(dgpuLow.colorClass, 'rose');

// 5. Strictly non-PII GSConnect incoming-call detector
assert.equal(isGsConnectCallNotification('org.gnome.Shell.Extensions.GSConnect', ['muteCall']), true);
assert.equal(isGsConnectCallNotification('org.gnome.Shell.Extensions.GSConnect', ['reply']), false);
assert.equal(isGsConnectCallNotification('org.mozilla.firefox', ['muteCall']), false);

// 6. Strictly non-PII indicator state allowlist
const clean = normalizeIndicatorState({
    led_color: 'indigo',
    ap_count: 3,
    ak_count: 2,
    in_count: 4,
    urgent_count: 1,
    tok_per_sec: 94.3,
    active_agents: 2,
    routing_mode: 'mobile',
    mic_mode: 'voice_note',
    secret_title: 'PRIVATE_PII',
    token: 'SECRET_TOKEN',
    caller_name: 'DO_NOT_LEAK',
});
assert.equal(clean.led_color, 'indigo');
assert.equal(clean.ap_count, 3);
assert.equal(clean.ak_count, 2);
assert.equal(clean.tok_per_sec, 94.3);
assert.equal(clean.active_agents, 2);
assert.equal('secret_title' in clean, false);
assert.equal('token' in clean, false);
assert.equal('caller_name' in clean, false);

// 7. Fixed-width non-jittering myinfo formatters (exact gnome-extension-myinfo widths, clamped <= 99%)
for (const pct of [null, 0, 5, 14, 99, 100, 120]) {
    const out = formatFixedPercent(pct);
    assert.equal(out.length, 3, `pct ${pct} must be 3 chars`);
    assert.ok(!out.includes('100'), `pct ${pct} must never display 100%`);
}
assert.equal(formatFixedPercent(100), '99%');
assert.equal(formatFixedPercent(99.6), '99%');

const statPrev = parseProcStatCpu('cpu  100 0 0 900 0 0 0 0\\ncpu0 50 0 0 450 0 0 0 0\\ncpu1 50 0 0 450 0 0 0 0\\n');
const statCurr = parseProcStatCpu('cpu  200 0 0 1000 0 0 0 0\\ncpu0 150 0 0 450 0 0 0 0\\ncpu1 50 0 0 550 0 0 0 0\\n');
const cpuStats = computeCpuDeltaStats(statPrev, statCurr);
assert.equal(cpuStats.totalPercent, 50);
assert.equal(cpuStats.maxCorePercent, 99);

for (const tc of [null, 0, 9, 32, 99, 110]) {
    assert.equal(formatFixedTemp(tc).length, 3, `temp ${tc} must be 3 chars`);
}
for (const b of [null, 0, 512 * 1024, 1.6 * 1024 * 1024, 600 * 1024 * 1024, 1.6 * GIB, 26 * GIB, 120 * GIB]) {
    assert.equal(formatFixedMemBytes(b).length, 4, `mem ${b} must be 4 chars`);
}
for (const bps of [null, 0, 100, 3200, 74000, 5.5 * 1024 * 1024, 500 * 1024 * 1024, 2.3 * GIB]) {
    assert.equal(formatFixedSpeed(bps).length, 4, `speed ${bps} must be 4 chars`);
}
const mk = buildMyInfoMarkup({
    cpuPercent: 5,
    cpuMaxCorePercent: 14,
    cpuTempC: 45,
    ram: ramWithZfs,
    igpu: {busyPercent: 100, tempC: 32, remainingBytes: 7.2 * GIB, colorClass: 'amber'},
    dgpu: {busyPercent: 0, tempC: 38, remainingBytes: 600 * 1024 * 1024, colorClass: 'rose'},
    netRxBps: 3200,
    netTxBps: 74000,
    diskReadBps: 70000,
    diskWriteBps: 5.5 * 1024 * 1024,
});
assert.ok(mk.cpuMarkup.includes(' 5% / 14% |  32g | 45°'));
assert.ok(mk.igpuMarkup.includes('99%') && !mk.igpuMarkup.includes('100%') && mk.igpuMarkup.includes('#f97316'));
assert.ok(mk.dgpuMarkup.includes(' 0%') && mk.dgpuMarkup.includes('600m') && mk.dgpuMarkup.includes('#ef4444'));
assert.ok(mk.netMarkup.includes('#22c55e'));
assert.ok(mk.diskMarkup.includes('#3b82f6') && mk.diskMarkup.includes('#22c55e'));

// 8. Bauchbinde pure helpers (payload normalization, line parser, pause rules, lower-third geometry)
const bn = normalizeBauchbindePayload({
    text: '  Headache\\nlogged  ',
    title: 'BioFeedback',
    level: 'SUCCESS',
    duration_ms: 4500,
    source: 'voice_note',
});
assert.equal(bn.text, 'Headache logged');
assert.equal(bn.title, 'BioFeedback');
assert.equal(bn.level, 'success');
assert.equal(bn.durationMs, 4500);
assert.equal(bn.source, 'voice_note');

const bnClamp = normalizeBauchbindePayload({text: 'Hi', level: 'invalid', duration_ms: 200});
assert.equal(bnClamp.level, 'info');
assert.equal(bnClamp.durationMs, 1000);

const lines = parseBauchbindeLines('# comment\\n\\n  Stay hydrated  \\nFocus on one task\\n');
assert.deepEqual(lines, ['Stay hydrated', 'Focus on one task']);

assert.equal(shouldPauseBauchbinde({enabled: true, isLocked: false, dnd: false, phoneCallActive: false, hasFullscreen: false}), false);
assert.equal(shouldPauseBauchbinde({enabled: false}), true);
assert.equal(shouldPauseBauchbinde({enabled: true, dnd: true}), true);
assert.equal(shouldPauseBauchbinde({enabled: true, phoneCallActive: true}), true);
assert.equal(shouldPauseBauchbinde({enabled: true, hasFullscreen: true}), true);
assert.equal(shouldPauseBauchbinde({enabled: true, isLocked: true}), true);

const bGeom = computeBauchbindeGeometry({x: 0, y: 0, width: 1920, height: 1080}, 480, 64, 56);
assert.equal(bGeom.x, 720);
assert.equal(bGeom.y, 960);
assert.equal(bGeom.enterOffsetY, 24);
assert.equal(bGeom.exitOffsetY, 18);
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
