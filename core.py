#!/usr/bin/env python3
"""Galaxy Multi Control daemon.

Push the cursor past the laptop screen edge where the tablet sits (set in the
settings app) and the laptop's touchpad/mouse/keyboard drive the tablet.
Push back past the shared edge of the tablet, or press the switch hotkey (Ctrl+Alt+M
unless changed in the settings app), to return.

Tablet side needs nothing installed: over USB the laptop registers a HID mouse
and keyboard on the tablet with Android Open Accessory (AOA v2). If adb (USB
debugging) is available it is used only to read the tablet's cursor position
and screen size, so the return edge is exact.
"""
import fcntl
import json
import os
import re
import select
import signal
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import tkinter as tk

import evdev
from gi.repository import Gio, GLib
from evdev import ecodes as e
import usb.core

import aoa
import ble_hid
import clip
import config
import keymap

# switch hotkey, written like "ctrl+alt+m" (config "hotkey", set in the settings app):
# modifiers, then an evdev key name without KEY_; left and right modifiers both count
HOTKEY_MODS = {"ctrl": (e.KEY_LEFTCTRL, e.KEY_RIGHTCTRL), "alt": (e.KEY_LEFTALT, e.KEY_RIGHTALT),
               "shift": (e.KEY_LEFTSHIFT, e.KEY_RIGHTSHIFT), "super": (e.KEY_LEFTMETA, e.KEY_RIGHTMETA)}
DEFAULT_HOTKEY = config.DEFAULTS["hotkey"]


def parse_hotkey(text):
    """"ctrl+alt+m" -> (frozenset({"ctrl", "alt"}), KEY_M); None if not valid."""
    parts = [p.strip().lower() for p in str(text or "").split("+")]
    if not parts or not parts[-1] or any(p not in HOTKEY_MODS for p in parts[:-1]):
        return None
    code = getattr(e, "KEY_" + parts[-1].upper(), None)
    if not isinstance(code, int) or any(code in keys for keys in HOTKEY_MODS.values()):
        return None
    return frozenset(parts[:-1]), code


hotkey_label = config.hotkey_label

LOG_T0 = time.time()


def log(*a):
    print(f"[{time.time() - LOG_T0:8.2f}]", *a, flush=True)


def notify(msg):
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "Galaxy Multi Control", "-i", "input-tablet",
                          "-t", "2500", "Galaxy Multi Control", msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def laptop_mm(px_w, px_h):
    """Physical laptop panel size from xrandr; falls back to ~141 dpi."""
    try:
        out = subprocess.run(["xrandr"], capture_output=True, text=True, timeout=2).stdout
        m = re.search(r" connected primary .*? (\d+)mm x (\d+)mm", out) or \
            re.search(r" connected .*? (\d+)mm x (\d+)mm", out)
        if m and int(m.group(1)) > 0:
            return float(m.group(1)), float(m.group(2))
    except (OSError, subprocess.SubprocessError):
        pass
    return px_w / 141 * 25.4, px_h / 141 * 25.4


# ---------------------------------------------------------------- tablet info via adb
class TabletInfo:
    """Cursor position, screen size and model, read with adb when available."""

    def __init__(self):
        self.adb = shutil.which("adb")
        self.lock = threading.Lock()
        self.pos = None
        self.pos_time = 0.0
        self.size = (2560, 1600)
        self.dpi = 274.6
        self.model = None
        self.adb_ok = False
        self.serial = None           # adb serial in use (USB serial or ip:5555)
        self.wifi_ip = None          # tablet Wi-Fi address for wireless adb
        self.adb_wifi = True         # set from config: keep adb over Wi-Fi after the cable is unplugged
        self.transport = "usb"       # which HID device's cursor to read
        self.bt_addr = None          # laptop Bluetooth address (identifies our BLE HID on the tablet)
        self._last_connect = 0.0
        self.fast = threading.Event()
        self.want = threading.Event()
        self.cache = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                                  "galaxy-multicontrol", "tablet.json")
        try:
            with open(self.cache) as f:
                c = json.load(f)
            self.size, self.dpi, self.model = tuple(c["size"]), c["dpi"], c.get("model")
            self.wifi_ip = c.get("wifi_ip")
        except (OSError, ValueError, KeyError):
            pass
        if self.adb:
            threading.Thread(target=self._loop, daemon=True).start()

    def _run(self, *args, timeout=3):
        return subprocess.run([self.adb, *args], capture_output=True, text=True,
                              timeout=timeout).stdout

    def _adb(self, *args, timeout=3):
        if not self.serial:
            return ""
        return self._run("-s", self.serial, "shell", *args, timeout=timeout)

    # public helpers for other modules (clipboard)
    def shell(self, cmd, timeout=4):
        return self._adb(cmd, timeout=timeout)

    def push(self, src, dst):
        if self.serial:
            self._run("-s", self.serial, "push", src, dst, timeout=30)

    def shell_input(self, cmd, data, timeout=10):
        """Run a shell command on the tablet with `data` (bytes) on its stdin."""
        if not self.serial:
            return ""
        return subprocess.run([self.adb, "-s", self.serial, "shell", cmd], input=data,
                              capture_output=True, timeout=timeout).stdout.decode(errors="replace")

    def pull(self, src, dst):
        if self.serial:
            self._run("-s", self.serial, "pull", src, dst, timeout=30)

    def capture(self, timeout=12):
        """Whole-tablet screenshot as PNG bytes (empty on failure). exec-out keeps the
        bytes raw; screencap -p grabs display 0 at its real resolution."""
        if not self.serial:
            return b""
        try:
            out = subprocess.run([self.adb, "-s", self.serial, "exec-out", "screencap", "-p"],
                                 capture_output=True, timeout=timeout).stdout
        except (subprocess.SubprocessError, OSError):
            return b""
        return out if out[:8] == b"\x89PNG\r\n\x1a\n" else b""

    def _pick_serial(self):
        """Prefer the USB connection; fall back to wireless adb (ip:5555)."""
        devs = [l.split("\t")[0] for l in self._run("devices").splitlines()[1:]
                if l.endswith("\tdevice")]
        usb_s = [d for d in devs if ":" not in d and not d.startswith("adb-")]
        net_s = [d for d in devs if d not in usb_s]
        if usb_s:
            self.serial = usb_s[0]
            if self.adb_wifi:
                self._enable_wifi_adb()
        elif net_s:
            self.serial = net_s[0]
        else:
            self.serial = None
            if self.adb_wifi and self.wifi_ip and time.time() - self._last_connect > 10:
                self._last_connect = time.time()
                self._run("connect", f"{self.wifi_ip}:5555", timeout=4)
        return self.serial

    def _enable_wifi_adb(self):
        """While on USB: note the tablet's Wi-Fi IP and make adbd also listen on TCP 5555.
        adb over TCP still requires this laptop's adb key (authorised once over USB)."""
        out = self._adb("ip -f inet addr show wlan0")
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out)
        if m and m.group(1) != self.wifi_ip:
            self.wifi_ip = m.group(1)
            self._save()
        if self._adb("getprop service.adb.tcp.port").strip() != "5555":
            self._run("-s", self.serial, "tcpip", "5555", timeout=5)
            time.sleep(2)

    def _slow(self):
        """Timeout for big dumpsys output: wireless adb can be much slower than USB."""
        return 12 if self.serial and (":" in self.serial or self.serial.startswith("adb-")) else 3

    def _static(self):
        model = self._adb("getprop", "ro.product.model").strip()
        if not model:
            return False
        try:        # dumpsys display can take >10 s on the tablet; the dpi is only a refinement
            out = self._adb("dumpsys display | grep -m1 -o 'xDpi=[0-9.]*'", timeout=20)
        except subprocess.TimeoutExpired:
            out = ""
        m = re.search(r"xDpi=([\d.]+)", out)
        with self.lock:
            self.model = model
            if m:
                self.dpi = float(m.group(1))
        return True

    def _query(self):
        out = self._adb("dumpsys", "input", timeout=self._slow())
        m = re.search(r"orientation=(\d), logicalFrame=\[[^\]]*\], physicalFrame=\[[^\]]*\], "
                      r"deviceSize=\[(\d+), (\d+)\]", out)
        if not m:
            return None, None
        rot, lw, lh = int(m.group(1)), int(m.group(2)), int(m.group(3))
        dev = self._our_device(out)
        if dev is None:
            return None, (lw, lh)
        pts = re.findall(r"(?<!\d)" + dev + r":\[touchingPointers=\[[^\]]*\], downTimeInTarget=[^,]*, "
                         r"hoveringPointers=\[Pointer\(id=\d+, MOUSE\) at \(([-\d.]+), ([-\d.]+)\)", out)
        if not pts:
            return None, (lw, lh)
        best = max(set(pts), key=pts.count)
        px, py = float(best[0]), float(best[1])
        pw, ph = (lw, lh) if rot % 2 == 0 else (lh, lw)
        lx, ly = [(px, py), (py, pw - px), (pw - px, ph - py), (ph - py, px)][rot % 4]
        return (lx, ly), (lw, lh)

    def _our_device(self, out):
        """InputReader device id of our HID mouse for the current transport."""
        if self.transport == "usb":
            ids = re.findall(r"\n  Device (\d+): .*\n(?:    .*\n){0,10}?    SysfsRootPath:\s+\S*usb_accessory",
                             out)
            return ids[-1] if ids else None
        if not self.bt_addr:
            return None
        # EventHub ids carrying our Bluetooth address -> InputReader device listing them
        hub = set(re.findall(r"\n    (\d+): .*\n(?:      .*\n){0,12}?      Identifier: [^\n]*bluetoothAddress="
                             + re.escape(self.bt_addr.upper()), out))
        for n, lst in re.findall(r"\n  Device (\d+): .*\n    EventHub Devices: \[([\d ]+)\]", out):
            if hub & set(lst.split()):
                return n
        return None

    def _loop(self):
        last_usb_check = 0.0
        while True:
            self.want.wait()
            try:
                if not self.serial or not self.adb_ok:
                    self._pick_serial()
                elif ":" in self.serial or self.serial.startswith("adb-"):
                    # on wireless adb: go back to the cable as soon as it is plugged in
                    if time.time() - last_usb_check > 5:
                        last_usb_check = time.time()
                        self._pick_serial()
                if not self.adb_ok:
                    self.adb_ok = self._static()
                    if not self.adb_ok:
                        time.sleep(3)
                        continue
                pos, size = self._query()
                if size is None:            # device went away (cable unplugged, Wi-Fi lost)
                    self.adb_ok = False
                    self.serial = None
                    time.sleep(1)
                    continue
                with self.lock:
                    if size and tuple(size) != tuple(self.size):
                        self.size = size
                        self._save()
                    elif size and not os.path.exists(self.cache):
                        self._save()
                    if pos is not None:
                        self.pos, self.pos_time = pos, time.time()
            except (subprocess.SubprocessError, OSError):
                self.adb_ok = False
                self.serial = None
            if self.fast.is_set():
                time.sleep(0.02)
            else:
                self.fast.wait(timeout=4)

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.cache), exist_ok=True)
            with open(self.cache, "w") as f:
                json.dump({"size": list(self.size), "dpi": self.dpi, "model": self.model,
                           "wifi_ip": self.wifi_ip}, f)
        except OSError:
            pass

    def set_known(self, x, y):
        with self.lock:
            self.pos, self.pos_time = (x, y), time.time()

    def get(self):
        with self.lock:
            return self.pos, self.pos_time, self.size

    def mm(self):
        with self.lock:
            w, h = self.size
            return w / self.dpi * 25.4, h / self.dpi * 25.4


# Android mouse acceleration, measured on Galaxy Tab S8: (counts per second, px per count).
# Used to estimate the tablet cursor when adb is not available (wireless).
ACCEL = [(0, 2.04), (625, 2.04), (1250, 2.09), (2500, 2.91), (6250, 5.13), (20000, 6.0)]


def gain_at(speed, base):
    k = base / 2.04
    for (s0, g0), (s1, g1) in zip(ACCEL, ACCEL[1:]):
        if speed <= s1:
            return k * (g0 + (g1 - g0) * (speed - s0) / (s1 - s0))
    return k * ACCEL[-1][1]


# ---------------------------------------------------------------- arrangement
class Geometry:
    """Laptop/tablet arrangement, like a display-settings layout, in millimetres."""

    def __init__(self, cfg, lpx, lmm, tpx, tmm):
        self.side = cfg["side"]
        self.off = float(cfg["offset_mm"])
        self.lpx, self.lmm, self.tpx, self.tmm = lpx, lmm, tpx, tmm
        self.vert = self.side in ("left", "right")
        i = 1 if self.vert else 0
        self.l_len_px, self.l_len_mm = lpx[i], lmm[i]
        self.t_len_px, self.t_len_mm = tpx[i], tmm[i]

    def overlap(self):
        a = max(0.0, self.off)
        b = min(self.l_len_mm, self.off + self.t_len_mm)
        return a, b

    def strip(self):
        """Edge strip rectangle on the laptop screen (x, y, w, h) or None."""
        a, b = self.overlap()
        if b - a < 1:
            return None
        p0 = int(round(a / self.l_len_mm * self.l_len_px))
        p1 = int(round(b / self.l_len_mm * self.l_len_px))
        n = max(1, p1 - p0)
        w, h = self.lpx
        return {"right": (w - 1, p0, 1, n), "left": (0, p0, 1, n),
                "top": (p0, 0, n, 1), "bottom": (p0, h - 1, n, 1)}[self.side]

    def to_tablet(self, along_px):
        mm = along_px / self.l_len_px * self.l_len_mm - self.off
        return max(0.0, min(self.t_len_px - 1.0, mm / self.t_len_mm * self.t_len_px))

    def to_laptop(self, t_along_px):
        a, b = self.overlap()
        mm = max(a, min(b, t_along_px / self.t_len_px * self.t_len_mm + self.off))
        return mm / self.l_len_mm * self.l_len_px

    def tablet_in_overlap(self, t_along_px):
        mm = t_along_px / self.t_len_px * self.t_len_mm + self.off
        a, b = self.overlap()
        return a - 2 <= mm <= b + 2

    def into(self, dx, dy):
        """Component of laptop motion pointing into the tablet."""
        return {"right": dx, "left": -dx, "top": -dy, "bottom": dy}[self.side]


# ---------------------------------------------------------------- input devices
BUTTONS = {e.BTN_LEFT: 1, e.BTN_RIGHT: 2, e.BTN_MIDDLE: 4, e.BTN_SIDE: 8, e.BTN_EXTRA: 16}
FINGER_TOOLS = {e.BTN_TOOL_FINGER: 1, e.BTN_TOOL_DOUBLETAP: 2, e.BTN_TOOL_TRIPLETAP: 3,
                e.BTN_TOOL_QUADTAP: 4, e.BTN_TOOL_QUINTTAP: 5}


def physical_devices():
    """All real input devices: built-in, USB and Bluetooth (uhid). Skips uinput fakes."""
    devs_paths = []
    for p in evdev.list_devices():
        node = os.path.basename(p)
        sys_dev = os.path.realpath(f"/sys/class/input/{node}/device")
        if "/devices/virtual/input/" in sys_dev:     # uinput (RustDesk, other injectors)
            continue
        devs_paths.append(p)
    devs = []
    for p in sorted(devs_paths, key=lambda x: int(re.sub(r"\D", "", x) or 0)):
        try:
            d = evdev.InputDevice(p)
        except OSError:
            continue
        name = d.name.lower()
        if any(w in name for w in ("uinput", "fake", "virtual", "rustdesk")):
            d.close()
            continue
        caps = d.capabilities()
        keys = set(caps.get(e.EV_KEY, []))
        absx = {a if isinstance(a, int) else a[0] for a in caps.get(e.EV_ABS, [])}
        rel = set(caps.get(e.EV_REL, []))
        if e.ABS_MT_POSITION_X in absx and e.BTN_TOOL_FINGER in keys:
            kind = "touchpad"
        elif e.REL_X in rel and e.BTN_LEFT in keys:
            kind = "mouse"
        elif e.KEY_A in keys and e.KEY_SPACE in keys:
            kind = "keyboard"
        else:
            d.close()
            continue
        devs.append((kind, d))
    return devs


class Touchpad:
    """Turns raw touchpad frames into moves, scrolls, clicks and taps."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.tools = {}
        self.touch = False
        self.x = self.y = None
        self.px = self.py = None
        self.lastf = 0
        self.t0 = 0.0
        self.moved = 0
        self.maxf = 0
        self.clicked = False
        self.phys_mask = 0
        self.sv = self.sh = 0.0

    @property
    def fingers(self):
        return max((n for k, n in FINGER_TOOLS.items() if self.tools.get(k)), default=0)

    def event(self, ev, out):
        if ev.type == e.EV_KEY:
            if ev.code in FINGER_TOOLS:
                self.tools[ev.code] = ev.value
            elif ev.code == e.BTN_TOUCH:
                if ev.value and not self.touch:
                    self.t0, self.moved, self.maxf, self.clicked = time.time(), 0, 0, False
                    self.px = None
                if not ev.value and self.touch:
                    self._lift(out)
                self.touch = bool(ev.value)
            elif ev.code == e.BTN_LEFT:
                if ev.value:
                    f = self.fingers
                    self.phys_mask = 2 if f == 2 else 4 if f >= 3 else 1
                    self.clicked = True
                    out.append(("button", self.phys_mask, True))
                elif self.phys_mask:
                    out.append(("button", self.phys_mask, False))
                    self.phys_mask = 0
        elif ev.type == e.EV_ABS:
            if ev.code == e.ABS_X:
                self.x = ev.value
            elif ev.code == e.ABS_Y:
                self.y = ev.value
        elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
            self._frame(out)

    def _frame(self, out):
        f = self.fingers
        if not self.touch or f == 0 or self.x is None:
            return
        self.maxf = max(self.maxf, f)
        if self.px is None or f != self.lastf:
            self.px, self.py, self.lastf = self.x, self.y, f
            self.sv = self.sh = 0.0
            return
        dx, dy = self.x - self.px, self.y - self.py
        self.px, self.py = self.x, self.y
        self.moved += abs(dx) + abs(dy)
        if f == 1 or self.phys_mask:
            s = self.cfg["touchpad_speed"]
            out.append(("move", dx * s, dy * s))
        elif f == 2:
            sign = 1 if self.cfg["natural_scroll"] else -1
            u = max(5, self.cfg["scroll_units"])
            self.sv += sign * dy / u
            self.sh += -sign * dx / u
            v, h = int(self.sv), int(self.sh)
            if v or h:
                self.sv -= v
                self.sh -= h
                out.append(("scroll", v, h))

    def _lift(self, out):
        dt = time.time() - self.t0
        if (self.cfg["tap_to_click"] and not self.clicked and dt < 0.22 and self.moved < 40
                and self.maxf in (1, 2, 3)):
            mask = {1: 1, 2: 2, 3: 4}[self.maxf]
            out.append(("button", mask, True))
            out.append(("button", mask, False))
        self.px = None


class Mouse:
    def __init__(self, cfg):
        self.cfg = cfg

    def event(self, ev, out):
        if ev.type == e.EV_REL:
            s = self.cfg["mouse_speed"]
            if ev.code == e.REL_X:
                out.append(("move", ev.value * s, 0))
            elif ev.code == e.REL_Y:
                out.append(("move", 0, ev.value * s))
            elif ev.code == e.REL_WHEEL:
                out.append(("scroll", ev.value, 0))
            elif ev.code == e.REL_HWHEEL:
                out.append(("scroll", 0, ev.value))
        elif ev.type == e.EV_KEY and ev.code in BUTTONS:
            out.append(("button", BUTTONS[ev.code], bool(ev.value)))


class Keyboard:
    def __init__(self, cfg):
        pass

    def event(self, ev, out):
        if ev.type == e.EV_KEY and ev.value in (0, 1):
            out.append(("key", ev.code, bool(ev.value)))


HANDLERS = {"touchpad": Touchpad, "mouse": Mouse, "keyboard": Keyboard}


# ---------------------------------------------------------------- GNOME Shell bridge
class ShellBridge:
    """D-Bus link to the GNOME Shell extension (edge barrier, animations, cursor warp)."""
    NAME = "io.github.GalaxyMultiControl.Shell"
    PATH = "/io/github/GalaxyMultiControl/Shell"

    def __init__(self, on_hit, on_change):
        self.on_hit, self.on_change = on_hit, on_change
        self.present = False
        self.conn = None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as ex:
            log("세션 버스 없음:", ex.message)
            return
        self.conn.signal_subscribe(None, self.NAME, "EdgeHit", self.PATH, None,
                                   Gio.DBusSignalFlags.NONE, self._signal)
        Gio.bus_watch_name_on_connection(self.conn, self.NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._appeared, self._vanished)
        GLib.MainLoop.new(ctx, False).run()

    def _signal(self, conn, sender, path, iface, name, params):
        self.on_hit(params.unpack()[0])

    def _appeared(self, conn, name, owner):
        self.present = True
        log("GNOME 확장 연결됨")
        self.on_change()

    def _vanished(self, conn, name):
        if self.present:
            log("GNOME 확장 사라짐 (대체 감지 사용)")
        self.present = False
        self.on_change()

    def call(self, method, sig, args):
        if not (self.present and self.conn):
            return
        self.conn.call(self.NAME, self.PATH, self.NAME, method, GLib.Variant(sig, args), None,
                       Gio.DBusCallFlags.NO_AUTO_START, 1000, None, None, None)

    def clipboard(self):
        """Laptop clipboard through the extension: (kind, data) or None if it can't tell
        (no extension, or an older one without GetClipboard)."""
        if not (self.present and self.conn):
            return None
        try:
            r = self.conn.call_sync(self.NAME, self.PATH, self.NAME, "GetClipboard", None,
                                    GLib.VariantType("(ss)"), Gio.DBusCallFlags.NO_AUTO_START,
                                    5000, None)
        except GLib.Error:
            return None
        return r.unpack()

    def edge(self, side, strip):
        x, y, w, h = strip if strip else (0, 0, 0, 0)
        self.call("SetEdge", "(siiii)", (side, x, y, w, h))

    def clipboard_text(self, text):
        self.call("SetClipboardText", "(s)", (text,))

    def clipboard_image(self, path):
        self.call("SetClipboardImage", "(s)", (path,))

    def state(self, state, along=-1.0, label=""):
        self.call("SetState", "(sds)", (state, float(along), label))

    def hotkey(self, label):
        # an older extension has no SetHotkey: the call just fails
        self.call("SetHotkey", "(s)", (label,))


# ---------------------------------------------------------------- extended display
class ExtendedDisplay:
    """Runs display.py (virtual monitor streamed to the tablet browser) while the mode is
    "display", maps its port on the tablet (adb reverse -> localhost), opens the page
    there, and taps it into full screen once (a full-screen request needs a real tap)."""
    SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "display.py")
    TAP = (800, 800)     # inside the page's cover in both orientations (screen is 2560x1600)
    STOPPED_IN_GNOME = 4     # display.py exit code: "stop screen sharing" in the top bar
    APP_ID = "io.github.galaxymulticontrol"

    def __init__(self, tablet, on_stopped):
        self.tablet = tablet
        self.on_stopped = on_stopped     # the user stopped it in GNOME: turn the mode off
        self.proc = None
        self.args = None
        self.opened_for = None       # (serial, pid) the page was set up for
        self.port_serial = None      # adb transport that owns the port on the tablet
        self.fails = 0
        self.next_try = 0.0
        self.page = {}               # display.py /status: clients, needs_tap, full, stats
        self.taps = 0
        self.watching = False
        self.last_watch = 0.0
        self.browser = {}            # serial -> default browser package

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def args_for(self, cfg, geom):
        w, h = (int(v) for v in str(cfg.get("display_size", "2560x1600")).split("x"))
        off_px = geom.off / geom.l_len_mm * geom.l_len_px
        args = ["--width", str(w), "--height", str(h), "--port", str(cfg.get("display_port", 48765)),
                "--kbps", str(cfg.get("display_kbps", 20000)),
                "--quality", str(cfg.get("display_quality", 20)),
                "--scale", str(cfg.get("display_scale", 2)), "--side", geom.side,
                "--offset-px", f"{off_px:.0f}",
                "--decoder", cfg.get("display_decoder", "software")]
        if cfg.get("display_stats", False):
            args.append("--stats")
        return args

    def tick(self, cfg, geom):
        want = cfg.get("mode") == "display"
        args = self.args_for(cfg, geom)
        if self.running and (not want or args != self.args):
            self.stop(final=not want)       # settings changed: restart, the page stays
        if not want:
            self.fails = 0
            return
        port = cfg.get("display_port", 48765)
        if not self.running:
            if self.proc is not None:            # it exited by itself
                code, self.proc = self.proc.returncode, None
                if code == self.STOPPED_IN_GNOME:
                    if self.page.get("visible") and self.tablet.adb_ok:
                        threading.Thread(target=self._leave_page, daemon=True).start()
                    self.page = {}
                    self.fails = 0
                    self.on_stopped()
                    return
                self.fails += 1
                self.next_try = time.time() + min(60, 3 * self.fails)
            if time.time() < self.next_try:
                return
            log("확장 디스플레이 시작", args[1] + "x" + args[3], "배율", args[args.index("--scale") + 1])
            self.proc = subprocess.Popen([sys.executable, self.SCRIPT, *args],
                                         stdout=sys.stdout, stderr=sys.stderr)
            self.args = args
            self.opened_for = None
            self.taps = 0
            return
        serial = self.tablet.serial
        if serial and self.tablet.adb_ok and self.opened_for != (serial, self.proc.pid):
            self.opened_for = (serial, self.proc.pid)
            threading.Thread(target=self._open_page, args=(port, cfg.get("display_auto_open", True)),
                             daemon=True).start()
        elif not self.watching and time.time() - self.last_watch > 2:
            self.watching = True
            self.last_watch = time.time()
            threading.Thread(target=self._watch, args=(port, cfg.get("display_auto_fullscreen", True)),
                             daemon=True).start()

    def _open_page(self, port, auto_open, force=False):
        """Map the port on the tablet and open the page unless one is open already: an
        open page reconnects by itself within a second."""
        try:
            serial = self.tablet.serial
            if not serial:
                return
            # one transport at a time owns the port on the tablet: the old one (cable
            # unplugged or plugged back in) is dropped first
            for line in self.tablet._run("devices").splitlines()[1:]:
                other = line.split("\t")[0]
                if other and other != serial and line.endswith("\tdevice"):
                    self.tablet._run("-s", other, "reverse", "--remove", f"tcp:{port}", timeout=5)
            self.tablet._run("-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}", timeout=10)
            moved = self.port_serial != serial      # (also: first time since the daemon started)
            self.port_serial = serial
            log("확장 화면 포트 연결:", "USB" if ":" not in serial else "무선")
            if moved and self._status(port, "drop").get("clients"):   # page on the old transport
                time.sleep(0.5)
            if force:
                self._status(port, "rearm")
            else:
                if not auto_open:
                    return
                for _ in range(8):
                    time.sleep(0.5)
                    if self._status(port).get("visible"):      # already on screen
                        return
            self.tablet.shell("input keyevent KEYCODE_WAKEUP", timeout=5)
            # application_id: the browser reuses the tab it opened for us last time
            self.tablet.shell(f"am start -a android.intent.action.VIEW -d http://localhost:{port}/ "
                              f"--es com.android.browser.application_id {self.APP_ID}", timeout=10)
            self.taps = 0
            log("태블릿에서 확장 화면 페이지 열기")
        except (subprocess.SubprocessError, OSError) as ex:
            self.opened_for = None
            log("태블릿 페이지 열기 실패:", ex)

    def _watch(self, port, auto_full):
        """Keep the page status for the settings app; tap a fresh page into full screen."""
        try:
            self.page = self._status(port)
            if not self.page.get("clients"):
                self.taps = 0
                return
            if not (auto_full and self.page.get("needs_tap") and self.taps < 2):
                return
            # the tap must land on the page: only when the browser is in front, awake, unlocked
            if self._browser_in_front():
                x, y = self._browser_center()
                self.taps += 1
                self.tablet.shell(f"input tap {x} {y}", timeout=5)
                log("태블릿 페이지 전체 화면으로")
        except (subprocess.SubprocessError, OSError, IndexError):
            pass
        finally:
            self.watching = False

    def _browser_in_front(self):
        serial = self.tablet.serial
        if serial not in self.browser:
            out = self.tablet.shell("cmd package resolve-activity --brief -a android.intent.action.VIEW "
                                    "-c android.intent.category.BROWSABLE -d http://localhost/", timeout=8)
            self.browser[serial] = out.strip().splitlines()[-1].split("/")[0] if out.strip() else ""
        pkg = self.browser.get(serial)
        top = self.tablet.shell("dumpsys activity activities | grep -m1 topResumedActivity", timeout=8)
        awake = "Awake" in self.tablet.shell("dumpsys power | grep -m1 mWakefulness=", timeout=8)
        locked = "=true" in self.tablet.shell("dumpsys window | grep -m1 isKeyguardShowing", timeout=8)
        return bool(pkg) and f" {pkg}/" in top and awake and not locked

    def _browser_center(self):
        """Middle of the browser's window (split screen, pop-up view), else TAP."""
        pkg = self.browser.get(self.tablet.serial)
        out = self.tablet.shell(f"am stack list | grep -m1 'taskId=.*{pkg}/.*visible=true'", timeout=8)
        m = re.search(r"bounds=\[(\d+),(\d+)\]\[(\d+),(\d+)\]", out)
        if not m:
            return self.TAP
        l, t, r, b = map(int, m.groups())
        return (l + r) // 2, t + (b - t) * 3 // 5      # a bit low: clear of the address bar

    def _leave_page(self):
        """Mode turned off while the page was on screen: back to the tablet's home screen
        (the browser keeps the tab; it is reused next time)."""
        try:
            if self._browser_in_front():
                self.tablet.shell("input keyevent KEYCODE_HOME", timeout=5)
                log("태블릿 홈 화면으로")
        except (subprocess.SubprocessError, OSError, IndexError):
            pass

    def open_now(self, cfg):
        """Settings app button: bring the page up on the tablet now, in full screen."""
        if self.running and self.tablet.serial and self.tablet.adb_ok:
            self.taps = 0
            threading.Thread(target=self._open_page, args=(cfg.get("display_port", 48765), True, True),
                             daemon=True).start()

    def status(self, cfg):
        st = self.page if self.running else {}
        return {"on": cfg.get("mode") == "display", "running": self.running,
                "page": bool(st.get("clients")), "full": bool(st.get("full")),
                "transport": None if not self.port_serial else
                ("usb" if ":" not in self.port_serial else "wifi"),
                "stats": st.get("stats", {}), "adb": bool(self.tablet.adb_ok)}

    @staticmethod
    def _status(port, path="status"):
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/{path}", timeout=2) as r:
                return json.loads(r.read())
        except (OSError, ValueError):
            return {}

    def stop(self, final=True):
        """final: the mode was turned off (the tablet page closes itself); otherwise a
        restart with new settings (the page stays and reconnects)."""
        on_screen = final and self.page.get("visible") and self.tablet.adb_ok
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM if final else signal.SIGINT)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            log("확장 디스플레이 끔" if final else "확장 디스플레이 다시 시작")
        if on_screen:
            threading.Thread(target=self._leave_page, daemon=True).start()
        self.proc = None
        self.page = {}


# ---------------------------------------------------------------- controller
class Controller:
    def __init__(self, screen_px):
        self.cfg = config.load()
        self.usb = aoa.AoaHid()
        self.ble = ble_hid.BleHid(log=log) if self.cfg.get("wireless", True) else None
        self.hid = self.usb
        self.transport = None        # "usb" / "ble" / None
        self.tablet = TabletInfo()
        self.lpx = screen_px
        self.lmm = laptop_mm(*screen_px)
        self.connected = False
        self.active = False
        self.devices = {}
        self.last_scan = 0.0
        self.wake_r, self.wake_w = os.pipe()
        self.cmd_lock = threading.Lock()
        self.cmds = []
        self.edge_inside = False
        self.edge_along = 0.0
        self.edge_push = 0.0
        self.edge_away = 0.0
        self.held = set()
        self.hotkey = parse_hotkey(self.cfg.get("hotkey")) or parse_hotkey(DEFAULT_HOTKEY)
        self.hotkey_paused = 0.0     # the settings app is recording a new hotkey
        self.fx = self.fy = 0.0
        self.mods = 0
        self.keys = []
        self.push = 0.0
        self.est = [0.0, 0.0]
        self.recent = []
        self.seen_t = 0.0
        self.last_retry = 0.0
        self.ready_at = 0.0
        self.last_err = None
        self.geom_version = 0
        self.geom = None
        self.shell = ShellBridge(lambda along: self.request("shell_enter", along),
                                 lambda: self.request("shell_sync"))
        self.update_geometry()
        self.display = ExtendedDisplay(self.tablet, self.display_stopped)
        self.tablet.adb_wifi = self.cfg.get("adb_wifi", True)
        self.tablet.want.set()       # adb info + clipboard whenever a device answers (USB or wireless debugging)
        self.clip = clip.ClipSync(self.cfg, self.tablet, self._set_text, self._set_image, log, notify,
                                  self.shell.clipboard)

    def _set_text(self, text):
        if self.shell.present:
            self.shell.clipboard_text(text)
        else:
            clip.wl_copy_text(text)

    def _set_image(self, path):
        if self.shell.present:
            self.shell.clipboard_image(path)
        else:
            clip.wl_copy_image(path)

    # ---- arrangement
    def update_geometry(self):
        _, _, tpx = self.tablet.get()
        g = Geometry(self.cfg, self.lpx, self.lmm, tpx, self.tablet.mm())
        old = self.geom
        self.geom = g
        if old is None or old.strip() != g.strip() or (old.tpx, old.tmm) != (g.tpx, g.tmm):
            self.geom_version += 1
            self.shell.edge(g.side, g.strip())

    def tablet_label(self):
        m = self.tablet.model or ""
        return "Galaxy Tab" if m.startswith(("SM-X", "SM-T", "SM-P")) else "태블릿"

    def shell_sync(self):
        # state first: the extension builds no barrier while its state is "offline"
        st = "tablet" if self.active else "idle" if self.connected else "disconnected"
        self.shell.state(st, -1.0, self.tablet_label())
        self.shell.hotkey(hotkey_label(self.cfg.get("hotkey") if parse_hotkey(self.cfg.get("hotkey"))
                                       else DEFAULT_HOTKEY))
        # display mode: the tablet is a monitor, the pointer simply moves onto it
        self.shell.edge(self.geom.side, None if self.display_mode() else self.geom.strip())

    def display_mode(self):
        return self.cfg.get("mode") == "display"

    def display_stopped(self):
        """"Stop screen sharing" in the GNOME top bar: the mode goes back to tablet
        control and stays there (saved), instead of the stream starting again."""
        cur = config.load()
        cur["mode"] = "control"
        config.save(cur)
        self.cfg["mode"] = "control"
        log("GNOME에서 화면 공유를 멈춤: 확장 화면 끔")
        self.request("reload")

    def status(self):
        _, _, tpx = self.tablet.get()
        return {
            "running": True, "connected": self.connected, "active": self.active,
            "transport": self.transport,
            "ble": None if self.ble is None else {
                "ready": self.ble.ready, "error": self.ble.error, "name": self.ble.name,
                "pairing": self.ble.pairing,
                "pair_left": max(0, int(self.ble.pair_until - time.time())) if self.ble.pairing else 0,
                "connected": self.ble.connected},
            "adb": self.tablet.adb_ok, "model": self.tablet.model,
            "display": self.display.status(self.cfg),
            "laptop": {"px": list(self.lpx), "mm": list(self.lmm)},
            "tablet": {"px": list(tpx), "mm": list(self.tablet.mm())},
            "config": self.cfg,
        }

    def request(self, cmd, *args):
        with self.cmd_lock:
            self.cmds.append((cmd, args))
        os.write(self.wake_w, b"x")

    # ---- tablet link: USB cable first, BLE when there is no cable
    def try_connect(self):
        now = time.time()
        if self.transport != "usb" and now - self.last_retry >= 2:
            self.last_retry = now
            try:
                self.usb.open()
            except (aoa.AoaError, usb.core.USBError, ValueError) as ex:
                if self.last_err != str(ex):
                    log("USB 대기:", ex)
                    self.last_err = str(ex)
            else:
                if self.active:
                    self.deactivate()
                self._use("usb")
                return
        if self.transport is None and self.ble is not None and self.ble.connected:
            self._use("ble")
        elif self.transport == "ble" and not (self.ble and self.ble.connected):
            self.link_lost("BLE 연결 해제")

    def _use(self, kind):
        self.transport = kind
        self.tablet.transport = kind
        if self.ble is not None and getattr(self.ble, "address", None):
            self.tablet.bt_addr = self.ble.address
        self.hid = self.usb if kind == "usb" else self.ble
        self.connected = True
        self.ready_at = time.time() + (0.8 if kind == "usb" else 0.0)
        self.last_err = None
        if kind == "usb":
            self.tablet.adb_ok = False
            self.tablet.want.set()
        label = "USB" if kind == "usb" else "무선"
        log(f"태블릿 연결됨 ({label})")
        self.shell.state("idle", -1.0, self.tablet_label())
        notify(f"태블릿 연결됨 ({label})")

    def link_lost(self, ex):
        log("태블릿 연결 끊김:", ex)
        if self.active:
            self.deactivate(send=False)
        was = self.transport
        self.connected = False
        self.transport = None
        if was == "usb":
            self.usb.dev = None
            self.last_retry = time.time()
        if self.ble is not None and self.ble.connected and was == "usb":
            self._use("ble")
            return
        self.shell.state("disconnected")
        notify("태블릿 연결 끊김")

    # ---- devices
    def scan(self):
        self.last_scan = time.time()
        known = {d.path for _, d, _ in self.devices.values()}
        for kind, d in physical_devices():
            if d.path in known:
                d.close()
                continue
            self.devices[d.fd] = (kind, d, HANDLERS[kind](self.cfg))
            log(f"입력장치: {kind:8s} {d.path} {d.name}")
            if self.active:
                self._grab(d, True)

    @staticmethod
    def _grab(d, on):
        try:
            d.grab() if on else d.ungrab()
        except OSError:
            pass

    def drop(self, fd):
        _, d, _ = self.devices.pop(fd)
        log("입력장치 제거:", d.path)
        try:
            d.close()
        except OSError:
            pass

    # ---- switching
    def activate(self, along_px):
        if self.active or not self.connected or self.geom.strip() is None or self.display_mode():
            return
        if time.time() < self.ready_at:
            time.sleep(max(0.0, self.ready_at - time.time()))
        self.active = True
        self.clip.to_tablet()        # laptop copy -> tablet clipboard, in the background
        for _, d, _ in self.devices.values():
            self._grab(d, True)
        self.fx = self.fy = self.push = 0.0
        self.held.clear()
        geo = self.geom
        try:
            start, t_along = self.enter_sequence(self.hid, along_px, self.transport == "ble")
        except usb.core.USBError as ex:
            self.link_lost(ex)
            return
        self.est = list(start)
        self.tablet.set_known(*start)
        self.seen_t = time.time()
        self.tablet.fast.set()
        self.shell.state("tablet", along_px, self.tablet_label())
        log(f"태블릿으로 전환 ({geo.side}, {t_along:.0f}px)")

    def enter_sequence(self, hid, along_px, slow_link=False):
        """Put the tablet cursor on the entry edge at the matching position.

        Slam far into the entry corner (clamps exactly at the screen edge), wait until
        Android's velocity tracker forgets that motion, then one jump along the edge:
        a lone report after idle moves exactly `gain` px per count (no acceleration).
        BLE delivers reports in connection-interval batches, so it needs longer waits.
        """
        geo = self.geom
        tw, th = geo.tpx
        g = self.cfg["gain"]
        t_along = geo.to_tablet(along_px)
        B = 20000
        slam, jump, start = {
            "right": ((-B, -B), (0, t_along), (0.0, t_along)),
            "left": ((B, -B), (0, t_along), (tw - 1.0, t_along)),
            "top": ((-B, B), (t_along, 0), (t_along, th - 1.0)),
            "bottom": ((-B, -B), (t_along, 0), (t_along, 0.0)),
        }[geo.side]
        reps, gap, settle = (4, 0.03, 0.4) if slow_link else (3, 0.005, 0.12)
        for _ in range(reps):
            hid.mouse(*slam)
            time.sleep(gap)
        time.sleep(settle)
        hid.mouse(int(round(jump[0] / g)), int(round(jump[1] / g)))
        return start, t_along

    def probe(self, transport, along_px):
        """Test hook: run the entry sequence without grabbing input; returns expected spot."""
        hid = self.usb if transport == "usb" else self.ble
        if hid is None:
            return None
        start, _ = self.enter_sequence(hid, along_px, transport == "ble")
        return start

    def deactivate(self, send=True):
        if not self.active:
            return
        self.active = False
        self.tablet.fast.clear()
        if send and self.connected:
            self.hid.release_all()
        self.mods, self.keys = 0, []
        for _, d, _ in self.devices.values():
            self._grab(d, False)
        self.edge_push = self.edge_away = 0.0
        self.edge_inside = True     # laptop cursor is still parked on the edge strip
        geo = self.geom
        back_at = geo.to_laptop(self.est[1] if geo.vert else self.est[0])
        self.shell.state("laptop" if self.connected else "disconnected", back_at)
        self.edge_along = back_at
        log(f"노트북으로 복귀 ({back_at:.0f}px)")

    # ---- event handling
    def hotkey_hit(self, code, down):
        (self.held.add if down else self.held.discard)(code)
        mods, key = self.hotkey
        if not down or code != key or time.time() < self.hotkey_paused:
            return False
        # exactly these modifiers: Ctrl+Shift+M is not Ctrl+M
        return mods == {m for m, keys in HOTKEY_MODS.items() if any(k in self.held for k in keys)}

    def passive(self, actions):
        for a in actions:
            if a[0] == "key":
                if self.hotkey_hit(a[1], a[2]):
                    a0, b0 = self.geom.overlap()
                    mid = (a0 + b0) / 2 / self.geom.l_len_mm * self.geom.l_len_px
                    self.activate(self.edge_along if self.edge_inside else mid)
                    return
            elif a[0] == "move" and self.edge_inside and not self.shell.present:
                d = self.geom.into(a[1], a[2])
                side = a[2] if self.geom.vert else a[1]
                if d < 0 or abs(side) > 2:
                    # cursor moved away from the edge (or along it): not parked at the edge any more
                    self.edge_away += abs(d) + abs(side)
                    self.edge_push = 0.0
                    if self.edge_away > 6:
                        self.edge_inside = False
                    continue
                self.edge_push += d
                if self.edge_push > self.cfg["push_threshold"] / 2:
                    self.activate(self.edge_along)
                    return

    def forward(self, actions):
        mdx = mdy = wheel = pan = 0
        try:
            for a in actions:
                kind = a[0]
                if kind == "move":
                    self.fx += a[1]
                    self.fy += a[2]
                    ix, iy = int(self.fx), int(self.fy)
                    self.fx -= ix
                    self.fy -= iy
                    mdx += ix
                    mdy += iy
                elif kind == "scroll":
                    wheel += a[1]
                    pan += a[2]
                else:
                    self._flush(mdx, mdy, wheel, pan)
                    mdx = mdy = wheel = pan = 0
                    if kind == "button":
                        self.hid.button(a[1], a[2])
                    elif kind == "key":
                        if self.hotkey_hit(a[1], a[2]):
                            self.deactivate()
                            return
                        # PrtSc while driving the tablet: grab the tablet screen to the
                        # laptop clipboard instead of sending the key (needs adb)
                        if a[1] == e.KEY_SYSRQ and a[2] and self.tablet.adb_ok \
                                and self.cfg.get("prtsc_capture", True):
                            self.clip.capture_screen()
                            continue
                        if a[1] == e.KEY_SYSRQ and self.tablet.adb_ok \
                                and self.cfg.get("prtsc_capture", True):
                            continue    # swallow the release too
                        self._key(a[1], a[2])
            self._flush(mdx, mdy, wheel, pan)
        except usb.core.USBError as ex:
            self.link_lost(ex)

    def _flush(self, dx, dy, wheel, pan):
        if not (dx or dy or wheel or pan):
            return
        self.hid.mouse(dx, dy, wheel, pan)
        if dx or dy:
            self._check_return(dx, dy)

    def _check_return(self, dx, dy):
        pos, t, (tw, th) = self.tablet.get()
        now = time.time()
        self.recent.append((now, abs(dx) + abs(dy)))
        while self.recent and now - self.recent[0][0] > 0.06:
            self.recent.pop(0)
        g = gain_at(sum(m for _, m in self.recent) / 0.06, self.cfg["gain"])
        self.est[0] = max(0.0, min(tw - 1.0, self.est[0] + dx * g))
        self.est[1] = max(0.0, min(th - 1.0, self.est[1] + dy * g))
        if pos is not None and t > self.seen_t:
            self.seen_t = t
            self.est = list(pos)
        geo = self.geom
        x, y = self.est
        back = -geo.into(dx, dy)
        at_edge = {"right": x <= 1.0, "left": x >= tw - 2.0,
                   "top": y >= th - 2.0, "bottom": y <= 1.0}[geo.side]
        along = y if geo.vert else x
        if back > 0 and at_edge and geo.tablet_in_overlap(along):
            self.push += back
            if self.push >= self.cfg["push_threshold"]:
                self.deactivate()
        elif back < 0:
            self.push = 0.0

    def _key(self, code, down):
        if code in keymap.MODIFIERS:
            bit = keymap.MODIFIERS[code]
            self.mods = (self.mods | bit) if down else (self.mods & ~bit)
            self.hid.keyboard(self.mods, self.keys)
        elif code in keymap.KEYS:
            u = keymap.KEYS[code]
            if down and u not in self.keys:
                self.keys.append(u)
            elif not down and u in self.keys:
                self.keys.remove(u)
            self.hid.keyboard(self.mods, self.keys)
        elif code in keymap.CONSUMER:
            self.hid.consumer(keymap.CONSUMER[code] if down else 0)

    # ---- main loop (input thread)
    def run(self):
        self.scan()
        last_geom = last_sync = 0.0
        while True:
            self.try_connect()
            now = time.time()
            if now - self.last_scan > 3:
                self.scan()
            if now - last_geom > 1:
                last_geom = now
                self.update_geometry()
                self.display.tick(self.cfg, self.geom)
            # re-send edge and state now and then: the extension loses them when GNOME
            # re-enables it (unlock) or another daemon instance said "offline"
            if self.shell.present and not self.active and now - last_sync > 20:
                last_sync = now
                self.shell_sync()
            with self.cmd_lock:
                cmds, self.cmds = self.cmds, []
            for cmd, args in cmds:
                if cmd == "enter":       # fallback X11 strip: wait for a real push before switching
                    if not self.shell.present:
                        self.edge_inside, self.edge_along = True, args[0]
                        self.edge_push = self.edge_away = 0.0
                elif cmd == "shell_enter":
                    self.activate(args[0])
                elif cmd == "shell_sync":
                    self.shell_sync()
                elif cmd == "leave":
                    self.edge_inside = False
                elif cmd == "home":         # give control back to the laptop
                    if self.active:
                        self.deactivate()
                elif cmd == "display_open":
                    self.display.open_now(self.cfg)
                elif cmd == "hotkey_pause":    # settings app records a new hotkey (at most 2 min)
                    self.hotkey_paused = time.time() + 120
                elif cmd == "hotkey_resume":
                    self.hotkey_paused = 0.0
                elif cmd == "pair":
                    if self.ble is not None:
                        self.ble.start_pairing(120)
                elif cmd == "reload":
                    new = config.load()
                    self.cfg.clear()
                    self.cfg.update(new)
                    self.update_geometry()
                    if self.display_mode() and self.active:
                        self.deactivate()
                    hk = parse_hotkey(self.cfg.get("hotkey"))
                    if hk is None:
                        log("전환 단축키를 못 읽음, 기본값 사용:", self.cfg.get("hotkey"))
                    elif hk != self.hotkey:
                        log("전환 단축키:", hotkey_label(self.cfg["hotkey"]))
                    self.hotkey = hk or parse_hotkey(DEFAULT_HOTKEY)
                    self.shell_sync()
                    self.display.tick(self.cfg, self.geom)
                    log("설정 다시 읽음:", self.cfg["side"], self.cfg["offset_mm"], self.cfg.get("mode"))
                elif cmd == "quit":
                    self.deactivate()
                    self.display.stop()
                    if self.ble is not None:
                        self.ble.shutdown()
                    self.shell.state("offline")
                    self.usb.close()
                    return
            try:
                r, _, _ = select.select(list(self.devices) + [self.wake_r], [], [], 0.5)
            except (OSError, ValueError):
                r = []
            for fd in r:
                if fd == self.wake_r:
                    os.read(self.wake_r, 64)
                    continue
                if fd not in self.devices:
                    continue
                _, d, handler = self.devices[fd]
                actions = []
                try:
                    for ev in d.read():
                        handler.event(ev, actions)
                except BlockingIOError:
                    pass
                except OSError:
                    self.drop(fd)
                    continue
                if actions:
                    (self.forward if self.active else self.passive)(actions)


# ---------------------------------------------------------------- IPC
class IpcHandler(socketserver.StreamRequestHandler):
    def handle(self):
        ctl = self.server.ctl
        try:
            req = json.loads(self.rfile.readline())
        except ValueError:
            return
        cmd = req.get("cmd")
        if cmd == "probe":
            exp = ctl.probe(req.get("transport", "usb"), float(req.get("along", 540)))
            self.wfile.write((json.dumps({"expected": exp}) + "\n").encode())
            return
        if cmd in ("reload", "quit", "pair", "home", "display_open", "hotkey_pause", "hotkey_resume"):
            ctl.request(cmd)
            if cmd == "quit":
                self.server.ui.quit_soon()
        self.wfile.write((json.dumps(ctl.status(), ensure_ascii=False) + "\n").encode())


class IpcServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


# ---------------------------------------------------------------- edge strip
class EdgeUI:
    """Thin always-on-top X11 strip on the shared edge. Pointer entering it = switch."""

    def __init__(self, root):
        self.root = root
        self.ctl = None
        self.version = -1
        self.quit_flag = False
        self.mapped_at = time.time()
        root.overrideredirect(True)
        root.configure(bg="black")
        root.attributes("-topmost", True)
        try:
            root.attributes("-alpha", 0.01)
        except tk.TclError:
            pass
        root.bind("<Enter>", self.on_enter)
        root.bind("<Leave>", lambda ev: self.ctl.request("leave"))
        root.withdraw()

    def on_enter(self, ev):
        geo = self.ctl.geom
        strip = geo.strip()
        if strip is None or time.time() - self.mapped_at < 1.0:
            return
        px, py = self.root.winfo_pointerxy()
        x, y, w, h = strip
        if not (x - 1 <= px <= x + w and y - 1 <= py <= y + h):
            log(f"가장자리 진입 무시 (pointer {px},{py})")
            return
        self.ctl.request("enter", py if geo.vert else px)

    def quit_soon(self):
        self.quit_flag = True

    def tick(self):
        if self.quit_flag:
            self.root.after(300, self.root.destroy)
            return
        ctl = self.ctl
        key = (ctl.geom_version, ctl.shell.present)
        if key != self.version:
            self.version = key
            s = None if ctl.shell.present else ctl.geom.strip()
            if s is None:
                self.root.withdraw()
            else:
                x, y, w, h = s
                self.root.geometry(f"{w}x{h}+{x}+{y}")
                self.root.deiconify()
                self.mapped_at = time.time()
                log("가장자리 영역:", s)
        self.root.lift()
        self.root.after(500, self.tick)


def main():
    lock = open(config.LOCK_PATH, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("이미 실행 중", file=sys.stderr)
        sys.exit(1)
    root = tk.Tk()
    root.title("galaxy-multicontrol-edge")
    ui = EdgeUI(root)
    ctl = Controller((root.winfo_screenwidth(), root.winfo_screenheight()))
    ui.ctl = ctl
    try:
        os.unlink(config.SOCKET_PATH)
    except OSError:
        pass
    srv = IpcServer(config.SOCKET_PATH, IpcHandler)
    srv.ctl, srv.ui = ctl, ui
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    t = threading.Thread(target=ctl.run, daemon=True)
    t.start()
    log(f"노트북 화면 {ctl.lpx} {ctl.lmm[0]:.0f}x{ctl.lmm[1]:.0f}mm")
    signal.signal(signal.SIGTERM, lambda *a: ui.quit_soon())
    signal.signal(signal.SIGINT, lambda *a: ui.quit_soon())
    root.after(100, ui.tick)
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass
    finally:
        ctl.request("quit")
        t.join(timeout=6)
        srv.server_close()
        try:
            os.unlink(config.SOCKET_PATH)
        except OSError:
            pass


if __name__ == "__main__":
    main()
