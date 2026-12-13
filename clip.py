"""Clipboard sharing over adb (USB debugging or wireless debugging):

* text copied on the tablet lands in the laptop clipboard
* text copied on the laptop is put in the tablet clipboard when control moves
  to the tablet (android/ClipSet.java, run with app_process: nothing installed)
* a screenshot taken on the tablet is saved to ~/Pictures/Galaxy Tab and put
  in the laptop clipboard as an image

The tablet clipboard is read with the clipboard binder service as the shell
user (no app on the tablet). Only the clip description is polled; the content
is fetched once per copy.
"""
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time

SCREENSHOT_DIRS = ["/sdcard/DCIM/Screenshots", "/sdcard/Pictures/Screenshots"]
HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "android", "gmc-clip.dex")
HELPER_ON_TABLET = "/data/local/tmp/gmc-clip.dex"
MAX_PUSH = 256 * 1024         # bytes of laptop text sent to the tablet
GET_CLIP, GET_DESC = 4, 5     # IClipboard transaction codes (getPrimaryClip, getPrimaryClipDescription)


def parcel_bytes(out):
    """`service call` hex dump -> raw parcel bytes."""
    data = bytearray()
    for line in out.splitlines():
        m = re.match(r"\s*0x[0-9a-f]+:\s+((?:[0-9a-f]{8}\s+){1,4})", line)
        if not m:
            continue
        for word in m.group(1).split():
            data += int(word, 16).to_bytes(4, "little")
    return bytes(data)


def clip_text(parcel):
    """Plain-text String8 of the ClipData item (TextUtils kind=1 + String8).

    The clip label is encoded the same way and comes first, so the last match is
    the item text. A false match can start one word early, where the "string" is really the low
    byte of the next length field (kind 1, length 1, then the real length word):
    when a valid string also starts one word later, that one is the real text."""
    n = len(parcel)
    found = {}
    for i in range(0, n - 8, 4):
        if int.from_bytes(parcel[i:i + 4], "little") != 1:
            continue
        ln = int.from_bytes(parcel[i + 4:i + 8], "little", signed=True)
        if ln <= 0 or i + 8 + ln >= n or parcel[i + 8 + ln] != 0:
            continue
        raw = parcel[i + 8:i + 8 + ln]
        if any(b < 0x20 and b not in (9, 10, 13) for b in raw):
            continue
        try:
            found[i] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    real = [i for i in sorted(found) if i + 4 not in found]
    return found[real[-1]].replace("\r\n", "\n") if real else None


class ClipSync:
    def __init__(self, cfg, tablet, set_text, set_image, log, notify):
        self.cfg, self.tablet = cfg, tablet
        self.set_text, self.set_image = set_text, set_image
        self.log, self.notify = log, notify
        self.adb = shutil.which("adb")
        self.last_desc = None
        self.last_text = None      # last text seen on either side (echo guard)
        self.helper_serial = None  # tablet that has the current helper dex
        self.push_lock = threading.Lock()
        self.seen_shots = None
        if self.adb:
            threading.Thread(target=self._loop, daemon=True).start()

    def _sh(self, cmd, timeout=4):
        return self.tablet.shell(cmd, timeout=timeout)

    def _call(self, code):
        return self._sh(f"service call clipboard {code} s16 com.android.shell s16 '' i32 0 i32 0")

    def _loop(self):
        while True:
            time.sleep(1.0)
            if not self.tablet.adb_ok:
                self.last_desc = None
                self.helper_serial = None
                self.seen_shots = None
                continue
            try:
                if self.cfg.get("clipboard_sync", True):
                    self._poll_clip()
                if self.cfg.get("screenshot_sync", True):
                    self._poll_shots()
            except (subprocess.SubprocessError, OSError) as ex:
                self.log("클립보드 동기화 오류:", ex)

    # ---- text clipboard
    def _poll_clip(self):
        desc = hashlib.sha1(self._call(GET_DESC).encode()).hexdigest()
        first = self.last_desc is None
        if desc == self.last_desc:
            return
        self.last_desc = desc
        if first:            # don't overwrite the laptop clipboard on startup
            return
        text = clip_text(parcel_bytes(self._call(GET_CLIP)))
        if text and text != self.last_text:
            self.last_text = text
            self.set_text(text)
            preview = text if len(text) < 40 else text[:37] + "…"
            self.log(f"태블릿 클립보드 → 노트북 ({len(text)}자)")
            self.notify(f"태블릿에서 복사함: {preview}")

    def to_tablet(self):
        """Laptop clipboard text -> tablet clipboard (call when control moves to the tablet)."""
        if self.adb and self.tablet.serial and self.cfg.get("clipboard_sync", True):
            threading.Thread(target=self._to_tablet, daemon=True).start()

    def _to_tablet(self):
        if not self.push_lock.acquire(blocking=False):
            return
        try:
            text = wl_paste_text()
            if not text or text == self.last_text or len(text.encode()) > MAX_PUSH:
                return
            serial = self.tablet.serial
            if self.helper_serial != serial:
                self.tablet.push(HELPER, HELPER_ON_TABLET)
                self.helper_serial = serial
            self.last_text = text           # the tablet poll will see it: don't copy it back
            out = self.tablet.shell_input(
                f"CLASSPATH={HELPER_ON_TABLET} app_process / ClipSet laptop", text.encode(), timeout=20)
            if out.startswith("ok"):
                self.log(f"노트북 클립보드 → 태블릿 ({len(text)}자)")
            else:
                self.helper_serial = None
                self.log("태블릿 클립보드 쓰기 실패:", out.strip()[-200:])
        except (subprocess.SubprocessError, OSError) as ex:
            self.log("태블릿 클립보드 쓰기 오류:", ex)
        finally:
            self.push_lock.release()

    # ---- screenshots
    def _poll_shots(self):
        found = []
        for d in SCREENSHOT_DIRS:
            out = self._sh(f"ls -t '{d}' 2>/dev/null | head -5")
            found += [f"{d}/{n}" for n in out.splitlines() if n.strip()]
        if self.seen_shots is None:
            self.seen_shots = set(found)
            return
        new = [f for f in found if f not in self.seen_shots]
        self.seen_shots.update(found)
        if not new:
            return
        path = new[0]
        dest_dir = os.path.expanduser(self.cfg.get("screenshot_dir", "~/Pictures/Galaxy Tab"))
        os.makedirs(dest_dir, exist_ok=True)
        local = os.path.join(dest_dir, os.path.basename(path))
        time.sleep(0.8)      # let the tablet finish writing the file
        self.tablet.pull(path, local)
        if not os.path.exists(local):
            return
        png = self._to_png(local)
        self.set_image(png)
        self.log("태블릿 스크린샷 → 노트북:", local)
        self.notify("태블릿 스크린샷을 클립보드에 복사함")

    @staticmethod
    def _to_png(path):
        if path.lower().endswith(".png"):
            return path
        try:
            import gi
            gi.require_version("GdkPixbuf", "2.0")
            from gi.repository import GdkPixbuf
            out = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "galaxy-mc-shot.png")
            GdkPixbuf.Pixbuf.new_from_file(path).savev(out, "png", [], [])
            return out
        except Exception:     # noqa: BLE001 - fall back to the original file
            return path


def wl_paste_text():
    """Laptop clipboard as text, or None (no text in it, or no wl-paste)."""
    if not shutil.which("wl-paste"):
        return None
    types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=3).stdout.decode()
    if not any(t.startswith("text/plain") or t in ("UTF8_STRING", "STRING", "TEXT")
               for t in types.split()):
        return None
    r = subprocess.run(["wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8"],
                       capture_output=True, timeout=3)
    if r.returncode != 0:
        r = subprocess.run(["wl-paste", "--no-newline", "--type", "text"], capture_output=True, timeout=3)
    return r.stdout.decode(errors="replace") if r.returncode == 0 else None


def wl_copy_text(text):
    if shutil.which("wl-copy"):
        subprocess.run(["wl-copy"], input=text.encode(), timeout=5)


def wl_copy_image(path):
    if shutil.which("wl-copy"):
        mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
        with open(path, "rb") as f:
            subprocess.run(["wl-copy", "--type", mime], stdin=f, timeout=10)
