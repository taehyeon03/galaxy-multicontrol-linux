#!/usr/bin/env python3
"""Pushes a virtual mouse into the right screen edge and checks control moves to the
tablet and back (run from the repo root, daemon running, tablet connected)."""
import time, evdev, sys
sys.path.insert(0, ".")
import config
from evdev import UInput, ecodes as e
ui = UInput({e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT], e.EV_REL: [e.REL_X, e.REL_Y]}, name="gmc-test-mouse")
time.sleep(1.0)
def mv(dx, dy):
    ui.write(e.EV_REL, e.REL_X, dx); ui.write(e.EV_REL, e.REL_Y, dy); ui.syn()
for _ in range(60): mv(-40, 0); time.sleep(0.005)   # go left
for _ in range(30): mv(0, -40 if _ < 15 else 20); time.sleep(0.005)
for _ in range(120): mv(40, 0); time.sleep(0.01)    # push right edge
time.sleep(0.8)
print("status", {k: v for k, v in config.ipc("status").items() if k in ("active", "transport")})
config.ipc("home"); time.sleep(0.6)
print("after home", config.ipc("status")["active"])
ui.close()
