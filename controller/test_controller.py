#!/usr/bin/env python3
"""End-to-end controller smoke: mock harness ← HarnessClient → World/Verbs.

Asserts the full read+write loop with no real claude:
  - the client materializes projects/sessions from broadcasts
  - the world snapshot nests sessions under projects with task links
  - the attention queue surfaces a blocked session with the right verb
  - write verbs honor the autonomy gate (readonly → confirm → auto)
  - assign spawns a session, kicks it off, and links it to a task in the ledger
  - answer_prompt clears a blocked session

Run:  python3 -m controller.test_controller
"""
import os
import tempfile
import time

from .harness_client import HarnessClient
from .ledger import TaskLedger
from .mock_harness import MockHarness, TOKEN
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

    # Force direct mode regardless of the machine's own controller config: a
    # `.env.controller` at the repo root (box deploy config) would otherwise
    # flip fleet_mode() on and change deep-link shapes mid-test.
    from . import config
    config.RELAY_URL = ""

    def check(name, fn):
        try:
            fn()
            print(f"  ✓ {name}")
        except Exception as e:
            print(f"  ✗ {name}: {e}")
            failures.append(name)

    mock = MockHarness(0).start()
    mock.state.add_session(title="existing work")        # c1, idle
    ledger = TaskLedger(tempfile.mktemp(suffix=".jsonl"))
    client = HarnessClient("self", mock.url, TOKEN).start()
    clients = {"self": client}
    guard = Guard(autonomy="readonly")
    world = World(clients, ledger)
    verbs = Verbs(world, ledger, clients, guard)

    _wait(lambda: client.connected and client.sessions, what="client to sync state")

    def t_snapshot():
        snap = verbs.get_world()
        m = snap["machines"][0]
        assert m["id"] == "self" and m["connected"], m
        proj = m["projects"][0]
        assert proj["pid"] == "p1", proj
        assert any(s["cid"] == "c1" for s in proj["sessions"]), proj["sessions"]
    check("world snapshot: machines→projects→sessions", t_snapshot)

    def t_open_links():
        # open_session/open_project are reads — allowed even under readonly.
        guard.autonomy = "readonly"
        r = verbs.open_session("self", "c1")
        assert r["ok"] and r["nav"] and r["pid"] == "p1", r
        assert r["path"].endswith("#/p/p1/s/c1") and r["port"], r
        assert r["url"].startswith("http") and "#/p/p1/s/c1" in r["url"], r
        rt = verbs.open_session("self", "c1", view="tty")
        assert rt["path"].endswith("#/p/p1/s/c1/tty"), rt
        rp = verbs.open_project("self", "p1")
        assert rp["ok"] and rp["nav"] and rp["path"].endswith("#/p/p1"), rp
        # unknown targets fail cleanly, no link
        assert verbs.open_session("self", "nope")["ok"] is False
        assert verbs.open_project("self", "nope")["ok"] is False
    check("open_session/open_project build deep links (read-only)", t_open_links)

    def t_fleet_links():
        # Fleet/box mode: machine-prefixed route, no token, no box-internal port —
        # the browser rebuilds host-relative against the public relay origin. And
        # the project segment is the URL-ENCODED unified projectKey (normalized
        # repo), never the machine-local pid: index.html's unifiedProjects map is
        # keyed by repo, so a pid finds no group and bounces to the projects list.
        from . import config
        saved = config.RELAY_URL
        config.RELAY_URL = "ws://127.0.0.1:8788"
        KEY = "github.com%2Fclawdbotatg%2Fdemo"
        orig_proj = dict(client.projects["p1"])
        try:
            r = verbs.open_session("self", "c1", view="tty")
            assert r["ok"] and r["path"] == f"/#/m/self/p/{KEY}/s/c1/tty", r
            assert r["port"] is None and "?t=" not in r["path"], r
            rp = verbs.open_project("self", "p1")
            assert rp["path"] == f"/#/m/self/p/{KEY}" and rp["port"] is None, rp
            # …and the key mirrors index.html projectKey() for the other kinds.
            assert verbs._norm_repo("git@github.com:O/R.git") == "github.com/o/r"
            st = client.state()["projects"][0]
            st.update(kind="local", path="/tmp/secret", repoUrl="")
            client.projects["p1"] = st
            assert verbs._project_key("self", "p1") == "local:self:/tmp/secret"
            st.update(kind="gh", path="", repoUrl="")
            client.projects["p1"] = st
            assert verbs._project_key("self", "p1") == "name:demo"
        finally:
            config.RELAY_URL = saved
            client.projects["p1"] = orig_proj
    check("fleet deep links carry the projectKey, not the pid", t_fleet_links)

    def t_readonly_blocks_write():
        r = verbs.ask("self", "c1", "hello")
        assert r["ok"] is False and r.get("blocked"), r
    check("autonomy=readonly refuses writes (proposes instead)", t_readonly_blocks_write)

    def t_confirm_gate():
        guard.autonomy = "confirm"
        r = verbs.ask("self", "c1", "hello")
        assert r["ok"] is False and r.get("needs_confirm"), r
        r2 = verbs.ask("self", "c1", "hello", confirm=True)
        assert r2["ok"] is True, r2
    check("autonomy=confirm: dry-run unless confirm=true", t_confirm_gate)

    def t_create_and_assign():
        guard.autonomy = "auto"
        task = verbs.create_task("add a README", project="p1", machine="self")["task"]
        r = verbs.assign(task["id"], "self", spawn_in="p1")
        assert r["ok"] and r["spawned"], r
        cid = r["cid"]
        # the ledger now links the spawned session to the task
        assert ledger.task_for_cid(cid) == task["id"]
        # and the world snapshot reflects the link
        _wait(lambda: any(
            s["cid"] == cid and s.get("task") == task["id"]
            for m in verbs.get_world()["machines"]
            for p in m["projects"] for s in p["sessions"]),
            what="assigned session linked in world")
    check("create_task + assign spawns a session and links it", t_create_and_assign)

    def t_assign_reports_failed_kickoff():
        # The spawn works but the goal never reaches the session (link dropped
        # in between). assign used to ignore that and answer ok:true.
        guard.autonomy = "auto"
        task = verbs.create_task("write the docs", project="p1", machine="self")["task"]
        real = client.send_message
        client.send_message = lambda cid, text: False
        try:
            r = verbs.assign(task["id"], "self", spawn_in="p1")
        finally:
            client.send_message = real
        assert r["ok"] is False and "kickoff" in r["error"], r
        assert r["linked"] is True and r["spawned"] and r["cid"], r
        assert ledger.task_for_cid(r["cid"]) == task["id"]      # link is real
        assert any("would not take the kickoff" in str(h)
                   for h in ledger.get(task["id"]).get("history", [])), ledger.get(task["id"])
        assert ledger.recent_actions(1)[0]["ok"] is False        # audited as a failure
    check("assign says so when the kickoff send fails", t_assign_reports_failed_kickoff)

    def t_status_validated():
        task = verbs.create_task("status check")["task"]
        for bad in ("in-progress", "complete", "", None):
            r = verbs.set_task_status(task["id"], bad)
            assert r["ok"] is False and "review" in r["error"], (bad, r)
        assert ledger.get(task["id"])["status"] == "open"        # untouched
        r = verbs.set_task_status(task["id"], " Review ")        # tidy, then accept
        assert r["ok"] and r["task"]["status"] == "review", r
        assert verbs.set_task_status("T-nope", "done")["ok"] is False
    check("set_task_status refuses a status outside ledger.STATUSES", t_status_validated)

    def t_projects_on_mock():
        guard.autonomy = "auto"
        assert verbs.create_project("self", "fresh thing")["ok"]
        assert verbs.clone_project("self", "https://github.com/someone/lib.git")["ok"]
        _wait(lambda: {"fresh-thing", "lib"} <= {p["name"] for p in client.state()["projects"]},
              what="created + cloned projects on the mock")
        n = len(client.state()["projects"])
        verbs.create_project("self", "fresh thing")              # same name → re-adopted
        verbs.create_project("self", "one more")
        _wait(lambda: any(p["name"] == "one-more" for p in client.state()["projects"]),
              what="a later project frame")
        assert len(client.state()["projects"]) == n + 1, client.state()["projects"]
    check("mock harness speaks createProject / addProject", t_projects_on_mock)

    def t_machines_can_arrive_mid_read():
        # Fleet mode hands World/Verbs the relay's LIVE machine dict: its reader
        # thread adds a machine while an HTTP or autopilot thread is iterating.
        live = {"self": client}

        class Arriving:
            """A client whose state() read coincides with a roster change."""
            def __getattr__(self, name):
                return getattr(client, name)

            def state(self):
                live[f"late{len(live)}"] = client
                return client.state()
        live["first"] = Arriving()
        w = World(live, ledger)
        v = Verbs(w, ledger, live, Guard(autonomy="auto"))
        for name, read in (("snapshot", w.snapshot), ("attention", w.attention),
                           ("get_world", v.get_world), ("sweep", v.sweep),
                           ("get_accounts", v.get_accounts), ("get_pins", v.get_pins),
                           ("find", lambda: v.find("existing"))):
            try:
                read()
            except RuntimeError as e:
                raise AssertionError(f"{name}: {e}")
    check("reads survive a machine joining the fleet mid-iteration",
          t_machines_can_arrive_mid_read)

    def t_attention_and_answer():
        guard.autonomy = "auto"
        # drive c1 into a blocked state via the mock's ASK? convention
        verbs.ask("self", "c1", "do the thing ASK?", confirm=True)
        _wait(lambda: any(i["cid"] == "c1" and i["kind"] == "blocked"
                          for i in verbs.get_attention()["items"]),
              what="c1 to appear blocked in attention")
        item = next(i for i in verbs.get_attention()["items"] if i["cid"] == "c1")
        assert item["sev"] == "high" and item["suggested_action"] == "answer_prompt", item
        # on a menu: text is refused (it would be typed into the menu) …
        r = verbs.ask("self", "c1", "yes go ahead", confirm=True)
        assert r["ok"] is False and r["on_menu"] and "on a menu" in r["error"], r
        tid = verbs.create_task("follow-up")["task"]["id"]
        r = verbs.assign(tid, "self", existing="c1", confirm=True)
        assert r["ok"] is False and r["on_menu"], r
        assert not ledger.get(tid).get("sessions"), "a refused assign must not link"
        time.sleep(0.3)
        assert any(i["cid"] == "c1" and i["kind"] == "blocked"
                   for i in verbs.get_attention()["items"]), "the refusal typed something"
        # … and the verb that is MEANT for menus still clears it
        verbs.answer_prompt("self", "c1", "1\r")
        _wait(lambda: all(i["cid"] != "c1" for i in verbs.get_attention()["items"]),
              what="c1 to clear from attention")
    check("attention queue surfaces a block; answer_prompt clears it", t_attention_and_answer)

    def t_sweep_sees_working():
        # A mid-turn session is neither attention nor idle — without the
        # `working` rollup a sweep-driven "how's everything?" answer reads a
        # busy fleet as a quiet one (the 2026-08-17 PM-blindness report).
        mock.state.set_session("c1", busy=True, status="working", digest="crunching")
        mock.state.broadcast(mock.state.sessions_frame())
        _wait(lambda: any(w["cid"] == "c1" and w["status"] == "working"
                          for w in verbs.sweep()["working"]),
              what="c1 to appear in sweep's working rollup")
        w = next(w for w in verbs.sweep()["working"] if w["cid"] == "c1")
        assert w["machine"] == "self" and w["digest"] == "crunching", w
        assert all(i["cid"] != "c1" for i in verbs.sweep()["idle_no_task"])
        mock.state.set_session("c1", busy=False, status="idle")
        mock.state.broadcast(mock.state.sessions_frame())
        _wait(lambda: all(w["cid"] != "c1" for w in verbs.sweep()["working"]),
              what="c1 to leave the working rollup")
    check("sweep's working rollup tracks a mid-turn session", t_sweep_sees_working)

    def t_task_for_cid():
        old = ledger.create_task("old")["id"]
        new = ledger.create_task("new")["id"]
        off = ledger.create_task("dropped")["id"]
        for t in (old, new, off):
            ledger.assign(t, "c-shared", "self")
        ledger.set_status(off, "cancelled")
        assert ledger.task_for_cid("c-shared") == new
        ledger.audit("ask", {}, {"ok": False, "error": "why not"})
        assert ledger.recent_actions(1)[0]["error"] == "why not"
    check("task_for_cid: newest live task, not a cancelled one; audit keeps the error",
          t_task_for_cid)

    def t_rate_limit():
        g = Guard(autonomy="auto", rate_per_min=3)
        v = Verbs(world, ledger, clients, g)
        oks = [v.ask("self", "c1", f"m{i}")["ok"] for i in range(5)]
        assert oks.count(True) == 3 and oks.count(False) == 2, oks
    check("rate limiter caps writes per target", t_rate_limit)

    def t_dead_socket():
        # a send while redialing used to go into the old socket and say True
        lone_mock = MockHarness(0).start()
        lone = HarnessClient("lone", lone_mock.url, TOKEN).start()
        _wait(lambda: lone.connected and lone.state()["synced"], what="lone client")
        lone_mock.stop()
        lone_mock._srv.server_close()
        lone._sock.shutdown(2)
        _wait(lambda: not lone.connected, what="the disconnect")
        assert lone.send_message("c1", "hi") is False and lone._wfile is None
        lone.stop()
    check("a send while the link is down is not reported as sent", t_dead_socket)

    client.stop()
    mock.stop()
    print()
    if failures:
        print(f"FAILED: {failures}")
        return 1
    print("PASSED: controller read+write loop end-to-end")
    return 0


if __name__ == "__main__":
    import os
    import sys
    rc = main()
    sys.stdout.flush()
    os._exit(rc)        # skip interpreter finalize — daemon WS threads race the buffered writer
