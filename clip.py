"""Clipboard sharing over adb (USB debugging or wireless debugging):

* text copied on the tablet lands in the laptop clipboard
* text or an image copied on the laptop is put in the tablet clipboard when
  control moves to the tablet (android/ClipSet.java, run with app_process:
  nothing installed). Images go through MediaStore (Pictures/Laptop, only the
  latest one is kept) so apps can read the content:// URI in the clip.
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
MAX_IMAGE = 30 * 1024 * 1024  # bytes of a laptop image sent to the tablet
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
MEDIA = "content://media/external/images/media"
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
    def __init__(self, cfg, tablet, set_text, set_image, log, notify, get_laptop=None):
        self.cfg, self.tablet = cfg, tablet
        self.get_laptop = get_laptop     # extension reader; wl-paste when it can't answer
        self.set_text, self.set_image = set_text, set_image
        self.log, self.notify = log, notify
        self.adb = shutil.which("adb")
        self.last_desc = None
        self.last_text = None      # last text seen on either side (echo guard)
        self.last_image = None     # sha1 of the last image seen on either side
        self.skip_desc = False     # next tablet clip change is our own push
        self.helper_serial = None  # tablet that has the current helper dex
        self.push_lock = threading.Lock()
        self.seen_shots = None
        self.capturing = False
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
        if first or self.skip_desc:   # startup, or the clip we just pushed
            self.skip_desc = False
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
            kind, data = self._laptop_clip()
            if kind == "text":
                if data and data != self.last_text and len(data.encode()) <= MAX_PUSH:
                    self._text_to_tablet(data)
            elif kind:
                if len(data) <= MAX_IMAGE and hashlib.sha1(data).hexdigest() != self.last_image:
                    self._image_to_tablet(kind, data)
        except (subprocess.SubprocessError, OSError) as ex:
            self.log("태블릿 클립보드 쓰기 오류:", ex)
        finally:
            self.push_lock.release()

    def _laptop_clip(self):
        got = self.get_laptop() if self.get_laptop else None
        if got is None:
            return wl_paste()
        kind, data = got
        if kind and kind != "text":
            with open(data, "rb") as f:
                data = f.read()
            if kind not in IMAGE_TYPES:
                return None, None
        return (kind or None), data

    def _helper(self, args, data=b"", timeout=20):
        serial = self.tablet.serial
        if self.helper_serial != serial:
            self.tablet.push(HELPER, HELPER_ON_TABLET)
            self.helper_serial = serial
        self.skip_desc = True               # the tablet poll will see it: don't copy it back
        out = self.tablet.shell_input(
            f"CLASSPATH={HELPER_ON_TABLET} app_process / ClipSet '' {args}", data, timeout=timeout)
        if not out.startswith("ok"):
            self.skip_desc = False
            self.helper_serial = None
            self.log("태블릿 클립보드 쓰기 실패:", out.strip()[-200:])
        return out.startswith("ok")

    def _text_to_tablet(self, text):
        self.last_text = text
        if self._helper("", text.encode()):
            self.log(f"노트북 클립보드 → 태블릿 ({len(text)}자)")

    def _image_to_tablet(self, mime, data):
        self.last_image = hashlib.sha1(data).hexdigest()
        name = f"laptop-{time.strftime('%Y%m%d-%H%M%S')}.{IMAGE_TYPES[mime]}"
        self._sh(f"content insert --uri {MEDIA} --bind _display_name:s:{name} "
                 f"--bind mime_type:s:{mime} --bind relative_path:s:Pictures/Laptop/", timeout=20)
        row = self._sh(f"content query --uri {MEDIA} --projection _id "
                       f"--where \"_display_name='{name}'\"", timeout=20)
        m = re.search(r"_id=(\d+)", row)
        if not m:
            self.log("태블릿에 이미지 저장 실패:", row.strip()[-200:])
            return
        uri = f"{MEDIA}/{m.group(1)}"
        self.tablet.shell_input(f"content write --uri {uri}", data, timeout=120)
        if self._helper(f"{uri} {mime}"):
            # keep only this one in Pictures/Laptop
            self._sh(f"content delete --uri {MEDIA} --where \"relative_path='Pictures/Laptop/' "
                     f"AND _display_name LIKE 'laptop-%' AND _id!={m.group(1)}\"", timeout=20)
            self.log(f"노트북 이미지 → 태블릿 클립보드 ({max(1, len(data) // 1024)} KB)")

    # ---- screenshots
    def capture_screen(self):
        """PrtSc while controlling the tablet: whole tablet screen -> laptop clipboard
        (and the screenshot folder). Runs off the input thread; one at a time."""
        if self.capturing or not self.tablet.adb_ok:
            return
        self.capturing = True
        threading.Thread(target=self._capture_screen, daemon=True).start()

    def _capture_screen(self):
        try:
            data = self.tablet.capture()
            if not data:
                self.log("PrtSc: 태블릿 화면 캡처 실패")
                self.notify("태블릿 화면을 캡처하지 못했어요")
                return
            dest_dir = os.path.expanduser(self.cfg.get("screenshot_dir", "~/Pictures/Galaxy Tab"))
            os.makedirs(dest_dir, exist_ok=True)
            local = os.path.join(dest_dir, time.strftime("tablet-%Y%m%d-%H%M%S.png"))
            with open(local, "wb") as f:
                f.write(data)
            self.last_image = hashlib.sha1(data).hexdigest()   # don't push it back to the tablet
            self.set_image(local)
            self.log(f"PrtSc: 태블릿 화면 → 노트북 ({max(1, len(data) // 1024)} KB): {local}")
            self.notify("태블릿 화면을 클립보드에 복사함")
        except (subprocess.SubprocessError, OSError) as ex:
            self.log("PrtSc 캡처 오류:", ex)
        finally:
            self.capturing = False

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
        with open(png, "rb") as f:
            self.last_image = hashlib.sha1(f.read()).hexdigest()   # don't send it back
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


def wl_paste():
    """Laptop clipboard: ("text", str), (image mime, bytes) or (None, None).
    Text wins when both are offered (e.g. a copied cell with a picture rendering)."""
    if not shutil.which("wl-paste"):
        return None, None
    types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, timeout=10).stdout.decode().split()
    if any(t.startswith("text/plain") or t in ("UTF8_STRING", "STRING", "TEXT") for t in types):
        r = subprocess.run(["wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8"],
                           capture_output=True, timeout=3)
        if r.returncode != 0:
            r = subprocess.run(["wl-paste", "--no-newline", "--type", "text"], capture_output=True, timeout=3)
        return ("text", r.stdout.decode(errors="replace")) if r.returncode == 0 else (None, None)
    for mime in IMAGE_TYPES:
        if mime in types:
            r = subprocess.run(["wl-paste", "--type", mime], capture_output=True, timeout=10)
            return (mime, r.stdout) if r.returncode == 0 and r.stdout else (None, None)
    return None, None


def wl_copy_text(text):
    if shutil.which("wl-copy"):
        subprocess.run(["wl-copy"], input=text.encode(), timeout=5)


def wl_copy_image(path):
    if shutil.which("wl-copy"):
        mime = "image/png" if path.lower().endswith(".png") else "image/jpeg"
        with open(path, "rb") as f:
            subprocess.run(["wl-copy", "--type", mime], stdin=f, timeout=10)
