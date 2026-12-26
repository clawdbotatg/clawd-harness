"""🏠 Private sessions stay out of the PM.

The PM is a cloud model. A session on a private engine (server.py
`QwenEngine.private`: no session text may leave its machine) must never have
its title, prompts, answers, transcript or screen reach it — nor Telegram, nor
the autopilot's prompts.

The fence sits in the two fleet clients (HarnessClient, RelayMachine), below
everything else in controller/: `state()` hands out scrubbed rows, hook frames
are scrubbed before the Reactor sees them, and the live reads (transcript
tail, screen, search) answer with a marker instead of asking the machine. So
World, Verbs, the autopilot, voice and the cards cannot leak what they never
hold. Writing TO a private session is not fenced.
"""

PRIVATE_ENGINES = {"qwen"}
PRIVATE_TITLE = "🏠 private session"
PRIVATE_NOTE = ("private local session — its text stays on its machine; "
                "the operator reads it in the harness")

# Allowlists, not denylists: a field the harness adds later stays hidden until
# someone decides it carries no session text.
_SESSION_KEEP = ("cid", "pid", "engine", "busy", "waiting", "status", "bg",
                 "lastActive", "promptedAt", "created", "alive", "pinned",
                 "burner", "promptCount", "wrapArmed", "wrapClosing", "wrapKill")
_CLOSED_KEEP = ("cid", "pid", "engine", "project", "created", "last_active",
                "closed_at", "reason", "resumable", "prompt_count")
_HOOK_KEEP = ("type", "cid", "event", "busy", "waiting")


def is_private(row):
    return ((row or {}).get("engine") or "claude") in PRIVATE_ENGINES


def scrub_session(s):
    """A sessions-frame row with every text field gone."""
    if not is_private(s):
        return dict(s)
    out = {k: s[k] for k in _SESSION_KEEP if k in s}
    t = s.get("tasks") or {}
    if isinstance(t, dict) and any(t.get(k) for k in ("hi", "lo", "done")):
        out["tasks"] = {k: t.get(k) or 0 for k in ("hi", "lo", "done")}   # counts, no items
    out.update(title=PRIVATE_TITLE, private=True)
    return out


def scrub_closed(r):
    """A closed-history row with every text field gone."""
    if not is_private(r):
        return dict(r)
    out = {k: r[k] for k in _CLOSED_KEEP if k in r}
    out.update(title=PRIVATE_TITLE, private=True)
    return out


class PrivateFence:
    """Mixin for the fleet clients. Needs `self.sessions` ({cid: row})."""

    def is_private_cid(self, cid):
        s = self.sessions.get(cid)
        return s is not None and is_private(s)

    def _fence_hook(self, frame):
        """The hook frame the rest of the controller may see. A session we
        have no row for yet is treated as private: its engine is unknown."""
        s = self.sessions.get(frame.get("cid"))
        if s is not None and not is_private(s):
            return frame
        out = {k: frame[k] for k in _HOOK_KEEP if k in frame}
        out["data"] = {}
        return out

    def _fence_search(self, reply):
        """Drop search hits from private (or unknown) sessions."""
        if isinstance(reply, dict) and isinstance(reply.get("matches"), list):
            reply = dict(reply, matches=[
                h for h in reply["matches"]
                if h.get("cid") in self.sessions
                and not is_private(self.sessions[h["cid"]])])
        return reply

    @staticmethod
    def _private_reply(cid, **fields):
        return {"cid": cid, "private": True, "note": PRIVATE_NOTE, **fields}
