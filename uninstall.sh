#!/usr/bin/env bash
set -u
DEST="$HOME/.local/share/galaxy-multicontrol"
"$DEST/venv/bin/python" -c "import sys; sys.path.insert(0,'$DEST'); import config; config.ipc('quit')" 2>/dev/null
gnome-extensions disable galaxy-multicontrol@local 2>/dev/null
rm -rf "$HOME/.local/share/gnome-shell/extensions/galaxy-multicontrol@local" "$DEST" "$HOME/.local/bin/galaxy-multicontrol" \
  "$HOME/.local/share/applications/io.github.galaxy_multicontrol.desktop" \
  "$HOME/.local/share/icons/hicolor/scalable/apps/io.github.galaxy_multicontrol.svg" \
  "$HOME/.config/autostart/galaxy-multicontrol.desktop"
echo "삭제 완료 (설정 파일 ~/.config/galaxy-multicontrol 은 남겨둠)"
