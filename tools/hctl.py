#!/usr/bin/env python3
"""hctl — send one control frame to the LOCAL harness over its WebSocket.

The harness binds loopback with no auth, so any process on the box (a claude
session, the fleet PM's remote hands, you in a shell) can drive it:

  python3 tools/hctl.py accountRemove name=default
  python3 tools/hctl.py accountUse name=work
  python3 tools/hctl.py accountsRefresh
  python3 tools/hctl.py '{"type":"restart","reason":"manual"}'

Prints every JSON frame the server sends for a couple of seconds (the connect
snapshot includes `projects`/`sessions`/`accounts`, so e.g. an accountRemove
is verifiable right in the output). Stdlib only, like everything here.
"""
import base64, json, os, socket, sys, time

PORT = int(os.environ.get("PORT", "8787"))
LISTEN_SECS = float(os.environ.get("HCTL_LISTEN", "2.5"))


def parse_frame(args):
    if not args:
        print(__doc__.strip()); sys.exit(2)
    if args[0].lstrip().startswith("{"):
        return json.loads(args[0])
    frame = {"type": args[0]}
    for kv in args[1:]:
        k, _, v = kv.partition("=")
        frame[k] = v
    return frame


class Conn:
    """A socket plus the bytes read but not used yet, so a timeout mid-frame
    (or a frame glued to the handshake reply) loses nothing."""
    def __init__(self, sock, buf=b""):
        self.sock, self.buf = sock, buf

    def fill(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk

    def frame(self):
        """(opcode, payload) of the next frame; consumes only a whole one."""
        self.fill(2)
        ln, at = self.buf[1] & 0x7F, 2
        if ln >= 126:
            at = 4 if ln == 126 else 10
            self.fill(at)
            ln = int.from_bytes(self.buf[2:at], "big")
        self.fill(at + ln)
        op, data = self.buf[0] & 0x0F, self.buf[at:at + ln]
        self.buf = self.buf[at + ln:]
        return op, data


def ws_connect(host="127.0.0.1", port=PORT):
    s = socket.create_connection((host, port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /ws HTTP/1.1\r\nHost: {host}:{port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
               ).encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            raise ConnectionError("closed during WS handshake")
        resp += chunk
    status = resp.split(b"\r\n", 1)[0]
    if b"101" not in status:
        raise ConnectionError(f"WS upgrade refused: {status.decode(errors='replace')}")
    return Conn(s, resp.split(b"\r\n\r\n", 1)[1])


def send_text(s, text):
    payload = text.encode()
    mask = os.urandom(4)
    hdr = bytearray([0x81])                      # FIN + text
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126); hdr += n.to_bytes(2, "big")
    else:
        hdr.append(0x80 | 127); hdr += n.to_bytes(8, "big")
    hdr += mask
    s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))


def read_frames(c, secs):
    """Yield decoded text frames (server→client is unmasked) for `secs`."""
    c.sock.settimeout(0.5)
    end = time.time() + secs
    while time.time() < end:
        try:
            op, data = c.frame()
        except socket.timeout:
            continue
        except OSError:
            return
        if op == 0x1:
            yield data.decode("utf-8", "replace")


def main():
    frame = parse_frame(sys.argv[1:])
    c = ws_connect()
    send_text(c.sock, json.dumps(frame))
    print(f"sent: {json.dumps(frame)}")
    for text in read_frames(c, LISTEN_SECS):
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        t = obj.get("type")
        if t == "accounts":                      # the frame you usually care about
            print(json.dumps(obj, indent=1))
        else:
            print(f"← {t}")
    c.sock.close()


if __name__ == "__main__":
    main()
