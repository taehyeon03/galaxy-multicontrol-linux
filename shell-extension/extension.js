// Galaxy Multi Control - GNOME Shell side.
// * Pressure barrier on the shared screen edge (same mechanism as GNOME hot corners)
//   -> tells the daemon "switch to tablet" with the exact pointer position.
// * Shows where control is: edge glow, sliding chip animation, top-bar indicator.
// * Hides the laptop cursor while the tablet has control and warps it back on return.
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as Layout from 'resource:///org/gnome/shell/ui/layout.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BUS_NAME = 'io.github.GalaxyMultiControl.Shell';
const OBJ_PATH = '/io/github/GalaxyMultiControl/Shell';
const IFACE = `
<node>
  <interface name="io.github.GalaxyMultiControl.Shell">
    <method name="SetEdge">
      <arg type="s" direction="in" name="side"/>
      <arg type="i" direction="in" name="x"/>
      <arg type="i" direction="in" name="y"/>
      <arg type="i" direction="in" name="w"/>
      <arg type="i" direction="in" name="h"/>
    </method>
    <method name="SetState">
      <arg type="s" direction="in" name="state"/>
      <arg type="d" direction="in" name="along"/>
      <arg type="s" direction="in" name="label"/>
    </method>
    <method name="SetHotkey">
      <arg type="s" direction="in" name="label"/>
    </method>
    <method name="SetClipboardText">
      <arg type="s" direction="in" name="text"/>
    </method>
    <method name="SetClipboardImage">
      <arg type="s" direction="in" name="path"/>
    </method>
    <method name="GetClipboard">
      <arg type="s" direction="out" name="kind"/>
      <arg type="s" direction="out" name="data"/>
    </method>
    <method name="Ping">
      <arg type="s" direction="out" name="version"/>
    </method>
    <signal name="EdgeHit">
      <arg type="d" name="along"/>
    </signal>
  </interface>
</node>`;

const GLOW = 40;   // px, width of the edge glow
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'];

export default class GalaxyMultiControl extends Extension {
    enable() {
        this._edge = null;          // {side, x, y, w, h}
        this._state = 'offline';
        this._label = '태블릿';
        this._hotkey = 'Ctrl+Alt+M';     // the daemon sends the one set in the settings app
        this._pressure = null;
        this._barrier = null;
        this._chip = null;
        // GNOME 47+: backend.get_cursor_tracker(); GNOME 45/46: CursorTracker.get_for_display()
        this._cursorTracker = global.backend.get_cursor_tracker?.() ??
            Meta.CursorTracker.get_for_display(global.display);

        this._glow = new St.Widget({reactive: false, opacity: 0, visible: false});
        Main.layoutManager.uiGroup.add_child(this._glow);

        this._indicator = new PanelMenu.Button(0.0, 'Galaxy Multi Control', false);
        this._icon = new St.Icon({icon_name: 'input-tablet-symbolic', style_class: 'gmc-panel-icon'});
        this._indicator.add_child(this._icon);
        this._statusItem = new PopupMenu.PopupMenuItem('', {reactive: false});
        this._indicator.menu.addMenuItem(this._statusItem);
        this._indicator.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._indicator.menu.addAction('설정 열기', () => this._openSettings());
        Main.panel.addToStatusArea(this.uuid, this._indicator);
        this._indicator.visible = false;

        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, this);
        this._dbus.export(Gio.DBus.session, OBJ_PATH);
        this._ownId = Gio.bus_own_name(Gio.BusType.SESSION, BUS_NAME,
            Gio.BusNameOwnerFlags.REPLACE, null, null, null);

        this._monitorsId = Main.layoutManager.connect('monitors-changed', () => this._rebuildBarrier());
    }

    disable() {
        Main.layoutManager.disconnect(this._monitorsId);
        if (this._ownId)
            Gio.bus_unown_name(this._ownId);
        this._dbus.unexport();
        this._dbus = null;
        this._destroyBarrier();
        this._cursorTracker.set_pointer_visible(true);
        this._chip?.destroy();
        this._chip = null;
        this._glow.destroy();
        this._glow = null;
        this._indicator.destroy();
        this._indicator = null;
    }

    // ---------------------------------------------------------------- D-Bus methods
    Ping() {
        return '1';
    }

    SetClipboardText(text) {
        St.Clipboard.get_default().set_text(St.ClipboardType.CLIPBOARD, text);
    }

    // Laptop clipboard for the daemon (sent to the tablet on switch):
    // ('text', text), (image mime, path of a file holding it) or ('', '').
    // wl-paste can stall on GNOME, the shell reads its own clipboard directly.
    GetClipboardAsync(params, invocation) {
        const clip = St.Clipboard.get_default();
        const CB = St.ClipboardType.CLIPBOARD;
        const types = clip.get_mimetypes(CB) ?? [];
        if (types.some(t => t.startsWith('text/plain') || t === 'UTF8_STRING' || t === 'STRING')) {
            clip.get_text(CB, (_c, text) =>
                invocation.return_value(new GLib.Variant('(ss)', ['text', text ?? ''])));
            return;
        }
        const mime = IMAGE_TYPES.find(m => types.includes(m));
        if (!mime) {
            invocation.return_value(new GLib.Variant('(ss)', ['', '']));
            return;
        }
        clip.get_content(CB, mime, (_c, bytes) => {
            let result = ['', ''];
            try {
                if (bytes && bytes.get_size() > 0) {
                    const path = GLib.build_filenamev([GLib.get_user_runtime_dir(), 'galaxy-mc-laptop-clip']);
                    Gio.File.new_for_path(path).replace_contents(bytes.toArray(), null, false,
                        Gio.FileCreateFlags.PRIVATE | Gio.FileCreateFlags.REPLACE_DESTINATION, null);
                    result = [mime, path];
                }
            } catch (e) {
                logError(e, 'Galaxy Multi Control: clipboard image');
            }
            invocation.return_value(new GLib.Variant('(ss)', result));
        });
    }

    SetClipboardImage(path) {
        const [ok, bytes] = Gio.File.new_for_path(path).load_contents(null);
        if (!ok)
            return;
        const mime = path.toLowerCase().endsWith('.png') ? 'image/png' : 'image/jpeg';
        St.Clipboard.get_default().set_content(St.ClipboardType.CLIPBOARD, mime, new GLib.Bytes(bytes));
    }

    SetEdge(side, x, y, w, h) {
        this._edge = w > 0 && h > 0 ? {side, x, y, w, h} : null;
        this._layoutGlow();
        this._rebuildBarrier();
    }

    SetHotkey(label) {
        this._hotkey = label || 'Ctrl+Alt+M';
        if (this._indicator)
            this._updateIndicator();
    }

    SetState(state, along, label) {
        const prev = this._state;
        this._state = state;
        if (label)
            this._label = label;
        this._updateIndicator();
        if ((prev === 'offline') !== (state === 'offline'))
            this._rebuildBarrier();     // no barrier while the daemon is offline

        if (state === 'tablet' && prev !== 'tablet') {
            this._cursorTracker.set_pointer_visible(false);
            this._animateGlow(true);
            this._animateChip(true, along);
        } else if (state !== 'tablet' && prev === 'tablet') {
            if (state === 'laptop' && along >= 0)
                this._warp(along);
            this._cursorTracker.set_pointer_visible(true);
            this._animateGlow(false);
            if (state === 'laptop')
                this._animateChip(false, along);
            this._rebuildBarrier();
        }
    }

    // ---------------------------------------------------------------- barrier
    _destroyBarrier() {
        if (this._pressure) {
            this._pressure.destroy();   // only disconnects
            this._pressure = null;
        }
        this._barrier?.destroy();
        this._barrier = null;
    }

    _rebuildBarrier() {
        this._destroyBarrier();
        const e = this._edge;
        if (!e || this._state === 'offline')
            return;
        let x1, x2, y1, y2, dir;
        if (e.side === 'right') {
            x1 = x2 = e.x; y1 = e.y; y2 = e.y + e.h;
            dir = Meta.BarrierDirection.NEGATIVE_X;
        } else if (e.side === 'left') {
            x1 = x2 = e.x + 1; y1 = e.y; y2 = e.y + e.h;
            dir = Meta.BarrierDirection.POSITIVE_X;
        } else if (e.side === 'top') {
            y1 = y2 = e.y; x1 = e.x; x2 = e.x + e.w;
            dir = Meta.BarrierDirection.POSITIVE_Y;
        } else {
            y1 = y2 = e.y + 1; x1 = e.x; x2 = e.x + e.w;
            dir = Meta.BarrierDirection.NEGATIVE_Y;
        }
        this._pressure = new Layout.PressureBarrier(20, 1000, Shell.ActionMode.ALL);
        this._pressure.connect('trigger', () => this._onTrigger());
        this._barrier = new Meta.Barrier({backend: global.backend, x1, x2, y1, y2, directions: dir});
        this._pressure.addBarrier(this._barrier);
    }

    _onTrigger() {
        if (!this._edge || this._state === 'tablet')
            return;
        const [px, py] = global.get_pointer();
        const vert = this._edge.side === 'left' || this._edge.side === 'right';
        this._dbus?.emit_signal('EdgeHit', new GLib.Variant('(d)', [vert ? py : px]));
    }

    _warp(along) {
        const e = this._edge;
        if (!e)
            return;
        const inset = 3;
        let x, y;
        if (e.side === 'right')
            [x, y] = [e.x - inset, along];
        else if (e.side === 'left')
            [x, y] = [e.x + inset, along];
        else if (e.side === 'top')
            [x, y] = [along, e.y + inset];
        else
            [x, y] = [along, e.y - inset];
        Clutter.get_default_backend().get_default_seat().warp_pointer(Math.round(x), Math.round(y));
    }

    // ---------------------------------------------------------------- visuals
    _layoutGlow(rgb = '192, 97, 203') {
        const e = this._edge;
        if (!e) {
            this._glow.visible = false;
            return;
        }
        // purple: tablet has control; blue: control came back to the laptop
        const purple = `rgba(${rgb}, 0.95)`;
        const clear = `rgba(${rgb}, 0)`;
        let x, y, w, h, style;
        if (e.side === 'right') {
            [x, y, w, h] = [e.x + 1 - GLOW, e.y, GLOW, e.h];
            style = `background-gradient-direction: horizontal; background-gradient-start: ${clear}; background-gradient-end: ${purple};`;
        } else if (e.side === 'left') {
            [x, y, w, h] = [e.x, e.y, GLOW, e.h];
            style = `background-gradient-direction: horizontal; background-gradient-start: ${purple}; background-gradient-end: ${clear};`;
        } else if (e.side === 'top') {
            [x, y, w, h] = [e.x, e.y, e.w, GLOW];
            style = `background-gradient-direction: vertical; background-gradient-start: ${purple}; background-gradient-end: ${clear};`;
        } else {
            [x, y, w, h] = [e.x, e.y + 1 - GLOW, e.w, GLOW];
            style = `background-gradient-direction: vertical; background-gradient-start: ${clear}; background-gradient-end: ${purple};`;
        }
        this._glow.set_position(x, y);
        this._glow.set_size(w, h);
        this._glow.set_style(style);
    }

    _animateGlow(on) {
        const g = this._glow;
        g.remove_all_transitions();
        Main.layoutManager.uiGroup.set_child_above_sibling(g, null);
        if (on) {
            this._layoutGlow();
            g.visible = true;
            g.opacity = 0;
            g.ease({
                opacity: 255, duration: 180, mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                // stay visible ~3 s in total, then fade away so it does not get in the way
                onComplete: () => g.ease({
                    opacity: 0, duration: 600, delay: 2200, mode: Clutter.AnimationMode.EASE_IN_QUAD,
                    onComplete: () => {
                        g.visible = false;
                    },
                }),
            });
        } else {
            // blue flash on the shared edge, then fade out
            this._layoutGlow('98, 160, 234');
            g.visible = true;
            g.ease({
                opacity: 255, duration: 150, mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                onComplete: () => g.ease({
                    opacity: 0, duration: 650, delay: 250, mode: Clutter.AnimationMode.EASE_IN_QUAD,
                    onComplete: () => {
                        g.visible = false;
                        this._layoutGlow();
                    },
                }),
            });
        }
    }

    _animateChip(toTablet, along) {
        const e = this._edge;
        if (!e)
            return;
        this._chip?.destroy();
        const chip = new St.BoxLayout({
            style_class: `gmc-chip ${toTablet ? 'gmc-to-tablet' : 'gmc-to-laptop'}`,
            reactive: false, opacity: 0,
        });
        chip.add_child(new St.Icon({
            icon_name: toTablet ? 'input-tablet-symbolic' : 'computer-symbolic',
            style_class: 'gmc-chip-icon',
        }));
        const arrows = {right: ['→', '←'], left: ['←', '→'], top: ['↑', '↓'], bottom: ['↓', '↑']}[e.side];
        chip.add_child(new St.Label({
            text: toTablet ? `${this._label} ${arrows[0]}` : `${arrows[1]} 노트북`,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        Main.layoutManager.uiGroup.add_child(chip);
        this._chip = chip;

        const [cw, ch] = chip.get_preferred_size().map(s => s[1]);
        const gap = 56;
        const vert = e.side === 'left' || e.side === 'right';
        let x, y, dx = 0, dy = 0;
        if (vert) {
            y = Math.max(e.y, Math.min(e.y + e.h - ch, along - ch / 2));
            x = e.side === 'right' ? e.x - cw - gap : e.x + gap;
            dx = e.side === 'right' ? 1 : -1;
        } else {
            x = Math.max(e.x, Math.min(e.x + e.w - cw, along - cw / 2));
            y = e.side === 'top' ? e.y + gap : e.y - ch - gap;
            dy = e.side === 'top' ? -1 : 1;
        }
        chip.set_position(Math.round(x), Math.round(y));
        const travel = 70;
        const done = () => {
            if (this._chip === chip)
                this._chip = null;
            chip.destroy();
        };
        if (toTablet) {
            // appears where the cursor left, then slides out through the edge
            chip.translation_x = 0;
            chip.translation_y = 0;
            chip.ease({
                opacity: 255, duration: 140, mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                onComplete: () => chip.ease({
                    translation_x: dx * travel, translation_y: dy * travel, opacity: 0,
                    duration: 520, delay: 260, mode: Clutter.AnimationMode.EASE_IN_CUBIC,
                    onComplete: done,
                }),
            });
        } else {
            // slides in from the edge to where the cursor came back, then fades
            chip.translation_x = dx * travel;
            chip.translation_y = dy * travel;
            chip.ease({
                translation_x: 0, translation_y: 0, opacity: 255,
                duration: 380, mode: Clutter.AnimationMode.EASE_OUT_CUBIC,
                onComplete: () => chip.ease({
                    opacity: 0, duration: 400, delay: 650, mode: Clutter.AnimationMode.EASE_IN_QUAD,
                    onComplete: done,
                }),
            });
        }
    }

    _updateIndicator() {
        const ind = this._indicator;
        ind.visible = this._state !== 'offline';
        ind.remove_style_class_name('gmc-panel-active');
        ind.remove_style_class_name('gmc-panel-off');
        let text;
        if (this._state === 'tablet') {
            ind.add_style_class_name('gmc-panel-active');
            text = `${this._label} 제어 중 (${this._hotkey}: 노트북으로)`;
        } else if (this._state === 'disconnected') {
            ind.add_style_class_name('gmc-panel-off');
            text = '태블릿 연결 안 됨';
        } else {
            text = '노트북 제어 중';
        }
        this._statusItem.label.text = text;
    }

    _openSettings() {
        const app = Shell.AppSystem.get_default().lookup_app('io.github.galaxy_multicontrol.desktop');
        if (app)
            app.activate();
        else
            GLib.spawn_command_line_async('galaxy-multicontrol');
    }
}
