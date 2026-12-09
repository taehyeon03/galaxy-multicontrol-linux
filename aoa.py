"""Android Open Accessory (AOA v2) HID: the laptop registers virtual USB HID
devices (mouse, keyboard, media keys) on the tablet over the USB cable.
Android treats them like a real plugged-in mouse/keyboard. No app needed."""
import struct
import usb.core

GET_PROTOCOL = 51
REGISTER_HID = 54
UNREGISTER_HID = 55
SET_HID_REPORT_DESC = 56
SEND_HID_EVENT = 57

SAMSUNG_VID = 0x04E8

MOUSE_ID, KEYBOARD_ID, CONSUMER_ID = 1, 2, 3

# Buttons(5) + pad, X/Y 16-bit relative, wheel 8-bit, horizontal pan 8-bit
MOUSE_DESC = bytes([
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x09, 0x01, 0xA1, 0x00,
    0x05, 0x09, 0x19, 0x01, 0x29, 0x05, 0x15, 0x00, 0x25, 0x01,
    0x95, 0x05, 0x75, 0x01, 0x81, 0x02, 0x95, 0x01, 0x75, 0x03, 0x81, 0x01,
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x16, 0x01, 0x80, 0x26, 0xFF, 0x7F,
    0x75, 0x10, 0x95, 0x02, 0x81, 0x06,
    0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06,
    0x05, 0x0C, 0x0A, 0x38, 0x02, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08,
    0x95, 0x01, 0x81, 0x06,
    0xC0, 0xC0,
])

# Standard boot keyboard: modifiers, reserved, 6 keys
KEYBOARD_DESC = bytes([
    0x05, 0x01, 0x09, 0x06, 0xA1, 0x01,
    0x05, 0x07, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0x00, 0x25, 0x01,
    0x75, 0x01, 0x95, 0x08, 0x81, 0x02,
    0x95, 0x01, 0x75, 0x08, 0x81, 0x01,
    0x95, 0x06, 0x75, 0x08, 0x15, 0x00, 0x26, 0xFF, 0x00,
    0x05, 0x07, 0x19, 0x00, 0x2A, 0xFF, 0x00, 0x81, 0x00,
    0xC0,
])

# Consumer control (volume, brightness, media): one 16-bit usage
CONSUMER_DESC = bytes([
    0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01,
    0x15, 0x00, 0x26, 0xFF, 0x03, 0x19, 0x00, 0x2A, 0xFF, 0x03,
    0x75, 0x10, 0x95, 0x01, 0x81, 0x00,
    0xC0,
])


class AoaError(RuntimeError):
    pass


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


class AoaHid:
    def __init__(self, vid=SAMSUNG_VID):
        self.vid = vid
        self.dev = None
        self.buttons = 0

    def _ctrl(self, req, value, index, data=None):
        self.dev.ctrl_transfer(0x40, req, value, index, data, timeout=1000)

    def open(self):
        dev = usb.core.find(idVendor=self.vid)
        if dev is None:
            raise AoaError("태블릿을 USB로 찾지 못함 (Samsung 04e8)")
        proto = dev.ctrl_transfer(0xC0, GET_PROTOCOL, 0, 0, 2, timeout=1000)
        version = proto[0] | (proto[1] << 8)
        if version < 2:
            raise AoaError(f"AOA v2 미지원 (protocol={version})")
        self.dev = dev
        for hid_id, desc in ((MOUSE_ID, MOUSE_DESC), (KEYBOARD_ID, KEYBOARD_DESC),
                             (CONSUMER_ID, CONSUMER_DESC)):
            try:
                self._ctrl(UNREGISTER_HID, hid_id, 0)
            except usb.core.USBError:
                pass
            self._ctrl(REGISTER_HID, hid_id, len(desc))
            self._ctrl(SET_HID_REPORT_DESC, hid_id, 0, desc)

    def close(self):
        if self.dev is None:
            return
        for hid_id in (MOUSE_ID, KEYBOARD_ID, CONSUMER_ID):
            try:
                self._ctrl(UNREGISTER_HID, hid_id, 0)
            except usb.core.USBError:
                pass
        self.dev = None

    def _send(self, hid_id, report):
        self._ctrl(SEND_HID_EVENT, hid_id, 0, report)

    # --- mouse ---
    def mouse(self, dx=0, dy=0, wheel=0, pan=0, buttons=None):
        if buttons is not None:
            self.buttons = buttons
        while True:
            sx = _clamp(dx, -32767, 32767)
            sy = _clamp(dy, -32767, 32767)
            self._send(MOUSE_ID, struct.pack(
                "<BhhbB", self.buttons, sx, sy, _clamp(wheel, -127, 127),
                _clamp(pan, -127, 127) & 0xFF))
            dx, dy, wheel, pan = dx - sx, dy - sy, 0, 0
            if dx == 0 and dy == 0:
                break

    def button(self, mask, down):
        b = (self.buttons | mask) if down else (self.buttons & ~mask)
        if b != self.buttons:
            self.mouse(buttons=b)

    # --- keyboard ---
    def keyboard(self, modifiers, keys):
        keys = list(keys)[:6]
        self._send(KEYBOARD_ID, bytes([modifiers, 0] + keys + [0] * (6 - len(keys))))

    def consumer(self, usage):
        self._send(CONSUMER_ID, struct.pack("<H", usage))

    def release_all(self):
        try:
            self.mouse(buttons=0)
            self.keyboard(0, [])
            self.consumer(0)
        except usb.core.USBError:
            pass
