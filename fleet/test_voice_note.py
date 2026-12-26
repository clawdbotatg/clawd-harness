#!/usr/bin/env python3
"""🎙 /notes* on the relay: the phone app's own bearer token reaches the controller's
voice notes and nothing else. No token file → no route."""
import json, subprocess, sys, tempfile, threading, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import testenv

HERE = Path(__file__).resolve().parent
PORT, CPORT = testenv.free_port(), testenv.free_port()
TMP = Path(tempfile.mkdtemp(prefix="voice-note-test-"))
TOK = TMP / "voice.token"
seen = []


class Ctl(BaseHTTPRequestHandler):
    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        seen.append((self.command, self.path, self.headers.get("Content-Type"), self.rfile.read(n)))
        b = b'{"ok": true}'
        self.send_response(202)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)
    do_GET = do_POST = _go

    def log_message(self, *a):
        pass


def http(method, path, body=None, tok=None):
    h = {"Content-Type": "audio/aac"} if body else {}
    if tok:
        h["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}", data=body, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


srv = HTTPServer(("127.0.0.1", int(CPORT)), Ctl)
threading.Thread(target=srv.serve_forever, daemon=True).start()
env = testenv.env(TMP, PORT, FLEET_WORKER_TOKEN="w-test", FLEET_MOBILE_TOKEN="m-test",
                  FLEET_VOICE_TOKEN_FILE=str(TOK), CONTROLLER_CHAT_PORT=str(CPORT))
proc = subprocess.Popen([sys.executable, "relay.py"], env=env, cwd=str(HERE),
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
bad = 0


def check(name, got, want):
    global bad
    bad += got != want
    print(("ok   " if got == want else "FAIL ") + name + ("" if got == want else f": {got!r} != {want!r}"))


try:
    testenv.wait_up(proc, PORT)
    check("no token file → 404", http("GET", "/notes", tok=""), 404)
    TOK.write_text("voice-test\n")
    check("no credential → 403", http("POST", "/notes/add?id=a", b"x"), 403)
    check("wrong credential → 403", http("GET", "/notes", tok="nope"), 403)
    check("refusals never reach the controller", seen, [])
    check("upload goes through", http("POST", "/notes/add?id=abc", b"\xff\xf1aud", "voice-test"), 202)
    check("…with its bytes, type and id", seen[-1], ("POST", "/api/notes/add?id=abc", "audio/aac", b"\xff\xf1aud"))
    check("reading a note's session goes through", http("GET", "/notes/session?id=abc", tok="voice-test"), 202)
    check("…but not as a POST", http("POST", "/notes/session?id=abc", b"x", "voice-test"), 404)
    check("other controller paths are not reachable", http("POST", "/notes/try", b"{}", "voice-test"), 404)
    check("the token opens nothing else", http("GET", "/pm/api/state", tok="voice-test"), 401)
finally:
    proc.terminate()
sys.exit(1 if bad else 0)
