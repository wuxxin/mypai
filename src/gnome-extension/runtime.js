import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const CONSOLE_APP_ID = 'org.mypai.Console';
const CONSOLE_BUS_NAME = 'org.mypai.Console';
const CONSOLE_OBJECT_PATH = '/org/mypai/Console';
const CONSOLE_INTERFACE = 'org.mypai.Console';

const BRIDGE_BUS_NAME = 'org.mypai.DesktopBridge';
const BRIDGE_OBJECT_PATH = '/org/mypai/DesktopBridge';
const BRIDGE_INTERFACE = 'org.mypai.DesktopBridge';

const SHELL_DBUS_PATH = '/org/mypai/Shell';
const SHELL_DBUS_INTERFACE = 'org.mypai.Shell';

const DEFAULT_HEIGHT_RATIO = 1.0;
const MIN_HEIGHT_RATIO = 0.40;
const MAX_HEIGHT_RATIO = 1.0;
const CONSOLE_ANIM_MS = 140;
const BAUCHBINDE_IN_MS = 250;
const BAUCHBINDE_OUT_MS = 350;
const BAUCHBINDE_MIN_DURATION_MS = 1000;
const BAUCHBINDE_MAX_DURATION_MS = 60000;
const BAUCHBINDE_DEFAULT_DURATION_MS = 6000;
const BAUCHBINDE_MAX_FILE_BYTES = 256 * 1024;
const BAUCHBINDE_LEVELS = ['info', 'success', 'warning', 'urgent'];

const LED_COLORS = ['indigo', 'rose', 'amber', 'emerald', 'slate', 'neutral'];
const MEM_COLOR_CLASSES = ['calm', 'amber', 'rose', 'neutral'];
const PANEL_POSITIONS = ['left', 'center', 'right'];
const CONSOLE_MODES = ['half', 'full'];
const HALF_CONSOLE_POSITIONS = ['left', 'center', 'right'];
const HALF_POSITION_SPECS = [
    ['left', 'Left', 'Half Position: Left (All Left)'],
    ['center', 'Middle', 'Half Position: Middle (25%–75%)'],
    ['right', 'Right', 'Half Position: Right (All Right)'],
];

const ROUTING_MODES = [
    ['auto', 'Auto', 'Routing: Auto'],
    ['desktop', 'Desk', 'Routing: Desktop'],
    ['mobile', 'Mob', 'Routing: Mobile'],
    ['dnd', 'DND', 'Routing: DND'],
];

const KEYBINDING_SPECS = [
    ['keybinding-console-toggle', 'toggleConsole'],
    ['keybinding-inbox-console', 'focusInbox'],
    ['keybinding-console-half-full', 'toggleHalfFull'],
    ['keybinding-capture-screen', 'captureScreen'],
    ['keybinding-dictation', 'toggleDictation'],
    ['keybinding-voice-note', 'toggleVoiceNote'],
    ['keybinding-voice-live', 'showVoiceLive'],
];

const BRIDGE_IFACE_XML = `
<node>
  <interface name="${BRIDGE_INTERFACE}">
    <method name="GetIndicatorState">
      <arg type="a{sv}" name="state" direction="out"/>
    </method>
    <method name="ToggleConsole">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="FocusConsole">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ToggleHalfFull">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="SetGeometryMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="SetRoutingMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ToggleDictation">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ToggleVoiceNote">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ShowVoiceLive">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="CaptureScreen">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="CaptureUiWish">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="OpenFullBrowser">
      <arg type="s" name="route" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ReportPhoneCallState">
      <arg type="b" name="active" direction="in"/>
      <arg type="s" name="call_state" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ShowBanner">
      <arg type="s" name="text" direction="in"/>
      <arg type="s" name="title" direction="in"/>
      <arg type="s" name="level" direction="in"/>
      <arg type="u" name="duration_ms" direction="in"/>
      <arg type="s" name="source" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <signal name="IndicatorStateChanged">
      <arg type="a{sv}" name="state"/>
    </signal>
    <signal name="BannerTriggered">
      <arg type="s" name="text"/>
      <arg type="s" name="title"/>
      <arg type="s" name="level"/>
      <arg type="u" name="duration_ms"/>
      <arg type="s" name="source"/>
    </signal>
  </interface>
</node>
`;

const CONSOLE_IFACE_XML = `
<node>
  <interface name="${CONSOLE_INTERFACE}">
    <method name="Toggle">
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="Show">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="FocusConsole">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="ToggleHalfFull">
      <arg type="s" name="mode" direction="out"/>
    </method>
    <method name="SetGeometryMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="s" name="active_mode" direction="out"/>
    </method>
    <signal name="GeometryModeChanged">
      <arg type="s" name="mode"/>
    </signal>
  </interface>
</node>
`;

const SHELL_IFACE_XML = `
<node>
  <interface name="${SHELL_DBUS_INTERFACE}">
    <method name="ToggleHalfFull">
      <arg type="s" name="mode" direction="out"/>
    </method>
    <method name="SetGeometryMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="s" name="active_mode" direction="out"/>
    </method>
    <method name="ToggleConsole">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="FocusConsole">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="GetGeometryMode">
      <arg type="s" name="mode" direction="out"/>
    </method>
    <method name="ShowBanner">
      <arg type="s" name="text" direction="in"/>
      <arg type="s" name="title" direction="in"/>
      <arg type="s" name="level" direction="in"/>
      <arg type="u" name="duration_ms" direction="in"/>
      <arg type="s" name="source" direction="in"/>
      <arg type="b" name="displayed" direction="out"/>
    </method>
    <method name="HideBanner">
      <arg type="b" name="ok" direction="out"/>
    </method>
  </interface>
</node>
`;

const BridgeProxy = Gio.DBusProxy.makeProxyWrapper(BRIDGE_IFACE_XML);
const ConsoleProxy = Gio.DBusProxy.makeProxyWrapper(CONSOLE_IFACE_XML);

const GIB = 1024 * 1024 * 1024;
const WHOLE_DISK_RE = /^(?:nvme\d+n\d+|sd[a-z]+|vd[a-z]+|hd[a-z]+|mmcblk\d+)$/;
const IGNORED_NET_PREFIXES = ['lo', 'veth', 'docker', 'br-', 'virbr'];

// Pure helper block (unit-tested offline under Node.js)

function clampHeightRatio(value) {
    const num = Number(value);
    if (!Number.isFinite(num))
        return DEFAULT_HEIGHT_RATIO;
    return Math.max(MIN_HEIGHT_RATIO, Math.min(MAX_HEIGHT_RATIO, num));
}

function normalizePanelPosition(value, fallback = 'right') {
    const norm = String(value ?? '').trim().toLowerCase();
    return PANEL_POSITIONS.includes(norm) ? norm : fallback;
}

function normalizeConsoleMode(value, fallback = 'half') {
    const norm = String(value ?? '').trim().toLowerCase();
    return CONSOLE_MODES.includes(norm) ? norm : fallback;
}

function normalizeHalfPosition(value, fallback = 'right') {
    const norm = String(value ?? '').trim().toLowerCase();
    return HALF_CONSOLE_POSITIONS.includes(norm) ? norm : fallback;
}

function classifyRemainingPercent(remainingPct) {
    if (remainingPct === null || remainingPct === undefined)
        return 'neutral';
    const pct = Number(remainingPct);
    if (!Number.isFinite(pct))
        return 'neutral';
    if (pct <= 10.0)
        return 'rose';
    if (pct <= 30.0)
        return 'amber';
    return 'calm';
}

function parseMeminfo(text) {
    let memTotalBytes = 0;
    let memAvailableBytes = 0;
    let hasAvailable = false;
    let memFreeBytes = 0;
    for (const rawLine of String(text ?? '').split('\n')) {
        const line = rawLine.trim();
        if (!line)
            continue;
        const m = /^([A-Za-z0-9_()]+):\s+(\d+)/.exec(line);
        if (!m)
            continue;
        const key = m[1];
        const bytes = Number(m[2]) * 1024;
        if (key === 'MemTotal') {
            memTotalBytes = bytes;
        } else if (key === 'MemAvailable') {
            memAvailableBytes = bytes;
            hasAvailable = true;
        } else if (key === 'MemFree') {
            memFreeBytes = bytes;
        }
    }
    if (!hasAvailable)
        memAvailableBytes = memFreeBytes;
    return {memTotalBytes, memAvailableBytes};
}

function parseZfsArcstats(text) {
    if (!text)
        return {present: false, sizeBytes: 0, cMinBytes: 0, reclaimableBytes: 0};
    let sizeBytes = 0;
    let cMinBytes = 0;
    let foundSize = false;
    for (const rawLine of String(text).split('\n')) {
        const parts = rawLine.trim().split(/\s+/);
        if (parts.length < 3)
            continue;
        if (parts[0] === 'size') {
            sizeBytes = Math.max(0, Number(parts[2]) || 0);
            foundSize = true;
        } else if (parts[0] === 'c_min') {
            cMinBytes = Math.max(0, Number(parts[2]) || 0);
        }
    }
    if (!foundSize)
        return {present: false, sizeBytes: 0, cMinBytes: 0, reclaimableBytes: 0};
    return {
        present: true,
        sizeBytes,
        cMinBytes,
        reclaimableBytes: Math.max(0, sizeBytes - cMinBytes),
    };
}

function computeReclaimableRam(meminfoText, arcstatsText = null) {
    const {memTotalBytes, memAvailableBytes} = parseMeminfo(meminfoText);
    const arc = parseZfsArcstats(arcstatsText);
    const rawFree = memAvailableBytes + arc.reclaimableBytes;
    const freeBytes = memTotalBytes > 0 ? Math.min(memTotalBytes, rawFree) : rawFree;
    const remainingPct = memTotalBytes > 0
        ? Math.round((freeBytes / memTotalBytes) * 1000) / 10
        : null;
    return {
        totalBytes: memTotalBytes,
        availableBytes: memAvailableBytes,
        zfsPresent: arc.present,
        zfsReclaimableBytes: arc.reclaimableBytes,
        freeBytes,
        freeGib: Math.round((freeBytes / GIB) * 100) / 100,
        totalGib: Math.round((memTotalBytes / GIB) * 100) / 100,
        remainingPct,
        colorClass: classifyRemainingPercent(remainingPct),
    };
}

function computeGpuRemaining(usedBytes, totalBytes) {
    const total = Number(totalBytes);
    const used = Number(usedBytes);
    if (!Number.isFinite(total) || total <= 0 || !Number.isFinite(used) || used < 0) {
        return {
            remainingBytes: null,
            remainingGib: null,
            totalGib: null,
            remainingPct: null,
            colorClass: 'neutral',
        };
    }
    const remainingBytes = Math.max(0, total - used);
    const remainingPct = Math.round((remainingBytes / total) * 1000) / 10;
    return {
        remainingBytes,
        remainingGib: Math.round((remainingBytes / GIB) * 100) / 100,
        totalGib: Math.round((total / GIB) * 100) / 100,
        remainingPct,
        colorClass: classifyRemainingPercent(remainingPct),
    };
}

function parseProcStatCpu(text) {
    let agg = null;
    const cores = {};
    for (const rawLine of String(text ?? '').split('\n')) {
        const m = /^(cpu\d*)\s+(.+)$/.exec(rawLine.trim());
        if (!m)
            continue;
        const key = m[1];
        const parts = m[2].trim().split(/\s+/).map(Number);
        if (parts.length < 4 || parts.some(n => !Number.isFinite(n)))
            continue;
        const idle = (parts[3] || 0) + (parts[4] || 0);
        const total = parts.reduce((acc, n) => acc + n, 0);
        if (key === 'cpu')
            agg = {total, idle};
        else
            cores[key] = {total, idle};
    }
    if (!agg)
        return null;
    return {...agg, cores};
}

function _deltaBusyPercent(prevSample, currSample) {
    if (!prevSample || !currSample)
        return null;
    const dTotal = currSample.total - prevSample.total;
    const dIdle = currSample.idle - prevSample.idle;
    if (dTotal <= 0)
        return 0;
    const busy = Math.max(0, Math.min(dTotal, dTotal - Math.max(0, dIdle)));
    return Math.min(99, Math.round((busy / dTotal) * 100));
}

function computeCpuDeltaPercent(prev, curr) {
    return _deltaBusyPercent(prev, curr);
}

function computeCpuDeltaStats(prev, curr) {
    const totalPercent = _deltaBusyPercent(prev, curr);
    if (totalPercent === null)
        return {totalPercent: null, maxCorePercent: null};
    const prevCores = prev?.cores ?? {};
    const currCores = curr?.cores ?? {};
    let maxCore = null;
    for (const [coreKey, currCore] of Object.entries(currCores)) {
        const prevCore = prevCores[coreKey];
        if (!prevCore)
            continue;
        const pct = _deltaBusyPercent(prevCore, currCore);
        if (pct !== null && (maxCore === null || pct > maxCore))
            maxCore = pct;
    }
    return {
        totalPercent,
        maxCorePercent: maxCore !== null ? Math.min(99, maxCore) : totalPercent,
    };
}

function parseProcNetDev(text) {
    let rxBytes = 0;
    let txBytes = 0;
    for (const rawLine of String(text ?? '').split('\n')) {
        const idx = rawLine.indexOf(':');
        if (idx < 0)
            continue;
        const iface = rawLine.slice(0, idx).trim();
        if (!iface || IGNORED_NET_PREFIXES.some(pfx => iface === pfx || iface.startsWith(pfx)))
            continue;
        const fields = rawLine.slice(idx + 1).trim().split(/\s+/);
        if (fields.length < 9)
            continue;
        const rx = Number(fields[0]);
        const tx = Number(fields[8]);
        if (Number.isFinite(rx) && rx >= 0)
            rxBytes += rx;
        if (Number.isFinite(tx) && tx >= 0)
            txBytes += tx;
    }
    return {rxBytes, txBytes};
}

function parseProcDiskstats(text) {
    let readBytes = 0;
    let writeBytes = 0;
    for (const rawLine of String(text ?? '').split('\n')) {
        const fields = rawLine.trim().split(/\s+/);
        if (fields.length < 10)
            continue;
        const devName = fields[2];
        if (!WHOLE_DISK_RE.test(devName))
            continue;
        const sectorsRead = Number(fields[5]);
        const sectorsWritten = Number(fields[9]);
        if (Number.isFinite(sectorsRead) && sectorsRead >= 0)
            readBytes += sectorsRead * 512;
        if (Number.isFinite(sectorsWritten) && sectorsWritten >= 0)
            writeBytes += sectorsWritten * 512;
    }
    return {readBytes, writeBytes};
}

function formatCompactGiB(gib) {
    if (gib === null || gib === undefined || !Number.isFinite(Number(gib)))
        return ' ??g';
    return formatFixedMemBytes(Math.max(0, Number(gib)) * GIB);
}

function formatFixedPercent(pct) {
    // Always exactly 3 chars: " 0%".."99%" or " ?%" (matches gnome-extension-myinfo)
    if (pct === null || pct === undefined || !Number.isFinite(Number(pct)))
        return ' ?%';
    const clamped = Math.max(0, Math.min(99, Math.round(Number(pct))));
    return `${String(clamped).padStart(2, ' ')}%`;
}

function formatFixedTemp(tempC) {
    // Always exactly 3 chars: "32°", " 9°", "??°" (matches gnome-extension-myinfo)
    if (tempC === null || tempC === undefined || !Number.isFinite(Number(tempC)) || Number(tempC) <= 0)
        return '??°';
    const clamped = Math.max(0, Math.min(99, Math.round(Number(tempC))));
    return `${String(clamped).padStart(2, ' ')}°`;
}

function formatFixedMemBytes(bytesVal) {
    // Always exactly 4 chars: "600m", "1.6g", " 26g", "120g", " ??g" (zero horizontal jitter)
    if (bytesVal === null || bytesVal === undefined || !Number.isFinite(Number(bytesVal)))
        return ' ??g';
    const mb = Math.max(0, Number(bytesVal)) / (1024 * 1024);
    if (mb < 999.5) {
        if (mb < 9.95)
            return `${mb.toFixed(1).padStart(3, ' ')}m`;
        if (mb < 99.5)
            return ` ${String(Math.round(mb)).padStart(2, ' ')}m`;
        return `${String(Math.round(mb)).padStart(3, ' ')}m`;
    }
    const gb = mb / 1024;
    if (gb < 9.95)
        return `${gb.toFixed(1).padStart(3, ' ')}g`;
    if (gb < 99.5)
        return ` ${String(Math.round(gb)).padStart(2, ' ')}g`;
    return `${String(Math.round(gb)).padStart(3, ' ')}g`;
}

function formatFixedSpeed(bytesPerSec) {
    // Always exactly 4 chars: "  0k", "  1k", "3.2k", " 74k", "5.5m", "500m", "1.2g"
    if (bytesPerSec === null || bytesPerSec === undefined || !Number.isFinite(Number(bytesPerSec)))
        return '  ?k';
    const bps = Number(bytesPerSec);
    if (bps <= 0)
        return '  0k';
    const kb = bps / 1024;
    if (kb < 1.0)
        return '  1k';
    if (kb < 9.95)
        return `${kb.toFixed(1).padStart(3, ' ')}k`;
    if (kb < 99.5)
        return ` ${String(Math.round(kb)).padStart(2, ' ')}k`;
    const mb = kb / 1024;
    if (mb < 9.95)
        return `${mb.toFixed(1).padStart(3, ' ')}m`;
    if (mb < 99.5)
        return ` ${String(Math.round(mb)).padStart(2, ' ')}m`;
    if (mb < 999.5)
        return `${String(Math.round(mb)).padStart(3, ' ')}m`;
    const gb = mb / 1024;
    if (gb < 9.95)
        return `${gb.toFixed(1).padStart(3, ' ')}g`;
    if (gb < 99.5)
        return ` ${String(Math.round(gb)).padStart(2, ' ')}g`;
    return `${String(Math.round(gb)).padStart(3, ' ')}g`;
}

function formatByteRate(bytesPerSec) {
    return formatFixedSpeed(bytesPerSec);
}

function colorizeMarkup(text, hexColor) {
    return `<span foreground="${hexColor}">${text}</span>`;
}

function colorizeUtil(pct, text, warnThresh = 80, heavyThresh = 95) {
    if (pct === null || pct === undefined || !Number.isFinite(Number(pct)))
        return text;
    if (Number(pct) >= heavyThresh)
        return colorizeMarkup(text, '#ef4444');
    if (Number(pct) >= warnThresh)
        return colorizeMarkup(text, '#f97316');
    return text;
}

function colorizeTemp(tempC, text, warnThresh = 60, heavyThresh = 90) {
    if (tempC === null || tempC === undefined || !Number.isFinite(Number(tempC)) || Number(tempC) <= 0)
        return text;
    if (Number(tempC) >= heavyThresh)
        return colorizeMarkup(text, '#ef4444');
    if (Number(tempC) >= warnThresh)
        return colorizeMarkup(text, '#f97316');
    return text;
}

function colorizeRemainingMem(colorClass, text) {
    if (colorClass === 'rose')
        return colorizeMarkup(text, '#ef4444');
    if (colorClass === 'amber')
        return colorizeMarkup(text, '#f97316');
    return text;
}

function colorizeSpeedUnit(text) {
    if (text.endsWith('m'))
        return colorizeMarkup(text, '#f97316');
    if (text.endsWith('g'))
        return colorizeMarkup(text, '#af52de');
    return text;
}

function buildMyInfoMarkup(metrics) {
    const cpuPct = metrics?.cpuPercent ?? null;
    const cpuMaxPct = metrics?.cpuMaxCorePercent ?? cpuPct;
    const cpuStr = colorizeUtil(cpuPct, formatFixedPercent(cpuPct), 80, 95);
    const cpuMaxStr = colorizeUtil(cpuMaxPct, formatFixedPercent(cpuMaxPct), 80, 95);
    const ram = metrics?.ram ?? {};
    const ramBytes = ram.freeBytes !== undefined ? ram.freeBytes : (ram.freeGib !== undefined ? ram.freeGib * GIB : null);
    const ramStr = colorizeRemainingMem(ram.colorClass ?? 'neutral', formatFixedMemBytes(ramBytes));
    const cpuTempC = metrics?.cpuTempC ?? null;
    const cpuTempStr = colorizeTemp(cpuTempC, formatFixedTemp(cpuTempC), 60, 90);
    const cpuMarkup = `<span face="monospace">${cpuStr} / ${cpuMaxStr} | ${ramStr} | ${cpuTempStr}</span>`;

    const igpu = metrics?.igpu ?? null;
    const igpuMarkup = igpu
        ? `<span face="monospace">${colorizeUtil(igpu.busyPercent, formatFixedPercent(igpu.busyPercent), 80, 95)} | ${colorizeRemainingMem(igpu.colorClass, formatFixedMemBytes(igpu.remainingBytes))} | ${colorizeTemp(igpu.tempC, formatFixedTemp(igpu.tempC), 60, 90)}</span>`
        : null;

    const dgpu = metrics?.dgpu ?? null;
    const dgpuMarkup = dgpu
        ? `<span face="monospace">${colorizeUtil(dgpu.busyPercent, formatFixedPercent(dgpu.busyPercent), 80, 95)} | ${colorizeRemainingMem(dgpu.colorClass, formatFixedMemBytes(dgpu.remainingBytes))} | ${colorizeTemp(dgpu.tempC, formatFixedTemp(dgpu.tempC), 95, 109)}</span>`
        : null;

    const netRx = colorizeSpeedUnit(formatFixedSpeed(metrics?.netRxBps ?? 0));
    const netTx = colorizeSpeedUnit(formatFixedSpeed(metrics?.netTxBps ?? 0));
    const netMarkup = `<span face="monospace">${netRx}<span foreground="#22c55e">▼</span> ${netTx}<span foreground="#22c55e">▲</span></span>`;

    const diskWrite = colorizeSpeedUnit(formatFixedSpeed(metrics?.diskWriteBps ?? 0));
    const diskRead = colorizeSpeedUnit(formatFixedSpeed(metrics?.diskReadBps ?? 0));
    const diskMarkup = `<span face="monospace">${diskWrite}<span foreground="#3b82f6">▼</span> ${diskRead}<span foreground="#22c55e">▲</span></span>`;

    return {cpuMarkup, igpuMarkup, dgpuMarkup, netMarkup, diskMarkup};
}

function isConsoleWindow(metaWindow) {
    if (!metaWindow)
        return false;
    const appId = (metaWindow.get_gtk_application_id?.() ?? '').trim();
    if (appId === CONSOLE_APP_ID)
        return true;
    const wmClass = (metaWindow.get_wm_class?.() ?? '').trim();
    const wmInst = (metaWindow.get_wm_class_instance?.() ?? '').trim();
    return wmClass === CONSOLE_APP_ID || wmInst === CONSOLE_APP_ID;
}

function selectConsoleMonitor(
    monitors,
    currentIdx,
    primaryIdx = 0,
    mode = 'half',
    halfPosition = 'right'
) {
    if (!Array.isArray(monitors) || monitors.length === 0)
        return null;
    const effMode = normalizeConsoleMode(mode, 'half');
    const effHalfPos = normalizeHalfPosition(halfPosition, 'right');
    if (effMode === 'half' && effHalfPos === 'left') {
        return monitors.reduce((best, mon) => {
            if (!best)
                return mon;
            if (mon.x < best.x)
                return mon;
            if (mon.x === best.x && mon.y < best.y)
                return mon;
            return best;
        }, null);
    }
    if (effMode === 'half' && effHalfPos === 'right') {
        return monitors.reduce((best, mon) => {
            if (!best)
                return mon;
            const monRight = mon.x + mon.width;
            const bestRight = best.x + best.width;
            if (monRight > bestRight)
                return mon;
            if (monRight === bestRight && mon.y < best.y)
                return mon;
            return best;
        }, null);
    }
    return monitors[currentIdx] ?? monitors[primaryIdx] ?? monitors[0];
}

function computeConsoleGeometry(
    monitor,
    panelHeight,
    mode = 'half',
    heightRatio = DEFAULT_HEIGHT_RATIO,
    halfPosition = 'right'
) {
    const ratio = clampHeightRatio(heightRatio);
    const effMode = normalizeConsoleMode(mode, 'half');
    const effHalfPos = normalizeHalfPosition(halfPosition, 'right');
    const effPanel = Math.max(0, Math.round(panelHeight ?? 0));
    const usableHeight = Math.max(240, monitor.height - effPanel);
    const height = Math.max(240, Math.min(usableHeight, Math.round(usableHeight * ratio)));
    if (effMode === 'half') {
        const halfWidth = Math.max(320, Math.round(monitor.width * 0.5));
        let x;
        if (effHalfPos === 'left')
            x = monitor.x;
        else if (effHalfPos === 'center')
            x = monitor.x + Math.round((monitor.width - halfWidth) * 0.5);
        else
            x = monitor.x + (monitor.width - halfWidth);
        return {
            x,
            y: monitor.y + effPanel,
            width: halfWidth,
            height,
            mode: 'half',
            halfPosition: effHalfPos,
        };
    }
    return {
        x: monitor.x,
        y: monitor.y + effPanel,
        width: monitor.width,
        height,
        mode: 'full',
        halfPosition: effHalfPos,
    };
}

function isGsConnectCallNotification(sourceId, actionIds) {
    // Strictly non-PII: inspects ONLY source/app ID and action ID strings.
    // NEVER inspects notification titles, bodies, caller names, or phone numbers.
    const normSource = String(sourceId ?? '').trim().toLowerCase();
    if (!normSource.includes('gsconnect'))
        return false;
    if (!Array.isArray(actionIds))
        return false;
    for (const rawId of actionIds) {
        const clean = String(rawId ?? '').trim().toLowerCase();
        if (clean === 'mutecall' || clean === 'mute-call' || clean.endsWith('.mutecall'))
            return true;
    }
    return false;
}

function normalizeIndicatorState(rawDict) {
    // Strictly non-PII allowlist: zero message text, titles, sender names, caller info, or tokens.
    const raw = rawDict ?? {};
    const unwrap = key => {
        const val = raw[key];
        if (val && typeof val.deepUnpack === 'function')
            return val.deepUnpack();
        if (val && typeof val.unpack === 'function')
            return val.unpack();
        return val;
    };

    const colorRaw = String(unwrap('led_color') ?? unwrap('color') ?? 'slate').toLowerCase();
    const ledColor = LED_COLORS.includes(colorRaw) ? colorRaw : 'slate';
    const routingRaw = String(unwrap('routing_mode') ?? 'auto').toLowerCase();
    const routingMode = ['auto', 'desktop', 'mobile', 'dnd'].includes(routingRaw)
        ? routingRaw
        : 'auto';
    const micRaw = String(unwrap('mic_mode') ?? 'idle').toLowerCase();
    const callRaw = String(unwrap('call_state') ?? 'idle').toLowerCase();
    const callState = ['idle', 'ringing', 'talking'].includes(callRaw) ? callRaw : 'idle';
    const rawTok = Number(unwrap('tok_per_sec') ?? 0);
    const tokPerSec = Number.isFinite(rawTok) && rawTok > 0 ? Math.round(rawTok * 10) / 10 : 0;

    return {
        led_color: ledColor,
        ap_count: Math.max(0, Number(unwrap('ap_count') ?? 0) | 0),
        ak_count: Math.max(0, Number(unwrap('ak_count') ?? 0) | 0),
        in_count: Math.max(0, Number(unwrap('in_count') ?? 0) | 0),
        attention_count: Math.max(0, Number(unwrap('attention_count') ?? 0) | 0),
        urgent_count: Math.max(0, Number(unwrap('urgent_count') ?? 0) | 0),
        tok_per_sec: tokPerSec,
        active_agents: Math.max(0, Number(unwrap('active_agents') ?? 0) | 0),
        routing_mode: routingMode,
        mic_mode: micRaw,
        working: Boolean(unwrap('working')),
        phone_call_active: Boolean(unwrap('phone_call_active')),
        call_state: callState,
    };
}

function formatCompactBadge(state) {
    const ap = Math.max(0, Number(state.ap_count ?? 0) | 0);
    const ak = Math.max(0, Number(state.ak_count ?? 0) | 0);
    const urgent = Math.max(0, Number(state.urgent_count ?? 0) | 0);
    const parts = [];
    if (ap > 0)
        parts.push(`${ap} AP`);
    if (ak > 0)
        parts.push(`${ak} AK`);
    if (parts.length === 0) {
        const pending = Math.max(0, Number(state.attention_count ?? 0) | 0);
        if (pending > 0)
            parts.push(`${pending}`);
    }
    if (urgent > 0)
        parts.push(`${urgent}⚡`);
    return parts.join(' · ');
}

function normalizeBauchbindePayload(raw, defaultDurationMs = BAUCHBINDE_DEFAULT_DURATION_MS) {
    const src = raw ?? {};
    const cleanLine = (val, maxLen) => String(val ?? '')
        .replace(/[\r\n\t\x00-\x1f]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim()
        .slice(0, maxLen);

    const text = cleanLine(src.text, 280);
    const title = cleanLine(src.title, 80);
    const source = cleanLine(src.source, 64);
    const rawLevel = String(src.level ?? 'info').trim().toLowerCase();
    const level = BAUCHBINDE_LEVELS.includes(rawLevel) ? rawLevel : 'info';
    const rawDur = Number(src.duration_ms ?? src.durationMs ?? defaultDurationMs);
    const fallbackDur = Number.isFinite(Number(defaultDurationMs))
        ? Number(defaultDurationMs)
        : BAUCHBINDE_DEFAULT_DURATION_MS;
    const effDur = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : fallbackDur;
    const durationMs = Math.max(
        BAUCHBINDE_MIN_DURATION_MS,
        Math.min(BAUCHBINDE_MAX_DURATION_MS, Math.round(effDur))
    );
    return {text, title, level, durationMs, source};
}

function parseBauchbindeLines(rawText) {
    if (!rawText)
        return [];
    const lines = [];
    for (const rawLine of String(rawText).split('\n')) {
        const cleaned = rawLine.replace(/[\r\t\x00-\x1f]+/g, ' ').trim();
        if (!cleaned || cleaned.startsWith('#'))
            continue;
        lines.push(cleaned.slice(0, 280));
    }
    return lines;
}

function shouldPauseBauchbinde(ctx) {
    const c = ctx ?? {};
    if (c.enabled === false)
        return true;
    if (c.isLocked === true)
        return true;
    if (c.dnd === true)
        return true;
    if (c.phoneCallActive === true)
        return true;
    if (c.hasFullscreen === true)
        return true;
    return false;
}

function computeBauchbindeGeometry(monitor, widthPx, heightPx, bottomMarginPx = 56) {
    const w = Math.max(160, Math.min(Math.round(widthPx || 420), Math.max(160, monitor.width - 48)));
    const h = Math.max(36, Math.round(heightPx || 56));
    const margin = Math.max(16, Math.round(bottomMarginPx ?? 56));
    const x = monitor.x + Math.round((monitor.width - w) * 0.5);
    const y = monitor.y + Math.max(16, monitor.height - h - margin);
    return {
        x,
        y,
        width: w,
        height: h,
        enterOffsetY: 24,
        exitOffsetY: 18,
    };
}

// End pure helper block

function readTextFileSync(path) {
    try {
        const [ok, bytes] = GLib.file_get_contents(path);
        if (!ok || !bytes)
            return null;
        return new TextDecoder('utf-8').decode(bytes);
    } catch (_err) {
        return null;
    }
}

function isSafePathUnderHome(candidatePath, homeDir) {
    if (typeof candidatePath !== 'string' || typeof homeDir !== 'string')
        return false;
    const home = homeDir.replace(/\/+$/, '');
    const clean = candidatePath.trim();
    if (!home || !clean || clean.includes('\0') || clean.includes('\n') || clean.includes('\r'))
        return false;
    const parts = clean.split('/');
    if (parts.includes('..'))
        return false;
    return clean.startsWith(`${home}/`) && clean.length > home.length + 1;
}

function readBauchbindeFileSync(path) {
    try {
        const homeDir = GLib.get_home_dir();
        if (!isSafePathUnderHome(path, homeDir))
            return null;
        const file = Gio.File.new_for_path(path);
        const linfo = file.query_info(
            'standard::is-symlink,standard::symlink-target',
            Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS,
            null
        );
        if (linfo?.get_is_symlink()) {
            const target = linfo.get_symlink_target();
            if (!target)
                return null;
            const resolved = GLib.canonicalize_filename(target, GLib.path_get_dirname(path));
            if (!isSafePathUnderHome(resolved, homeDir))
                return null;
        }
        const info = file.query_info(
            'standard::type,standard::size',
            Gio.FileQueryInfoFlags.NONE,
            null
        );
        if (!info || info.get_file_type() !== Gio.FileType.REGULAR)
            return null;
        const size = info.get_size();
        if (size < 0 || size > BAUCHBINDE_MAX_FILE_BYTES)
            return null;
        return readTextFileSync(path);
    } catch (_err) {
        return null;
    }
}

function readIntFileSync(path) {
    const text = readTextFileSync(path);
    if (text === null)
        return null;
    const n = Number(text.trim());
    return Number.isFinite(n) ? n : null;
}

function listDirNamesSync(path) {
    const names = [];
    try {
        const dir = Gio.File.new_for_path(path);
        const enumerator = dir.enumerate_children(
            'standard::name',
            Gio.FileQueryInfoFlags.NONE,
            null
        );
        let info;
        while ((info = enumerator.next_file(null)) !== null)
            names.push(info.get_name());
        enumerator.close(null);
    } catch (_err) {
        return [];
    }
    return names;
}

function readCpuTempCelsius() {
    const hwmonRoot = '/sys/class/hwmon';
    const preferred = new Set(['k10temp', 'coretemp', 'zenpower', 'cpu_thermal']);
    for (const hname of listDirNamesSync(hwmonRoot).sort()) {
        const hdir = `${hwmonRoot}/${hname}`;
        const drv = (readTextFileSync(`${hdir}/name`) ?? '').trim().toLowerCase();
        if (!preferred.has(drv))
            continue;
        let fallback = null;
        for (const fname of listDirNamesSync(hdir).sort()) {
            const m = /^temp(\d+)_label$/.exec(fname);
            if (!m)
                continue;
            const label = (readTextFileSync(`${hdir}/${fname}`) ?? '').trim().toLowerCase();
            const raw = readIntFileSync(`${hdir}/temp${m[1]}_input`);
            if (raw === null)
                continue;
            const deg = Math.round(raw / 1000);
            if (label === 'tctl' || label === 'tdie' || label === 'package id 0')
                return deg;
            if (fallback === null)
                fallback = deg;
        }
        if (fallback !== null)
            return fallback;
        const t1 = readIntFileSync(`${hdir}/temp1_input`);
        if (t1 !== null)
            return Math.round(t1 / 1000);
    }
    return null;
}

function readGpuTempCelsius(deviceDir) {
    const hwmonRoot = `${deviceDir}/hwmon`;
    for (const hname of listDirNamesSync(hwmonRoot).sort()) {
        const hdir = `${hwmonRoot}/${hname}`;
        const byLabel = new Map();
        for (const fname of listDirNamesSync(hdir).sort()) {
            const m = /^temp(\d+)_label$/.exec(fname);
            if (!m)
                continue;
            const label = (readTextFileSync(`${hdir}/${fname}`) ?? '').trim().toLowerCase();
            const raw = readIntFileSync(`${hdir}/temp${m[1]}_input`);
            if (raw === null)
                continue;
            byLabel.set(label, Math.round(raw / 1000));
        }
        for (const prio of ['edge', 'junction', 'mem']) {
            if (byLabel.has(prio))
                return byLabel.get(prio);
        }
        for (const val of byLabel.values())
            return val;
        const t1 = readIntFileSync(`${hdir}/temp1_input`);
        if (t1 !== null)
            return Math.round(t1 / 1000);
    }
    return null;
}

function collectDrmGpuMetrics() {
    const drmRoot = '/sys/class/drm';
    const out = {igpu: null, dgpu: null};
    const cards = listDirNamesSync(drmRoot)
        .filter(name => /^card\d+$/.test(name))
        .sort((a, b) => Number(a.slice(4)) - Number(b.slice(4)));

    const entries = [];
    for (const card of cards) {
        const devDir = `${drmRoot}/${card}/device`;
        const vendor = (readTextFileSync(`${devDir}/vendor`) ?? '').trim().toLowerCase();
        const device = (readTextFileSync(`${devDir}/device`) ?? '').trim().toLowerCase();
        const vramUsed = readIntFileSync(`${devDir}/mem_info_vram_used`);
        const vramTotal = readIntFileSync(`${devDir}/mem_info_vram_total`);
        const gttUsed = readIntFileSync(`${devDir}/mem_info_gtt_used`);
        const gttTotal = readIntFileSync(`${devDir}/mem_info_gtt_total`);
        const busy = readIntFileSync(`${devDir}/gpu_busy_percent`);
        const bootVga = readIntFileSync(`${devDir}/boot_vga`) ?? 0;
        if (!vendor && !device && vramTotal === null)
            continue;

        const memUsed = vramTotal && vramTotal > 0 ? vramUsed : gttUsed;
        const memTotal = vramTotal && vramTotal > 0 ? vramTotal : gttTotal;
        const rem = computeGpuRemaining(memUsed, memTotal);
        const tempC = readGpuTempCelsius(devDir);
        entries.push({
            card,
            bootVga,
            vramTotal: vramTotal ?? 0,
            busyPercent: busy,
            tempC,
            ...rem,
        });
    }

    if (entries.length === 1) {
        out.dgpu = {...entries[0], role: 'dgpu'};
    } else if (entries.length >= 2) {
        // Match gnome-extension-myinfo daemon.py auto-detection: boot_vga == 1 -> iGPU, else sort by VRAM
        const bootCards = entries.filter(e => e.bootVga === 1);
        let igpuEntry = null;
        let dgpuEntry = null;
        if (bootCards.length === 1) {
            igpuEntry = bootCards[0];
            dgpuEntry = entries.find(e => e.card !== igpuEntry.card) ?? null;
        } else {
            const byVram = [...entries].sort((a, b) => a.vramTotal - b.vramTotal);
            igpuEntry = byVram[0];
            dgpuEntry = byVram[byVram.length - 1];
        }
        if (igpuEntry)
            out.igpu = {...igpuEntry, role: 'igpu'};
        if (dgpuEntry && dgpuEntry.card !== igpuEntry?.card)
            out.dgpu = {...dgpuEntry, role: 'dgpu'};
    }
    return out;
}

function getPhysicalNetInterfaces() {
    const netRoot = '/sys/class/net';
    const phys = new Set();
    for (const iface of listDirNamesSync(netRoot)) {
        try {
            if (Gio.File.new_for_path(`${netRoot}/${iface}/device`).query_exists(null))
                phys.add(iface);
        } catch (_err) {
            // Ignore
        }
    }
    return phys;
}

function parseProcNetDevFiltered(text, allowedIfaces) {
    if (!allowedIfaces || allowedIfaces.size === 0)
        return parseProcNetDev(text);
    let rxBytes = 0;
    let txBytes = 0;
    for (const rawLine of String(text ?? '').split('\n')) {
        const idx = rawLine.indexOf(':');
        if (idx < 0)
            continue;
        const iface = rawLine.slice(0, idx).trim();
        if (!allowedIfaces.has(iface))
            continue;
        const fields = rawLine.slice(idx + 1).trim().split(/\s+/);
        if (fields.length < 9)
            continue;
        const rx = Number(fields[0]);
        const tx = Number(fields[8]);
        if (Number.isFinite(rx) && rx >= 0)
            rxBytes += rx;
        if (Number.isFinite(tx) && tx >= 0)
            txBytes += tx;
    }
    return {rxBytes, txBytes};
}

function setLabelMarkup(label, markup) {
    label.clutter_text.use_markup = true;
    label.clutter_text.set_markup(markup);
}

class MyInfoTopBarIndicator {
    constructor(button, actions) {
        this.actor = button;
        this.menu = button.menu;
        this.actor.add_style_class_name('mypai-myinfo-button');
        this._actions = actions;
        this._showNetDisk = true;

        const box = new St.BoxLayout({
            style_class: 'mypai-myinfo-box',
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._cpuIcon = new St.Icon({
            icon_name: 'cpu-symbolic',
            style_class: 'mypai-myinfo-icon mypai-myinfo-icon-first',
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._cpuLabel = new St.Label({
            style_class: 'mypai-myinfo-label',
            y_align: Clutter.ActorAlign.CENTER,
        });
        setLabelMarkup(this._cpuLabel, '<span face="monospace"> 0% /  0% |  ??g | ??°</span>');
        box.add_child(this._cpuIcon);
        box.add_child(this._cpuLabel);

        this._igpuIcon = new St.Icon({
            icon_name: 'video-single-display-symbolic',
            style_class: 'mypai-myinfo-icon',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        this._igpuLabel = new St.Label({
            style_class: 'mypai-myinfo-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        setLabelMarkup(this._igpuLabel, '<span face="monospace"> 0% |  ??g | ??°</span>');
        box.add_child(this._igpuIcon);
        box.add_child(this._igpuLabel);

        this._dgpuIcon = new St.Icon({
            icon_name: 'system-run-symbolic',
            style_class: 'mypai-myinfo-icon',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        this._dgpuLabel = new St.Label({
            style_class: 'mypai-myinfo-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        setLabelMarkup(this._dgpuLabel, '<span face="monospace"> 0% |  ??g | ??°</span>');
        box.add_child(this._dgpuIcon);
        box.add_child(this._dgpuLabel);

        this._netIcon = new St.Icon({
            icon_name: 'network-transmit-receive-symbolic',
            style_class: 'mypai-myinfo-icon',
            y_align: Clutter.ActorAlign.CENTER,
            visible: true,
        });
        this._netLabel = new St.Label({
            style_class: 'mypai-myinfo-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: true,
        });
        setLabelMarkup(
            this._netLabel,
            '<span face="monospace">  0k<span foreground="#22c55e">▼</span>   0k<span foreground="#22c55e">▲</span></span>'
        );
        box.add_child(this._netIcon);
        box.add_child(this._netLabel);

        this._diskIcon = new St.Icon({
            icon_name: 'drive-harddisk-symbolic',
            style_class: 'mypai-myinfo-icon',
            y_align: Clutter.ActorAlign.CENTER,
            visible: true,
        });
        this._diskLabel = new St.Label({
            style_class: 'mypai-myinfo-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: true,
        });
        setLabelMarkup(
            this._diskLabel,
            '<span face="monospace">  0k<span foreground="#3b82f6">▼</span>   0k<span foreground="#22c55e">▲</span></span>'
        );
        box.add_child(this._diskIcon);
        box.add_child(this._diskLabel);

        this.actor.add_child(box);
        this._buildMenu();
    }

    destroy() {
        this.actor.destroy();
    }

    _buildMenu() {
        const hostItem = new PopupMenu.PopupMenuItem('Open Host Telemetry in Console');
        hostItem.connect('activate', () => this._actions.openHostView());
        this.menu.addMenuItem(hostItem);

        const monitorItem = new PopupMenu.PopupMenuItem('GNOME System Monitor');
        monitorItem.connect('activate', () => {
            try {
                const app = Gio.DesktopAppInfo.new('org.gnome.SystemMonitor.desktop');
                if (app)
                    app.launch([], null);
                else
                    Gio.Subprocess.new(['gnome-system-monitor'], Gio.SubprocessFlags.NONE);
            } catch (_err) {
                // Ignore
            }
        });
        this.menu.addMenuItem(monitorItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const prefsItem = new PopupMenu.PopupMenuItem('MyPAI Extension Preferences…');
        prefsItem.connect('activate', () => this._actions.openPreferences());
        this.menu.addMenuItem(prefsItem);
    }

    setShowNetDisk(visible) {
        this._showNetDisk = Boolean(visible);
        this._netIcon.visible = this._showNetDisk;
        this._netLabel.visible = this._showNetDisk;
        this._diskIcon.visible = this._showNetDisk;
        this._diskLabel.visible = this._showNetDisk;
    }

    applyMetrics(metrics) {
        const {cpuMarkup, igpuMarkup, dgpuMarkup, netMarkup, diskMarkup} = buildMyInfoMarkup(metrics);
        setLabelMarkup(this._cpuLabel, cpuMarkup);

        const hasIgpu = Boolean(igpuMarkup);
        this._igpuIcon.visible = hasIgpu;
        this._igpuLabel.visible = hasIgpu;
        if (hasIgpu)
            setLabelMarkup(this._igpuLabel, igpuMarkup);

        const hasDgpu = Boolean(dgpuMarkup);
        this._dgpuIcon.visible = hasDgpu;
        this._dgpuLabel.visible = hasDgpu;
        if (hasDgpu)
            setLabelMarkup(this._dgpuLabel, dgpuMarkup);

        this._netIcon.visible = this._showNetDisk;
        this._netLabel.visible = this._showNetDisk;
        this._diskIcon.visible = this._showNetDisk;
        this._diskLabel.visible = this._showNetDisk;
        if (this._showNetDisk) {
            setLabelMarkup(this._netLabel, netMarkup);
            setLabelMarkup(this._diskLabel, diskMarkup);
        }
    }
}

class MyPaiTopBarIndicator {
    constructor(button, actions, iconPath = null) {
        this.actor = button;
        this.menu = button.menu;
        this._actions = actions;
        this._state = normalizeIndicatorState({});
        this._consoleMode = 'half';
        this._halfPosition = 'right';
        this._routingButtons = new Map();
        this._modeButtons = new Map();
        this._halfPosButtons = new Map();
        this._voiceButtons = new Map();
        this._inboxBadgeLabel = null;

        const box = new St.BoxLayout({
            style_class: 'mypai-indicator-box',
            y_align: Clutter.ActorAlign.CENTER,
        });

        const iconProps = {
            style_class: 'system-status-icon mypai-logo-icon',
            y_align: Clutter.ActorAlign.CENTER,
        };
        if (iconPath) {
            iconProps.gicon = Gio.FileIcon.new(Gio.File.new_for_path(iconPath));
        } else {
            iconProps.icon_name = 'system-run-symbolic';
        }
        this._logoIcon = new St.Icon(iconProps);
        box.add_child(this._logoIcon);

        this._ledDot = new St.Widget({
            style_class: 'mypai-led-dot mypai-led-slate',
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(this._ledDot);

        this._tokLabel = new St.Label({
            text: '',
            style_class: 'mypai-tok-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._tokLabel);

        this._agentsLabel = new St.Label({
            text: '',
            style_class: 'mypai-agents-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._agentsLabel);

        this._badgeSep = new St.Label({
            text: '·',
            style_class: 'mypai-cluster-sep',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._badgeSep);

        this._apBadge = new St.Label({
            text: '',
            style_class: 'mypai-badge-label mypai-ap-badge',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._apBadge);

        this._akBadge = new St.Label({
            text: '',
            style_class: 'mypai-badge-label mypai-ak-badge',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._akBadge);

        this._urgentBadge = new St.Label({
            text: '',
            style_class: 'mypai-badge-label mypai-badge-urgent',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._urgentBadge);

        this.actor.add_child(box);
        this._buildMenu();
        this.applyState(this._state);
    }

    destroy() {
        this.actor.destroy();
    }

    _makePillButton(label, accessibleName, onClick, extraClass = '') {
        const btn = new St.Button({
            label,
            accessible_name: accessibleName,
            style_class: `mypai-menu-pill ${extraClass}`.trim(),
            can_focus: true,
            x_expand: true,
        });
        btn.connect('clicked', () => {
            this.menu.close();
            onClick();
        });
        return btn;
    }

    _buildMenu() {
        // Row 1: Compact 4-pill Routing switcher (Auto | Desk | Mob | DND)
        const routingRow = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        routingRow.add_style_class_name('mypai-menu-pill-row');
        const routingBox = new St.BoxLayout({style_class: 'mypai-menu-pill-group', x_expand: true});
        for (const [mode, shortLabel, fullLabel] of ROUTING_MODES) {
            const btn = this._makePillButton(
                shortLabel,
                fullLabel,
                () => this._actions.setRoutingMode(mode),
                mode === 'dnd' ? 'mypai-pill-dnd' : ''
            );
            routingBox.add_child(btn);
            this._routingButtons.set(mode, btn);
        }
        routingRow.add_child(routingBox);
        this.menu.addMenuItem(routingRow);

        // Row 2: Compact Console toggle + Half | Full switcher
        const consoleRow = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        consoleRow.add_style_class_name('mypai-menu-pill-row');
        const consoleBox = new St.BoxLayout({style_class: 'mypai-menu-pill-group', x_expand: true});
        const toggleBtn = this._makePillButton(
            'Console',
            'Toggle Console',
            () => this._actions.toggleConsole(),
            'mypai-pill-primary'
        );
        const halfBtn = this._makePillButton(
            'Half',
            'Toggle Half / Full Console',
            () => this._actions.setGeometryMode('half')
        );
        const fullBtn = this._makePillButton(
            'Full',
            'Toggle Half / Full Console',
            () => this._actions.setGeometryMode('full')
        );
        consoleBox.add_child(toggleBtn);
        consoleBox.add_child(halfBtn);
        consoleBox.add_child(fullBtn);
        this._modeButtons.set('half', halfBtn);
        this._modeButtons.set('full', fullBtn);
        consoleRow.add_child(consoleBox);
        this.menu.addMenuItem(consoleRow);

        // Row 2b: Half-screen dock position switcher (Left | Middle | Right)
        const halfPosRow = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        halfPosRow.add_style_class_name('mypai-menu-pill-row');
        const halfPosBox = new St.BoxLayout({style_class: 'mypai-menu-pill-group', x_expand: true});
        for (const [posKey, shortLabel, fullLabel] of HALF_POSITION_SPECS) {
            const btn = this._makePillButton(
                shortLabel,
                fullLabel,
                () => this._actions.setHalfPosition(posKey)
            );
            halfPosBox.add_child(btn);
            this._halfPosButtons.set(posKey, btn);
        }
        halfPosRow.add_child(halfPosBox);
        this.menu.addMenuItem(halfPosRow);

        // Row 3: Compact Voice bar (Dictate | Note | Live)
        const voiceRow = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        voiceRow.add_style_class_name('mypai-menu-pill-row');
        const voiceBox = new St.BoxLayout({style_class: 'mypai-menu-pill-group', x_expand: true});
        const dictBtn = this._makePillButton(
            'Dictate',
            'Dictate',
            () => this._actions.toggleDictation()
        );
        const noteBtn = this._makePillButton(
            'Voice Note',
            'Voice Note',
            () => this._actions.toggleVoiceNote()
        );
        const liveBtn = this._makePillButton(
            'Live',
            'Live Voice Chat',
            () => this._actions.showVoiceLive()
        );
        voiceBox.add_child(dictBtn);
        voiceBox.add_child(noteBtn);
        voiceBox.add_child(liveBtn);
        this._voiceButtons.set('dictation', dictBtn);
        this._voiceButtons.set('voice_note', noteBtn);
        this._voiceButtons.set('live', liveBtn);
        voiceRow.add_child(voiceBox);
        this.menu.addMenuItem(voiceRow);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const inboxItem = new PopupMenu.PopupMenuItem('Attention Inbox');
        this._inboxBadgeLabel = new St.Label({
            text: '',
            style_class: 'mypai-menu-count-badge',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        inboxItem.add_child(this._inboxBadgeLabel);
        inboxItem.connect('activate', () => this._actions.focusInbox());
        this.menu.addMenuItem(inboxItem);

        const captureItem = new PopupMenu.PopupMenuItem('Capture Screen');
        captureItem.connect('activate', () => this._actions.captureScreen());
        this.menu.addMenuItem(captureItem);

        const wishItem = new PopupMenu.PopupMenuItem('Capture UI Wish');
        wishItem.connect('activate', () => this._actions.captureUiWish());
        this.menu.addMenuItem(wishItem);

        const browserItem = new PopupMenu.PopupMenuItem('Open Full Browser');
        browserItem.connect('activate', () => this._actions.openFullBrowser('/ui#/chat'));
        this.menu.addMenuItem(browserItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const prefsItem = new PopupMenu.PopupMenuItem('Extension Preferences…');
        prefsItem.connect('activate', () => this._actions.openPreferences());
        this.menu.addMenuItem(prefsItem);

        this.applyConsoleMode(this._consoleMode);
        this.applyHalfPosition(this._halfPosition);
    }

    applyConsoleMode(mode) {
        this._consoleMode = normalizeConsoleMode(mode, 'half');
        for (const [m, btn] of this._modeButtons.entries()) {
            if (m === this._consoleMode)
                btn.add_style_class_name('mypai-pill-active');
            else
                btn.remove_style_class_name('mypai-pill-active');
        }
    }

    applyHalfPosition(pos) {
        this._halfPosition = normalizeHalfPosition(pos, 'right');
        for (const [key, btn] of this._halfPosButtons.entries()) {
            if (key === this._halfPosition)
                btn.add_style_class_name('mypai-pill-active');
            else
                btn.remove_style_class_name('mypai-pill-active');
        }
    }

    applyState(rawState) {
        this._state = normalizeIndicatorState(rawState);

        for (const color of LED_COLORS)
            this._ledDot.remove_style_class_name(`mypai-led-${color}`);
        this._ledDot.add_style_class_name(`mypai-led-${this._state.led_color}`);

        const hasTok = this._state.tok_per_sec > 0;
        this._tokLabel.text = hasTok ? `${Math.round(this._state.tok_per_sec)} t/s` : '';
        this._tokLabel.visible = hasTok;

        const hasAgents = this._state.active_agents > 0;
        this._agentsLabel.text = hasAgents ? `${this._state.active_agents}●` : '';
        this._agentsLabel.visible = hasAgents;

        const hasAp = this._state.ap_count > 0;
        const hasAk = this._state.ak_count > 0;
        const hasUrgent = this._state.urgent_count > 0;

        this._apBadge.text = hasAp ? `${this._state.ap_count} AP` : '';
        this._apBadge.visible = hasAp;

        this._akBadge.text = hasAk ? `${this._state.ak_count} AK` : '';
        this._akBadge.visible = hasAk;

        this._urgentBadge.text = hasUrgent ? `${this._state.urgent_count}⚡` : '';
        this._urgentBadge.visible = hasUrgent;

        this._badgeSep.visible = (hasTok || hasAgents) && (hasAp || hasAk || hasUrgent);

        if (this._inboxBadgeLabel) {
            const pendingTotal = this._state.ap_count + this._state.ak_count;
            this._inboxBadgeLabel.text = pendingTotal > 0 ? String(pendingTotal) : '';
            this._inboxBadgeLabel.visible = pendingTotal > 0;
        }

        for (const [mode, btn] of this._routingButtons.entries()) {
            if (mode === this._state.routing_mode)
                btn.add_style_class_name('mypai-pill-active');
            else
                btn.remove_style_class_name('mypai-pill-active');
        }

        const dictBtn = this._voiceButtons.get('dictation');
        if (dictBtn) {
            const active = this._state.mic_mode === 'dictation';
            dictBtn.label = active ? '■ Stop' : 'Dictate';
            if (active)
                dictBtn.add_style_class_name('mypai-pill-recording');
            else
                dictBtn.remove_style_class_name('mypai-pill-recording');
        }
        const noteBtn = this._voiceButtons.get('voice_note');
        if (noteBtn) {
            const active = this._state.mic_mode === 'voice_note';
            noteBtn.label = active ? '■ Stop' : 'Voice Note';
            if (active)
                noteBtn.add_style_class_name('mypai-pill-recording');
            else
                noteBtn.remove_style_class_name('mypai-pill-recording');
        }
        const liveBtn = this._voiceButtons.get('live');
        if (liveBtn) {
            const active = this._state.mic_mode === 'live_voice' || this._state.mic_mode === 'passive_coach';
            if (active)
                liveBtn.add_style_class_name('mypai-pill-recording');
            else
                liveBtn.remove_style_class_name('mypai-pill-recording');
        }
    }
}

function readGnomeShowBanners() {
    try {
        const source = Gio.SettingsSchemaSource.get_default();
        if (!source || !source.lookup('org.gnome.desktop.notifications', true))
            return true;
        const notifSettings = new Gio.Settings({schema_id: 'org.gnome.desktop.notifications'});
        return Boolean(notifSettings.get_boolean('show-banners'));
    } catch (_err) {
        return true;
    }
}

class BauchbindeOverlay {
    constructor() {
        this._hideTimerId = 0;
        this._visible = false;
        this._currentLevel = 'info';

        this.actor = new St.BoxLayout({
            style_class: 'mypai-bauchbinde mypai-bauchbinde-level-info',
            reactive: false,
            can_focus: false,
            track_hover: false,
            visible: false,
            opacity: 0,
        });

        this._accent = new St.Widget({
            style_class: 'mypai-bauchbinde-accent',
            reactive: false,
            can_focus: false,
            y_expand: true,
        });
        this.actor.add_child(this._accent);

        const content = new St.BoxLayout({
            style_class: 'mypai-bauchbinde-content',
            orientation: Clutter.Orientation.VERTICAL,
            reactive: false,
            can_focus: false,
            x_expand: true,
        });

        this._headerBox = new St.BoxLayout({
            style_class: 'mypai-bauchbinde-header',
            reactive: false,
            can_focus: false,
            visible: false,
        });
        this._titleLabel = new St.Label({
            text: '',
            style_class: 'mypai-bauchbinde-title',
            reactive: false,
            can_focus: false,
            visible: false,
        });
        this._sourceLabel = new St.Label({
            text: '',
            style_class: 'mypai-bauchbinde-source',
            reactive: false,
            can_focus: false,
            visible: false,
        });
        this._headerBox.add_child(this._titleLabel);
        this._headerBox.add_child(this._sourceLabel);
        content.add_child(this._headerBox);

        this._textLabel = new St.Label({
            text: '',
            style_class: 'mypai-bauchbinde-text',
            reactive: false,
            can_focus: false,
        });
        this._textLabel.clutter_text.line_wrap = true;
        this._textLabel.clutter_text.ellipsize = 3; // Pango.EllipsizeMode.END
        content.add_child(this._textLabel);

        this.actor.add_child(content);
        Main.uiGroup.add_child(this.actor);
    }

    get isVisible() {
        return this._visible;
    }

    _clearHideTimer() {
        if (this._hideTimerId) {
            try {
                GLib.Source.remove(this._hideTimerId);
            } catch (_err) {
                // Ignore
            }
            this._hideTimerId = 0;
        }
    }

    show(payload, monitor) {
        if (!payload?.text || !monitor)
            return false;

        this._clearHideTimer();

        for (const lvl of BAUCHBINDE_LEVELS)
            this.actor.remove_style_class_name(`mypai-bauchbinde-level-${lvl}`);
        this._currentLevel = payload.level;
        this.actor.add_style_class_name(`mypai-bauchbinde-level-${payload.level}`);

        const hasTitle = Boolean(payload.title);
        const hasSource = Boolean(payload.source);
        this._titleLabel.text = payload.title || '';
        this._titleLabel.visible = hasTitle;
        this._sourceLabel.text = hasSource ? `· ${payload.source}` : '';
        this._sourceLabel.visible = hasSource;
        this._headerBox.visible = hasTitle || hasSource;
        this._textLabel.text = payload.text;

        this.actor.visible = true;
        this.actor.remove_all_transitions();

        const [, natW] = this.actor.get_preferred_width(-1);
        const [, natH] = this.actor.get_preferred_height(natW);
        const geom = computeBauchbindeGeometry(monitor, natW, natH, 56);
        this.actor.set_position(geom.x, geom.y);
        this.actor.set_opacity(0);
        this.actor.translation_y = geom.enterOffsetY;

        this._visible = true;
        if (typeof this.actor.ease === 'function') {
            this.actor.ease({
                opacity: 255,
                translation_y: 0,
                duration: BAUCHBINDE_IN_MS,
                mode: Clutter.AnimationMode.EASE_OUT_QUAD,
            });
        } else {
            this.actor.set_opacity(255);
            this.actor.translation_y = 0;
        }

        this._hideTimerId = GLib.timeout_add(
            GLib.PRIORITY_DEFAULT,
            payload.durationMs,
            () => {
                this._hideTimerId = 0;
                this.hide(true);
                return GLib.SOURCE_REMOVE;
            }
        );
        return true;
    }

    hide(animate = true) {
        this._clearHideTimer();
        if (!this._visible && !this.actor.visible)
            return;
        this._visible = false;
        this.actor.remove_all_transitions();
        if (animate && typeof this.actor.ease === 'function') {
            this.actor.ease({
                opacity: 0,
                translation_y: 18,
                duration: BAUCHBINDE_OUT_MS,
                mode: Clutter.AnimationMode.EASE_IN_OUT_QUAD,
                onComplete: () => {
                    if (!this._visible) {
                        this.actor.visible = false;
                        this.actor.translation_y = 0;
                    }
                },
            });
        } else {
            this.actor.set_opacity(0);
            this.actor.translation_y = 0;
            this.actor.visible = false;
        }
    }

    destroy() {
        this._clearHideTimer();
        this._visible = false;
        try {
            this.actor.remove_all_transitions();
            Main.uiGroup.remove_child(this.actor);
            this.actor.destroy();
        } catch (_err) {
            // Ignore during shell shutdown
        }
    }
}

export class MyPaiRuntime {
    constructor(ext) {
        this._ext = ext;
        this.uuid = ext.uuid;
        this.path = ext.path;
    }

    getSettings() {
        return this._ext.getSettings();
    }

    openPreferences() {
        return this._ext.openPreferences();
    }

    enable() {
        this._settings = this.getSettings();
        this._settingsIds = [];
        this._heightRatio = DEFAULT_HEIGHT_RATIO;
        this._consoleMode = normalizeConsoleMode(
            this._settings.get_string('default-console-mode'),
            'half'
        );
        this._halfPosition = normalizeHalfPosition(
            this._settings.get_string('half-console-position'),
            'right'
        );

        this._windowCreatedId = 0;
        this._monitorsChangedId = 0;
        this._sessionModeId = 0;
        this._fullscreenChangedId = 0;
        this._deferredRepositionIds = [];
        this._windowSignals = new Map();

        this._bridgeProxy = null;
        this._bridgeSignalId = 0;
        this._bridgeBannerSignalId = 0;
        this._bridgeOwnerId = 0;
        this._consoleProxy = null;
        this._consoleModeSignalId = 0;
        this._shellDbus = null;

        this._myinfoIndicator = null;
        this._mypaiIndicator = null;
        this._bauchbinde = new BauchbindeOverlay();
        this._bauchbindeTimerId = 0;
        this._bauchbindeLineIndex = 0;
        this._myinfoTimerId = 0;
        this._prevCpu = null;
        this._prevNet = null;
        this._prevDisk = null;
        this._physNetIfaces = null;
        this._prevSampleMs = 0;
        this._lastIndicatorState = {};

        this._activitiesWasVisible = null;

        this._traySourceAddedId = 0;
        this._trackedSources = new Map();
        this._activeCallNotifications = new Map();
        this._lastReportedCallActive = null;

        this._applyActivitiesButtonVisibility();
        this._rebuildMyinfoIndicator();
        this._rebuildMyPaiIndicator();
        this._bindSettings();
        this._registerKeybindings();
        this._exportShellDbus();

        this._windowCreatedId = global.display.connect('window-created', (_display, win) => {
            if (isConsoleWindow(win))
                this._trackConsoleWindow(win);
        });
        this._monitorsChangedId = Main.layoutManager.connect('monitors-changed', () => {
            this._repositionExistingConsoleWindows(false);
        });
        this._fullscreenChangedId = global.display.connect('in-fullscreen-changed', () => {
            if (this._isBauchbindePaused())
                this._bauchbinde?.hide(false);
        });
        this._sessionModeId = Main.sessionMode.connect('updated', () => {
            this._syncMyinfoTimer();
            this._applyActivitiesButtonVisibility();
            if (this._isBauchbindePaused())
                this._bauchbinde?.hide(false);
            this._syncBauchbindeRotationTimer();
        });

        this._repositionExistingConsoleWindows(false);
        this._connectBridgeProxy();
        this._connectConsoleProxy();
        this._attachGsConnectCallDetector();
        this._syncMyinfoTimer();
        this._syncBauchbindeRotationTimer();
    }

    disable() {
        this._stopMyinfoTimer();
        this._stopBauchbindeRotationTimer();
        if (this._bauchbinde) {
            this._bauchbinde.destroy();
            this._bauchbinde = null;
        }
        this._detachGsConnectCallDetector();
        this._unregisterKeybindings();
        this._unexportShellDbus();
        this._restoreActivitiesButton();

        if (this._settings) {
            for (const sid of this._settingsIds) {
                try {
                    this._settings.disconnect(sid);
                } catch (_err) {
                    // Ignore
                }
            }
        }
        this._settingsIds = [];

        if (this._windowCreatedId) {
            global.display.disconnect(this._windowCreatedId);
            this._windowCreatedId = 0;
        }
        if (this._monitorsChangedId) {
            Main.layoutManager.disconnect(this._monitorsChangedId);
            this._monitorsChangedId = 0;
        }
        if (this._fullscreenChangedId) {
            global.display.disconnect(this._fullscreenChangedId);
            this._fullscreenChangedId = 0;
        }
        if (this._sessionModeId) {
            Main.sessionMode.disconnect(this._sessionModeId);
            this._sessionModeId = 0;
        }
        this._clearDeferredRepositions();

        for (const [win, sigIds] of this._windowSignals.entries()) {
            for (const sigId of sigIds) {
                try {
                    win.disconnect(sigId);
                } catch (_err) {
                    // Window may already be finalized
                }
            }
        }
        this._windowSignals.clear();

        if (this._bridgeProxy) {
            if (this._bridgeSignalId) {
                this._bridgeProxy.disconnectSignal(this._bridgeSignalId);
                this._bridgeSignalId = 0;
            }
            if (this._bridgeBannerSignalId) {
                this._bridgeProxy.disconnectSignal(this._bridgeBannerSignalId);
                this._bridgeBannerSignalId = 0;
            }
            if (this._bridgeOwnerId) {
                this._bridgeProxy.disconnect(this._bridgeOwnerId);
                this._bridgeOwnerId = 0;
            }
            this._bridgeProxy = null;
        }

        if (this._consoleProxy) {
            if (this._consoleModeSignalId) {
                this._consoleProxy.disconnectSignal(this._consoleModeSignalId);
                this._consoleModeSignalId = 0;
            }
            this._consoleProxy = null;
        }

        if (this._myinfoIndicator) {
            this._myinfoIndicator.destroy();
            this._myinfoIndicator = null;
        }
        if (this._mypaiIndicator) {
            this._mypaiIndicator.destroy();
            this._mypaiIndicator = null;
        }

        this._prevCpu = null;
        this._prevNet = null;
        this._prevDisk = null;
        this._physNetIfaces = null;
        this._prevSampleMs = 0;
        this._settings = null;
    }

    _bindSettings() {
        const watch = (key, fn) => {
            this._settingsIds.push(this._settings.connect(`changed::${key}`, fn));
        };
        watch('hide-activities-button', () => this._applyActivitiesButtonVisibility());
        watch('show-myinfo', () => {
            this._rebuildMyinfoIndicator();
            this._syncMyinfoTimer();
        });
        watch('myinfo-position', () => {
            this._rebuildMyinfoIndicator();
            this._syncMyinfoTimer();
        });
        watch('show-net-disk', () => {
            if (this._myinfoIndicator) {
                this._myinfoIndicator.setShowNetDisk(this._settings.get_boolean('show-net-disk'));
                this._sampleMyinfoOnce();
            }
        });
        watch('myinfo-refresh-seconds', () => this._syncMyinfoTimer());
        watch('mypai-position', () => this._rebuildMyPaiIndicator());
        watch('default-console-mode', () => {
            this._consoleMode = normalizeConsoleMode(
                this._settings.get_string('default-console-mode'),
                'half'
            );
            this._mypaiIndicator?.applyConsoleMode(this._consoleMode);
            this._repositionExistingConsoleWindows(true);
        });
        watch('half-console-position', () => {
            this._halfPosition = normalizeHalfPosition(
                this._settings.get_string('half-console-position'),
                'right'
            );
            this._mypaiIndicator?.applyHalfPosition(this._halfPosition);
            this._repositionExistingConsoleWindows(true);
        });
        watch('bauchbinde-enabled', () => {
            if (!this._settings.get_boolean('bauchbinde-enabled'))
                this._bauchbinde?.hide(false);
            this._syncBauchbindeRotationTimer();
        });
        watch('bauchbinde-source-file', () => {
            this._bauchbindeLineIndex = 0;
            this._syncBauchbindeRotationTimer();
        });
        watch('bauchbinde-interval-sec', () => this._syncBauchbindeRotationTimer());
        watch('bauchbinde-duration-ms', () => {
            // Takes effect on next Bauchbinde display
        });
    }

    _applyActivitiesButtonVisibility() {
        const activities = Main.panel?.statusArea?.activities;
        if (!activities)
            return;
        const hide = Boolean(this._settings?.get_boolean('hide-activities-button'));
        const container = activities.container ?? activities;
        if (hide) {
            if (this._activitiesWasVisible === null)
                this._activitiesWasVisible = Boolean(container.visible);
            container.hide();
        } else {
            this._restoreActivitiesButton();
        }
    }

    _restoreActivitiesButton() {
        const activities = Main.panel?.statusArea?.activities;
        if (!activities) {
            this._activitiesWasVisible = null;
            return;
        }
        const container = activities.container ?? activities;
        if (this._activitiesWasVisible !== false)
            container.show();
        this._activitiesWasVisible = null;
    }

    _rebuildMyinfoIndicator() {
        if (this._myinfoIndicator) {
            this._myinfoIndicator.destroy();
            this._myinfoIndicator = null;
        }
        if (!this._settings?.get_boolean('show-myinfo'))
            return;

        const pos = normalizePanelPosition(this._settings.get_string('myinfo-position'), 'left');
        const button = this._ext.createPanelButton(
            0.0,
            'MyPAI Host Telemetry',
            () => this._focusConsole('host')
        );
        this._myinfoIndicator = new MyInfoTopBarIndicator(button, {
            openHostView: () => this._focusConsole('host'),
            openPreferences: () => this.openPreferences(),
        });
        this._myinfoIndicator.setShowNetDisk(this._settings.get_boolean('show-net-disk'));
        const idx = pos === 'left' ? 0 : 1;
        Main.panel.addToStatusArea(`${this.uuid}-myinfo`, this._myinfoIndicator.actor, idx, pos);
        this._sampleMyinfoOnce();
    }

    _rebuildMyPaiIndicator() {
        if (this._mypaiIndicator) {
            this._mypaiIndicator.destroy();
            this._mypaiIndicator = null;
        }
        const pos = normalizePanelPosition(this._settings.get_string('mypai-position'), 'right');
        const logoPath = GLib.build_filenamev([this.path, 'icons', 'mypai-symbolic.svg']);
        const button = this._ext.createPanelButton(
            0.5,
            'MyPAI',
            () => this._toggleConsole()
        );
        this._mypaiIndicator = new MyPaiTopBarIndicator(button, {
            toggleConsole: () => this._toggleConsole(),
            toggleHalfFull: () => this._toggleHalfFull(true),
            setGeometryMode: mode => this._setGeometryMode(mode, true),
            setHalfPosition: pos => this._setHalfPosition(pos, true),
            focusInbox: () => this._focusConsole('inbox'),
            setRoutingMode: mode => this._callBridge('SetRoutingMode', new GLib.Variant('(s)', [mode])),
            toggleDictation: () => this._callBridge('ToggleDictation', null),
            toggleVoiceNote: () => this._callBridge('ToggleVoiceNote', null),
            showVoiceLive: () => this._callBridge('ShowVoiceLive', null),
            captureScreen: () => this._callBridge('CaptureScreen', null),
            captureUiWish: () => this._callBridge('CaptureUiWish', null),
            openFullBrowser: route => this._callBridge('OpenFullBrowser', new GLib.Variant('(s)', [route])),
            openPreferences: () => this.openPreferences(),
        }, logoPath);
        this._mypaiIndicator.applyState(this._lastIndicatorState);
        this._mypaiIndicator.applyConsoleMode(this._consoleMode);
        this._mypaiIndicator.applyHalfPosition(this._halfPosition);
        const idx = pos === 'left' ? 1 : 0;
        Main.panel.addToStatusArea(`${this.uuid}-status`, this._mypaiIndicator.actor, idx, pos);
    }

    _syncMyinfoTimer() {
        this._stopMyinfoTimer();
        if (!this._settings?.get_boolean('show-myinfo') || !this._myinfoIndicator)
            return;
        if (Main.sessionMode?.isLocked)
            return;

        const interval = Math.max(1, Math.min(30, this._settings.get_int('myinfo-refresh-seconds') || 2));
        this._sampleMyinfoOnce();
        this._myinfoTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT_IDLE,
            interval,
            () => {
                if (!this._myinfoIndicator || Main.sessionMode?.isLocked) {
                    this._myinfoTimerId = 0;
                    return GLib.SOURCE_REMOVE;
                }
                this._sampleMyinfoOnce();
                return GLib.SOURCE_CONTINUE;
            }
        );
    }

    _stopMyinfoTimer() {
        if (this._myinfoTimerId) {
            GLib.Source.remove(this._myinfoTimerId);
            this._myinfoTimerId = 0;
        }
    }

    _sampleMyinfoOnce() {
        if (!this._myinfoIndicator)
            return;
        const nowMs = GLib.get_monotonic_time() / 1000;
        const dtSec = this._prevSampleMs > 0 ? Math.max(0.2, (nowMs - this._prevSampleMs) / 1000) : 0;

        const currCpu = parseProcStatCpu(readTextFileSync('/proc/stat'));
        const {totalPercent: cpuPercent, maxCorePercent: cpuMaxCorePercent} =
            computeCpuDeltaStats(this._prevCpu, currCpu);
        this._prevCpu = currCpu;

        const ram = computeReclaimableRam(
            readTextFileSync('/proc/meminfo'),
            readTextFileSync('/proc/spl/kstat/zfs/arcstats')
        );
        const cpuTempC = readCpuTempCelsius();
        const gpus = collectDrmGpuMetrics();

        let netRxBps = 0;
        let netTxBps = 0;
        let diskReadBps = 0;
        let diskWriteBps = 0;
        if (this._settings?.get_boolean('show-net-disk')) {
            if (!this._physNetIfaces)
                this._physNetIfaces = getPhysicalNetInterfaces();
            const currNet = parseProcNetDevFiltered(
                readTextFileSync('/proc/net/dev'),
                this._physNetIfaces
            );
            const currDisk = parseProcDiskstats(readTextFileSync('/proc/diskstats'));
            if (dtSec > 0 && this._prevNet) {
                netRxBps = Math.max(0, currNet.rxBytes - this._prevNet.rxBytes) / dtSec;
                netTxBps = Math.max(0, currNet.txBytes - this._prevNet.txBytes) / dtSec;
            }
            if (dtSec > 0 && this._prevDisk) {
                diskReadBps = Math.max(0, currDisk.readBytes - this._prevDisk.readBytes) / dtSec;
                diskWriteBps = Math.max(0, currDisk.writeBytes - this._prevDisk.writeBytes) / dtSec;
            }
            this._prevNet = currNet;
            this._prevDisk = currDisk;
        }
        this._prevSampleMs = nowMs;

        this._myinfoIndicator.applyMetrics({
            cpuPercent,
            cpuMaxCorePercent,
            cpuTempC,
            ram,
            igpu: gpus.igpu,
            dgpu: gpus.dgpu,
            netRxBps,
            netTxBps,
            diskReadBps,
            diskWriteBps,
        });
    }

    _registerKeybindings() {
        const actionHandlers = {
            toggleConsole: () => this._toggleConsole(),
            focusInbox: () => this._focusConsole('inbox'),
            toggleHalfFull: () => this._toggleHalfFull(),
            captureScreen: () => this._callBridge('CaptureScreen', null),
            toggleDictation: () => this._callBridge('ToggleDictation', null),
            toggleVoiceNote: () => this._callBridge('ToggleVoiceNote', null),
            showVoiceLive: () => this._callBridge('ShowVoiceLive', null),
        };
        const modes = Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW;
        for (const [key, actionName] of KEYBINDING_SPECS) {
            const handler = actionHandlers[actionName];
            Main.wm.addKeybinding(
                key,
                this._settings,
                Meta.KeyBindingFlags.NONE,
                modes,
                handler
            );
        }
    }

    _unregisterKeybindings() {
        for (const [key] of KEYBINDING_SPECS) {
            try {
                Main.wm.removeKeybinding(key);
            } catch (_err) {
                // Ignore if already removed
            }
        }
    }

    _exportShellDbus() {
        const impl = {
            ToggleHalfFull: () => this._toggleHalfFull(),
            SetGeometryMode: mode => this._setGeometryMode(mode),
            ToggleConsole: () => {
                this._toggleConsole();
                return true;
            },
            FocusConsole: focusTarget => {
                this._focusConsole(focusTarget);
                return true;
            },
            GetGeometryMode: () => this._consoleMode,
            ShowBanner: (text, title, level, durationMs, source) => this._showBauchbinde({
                text,
                title,
                level,
                duration_ms: durationMs,
                source,
            }),
            HideBanner: () => {
                this._bauchbinde?.hide(true);
                return true;
            },
        };
        try {
            this._shellDbus = Gio.DBusExportedObject.wrapJSObject(SHELL_IFACE_XML, impl);
            this._shellDbus.export(Gio.DBus.session, SHELL_DBUS_PATH);
        } catch (_err) {
            this._shellDbus = null;
        }
    }

    _unexportShellDbus() {
        if (this._shellDbus) {
            try {
                this._shellDbus.unexport();
            } catch (_err) {
                // Ignore
            }
            this._shellDbus = null;
        }
    }

    _connectBridgeProxy() {
        try {
            this._bridgeProxy = new BridgeProxy(
                Gio.DBus.session,
                BRIDGE_BUS_NAME,
                BRIDGE_OBJECT_PATH,
                (proxy, error) => {
                    if (error || !proxy || !this._mypaiIndicator)
                        return;
                    this._refreshIndicatorState();
                },
                null,
                Gio.DBusProxyFlags.DO_NOT_AUTO_START
            );
            this._bridgeSignalId = this._bridgeProxy.connectSignal(
                'IndicatorStateChanged',
                (_proxy, _sender, [stateDict]) => {
                    this._lastIndicatorState = stateDict ?? {};
                    if (this._mypaiIndicator)
                        this._mypaiIndicator.applyState(stateDict);
                    if (this._isBauchbindePaused())
                        this._bauchbinde?.hide(false);
                }
            );
            this._bridgeBannerSignalId = this._bridgeProxy.connectSignal(
                'BannerTriggered',
                (_proxy, _sender, [text, title, level, durationMs, source]) => {
                    this._showBauchbinde({
                        text,
                        title,
                        level,
                        duration_ms: durationMs,
                        source,
                    });
                }
            );
            this._bridgeOwnerId = this._bridgeProxy.connect('notify::g-name-owner', () => {
                if (this._bridgeProxy?.g_name_owner) {
                    this._refreshIndicatorState();
                    this._emitPhoneCallState(true);
                } else if (this._mypaiIndicator) {
                    this._lastIndicatorState = {};
                    this._mypaiIndicator.applyState({});
                }
            });
        } catch (_err) {
            this._bridgeProxy = null;
        }
    }

    _connectConsoleProxy() {
        try {
            this._consoleProxy = new ConsoleProxy(
                Gio.DBus.session,
                CONSOLE_BUS_NAME,
                CONSOLE_OBJECT_PATH,
                null,
                null,
                Gio.DBusProxyFlags.DO_NOT_AUTO_START
            );
            this._consoleModeSignalId = this._consoleProxy.connectSignal(
                'GeometryModeChanged',
                (_proxy, _sender, [mode]) => {
                    const nextMode = normalizeConsoleMode(mode, this._consoleMode);
                    this._consoleMode = nextMode;
                    if (this._settings && this._settings.get_string('default-console-mode') !== nextMode)
                        this._settings.set_string('default-console-mode', nextMode);
                    this._mypaiIndicator?.applyConsoleMode(nextMode);
                    this._repositionExistingConsoleWindows(true);
                }
            );
        } catch (_err) {
            this._consoleProxy = null;
        }
    }

    _refreshIndicatorState() {
        if (!this._bridgeProxy || !this._bridgeProxy.g_name_owner)
            return;
        this._bridgeProxy.GetIndicatorStateRemote((result, error) => {
            if (error || !result || !this._mypaiIndicator)
                return;
            this._lastIndicatorState = result[0] ?? {};
            this._mypaiIndicator.applyState(result[0]);
        });
    }

    _callBridge(method, variantParams) {
        Gio.DBus.session.call(
            BRIDGE_BUS_NAME,
            BRIDGE_OBJECT_PATH,
            BRIDGE_INTERFACE,
            method,
            variantParams,
            null,
            Gio.DBusCallFlags.NO_AUTO_START,
            2000,
            null,
            null
        );
    }

    _toggleConsole() {
        Gio.DBus.session.call(
            CONSOLE_BUS_NAME,
            CONSOLE_OBJECT_PATH,
            CONSOLE_INTERFACE,
            'Toggle',
            null,
            null,
            Gio.DBusCallFlags.NO_AUTO_START,
            2000,
            null,
            (conn, res) => {
                try {
                    conn.call_finish(res);
                } catch (_err) {
                    this._callBridge('ToggleConsole', null);
                }
            }
        );
    }

    _focusConsole(focusTarget = 'chat') {
        const clean = String(focusTarget || 'chat');
        Gio.DBus.session.call(
            CONSOLE_BUS_NAME,
            CONSOLE_OBJECT_PATH,
            CONSOLE_INTERFACE,
            'Show',
            new GLib.Variant('(s)', [clean]),
            null,
            Gio.DBusCallFlags.NO_AUTO_START,
            2000,
            null,
            (conn, res) => {
                try {
                    conn.call_finish(res);
                } catch (_err) {
                    this._callBridge('FocusConsole', new GLib.Variant('(s)', [clean]));
                }
            }
        );
    }

    _hasVisibleConsoleWindow() {
        for (const actor of global.get_window_actors()) {
            const win = actor?.meta_window;
            if (isConsoleWindow(win) && actor.visible && !win.minimized)
                return true;
        }
        return false;
    }

    _setGeometryMode(mode, revealIfHidden = false) {
        const nextMode = normalizeConsoleMode(mode, this._consoleMode);
        this._consoleMode = nextMode;
        if (this._settings && this._settings.get_string('default-console-mode') !== nextMode)
            this._settings.set_string('default-console-mode', nextMode);
        this._mypaiIndicator?.applyConsoleMode(nextMode);
        this._repositionExistingConsoleWindows(true);
        Gio.DBus.session.call(
            CONSOLE_BUS_NAME,
            CONSOLE_OBJECT_PATH,
            CONSOLE_INTERFACE,
            'SetGeometryMode',
            new GLib.Variant('(s)', [nextMode]),
            null,
            Gio.DBusCallFlags.NO_AUTO_START,
            2000,
            null,
            (conn, res) => {
                try {
                    conn.call_finish(res);
                } catch (_err) {
                    this._callBridge('SetGeometryMode', new GLib.Variant('(s)', [nextMode]));
                }
                if (revealIfHidden && !this._hasVisibleConsoleWindow())
                    this._focusConsole('chat');
            }
        );
        return nextMode;
    }

    _toggleHalfFull(revealIfHidden = false) {
        const nextMode = this._consoleMode === 'half' ? 'full' : 'half';
        return this._setGeometryMode(nextMode, revealIfHidden);
    }

    _setHalfPosition(pos, revealIfHidden = false) {
        const nextPos = normalizeHalfPosition(pos, this._halfPosition);
        this._halfPosition = nextPos;
        if (this._settings && this._settings.get_string('half-console-position') !== nextPos)
            this._settings.set_string('half-console-position', nextPos);
        this._mypaiIndicator?.applyHalfPosition(nextPos);
        if (this._consoleMode !== 'half')
            return this._setGeometryMode('half', revealIfHidden);
        this._repositionExistingConsoleWindows(true);
        if (revealIfHidden && !this._hasVisibleConsoleWindow())
            this._focusConsole('chat');
        return nextPos;
    }

    _repositionExistingConsoleWindows(animate = false) {
        for (const actor of global.get_window_actors()) {
            const win = actor?.meta_window;
            if (isConsoleWindow(win))
                this._trackConsoleWindow(win, animate);
        }
    }

    _trackConsoleWindow(metaWindow, animate = false) {
        if (!this._windowSignals.has(metaWindow)) {
            const ids = [
                metaWindow.connect('shown', () => this._positionConsoleWindow(metaWindow, true)),
                metaWindow.connect('size-changed', () => this._enforceSkipAndAbove(metaWindow)),
                metaWindow.connect('unmanaged', () => {
                    const sigs = this._windowSignals.get(metaWindow) ?? [];
                    for (const sid of sigs) {
                        try {
                            metaWindow.disconnect(sid);
                        } catch (_err) {
                            // Ignore
                        }
                    }
                    this._windowSignals.delete(metaWindow);
                }),
            ];
            this._windowSignals.set(metaWindow, ids);
        }
        const actor = metaWindow.get_compositor_private?.();
        if ((actor && actor.visible === false) || metaWindow.minimized)
            return;
        this._positionConsoleWindow(metaWindow, animate);
    }

    _enforceSkipAndAbove(metaWindow) {
        try {
            if (typeof metaWindow.make_above === 'function')
                metaWindow.make_above();
            if (typeof metaWindow.stick === 'function')
                metaWindow.stick();
            if (typeof metaWindow.set_skip_taskbar === 'function')
                metaWindow.set_skip_taskbar(true);
            if (typeof metaWindow.set_skip_pager === 'function')
                metaWindow.set_skip_pager(true);
        } catch (_err) {
            // Gracefully tolerate Mutter property restrictions
        }
    }

    _clearDeferredRepositions() {
        if (!Array.isArray(this._deferredRepositionIds)) {
            this._deferredRepositionIds = [];
            return;
        }
        for (const sid of this._deferredRepositionIds) {
            try {
                GLib.Source.remove(sid);
            } catch (_err) {
                // Ignore
            }
        }
        this._deferredRepositionIds = [];
    }

    _scheduleVerifyGeometry(metaWindow, geom, delaysMs = [60, 180]) {
        this._clearDeferredRepositions();
        for (const delay of delaysMs) {
            const sid = GLib.timeout_add(
                GLib.PRIORITY_DEFAULT,
                delay,
                () => {
                    this._deferredRepositionIds = this._deferredRepositionIds.filter(id => id !== sid);
                    try {
                        const rect = typeof metaWindow.get_frame_rect === 'function'
                            ? metaWindow.get_frame_rect()
                            : null;
                        const drifted = !rect ||
                            Math.abs(rect.x - geom.x) > 4 ||
                            Math.abs(rect.y - geom.y) > 4 ||
                            Math.abs(rect.width - geom.width) > 4 ||
                            Math.abs(rect.height - geom.height) > 4;
                        if (drifted)
                            metaWindow.move_resize_frame(true, geom.x, geom.y, geom.width, geom.height);
                        this._enforceSkipAndAbove(metaWindow);
                    } catch (_err) {
                        // Window may have closed
                    }
                    return GLib.SOURCE_REMOVE;
                }
            );
            this._deferredRepositionIds.push(sid);
        }
    }

    _positionConsoleWindow(metaWindow, animate = false) {
        if (!metaWindow)
            return;
        const winActor = metaWindow.get_compositor_private?.();
        if ((winActor && winActor.visible === false) || metaWindow.minimized)
            return;
        const monitors = Main.layoutManager.monitors ?? [];
        const currentIdx = global.display.get_current_monitor();
        const primaryIdx = Main.layoutManager.primaryIndex ?? 0;
        const monitor = selectConsoleMonitor(
            monitors,
            currentIdx,
            primaryIdx,
            this._consoleMode,
            this._halfPosition
        ) ?? Main.layoutManager.primaryMonitor;
        if (!monitor)
            return;

        const panelHeight = monitor === Main.layoutManager.primaryMonitor
            ? (Main.panel?.height ?? 32)
            : 0;
        const geom = computeConsoleGeometry(
            monitor,
            panelHeight,
            this._consoleMode,
            this._heightRatio,
            this._halfPosition
        );

        try {
            const wasMaximized = typeof metaWindow.get_maximized === 'function'
                ? metaWindow.get_maximized() !== 0
                : false;
            if (wasMaximized && typeof metaWindow.unmaximize === 'function')
                metaWindow.unmaximize(Meta.MaximizeFlags.BOTH);
            const activeWorkspace = global.workspace_manager?.get_active_workspace?.();
            if (activeWorkspace && typeof metaWindow.change_workspace === 'function')
                metaWindow.change_workspace(activeWorkspace);
            metaWindow.move_resize_frame(true, geom.x, geom.y, geom.width, geom.height);

            // On Wayland, unmaximize/map/size commits finish asynchronously; verify and re-snap if drifted
            this._scheduleVerifyGeometry(metaWindow, geom, wasMaximized ? [60, 180, 320] : [60, 180]);

            if (animate) {
                const actor = metaWindow.get_compositor_private?.();
                if (actor && typeof actor.ease === 'function') {
                    actor.remove_all_transitions?.();
                    actor.set_opacity(220);
                    actor.ease({
                        opacity: 255,
                        duration: CONSOLE_ANIM_MS,
                        mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                    });
                }
            }
        } catch (_err) {
            // Ignore transient Mutter geometry races
        }
        this._enforceSkipAndAbove(metaWindow);
    }

    _extractSourceId(source) {
        // Strictly non-PII: app/policy identifier only (never source.title).
        const candidates = [
            source?.app?.get_id?.(),
            source?.policy?.id,
            source?._appId,
            source?.id,
        ];
        for (const cand of candidates) {
            if (typeof cand === 'string' && cand.trim())
                return cand.trim();
        }
        return '';
    }

    _extractNotificationActionIds(notification) {
        // Strictly non-PII: action key identifiers only (never title/body/caller).
        const ids = [];
        const rawActions = notification?.actions ?? notification?._actions;
        if (Array.isArray(rawActions)) {
            for (const item of rawActions) {
                if (typeof item === 'string')
                    ids.push(item);
                else if (item && typeof item.id === 'string')
                    ids.push(item.id);
                else if (item && typeof item.action === 'string')
                    ids.push(item.action);
            }
        } else if (rawActions && typeof rawActions === 'object') {
            for (const key of Object.keys(rawActions))
                ids.push(key);
        }
        return ids;
    }

    _attachGsConnectCallDetector() {
        const tray = Main.messageTray;
        if (!tray)
            return;
        const sources = typeof tray.getSources === 'function' ? tray.getSources() : [];
        for (const src of sources)
            this._watchTraySource(src);
        this._traySourceAddedId = tray.connect('source-added', (_tray, src) => {
            this._watchTraySource(src);
        });
    }

    _detachGsConnectCallDetector() {
        if (this._traySourceAddedId && Main.messageTray) {
            try {
                Main.messageTray.disconnect(this._traySourceAddedId);
            } catch (_err) {
                // Ignore
            }
            this._traySourceAddedId = 0;
        }
        for (const [src, sigIds] of this._trackedSources.entries()) {
            for (const sid of sigIds) {
                try {
                    src.disconnect(sid);
                } catch (_err) {
                    // Ignore
                }
            }
        }
        this._trackedSources.clear();
        for (const [notif, sid] of this._activeCallNotifications.entries()) {
            if (sid) {
                try {
                    notif.disconnect(sid);
                } catch (_err) {
                    // Ignore
                }
            }
        }
        this._activeCallNotifications.clear();
        this._lastReportedCallActive = null;
    }

    _watchTraySource(source) {
        if (!source || this._trackedSources.has(source))
            return;
        const sourceId = this._extractSourceId(source);
        if (!sourceId.toLowerCase().includes('gsconnect'))
            return;

        const sigIds = [];
        try {
            sigIds.push(source.connect('notification-added', (_src, notification) => {
                this._inspectGsConnectNotification(sourceId, notification);
            }));
            sigIds.push(source.connect('destroy', () => {
                this._trackedSources.delete(source);
                this._emitPhoneCallState(false);
            }));
        } catch (_err) {
            return;
        }
        this._trackedSources.set(source, sigIds);

        const existing = Array.isArray(source.notifications) ? source.notifications : [];
        for (const notif of existing)
            this._inspectGsConnectNotification(sourceId, notif);
    }

    _inspectGsConnectNotification(sourceId, notification) {
        if (!notification || this._activeCallNotifications.has(notification))
            return;
        const actionIds = this._extractNotificationActionIds(notification);
        if (!isGsConnectCallNotification(sourceId, actionIds))
            return;

        this._activeCallNotifications.set(notification, 0);
        try {
            const sid = notification.connect('destroy', () => {
                this._activeCallNotifications.delete(notification);
                this._emitPhoneCallState(false);
            });
            this._activeCallNotifications.set(notification, sid);
        } catch (_err) {
            // Ignore
        }
        this._emitPhoneCallState(false);
    }

    _emitPhoneCallState(force = false) {
        const active = this._activeCallNotifications.size > 0;
        if (!force && this._lastReportedCallActive === active)
            return;
        this._lastReportedCallActive = active;
        if (active)
            this._bauchbinde?.hide(false);
        const state = active ? 'ringing' : 'idle';
        this._callBridge('ReportPhoneCallState', new GLib.Variant('(bs)', [active, state]));
    }

    _resolveBauchbindeMonitor() {
        const monitors = Main.layoutManager.monitors ?? [];
        const currentIdx = global.display?.get_current_monitor?.() ?? 0;
        const primaryIdx = Main.layoutManager.primaryIndex ?? 0;
        return monitors[currentIdx] ?? monitors[primaryIdx] ?? Main.layoutManager.primaryMonitor ?? null;
    }

    _isBauchbindePaused() {
        const enabled = Boolean(this._settings?.get_boolean('bauchbinde-enabled'));
        const isLocked = Boolean(Main.sessionMode?.isLocked);
        const normState = normalizeIndicatorState(this._lastIndicatorState);
        const dnd = normState.routing_mode === 'dnd' || !readGnomeShowBanners();
        const phoneCallActive = this._activeCallNotifications.size > 0 || normState.phone_call_active;
        const monitor = this._resolveBauchbindeMonitor();
        const focusWin = global.display?.get_focus_window?.();
        const hasFullscreen = Boolean(monitor?.inFullscreen) || Boolean(focusWin?.is_fullscreen?.());
        return shouldPauseBauchbinde({
            enabled,
            isLocked,
            dnd,
            phoneCallActive,
            hasFullscreen,
        });
    }

    _showBauchbinde(rawPayload) {
        if (!this._bauchbinde || this._isBauchbindePaused())
            return false;
        const defaultDur = this._settings?.get_int('bauchbinde-duration-ms') || BAUCHBINDE_DEFAULT_DURATION_MS;
        const payload = normalizeBauchbindePayload(rawPayload, defaultDur);
        if (!payload.text)
            return false;
        const monitor = this._resolveBauchbindeMonitor();
        if (!monitor)
            return false;
        return this._bauchbinde.show(payload, monitor);
    }

    _resolveBauchbindeSourcePath() {
        const raw = (this._settings?.get_string('bauchbinde-source-file') ?? '').trim();
        if (!raw)
            return null;
        const expanded = raw.startsWith('~/')
            ? GLib.build_filenamev([GLib.get_home_dir(), raw.slice(2)])
            : raw;
        if (!isSafePathUnderHome(expanded, GLib.get_home_dir()))
            return null;
        return expanded;
    }

    _stopBauchbindeRotationTimer() {
        if (this._bauchbindeTimerId) {
            try {
                GLib.Source.remove(this._bauchbindeTimerId);
            } catch (_err) {
                // Ignore
            }
            this._bauchbindeTimerId = 0;
        }
    }

    _syncBauchbindeRotationTimer() {
        this._stopBauchbindeRotationTimer();
        if (!this._settings?.get_boolean('bauchbinde-enabled') || Main.sessionMode?.isLocked)
            return;
        const sourcePath = this._resolveBauchbindeSourcePath();
        if (!sourcePath)
            return;
        try {
            if (!Gio.File.new_for_path(sourcePath).query_exists(null))
                return;
        } catch (_err) {
            return;
        }
        const intervalSec = Math.max(
            5,
            Math.min(3600, this._settings.get_int('bauchbinde-interval-sec') || 30)
        );
        this._bauchbindeTimerId = GLib.timeout_add_seconds(
            GLib.PRIORITY_DEFAULT_IDLE,
            intervalSec,
            () => {
                if (!this._settings?.get_boolean('bauchbinde-enabled') || Main.sessionMode?.isLocked) {
                    this._bauchbindeTimerId = 0;
                    return GLib.SOURCE_REMOVE;
                }
                const currentPath = this._resolveBauchbindeSourcePath();
                if (!currentPath) {
                    this._bauchbindeTimerId = 0;
                    return GLib.SOURCE_REMOVE;
                }
                if (this._isBauchbindePaused())
                    return GLib.SOURCE_CONTINUE;
                const lines = parseBauchbindeLines(readBauchbindeFileSync(currentPath));
                if (lines.length === 0)
                    return GLib.SOURCE_CONTINUE;
                const line = lines[this._bauchbindeLineIndex % lines.length];
                this._bauchbindeLineIndex = (this._bauchbindeLineIndex + 1) % lines.length;
                const label = GLib.path_get_basename(currentPath);
                this._showBauchbinde({
                    text: line,
                    title: '',
                    level: 'info',
                    source: label,
                });
                return GLib.SOURCE_CONTINUE;
            }
        );
    }
}
