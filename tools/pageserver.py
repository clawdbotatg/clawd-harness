#!/usr/bin/env python3
"""pageserver — what checkall.sh points the UI probes at instead of a real harness.

Serves THIS checkout's index.html (+ icons, manifest, sw.js) on a free port and
answers /ws with one made-up roster: projects, sessions, accounts. So a probe
tests the working tree, always has tabs to drag, and can't reach a real session:
frames it sends are read and dropped (pings get a pong).

    python3 tools/pageserver.py          # prints the port, serves until killed
    HARNESS_PORT=<port> node tools/navprobe.mjs
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "fleet"))
from fleet_ws import server_accept_headers, ws_read_message, ws_send  # noqa: E402

FILES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/index.html": ("index.html", "text/html; charset=utf-8"),
         "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
         "/favicon.ico": ("favicon.png", "image/png"),
         **{f"/{n}.png": (f"{n}.png", "image/png")
            for n in ("favicon", "logo", "logo-ui", "icon-180", "icon-192", "icon-512")}}
MANIFEST = {"name": "clawd-harness", "short_name": "clawd", "start_url": "/", "display": "standalone",
            "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"}]}
TABS = ("walnut parser", "copper login", "violet charts", "granite export", "meadow search", "harbor deploy")


def frames():
    """The frames a real harness sends on connect (docs/WS-PROTOCOL.md)."""
    now = time.time()
    sessions = [{"cid": f"00000000-fake-session-{i}", "pid": "self", "engine": "claude",
                 "title": f"{t} work", "desc": f"made-up session {i}", "tab": t, "named": True,
                 "busy": False, "waiting": False, "tool": None, "status": "idle", "bg": "", "digest": "",
                 "blocked_on": "", "lastAnswer": "", "firstPrompt": "", "origin": "",
                 "sessionId": f"fake-{i}", "promptCount": 3, "lastActive": now - 60 * i,
                 "promptedAt": now - 60 * i, "created": now - 9000, "alive": True, "account": "alpha",
                 "pinned": 0, "burner": 0, "testHint": "", "autopilot": False, "pilotStatus": "",
                 "pilotRounds": 0, "model": "claude-opus-5-5", "ctxTokens": 1000, "ctxWindow": 0,
                 "wrapArmed": False, "wrapClosing": False, "wrapKill": False, "checkArmed": False}
                for i, t in enumerate(TABS)]
    names = [("self", "clawd-harness")] + [(f"p{i}", f"sample-project-{i}") for i in range(1, 25)]
    projects = [{"pid": pid, "name": n, "path": f"/fake/{n}", "repoUrl": f"https://github.com/example/{n}",
                 "status": "ready", "error": "", "sessionCount": len(sessions) if pid == "self" else 0,
                 "busyCount": 0, "waitingCount": 0, "created": now - 9000, "pinned": False, "kind": "gh",
                 "lastTouched": now - 60 * i, "emoji": "", "upstream": "", "defaultBranch": "main"}
                for i, (pid, n) in enumerate(names)]
    resets = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * 86400))
    account = {"name": "alpha", "email": "alpha@example.com", "fable": True, "routable": True,
               "orgUuid": "org-a", "orgName": "Alpha Org", "tier": "default_claude_max_20x",
               "status": "ready", "active": True, "usagePct": 12, "headroom": 88,
               "windows": [{"key": "7d", "label": "7d", "used": 12, "resets": resets}],
               "checkedAt": now, "walledUntil": 0, "wallModel": "", "wallKind": "", "error": "",
               "loginExpiresAt": None, "token": False, "configDir": "/fake/alpha"}
    codex = {"engine": "codex", "status": "ready", "email": "alpha@example.com", "plan": "plus", "pct": 4,
             "checkedAt": now, "windows": [{"pct": 4, "windowMins": 10080, "resetsAt": now + 600000}],
             "credits": {"has": False, "unlimited": False, "balance": "0"}, "error": ""}
    return [{"type": "projects", "boot": "pageserver", "projects": projects},
            {"type": "sessions", "current": None, "sessions": sessions},
            {"type": "irons", "irons": []}, {"type": "todos", "todos": {}}, {"type": "closed", "closed": []},
            {"type": "accounts", "active": "alpha", "auto": True, "best": "alpha",
             "accounts": [account], "codex": codex}]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/ws":
            return self._ws()
        if path == "/config":
            return self._reply(b"{}", "application/json")
        if path == "/manifest.webmanifest":
            return self._reply(json.dumps(MANIFEST).encode(), "application/manifest+json")
        if path in FILES:
            name, ctype = FILES[path]
            return self._reply((ROOT / name).read_bytes(), ctype)   # read per request: always the current file
        self._reply(b"{}", "application/json", 404)

    def _ws(self):
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", server_accept_headers(self.headers.get("Sec-WebSocket-Key", "")))
        self.end_headers()
        self.close_connection = True
        lock = threading.Lock()
        try:
            for f in frames():
                ws_send(self.wfile, lock, json.dumps(f))
            while True:
                msg = ws_read_message(self.rfile)
                if msg is None or msg[0] == "close":
                    return
                if msg[0] == "ping":
                    ws_send(self.wfile, lock, msg[1], opcode=0xA)
                elif msg[0] == 0x1:
                    f = json.loads(msg[1])
                    if f.get("type") == "ping":
                        ws_send(self.wfile, lock, json.dumps({"type": "pong", "id": f.get("id")}))
        except (OSError, ValueError):
            pass                                 # the probe's browser went away


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], OSError):   # a browser closing mid-request is normal
            super().handle_error(request, client_address)


if __name__ == "__main__":
    srv = Server(("127.0.0.1", 0), Handler)
    print(srv.server_address[1], flush=True)
    srv.serve_forever()
