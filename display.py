#!/usr/bin/env python3
"""Extended display: the tablet becomes a second monitor of the laptop.

* Mutter (GNOME) creates a virtual monitor through its ScreenCast/RemoteDesktop
  D-Bus API; GNOME treats it like a plugged-in screen.
* GStreamer encodes it to H.264 (VA-API on Intel/AMD, openh264 otherwise).
* A small HTTP + WebSocket server sends the stream to a web page opened in the
  tablet browser (WebCodecs decodes it). The page is reached as
  http://localhost:PORT through `adb reverse`, so nothing is installed on the
  tablet and the page counts as a secure context.
* Touches and pen on the tablet come back over the same WebSocket and are fed to
  Mutter as touch / absolute pointer events on that monitor.

Run by the daemon (`display.py --width 1280 --height 800 --port 48765`), or by hand.
"""
import argparse
import asyncio
import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gio, GLib, Gst, GstVideo  # noqa: E402

import h264sps  # noqa: E402

RD, SC = "org.gnome.Mutter.RemoteDesktop", "org.gnome.Mutter.ScreenCast"
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
BTN_LEFT, BTN_RIGHT = 0x110, 0x111


def log(*a):
    print(time.strftime("%H:%M:%S"), "[display]", *a, flush=True)


# ---------------------------------------------------------------- Mutter
class Mutter:
    """A remote-desktop session with one virtual monitor."""

    def __init__(self, on_node, on_closed):
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.errors = {}
        self.rd = self._call(RD, "/org/gnome/Mutter/RemoteDesktop", RD, "CreateSession",
                             None, "(o)")[0]
        sid = self.bus.call_sync(RD, self.rd, "org.freedesktop.DBus.Properties", "Get",
                                 GLib.Variant("(ss)", (RD + ".Session", "SessionId")),
                                 GLib.VariantType("(v)"), 0, 5000, None).unpack()[0]
        sc = self._call(SC, "/org/gnome/Mutter/ScreenCast", SC, "CreateSession",
                        GLib.Variant("(a{sv})", ({"remote-desktop-session-id": GLib.Variant("s", sid)},)),
                        "(o)")[0]
        # cursor-mode 1 = embedded: the laptop cursor is drawn into the stream
        self.stream = self._call(SC, sc, SC + ".Session", "RecordVirtual",
                                 GLib.Variant("(a{sv})", ({"cursor-mode": GLib.Variant("u", 1)},)),
                                 "(o)")[0]
        self.bus.signal_subscribe(SC, SC + ".Stream", "PipeWireStreamAdded", self.stream, None,
                                  Gio.DBusSignalFlags.NONE,
                                  lambda *a: on_node(a[5].unpack()[0]))
        self.bus.signal_subscribe(RD, RD + ".Session", "Closed", self.rd, None,
                                  Gio.DBusSignalFlags.NONE, lambda *a: on_closed())
        self._call(RD, self.rd, RD + ".Session", "Start", None, None)

    def _call(self, dest, path, iface, method, args, ret):
        r = self.bus.call_sync(dest, path, iface, method, args,
                               GLib.VariantType(ret) if ret else None, 0, 5000, None)
        return r.unpack() if r else None

    def _notify(self, method, sig, args):
        self.bus.call(RD, self.rd, RD + ".Session", method, GLib.Variant(sig, args),
                      None, 0, 1000, None, self._done, method)

    def _done(self, bus, res, method):
        try:
            bus.call_finish(res)
        except GLib.Error as ex:
            if not self.errors.get(method):
                log(f"{method} 실패:", ex.message)
            self.errors[method] = True

    def stop(self):
        try:
            self._call(RD, self.rd, RD + ".Session", "Stop", None, None)
        except GLib.Error:
            pass

    # input on the virtual monitor (x, y in its pixels)
    def pointer(self, x, y):
        self._notify("NotifyPointerMotionAbsolute", "(sdd)", (self.stream, x, y))

    def button(self, button, down):
        self._notify("NotifyPointerButton", "(ib)", (button, down))

    def touch_down(self, slot, x, y):
        self._notify("NotifyTouchDown", "(sudd)", (self.stream, slot, x, y))

    def touch_move(self, slot, x, y):
        self._notify("NotifyTouchMotion", "(sudd)", (self.stream, slot, x, y))

    def touch_up(self, slot):
        self._notify("NotifyTouchUp", "(u)", (slot,))


# ---------------------------------------------------------------- placement
DC = "org.gnome.Mutter.DisplayConfig"


def display_state(bus):
    return bus.call_sync(DC, "/org/gnome/Mutter/DisplayConfig", DC, "GetCurrentState", None,
                         None, 0, 5000, None).unpack()


def place(bus, virtual_connectors_before, side, offset_px, want_scale=1.0, size=None):
    """Put the new (virtual) monitor next to the laptop screen like the arrangement in
    the settings app: side of the laptop, shifted offset_px along the shared edge, with
    the UI scale given (2 = same text size as half the resolution, but sharp)."""
    serial, monitors, logical, props = display_state(bus)
    logical_px = props.get("layout-mode", 1) == 1   # 2 = physical: layout in real pixels
    current = {}                                    # connector -> (mode id, w, h, scales)
    for (conn, *_), modes, _props in monitors:
        for mid, w, h, _rate, _pref, scales, mprops in modes:
            if mprops.get("is-current"):
                current[conn] = (mid, w, h, list(scales))

    def layout_size(conn, sc):
        _, w, h, _ = current[conn]
        return (round(w / sc), round(h / sc)) if logical_px else (w, h)
    new = [c for c in current if c not in virtual_connectors_before]
    if not new:
        return False
    vconn = new[0]
    if size and tuple(current[vconn][1:3]) != tuple(size):
        return False                # still the placeholder mode: the stream hasn't negotiated yet
    lms = []
    laptop = None
    for x, y, scale, transform, primary, mons, _p in logical:
        conns = [m[0] for m in mons]
        if vconn in conns:
            continue
        lms.append([x, y, scale, transform, primary, conns])
        if primary or laptop is None:
            laptop = lms[-1]
    if laptop is None:
        return False
    lw, lh = layout_size(laptop[5][0], laptop[2])
    lx, ly = laptop[0], laptop[1]
    vscale = next((s for s in current[vconn][3] if abs(s - want_scale) < 0.01), 1.0)
    vw, vh = layout_size(vconn, vscale)
    off = int(offset_px)
    vx, vy = {"right": (lx + lw, ly + off), "left": (lx - vw, ly + off),
              "bottom": (lx + off, ly + lh), "top": (lx + off, ly - vh)}[side]
    rects = [(l[0], l[1], *layout_size(l[5][0], l[2])) for l in lms]

    def overlaps(x, y):
        return any(x < rx + rw and rx < x + vw and y < ry + rh and ry < y + vh for rx, ry, rw, rh in rects)
    if overlaps(vx, vy):        # another monitor already sits there: go past all of them
        if side == "right":
            vx = max(rx + rw for rx, _, rw, _ in rects)
        elif side == "left":
            vx = min(rx for rx, _, _, _ in rects) - vw
        elif side == "bottom":
            vy = max(ry + rh for _, ry, _, rh in rects)
        else:
            vy = min(ry for _, ry, _, _ in rects) - vh
    lms.append([vx, vy, vscale, 0, False, [vconn]])
    mx, my = min(l[0] for l in lms), min(l[1] for l in lms)     # layouts start at 0,0
    args = [(l[0] - mx, l[1] - my, l[2], l[3], l[4],
             [(c, current[c][0], {}) for c in l[5]]) for l in lms]
    bus.call_sync(DC, "/org/gnome/Mutter/DisplayConfig", DC, "ApplyMonitorsConfig",
                  GLib.Variant("(uua(iiduba(ssa{sv}))a{sv})", (serial, 1, args, {})),
                  None, 0, 5000, None)
    log(f"가상 모니터 배치: 노트북 {side}, {vx - mx},{vy - my}, 배율 {vscale:g}")
    return True


# ---------------------------------------------------------------- GStreamer
def _encoders(kbps, fps, quality):
    """(converter, encoder) candidates, best first. Long GOP: keyframes are sent when a
    page connects or asks for one, periodic ones would only cost bandwidth."""
    gop = fps * 60
    out = []
    if Gst.ElementFactory.find("vaapih264enc"):
        rcs = [f"rate-control=qvbr bitrate={kbps} quality-factor={quality}",
               f"rate-control=vbr bitrate={kbps}", f"rate-control=cbr bitrate={kbps}"]
        convs = ["vaapipostproc"] if Gst.ElementFactory.find("vaapipostproc") else []
        convs.append("videoconvert ! video/x-raw,format=NV12")
        for rc in rcs:
            for prof in ("high", "main", "constrained-baseline"):
                for conv in convs:
                    out.append((conv, f"vaapih264enc {rc} keyframe-period={gop} max-bframes=0 num-slices=4 "
                                      f"! video/x-h264,profile={prof}"))
    if Gst.ElementFactory.find("openh264enc"):
        out.append(("videoconvert ! video/x-raw,format=I420",
                    f"openh264enc bitrate={kbps * 1000} rate-control=bitrate complexity=low "
                    f"usage-type=screen gop-size={gop}"))
    if Gst.ElementFactory.find("x264enc"):
        out.append(("videoconvert ! video/x-raw,format=I420",
                    f"x264enc tune=zerolatency speed-preset=veryfast bitrate={kbps} "
                    f"key-int-max={gop} bframes=0 ! video/x-h264,profile=high"))
    return out


def _works(conv, enc, w, h):
    """Encode a few test frames: catches settings the driver refuses only at run time."""
    try:
        p = Gst.parse_launch(f"videotestsrc num-buffers=3 ! video/x-raw,format=BGRx,width={w},height={h} "
                             f"! {conv} ! {enc} ! h264parse ! fakesink")
    except GLib.Error:
        return False
    p.set_state(Gst.State.PLAYING)
    msg = p.get_bus().timed_pop_filtered(8 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    p.set_state(Gst.State.NULL)
    return msg is not None and msg.type == Gst.MessageType.EOS


def make_pipeline(node, w, h, kbps, fps, quality):
    for conv, enc in _encoders(kbps, fps, quality):
        if not _works(conv, enc, w, h):
            continue
        p = Gst.parse_launch(
            # keepalive repeats the last frame now and then while nothing changes, so a
            # page that connects gets a picture at once
            f"pipewiresrc path={node} always-copy=true do-timestamp=true keepalive-time=250 "
            f"! video/x-raw,width={w},height={h},max-framerate={fps}/1 "
            f"! queue leaky=downstream max-size-buffers=1 ! {conv} ! {enc} "
            f"! h264parse config-interval=-1 ! video/x-h264,stream-format=byte-stream,alignment=au "
            f"! appsink name=sink emit-signals=true sync=false max-buffers=30")
        log("인코더:", conv.split()[0], "→", " ".join(enc.split()[:3]), enc.split("profile=")[-1])
        return p
    raise RuntimeError("H.264 인코더 없음 (gstreamer1.0-vaapi 또는 gstreamer1.0-plugins-bad 필요)")


# ---------------------------------------------------------------- web server
class Client:
    def __init__(self, writer):
        self.w = writer
        self.waiting_key = True     # skip frames until a keyframe (fresh or after a drop)
        self.state = {}             # page: visible, focused, full (screen), everFull


class Server:
    def __init__(self, port, size, mutter, want_key, decoder="prefer-software", stats=False):
        self.port, self.size, self.mutter, self.want_key = port, size, mutter, want_key
        self.decoder = decoder
        self.show_stats = stats
        self.last_stats = {}        # latest delay report from the page
        self.clients = set()
        self.loop = None
        self.touch = {}             # pointerId -> slot
        self.sent = [0, 0]          # frames, bytes since the last stats line

    def start(self):
        ready = threading.Event()

        def run():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                srv = self.loop.run_until_complete(
                    asyncio.start_server(self._conn, "127.0.0.1", self.port))
            except OSError as ex:
                log(f"포트 {self.port} 사용 불가:", ex.strerror)
                ready.set()
                return
            self.ok = True
            log(f"웹 서버 http://localhost:{self.port}/")
            ready.set()
            self.loop.run_until_complete(srv.serve_forever())

        self.ok = False
        threading.Thread(target=run, daemon=True).start()
        ready.wait(5)
        return self.ok

    # -- frames from the GStreamer thread
    def frame(self, data, key):
        if self.loop and self.clients:
            self.loop.call_soon_threadsafe(self._send_frame, data, key)

    def _send_frame(self, data, key):
        # timestamp = send time (server monotonic us): the page measures transfer delay with it
        ts = time.monotonic_ns() // 1000
        msg = ws_frame(b"\x01" + (b"\x01" if key else b"\x00") + struct.pack(">Q", ts) + data, 2)
        self.sent[0] += 1
        self.sent[1] += len(data)
        for c in list(self.clients):
            if c.state.get("visible") is False:     # tab in the background: no video
                continue
            if c.waiting_key and not key:
                continue
            if c.w.transport.get_write_buffer_size() > 4 << 20:     # tablet can't keep up
                c.waiting_key = True
                self.want_key()
                continue
            c.waiting_key = False
            c.w.write(msg)

    # -- HTTP / WebSocket
    async def _conn(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        lines = head.decode(errors="replace").split("\r\n")
        try:
            method, path, _ = lines[0].split(" ", 2)
        except ValueError:
            writer.close()
            return
        hdr = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:] if l)}
        path = path.split("?")[0]
        if path == "/ws" and hdr.get("upgrade", "").lower() == "websocket":
            await self._ws(reader, writer, hdr)
            return
        if path == "/drop":         # the daemon moved the port to another adb transport
            for c in list(self.clients):
                c.w.close()         # the page reconnects within a second, over the new one
            path = "/status"
        if path == "/rearm":        # settings app "open on tablet": full screen again
            for c in list(self.clients):
                c.state["everFull"] = False
                c.w.write(ws_frame(b'{"t":"rearm"}', 1))
            path = "/status"
        if path == "/status":       # the daemon: is a page showing, does it need the full-screen tap
            st = [c.state for c in self.clients]
            body = json.dumps({
                "clients": len(self.clients),
                # (the page gets focus only after a first touch: visibility is what counts;
                #  the daemon checks with adb that the browser is in front before tapping)
                "needs_tap": any(x.get("visible") and not x.get("full") and not x.get("everFull")
                                 for x in st),
                "full": any(x.get("full") for x in st),
                "visible": any(x.get("visible") for x in st),
                "stats": self.last_stats if self.clients else {},
            }).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()
            return
        files = {"/": ("index.html", "text/html; charset=utf-8"),
                 "/app.js": ("app.js", "text/javascript; charset=utf-8")}
        if method != "GET" or path not in files:
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        else:
            name, ctype = files[path]
            with open(os.path.join(WEB, name), "rb") as f:
                body = f.read()
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                         f"Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    async def _ws(self, reader, writer, hdr):
        accept = base64.b64encode(hashlib.sha1(
            (hdr.get("sec-websocket-key", "") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        c = Client(writer)
        w, h = self.size
        writer.write(ws_frame(json.dumps({"t": "hello", "w": w, "h": h, "v": web_version(),
                                          "dec": self.decoder, "stats": self.show_stats}).encode(), 1))
        self.clients.add(c)
        log("태블릿 화면 연결됨")
        self.want_key()
        try:
            while True:
                op, payload = await ws_read(reader)
                if op == 8:
                    break
                if op == 9:
                    writer.write(ws_frame(payload, 10))
                elif op == 1:
                    self._input(json.loads(payload), c)
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            self.clients.discard(c)
            for slot in self.touch.values():
                self.mutter.touch_up(slot)
            self.touch.clear()
            writer.close()
            log("태블릿 화면 연결 끊김")

    def _input(self, m, c):
        t = m.get("t")
        if t == "key":
            c.waiting_key = True
            self.want_key()
            return
        if t == "ping":             # clock sync for the page's delay measurement
            c.w.write(ws_frame(json.dumps({"t": "pong", "c": m.get("c"),
                                           "s": time.monotonic_ns() / 1e6}).encode(), 1))
            return
        if t == "stats":
            if "fps" in m:
                self.last_stats = {k: v for k, v in m.items() if k != "t"}
            log("태블릿:", " ".join(f"{k}={v}" for k, v in m.items() if k != "t"))
            return
        if t == "state":
            if m.get("visible") and c.state.get("visible") is False:    # back in front
                c.waiting_key = True
                self.want_key()
            c.state = m
            return
        w, h = self.size
        x = min(max(float(m.get("x", 0)), 0.0), 1.0) * (w - 1)
        y = min(max(float(m.get("y", 0)), 0.0), 1.0) * (h - 1)
        if m.get("kind") == "touch":
            pid = m.get("id")
            if t == "down":
                slot = next(i for i in range(32) if i not in self.touch.values())
                self.touch[pid] = slot
                self.mutter.touch_down(slot, x, y)
            elif t == "move" and pid in self.touch:
                self.mutter.touch_move(self.touch[pid], x, y)
            elif t in ("up", "cancel") and pid in self.touch:
                self.mutter.touch_up(self.touch.pop(pid))
        else:                                   # pen or mouse: absolute pointer
            self.mutter.pointer(x, y)
            if t in ("down", "up"):
                btn = BTN_RIGHT if m.get("button") == 2 else BTN_LEFT
                self.mutter.button(btn, t == "down")


STOPPED_IN_GNOME = 4    # exit code: the user stopped the screen sharing in GNOME


def _bye(server):
    for c in list(server.clients):
        try:
            c.w.write(ws_frame(b'{"t":"bye"}', 1))
            c.w.close()
        except (ConnectionError, RuntimeError):
            pass


def web_version():
    """Changes when the page files change: an open page reloads itself on reconnect."""
    h = hashlib.sha1()
    for name in ("index.html", "app.js"):
        with open(os.path.join(WEB, name), "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:12]


def ws_frame(payload, op):
    n = len(payload)
    if n < 126:
        head = struct.pack(">BB", 0x80 | op, n)
    elif n < 1 << 16:
        head = struct.pack(">BBH", 0x80 | op, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | op, 127, n)
    return head + payload


async def ws_read(reader):
    """One (unfragmented) client frame -> (opcode, payload)."""
    b0, b1 = await reader.readexactly(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", await reader.readexactly(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", await reader.readexactly(8))[0]
    if n > 1 << 20:
        raise ValueError("frame too big")
    mask = await reader.readexactly(4) if b1 & 0x80 else b"\0\0\0\0"
    data = bytearray(await reader.readexactly(n))
    for i in range(n):
        data[i] ^= mask[i & 3]
    return b0 & 0x0F, bytes(data)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=800)
    ap.add_argument("--port", type=int, default=48765)
    ap.add_argument("--kbps", type=int, default=20000, help="maximum bitrate")
    ap.add_argument("--quality", type=int, default=20, help="1 (best) .. 51, VA-API qvbr")
    ap.add_argument("--scale", type=float, default=1.0, help="GNOME UI scale of the monitor")
    ap.add_argument("--decoder", default="software", choices=["software", "hardware"],
                    help="tablet decoder: Android hardware decoders hold one frame back")
    ap.add_argument("--stats", action="store_true", help="show delay figures on the tablet")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--side", default="right", choices=["right", "left", "top", "bottom"])
    ap.add_argument("--offset-px", type=float, default=0.0)
    a = ap.parse_args()

    Gst.init(None)
    loop = GLib.MainLoop()
    state = {"pipe": None}

    def want_key():
        p = state["pipe"]
        if p:
            p.get_by_name("sink").send_event(
                GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0))

    enc_ms = []
    sps_cache = {}

    def on_sample(sink):
        s = sink.emit("pull-sample")
        buf = s.get_buffer()
        p = state["pipe"]
        clock = p.get_clock() if p else None
        if clock and buf.pts != Gst.CLOCK_TIME_NONE:      # capture -> encoded
            enc_ms.append((clock.get_time() - p.get_base_time() - buf.pts) / 1e6)
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            # SPS fix-up: tells the tablet's decoder not to hold frames back
            data = h264sps.fix_access_unit(bytes(info.data), sps_cache)
            server.frame(data, not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
            buf.unmap(info)
        return Gst.FlowReturn.OK

    def report():
        n, b = server.sent
        if n and server.clients:
            e = sorted(enc_ms) or [0]
            log(f"전송 {n / 5:.0f}fps {b * 8 / 5 / 1000:.0f}kbps 인코딩 {e[len(e) // 2]:.1f}ms "
                f"(최대 {e[-1]:.1f})")
        server.sent = [0, 0]
        enc_ms.clear()
        return True

    def on_node(node):
        log("가상 모니터 PipeWire 노드:", node)
        p = make_pipeline(node, a.width, a.height, a.kbps, a.fps, a.quality)
        p.get_by_name("sink").connect("new-sample", on_sample)
        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", lambda b, msg: (log("GStreamer 오류:", msg.parse_error()[0].message),
                                                       loop.quit()))
        p.set_state(Gst.State.PLAYING)
        state["pipe"] = p
        GLib.timeout_add(300, arrange)

    def closed():
        # not us (we stop the session only after the loop ends): the user pressed
        # "stop screen sharing" in the top bar -> the daemon turns the mode off
        log("GNOME에서 화면 공유 중지")
        state["final"] = state["stopped_in_gnome"] = True
        loop.quit()

    try:
        before = {m[0][0] for m in display_state(Gio.bus_get_sync(Gio.BusType.SESSION, None))[1]}
    except GLib.Error:
        before = set()
    tries = {"n": 0}

    def arrange():
        tries["n"] += 1
        try:
            done = place(mutter.bus, before, a.side, a.offset_px, a.scale, (a.width, a.height))
        except GLib.Error as ex:
            log("가상 모니터 배치 실패:", ex.message)
            return False
        return not done and tries["n"] < 20      # monitor shows up once the stream runs

    try:
        mutter = Mutter(on_node, closed)
    except GLib.Error as ex:
        log("가상 모니터를 만들 수 없음:", ex.message)
        sys.exit(2)
    log(f"가상 모니터 {a.width}x{a.height} 생성")
    server = Server(a.port, (a.width, a.height), mutter, want_key,
                    "prefer-hardware" if a.decoder == "hardware" else "prefer-software", a.stats)
    GLib.timeout_add_seconds(5, report)
    if not server.start():
        mutter.stop()
        sys.exit(3)

    # SIGTERM: the mode was turned off -> the tablet page closes itself
    # SIGINT: restart with new settings -> the page stays and reconnects
    state["final"] = False
    state["stopped_in_gnome"] = False

    def on_signal(final):
        state["final"] = final
        loop.quit()
        return False
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 15, on_signal, True)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 2, on_signal, False)
    try:
        loop.run()
    finally:
        if state["final"] and server.loop and server.clients:   # restart: the page just reconnects
            server.loop.call_soon_threadsafe(_bye, server)
            time.sleep(0.3)
        if state["pipe"]:
            state["pipe"].set_state(Gst.State.NULL)
        mutter.stop()
        log("종료")
    if state["stopped_in_gnome"]:
        sys.exit(STOPPED_IN_GNOME)


if __name__ == "__main__":
    main()
