#!/usr/bin/env python3
"""Needs-you cards: present_decisions → cards → the operator's four buttons.

Against the mock harness, end to end on the server side:
  - present_decisions makes one card per live session, with a deep link, and
    skips sessions that are gone
  - answer sends the typed text to that session; close closes it and undo
    reopens it; leave touches nothing
  - document asks the session to wrap (handoff + self-close): the card is
    `documenting` until the session is gone, then `documented`; a refusal
    from the harness leaves the card open with the reason; a wrap that never
    closes puts the card back to open with a note
  - a left-open session drops out of sweep and can't be presented again,
    until it changes or the quiet period ends
  - the PM is told the choices in front of the next turn, once
  - cards ride the thread message, hydrate with their live state, and survive
    a restart (store + threads reloaded from disk)
  - POST /api/decision works while a turn holds the chat lock
  - MCP tool + persona both carry it (the three-places rule)

Run:  python3 -m controller.test_decisions
"""
import json
import os
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import chat_server
from .decisions import DecisionStore, turn_with_cards
from .harness_client import HarnessClient
from .ledger import TaskLedger
from .mcp import MCPServer, TOOLS
from .mock_harness import MockHarness, TOKEN
from .threads import Threads
from .verbs import Guard, Verbs
from .world import World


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

    mock = MockHarness(0).start()
    # asked in plain text (not on a menu): a typed answer is the right reply
    c_ans = mock.state.add_session(title="tax export", blocked_on="CSV or PDF?")
    c_menu = mock.state.add_session(title="rm -rf?", status="blocked",
                                    waiting=True, blocked_on="Allow Bash?")
    c_close = mock.state.add_session(title="old spike", blocked_on="keep this?")
    c_leave = mock.state.add_session(title="slow refactor", blocked_on="merge now?")
    c_doc = mock.state.add_session(title="shipped feature", blocked_on="anything else?")
    c_ref = mock.state.add_session(title="autopilot run", blocked_on="stop?")
    c_stuck = mock.state.add_session(title="dirty tree", blocked_on="commit?")
    tmp = tempfile.mkdtemp()
    dpath, tpath = os.path.join(tmp, "d.json"), os.path.join(tmp, "t.json")
    ledger = TaskLedger(os.path.join(tmp, "l.jsonl"))
    client = HarnessClient("self", mock.url, TOKEN).start()
    clients = {"self": client}
    # readonly: the operator's own buttons must work even when the PM may not write
    guard = Guard(autonomy="readonly")
    store = DecisionStore(dpath)
    verbs = Verbs(World(clients, ledger), ledger, clients, guard, decisions=store)
    _wait(lambda: client.connected and len(client.sessions) == 7, what="client state")
    sess = lambda cid: next((s for s in client.state()["sessions"] if s["cid"] == cid), None)
    ids = {}

    def t_present():
        r = verbs.present_decisions([
            {"machine": "self", "cid": c_ans, "question": "CSV or PDF for the export?"},
            {"machine": "self", "cid": c_close, "question": "Still need this spike?",
             "title": "Old spike"},
            {"machine": "self", "cid": c_leave, "question": "Merge the refactor now?"},
            {"machine": "self", "cid": "nope", "question": "ghost?"},
            {"machine": "self", "cid": c_ans}])
        assert r["ok"] and len(r["presented"]) == 3, r
        assert [x["why"] for x in r["skipped"]] == [
            "no such live session (closed?)", "needs machine, cid and question"], r
        for row in r["presented"]:
            ids[row["cid"]] = row["id"]
        card = store.public(store.get(ids[c_close]))
        assert card["title"] == "Old spike" and card["state"] == "open", card
        assert card["link"]["url"].endswith(f"/s/{c_close}"), card
        assert store.public(store.get(ids[c_ans]))["title"] == "tax export"
    check("present_decisions: one card per live session, bad items skipped", t_present)

    def t_answer():
        r = verbs.decide(ids[c_ans], "answer", "   ")
        assert not r["ok"] and r["card"]["state"] == "open", r
        r = verbs.decide(ids[c_ans], "answer", "PDF please")
        assert r["ok"] and r["card"]["state"] == "answered", r
        assert r["card"]["text"] == "PDF please", r
        _wait(lambda: (sess(c_ans) or {}).get("lastAnswer") == "done: PDF please",
              what="the session to receive the text")
        again = verbs.decide(ids[c_ans], "close")
        assert not again["ok"] and again["card"]["state"] == "answered", again
        assert sess(c_ans), "a second press must not close an answered session"
    check("Custom response: the text reaches that session; one press only", t_answer)

    def t_answer_on_menu():
        # The session is on a permission menu: typed text would land in the
        # menu and its Enter could accept the highlighted "Yes".
        did = verbs.present_decisions([{"machine": "self", "cid": c_menu,
                                        "question": "Allow the delete?"}])["presented"][0]["id"]
        r = verbs.decide(did, "answer", "no, don't")
        assert not r["ok"] and r["card"]["state"] == "open", r
        assert r["error"] == "session is on a menu — open it and answer there", r
        time.sleep(0.3)
        s = sess(c_menu)
        assert s["waiting"] and not s.get("lastAnswer") and not s.get("promptCount"), s
        # off the menu, the same card takes the text
        mock.state.set_session(c_menu, waiting=False, status="idle", blocked_on="")
        _wait(lambda: not sess(c_menu)["waiting"], what="the menu to clear")
        r = verbs.decide(did, "answer", "no, don't")
        assert r["ok"] and r["card"]["state"] == "answered", r
    check("Custom response is refused while the session is on a menu", t_answer_on_menu)

    def t_close_undo():
        r = verbs.decide(ids[c_close], "close")
        assert r["ok"] and r["card"]["state"] == "closed", r
        _wait(lambda: sess(c_close) is None, what="session closed")
        _wait(lambda: any(x["cid"] == c_close for x in client.state()["closed"]),
              what="closed-history row")
        r = verbs.decide(ids[c_close], "undo")
        assert r["ok"] and r["card"]["state"] == "open" and r["card"]["reopened"], r
        new = r["card"]["cid"]
        assert new != c_close and r["card"]["link"]["url"].endswith(f"/s/{new}"), r
        _wait(lambda: sess(new) is not None, what="reopened session")
        r = verbs.decide(ids[c_close], "close")     # and it can be closed again
        assert r["ok"] and r["card"]["state"] == "closed", r
        _wait(lambda: sess(new) is None, what="session closed again")
    check("Close and ignore: closes the session; undo reopens it", t_close_undo)

    def t_leave():
        before = dict(sess(c_leave))
        r = verbs.decide(ids[c_leave], "leave")
        assert r["ok"] and r["card"]["state"] == "left", r
        time.sleep(0.3)
        assert sess(c_leave) == before, "leave open must not touch the session"
        sw = verbs.sweep()
        assert c_leave not in [i["cid"] for i in sw["items"]], sw["items"]
        assert [x["cid"] for x in sw["left_open"]] == [c_leave], sw
        att = [i["cid"] for i in verbs.get_attention()["items"]]
        assert att and c_leave not in att, att
        assert verbs.get_world()["attention_count"] == len(att), att
        # it must not use up the sweep's cap either
        assert len(verbs.sweep(max_items=len(att))["items"]) == len(att)
        r = verbs.present_decisions([{"machine": "self", "cid": c_leave,
                                      "question": "Merge the refactor now?"}])
        assert r["presented"] == [] and "leave open" in r["skipped"][0]["why"], r
    check("Leave open: session untouched, out of sweep, can't be re-raised", t_leave)

    def t_leave_ends():
        mock.state.set_session(c_leave, blocked_on="tests fail on main — fix first?")
        _wait(lambda: sess(c_leave)["blocked_on"].startswith("tests fail"), what="change")
        sw = verbs.sweep()
        assert c_leave in [i["cid"] for i in sw["items"]] and "left_open" not in sw, sw
        mock.state.set_session(c_leave, blocked_on="merge now?")
        _wait(lambda: sess(c_leave)["blocked_on"] == "merge now?", what="change back")
        assert c_leave not in [i["cid"] for i in verbs.sweep()["items"]]
        store.leave_s = 0                           # the quiet period ran out
        try:
            assert c_leave in [i["cid"] for i in verbs.sweep()["items"]]
        finally:
            store.leave_s = 3 * 24 * 3600
        r = verbs.decide(ids[c_leave], "undo")
        assert r["ok"] and r["card"]["state"] == "open", r
        assert c_leave in [i["cid"] for i in verbs.sweep()["items"]]
        verbs.decide(ids[c_leave], "leave")
    check("Leave open ends when the session changes, the period passes, or undo", t_leave_ends)

    doc = {}

    def t_document():
        r = verbs.present_decisions([
            {"machine": "self", "cid": c, "question": "Done. Close it?"}
            for c in (c_doc, c_ref, c_stuck)])
        for row in r["presented"]:
            doc[row["cid"]] = row["id"]
        r = verbs.decide(doc[c_doc], "document")
        assert r["ok"] and r["card"]["state"] == "documenting", r
        _wait(lambda: (sess(c_doc) or {}).get("wrapArmed"), what="the wrap to arm")
        assert sess(c_doc), "document must not close the session itself"
        r = verbs.decide(doc[c_doc], "status")
        assert r["ok"] and r["card"]["state"] == "documenting", r
        for a in ("close", "leave", "document"):
            again = verbs.decide(doc[c_doc], a)
            assert not again["ok"] and again["card"]["state"] == "documenting", again
        r = verbs.present_decisions([{"machine": "self", "cid": c_doc, "question": "q"}])
        assert r["presented"] == [] and "document and close" in r["skipped"][0]["why"], r
        note, told = store.note_for_pm()
        assert "document and close. It is writing" in note and "shipped feature" in note, note
        store.told([d for d in told if d in doc.values()])
        # the session finishes its handoff and closes itself
        client.close_session(c_doc)
        _wait(lambda: any(x["cid"] == c_doc for x in client.state()["closed"]),
              what="self-close")
        r = verbs.decide(doc[c_doc], "status")
        assert r["card"]["state"] == "documented", r
        assert "shipped feature" not in store.note_for_pm()[0], "told once already"
        n = len([a for a in ledger.actions if a.get("verb") == "decide"])
        verbs.decide(doc[c_doc], "status")
        assert len([a for a in ledger.actions if a.get("verb") == "decide"]) == n, \
            "status polls stay out of the audit trail"
        r = verbs.decide(doc[c_doc], "undo")
        assert r["ok"] and r["card"]["state"] == "open" and r["card"]["reopened"], r
        doc["reopened"] = r["card"]["cid"]
    check("Document and close: wraps, shows documenting, then documented; undo reopens",
          t_document)

    def t_document_refused():
        mock.state.refuse["wrap"] = "autopilot is on — turn it off first"
        try:
            r = verbs.decide(doc[c_ref], "document")
        finally:
            mock.state.refuse.pop("wrap", None)
        assert not r["ok"] and "autopilot is on" in r["error"], r
        assert r["card"]["state"] == "open", r
        r = verbs.decide(doc[c_ref], "leave")       # the other buttons still work
        assert r["ok"] and r["card"]["state"] == "left", r
    check("Document and close refused: the reason shows, the card stays usable",
          t_document_refused)

    def t_document_stuck():
        r = verbs.decide(doc[c_stuck], "document")
        assert r["card"]["state"] == "documenting", r
        _wait(lambda: (sess(c_stuck) or {}).get("wrapArmed"), what="armed")
        mock.state.set_session(c_stuck, wrapArmed=False)     # the arm lapsed
        _wait(lambda: not sess(c_stuck).get("wrapArmed"), what="lapse")
        assert verbs.decide(doc[c_stuck], "status")["card"]["state"] == "documenting", \
            "inside the grace period it is still documenting"
        store.get(doc[c_stuck])["doc_at"] -= 60
        r = verbs.decide(doc[c_stuck], "status")
        assert r["card"]["state"] == "open" and "did not finish" in r["card"]["note"], r
        note, told = store.note_for_pm()
        assert "did NOT close" in note and "dirty tree" in note, note
        store.told([d for d in told if d in doc.values()])
        assert "dirty tree" not in store.note_for_pm()[0]
        r = verbs.decide(doc[c_stuck], "close")
        assert r["ok"] and r["card"]["state"] == "closed" and not r["card"]["note"], r
        assert "closed and ignored" in store.note_for_pm()[0]   # not "did NOT close"
        store.told([doc[c_stuck]])
    check("Document and close that never closes: back to open with a note, PM told",
          t_document_stuck)

    threads = Threads(tpath)
    seen = []

    def brain(text):
        seen.append(text)
        if "check in" in text:
            verbs.present_decisions([{"machine": "self", "cid": c_ans,
                                      "question": "Ship the PDF export?"}])
        return {"reply": "cleared: nothing", "trace": []}

    def t_pm_sees_choices():
        out = turn_with_cards(threads, store, threads.current, "check in", brain)
        note = seen[-1]
        assert note.endswith("check in") and "[needs-you cards" in note, note
        assert 'answered it himself' in note and '"PDF please"' in note, note
        assert "closed and ignored" in note and "left open" in note, note
        assert len(out["cards"]) == 1 and out["cards"][0]["state"] == "open", out
        msgs = threads.messages()
        assert msgs[0] == {"who": "me", "text": "check in", "trace": []}, msgs[0]
        assert msgs[1]["cards"] == [out["cards"][0]["id"]], msgs[1]
        turn_with_cards(threads, store, threads.current, "thanks", brain)
        assert seen[-1] == "thanks", "choices are told once, not every turn"
        assert "cards" not in threads.messages()[-1], "a plain reply carries no cards"
    check("the PM's next turn is told each choice, once; cards ride the reply", t_pm_sees_choices)

    def t_change_during_a_turn():
        # a card that changes while the turn runs: the PM read the old state
        d = verbs.present_decisions([{"machine": "self", "cid": c_ans,
                                      "question": "mid-turn?"}])["presented"][0]["id"]
        store.resolve(d, "documenting", doc_at=time.time(), gone_at=0)

        def slow(text):
            assert "document and close" in text, text
            store.resolve(d, "open", doc_failed=True, note="did not finish")
            return {"reply": "ok", "trace": []}
        th = Threads(None)
        turn_with_cards(th, store, th.current, "hi", slow)
        note, told = store.note_for_pm()
        assert told == [d] and "did NOT close" in note, note
        store.resolve(d, "superseded", told=True)
    check("a card that changes during a PM turn is told on the next one",
          t_change_during_a_turn)

    def t_one_press_at_a_time():
        d = verbs.present_decisions([{"machine": "self", "cid": c_ans,
                                      "question": "twice?"}])["presented"][0]["id"]
        sent, real = [], client.send_message

        def slow_send(cid, text):
            sent.append(text)
            time.sleep(0.4)
            return True
        client.send_message = slow_send
        out = []
        try:
            ts = [threading.Thread(target=lambda t=t: out.append(verbs.decide(d, "answer", t)))
                  for t in ("one", "two")]
            for t in ts:
                t.start()
            for t in ts:
                t.join(5)
        finally:
            client.send_message = real
        assert len(sent) == 1 and sorted(r["ok"] for r in out) == [False, True], (sent, out)
        store.resolve(d, "superseded", told=True)
    check("two devices pressing one card: only one press runs", t_one_press_at_a_time)

    def t_unsynced_is_not_gone():
        d = verbs.present_decisions([{"machine": "self", "cid": c_ans,
                                      "question": "sync?"}])["presented"][0]["id"]
        store.resolve(d, "documenting", doc_at=time.time(), gone_at=time.time() - 60)
        real = client.state
        client.state = lambda: dict(real(), sessions=[], closed=[], synced=False)
        try:
            verbs.settle_decisions()
        finally:
            client.state = real
        assert store.get(d)["state"] == "documenting", store.get(d)
        store.resolve(d, "superseded", told=True)
    check("no session list yet is not 'documented and closed'", t_unsynced_is_not_gone)

    def t_supersede():
        old = threads.messages()[1]["cards"][0]
        r = verbs.present_decisions([{"machine": "self", "cid": c_ans,
                                      "question": "Ship the PDF export today?"}])
        assert store.get(old)["state"] == "superseded", store.get(old)
        ids["new"] = r["presented"][0]["id"]
    check("re-asking a session retires its older open card", t_supersede)

    def t_reload():
        store2, threads2 = DecisionStore(dpath), Threads(tpath)
        msgs = store2.hydrate(threads2.messages())
        card = msgs[1]["cards"][0]
        assert card["state"] == "superseded" and card["question"] == "Ship the PDF export?", card
        got = {c: store2.public(store2.get(i))["state"] for c, i in ids.items()}
        assert got == {c_ans: "answered", c_close: "closed", c_leave: "left",
                       "new": "open"}, got
        assert store2.get(ids[c_ans])["text"] == "PDF please"
        assert store2.left_open("self", sess(c_leave)), "leave-open survives a restart"
        assert store2.present([{"machine": "self", "cid": "x"}])[0]["id"] not in store.cards
    check("cards, choices and the typed answer survive a restart", t_reload)

    # -- the HTTP endpoint the buttons hit -------------------------------------
    class Router:
        def thread_messages(self, tid=None):
            return {"messages": store.hydrate(threads.messages(tid))}

    lock = threading.Lock()
    srv = chat_server.ThreadingHTTPServer(
        ("127.0.0.1", 0),
        chat_server.make_handler(Router(), verbs, guard, lambda: "test",
                                 turn_lock=lock))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    http_port = srv.server_address[1]

    def call(path, body=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{http_port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def t_http():
        with lock:                                   # a PM turn is in flight
            r = call("/api/decision", {"id": ids["new"], "action": "answer",
                                       "text": "yes, ship it"})
        assert r["ok"] and r["card"]["state"] == "answered", r
        _wait(lambda: sess(c_ans)["lastAnswer"] == "done: yes, ship it", what="send")
        cards = call("/api/thread/messages")["messages"][1]["cards"]
        assert cards[0]["state"] == "superseded", cards
        assert not call("/api/decision", {"id": "d999", "action": "close"})["ok"]
        assert not call("/api/decision", {"id": ids["new"], "action": "boom"})["ok"]
    check("POST /api/decision acts mid-turn; messages come back with live cards", t_http)

    def t_three_places():
        names = [n for n, _d, _s in TOOLS]
        assert "present_decisions" in names and "decide" not in names, names
        out = MCPServer(verbs).handle({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "present_decisions", "arguments": {"items": []}}})
        assert out["result"]["isError"], out
        bare = Verbs(World(clients, ledger), ledger, clients, guard)
        assert not bare.present_decisions([{"machine": "self", "cid": c_ans,
                                            "question": "q"}])["ok"]
        assert "left_open" not in bare.sweep()
        persona = (Path(__file__).parent / "prompts" / "private.md").read_text()
        assert "`present_decisions" in persona, "persona never mentions the tool"
        actions = [a for a in ledger.actions if a.get("verb") == "decide"]
        assert actions, "button presses are in the audit trail"
    check("MCP tool + persona carry it; decide is not a PM tool; presses are audited",
          t_three_places)

    srv.shutdown()
    client.stop()
    mock.stop()
    if failures:
        print(f"\nFAILED: {len(failures)} — {failures}")
        return 1
    print("\nPASSED: needs-you cards")
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
