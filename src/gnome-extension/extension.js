import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';

/**
 * Single static PanelMenu.Button subclass registered once per GNOME Shell process.
 * Hot-reloaded runtime.js instances compose this button without registering new GTypes.
 */
const MyPaiPanelButton = GObject.registerClass(
class MyPaiPanelButton extends PanelMenu.Button {
    _init(menuAlignment, nameText, onPrimaryClick = null) {
        super._init(menuAlignment, nameText, false);
        this._onPrimaryClick = onPrimaryClick;
    }

    vfunc_event(event) {
        if (event.type() === Clutter.EventType.BUTTON_PRESS) {
            const button = event.get_button();
            if (button === Clutter.BUTTON_PRIMARY && typeof this._onPrimaryClick === 'function') {
                if (this.menu.isOpen)
                    this.menu.close();
                this._onPrimaryClick();
                return Clutter.EVENT_STOP;
            }
            if (button === Clutter.BUTTON_SECONDARY) {
                this.menu.toggle();
                return Clutter.EVENT_STOP;
            }
        }
        return super.vfunc_event(event);
    }
});

/**
 * Thin hot-reload bootstrap loader for mypai@mypai on GNOME Shell 51 Wayland.
 * Each disable()/enable() cycle dynamically imports runtime.js?rev=<N> from disk,
 * while GNOME Shell natively reloads stylesheet.css and getSettings() re-reads gschemas.compiled.
 */
export default class MyPaiExtension extends Extension {
    constructor(metadata) {
        super(metadata);
        this._rev = 0;
        this._enabled = false;
        this._runtime = null;
    }

    createPanelButton(menuAlignment, nameText, onPrimaryClick = null) {
        return new MyPaiPanelButton(menuAlignment, nameText, onPrimaryClick);
    }

    enable() {
        this._enabled = true;
        const rev = ++this._rev;
        const runtimeUri = `${this.dir.get_child('runtime.js').get_uri()}?rev=${rev}`;
        import(runtimeUri).then(mod => {
            if (!this._enabled || rev !== this._rev)
                return;
            const runtime = new mod.MyPaiRuntime(this);
            this._runtime = runtime;
            runtime.enable();
        }).catch(err => {
            logError(err, `[${this.uuid}] failed to load runtime.js (rev ${rev})`);
        });
    }

    disable() {
        this._enabled = false;
        this._rev += 1;
        if (this._runtime) {
            try {
                this._runtime.disable();
            } finally {
                this._runtime = null;
            }
        }
    }
}
