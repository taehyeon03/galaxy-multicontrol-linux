#!/usr/bin/env python3
"""Connects to display.py's WebSocket like the tablet page and reports what arrives."""
import base64, os, socket, struct, sys, time
port = int(sys.argv[1]) if len(sys.argv) > 1 else 48765
s = socket.create_connection(("127.0.0.1", port), timeout=10)
key = base64.b64encode(os.urandom(16)).decode()
s.sendall(f"GET /ws HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
          f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
buf = b""
while b"\r\n\r\n" not in buf:
    buf += s.recv(4096)
buf = buf.split(b"\r\n\r\n", 1)[1]
def need(n):
    global buf
    while len(buf) < n:
        d = s.recv(1 << 16)
        if not d: raise EOFError
        buf += d
    out, buf = buf[:n], buf[n:]
    return out
t0 = time.time(); frames = keys = size = 0
while time.time() - t0 < float(os.environ.get("SECS", "3")):
    b0, b1 = need(2)
    n = b1 & 0x7F
    if n == 126: n = struct.unpack(">H", need(2))[0]
    elif n == 127: n = struct.unpack(">Q", need(8))[0]
    p = need(n)
    if b0 & 0x0F == 1:
        print("text:", p.decode())
    elif p[0] == 1:
        frames += 1; size += len(p); keys += p[1]
        if p[1] and keys == 1:
            i = p.find(b"\x00\x00\x01\x67")
            print("first key frame, SPS profile/level:", p[i+4:i+7].hex() if i >= 0 else "none")
print(f"{frames} frames ({keys} key), {size/1024/(time.time()-t0):.0f} KB/s")
