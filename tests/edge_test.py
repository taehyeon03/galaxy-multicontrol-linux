#!/usr/bin/env python3
"""End-to-end check of the edge entry: asks the running daemon to put the tablet
cursor on the entry edge (as when crossing from the laptop) and reads the real
tablet cursor position over adb.

    python3 tests/edge_test.py usb      # over the USB cable
    python3 tests/edge_test.py ble      # over Bluetooth LE

Needs: running daemon, adb access to the tablet (USB or wireless debugging).
"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import config  # noqa: E402
import core    # noqa: E402

TOL_EDGE = 3     # px from the entry edge
TOL_ALONG = 12   # px along the edge


def main():
    transport = sys.argv[1] if len(sys.argv) > 1 else "usb"
    st = config.ipc("status", timeout=2)
    if not st:
        sys.exit("daemon not running")
    tab = core.TabletInfo()
    tab.transport = transport
    if transport == "ble":
        import dbus
        bus = dbus.SystemBus()
        tab.bt_addr = str(dbus.Interface(bus.get_object("org.bluez", "/org/bluez/hci0"),
                                         "org.freedesktop.DBus.Properties").Get("org.bluez.Adapter1", "Address"))
    if not tab._pick_serial():
        sys.exit("no adb device")
    cfg = st["config"]
    lh = st["laptop"]["px"][1] if cfg["side"] in ("left", "right") else st["laptop"]["px"][0]
    fails = 0
    for frac in (0.1, 0.5, 0.9):
        along = frac * (lh - 1)
        r = config.ipc("probe", timeout=5, transport=transport, along=along)
        exp = r and r.get("expected")
        if not exp:
            sys.exit(f"probe failed: {r}")
        time.sleep(0.6 if transport == "ble" else 0.3)
        pos, size = tab._query()
        if pos is None:
            print(f"along {along:6.0f}: cursor position not readable (size={size})")
            fails += 1
            continue
        dx, dy = pos[0] - exp[0], pos[1] - exp[1]
        edge_err, along_err = (abs(dx), abs(dy)) if cfg["side"] in ("left", "right") else (abs(dy), abs(dx))
        ok = edge_err <= TOL_EDGE and along_err <= TOL_ALONG
        fails += not ok
        print(f"along {along:6.0f}: expected ({exp[0]:7.1f},{exp[1]:7.1f}) got ({pos[0]:7.1f},{pos[1]:7.1f})"
              f"  {'OK' if ok else 'FAIL'}")
    print("PASS" if not fails else f"{fails} FAIL")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
