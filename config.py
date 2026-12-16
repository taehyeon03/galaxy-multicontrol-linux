"""Shared settings file and IPC helpers for the daemon and the settings app."""
import json
import os
import socket

APP_ID = "io.github.galaxy_multicontrol"
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
                          "galaxy-multicontrol")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
RUNTIME = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
SOCKET_PATH = os.path.join(RUNTIME, "galaxy-multicontrol.sock")
LOCK_PATH = os.path.join(RUNTIME, "galaxy-multicontrol.lock")

DEFAULTS = {
    "side": "right",          # 노트북 기준 태블릿 위치: right / left / top / bottom
    "offset_mm": 0.0,         # 맞닿은 변을 따라 태블릿이 밀린 거리 (mm)
    "touchpad_speed": 0.30,   # 터치패드 단위 -> HID 카운트
    "mouse_speed": 0.6,       # 외장 마우스 카운트 -> HID 카운트
    "scroll_units": 40,       # 두 손가락 이동량 per 휠 한 칸 (작을수록 빠름)
    "natural_scroll": True,
    "tap_to_click": True,
    "push_threshold": 25,
    "gain": 2.04,             # 태블릿 커서 px / HID count (측정값)
    "wireless": True,
    "adb_wifi": True,         # 케이블 연결 때 무선 adb도 켜서 무선에서도 클립보드/정확한 위치
    "clipboard_sync": True,   # 클립보드 양방향 공유 (adb 필요)
    "screenshot_sync": True,  # 태블릿 스크린샷 -> 노트북 클립보드 + 사진 폴더
    "screenshot_dir": "~/Pictures/Galaxy Tab",
    "prtsc_capture": True,    # 태블릿 조작 중 PrtSc -> 태블릿 전체 화면을 노트북 클립보드로
    "mode": "control",        # control: 노트북 입력으로 태블릿 조작 / display: 태블릿을 노트북 확장 화면으로
    "display_size": "2560x1600",  # 확장 화면 해상도 (태블릿 원래 해상도)
    "display_scale": 2,       # 확장 화면 GNOME 배율: 2 = 노트북과 비슷한 글자 크기로 선명하게
    "display_kbps": 20000,    # 확장 화면 최대 비트레이트 (kbps)
    "display_quality": 20,    # 화질 (VA-API qvbr quality-factor, 낮을수록 선명, 1..51)
    "display_decoder": "software",  # 태블릿 디코딩: software (지연 적음) / hardware
    "display_auto_open": True,      # 확장 화면을 켜면 태블릿 브라우저에서 자동으로 열기
    "display_auto_fullscreen": True,  # 페이지가 뜨면 adb로 한 번 눌러 전체 화면으로
    "display_stats": False,         # 태블릿 화면에 지연 표시
    "hotkey": "ctrl+alt+m",   # 노트북↔태블릿 바로 전환 단축키 (수식키 + evdev 키 이름, KEY_ 빼고)
    "display_port": 48765,    # 확장 화면 웹 서버 포트 (adb reverse로 태블릿 localhost에 연결)
}


def hotkey_label(text):
    """"ctrl+alt+m" -> "Ctrl+Alt+M"."""
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "super": "Super"}
    parts = str(text).lower().split("+")
    key = parts[-1]
    key = key.upper() if len(key) == 1 or (key[:1] == "f" and key[1:].isdigit()) else key.capitalize()
    return "+".join([names.get(p, p) for p in parts[:-1]] + [key])


def load():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)


def ipc(cmd, timeout=1.0, **args):
    """Send one command to the running daemon. Returns dict or None if not running."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(SOCKET_PATH)
        s.sendall((json.dumps({"cmd": cmd, **args}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        return json.loads(data)
    except (OSError, ValueError):
        return None
