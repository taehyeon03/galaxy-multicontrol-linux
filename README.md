# Galaxy Multi Control (Ubuntu ↔ Galaxy Tab)

Use an Ubuntu laptop's touchpad, mouse and keyboard on a Galaxy Tab (any Android,
iPad or PC also works over Bluetooth). Push the cursor past the screen edge where
the tablet sits and control moves to the tablet; push back to return.
Works like Samsung Multi Control, without any app on the tablet.

Not affiliated with or endorsed by Samsung. "Galaxy" names the target device only.

Also shares the clipboard (needs USB debugging or wireless debugging): text copied
on the tablet is pasteable on the laptop, text or an image copied on the laptop is
put in the tablet clipboard when the pointer moves to the tablet, and tablet
screenshots go to the laptop clipboard and `~/Pictures/Galaxy Tab`. While you are
driving the tablet, **PrtSc** grabs the whole tablet screen to the laptop clipboard
(and the same folder) instead of going to the tablet. Laptop → tablet
runs a small helper (`android/gmc-clip.dex`, source `android/ClipSet.java`) with
`app_process` over adb; nothing is installed on the tablet. A laptop image is saved
on the tablet as `Pictures/Laptop/laptop-*.png` (only the latest is kept) so apps
can paste it.

| Connection | Tablet side | How |
|---|---|---|
| USB cable (preferred) | nothing | Android Open Accessory v2: laptop registers a USB HID mouse/keyboard on the tablet |
| Wireless | pair once in Bluetooth settings | BLE HID over GATT: laptop advertises as a Bluetooth keyboard/mouse |

With USB debugging on, `adb` is used only to read the tablet cursor position and
screen size (exact return edge). Without it the position is estimated.

## Extended display mode

Settings app → 사용 방식 → 모드: **확장 화면** turns the tablet into a second monitor
of the laptop instead (USB debugging needed once; then a cable or Wi-Fi):

- GNOME gets a virtual monitor (Mutter ScreenCast/RemoteDesktop D-Bus API) at the
  tablet's own 2560x1600 with 200 % scale (sharp, text the size of the laptop's),
  placed on the side set in the arrangement; the pointer moves onto it like any monitor.
- `display.py` encodes it to H.264 with GStreamer (VA-API High profile, quality-based
  bitrate, colour conversion on the GPU; openh264 as fallback) and serves it on
  `localhost:48765`; `adb reverse` maps that port on the tablet.
- **Hands-free start**: turning the mode on wakes the tablet, opens the page in its
  default browser (the same tab is reused every time) and taps it into full screen over
  adb (a page may only go full screen after a real tap). The tap is sent only when the
  browser is in front, the tablet is awake and unlocked, and the page has not been full
  screen yet: leave full screen yourself and it stays that way. Turning the mode off
  closes full screen and goes back to the tablet's home screen.
- **Turning it off**: the 끄기 / 켜기 button in the settings app's 확장 화면 row, or
  GNOME's own orange "stop screen sharing" button in the top bar: either one switches
  the mode back to tablet control and it stays off (the stream is not restarted).
- The page decodes with WebCodecs in software: Android hardware decoders hold a
  frame back. `h264sps.py` also marks the stream as having no frame reordering
  (SPS VUI bitstream_restriction), so no decoder waits for later frames.
- Touch on the tablet is sent back as touch events, the S Pen as the pointer.
- **Wireless**: with the cable plugged once, adb over Wi-Fi is enabled; unplug it and
  the stream moves to Wi-Fi by itself (the page reconnects within a second), plug it
  back in and it returns to USB. After the tablet restarts, plug the cable once again.
  On a slow Wi-Fi pick the 1280x800 resolution in the settings app.
- Settings app → **확장 화면** group: state (USB / Wi-Fi, full screen, live delay),
  on/off, a "태블릿에서 열기" button, resolution, picture quality, tablet decoding
  (software: least delay; hardware: saves battery), automatic open, automatic full
  screen, and delay figures on the tablet. Changing a setting restarts the stream; the
  page on the tablet stays and reconnects.
- Delay figures (encode, transfer, decode) also go to `~/.cache/galaxy-multicontrol/daemon.log`.

## Install (Ubuntu 24.04, GNOME)

```bash
git clone <this repo> galaxy-multicontrol
cd galaxy-multicontrol
./install.sh
```

- Installs into `~/.local/share/galaxy-multicontrol`, adds an app launcher, auto-start,
  and the GNOME Shell extension. Needs `sudo` only for missing apt packages
  (`python3-gi gir1.2-adw-1 python3-tk python3-venv adb`) or to add you to the `input` group.
- Log out and back in once so GNOME loads the extension.
- Remove with `./uninstall.sh`.

## Use

- Open **Galaxy Multi Control** from the app grid.
- **Arrangement**: drag the tablet to where it physically sits (right/left/top/bottom,
  offset along the edge). The orange edge is where the cursor crosses.
- **USB**: plug the cable in. Done.
- **Wireless**: press **태블릿 추가**, then on the tablet open Settings → Connections →
  Bluetooth and tap `<hostname>` within 2 minutes. New pairings are accepted only
  during that window.
  Then tap the gear next to it and turn off **Calls** and **Audio**, leaving only
  **Input device**: otherwise tapping it to reconnect starts with an audio link over
  classic Bluetooth, which the laptop refuses, and the input link times out.
- While the cable is plugged in, adb over Wi-Fi is enabled too, so clipboard sharing
  keeps working wirelessly (until the tablet reboots).
- **Ctrl+Alt+M** switches control to the tablet and back at any time. Change it in the
  settings app (일반 → 바로 전환 단축키 → 바꾸기): press the new keys with Ctrl, Alt or
  Super (F1–F12 may go alone). Left and right modifiers both count; extra modifiers
  don't match (Ctrl+Shift+M is not Ctrl+Alt+M).
- Top-bar icon shows where control is (purple = tablet). Crossing shows an animation
  and the laptop cursor is hidden while the tablet has control.

## Files

| File | Role |
|---|---|
| `core.py` | background daemon: input capture (evdev), edge logic, switching, IPC |
| `aoa.py` | USB transport (AOA v2 HID) |
| `ble_hid.py` | Bluetooth transport (BLE HID over GATT via BlueZ D-Bus) |
| `display.py`, `web/` | extended display: virtual monitor → H.264 → tablet browser page, touch/pen back |
| `h264sps.py` | SPS fix-up (no reordering) so the tablet decoder shows each frame at once |
| `clip.py` | clipboard text both ways, laptop images → tablet, tablet screenshots → laptop (adb) |
| `android/` | `ClipSet.java` sets the tablet clipboard; `build.sh` rebuilds the checked-in `gmc-clip.dex` |
| `keymap.py` | Linux key codes → HID usages |
| `app.py` | settings app (GTK4 + libadwaita); `app.py --daemon` runs the daemon |
| `config.py` | settings file `~/.config/galaxy-multicontrol/config.json`, IPC socket |
| `shell-extension/` | GNOME Shell extension: pressure-barrier edge, animations, cursor warp, top-bar indicator |

Logs: `~/.cache/galaxy-multicontrol/daemon.log`.

## Notes

- Requires GNOME on Wayland or X11. Without the extension, an XWayland edge strip is
  used as a fallback (less reliable).
- The tablet's pointer acceleration curve in `core.py` (`ACCEL`) was measured on a
  Galaxy Tab S8; adjust for other devices if the return edge feels off on wireless.
