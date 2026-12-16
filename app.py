#!/usr/bin/env python3
"""Galaxy Multi Control settings app (GTK4 + libadwaita)."""
import math
import os
import re
import shutil
import subprocess
import sys
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

import config  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.join(HERE, "core.py")
LOG_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                       "galaxy-multicontrol")
AUTOSTART = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                         "autostart", "galaxy-multicontrol.desktop")
MIN_OVERLAP = 15.0   # mm


def daemon_cmd():
    launcher = shutil.which("galaxy-multicontrol")
    if launcher:
        return [launcher, "--daemon"]
    return [sys.executable, CORE]


def start_daemon():
    os.makedirs(LOG_DIR, exist_ok=True)
    logf = open(os.path.join(LOG_DIR, "daemon.log"), "a")
    subprocess.Popen(daemon_cmd(), stdout=logf, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True, cwd=HERE)


# ---------------------------------------------------------------- arrangement canvas
class Arrangement(Gtk.DrawingArea):
    """Display-settings style layout: drag the tablet around the laptop."""

    def __init__(self, on_change):
        super().__init__()
        self.on_change = on_change
        self.set_content_height(320)
        self.set_hexpand(True)
        self.lmm = (340.0, 190.0)
        self.tmm = (237.0, 148.0)
        self.side = "right"
        self.off = 0.0
        self.tablet_name = "태블릿"
        self.connected = False
        self.active = False
        self.drag = None          # (start_x_mm, start_y_mm) while dragging
        self.free = None          # free tablet top-left in mm while dragging
        self.set_draw_func(self.draw)
        g = Gtk.GestureDrag()
        g.connect("drag-begin", self.on_begin)
        g.connect("drag-update", self.on_update)
        g.connect("drag-end", self.on_end)
        self.add_controller(g)
        m = Gtk.EventControllerMotion()
        m.connect("motion", self.on_motion)
        self.add_controller(m)

    # geometry in mm, laptop top-left at (0, 0)
    def tablet_pos(self):
        if self.free is not None:
            return self.free
        Lw, Lh = self.lmm
        Tw, Th = self.tmm
        return {"right": (Lw, self.off), "left": (-Tw, self.off),
                "top": (self.off, -Th), "bottom": (self.off, Lh)}[self.side]

    def transform(self, w, h):
        Lw, Lh = self.lmm
        Tw, Th = self.tmm
        span_w = Lw + 2 * Tw
        span_h = Lh + 2 * Th
        s = min((w - 40) / span_w, (h - 40) / span_h)
        ox = w / 2 - Lw * s / 2
        oy = h / 2 - Lh * s / 2
        return s, ox, oy

    def to_mm(self, x, y):
        s, ox, oy = self.transform(self.get_width(), self.get_height())
        return (x - ox) / s, (y - oy) / s

    def snap(self, fx, fy):
        Lw, Lh = self.lmm
        Tw, Th = self.tmm
        cx = fx + Tw / 2 - Lw / 2
        cy = fy + Th / 2 - Lh / 2
        nx = cx / ((Lw + Tw) / 2)
        ny = cy / ((Lh + Th) / 2)
        if abs(nx) >= abs(ny):
            side, off, L, T = ("right" if nx > 0 else "left"), fy, Lh, Th
        else:
            side, off, L, T = ("bottom" if ny > 0 else "top"), fx, Lw, Tw
        off = max(-(T - MIN_OVERLAP), min(L - MIN_OVERLAP, off))
        for magnet in (0.0, L - T, (L - T) / 2):     # align start / end / centre
            if abs(off - magnet) < 8:
                off = magnet
                break
        return side, round(off, 1)

    def on_begin(self, g, x, y):
        mx, my = self.to_mm(x, y)
        tx, ty = self.tablet_pos()
        Tw, Th = self.tmm
        if tx <= mx <= tx + Tw and ty <= my <= ty + Th:
            self.drag = (tx, ty)
            self.set_cursor(Gdk.Cursor.new_from_name("grabbing"))
        else:
            self.drag = None

    def on_update(self, g, dx, dy):
        if self.drag is None:
            return
        s, _, _ = self.transform(self.get_width(), self.get_height())
        self.free = (self.drag[0] + dx / s, self.drag[1] + dy / s)
        self.queue_draw()

    def on_end(self, g, dx, dy):
        if self.drag is None:
            return
        self.on_update(g, dx, dy)
        self.side, self.off = self.snap(*self.free)
        self.free = None
        self.drag = None
        self.set_cursor(Gdk.Cursor.new_from_name("grab"))
        self.queue_draw()
        self.on_change(self.side, self.off)

    def on_motion(self, c, x, y):
        if self.drag is not None:
            return
        mx, my = self.to_mm(x, y)
        tx, ty = self.tablet_pos()
        Tw, Th = self.tmm
        inside = tx <= mx <= tx + Tw and ty <= my <= ty + Th
        self.set_cursor(Gdk.Cursor.new_from_name("grab") if inside else None)

    # ---- drawing
    @staticmethod
    def rrect(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def label(self, cr, cx, cy, title, sub, rgb):
        cr.select_font_face("Sans", 0, 1)
        cr.set_font_size(15)
        ext = cr.text_extents(title)
        cr.set_source_rgb(*rgb)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy - 2)
        cr.show_text(title)
        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(12)
        ext = cr.text_extents(sub)
        cr.set_source_rgba(*rgb, 0.75)
        cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy + 16)
        cr.show_text(sub)

    def draw(self, area, cr, w, h):
        dark = Adw.StyleManager.get_default().get_dark()
        fg = (1, 1, 1) if dark else (0.13, 0.13, 0.15)
        s, ox, oy = self.transform(w, h)
        Lw, Lh = self.lmm
        Tw, Th = self.tmm
        tx, ty = self.tablet_pos()

        # laptop
        self.rrect(cr, ox, oy, Lw * s, Lh * s, 8)
        cr.set_source_rgba(0.21, 0.52, 0.89, 0.22 if not self.active else 0.12)
        cr.fill_preserve()
        cr.set_source_rgba(0.21, 0.52, 0.89, 1)
        cr.set_line_width(2)
        cr.stroke()
        self.label(cr, ox + Lw * s / 2, oy + Lh * s / 2, "노트북", f"{Lw:.0f} × {Lh:.0f} mm", fg)

        # tablet
        x, y = ox + tx * s, oy + ty * s
        self.rrect(cr, x, y, Tw * s, Th * s, 12)
        a = 0.30 if self.drag is not None else 0.22
        cr.set_source_rgba(0.57, 0.25, 0.85, a)
        cr.fill_preserve()
        cr.set_source_rgba(0.57, 0.25, 0.85, 1)
        cr.set_line_width(2)
        if not self.connected:
            cr.set_dash([6, 4])
        cr.stroke()
        cr.set_dash([])
        sub = f"{Tw:.0f} × {Th:.0f} mm" + ("" if self.connected else " · 연결 안 됨")
        self.label(cr, x + Tw * s / 2, y + Th * s / 2, self.tablet_name, sub, fg)

        # shared edge (where the cursor crosses)
        if self.drag is None:
            side = self.side
            off = self.off
            L = Lh if side in ("left", "right") else Lw
            T = Th if side in ("left", "right") else Tw
            a0, b0 = max(0, off), min(L, off + T)
            cr.set_source_rgba(1.0, 0.62, 0.1, 1)
            cr.set_line_width(5)
            cr.set_line_cap(1)
            if side == "right":
                cr.move_to(ox + Lw * s, oy + a0 * s); cr.line_to(ox + Lw * s, oy + b0 * s)
            elif side == "left":
                cr.move_to(ox, oy + a0 * s); cr.line_to(ox, oy + b0 * s)
            elif side == "top":
                cr.move_to(ox + a0 * s, oy); cr.line_to(ox + b0 * s, oy)
            else:
                cr.move_to(ox + a0 * s, oy + Lh * s); cr.line_to(ox + b0 * s, oy + Lh * s)
            cr.stroke()


# ---------------------------------------------------------------- window
class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Galaxy Multi Control")
        self.set_default_size(720, 860)
        self.cfg = config.load()
        self.save_id = 0
        self.daemon_started = False

        page = Adw.PreferencesPage()
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        self.set_content(tv)

        # --- status
        g = Adw.PreferencesGroup(title="연결")
        self.status_row = Adw.ActionRow(title="확인 중…")
        self.status_icon = Gtk.Image.new_from_icon_name("content-loading-symbolic")
        self.status_row.add_prefix(self.status_icon)
        self.service_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self.service_btn.connect("clicked", self.on_service)
        self.status_row.add_suffix(self.service_btn)
        g.add(self.status_row)
        hint = Adw.ActionRow(title="유선",
                             subtitle="USB 케이블로 연결하면 바로 잡혀요. 케이블이 있으면 유선이 우선이에요.")
        hint.add_prefix(Gtk.Image.new_from_icon_name("drive-removable-media-symbolic"))
        g.add(hint)
        self.ble_row = Adw.ActionRow(title="무선 (블루투스)")
        self.ble_row.add_prefix(Gtk.Image.new_from_icon_name("bluetooth-active-symbolic"))
        self.pair_btn = Gtk.Button(label="태블릿 추가", valign=Gtk.Align.CENTER)
        self.pair_btn.add_css_class("suggested-action")
        self.pair_btn.connect("clicked", lambda b: (config.ipc("pair"), GLib.timeout_add(300, self.refresh)))
        self.ble_row.add_suffix(self.pair_btn)
        g.add(self.ble_row)
        wl = Adw.SwitchRow(title="무선 사용", subtitle="끄면 블루투스로 광고하지 않아요",
                           active=bool(self.cfg.get("wireless", True)))
        wl.connect("notify::active", self.on_wireless)
        g.add(wl)
        page.add(g)

        # --- mode
        g = Adw.PreferencesGroup(title="사용 방식")
        self.MODES = [("control", "태블릿 조작", "노트북 키보드·터치패드·마우스로 태블릿을 씀"),
                      ("display", "확장 화면", "태블릿을 노트북의 두 번째 모니터로 씀 (태블릿 브라우저에 표시, "
                                              "터치·펜으로 조작). USB 디버깅 필요")]
        mode = Adw.ComboRow(title="모드", model=Gtk.StringList.new([m[1] for m in self.MODES]))
        cur = [m[0] for m in self.MODES].index(self.cfg.get("mode", "control")) \
            if self.cfg.get("mode", "control") in [m[0] for m in self.MODES] else 0
        mode.set_selected(cur)
        mode.set_subtitle(self.MODES[cur][2])

        def mode_changed(r, _):
            m = self.MODES[r.get_selected()]
            r.set_subtitle(m[2])
            if self.mode_syncing:            # the daemon changed it: nothing to save
                return
            self.cfg["mode"] = m[0]
            self.mode_set_at = time.time()
            self.save_soon(0)
            self.update_display_toggle()
        self.mode_syncing = False
        self.mode_set_at = 0.0
        mode.connect("notify::selected", mode_changed)
        self.mode_row = mode
        g.add(mode)
        page.add(g)

        # --- extended display
        g = Adw.PreferencesGroup(
            title="확장 화면",
            description="태블릿을 두 번째 모니터로 쓸 때. USB 디버깅이 필요해요. 케이블을 한 번 꽂으면 "
                        "그다음엔 뽑아도 같은 Wi-Fi에서 무선으로 이어져요.")
        self.disp_row = Adw.ActionRow(title="꺼짐")
        self.disp_icon = Gtk.Image.new_from_icon_name("video-display-symbolic")
        self.disp_row.add_prefix(self.disp_icon)
        self.disp_btn = Gtk.Button(label="태블릿에서 열기", valign=Gtk.Align.CENTER)
        self.disp_btn.connect("clicked", lambda b: (config.ipc("display_open"),
                                                    GLib.timeout_add(1500, self.refresh)))
        self.disp_row.add_suffix(self.disp_btn)
        # on/off right here (also: "stop screen sharing" in the GNOME top bar turns it off)
        self.disp_toggle = Gtk.Button(valign=Gtk.Align.CENTER)
        self.disp_toggle.connect("clicked", self.on_display_toggle)
        self.disp_row.add_suffix(self.disp_toggle)
        g.add(self.disp_row)

        self.SIZES = [("2560x1600", 2, "선명하게 (2560x1600, 200%)"),
                      ("2560x1600", 1, "가장 넓게 (2560x1600, 100%)"),
                      ("1920x1200", 1, "넓게 (1920x1200, 100%)"),
                      ("1280x800", 1, "가볍게 (1280x800)")]
        cur_size = (self.cfg.get("display_size", "2560x1600"), int(self.cfg.get("display_scale", 2)))
        g.add(self.combo_row(
            "해상도", "선명하게: 태블릿 해상도 그대로, 글자 크기는 노트북과 비슷",
            [z[2] for z in self.SIZES],
            next((i for i, z in enumerate(self.SIZES) if z[:2] == cur_size), 0),
            lambda i: self.cfg.update(display_size=self.SIZES[i][0], display_scale=self.SIZES[i][1])))

        self.QUALITY = [(16, 30000, "선명 (USB 권장)"), (20, 20000, "보통"), (26, 8000, "가볍게 (무선이 느릴 때)")]
        cur_q = int(self.cfg.get("display_quality", 20))
        g.add(self.combo_row(
            "화질", "높을수록 글자가 또렷하고 데이터를 더 써요",
            [q[2] for q in self.QUALITY],
            min(range(len(self.QUALITY)), key=lambda i: abs(self.QUALITY[i][0] - cur_q)),
            lambda i: self.cfg.update(display_quality=self.QUALITY[i][0], display_kbps=self.QUALITY[i][1])))

        self.DECODERS = [("software", "소프트웨어 (지연 적음, 권장)"),
                         ("hardware", "하드웨어 (배터리 절약, 지연 조금 더)")]
        g.add(self.combo_row(
            "태블릿 디코딩", None, [d[1] for d in self.DECODERS],
            0 if self.cfg.get("display_decoder", "software") == "software" else 1,
            lambda i: self.cfg.update(display_decoder=self.DECODERS[i][0])))

        g.add(self.switch_row("태블릿에서 자동으로 열기", "확장 화면을 켜면 태블릿 브라우저에 화면이 바로 떠요",
                              "display_auto_open"))
        g.add(self.switch_row("자동으로 전체 화면", "페이지가 뜨면 노트북이 대신 눌러서 전체 화면으로 바꿔요",
                              "display_auto_fullscreen"))
        g.add(self.switch_row("지연 표시", "태블릿 화면 왼쪽 위에 전송·디코딩 시간을 보여줘요", "display_stats"))
        page.add(g)

        # --- arrangement
        g = Adw.PreferencesGroup(title="배치",
                                 description="태블릿을 끌어서 실제 놓인 위치에 맞추세요. 태블릿 조작: 주황색 "
                                             "변으로 커서를 밀면 넘어가요. 확장 화면: 그 자리에 모니터가 놓여요.")
        self.arr = Arrangement(self.on_arrangement)
        self.arr.side = self.cfg["side"]
        self.arr.off = float(self.cfg["offset_mm"])
        frame = Gtk.Frame(child=self.arr)
        frame.add_css_class("view")
        g.add(frame)
        self.pos_label = Gtk.Label(xalign=0, margin_top=6)
        self.pos_label.add_css_class("dim-label")
        g.add(self.pos_label)
        page.add(g)
        self.update_pos_label()

        # --- input
        g = Adw.PreferencesGroup(title="입력")
        g.add(self.slider_row("터치패드 속도", "touchpad_speed", 0.1, 0.8, 0.02))
        g.add(self.slider_row("마우스 속도", "mouse_speed", 0.2, 2.0, 0.05))
        g.add(self.slider_row("스크롤 속도", "scroll_units", 15, 100, 1, invert=True))
        g.add(self.switch_row("자연스러운 스크롤", "손가락 방향으로 화면이 따라 움직임", "natural_scroll"))
        g.add(self.switch_row("탭하여 클릭", "한 손가락 탭 = 클릭, 두 손가락 탭 = 오른쪽 클릭", "tap_to_click"))
        page.add(g)

        # --- sharing
        g = Adw.PreferencesGroup(title="공유",
                                 description="USB 디버깅(또는 무선 디버깅)이 켜져 있을 때 동작해요.")
        g.add(self.switch_row("클립보드 공유", "태블릿↔노트북 복사한 글자 공유, 노트북 이미지도 태블릿으로 (넘어갈 때 전달)", "clipboard_sync"))
        g.add(self.switch_row("스크린샷 공유", "태블릿 스크린샷을 노트북 클립보드와 사진/Galaxy Tab 폴더로",
                              "screenshot_sync"))
        g.add(self.switch_row("PrtSc로 태블릿 캡처",
                              "태블릿을 조작하는 중 PrtSc를 누르면 태블릿 화면 전체를 노트북 클립보드로",
                              "prtsc_capture"))
        page.add(g)

        # --- general
        g = Adw.PreferencesGroup(title="일반")
        auto = Adw.SwitchRow(title="로그인할 때 자동 실행", active=os.path.exists(AUTOSTART))
        auto.connect("notify::active", self.on_autostart)
        g.add(auto)
        hk = Adw.ActionRow(title="바로 전환 단축키",
                           subtitle="태블릿 조작 모드에서 누르면 노트북↔태블릿 제어가 바로 넘어가요")
        self.hk_label = Gtk.ShortcutLabel(valign=Gtk.Align.CENTER)
        hk.add_suffix(self.hk_label)
        hk_btn = Gtk.Button(label="바꾸기", valign=Gtk.Align.CENTER)
        hk_btn.connect("clicked", self.on_change_hotkey)
        hk.add_suffix(hk_btn)
        g.add(hk)
        self.show_hotkey()
        page.add(g)

        self.refresh()
        GLib.timeout_add(1000, self.refresh)

    # ---- switch hotkey (stored as "ctrl+alt+m": modifiers + evdev key name, read by the daemon)
    HK_MASKS = (("ctrl", Gdk.ModifierType.CONTROL_MASK), ("alt", Gdk.ModifierType.ALT_MASK),
                ("shift", Gdk.ModifierType.SHIFT_MASK), ("super", Gdk.ModifierType.SUPER_MASK))
    MOD_CODES = {29, 97, 56, 100, 42, 54, 125, 126}     # evdev Ctrl, Alt, Shift, Super (left/right)
    ALONE = re.compile(r"f\d+|pause|scrolllock|insert")  # keys that may go without a modifier

    @staticmethod
    def evdev_name(code):
        from evdev import ecodes
        n = ecodes.KEY.get(code)
        if isinstance(n, (list, tuple)):
            n = next((x for x in n if x != "KEY_MIN_INTERESTING"), n[0])
        return n[4:].lower() if isinstance(n, str) and n.startswith("KEY_") else None

    def hotkey_accel(self, text):
        """"ctrl+alt+m" -> "<Control><Alt>m" for Gtk.ShortcutLabel (key from the keymap)."""
        from evdev import ecodes
        parts = str(text).lower().split("+")
        code = getattr(ecodes, "KEY_" + parts[-1].upper(), None)
        disp = Gdk.Display.get_default()
        if not isinstance(code, int) or disp is None:
            return None
        ok, _, keyvals = disp.map_keycode(code + 8)      # evdev code + 8 = XKB keycode
        if not ok or not keyvals:
            return None
        mods = Gdk.ModifierType(0)
        for name, mask in self.HK_MASKS:
            if name in parts[:-1]:
                mods |= mask
        return Gtk.accelerator_name(keyvals[0], mods)

    def show_hotkey(self):
        text = self.cfg.get("hotkey", config.DEFAULTS["hotkey"])
        self.hk_label.set_accelerator(self.hotkey_accel(text) or "")
        self.hk_label.set_disabled_text(config.hotkey_label(text))

    def on_change_hotkey(self, _btn):
        dlg = Adw.AlertDialog(heading="새 단축키를 누르세요",
                              body="Ctrl, Alt, Super 중 하나 이상과 함께 누르세요 (F1~F12는 혼자 눌러도 돼요).\n"
                                   "Esc: 취소")
        dlg.add_response("cancel", "취소")
        dlg.add_response("default", "기본값 (Ctrl+Alt+M)")
        dlg.set_close_response("cancel")
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_hotkey_key, dlg)
        dlg.add_controller(keys)
        dlg.connect("response", self.on_hotkey_response)
        # the daemon would act on the old hotkey (or the same one again) while recording
        dlg.connect("closed", lambda d: config.ipc("hotkey_resume"))
        config.ipc("hotkey_pause")
        dlg.present(self)
        self.hk_dialog = dlg

    def on_hotkey_key(self, _ctrl, keyval, keycode, state, dlg):
        code = keycode - 8
        if code in self.MOD_CODES:
            return True                             # wait for the main key
        mods = [name for name, mask in self.HK_MASKS if state & mask]
        if code == 1 and not mods:                  # Esc: cancel
            return False
        name = self.evdev_name(code)
        if name is None:
            dlg.set_body("이 키는 쓸 수 없어요. 다른 키를 눌러 보세요.\nEsc: 취소")
            return True
        text = "+".join(mods + [name])
        if not {"ctrl", "alt", "super"} & set(mods) and not self.ALONE.fullmatch(name):
            dlg.set_body(f"{config.hotkey_label(text)}: 글자를 칠 때 겹쳐요. "
                         "Ctrl, Alt, Super 중 하나와 함께 눌러 주세요.\nEsc: 취소")
            return True
        self.set_hotkey(text)
        dlg.close()
        return True

    def on_hotkey_response(self, _dlg, response):
        if response == "default":
            self.set_hotkey(config.DEFAULTS["hotkey"])

    def set_hotkey(self, text):
        self.cfg["hotkey"] = text
        self.show_hotkey()
        self.save_soon(0)

    # ---- rows
    def slider_row(self, title, key, lo, hi, step, invert=False):
        row = Adw.ActionRow(title=title)
        adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step,
                             value=(hi + lo - self.cfg[key]) if invert else self.cfg[key])
        scale = Gtk.Scale(adjustment=adj, hexpand=True, draw_value=False, width_request=260,
                          valign=Gtk.Align.CENTER)

        def changed(a):
            v = a.get_value()
            v = (hi + lo - v) if invert else v
            self.cfg[key] = int(round(v)) if isinstance(step, int) else round(v, 3)
            self.save_soon()
        adj.connect("value-changed", changed)
        row.add_suffix(scale)
        return row

    def combo_row(self, title, subtitle, labels, selected, on_select):
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new(labels))
        if subtitle:
            row.set_subtitle(subtitle)
        row.set_selected(selected)

        def changed(r, _):
            on_select(r.get_selected())
            self.save_soon(0)
        row.connect("notify::selected", changed)
        return row

    def switch_row(self, title, subtitle, key):
        row = Adw.SwitchRow(title=title, subtitle=subtitle, active=bool(self.cfg[key]))

        def changed(r, _):
            self.cfg[key] = r.get_active()
            self.save_soon()
        row.connect("notify::active", changed)
        return row

    # ---- actions
    def update_pos_label(self):
        names = {"right": "오른쪽", "left": "왼쪽", "top": "위쪽", "bottom": "아래쪽"}
        self.pos_label.set_label(f"태블릿 위치: 노트북 {names[self.arr.side]}, "
                                 f"변을 따라 {self.arr.off:+.0f} mm")

    def on_arrangement(self, side, off):
        self.cfg["side"], self.cfg["offset_mm"] = side, off
        self.update_pos_label()
        self.save_soon(0)

    def save_soon(self, delay=300):
        if self.save_id:
            GLib.source_remove(self.save_id)
        self.save_id = GLib.timeout_add(delay, self.save_now)

    def save_now(self):
        self.save_id = 0
        cur = config.load()
        cur.update(self.cfg)
        config.save(cur)
        config.ipc("reload")
        return False

    def on_wireless(self, row, _):
        self.cfg["wireless"] = row.get_active()
        self.save_now()
        if config.ipc("status"):           # BLE is set up at daemon start: restart it
            config.ipc("quit")
            GLib.timeout_add(1200, lambda: (start_daemon(), False)[1])

    def update_ble(self, st):
        ble = st.get("ble") if st else None
        if not st:
            self.ble_row.set_subtitle("서비스가 꺼져 있어요")
            self.pair_btn.set_sensitive(False)
            return
        if ble is None:
            self.ble_row.set_subtitle("꺼짐")
            self.pair_btn.set_sensitive(False)
        elif ble.get("error"):
            self.ble_row.set_subtitle(f"사용 불가: {ble['error']}")
            self.pair_btn.set_sensitive(False)
        elif ble.get("pairing"):
            left = ble.get("pair_left", 0)
            self.ble_row.set_subtitle(f"페어링 대기 {left // 60}:{left % 60:02d} · 태블릿 설정 → 연결 → "
                                      f"블루투스에서 '{ble['name']}' 을(를) 누르세요")
            self.pair_btn.set_sensitive(False)
        elif ble.get("connected"):
            self.ble_row.set_subtitle(f"무선 연결됨 ('{ble['name']}')")
            self.pair_btn.set_sensitive(True)
        elif ble.get("ready"):
            self.ble_row.set_subtitle(f"준비됨 · 이미 추가한 기기는 블루투스를 켜면 자동 연결 ('{ble['name']}')")
            self.pair_btn.set_sensitive(True)
        else:
            self.ble_row.set_subtitle("준비 중…")
            self.pair_btn.set_sensitive(False)

    def on_service(self, btn):
        if config.ipc("status"):
            config.ipc("quit")
        else:
            start_daemon()
        GLib.timeout_add(700, self.refresh)

    def on_autostart(self, row, _):
        if row.get_active():
            os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
            cmd = " ".join(f'"{c}"' if " " in c else c for c in daemon_cmd())
            with open(AUTOSTART, "w") as f:
                f.write("[Desktop Entry]\nType=Application\nName=Galaxy Multi Control\n"
                        f"Exec={cmd}\nIcon=input-tablet\nX-GNOME-Autostart-enabled=true\n"
                        "NoDisplay=true\n")
        else:
            try:
                os.unlink(AUTOSTART)
            except OSError:
                pass

    def refresh(self):
        st = config.ipc("status", timeout=0.5)
        if st is None and not self.daemon_started:
            self.daemon_started = True
            start_daemon()
        if st is None:
            self.status_row.set_title("백그라운드 서비스 꺼짐")
            self.status_row.set_subtitle("켜야 태블릿으로 넘어갈 수 있어요")
            self.status_icon.set_from_icon_name("media-playback-stop-symbolic")
            self.service_btn.set_label("켜기")
            self.arr.connected = False
        else:
            self.service_btn.set_label("끄기")
            model = st.get("model")
            self.arr.tablet_name = f"Galaxy Tab ({model})" if model else "태블릿"
            self.arr.lmm = tuple(st["laptop"]["mm"])
            self.arr.tmm = tuple(st["tablet"]["mm"])
            self.arr.connected = st["connected"]
            self.arr.active = st["active"]
            if st["connected"]:
                where = "태블릿 사용 중" if st["active"] else "대기 중"
                how = "USB로" if st.get("transport") == "usb" else "무선으로"
                self.status_row.set_title(f"{how} 연결됨 · {where}")
                if st.get("transport") == "usb":
                    extra = "커서 위치 정밀 추적 켜짐 (USB 디버깅)" if st.get("adb") else \
                        "기본 모드 (USB 디버깅을 켜면 돌아오는 위치가 더 정확해져요)"
                else:
                    extra = "블루투스 HID"
                self.status_row.set_subtitle(extra)
                self.status_icon.set_from_icon_name("emblem-ok-symbolic")
            else:
                self.status_row.set_title("태블릿 연결 대기 중")
                self.status_row.set_subtitle("USB 케이블을 꽂거나, 무선으로 추가한 태블릿의 블루투스를 켜세요")
                self.status_icon.set_from_icon_name("network-offline-symbolic")
        self.update_ble(st)
        self.update_display(st)
        self.arr.queue_draw()
        return True

    def on_display_toggle(self, _btn):
        want = "control" if self.cfg.get("mode") == "display" else "display"
        self.mode_row.set_selected([m[0] for m in self.MODES].index(want))   # saves
        GLib.timeout_add(1500, self.refresh)

    def update_display_toggle(self):
        on = self.cfg.get("mode") == "display"
        self.disp_toggle.set_label("끄기" if on else "켜기")
        for cls, want in (("destructive-action", on), ("suggested-action", not on)):
            (self.disp_toggle.add_css_class if want else self.disp_toggle.remove_css_class)(cls)
        self.disp_btn.set_visible(on)

    def sync_mode(self, st):
        """Follow a mode change made outside the app (GNOME "stop screen sharing"),
        so a later save here doesn't switch it back on."""
        if not st or "display" not in st or self.save_id or time.time() - self.mode_set_at < 3:
            return
        mode = "display" if st["display"].get("on") else "control"
        if mode != self.cfg.get("mode"):
            self.cfg["mode"] = mode
            self.mode_syncing = True
            self.mode_row.set_selected([m[0] for m in self.MODES].index(mode))
            self.mode_syncing = False

    def update_display(self, st):
        self.sync_mode(st)
        self.update_display_toggle()
        d = (st or {}).get("display") or {}
        btn = False
        if not st:
            title, sub, icon = "꺼짐", "백그라운드 서비스가 꺼져 있어요", "video-display-symbolic"
        elif not d.get("on"):
            title, sub, icon = "꺼짐", "켜면 태블릿이 노트북의 두 번째 모니터가 돼요", "video-display-symbolic"
        elif not d.get("running"):
            title, sub, icon = "시작하는 중…", "가상 모니터를 만드는 중", "content-loading-symbolic"
        elif not d.get("adb"):
            title, sub, icon = ("태블릿 연결 대기 중", "USB 케이블을 꽂고 USB 디버깅을 허용하세요 "
                                "(한 번 꽂은 뒤로는 같은 Wi-Fi면 무선으로 돼요)", "network-offline-symbolic")
        elif not d.get("page"):
            title, sub, icon = "태블릿 페이지 기다리는 중", "태블릿 화면이 켜져 있는지 확인하세요", \
                "content-loading-symbolic"
            btn = True
        else:
            how = "USB" if d.get("transport") == "usb" else "무선"
            title = f"태블릿에 표시 중 · {how}" + (" · 전체 화면" if d.get("full") else "")
            s_ = d.get("stats") or {}
            sub = (f"지연: 전송 {float(s_['net']):.0f} ms · 디코딩 {float(s_['dec']):.0f} ms · "
                   f"{s_.get('fps', '?')} fps") if "net" in s_ and "dec" in s_ else "화면 전송 중"
            icon = "emblem-ok-symbolic"
            btn = True
        self.disp_row.set_title(title)
        self.disp_row.set_subtitle(sub)
        self.disp_icon.set_from_icon_name(icon)
        self.disp_btn.set_sensitive(btn)


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=config.APP_ID)
        self.connect("activate", self.on_activate)

    def on_activate(self, app):
        win = self.get_active_window() or Window(self)
        win.present()


def main():
    if "--daemon" in sys.argv:
        sys.argv.remove("--daemon")
        import core
        core.main()
        return
    App().run(sys.argv)


if __name__ == "__main__":
    main()
