import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

const DROPDOWN_APP_ID = 'org.mypai.Dropdown';
const DROPDOWN_BUS_NAME = 'org.mypai.Dropdown';
const DROPDOWN_OBJECT_PATH = '/org/mypai/Dropdown';
const DROPDOWN_INTERFACE = 'org.mypai.Dropdown';

const BRIDGE_BUS_NAME = 'org.mypai.DesktopBridge';
const BRIDGE_OBJECT_PATH = '/org/mypai/DesktopBridge';
const BRIDGE_INTERFACE = 'org.mypai.DesktopBridge';

const DEFAULT_HEIGHT_RATIO = 0.75;
const MIN_HEIGHT_RATIO = 0.40;
const MAX_HEIGHT_RATIO = 0.95;

const LED_COLORS = ['indigo', 'rose', 'amber', 'emerald', 'slate', 'neutral'];
const ROUTING_MODES = [
    ['auto', 'Routing: Auto'],
    ['desktop', 'Routing: Desktop'],
    ['mobile', 'Routing: Mobile'],
    ['dnd', 'Routing: DND'],
];

const BRIDGE_IFACE_XML = `
<node>
  <interface name="${BRIDGE_INTERFACE}">
    <method name="GetIndicatorState">
      <arg type="a{sv}" name="state" direction="out"/>
    </method>
    <method name="ToggleDropdown">
      <arg type="b" name="ok" direction="out"/>
    </method>
    <method name="ShowDropdown">
      <arg type="s" name="focus_target" direction="in"/>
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
    <signal name="IndicatorStateChanged">
      <arg type="a{sv}" name="state"/>
    </signal>
  </interface>
</node>
`;

const BridgeProxy = Gio.DBusProxy.makeProxyWrapper(BRIDGE_IFACE_XML);

function clampHeightRatio(value) {
    const num = Number(value);
    if (!Number.isFinite(num))
        return DEFAULT_HEIGHT_RATIO;
    return Math.max(MIN_HEIGHT_RATIO, Math.min(MAX_HEIGHT_RATIO, num));
}

function isDropdownWindow(metaWindow) {
    if (!metaWindow)
        return false;
    const appId = (metaWindow.get_gtk_application_id?.() ?? '').trim();
    if (appId === DROPDOWN_APP_ID)
        return true;
    const wmClass = (metaWindow.get_wm_class?.() ?? '').trim();
    const wmInst = (metaWindow.get_wm_class_instance?.() ?? '').trim();
    return wmClass === DROPDOWN_APP_ID || wmInst === DROPDOWN_APP_ID;
}

function computeQuakeGeometry(monitor, panelHeight, heightRatio) {
    const ratio = clampHeightRatio(heightRatio);
    const effPanel = Math.max(0, Math.round(panelHeight ?? 0));
    const usableHeight = Math.max(240, monitor.height - effPanel);
    const height = Math.max(240, Math.min(usableHeight, Math.round(usableHeight * ratio)));
    return {
        x: monitor.x,
        y: monitor.y + effPanel,
        width: monitor.width,
        height,
    };
}

function formatCompactBadge(state) {
    const ap = Math.max(0, Number(state.ap_count ?? 0) | 0);
    const ak = Math.max(0, Number(state.ak_count ?? 0) | 0);
    const pending = ap + ak > 0 ? ap + ak : Math.max(0, Number(state.attention_count ?? 0) | 0);
    const urgent = Math.max(0, Number(state.urgent_count ?? 0) | 0);
    const parts = [];
    if (pending > 0)
        parts.push(`${pending}`);
    if (urgent > 0)
        parts.push(`${urgent}⚡`);
    return parts.join(' · ');
}

function normalizeIndicatorState(rawDict) {
    // Strictly non-PII allowlist: zero message text, titles, sender names, or tokens.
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

    return {
        led_color: ledColor,
        ap_count: Math.max(0, Number(unwrap('ap_count') ?? 0) | 0),
        ak_count: Math.max(0, Number(unwrap('ak_count') ?? 0) | 0),
        in_count: Math.max(0, Number(unwrap('in_count') ?? 0) | 0),
        attention_count: Math.max(0, Number(unwrap('attention_count') ?? 0) | 0),
        urgent_count: Math.max(0, Number(unwrap('urgent_count') ?? 0) | 0),
        routing_mode: routingMode,
        mic_mode: micRaw,
    };
}

const MyPaiTopBarIndicator = GObject.registerClass(
class MyPaiTopBarIndicator extends PanelMenu.Button {
    _init(actions) {
        super._init(0.5, 'MyPAI', false);
        this._actions = actions;
        this._state = normalizeIndicatorState({});
        this._routingItems = new Map();

        const box = new St.BoxLayout({
            style_class: 'mypai-indicator-box',
            y_align: Clutter.ActorAlign.CENTER,
        });

        this._mpLabel = new St.Label({
            text: 'MP',
            style_class: 'mypai-mp-label',
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(this._mpLabel);

        this._ledDot = new St.Widget({
            style_class: 'mypai-led-dot mypai-led-slate',
            y_align: Clutter.ActorAlign.CENTER,
        });
        box.add_child(this._ledDot);

        this._badgeLabel = new St.Label({
            text: '',
            style_class: 'mypai-badge-label',
            y_align: Clutter.ActorAlign.CENTER,
            visible: false,
        });
        box.add_child(this._badgeLabel);

        this.add_child(box);
        this._buildMenu();
        this.applyState(this._state);
    }

    _buildMenu() {
        for (const [mode, label] of ROUTING_MODES) {
            const item = new PopupMenu.PopupMenuItem(label);
            item.connect('activate', () => this._actions.setRoutingMode(mode));
            this.menu.addMenuItem(item);
            this._routingItems.set(mode, item);
        }

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        this._dictateItem = new PopupMenu.PopupMenuItem('Dictate (Ctrl+Alt+Space)');
        this._dictateItem.connect('activate', () => this._actions.toggleDictation());
        this.menu.addMenuItem(this._dictateItem);

        this._voiceNoteItem = new PopupMenu.PopupMenuItem('Voice Note (Super+Shift+E)');
        this._voiceNoteItem.connect('activate', () => this._actions.toggleVoiceNote());
        this.menu.addMenuItem(this._voiceNoteItem);

        const voiceLiveItem = new PopupMenu.PopupMenuItem('Live Voice Chat (Super+Shift+C)');
        voiceLiveItem.connect('activate', () => this._actions.showVoiceLive());
        this.menu.addMenuItem(voiceLiveItem);

        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());

        const captureItem = new PopupMenu.PopupMenuItem('Capture Screen (Super+Shift+S)');
        captureItem.connect('activate', () => this._actions.captureScreen());
        this.menu.addMenuItem(captureItem);

        const wishItem = new PopupMenu.PopupMenuItem('Capture UI Wish');
        wishItem.connect('activate', () => this._actions.captureUiWish());
        this.menu.addMenuItem(wishItem);

        const browserItem = new PopupMenu.PopupMenuItem('Open Full Browser (Super+Shift+D)');
        browserItem.connect('activate', () => this._actions.openFullBrowser('/ui#/chat'));
        this.menu.addMenuItem(browserItem);
    }

    vfunc_event(event) {
        const eventType = event.type();
        if (eventType === Clutter.EventType.BUTTON_PRESS) {
            const button = event.get_button();
            if (button === Clutter.BUTTON_PRIMARY) {
                if (this.menu.isOpen)
                    this.menu.close();
                this._actions.toggleDropdown();
                return Clutter.EVENT_STOP;
            }
            if (button === Clutter.BUTTON_SECONDARY) {
                this.menu.toggle();
                return Clutter.EVENT_STOP;
            }
        }
        return super.vfunc_event(event);
    }

    applyState(rawState) {
        this._state = normalizeIndicatorState(rawState);

        for (const color of LED_COLORS)
            this._ledDot.remove_style_class_name(`mypai-led-${color}`);
        this._ledDot.add_style_class_name(`mypai-led-${this._state.led_color}`);

        const badgeText = formatCompactBadge(this._state);
        this._badgeLabel.text = badgeText;
        this._badgeLabel.visible = badgeText.length > 0;
        if (this._state.urgent_count > 0)
            this._badgeLabel.add_style_class_name('mypai-badge-urgent');
        else
            this._badgeLabel.remove_style_class_name('mypai-badge-urgent');

        for (const [mode, item] of this._routingItems.entries()) {
            item.setOrnament(
                mode === this._state.routing_mode
                    ? PopupMenu.Ornament.DOT
                    : PopupMenu.Ornament.NONE
            );
        }

        if (this._dictateItem) {
            this._dictateItem.label.text = this._state.mic_mode === 'dictation'
                ? 'Stop Dictation (Ctrl+Alt+Space)'
                : 'Dictate (Ctrl+Alt+Space)';
        }
        if (this._voiceNoteItem) {
            this._voiceNoteItem.label.text = this._state.mic_mode === 'voice_note'
                ? 'Stop Voice Note (Super+Shift+E)'
                : 'Voice Note (Super+Shift+E)';
        }
    }
});

export default class MyPaiDropdownExtension extends Extension {
    enable() {
        this._heightRatio = DEFAULT_HEIGHT_RATIO;
        this._windowCreatedId = 0;
        this._monitorsChangedId = 0;
        this._windowSignals = new Map();
        this._bridgeProxy = null;
        this._bridgeSignalId = 0;
        this._bridgeOwnerId = 0;

        this._indicator = new MyPaiTopBarIndicator({
            toggleDropdown: () => this._toggleDropdown(),
            setRoutingMode: mode => this._callBridge('SetRoutingMode', new GLib.Variant('(s)', [mode])),
            toggleDictation: () => this._callBridge('ToggleDictation', null),
            toggleVoiceNote: () => this._callBridge('ToggleVoiceNote', null),
            showVoiceLive: () => this._callBridge('ShowVoiceLive', null),
            captureScreen: () => this._callBridge('CaptureScreen', null),
            captureUiWish: () => this._callBridge('CaptureUiWish', null),
            openFullBrowser: route => this._callBridge('OpenFullBrowser', new GLib.Variant('(s)', [route])),
        });
        Main.panel.addToStatusArea(this.uuid, this._indicator, 1, 'right');

        this._windowCreatedId = global.display.connect('window-created', (_display, win) => {
            if (isDropdownWindow(win))
                this._trackDropdownWindow(win);
        });
        this._monitorsChangedId = Main.layoutManager.connect('monitors-changed', () => {
            this._repositionExistingDropdownWindows();
        });

        this._repositionExistingDropdownWindows();
        this._connectBridgeProxy();
    }

    disable() {
        if (this._windowCreatedId) {
            global.display.disconnect(this._windowCreatedId);
            this._windowCreatedId = 0;
        }
        if (this._monitorsChangedId) {
            Main.layoutManager.disconnect(this._monitorsChangedId);
            this._monitorsChangedId = 0;
        }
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
            if (this._bridgeOwnerId) {
                this._bridgeProxy.disconnect(this._bridgeOwnerId);
                this._bridgeOwnerId = 0;
            }
            this._bridgeProxy = null;
        }

        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }

    _connectBridgeProxy() {
        try {
            this._bridgeProxy = new BridgeProxy(
                Gio.DBus.session,
                BRIDGE_BUS_NAME,
                BRIDGE_OBJECT_PATH,
                (proxy, error) => {
                    if (error || !proxy || !this._indicator)
                        return;
                    this._refreshIndicatorState();
                },
                null,
                Gio.DBusProxyFlags.DO_NOT_AUTO_START
            );
            this._bridgeSignalId = this._bridgeProxy.connectSignal(
                'IndicatorStateChanged',
                (_proxy, _sender, [stateDict]) => {
                    if (this._indicator)
                        this._indicator.applyState(stateDict);
                }
            );
            this._bridgeOwnerId = this._bridgeProxy.connect('notify::g-name-owner', () => {
                if (this._bridgeProxy?.g_name_owner)
                    this._refreshIndicatorState();
                else if (this._indicator)
                    this._indicator.applyState({});
            });
        } catch (_err) {
            this._bridgeProxy = null;
        }
    }

    _refreshIndicatorState() {
        if (!this._bridgeProxy || !this._bridgeProxy.g_name_owner)
            return;
        this._bridgeProxy.GetIndicatorStateRemote((result, error) => {
            if (error || !result || !this._indicator)
                return;
            this._indicator.applyState(result[0]);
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

    _toggleDropdown() {
        Gio.DBus.session.call(
            DROPDOWN_BUS_NAME,
            DROPDOWN_OBJECT_PATH,
            DROPDOWN_INTERFACE,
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
                    this._callBridge('ToggleDropdown', null);
                }
            }
        );
    }

    _repositionExistingDropdownWindows() {
        for (const actor of global.get_window_actors()) {
            const win = actor?.meta_window;
            if (isDropdownWindow(win))
                this._trackDropdownWindow(win);
        }
    }

    _trackDropdownWindow(metaWindow) {
        if (!this._windowSignals.has(metaWindow)) {
            const ids = [
                metaWindow.connect('shown', () => this._positionDropdownWindow(metaWindow)),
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
        this._positionDropdownWindow(metaWindow);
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

    _positionDropdownWindow(metaWindow) {
        if (!metaWindow)
            return;
        const monitorIdx = global.display.get_current_monitor();
        const monitor = Main.layoutManager.monitors[monitorIdx] ?? Main.layoutManager.primaryMonitor;
        if (!monitor)
            return;

        const panelHeight = monitor === Main.layoutManager.primaryMonitor
            ? (Main.panel?.height ?? 32)
            : 0;
        const geom = computeQuakeGeometry(monitor, panelHeight, this._heightRatio);

        try {
            if (typeof metaWindow.unmaximize === 'function')
                metaWindow.unmaximize(Meta.MaximizeFlags.BOTH);
            const activeWorkspace = global.workspace_manager?.get_active_workspace?.();
            if (activeWorkspace && typeof metaWindow.change_workspace === 'function')
                metaWindow.change_workspace(activeWorkspace);
            metaWindow.move_resize_frame(false, geom.x, geom.y, geom.width, geom.height);
        } catch (_err) {
            // Ignore transient Mutter geometry races
        }
        this._enforceSkipAndAbove(metaWindow);
    }
}
