"""A mock harness: a minimal WS server speaking docs/WS-PROTOCOL.md.

Lets the controller be tested end-to-end with no real `claude` — same trick as
fleet/fleet_proxy_smoke.py, but richer: it carries the reading-phase session meta
(status/digest/blocked_on), supports new/send/input/close, broadcasts `sessions`
on every change, and can be scripted into a blocked state to exercise the
attention queue. Importable from tests; `MockHarness(port).start()`.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler
from socketserver import TCPServer, ThreadingMixIn
from urllib.parse import urlparse, parse_qs

from .wsclient import ws_send, ws_read_message, server_accept_headers

TOKEN = "mocktoken"


class _State:
    def __init__(self):
        self.lock = threading.RLock()
        # repoUrl matters: fleet deep links key on the normalized repo (the
        # unified projectKey), not the machine-local pid — see verbs._project_key.
        self.projects = {"p1": {"pid": "p1", "name": "demo", "status": "ready",
                                "repoUrl": "https://github.com/clawdbotatg/demo.git",
                                "kind": "gh",
                                "sessionCount": 0, "busyCount": 0, "waitingCount": 0,
                                "pinned": False}}
        self.sessions = {}
        self.conns = []          # (wfile, lock)
        self._n = 0
        # scripted read-query material: cid -> [slim events] / screen string
        self.transcripts = {}
        self.screens = {}
        # frame types the mock should IGNORE (simulates an old harness that
        # predates them — the client must time out gracefully)
        self.ignore_frames = set()
        # frame type -> reason: answer that frame with the real harness's
        # refusal `error` frame instead of doing it (tests set this)
        self.refuse = {}
        # 🔥 direct-mode irons (members are pids) + 🗃️ closed-session history
        self.irons = []
        self.closed = []

    def irons_frame(self):
        with self.lock:
            return {"type": "irons",
                    "irons": sorted((dict(i) for i in self.irons),
                                    key=lambda i: i.get("rank") or 0)}

    def closed_frame(self):
        with self.lock:
            return {"type": "closed", "closed": [dict(r) for r in self.closed]}

    def add_closed(self, pid="p1", **kw):
        """File a closed-history row (newest first), shaped like server.py's
        _closed_row."""
        with self.lock:
            self._n += 1
            cid = f"c{self._n}"
            row = {"cid": cid, "engine": "claude", "pid": pid,
                   "project": (self.projects.get(pid) or {}).get("name", ""),
                   "session_id": f"s{cid}", "title": f"session {cid}", "desc": "",
                   "account": "", "prompt_count": 3, "first_prompt": "",
                   "created": 0, "last_active": 0, "closed_at": 0,
                   "reason": "closed", "last_answer": "", "resumable": True}
            row.update({k: v for k, v in kw.items() if k in row})
            self.closed.insert(0, row)
        self.broadcast(self.closed_frame())
        return cid

    def add_session(self, pid="p1", **kw):
        with self.lock:
            self._n += 1
            cid = f"c{self._n}"
            s = {"cid": cid, "pid": pid, "title": kw.get("title", f"session {cid}"),
                 "desc": "", "named": False, "busy": False, "waiting": False,
                 "tool": None, "status": "idle", "digest": "", "blocked_on": "",
                 "sessionId": f"s{cid}", "promptCount": 0, "lastActive": 0,
                 "promptedAt": 0,
                 "created": 0, "alive": True,
                 # engine layer + pin board fields (docs/WS-PROTOCOL.md sessionMeta)
                 "engine": "claude", "pinned": 0.0, "testHint": "",
                 "lastAnswer": "", "bg": ""}
            s.update({k: v for k, v in kw.items() if k in s})
            self.sessions[cid] = s
        return cid

    def set_session(self, cid, **kw):
        with self.lock:
            if cid in self.sessions:
                self.sessions[cid].update(kw)
        self.broadcast(self.sessions_frame())

    def sessions_frame(self):
        with self.lock:
            return {"type": "sessions", "current": None,
                    "sessions": [dict(s) for s in self.sessions.values()]}

    def projects_frame(self):
        with self.lock:
            return {"type": "projects", "boot": "mockboot",
                    "projects": [dict(p) for p in self.projects.values()]}

    def accounts_frame(self):
        """A plausible `accounts` frame — one hot pool, one cool, plus codex.
        Rows carry every key server.py's Account.meta() sends. `alpha-old` is a
        dead second login into alpha's org: labels are folders, not plans, and
        get_accounts has to collapse them by orgUuid."""
        def acct(name, org, org_name, pct, resets, **kw):
            row = {"name": name, "email": f"{name[0]}@x", "fable": True,
                   "routable": True, "orgUuid": org, "orgName": org_name,
                   "tier": "default_claude_max_20x", "status": "ready",
                   "active": False, "usagePct": pct,
                   "headroom": None if pct is None else round(100 - pct, 1),
                   "windows": ([] if pct is None else
                               [{"key": "w", "label": "weekly", "used": pct,
                                 "resets": resets}]),
                   "checkedAt": 0, "walledUntil": 0, "wallKind": "",
                   "wallModel": "",
                   "error": "", "loginExpiresAt": None, "token": False,
                   "configDir": f"/mock/accounts/{name}"}
            row.update(kw)
            return row
        return {"type": "accounts", "active": "alpha", "auto": True,
                "best": "beta",
                "accounts": [
                    acct("alpha", "org-a", "Alpha Co", 91.0,
                         "2026-08-12T00:00:00Z", active=True),
                    acct("beta", "org-b", "Beta Co", 12.0,
                         "2026-08-10T00:00:00Z"),
                    acct("alpha-old", "org-a", "Alpha Co", None, "",
                         status="needs-login")],
                "codex": {"engine": "codex", "status": "ready", "plan": "pro",
                          "pct": 40.0, "limitReached": ""}}

    def register(self, wfile, lock):
        with self.lock:
            self.conns.append((wfile, lock))

    def unregister(self, wfile, lock):
        with self.lock:
            try:
                self.conns.remove((wfile, lock))
            except ValueError:
                pass

    def broadcast(self, obj):
        with self.lock:
            conns = list(self.conns)
        for wf, lk in conns:
            try:
                ws_send(wf, lk, json.dumps(obj), opcode=0x1)
            except Exception:
                self.unregister(wf, lk)


def _make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            if urlparse(self.path).path != "/ws" or q.get("t", [""])[0] != TOKEN:
                return self.send_error(403, "bad token")
            key = self.headers.get("Sec-WebSocket-Key", "")
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", server_accept_headers(key))
            self.end_headers()
            self.close_connection = True
            lock = threading.Lock()

            def j(obj):
                ws_send(self.wfile, lock, json.dumps(obj), opcode=0x1)

            state.register(self.wfile, lock)
            j(state.projects_frame())
            j(state.sessions_frame())
            j(state.accounts_frame())
            try:
                while True:
                    msg = ws_read_message(self.rfile)
                    if msg is None:
                        break
                    kind, data = msg
                    if kind == "close":
                        break
                    if kind == "ping":
                        ws_send(self.wfile, lock, data, opcode=0xA)
                        continue
                    if kind == "pong" or kind == 0x2:
                        continue
                    try:
                        f = json.loads(data.decode())
                    except Exception:
                        continue
                    self._dispatch(f, j)
            finally:
                state.unregister(self.wfile, lock)

        def _dispatch(self, f, j):
            t = f.get("type")
            if t in state.ignore_frames:
                return
            why = state.refuse.get(t)
            if t in ("wrap", "check") and not why and f.get("cid") not in state.sessions:
                why = "no such session"
            if why:
                # the shapes server.py sends (docs/WS-PROTOCOL.md `error`)
                cid = f.get("cid")
                if t == "wrap":
                    j({"type": "error", "cid": cid, "error": "wrap: " + why})
                elif t == "check":
                    j({"type": "error", "cid": cid, "check": cid,
                       "error": "can't double-check: " + why})
                elif t == "addLocalProject" and why == "missing":
                    j({"type": "localProjectMissing", "path": f.get("path")})
                else:
                    j({"type": "error", "error": f"{t}: {why}"})
                return
            if t == "search":
                ql = (f.get("q") or "").lower()
                matches = []
                with state.lock:
                    sessions = [dict(s) for s in state.sessions.values()]
                for s in sessions:
                    for where in ("title", "desc", "digest", "blocked_on"):
                        v = s.get(where) or ""
                        if ql and ql in v.lower():
                            matches.append({"cid": s["cid"], "pid": s["pid"],
                                            "title": s["title"], "where": where,
                                            "snippet": v[:160],
                                            "lastActive": s.get("lastActive", 0)})
                            break
                    else:
                        for ev in state.transcripts.get(s["cid"], []):
                            txt = ev.get("text") or ""
                            if ql and ql in txt.lower():
                                matches.append({"cid": s["cid"], "pid": s["pid"],
                                                "title": s["title"],
                                                "where": "transcript",
                                                "snippet": txt[:160],
                                                "lastActive": s.get("lastActive", 0)})
                                break
                j({"type": "searchResult", "id": f.get("id"), "q": f.get("q"),
                   "matches": matches[:int(f.get("limit") or 20)],
                   "scanned": len(sessions), "truncated": False})
                return
            if t == "transcriptTail":
                cid = f.get("cid")
                if cid not in state.sessions:
                    j({"type": "transcriptTailResult", "id": f.get("id"),
                       "cid": cid, "error": f"no such session: {cid}"})
                    return
                # same clamps + per-field cut as server.py tail_events
                n = max(1, min(int(f.get("n") or 30), 50))
                chars = max(40, min(int(f.get("chars") or 400), 2000))
                evs = []
                for ev in state.transcripts.get(cid, [])[-n:]:
                    ev = dict(ev)
                    if isinstance(ev.get("text"), str):
                        ev["text"] = ev["text"][:chars]
                    if ev.get("tools"):
                        ev["tools"] = [{"name": tu.get("name"),
                                        "input": str(tu.get("input"))[:chars]}
                                       for tu in ev["tools"][:8]]
                    if ev.get("results"):
                        ev["results"] = [str(r)[:chars] for r in ev["results"][:8]]
                    evs.append(ev)
                j({"type": "transcriptTailResult", "id": f.get("id"),
                   "cid": cid, "events": evs})
                return
            if t == "screen":
                cid = f.get("cid")
                j({"type": "screenResult", "id": f.get("id"), "cid": cid,
                   "text": state.screens.get(cid, ""), "cols": 80, "rows": 24})
                return
            if t == "list":
                j(state.projects_frame())
                j(state.sessions_frame())
                j(state.irons_frame())        # the real harness: irons, todos, closed
                j(state.closed_frame())
                j(state.accounts_frame())
            elif t == "reopen":
                cid = f.get("cid")
                with state.lock:
                    row = next((r for r in state.closed if r["cid"] == cid), None)
                if not row or row["pid"] not in state.projects:
                    j({"type": "error", "cid": cid,
                       "error": "can't reopen: its project is gone"})
                    return
                new = state.add_session(row["pid"], title=row["title"],
                                        engine=row["engine"])
                with state.lock:
                    state.closed = [r for r in state.closed if r["cid"] != cid]
                j({"type": "focus", "cid": new})
                state.broadcast(state.sessions_frame())
                state.broadcast(state.closed_frame())
            elif t == "new":
                # unknown engine falls back to claude, exactly as the harness does
                eng = f.get("engine") or "claude"
                cid = state.add_session(f.get("pid", "p1"),
                                        engine=eng if eng in ("claude", "codex")
                                        else "claude")
                j({"type": "focus", "cid": cid})
                state.broadcast(state.sessions_frame())
            elif t == "check":
                # 🔍 double-check = arm + the brief turn, then a reviewer session
                # of the OTHER engine appears with checkOf = the source
                cid = f.get("cid")
                src = state.sessions.get(cid) or {}
                other = "claude" if src.get("engine") == "codex" else "codex"
                state.set_session(cid, checkArmed=True, busy=True, status="working")
                state.set_session(cid, checkArmed=False, busy=False, status="idle",
                                  lastAnswer="brief written to REVIEW-20260914-120000.md")
                rev = state.add_session(f.get("pid") or src.get("pid", "p1"), engine=other,
                                        title="\U0001f50d " + src.get("title", "session"))
                state.set_session(rev, checkOf=cid, desc="double-checking")
                state.broadcast(state.sessions_frame())
                # …and the loop closes: the reviewer's verdict goes back to the
                # source, which is prompted to act on it (check_back)
                state.set_session(rev, busy=False, status="idle",
                                  lastAnswer="1. [nit] fine\nTLDR: no real issues",
                                  desc="reviewed \u2192 findings sent back to " + src.get("title", "session"))
                state.set_session(cid, busy=True, status="working",
                                  lastPrompt="act on the review")
                state.broadcast(state.sessions_frame())
            elif t == "pin":
                cid, on = f.get("cid"), f.get("on", True)
                state.set_session(cid, pinned=(1.0 if on else 0.0),
                                  testHint=("go verify it by hand" if on else ""))
            elif t in ("createProject", "addProject"):
                # create = a new repo under the owner; add = clone one. Both
                # re-adopt a project of the same name instead of duplicating it.
                if t == "createProject":
                    nm = (f.get("name") or "").strip().replace(" ", "-") or "project"
                    url = f"https://github.com/clawdbotatg/{nm}"
                else:
                    url = (f.get("repoUrl") or "").rstrip("/")
                    nm = url.split("/")[-1].removesuffix(".git") or "project"
                with state.lock:
                    if not any(p["name"] == nm for p in state.projects.values()):
                        pid = f"G{len(state.projects) + 1}"
                        state.projects[pid] = {
                            "pid": pid, "name": nm, "path": f"/mock/projects/{nm}",
                            "repoUrl": url, "kind": "gh", "status": "ready",
                            "sessionCount": 0, "busyCount": 0, "waitingCount": 0,
                            "pinned": False}
                state.broadcast(state.projects_frame())
            elif t == "addExternalProject":
                url = (f.get("repoUrl") or "").rstrip("/")
                with state.lock:
                    n = len(state.projects) + 1
                    pid = f"X{n}"
                    nm = url.split("/")[-1] or pid
                    state.projects[pid] = {
                        "pid": pid, "name": nm, "path": f"/mock/projects/{nm}",
                        "repoUrl": f"https://github.com/clawdbotatg/{nm}",
                        "upstream": url, "defaultBranch": "main",
                        "kind": "external", "status": "ready", "sessionCount": 0,
                        "busyCount": 0, "waitingCount": 0, "pinned": False}
                state.broadcast(state.projects_frame())
            elif t == "addLocalProject":
                path = f.get("path") or ""
                with state.lock:
                    n = len(state.projects) + 1
                    pid = f"L{n}"
                    state.projects[pid] = {
                        "pid": pid, "name": path.rstrip("/").split("/")[-1] or pid,
                        "path": path, "repoUrl": "", "kind": "local",
                        "status": "ready", "sessionCount": 0, "busyCount": 0,
                        "waitingCount": 0, "pinned": False}
                state.broadcast(state.projects_frame())
            elif t == "removeProject":
                pid = f.get("pid")
                with state.lock:
                    proj = state.projects.get(pid)
                    if proj and proj.get("kind") == "local":
                        state.projects.pop(pid, None)
                        for cid in [c for c, s in state.sessions.items()
                                    if s.get("pid") == pid]:
                            state.sessions.pop(cid, None)
                state.broadcast(state.projects_frame())
                state.broadcast(state.sessions_frame())
            elif t == "subscribe":
                cid = f.get("cid")
                j({"type": "hello", "cid": cid, "pid": "p1", "sessionId": f"s{cid}",
                   "title": "demo", "workdir": "/x", "busy": False, "waiting": False,
                   "tool": None, "cols": 80, "rows": 24})
            elif t in ("send", "wrap"):      # 📑 wrap = arm + a send (the arm is server-internal)
                cid = f.get("cid")
                text = f.get("text", "")
                state.set_session(cid, busy=True, status="working", promptCount=1,
                                  **({"wrapArmed": True} if t == "wrap" else {}))
                state.broadcast({"type": "hook", "cid": cid, "event": "UserPromptSubmit",
                                 "busy": True, "waiting": False, "tool": None,
                                 "data": {"prompt": text}})
                # A prompt containing ASK? simulates the session ending blocked.
                if "ASK?" in text:
                    state.set_session(cid, busy=False, waiting=True, status="blocked",
                                      blocked_on="which option?", digest="awaiting a decision")
                    state.broadcast({"type": "hook", "cid": cid, "event": "Notification",
                                     "busy": True, "waiting": True, "tool": None,
                                     "data": {"message": "needs your input"}})
                else:
                    state.set_session(cid, busy=False, status="idle",
                                      digest=f"handled: {text[:30]}",
                                      lastAnswer=f"done: {text}")
                    state.broadcast({"type": "hook", "cid": cid, "event": "Stop",
                                     "busy": False, "waiting": False, "tool": None,
                                     "data": {"last": f"done: {text}"}})
            elif t == "input":
                # answering a waiting prompt clears the block
                cid = f.get("cid")
                state.set_session(cid, waiting=False, status="idle", blocked_on="")
                state.broadcast({"type": "hook", "cid": cid, "event": "Stop",
                                 "busy": False, "waiting": False, "tool": None,
                                 "data": {"last": "proceeding"}})
            elif t == "close":
                cid = f.get("cid")
                with state.lock:
                    gone = state.sessions.pop(cid, None)
                    if gone:      # the real harness files a 🗃️ closed row, same cid
                        state.closed.insert(0, {
                            "cid": cid, "engine": gone["engine"], "pid": gone["pid"],
                            "project": (state.projects.get(gone["pid"]) or {}).get("name", ""),
                            "session_id": gone["sessionId"], "title": gone["title"],
                            "desc": "", "account": "", "prompt_count": gone["promptCount"],
                            "first_prompt": "", "created": 0, "last_active": 0,
                            "closed_at": 0, "reason": "closed", "last_answer": "",
                            "resumable": True})
                state.broadcast(state.sessions_frame())
                state.broadcast(state.closed_frame())
                j({"type": "exit", "cid": cid})

    return Handler


class ThreadingHTTPServer(ThreadingMixIn, TCPServer):
    daemon_threads = True
    allow_reuse_address = True


class MockHarness:
    def __init__(self, port):
        self.port = port
        self.state = _State()
        self._srv = None

    def start(self):
        self._srv = ThreadingHTTPServer(("127.0.0.1", self.port), _make_handler(self.state))
        self.port = self._srv.server_address[1]      # port 0 = any free port
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self._srv:
            self._srv.shutdown()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}"
