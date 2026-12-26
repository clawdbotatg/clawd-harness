#!/usr/bin/env python3
"""Telegram bridge test — against a mock Bot API (never touches a real bot).

Spins a tiny HTTP server that mimics api.telegram.org's getMe/sendMessage, then
asserts: getMe round-trips, allowlisted messages route to the brain and a reply
is sent, non-allowlisted senders are refused, and notify() pushes to the allow
set. Routing (_handle) is tested directly; the HTTP path (_api) against the mock.

Run: python3 -m controller.test_telegram
"""
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer, ThreadingMixIn

from .telegram import TelegramBridge


class _Mock(ThreadingMixIn, TCPServer):
    daemon_threads = True
    allow_reuse_address = True


sent = []        # captured sendMessage calls
updates = []     # what the next getUpdates hands out (then it is empty)


def handler():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            method = self.path.rsplit("/", 1)[-1]
            n = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(n).decode() if n else ""
            params = dict(p.split("=", 1) for p in body.split("&") if "=" in p)
            if method == "getMe":
                out = {"ok": True, "result": {"username": "mock_pm_bot"}}
            elif method == "sendMessage":
                sent.append(params)
                out = {"ok": True, "result": {}}
            elif method == "getUpdates":
                batch, updates[:] = list(updates), []
                if not batch:
                    time.sleep(0.05)
                out = {"ok": True, "result": batch}
            else:
                out = {"ok": True, "result": []}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return H


class FakeRouter:
    def __init__(self):
        self.seen = []

    def chat(self, text):
        self.seen.append(text)
        return {"reply": f"ack: {text}", "trace": [{"tool": "get_world"}]}

    def reset(self):
        self.seen.clear()


def main():
    failures = []

    def check(name, fn):
        try:
            fn()
            print(f"  ✓ {name}")
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            failures.append(name)

    srv = _Mock(("127.0.0.1", 0), handler())        # any free port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    router = FakeRouter()
    bridge = TelegramBridge("faketoken", ["672968601"], router, base_url=base)

    def t_getme():
        me = bridge.get_me()
        assert me["result"]["username"] == "mock_pm_bot", me
    check("getMe round-trips through _api", t_getme)

    def t_allowed_routes_to_brain():
        sent.clear()
        bridge._handle({"chat": {"id": 672968601}, "from": {"id": 672968601},
                        "text": "anything need me?"})
        assert router.seen and router.seen[-1] == "anything need me?", router.seen
        assert sent and "ack%3A" in sent[-1].get("text", "") or "ack" in sent[-1].get("text", ""), sent
    check("allowlisted message → brain → reply sent", t_allowed_routes_to_brain)

    def t_denied():
        sent.clear()
        bridge._handle({"chat": {"id": 999}, "from": {"id": 999}, "text": "hi"})
        assert sent and "authorized" in sent[-1].get("text", ""), sent
    check("non-allowlisted sender is refused", t_denied)

    def t_commands():
        sent.clear()
        before = len(router.seen)
        bridge._handle({"chat": {"id": 672968601}, "from": {"id": 672968601}, "text": "/start"})
        assert sent and "Fleet" in sent[-1].get("text", ""), sent     # url-encoded body
        assert len(router.seen) == before, "/start must not hit the brain"
    check("/start is handled without hitting the brain", t_commands)

    def t_notify():
        sent.clear()
        bridge.notify("⏳ needs you — self/abcd: blocked")
        assert sent and "needs+you" in sent[-1].get("text", "") or "needs" in sent[-1].get("text", ""), sent
    check("notify() pushes to the allow set", t_notify)

    def t_long_reply():
        # everything past 3800 characters used to be dropped without a word
        sent.clear()
        body = "\n".join(f"line{i:04d}" for i in range(900)) + "\nTHE-END"
        assert bridge.notify(body) is True
        got = [urllib.parse.unquote_plus(p["text"]) for p in sent]
        assert len(got) == 3 and all(len(g) <= 4096 for g in got), [len(g) for g in got]
        assert "".join(got) == body
    check("a long reply arrives whole, in several messages", t_long_reply)

    def t_notify_says_if_undelivered():
        down = TelegramBridge("faketoken", ["1"], router, base_url="http://127.0.0.1:1")
        assert down.notify("hello") is False
    check("notify() answers False when nothing was delivered", t_notify_says_if_undelivered)

    def t_empty_allowlist():
        # An empty allowlist used to let anyone who found the bot drive the PM.
        r0 = FakeRouter()
        open_bot = TelegramBridge("faketoken", [], r0, base_url=base)
        before = {t.name for t in threading.enumerate()}
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert open_bot.start() is open_bot       # the PM itself carries on
        assert "CONTROLLER_TELEGRAM_ALLOW is empty" in buf.getvalue(), buf.getvalue()
        assert buf.getvalue().count("\n") == 1, buf.getvalue()
        assert "tg-poll" not in {t.name for t in threading.enumerate()} - before
        sent.clear()
        open_bot._handle({"chat": {"id": 5}, "from": {"id": 5}, "text": "close everything"})
        assert not r0.seen, "a stranger reached the brain"
        assert open_bot.notify("hello") is False
    check("empty allowlist: the bridge does not start, nobody gets through", t_empty_allowlist)

    def t_offset_before_turn():
        # The offset used to be confirmed only by the NEXT getUpdates, after
        # the turn — a restart mid-turn ran the same order twice.
        path = os.path.join(tempfile.mkdtemp(), "tg.json")
        seen_on_disk = []

        class Peek(FakeRouter):
            def chat(self, text):
                with open(path) as f:
                    seen_on_disk.append(f.read())     # what a crash right here leaves
                return super().chat(text)

        r1 = Peek()
        b1 = TelegramBridge("faketoken", ["672968601"], r1, base_url=base, state_path=path)
        order = "wrap the tax session and " + "x" * 200
        updates[:] = [{"update_id": 41, "message": {
            "chat": {"id": 672968601}, "from": {"id": 672968601}, "text": order}}]
        sent.clear()
        th = threading.Thread(target=b1._poll, daemon=True)
        th.start()
        end = time.time() + 5
        while not r1.seen and time.time() < end:
            time.sleep(0.02)
        b1.stop()
        th.join(3)
        assert r1.seen == [order], r1.seen
        mid = json.loads(seen_on_disk[0])
        assert mid["offset"] == 42, mid
        assert mid["pending"] == {"chat": "672968601", "text": order[:80]}, mid
        done = json.load(open(path))
        assert done["offset"] == 42 and done["pending"] is None, done

        # the PM died mid-turn: the file is as it was while the turn ran
        with open(path, "w") as f:
            f.write(seen_on_disk[0])
        r2 = FakeRouter()
        b2 = TelegramBridge("faketoken", ["672968601"], r2, base_url=base, state_path=path)
        assert b2.offset == 42, "a restart would fetch (and re-run) update 41"
        sent.clear()
        b2._tell_interrupted()
        got = [urllib.parse.unquote_plus(p["text"]) for p in sent]
        assert len(got) == 1 and "a restart interrupted: " + order[:80] in got[0] \
            and "send it again" in got[0] and sent[0]["chat_id"] == "672968601", got
        assert not r2.seen, "the interrupted order must not run again by itself"
        b2._tell_interrupted()
        assert len(sent) == 1, "told twice"
        assert json.load(open(path))["pending"] is None

        # another bot's file, or an old one, is not trusted
        b3 = TelegramBridge("othertoken", ["672968601"], r2, base_url=base, state_path=path)
        assert b3.offset == 0 and b3._pending is None
        st = json.load(open(path))
        st["at"] -= 3 * 24 * 3600
        json.dump(st, open(path, "w"))
        b4 = TelegramBridge("faketoken", ["672968601"], r2, base_url=base, state_path=path)
        assert b4.offset == 0
    check("offset is saved before the turn; a restart tells him, never re-runs",
          t_offset_before_turn)

    srv.shutdown()

    def t_turn_lock():
        # Telegram used to call the router bare: a phone message could run
        # while an HTTP or autopilot turn held the one turn lock.
        lock = threading.Lock()
        r2 = FakeRouter()
        b2 = TelegramBridge("faketoken", ["672968601"], r2, base_url=base, turn_lock=lock)
        msg = lambda text: {"chat": {"id": 672968601}, "from": {"id": 672968601}, "text": text}
        lock.acquire()                           # another turn is running
        th = threading.Thread(target=b2._handle, args=(msg("while busy"),), daemon=True)
        th.start()
        time.sleep(0.4)
        held_back = not r2.seen
        lock.release()
        th.join(5)
        assert held_back, "the brain ran while another turn held the lock"
        assert r2.seen == ["while busy"], r2.seen
        r2.seen.append("stale")
        lock.acquire()
        th = threading.Thread(target=b2._handle, args=(msg("/reset"),), daemon=True)
        th.start()
        time.sleep(0.4)
        still = list(r2.seen)
        lock.release()
        th.join(5)
        assert still and not r2.seen, (still, r2.seen)
    check("a Telegram turn (and /reset) waits for the shared turn lock", t_turn_lock)

    print()
    if failures:
        print(f"FAILED: {failures}")
        return 1
    print("PASSED: Telegram bridge (mock Bot API)")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
