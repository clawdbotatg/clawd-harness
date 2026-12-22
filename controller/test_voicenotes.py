#!/usr/bin/env python3
"""🎙 voice notes (controller/voicenotes.py): a recording → a new session in the
right project. What must hold: sure → one session with the text; unsure → asks and
starts nothing; a retried upload is one note; a restart mid-spawn never spawns twice;
"wrong project" moves it; a rewrite that loses words falls back to the raw transcript;
a result the phone never showed reaches Telegram once.

Run:  python3 -m controller.test_voicenotes
"""
import json
import os
import tempfile

from .voicenotes import VoiceNotes, apply_rules
from .verbs import Verbs

NID = "note-0001"


class Client:
    def __init__(self, projects, sessions=(), connected=True):
        self.st = {"projects": projects, "sessions": list(sessions), "connected": connected}

    def state(self):
        return self.st


def gh(pid, name):
    return {"pid": pid, "name": name, "status": "ready", "kind": "gh",
            "repoUrl": f"https://github.com/x/{name}.git"}


class FakeVerbs:
    def __init__(self):
        self.calls = []
        self.spawn_ok = True
        self.clients = {
            "head": Client([gh("h1", "clawd-harness"), gh("h2", "wedgie-dev")],
                           [{"cid": "s1", "pid": "h2", "title": "Battery firmware", "lastActive": 50}]),
            "heart": Client([gh("t1", "clawd-harness"), gh("t2", "clawd-scribe")],
                            [{"cid": "s2", "pid": "t1", "title": "Tab strip", "promptedAt": 90}]),
            "off": Client([gh("o1", "gone")], connected=False)}

    def _iron_index(self):
        return [], {}, True

    def spawn(self, machine, pid, confirm=False):
        self.calls.append(("spawn", machine, pid))
        if not self.spawn_ok:
            return {"ok": False, "error": "timeout"}
        return {"ok": True, "cid": f"c{len(self.calls)}"}

    def ask(self, machine, cid, text, confirm=False):
        self.calls.append(("ask", machine, cid, text))
        return {"ok": True}

    def close(self, machine, cid, confirm=False):
        self.calls.append(("close", machine, cid))
        return {"ok": True}

    def _harness_link(self, pid=None, cid=None, machine=None):
        return {"url": f"https://ui/#/{machine}/{pid}/{cid}", "path": f"/#/{machine}/{pid}/{cid}"}


def rig(root, model=None, heard="fix the tab strip in the harness", verbs=None):
    v = verbs or FakeVerbs()
    sent = []
    vn = VoiceNotes(v, root=root, notify=sent.append, start=False,
                    transcribe=lambda p, c, t: heard, model=lambda s, u: model)
    return vn, v, sent


def n_of(vn, name):
    return [p["name"] for p in vn.projects()].index(name) + 1


def run():
    ok = 0

    def check(name, cond):
        nonlocal ok
        assert cond, name
        ok += 1
        print("ok", name)

    with tempfile.TemporaryDirectory() as d:
        vn, v, sent = rig(d)
        rows = vn.projects()
        check("one row per project; offline machines left out",
              sorted(p["name"] for p in rows) == ["clawd-harness", "clawd-scribe", "wedgie-dev"])
        n = n_of(vn, "clawd-harness")
        vn.model = lambda s, u: {"n": n, "sure": True, "others": [],
                                 "text": "Fix the tab strip in the harness."}
        out, code = vn.add(NID, b"RIFF", "audio/aac")
        check("saved before it is acknowledged", code == 202 and os.path.exists(os.path.join(d, NID + ".aac")))
        again, code2 = vn.add(NID, b"RIFF", "audio/aac")
        check("a retried upload is the same note", code2 == 200 and vn.q.qsize() == 1)
        vn.process(NID)
        got = vn.get(NID)[0]
        check("sure → a session on the machine he last used it on",
              got["status"] == "started" and v.calls[0] == ("spawn", "heart", "t1"))
        check("the session gets the text", "Fix the tab strip in the harness." in v.calls[1][3])
        vn.process(NID)
        check("a finished note never starts again", sum(c[0] == "spawn" for c in v.calls) == 1)

        # wrong project → move
        other = next(p["key"] for p in vn.projects() if p["name"] == "wedgie-dev")
        vn.act(NID, "pick", other)
        vn.process(NID, other)
        check("move: new session there, first one closed",
              v.calls[2] == ("spawn", "head", "h2") and v.calls[-1] == ("close", "heart", "c1"))
        before = len(v.calls)
        vn.act(NID, "pick", other)
        check("a second tap on the same pick does nothing",
              vn.get(NID)[0]["status"] == "started" and len(v.calls) == before)

    with tempfile.TemporaryDirectory() as d:
        vn, v, sent = rig(d, {"n": 1, "sure": False, "others": [2, 99, "x"], "text": "hm"})
        vn.add(NID, b"fix that thing we talked about yesterday please", "text/plain")
        vn.process(NID)
        got = vn.get(NID)[0]
        check("unsure → asks, starts nothing", got["status"] == "ask" and not v.calls and len(got["choices"]) == 2)
        check("a rewrite that lost words → the raw transcript", got["text"].startswith("fix that thing"))
        vn.ping_unseen(now=vn.notes[NID]["done"] + 10)
        check("the phone gets a minute first", not sent)
        vn.ping_unseen(now=vn.notes[NID]["done"] + 100)
        vn.ping_unseen(now=vn.notes[NID]["done"] + 200)
        check("then Telegram, once", len(sent) == 1)
        check("the waiting list has it", [w["id"] for w in vn.list()["waiting"]] == [NID])

    with tempfile.TemporaryDirectory() as d:
        vn, v, _ = rig(d, None)
        vn.add(NID, b"the wedgie battery thing is broken", "text/plain")
        vn.process(NID)
        got = vn.get(NID)[0]
        check("router down → asks, with a guess from the words",
              got["status"] == "ask" and got["choices"][0]["name"] == "wedgie-dev" and not v.calls)

    with tempfile.TemporaryDirectory() as d:
        vn, v, _ = rig(d, None, heard="")
        vn.add(NID, b"x", "audio/aac")
        vn.process(NID)
        check("silence → empty", vn.get(NID)[0]["status"] == "empty" and not v.calls)

    with tempfile.TemporaryDirectory() as d:
        vn, v, _ = rig(d, {"n": 1, "sure": True, "machine": "head", "text": "do it on head"})
        vn.add(NID, b"do it on head", "text/plain")
        v.spawn_ok = False
        vn.model = lambda s, u: {"n": n_of(vn, "clawd-harness"), "sure": True, "machine": "head",
                                 "text": "do it on head"}
        vn.process(NID)
        check("a named machine wins; a failed spawn says so",
              v.calls == [("spawn", "head", "h1")] and vn.get(NID)[0]["status"] == "failed")
        # restart while spawning
        p = os.path.join(d, NID + ".json")
        row = json.load(open(p))
        row.update(status="working", spawning=True)
        json.dump(row, open(p, "w"))
        vn2, v2, _ = rig(d, None)
        check("a restart mid-spawn asks, never respawns",
              vn2.get(NID)[0]["status"] == "ask" and vn2.q.empty() and not v2.calls)
        row.update(status="working")
        row.pop("spawning")
        json.dump(row, open(p, "w"))
        check("a restart before the spawn picks it back up", rig(d)[0].q.qsize() == 1)
        check("bad ids and types refused", vn.add("../x", b"1", "audio/aac")[1] == 400
              and vn.add("note-0002", b"1", "image/png")[1] == 415)

    check("rules", apply_rules("on chain eth, skills", [("on chain", "onchain"), ("eth skills", "ethskills")])
          == "onchain ethskills")
    assert Verbs
    print(f"{ok} checks passed")


if __name__ == "__main__":
    run()
