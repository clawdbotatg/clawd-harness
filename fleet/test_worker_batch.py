#!/usr/bin/env python3
"""test_worker_batch.py — the 2026-12 worker batch (docs/AUDIT-2026-12-21.md §2).

  1. fleet_ws.client_connect gives up when the far end accepts and then says
     nothing (a dead uplink), and hands back a blocking socket when it works;
  2. worker.maybe_notify: a second "needs you" inside the throttle rings late
     instead of never — unless the session stopped waiting first;
  3. worker._link_for reports "no local harness" sealed (reply_enc) to a
     viewer and plain to the PM, and not while holding links_lock;
  5. webpush.send returns None for a subscription with a bad endpoint;
  7. fleet_ws.ws_read_message keeps a fragmented message when a ping or pong
     lands between its fragments.

Local sockets on free ports only. Run: python3 fleet/test_worker_batch.py
"""
import io
import os
import socket
import struct
import sys
import threading
import time
import types

os.environ.setdefault("FLEET_SELF_RESTART", "0")
os.environ.setdefault("FLEET_HARNESS_KICK", "0")

import fleet_ws  # noqa: E402
import webpush  # noqa: E402
import worker as workermod  # noqa: E402

FAILED = []


def check(label, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + label
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(label)


# ── 1. client_connect timeout ────────────────────────────────────────────────
def listener(handler):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    held = []

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            held.append(c)
            handler(c)
    threading.Thread(target=loop, daemon=True).start()
    return srv, srv.getsockname()[1], held


print("client_connect:")
srv, port, held = listener(lambda c: None)          # accepts, never answers
t0 = time.time()
err = None
try:
    fleet_ws.client_connect(f"ws://127.0.0.1:{port}/ws", timeout=0.5)
except Exception as e:
    err = e
took = time.time() - t0
check("a silent peer raises instead of hanging", err is not None, "no exception")
check("it is a timeout", isinstance(err, (socket.timeout, TimeoutError)), repr(err))
check("inside the bound", took < 5.0, f"{took:.1f}s")
srv.close()
for c in held:
    c.close()


def answer_101(c):
    buf = b""
    while b"\r\n\r\n" not in buf:
        d = c.recv(4096)
        if not d:
            return
        buf += d
    c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
              b"Connection: Upgrade\r\n\r\n")
    c.sendall(bytes([0x81, 2]) + b"hi")


srv, port, held = listener(answer_101)
sock, rfile, wfile = fleet_ws.client_connect(f"ws://127.0.0.1:{port}/ws", timeout=5)
check("a good handshake hands back a blocking socket", sock.gettimeout() is None,
      sock.gettimeout())
check("and the stream reads", fleet_ws.ws_read_message(rfile) == (0x1, b"hi"))
sock.close()
srv.close()


def refuse(c):
    c.recv(4096)
    c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")


srv, port, held = listener(refuse)
err = None
try:
    fleet_ws.client_connect(f"ws://127.0.0.1:{port}/ws", timeout=5)
except Exception as e:
    err = e
check("a non-101 still raises ConnectionError", isinstance(err, ConnectionError), repr(err))
srv.close()


# ── 7. control frame between fragments ───────────────────────────────────────
def fr(opcode, data, fin=True):
    return bytes([(0x80 if fin else 0) | opcode, len(data)]) + data


def reader(*frames):
    return io.BufferedReader(io.BytesIO(b"".join(frames)))


print("ws_read_message:")
r = reader(fr(0x1, b"hel", fin=False), fr(0x9, b"p"), fr(0x0, b"lo"), fr(0x1, b"next"))
check("the ping comes out first", fleet_ws.ws_read_message(r) == ("ping", b"p"))
check("then the whole message", fleet_ws.ws_read_message(r) == (0x1, b"hello"))
check("then the next message, clean", fleet_ws.ws_read_message(r) == (0x1, b"next"))
check("then EOF", fleet_ws.ws_read_message(r) is None)

r = reader(fr(0x2, b"ab", fin=False), fr(0xA, b""), fr(0x0, b"cd", fin=False),
           fr(0x9, b"x"), fr(0x0, b"ef"))
got = [fleet_ws.ws_read_message(r) for _ in range(3)]
check("pong + ping inside a 3-part binary message",
      got == [("pong", b""), ("ping", b"x"), (0x2, b"abcdef")], got)

r = reader(fr(0x9, b"a"), fr(0x1, b"whole"), fr(0x1, b"a", fin=False), fr(0x0, b"b"))
got = [fleet_ws.ws_read_message(r) for _ in range(3)]
check("unchanged: ping between messages, plain message, plain fragments",
      got == [("ping", b"a"), (0x1, b"whole"), (0x1, b"ab")], got)


class Slotted:
    """A reader that can't hold the parked fragments."""
    __slots__ = ("b",)

    def __init__(self, data):
        self.b = io.BytesIO(data)

    def read(self, n):
        return self.b.read(n)


r = Slotted(fr(0x1, b"hel", fin=False) + fr(0x9, b"p") + fr(0x0, b"lo"))
check("a reader with no attributes still gets the message",
      fleet_ws.ws_read_message(r) == (0x1, b"hello"))

big = b"x" * 200
r = reader(bytes([0x01, 126]) + struct.pack(">H", 200) + big, fr(0x9, b""),
           bytes([0x80, 126]) + struct.pack(">H", 200) + big)
fleet_ws.ws_read_message(r)
check("the size cap still counts the parked fragments",
      fleet_ws.ws_read_message(r, max_len=300) is None)


# ── 2. maybe_notify: late, not dropped ───────────────────────────────────────
print("maybe_notify:")
workermod.NOTIFY_THROTTLE = 0.4


def make():
    w = types.SimpleNamespace(machine="clawd-head", _notify={}, sent=[],
                              push_subs=[{"endpoint": "https://push/x"}],
                              vapid=types.SimpleNamespace(can_send=True))
    w.maybe_notify = workermod.Worker.maybe_notify.__get__(w)
    w._notify_late = workermod.Worker._notify_late.__get__(w)
    w._push_payload = lambda cid: cid.encode()
    w._send_push_all = lambda payload=None: w.sent.append(payload)
    return w


def until(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


def hook(w, waiting, cid="c1"):
    w.maybe_notify({"type": "hook", "cid": cid, "waiting": waiting})


w = make()
hook(w, True)
check("the first block rings", until(lambda: len(w.sent) == 1), len(w.sent))
hook(w, False)
hook(w, True)                       # blocked again inside the throttle
hook(w, True)
check("the second is held back, not sent at once", len(w.sent) == 1, len(w.sent))
check("and rings when the throttle ends", until(lambda: len(w.sent) == 2), len(w.sent))
time.sleep(0.6)
check("once only", len(w.sent) == 2, len(w.sent))

w = make()
hook(w, True)
until(lambda: len(w.sent) == 1)
hook(w, False); hook(w, True); hook(w, False)   # answered before the throttle ends
time.sleep(0.8)
check("answered in the meantime → no late ring", len(w.sent) == 1, len(w.sent))
hook(w, True)
check("a later block rings at once again", until(lambda: len(w.sent) == 2), len(w.sent))

w = make()
hook(w, True, "a"); hook(w, True, "b")
check("two sessions ring side by side", until(lambda: sorted(w.sent) == [b"a", b"b"]), w.sent)


# ── 3. _link_for: the error goes out the way the page reads it ───────────────
print("_link_for:")


class DeadLink:
    dead = False

    def __init__(self, worker, mobile_id):
        pass

    def connect(self):
        raise ConnectionRefusedError("refused")


real_link = workermod.HarnessLink
workermod.HarnessLink = DeadLink
try:
    w = types.SimpleNamespace(links={}, links_lock=threading.Lock(), plain=[], enc=[])
    w._link_for = workermod.Worker._link_for.__get__(w)
    w.reply = lambda to, msg: w.plain.append((to, msg))

    def reply_enc(to, frame):
        w.enc.append((to, frame, w.links_lock.locked()))
    w.reply_enc = reply_enc
    check("a viewer gets None", w._link_for("m1") is None)
    check("sealed, not plaintext", len(w.enc) == 1 and not w.plain, (w.enc, w.plain))
    check("says no local harness", w.enc and "no local harness" in w.enc[0][1]["error"])
    check("sent outside links_lock", w.enc and w.enc[0][2] is False)
    check("no dead link kept", not w.links)
    w._link_for(workermod.CTL_IDENT)
    check("the PM gets it plain", len(w.plain) == 1 and len(w.enc) == 1, (w.plain, w.enc))
finally:
    workermod.HarnessLink = real_link


# ── 5. webpush.send never raises ─────────────────────────────────────────────
print("webpush.send:")
if webpush.HAVE_CRYPTO:
    priv, pub = webpush.generate_keys()
    v = webpush.VapidKeys(pub, priv)
    out = "raised"
    try:
        out = v.send({"endpoint": "not a url"})
    except Exception as e:
        out = f"raised {e!r}"
    check("a bad endpoint returns None", out is None, out)
else:
    print("  skip (no cryptography)")

print()
if FAILED:
    print("FAILED:", *FAILED, sep="\n  ")
    sys.exit(1)
print("all good")
