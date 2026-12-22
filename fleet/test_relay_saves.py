#!/usr/bin/env python3
"""test_relay_saves.py — what the relay keeps on disk, and its heartbeat thread.

In-process, on temp state files:
  1. two overlapping writes (to-dos, prefs, push subscriptions) leave the NEWER
     state on disk, whichever thread saves last;
  2. the push-subscription file is 0600 and a failed save leaves the old one;
  3. a stored endpoint a worker can't POST to is dropped at load;
  4. one failing tick does not end the ping loop.
Exits non-zero on any failure.
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import testenv

TMP = Path(tempfile.mkdtemp(prefix="clawd-fleet-saves-"))
os.environ.update(testenv.env(TMP, 0, FLEET_REQUIRE_PASSKEY="0"))
import relay  # noqa: E402  (reads its paths from the env at import)

FAILED = []


def check(name, ok):
    print(("ok   " if ok else "FAIL ") + name)
    if not ok:
        FAILED.append(name)


class Sink:
    def write(self, b):
        pass

    def flush(self):
        pass

    def close(self):
        pass


def overlap(save_name, first, second):
    """Run first() and hold it at its save while second() runs to the end."""
    orig, held, go = getattr(relay, save_name), threading.Event(), threading.Event()

    def slow(arg):
        if threading.current_thread() is th:
            held.set()
            go.wait(5)
        return orig(arg)

    th = threading.Thread(target=first, daemon=True)
    setattr(relay, save_name, slow)
    try:
        th.start()
        held.wait(5)
        second()
        go.set()
        th.join(5)
    finally:
        setattr(relay, save_name, orig)


R = relay.RELAY
mob = relay.Conn(Sink(), "mobile", "m1")


def send(**frame):
    return lambda: R.from_mobile(mob, frame)


def on_disk(name):
    return json.loads((TMP / name).read_text())


# 1. overlapping writes
send(type="prefs", irons=[{"id": "i1", "title": "one"}])()
overlap("save_todos", lambda: R.todo_apply("i1", "add", text="older"),
        lambda: R.todo_apply("i1", "add", text="newer"))
check("to-dos: both items are on disk",
      sorted(i["text"] for i in on_disk("todos.json").get("i1", [])) == ["newer", "older"])
overlap("save_prefs", send(type="prefs", inactive=["old-box"]), send(type="prefs", inactive=["new-box"]))
check("prefs: the last write is on disk", on_disk("prefs.json")["inactive"] == ["new-box"])
A, B = "https://push.example/a", "https://push.example/b"
overlap("save_push_subs", send(type="pushSubscribe", subscription={"endpoint": A}),
        send(type="pushSubscribe", subscription={"endpoint": B}))
check("push subscriptions: both are on disk", [s["endpoint"] for s in on_disk("push.json")] == [A, B])

# 2. the push file
push = TMP / "push.json"
check("push file is owner-only", push.stat().st_mode & 0o777 == 0o600)
before, replace = push.read_text(), os.replace


def broken(*a, **kw):
    raise OSError("disk full")


os.replace = broken
try:
    send(type="pushUnsubscribe", endpoint=A)()
finally:
    os.replace = replace
check("a failed save leaves the old push file whole", push.read_text() == before)

# 3. bad endpoints at load
push.write_text(json.dumps([{"endpoint": "nonsense"}, "junk", {"endpoint": B}]))
check("load drops endpoints a worker can't POST to", relay.load_push_subs() == [{"endpoint": B}])

# 4. the ping loop outlives a bad tick
ticks = []


def tick():
    ticks.append(1)
    if len(ticks) == 1:
        raise RuntimeError("boom")


relay.PING_EVERY = 0.01
R.broadcast_roster = tick
threading.excepthook = lambda a: None   # the old code died here; keep its trace out of the log
threading.Thread(target=R.ping_loop, daemon=True).start()
end = time.time() + 3
while len(ticks) < 3 and time.time() < end:
    time.sleep(0.01)
check("the ping loop survives a failing tick", len(ticks) >= 3)

shutil.rmtree(TMP, ignore_errors=True)
if FAILED:
    print(f"\n{len(FAILED)} failed: {FAILED}")
    sys.exit(1)
print("\nall passed")
