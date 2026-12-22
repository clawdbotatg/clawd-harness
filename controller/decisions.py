"""Needs-you cards — the PM's "needs you" list as things the operator can tap.

The PM calls `present_decisions(items)` instead of writing the list as prose.
Each item becomes a **card** stored here. The chat UI draws one card per
session with four buttons, and the buttons act straight through the
controller (`Verbs.decide`) — no PM turn:

  answer   → the typed text is sent to that session
  close    → the session is closed (closed history; undo = reopen)
  document → 📑 wrap: the session writes its local HANDOFF-<stamp>.md and
             closes itself. That takes a turn or two, so the card is
             `documenting` until the session is gone, then `documented`.
             If the session never closes, the card goes back to `open` with a
             `note` saying so.
  leave    → nothing happens to the session; the card is acknowledged and the
             session stays out of sweeps for LEAVE_S, or until it changes

A card's `state` is one of: open | answered | closed | documenting |
documented | left | superseded.
Cards are a plain JSON file, like the threads file. A thread message keeps
only card ids (`cards`); `hydrate` swaps them for the live card when the UI
reads the transcript, so a resolved card still shows what was chosen after a
reload.

The PM learns the choices two ways: `note_for_pm()` is put in front of the
next operator turn, and `sweep` / `present_decisions` drop left-open sessions
on the server, so a forgetful model still can't re-raise them.
"""
import json
import os
import threading
import time

LEAVE_S = 3 * 24 * 3600          # how long "leave open" keeps a session quiet
KEEP = 400                       # cards kept on disk (oldest dropped)
DOC_GRACE_S = 20                 # a wrap's arm shows in the roster well inside this
DOC_TTL_S = 1800 + 120           # the harness's WRAP_TTL_S, plus slack
_PUBLIC = ("id", "machine", "cid", "title", "question", "link", "state",
           "text", "at", "resolved_at", "reopened", "note")


def fingerprint(s):
    """What "the session's state changed" means for a left-open card: the
    operator prompted it again, or what it is blocked on changed."""
    if not s:
        return ""
    blocked = s.get("status") == "blocked" or bool(s.get("waiting"))
    return "|".join([str(s.get("promptedAt") or 0), "b" if blocked else "",
                     (s.get("blocked_on") or "").strip()])


def _ago(secs):
    secs = max(0, int(secs))
    if secs < 3600:
        return f"{max(1, secs // 60)} min"
    if secs < 86400:
        return f"{secs // 3600} h"
    return f"{secs // 86400} d"


class DecisionStore:
    def __init__(self, path=None, leave_s=LEAVE_S):
        self.path = path
        self.leave_s = leave_s
        self._lock = threading.RLock()
        self.cards = {}          # id -> card
        self.order = []          # ids, oldest first
        self._seq = 0
        self._claimed = set()    # ids with a button press being carried out
        self._load()

    # -- presenting ------------------------------------------------------------
    def present(self, items):
        """items: [{machine, cid, pid, title, question, link}] (already checked
        against the world). An older open card for the same session is marked
        superseded, so one session never has two live cards."""
        out = []
        now = time.time()
        with self._lock:
            for it in items:
                for c in self.cards.values():
                    if (c["state"] == "open" and c["machine"] == it["machine"]
                            and c["cid"] == it["cid"]):
                        c["state"] = "superseded"
                        c["resolved_at"] = now
                self._seq += 1
                did = f"d{self._seq}"
                card = {"id": did, "seq": self._seq, "machine": it["machine"],
                        "cid": it["cid"], "pid": it.get("pid"),
                        "title": it.get("title") or it["cid"],
                        "question": it.get("question") or "",
                        "link": it.get("link") or {}, "state": "open",
                        "text": "", "at": now, "resolved_at": None,
                        "fp": "", "told": False, "reopened": False}
                self.cards[did] = card
                self.order.append(did)
                out.append(card)
            for did in self.order[:-KEEP]:
                self.cards.pop(did, None)
            self.order = self.order[-KEEP:]
            self.persist()
        return [self.public(c) for c in out]

    def mark(self):
        """A marker to pass to `since` — taken before a PM turn starts."""
        with self._lock:
            return self._seq

    def since(self, mark):
        """Ids of the cards presented after `mark` (i.e. during that turn)."""
        with self._lock:
            return [d for d in self.order if self.cards[d]["seq"] > mark]

    # -- reading ---------------------------------------------------------------
    def get(self, did):
        with self._lock:
            return self.cards.get(did)

    @staticmethod
    def public(card):
        return {k: card.get(k) for k in _PUBLIC}

    def hydrate(self, messages):
        """Thread messages with card ids → the same messages with live cards."""
        out = []
        with self._lock:
            for m in messages:
                ids = m.get("cards")
                if ids:
                    m = dict(m)
                    m["cards"] = [self.public(self.cards[d]) for d in ids
                                  if d in self.cards]
                out.append(m)
        return out

    def cards_for(self, ids):
        with self._lock:
            return [self.public(self.cards[d]) for d in ids if d in self.cards]

    # -- resolving -------------------------------------------------------------
    def claim(self, did):
        """Take a card for one button press; False if another press (a second
        device, a second tap) is still being carried out."""
        with self._lock:
            if did in self._claimed:
                return False
            self._claimed.add(did)
            return True

    def release(self, did):
        with self._lock:
            self._claimed.discard(did)

    def resolve(self, did, state, **fields):
        with self._lock:
            c = self.cards.get(did)
            if c is None:
                return None
            c["state"] = state
            c["resolved_at"] = None if state == "open" else time.time()
            c["told"] = c["noted"] = c["doc_failed"] = False
            c["note"] = ""
            c.update(fields)
            self.persist()
            return self.public(c)

    def documenting(self, machine=None, cid=None):
        """Cards whose session is writing its handoff right now (all of them,
        or the one for this session)."""
        with self._lock:
            return [c for c in self.cards.values()
                    if c["state"] == "documenting"
                    and (machine is None
                         or (c["machine"] == machine and c["cid"] == cid))]

    # -- "leave open" suppression ----------------------------------------------
    def left_open(self, machine, session):
        """The left-open card that still keeps this session quiet, or None.
        It stops counting once LEAVE_S passes or the session's fingerprint
        moves (he prompted it, or it is blocked on something new)."""
        now = time.time()
        fp = fingerprint(session)
        with self._lock:
            for did in reversed(self.order):
                c = self.cards[did]
                if (c["state"] == "left" and c["machine"] == machine
                        and c["cid"] == session.get("cid")):
                    if now - (c["resolved_at"] or 0) > self.leave_s:
                        return None
                    return c if c.get("fp") == fp else None
        return None

    def quiet_row(self, card):
        left = self.leave_s - (time.time() - (card["resolved_at"] or 0))
        return {"machine": card["machine"], "cid": card["cid"],
                "title": card["title"], "quiet_for": _ago(left)}

    # -- what the PM is told ---------------------------------------------------
    def note_for_pm(self):
        """(text, ids) — the operator's card choices the PM has not seen yet.
        Call `told(ids)` once the turn that carried the text has run. `noted`
        marks the state the text describes: a turn takes minutes, and a card
        that changes meanwhile (resolve clears it) must be told again."""
        lines, ids = [], []
        with self._lock:
            for did in self.order:
                c = self.cards[did]
                if c["told"] or c["state"] == "superseded":
                    continue
                if c["state"] == "open" and not c.get("doc_failed"):
                    continue
                who = f'"{c["title"]}" ({c["machine"]}/{c["cid"]})'
                if c["state"] == "open":
                    lines.append(f"- {who}: he chose document and close, but "
                                 f"the session did NOT close. It is still "
                                 f"open and probably has something to say: "
                                 f"read its transcript_tail and tell him.")
                elif c["state"] == "documenting":
                    lines.append(f"- {who}: document and close. It is writing "
                                 f"its handoff (HANDOFF-*.md) now and will "
                                 f"close itself. Leave it alone; do not send "
                                 f"it anything and do not raise it again.")
                elif c["state"] == "documented":
                    lines.append(f"- {who}: documented and closed. It wrote "
                                 f"its handoff and closed itself; do not "
                                 f"raise it again.")
                if c["state"] == "answered":
                    lines.append(f'- {who}: he answered it himself. Sent to '
                                 f'the session: "{c["text"][:300]}"')
                elif c["state"] == "closed":
                    lines.append(f"- {who}: closed and ignored. The session is "
                                 f"gone; do not raise it again.")
                elif c["state"] == "left":
                    lines.append(f"- {who}: left open. He will get to it. Do "
                                 f"not raise it again unless the session changes.")
                c["noted"] = True
                ids.append(did)
        if not lines:
            return "", []
        return ("[needs-you cards: what the operator chose since your last "
                "turn. These are done; do not ask about them again.]\n"
                + "\n".join(lines)), ids

    def told(self, ids):
        with self._lock:
            for did in ids:
                if did in self.cards and self.cards[did].get("noted"):
                    self.cards[did]["told"] = True
                    self.cards[did]["doc_failed"] = False
            if ids:
                self.persist()

    @staticmethod
    def as_text(cards):
        """Plain list for front-ends that cannot draw cards (Telegram)."""
        return "\n".join(
            f"• {c['title']} — {c['question']} {(c.get('link') or {}).get('url', '')}".strip()
            for c in cards)

    # -- persistence -----------------------------------------------------------
    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for c in data.get("cards", []):
            if c.get("id"):
                self.cards[c["id"]] = c
                self.order.append(c["id"])
                self._seq = max(self._seq, int(c.get("seq") or 0))
        self._seq = max(self._seq, int(data.get("seq", 0) or 0))

    def persist(self):
        if not self.path:
            return
        with self._lock:
            blob = json.dumps({"seq": self._seq,
                               "cards": [self.cards[d] for d in self.order]})
            tmp = self.path + ".tmp"
            try:
                with open(tmp, "w") as f:
                    f.write(blob)
                os.replace(tmp, self.path)
            except OSError:
                pass


def turn_with_cards(threads, decisions, tid, text, run):
    """One operator turn, with cards. `run(text) -> {reply, trace}` is the
    brain. The user turn is recorded BEFORE the brain runs (a turn takes
    minutes; a transcript fetch in that window must already show the prompt).
    The brain gets the operator's earlier card choices in front of his
    message; the recorded transcript does not. Cards presented during the turn
    are attached to the reply by id and returned live as `cards`."""
    threads.record("me", text, tid=tid)
    threads.persist()
    note, told = decisions.note_for_pm()
    mark = decisions.mark()
    out = run(f"{note}\n\n{text}" if note else text)
    reply = out.get("reply", "")
    if not reply.startswith("⚠️"):           # a dead turn never read the note
        decisions.told(told)
    ids = decisions.since(mark)
    threads.record("bot", reply, out.get("trace"), tid=tid, cards=ids)
    threads.persist()
    if ids:
        out["cards"] = decisions.cards_for(ids)
    return out
