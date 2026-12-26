"""Shared stdlib WebSocket helpers for the fleet prototype.

The harness's `server.py` already speaks WebSocket *server*-side (it accepts
browser connections). The fleet adds the mirror case: workers and the mobile
client **dial out** to the relay, so we also need a tiny WebSocket *client*.

Framing is RFC 6455. Two rules that matter:
  - clients MUST mask their frames (`mask=True`); servers MUST NOT.
  - `ws_read_message` unmasks transparently, so the same reader works on both
    ends.

The relay speaks plain `ws://` (terminate `wss://` at nginx/an ALB in front of
it). Clients support both: `client_connect` wraps the socket in TLS for
`wss://`, so workers and the mobile can dial the public `wss://` endpoint.
"""
import base64
import hashlib
import os
import socket
import ssl
import struct
import time
from urllib.parse import urlparse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_send(wfile, lock, data, opcode=0x1, mask=False):
    """Write one WebSocket frame. `lock` serializes writers on a shared socket."""
    payload = data.encode("utf-8") if isinstance(data, str) else data
    header = bytearray([0x80 | opcode])
    n = len(payload)
    mbit = 0x80 if mask else 0
    if n < 126:
        header.append(mbit | n)
    elif n < 65536:
        header.append(mbit | 126)
        header += struct.pack(">H", n)
    else:
        header.append(mbit | 127)
        header += struct.pack(">Q", n)
    if mask:
        mk = os.urandom(4)
        header += mk
        payload = bytes(payload[i] ^ mk[i % 4] for i in range(len(payload)))
    with lock:
        wfile.write(bytes(header) + payload)
        wfile.flush()


# How long a link may keep answering "no data yet" (a None read) before we
# declare it dead. A live link's would-block resolves in milliseconds; a dying
# TLS link that only ever returns None gets cut here instead of hanging.
_WANT_READ_WINDOW = 5.0


def _read_exact(rfile, n):
    """Read exactly n bytes; None only when the link is actually gone.

    A buffered read over a TLS socket that has a timeout set (the worker
    uplink) can return None — or a short read — on a *live* link: the SSL
    layer's transient want-read leaks through the io stack as would-block.
    Treating that as EOF made every worker close a healthy uplink mid-traffic
    (packet captures showed the first FIN leaving our side with peer data
    still queued — the fleet-wide reconnect flapping). So: retry Nones for a
    bounded window and accumulate short reads; only a clean EOF (b"") or a
    link that stays unreadable past the window is fatal. A socket timeout
    still raises through to the caller's silent-link watchdog."""
    if not n:
        return b""
    buf = b""
    deadline = None
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if chunk:
            buf += chunk
            deadline = None
            continue
        if chunk == b"":   # true EOF — the peer closed
            return None
        now = time.monotonic()
        if deadline is None:
            deadline = now + _WANT_READ_WINDOW
        elif now > deadline:
            return None
        time.sleep(0.02)
    return buf


# Ceiling on one reassembled message. A peer declares its own frame length in
# the header (up to 2**63); without a cap an unauthenticated socket could make
# the reader allocate and accumulate without bound. Sized for the largest
# legitimate message on any link: a relay→worker `upload` frame carrying a
# MAX_UPLOAD (25 MiB) body as base64 (~34 MiB). Callers on links that only
# ever carry small JSON (relay reading a mobile) pass a much lower `max_len`.
MAX_MESSAGE = 64 * 1024 * 1024


def _park(rfile, part):
    """Keep (or clear) a half-read message on its reader. False if it can't."""
    try:
        rfile._ws_partial = part
        return True
    except Exception:
        return False


def ws_read_message(rfile, max_len=MAX_MESSAGE):
    """Read one full message (reassembling fragments). Returns (kind, bytes) where
    kind is a text/binary opcode int, or "close"/"ping"/"pong"; None on EOF —
    or when a frame (or the fragments so far) would exceed `max_len`: the
    link is treated as gone rather than read further.

    A control frame may land between the fragments of one message (RFC 6455
    §5.4). It is still returned to the caller (who answers a ping), and the
    fragments read so far are parked on `rfile` so the next call carries on
    with the same message instead of dropping it."""
    payload, msg_opcode = b"", None
    part = getattr(rfile, "_ws_partial", None)
    if part:
        payload, msg_opcode = part
        _park(rfile, None)
    while True:
        hdr = _read_exact(rfile, 2)
        if hdr is None:
            return None
        b0, b1 = hdr[0], hdr[1]
        fin = b0 & 0x80
        opcode = b0 & 0x0F
        masked = b1 & 0x80
        length = b1 & 0x7F
        if length == 126:
            ext = _read_exact(rfile, 2)
            if ext is None:
                return None
            length = struct.unpack(">H", ext)[0]
        elif length == 127:
            ext = _read_exact(rfile, 8)
            if ext is None:
                return None
            length = struct.unpack(">Q", ext)[0]
        if length > max_len or len(payload) + length > max_len:
            return None   # oversize: refuse to read it in (see MAX_MESSAGE)
        mask = _read_exact(rfile, 4) if masked else b""
        chunk = _read_exact(rfile, length)
        if mask is None or chunk is None:
            return None
        if masked and chunk:
            chunk = bytes(chunk[i] ^ mask[i % 4] for i in range(len(chunk)))
        if opcode == 0x8:
            return ("close", chunk)
        if opcode in (0x9, 0xA):
            if msg_opcode is not None:
                # mid-message: keep the fragments for the next call. A reader
                # that can't hold them (no attributes) skips the control frame
                # and keeps assembling — never drops the message.
                if not _park(rfile, (payload, msg_opcode)):
                    continue
            return ("ping" if opcode == 0x9 else "pong", chunk)
        if opcode != 0x0:
            msg_opcode = opcode
        payload += chunk
        if fin:
            return (msg_opcode or 0x1, payload)


def server_accept_headers(key):
    """Compute the Sec-WebSocket-Accept value for a server handshake reply."""
    return base64.b64encode(
        hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


def client_connect(url, extra_headers=None, timeout=15):
    """Dial out and perform the client handshake. Returns (sock, rfile, wfile).

    `url` is ws(s)://host:port/path?query. Extra HTTP headers (e.g. an auth
    token, though we pass that in the query for parity with the harness) go in
    `extra_headers`. Raises on a non-101 response.

    `timeout` bounds every step up to the end of the handshake (TCP connect,
    TLS, the wait for the reply): an uplink that dies in that window raises
    instead of blocking the caller for good. The socket is handed back in
    blocking mode, as before — callers that want a read timeout set their own.
    """
    u = urlparse(url)
    if u.scheme not in ("ws", "wss", "http", "https"):
        raise ValueError(f"unsupported scheme {u.scheme!r}")
    tls = u.scheme in ("wss", "https")
    host = u.hostname
    port = u.port or (443 if tls else 80)
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        sock.settimeout(timeout)
        rfile = _client_handshake(sock, host, port, path, extra_headers)
        sock.settimeout(None)
        wfile = sock.makefile("wb")
    except BaseException:
        try:
            sock.close()
        except Exception:
            pass
        raise
    return sock, rfile, wfile


def _client_handshake(sock, host, port, path, extra_headers):
    """Send the upgrade request and read the reply. Returns the read file."""
    key = base64.b64encode(os.urandom(16)).decode()
    lines = [
        f"GET {path} HTTP/1.1",
        f"Host: {host}:{port}",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Key: {key}",
        "Sec-WebSocket-Version: 13",
    ]
    for k, v in (extra_headers or {}).items():
        lines.append(f"{k}: {v}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    rfile = sock.makefile("rb")
    status = rfile.readline()
    if b" 101 " not in status:
        # drain a little for a useful error, then bail
        rest = b""
        for _ in range(20):
            h = rfile.readline()
            if h in (b"\r\n", b"", b"\n"):
                break
            rest += h
        raise ConnectionError(f"handshake failed: {status.strip()!r} {rest!r}")
    while True:  # skip remaining response headers
        h = rfile.readline()
        if h in (b"\r\n", b"", b"\n"):
            break
    return rfile
