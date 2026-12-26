#!/usr/bin/env python3
"""🏠 Private (local-model) sessions are hidden from the PM.

The PM is a cloud model; a session on a private engine (`engine: "qwen"`) must
never have its text reach it. Against the mock harness:
  - every read verb, the world/attention/sweep rollups, the closed history,
    the cards, the Reactor's events and the client's own state() carry NO text
    from a private session — only that it exists (cid, project, status)
  - transcript_tail / peek_screen / session_digest answer with a marker and
    never ask the machine
  - find never returns its meta, its closed row's text or its transcript
  - a hook for a session we have no row for yet is scrubbed too (unknown
    engine = treat as private)
  - a claude session beside it reads exactly as before
  - the relay client (fleet mode) has the same fence

Run:  python3 -m controller.test_private
"""
import json
import os
import tempfile
import time

from .decisions import DecisionStore
from .events import Reactor
from .harness_client import HarnessClient
from .ledger import TaskLedger
from .mcp import MCPServer
from .mock_harness import MockHarness, TOKEN
from .privacy import PRIVATE_TITLE
from .relay_client import RelayMachine
from .verbs import Guard, Verbs
from .world import World

SECRET = "zebra-secret"


def _wait(pred, timeout=6.0, what=""):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    raise AssertionError(f"timeout waiting for {what}")


def main():
    failures = []
    from . import config
    config.RELAY_URL = ""          # direct mode regardless of local env

    def check(name, fn):
        try:
            fn()
            print(f"  ✓ {name}")
        except Exception as e:
            print(f"  ✗ {name}: {type(e).__name__}: {e}")
            failures.append(name)

    def clean(obj, what):
        assert SECRET not in json.dumps(obj, default=str), f"{what} leaked private text"

    mock = MockHarness(0).start()
    st = mock.state
    c_priv = st.add_session(title=f"{SECRET} title", engine="qwen")
    c_open = st.add_session(title="terrain renderer", digest="meshing the terrain")
    st.sessions[c_priv].update(
        desc=f"{SECRET} desc", tab=f"{SECRET} tab", digest=f"{SECRET} digest",
        blocked_on=f"{SECRET} question?", lastAnswer=f"{SECRET} answer",
        firstPrompt=f"{SECRET} first prompt", origin=f"{SECRET} origin",
        testHint=f"{SECRET} hint", pilotStatus=f"{SECRET} pilot", pinned=5.0,
        status="blocked", waiting=True, lastActive=time.time(),
        tasks={"hi": 1, "lo": 0, "done": 0, "at": 0,
               "items": [{"id": "t1", "text": f"{SECRET} task", "lev": "hi", "done": False}]})
    st.sessions[c_open].update(lastAnswer="the mesh is in tools/mesh.py",
                               lastActive=time.time())
    st.transcripts[c_priv] = [{"role": "user", "text": f"{SECRET} in the transcript"}]
    st.transcripts[c_open] = [{"role": "assistant", "text": "the mesh is in tools/mesh.py"}]
    st.screens[c_priv] = f"{SECRET} on the screen"
    st.screens[c_open] = "$ make"
    c_gone = st.add_closed(title=f"{SECRET} closed title", engine="qwen",
                           first_prompt=f"{SECRET} closed prompt",
                           last_answer=f"{SECRET} closed answer", desc=f"{SECRET} closed desc")

    tmp = tempfile.mkdtemp()
    ledger = TaskLedger(os.path.join(tmp, "l.jsonl"))
    reactor = Reactor(ledger)
    asked = []                                   # read frames that reached the machine
    client = HarnessClient("self", mock.url, TOKEN, on_hook=reactor.feed)
    real_request = client.request
    client.request = lambda frame, timeout=12: (asked.append(frame),
                                                real_request(frame, timeout))[1]
    client.start()
    clients = {"self": client}
    store = DecisionStore(os.path.join(tmp, "d.json"))
    verbs = Verbs(World(clients, ledger), ledger, clients, Guard(autonomy="auto"),
                  decisions=store)
    _wait(lambda: client.connected and len(client.sessions) == 2 and client.closed,
          what="client state")

    def t_state():
        s = client.state()
        clean(s, "client.state()")
        row = next(x for x in s["sessions"] if x["cid"] == c_priv)
        assert row["private"] and row["title"] == PRIVATE_TITLE and row["engine"] == "qwen", row
        assert row["status"] == "blocked" and row["waiting"] and row["pid"] == "p1", row
        assert row["tasks"] == {"hi": 1, "lo": 0, "done": 0}, row
        gone = next(x for x in s["closed"] if x["cid"] == c_gone)
        assert gone["private"] and gone["title"] == PRIVATE_TITLE, gone
        other = next(x for x in s["sessions"] if x["cid"] == c_open)
        assert other["title"] == "terrain renderer" and "private" not in other, other
    check("state(): a private row keeps cid/project/status, loses all text", t_state)

    def t_lists():
        w = verbs.get_world()
        rows = [x for m in w["machines"] for p in m["projects"] for x in p["sessions"]]
        mine = next(x for x in rows if x["cid"] == c_priv)
        assert mine["private"] and mine["engine"] == "qwen" and mine["status"] == "blocked", mine
        for what, r in (("get_world", w),
                        ("get_world verbose", verbs.get_world(machine="self", verbose=True)),
                        ("get_attention", verbs.get_attention()),
                        ("sweep", verbs.sweep()),
                        ("get_pins", verbs.get_pins()),
                        ("get_warm", verbs.get_warm()),
                        ("get_irons", verbs.get_irons()),
                        ("get_closed", verbs.get_closed()),
                        ("get_closed query", verbs.get_closed(query=SECRET)),
                        ("list_tasks", verbs.list_tasks()),
                        ("open_session", verbs.open_session("self", c_priv)),
                        ("MCP world", MCPServer(verbs).call_tool("get_world", {}))):
            clean(r, what)
        assert any(i["cid"] == c_priv for i in verbs.get_attention()["items"]), \
            "the PM should still see that a private session is waiting"
        assert not verbs.get_closed(query=SECRET)["closed"]
        assert any(r["cid"] == c_gone for r in verbs.get_closed()["closed"])
    check("list verbs show it exists, never its title or text", t_lists)

    def t_reads():
        del asked[:]
        d = verbs.session_digest("self", c_priv)
        t = verbs.transcript_tail("self", c_priv)
        p = verbs.peek_screen("self", c_priv)
        for what, r in (("session_digest", d), ("transcript_tail", t), ("peek_screen", p)):
            clean(r, what)
            assert r["private"] is True and "private" in r["note"], (what, r)
        assert t["ok"] and t["events"] == [] and p["ok"] and p["text"] == "", (t, p)
        assert not asked, f"a private read was sent to the machine: {asked}"
        # the same reads on the claude session beside it still work
        assert verbs.transcript_tail("self", c_open)["events"][0]["text"].startswith("the mesh")
        assert verbs.peek_screen("self", c_open)["text"] == "$ make"
        assert verbs.session_digest("self", c_open)["last_answer"].startswith("the mesh")
    check("session_digest / transcript_tail / peek_screen: a marker, no fetch", t_reads)

    def t_find():
        r = verbs.find(SECRET)
        clean({k: v for k, v in r.items() if k != "query"}, "find")
        assert not r["matches"], r
        assert not verbs.find(f"{SECRET} in the transcript")["matches"]
        assert not verbs.find(f"{SECRET} closed")["matches"]
        assert verbs.find("mesh")["matches"], "the public session stopped being searchable"
        raw = client.search(SECRET, scope="transcript")
        clean({k: v for k, v in raw.items() if k != "q"}, "client.search")
    check("find never returns a private session's meta, closed row or transcript", t_find)

    def t_hooks():
        for cid in (c_priv, "c-not-listed-yet"):
            st.broadcast({"type": "hook", "cid": cid, "event": "Notification",
                          "busy": True, "waiting": True, "tool": None,
                          "data": {"message": f"{SECRET} needs permission"}})
            st.broadcast({"type": "hook", "cid": cid, "event": "Stop",
                          "busy": False, "waiting": False, "tool": None,
                          "data": {"last": f"{SECRET} final answer"}})
        st.broadcast({"type": "hook", "cid": c_open, "event": "Stop", "busy": False,
                      "waiting": False, "tool": None, "data": {"last": "mesh done"}})
        _wait(lambda: client.last_answer.get(c_open) == "mesh done", what="the hooks")
        clean(reactor.recent(), "the Reactor's events")
        clean(client.last_answer, "client.last_answer")
        clean(client.state(), "client.state() after hooks")
        kinds = [(e["cid"], e["kind"]) for e in reactor.recent()]
        assert (c_priv, "blocked") in kinds and (c_priv, "turn_done") in kinds, kinds
        assert any(e["cid"] == c_open and e["summary"] == "mesh done"
                   for e in reactor.recent()), reactor.recent()
        assert verbs._step_output("self", c_priv) == ("", "none")
    check("hooks: the Reactor hears that it happened, not what was said", t_hooks)

    def t_cards():
        r = verbs.present_decisions([{"machine": "self", "cid": c_priv,
                                      "question": "A private session is waiting."}])
        clean(r, "present_decisions")
        clean(store.public(store.get(r["presented"][0]["id"])), "the card")
    check("a card for a private session carries no title", t_cards)

    def t_relay():
        m = RelayMachine("box", fleet=None)       # fleet=None: any send would crash
        m._handle({"type": "sessions", "sessions": [dict(st.sessions[c_priv]),
                                                     dict(st.sessions[c_open])]})
        m._handle({"type": "closed", "closed": [dict(r) for r in st.closed]})
        m._handle({"type": "hook", "cid": c_priv, "event": "Stop",
                   "data": {"last": f"{SECRET} final answer"}})
        clean(m.state(), "RelayMachine.state()")
        clean(m.last_answer, "RelayMachine.last_answer")
        assert m.transcript_tail(c_priv)["private"] and m.screen(c_priv)["private"]
        fenced = m._fence_hook({"type": "hook", "cid": c_priv, "event": "Notification",
                                "waiting": True, "data": {"message": SECRET}})
        clean(fenced, "the hook RelayFleet hands the Reactor")
        assert fenced["waiting"] and fenced["event"] == "Notification", fenced
        m.request = lambda frame, timeout=15: {"matches": [
            {"cid": c_priv, "snippet": SECRET}, {"cid": c_open, "snippet": "mesh"},
            {"cid": "unknown", "snippet": SECRET}]}
        assert [h["cid"] for h in m.search("x")["matches"]] == [c_open]
    check("fleet mode: the relay client has the same fence", t_relay)

    client.stop()
    mock.stop()
    print()
    if failures:
        print(f"FAILED: {failures}")
        return 1
    print("PASSED: private sessions stay out of the PM")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
