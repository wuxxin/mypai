import Adw from 'gi://Adw';
import Gio from 'gi://Gio';
import Gtk from 'gi://Gtk';

import {ExtensionPreferences} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

const PANEL_POSITIONS = ['left', 'center', 'right'];
const PANEL_POSITION_LABELS = ['Left', 'Center', 'Right'];

const CONSOLE_MODES = ['half', 'full'];
const CONSOLE_MODE_LABELS = ['Half-GUI (50% docked)', 'Full-GUI (100% width)'];

const HALF_POSITIONS = ['left', 'center', 'right'];
const HALF_POSITION_LABELS = ['Left (all left · 0–50%)', 'Middle (centered · 25–75%)', 'Right (all right · 50–100%)'];

function bindEnumComboRow(settings, key, comboRow, values) {
    const syncFromSettings = () => {
        const current = settings.get_string(key);
        const idx = values.indexOf(current);
        if (idx >= 0 && comboRow.selected !== idx)
            comboRow.selected = idx;
    };

    syncFromSettings();
    const changedId = settings.connect(`changed::${key}`, syncFromSettings);
    comboRow.connect('notify::selected', () => {
        const nextVal = values[comboRow.selected];
        if (nextVal && settings.get_string(key) !== nextVal)
            settings.set_string(key, nextVal);
    });
    comboRow.connect('destroy', () => {
        settings.disconnect(changedId);
    });
}

export default class MyPaiPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();

        const page = new Adw.PreferencesPage({
            title: 'MyPAI',
            icon_name: 'preferences-system-symbolic',
        });

        const topBarGroup = new Adw.PreferencesGroup({
            title: 'Top Bar Layout',
            description: 'Configure hardware telemetry (myinfo), Activities button visibility, and the non-PII MyPAI status cluster.',
        });

        const hideActivitiesRow = new Adw.SwitchRow({
            title: 'Hide Activities Button',
            subtitle: 'Hide the top-left GNOME Overview / Activities button cleanly while enabled',
        });
        settings.bind(
            'hide-activities-button',
            hideActivitiesRow,
            'active',
            Gio.SettingsBindFlags.DEFAULT
        );
        topBarGroup.add(hideActivitiesRow);

        const showMyinfoRow = new Adw.SwitchRow({
            title: 'Show Hardware Telemetry (myinfo)',
            subtitle: 'Display CPU, reclaimable-free RAM (incl. ZFS ARC), iGPU/dGPU remaining GiB, and temperatures',
        });
        settings.bind(
            'show-myinfo',
            showMyinfoRow,
            'active',
            Gio.SettingsBindFlags.DEFAULT
        );
        topBarGroup.add(showMyinfoRow);

        const myinfoPosRow = new Adw.ComboRow({
            title: 'myinfo Top-Bar Position',
            subtitle: 'GNOME panel slot for the hardware telemetry strip (default: Left)',
            model: Gtk.StringList.new(PANEL_POSITION_LABELS),
        });
        bindEnumComboRow(settings, 'myinfo-position', myinfoPosRow, PANEL_POSITIONS);
        topBarGroup.add(myinfoPosRow);

        const showNetDiskRow = new Adw.SwitchRow({
            title: 'Show Net & Disk Rates',
            subtitle: 'Include compact Net ▼/▲ and Disk ▼/▲ rates inside myinfo',
        });
        settings.bind(
            'show-net-disk',
            showNetDiskRow,
            'active',
            Gio.SettingsBindFlags.DEFAULT
        );
        topBarGroup.add(showNetDiskRow);

        const refreshRow = new Adw.SpinRow({
            title: 'myinfo Refresh Interval (seconds)',
            subtitle: 'Active-only sysfs/proc sampling interval while unlocked',
            adjustment: new Gtk.Adjustment({
                lower: 1,
                upper: 30,
                step_increment: 1,
                page_increment: 5,
                value: settings.get_int('myinfo-refresh-seconds'),
            }),
        });
        settings.bind(
            'myinfo-refresh-seconds',
            refreshRow,
            'value',
            Gio.SettingsBindFlags.DEFAULT
        );
        topBarGroup.add(refreshRow);

        const mypaiPosRow = new Adw.ComboRow({
            title: 'MyPAI Status Cluster Position',
            subtitle: 'GNOME panel slot for MP LED, tok/s, active agents, and AP/AK badges (default: Right)',
            model: Gtk.StringList.new(PANEL_POSITION_LABELS),
        });
        bindEnumComboRow(settings, 'mypai-position', mypaiPosRow, PANEL_POSITIONS);
        topBarGroup.add(mypaiPosRow);

        page.add(topBarGroup);

        const consoleGroup = new Adw.PreferencesGroup({
            title: 'Console & Hotkeys',
            description: 'Right-docked Half-GUI (50%) and Full-GUI (100%) geometry plus locked German ISO QWERTZ global shortcuts.',
        });

        const consoleModeRow = new Adw.ComboRow({
            title: 'Default Console Geometry Mode',
            subtitle: 'Toggle live anytime with Super+Shift+Y or Alt+Shift+F',
            model: Gtk.StringList.new(CONSOLE_MODE_LABELS),
        });
        bindEnumComboRow(settings, 'default-console-mode', consoleModeRow, CONSOLE_MODES);
        consoleGroup.add(consoleModeRow);

        const halfPosRow = new Adw.ComboRow({
            title: 'Half-GUI Dock Position',
            subtitle: 'Left (0–50%), Middle (25–75% with left & right quarters), or Right (50–100%)',
            model: Gtk.StringList.new(HALF_POSITION_LABELS),
        });
        bindEnumComboRow(settings, 'half-console-position', halfPosRow, HALF_POSITIONS);
        consoleGroup.add(halfPosRow);

        const hotkeysInfo = [
            ['Super+Shift+<', 'Central MyPAI key: toggle Console'],
            ['Super+Shift+A', 'Open Console -> Attention Inbox'],
            ['Super+Shift+Y', 'Toggle Half (50%) <-> Full (100%) Console'],
            ['Super+Shift+S', 'Interactive Screen Capture (mypai-capture)'],
            ['Ctrl+Alt+Space', 'Voice 1: Dictate, Clean & Paste'],
            ['Super+Shift+E', 'Voice 2: Quick Voice Note'],
            ['Super+Shift+C', 'Voice 3: Live Voice / Audio Dock'],
        ];
        for (const [chord, desc] of hotkeysInfo) {
            const row = new Adw.ActionRow({
                title: chord,
                subtitle: desc,
            });
            consoleGroup.add(row);
        }

        page.add(consoleGroup);

        const bauchbindeGroup = new Adw.PreferencesGroup({
            title: 'Bauchbinde (Lower-Third Insert)',
            description: 'Smooth click-through lower-third overlay (auto-paused in DND, phone calls, and fullscreen windows).',
        });

        const bauchbindeEnabledRow = new Adw.SwitchRow({
            title: 'Enable Bauchbinde Overlay',
            subtitle: 'Allow programmatic lower-third inserts and optional local line rotation',
        });
        settings.bind(
            'bauchbinde-enabled',
            bauchbindeEnabledRow,
            'active',
            Gio.SettingsBindFlags.DEFAULT
        );
        bauchbindeGroup.add(bauchbindeEnabledRow);

        const bauchbindeSourceRow = new Adw.EntryRow({
            title: 'Local Line Source File (optional)',
        });
        settings.bind(
            'bauchbinde-source-file',
            bauchbindeSourceRow,
            'text',
            Gio.SettingsBindFlags.DEFAULT
        );
        bauchbindeGroup.add(bauchbindeSourceRow);

        const bauchbindeIntervalRow = new Adw.SpinRow({
            title: 'Rotation Interval (seconds)',
            subtitle: 'Seconds between lines when a local source file is configured (5–3600)',
            adjustment: new Gtk.Adjustment({
                lower: 5,
                upper: 3600,
                step_increment: 5,
                page_increment: 30,
                value: settings.get_int('bauchbinde-interval-sec'),
            }),
        });
        settings.bind(
            'bauchbinde-interval-sec',
            bauchbindeIntervalRow,
            'value',
            Gio.SettingsBindFlags.DEFAULT
        );
        bauchbindeGroup.add(bauchbindeIntervalRow);

        const bauchbindeDurationRow = new Adw.SpinRow({
            title: 'Default Display Duration (ms)',
            subtitle: 'How long each lower-third insert stays visible before fading out (1000–60000)',
            adjustment: new Gtk.Adjustment({
                lower: 1000,
                upper: 60000,
                step_increment: 500,
                page_increment: 2000,
                value: settings.get_int('bauchbinde-duration-ms'),
            }),
        });
        settings.bind(
            'bauchbinde-duration-ms',
            bauchbindeDurationRow,
            'value',
            Gio.SettingsBindFlags.DEFAULT
        );
        bauchbindeGroup.add(bauchbindeDurationRow);

        page.add(bauchbindeGroup);
        window.add(page);
    }
}
