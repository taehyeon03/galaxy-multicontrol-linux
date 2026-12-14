#!/usr/bin/env bash
# Galaxy Multi Control installer (current user only, no root needed)
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.local/share/galaxy-multicontrol"
BIN="$HOME/.local/bin"
APPS="$HOME/.local/share/applications"
ICONS="$HOME/.local/share/icons/hicolor/scalable/apps"
ID=io.github.galaxy_multicontrol

echo "== 필요 패키지 확인"
missing=()
/usr/bin/python3 -c "import gi; gi.require_version('Gtk','4.0'); gi.require_version('Adw','1')" 2>/dev/null \
  || missing+=(python3-gi gir1.2-gtk-4.0 gir1.2-adw-1)
/usr/bin/python3 -c "import tkinter" 2>/dev/null || missing+=(python3-tk)
/usr/bin/python3 -c "import venv, ensurepip" 2>/dev/null || missing+=(python3-venv)
command -v adb >/dev/null || missing+=(adb)
command -v wl-paste >/dev/null || missing+=(wl-clipboard)
# extended display: GStreamer + PipeWire source + an H.264 encoder (VA-API or openh264)
/usr/bin/python3 -c "import gi; gi.require_version('Gst', '1.0'); gi.require_version('GstVideo', '1.0')" 2>/dev/null \
  || missing+=(gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0)
gst-inspect-1.0 pipewiresrc >/dev/null 2>&1 || missing+=(gstreamer1.0-pipewire)
gst-inspect-1.0 h264parse >/dev/null 2>&1 || missing+=(gstreamer1.0-plugins-bad)
gst-inspect-1.0 vaapih264enc >/dev/null 2>&1 || gst-inspect-1.0 openh264enc >/dev/null 2>&1 \
  || missing+=(gstreamer1.0-vaapi)
if [ ${#missing[@]} -gt 0 ]; then
  echo "설치 필요: ${missing[*]}"
  sudo apt-get install -y "${missing[@]}"
fi

if ! id -nG | grep -qw input; then
  echo "== 키보드/터치패드를 읽으려면 input 그룹이 필요해서 추가함 (다시 로그인해야 적용)"
  sudo usermod -aG input "$USER"
fi

echo "== 파일 복사: $DEST"
mkdir -p "$DEST" "$BIN" "$APPS" "$ICONS"
cp "$SRC"/{aoa.py,ble_hid.py,clip.py,app.py,config.py,core.py,display.py,h264sps.py,keymap.py} "$DEST"/
mkdir -p "$DEST/web" && cp "$SRC"/web/{index.html,app.js} "$DEST/web/"
mkdir -p "$DEST/android" && cp "$SRC/android/gmc-clip.dex" "$DEST/android/"
cp "$SRC/data/$ID.svg" "$ICONS/$ID.svg"

echo "== 파이썬 환경"
[ -x "$DEST/venv/bin/python" ] || /usr/bin/python3 -m venv --system-site-packages "$DEST/venv"
"$DEST/venv/bin/pip" install -q --upgrade evdev pyusb

cat > "$BIN/galaxy-multicontrol" <<SH
#!/bin/sh
exec "$DEST/venv/bin/python" "$DEST/app.py" "\$@"
SH
chmod +x "$BIN/galaxy-multicontrol"

cat > "$APPS/$ID.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=Galaxy Multi Control
Name[ko]=갤럭시 멀티 컨트롤
Comment=Use the laptop touchpad and keyboard on a Galaxy Tab
Comment[ko]=노트북 터치패드와 키보드로 갤럭시 탭 조작
Exec=$BIN/galaxy-multicontrol
Icon=$ID
Categories=Utility;Settings;
StartupWMClass=$ID
Keywords=tablet;mouse;keyboard;multi;control;
DESK
update-desktop-database "$APPS" 2>/dev/null || true
gtk-update-icon-cache -q "$HOME/.local/share/icons/hicolor" 2>/dev/null || true

echo "== GNOME 확장 (가장자리 감지, 제어권 애니메이션, 상단바 표시)"
EXT_UUID=galaxy-multicontrol@local
EXT_DIR="$HOME/.local/share/gnome-shell/extensions/$EXT_UUID"
mkdir -p "$EXT_DIR"
cp "$SRC"/shell-extension/{metadata.json,extension.js,stylesheet.css} "$EXT_DIR"/
if ! gnome-extensions enable "$EXT_UUID" 2>/dev/null; then
  cur=$(gsettings get org.gnome.shell enabled-extensions)
  if ! grep -q "$EXT_UUID" <<<"$cur"; then
    if [ "$cur" = "@as []" ]; then new="['$EXT_UUID']"; else new="${cur%]*}, '$EXT_UUID']"; fi
    gsettings set org.gnome.shell enabled-extensions "$new"
  fi
  NEED_RELOGIN=1
fi

echo "== 로그인 시 자동 실행"
mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/galaxy-multicontrol.desktop" <<AUTO
[Desktop Entry]
Type=Application
Name=Galaxy Multi Control
Exec=$BIN/galaxy-multicontrol --daemon
Icon=$ID
NoDisplay=true
X-GNOME-Autostart-enabled=true
AUTO

# restart a running daemon so it picks up the new code
"$DEST/venv/bin/python" -c "import sys; sys.path.insert(0,'$DEST'); import config; config.ipc('quit')" || true
# wait for the old daemon to exit: a late "offline" from it would disable the new one's edge
for _ in $(seq 20); do pgrep -f "galaxy-multicontrol/app.py --daemon" >/dev/null || break; sleep 0.5; done
pkill -f "galaxy-multicontrol/app.py --daemon" 2>/dev/null || true
mkdir -p "$HOME/.cache/galaxy-multicontrol"
setsid "$BIN/galaxy-multicontrol" --daemon >>"$HOME/.cache/galaxy-multicontrol/daemon.log" 2>&1 < /dev/null &
echo "완료. 앱 목록에서 'Galaxy Multi Control'을 실행하세요."
if [ "${NEED_RELOGIN:-0}" = 1 ]; then
  echo "※ GNOME 확장은 로그아웃 후 다시 로그인하면 켜집니다 (한 번만)."
fi
