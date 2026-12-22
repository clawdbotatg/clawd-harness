"""The autopilot — the PM works when the operator isn't talking to it.

Before this, the brain only thought when spoken to: the Reactor saw a session
go blocked and pinged Telegram, and the ledger's tasks sat in `in_progress`
forever with nothing following up. The autopilot closes both gaps by turning
Reactor events into **budgeted PM turns**:

  blocked (rising edge)      → a TRIAGE turn: read the evidence, clear it if
                               trivial (per the persona's sweep protocol),
                               else escalate with a concrete question.
  turn_done on a task-linked → a VERIFY turn: judge the work against the
  session                      task's acceptance; set review / nudge once /
                               escalate. (The Phase-3 TODO, finally closed.)
  turn_done on a PIPELINE    → advance it: record that step's answer and run
  step                         the next one. **Not** a PM turn — it's a direct
                               verbs.advance_pipeline call, so a long chain
                               costs zero tokens and can't be hallucinated. It
                               also can't be an LLM turn: the verify prompt is
                               forbidden from spawning, and a pipeline's whole
                               job is to spawn the next step.

Pipelines also get a **settle sweep**, because the Stop hook is not a promise:
a codex session on a box running two harnesses can lose its turn signal outright
(one shared hooks file — docs/CODEX-ENGINE.md), and any missed frame would wedge
a chain forever. Every few seconds each running step's answer is read; an
answer that is non-empty, different from what was in that session before the
step started, and unchanged for `pipeline_idle_s` advances the chain anyway.
A step whose session has vanished is force-closed rather than left running.

Escalations don't spam the phone: the `escalate` verb queues items here and a
window flush sends ONE batched digest ("cleared 2, need you on 3"), with
urgency="now" reserved for immediate pushes.

Runaway guards, because an event-driven agent with write verbs is a loop
hazard: per-session and per-task cooldowns; **own-action suppression** (an
event on a cid the PM itself just wrote to is its own echo — skipped);
hourly + daily turn budgets with a hard stop; paused entirely under
autonomy=readonly; a persisted runtime kill switch (POST /api/autopilot).
A `blocked` that gets no triage turn for any of those reasons still sends the
plain "⏳ needs you" ping — the autopilot only replaces it by actually acting.
Every decision is visible: turns are recorded into a dedicated "🤖 autopilot"
chat thread and [auto] journal lines.
"""
import collections
import json
import os
import threading
import time

from .agent import EMPTY_TURN_FALLBACK
from .verbs import out_hash as _hash


# With no push channel, keep at most this many undelivered escalations.
UNDELIVERED_MAX = 50

class Autopilot:
    def __init__(self, run_pm, verbs, ledger, guard, notify=None,
                 enabled=True, toggle_path=None,
                 cooldown_s=300, verify_cooldown_s=900, own_action_s=120,
                 max_per_hour=10, max_per_day=60, digest_window_s=900,
                 verify_max_per_task=5, pipeline_idle_s=120,
                 pipeline_sweep_s=20, escalations_path=None):
        self.run_pm = run_pm            # callable(kind, prompt) -> reply (serialized upstream)
        self.verbs = verbs
        self.ledger = ledger
        self.guard = guard
        self.notify = notify or (lambda text: None)
        # No push channel (Telegram unset): escalations can't be delivered,
        # so they are kept for /api/autopilot instead of being thrown away.
        self.has_channel = notify is not None
        self.toggle_path = toggle_path
        self.enabled = self._load_toggle(enabled)
        self.cooldown_s = cooldown_s
        self.verify_cooldown_s = verify_cooldown_s
        self.own_action_s = own_action_s
        self.max_per_hour = max_per_hour
        self.max_per_day = max_per_day
        self.digest_window_s = digest_window_s
        self.verify_max_per_task = verify_max_per_task
        self.pipeline_idle_s = pipeline_idle_s
        self.pipeline_sweep_s = pipeline_sweep_s

        self._q = collections.deque()
        self._q_keys = set()             # dedupe (kind, cid) while pending
        self._wake = threading.Event()
        self._stop = False
        self._turns = collections.deque()          # timestamps of auto turns
        self._budget_notified = 0.0
        self._last_turn_for = {}                    # cid -> ts (triage cooldown)
        self._last_verify = {}                      # task_id -> ts
        self._verify_count = collections.Counter()  # task_id -> auto turns spent
        self._pipe_settle = {}                      # (tid,n) -> (out_hash, first_seen)
        self._pipe_sweep_at = 0.0
        self.escalations_path = escalations_path
        self.escalations = self._load_escalations()  # pending digest items
        self._esc_lock = threading.Lock()
        self.recent = collections.deque(maxlen=40)  # (t, kind, target, note) for /api
        self.lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------------
    def start(self):
        threading.Thread(target=self._worker, daemon=True, name="autopilot").start()
        threading.Thread(target=self._digest_loop, daemon=True,
                         name="autopilot-digest").start()
        return self

    def stop(self):
        self._stop = True
        self._wake.set()

    def _load_toggle(self, default):
        try:
            with open(self.toggle_path, encoding="utf-8") as f:
                return f.read().strip() == "1"
        except (OSError, TypeError):
            return default

    def set_enabled(self, on):
        self.enabled = bool(on)
        if self.toggle_path:
            try:
                with open(self.toggle_path, "w", encoding="utf-8") as f:
                    f.write("1" if on else "0")
            except OSError:
                pass
        self._log(f"{'enabled' if on else 'DISABLED (kill switch)'}")
        return self.enabled

    # -- reactor feed --------------------------------------------------------------
    def feed(self, event):
        """Reactor handler — cheap, never blocks the reactor thread."""
        kind = event.get("kind")
        if kind not in ("blocked", "turn_done"):
            return
        if kind == "blocked":
            reason = self._paused_reason()
            if reason:
                # paused → no triage turn will ever run for this block, so the
                # plain ping must still go out (said now, not from the queue).
                # On its own thread: a send can take a minute, and this is the
                # fleet link's reader.
                threading.Thread(target=self._raw_ping, args=(event, reason),
                                 daemon=True, name="autopilot-ping").start()
                return
        key = (kind, event.get("cid"))
        with self.lock:
            if key in self._q_keys:
                return
            self._q_keys.add(key)
            self._q.append(event)
        self._wake.set()

    def _raw_ping(self, ev, why):
        """The plain per-block push. The autopilot replaces it ONLY with a
        triage turn that actually runs: paused, cooling down, out of budget,
        echo-suppressed or a failed turn all mean nobody is looking at this
        block, and an enabled-but-idle autopilot used to swallow it whole."""
        self.notify(f"⏳ needs you — {ev.get('machine')}/{str(ev.get('cid'))[:8]}: "
                    f"{ev.get('summary') or 'needs input'}")
        self._note("blocked", f"{ev.get('machine')}/{str(ev.get('cid'))[:8]}",
                   f"raw ping (no triage: {why})")

    # -- guards ---------------------------------------------------------------------
    def _paused_reason(self):
        if not self.enabled:
            return "kill switch off"
        if self.guard.autonomy == "readonly":
            return "autonomy=readonly"
        return None

    def _budget_left(self):
        now = time.time()
        while self._turns and now - self._turns[0] > 86400:
            self._turns.popleft()
        day = len(self._turns)
        hour = sum(1 for t in self._turns if now - t < 3600)
        if hour >= self.max_per_hour or day >= self.max_per_day:
            # tell the operator ONCE per starvation window, not per event
            if now - self._budget_notified > 3600:
                self._budget_notified = now
                self.notify(f"🤖 autopilot budget exhausted "
                            f"({hour}/{self.max_per_hour} this hour, "
                            f"{day}/{self.max_per_day} today) — pausing until it refills")
            return False
        return True

    def _own_echo(self, cid):
        """True if the PM itself wrote to this cid moments ago — the event is
        the echo of our own action, not news."""
        now = time.time()
        for a in self.ledger.recent_actions(50):
            if (a.get("args") or {}).get("cid") == cid and \
                    now - (a.get("t") or 0) < self.own_action_s:
                return True
        return False

    # -- the worker -------------------------------------------------------------------
    def _worker(self):
        while not self._stop:
            self._wake.wait(timeout=5)
            self._wake.clear()
            now = time.time()
            if now - self._pipe_sweep_at >= self.pipeline_sweep_s:
                self._pipe_sweep_at = now
                try:
                    self._pipeline_sweep()
                except Exception as e:
                    self._log(f"pipeline sweep error: {type(e).__name__}: {e}")
            while not self._stop:
                with self.lock:
                    if not self._q:
                        break
                    ev = self._q.popleft()
                    self._q_keys.discard((ev.get("kind"), ev.get("cid")))
                try:
                    self._handle(ev)
                except Exception as e:
                    self._log(f"handler error: {type(e).__name__}: {e}")

    def _handle(self, ev):
        kind, cid, machine = ev.get("kind"), ev.get("cid"), ev.get("machine")
        reason = self._paused_reason()
        if reason:
            if kind == "blocked":         # paused between feed() and here
                self._raw_ping(ev, reason)
            return
        now = time.time()
        # A pipeline step finishing is checked BEFORE own-echo suppression: we
        # prompted that session ourselves, so its Stop *is* our own echo — and
        # it is also the exact signal the chain waits on. Suppressing it would
        # mean every pipeline stalls until the settle sweep rescued it.
        if kind == "turn_done":
            task, step = self.ledger.running_step_for_cid(cid)
            if task:
                self._advance(task, step, why="turn_done")
                return
        if self._own_echo(cid):
            self._note(kind, f"{machine}/{str(cid)[:8]}", "skipped: own echo")
            if kind == "blocked":
                self._raw_ping(ev, "own echo")
            return
        if kind == "blocked":
            if now - self._last_turn_for.get(cid, 0) < self.cooldown_s:
                return self._raw_ping(ev, "cooldown")
            if not self._budget_left():
                return self._raw_ping(ev, "budget exhausted")
            self._last_turn_for[cid] = now
            self._turns.append(now)
            if not self._turn("triage", self._triage_prompt(ev),
                              f"{machine}/{str(cid)[:8]}"):
                self._raw_ping(ev, "triage turn failed")
        elif kind == "turn_done":
            tid = self.ledger.task_for_cid(cid)
            task = self.ledger.get(tid) if tid else None
            if not task or task.get("status") != "in_progress":
                return
            if task.get("pipeline"):
                # A pipeline's progress is never a verify turn. We get here when
                # a step was already closed by the settle sweep and its Stop
                # lands afterwards — spending an LLM turn to "verify" a chain
                # that is mid-flight would both cost tokens and invite the PM to
                # do the advancing by hand, which the persona forbids.
                self._note("pipeline", f"{tid} @ {machine}/{str(cid)[:8]}",
                           "late turn_done, step already closed — no verify turn")
                return
            if now - self._last_verify.get(tid, 0) < self.verify_cooldown_s:
                return
            if self._verify_count[tid] >= self.verify_max_per_task:
                return
            if not self._budget_left():
                return
            self._last_verify[tid] = now
            self._verify_count[tid] += 1
            self._turns.append(now)
            self._turn("verify", self._verify_prompt(ev, task),
                       f"{tid} @ {machine}/{str(cid)[:8]}")

    # -- pipelines (deterministic — no PM turn, no token budget) -------------------
    def _advance(self, task, step, why="turn_done", force=False):
        """Run the pipeline's next step. Verbs serializes advances, so the Stop
        event and the settle sweep can't both advance the same chain — whichever
        gets there second is a harmless no-op."""
        if not self.verbs:
            return
        tid = task["id"]
        n = (step or {}).get("n")
        r = self.verbs.advance_pipeline(tid, force=force)
        target = f"{tid} step {n}"
        nxt = (r or {}).get("next") or {}
        if nxt and not nxt.get("ok"):
            # the chain is stuck mid-plan — that needs a human, now-ish
            self._pipe_settle.pop((tid, n), None)
            self._note("pipeline", target,
                       f"→ step {nxt.get('step')} FAILED: {nxt.get('error')}")
            self.escalate({"question": f"Pipeline {tid} stalled starting step "
                                       f"{nxt.get('step')}: {nxt.get('error')}",
                           "machine": task.get("machine"), "urgency": "digest"})
            return
        if not r or not r.get("ok"):
            why_not = (r or {}).get("error") or (r or {}).get("blocked") or "?"
            # "no readable answer yet" is the normal state of a step still
            # working — log it only when we forced, to keep the log honest
            # without narrating every heartbeat.
            if force or "no readable answer" not in str(why_not):
                self._note("pipeline", target, f"not advanced ({why}): {why_not}")
            return
        self._pipe_settle.pop((tid, n), None)
        if r.get("complete"):
            self._note("pipeline", target,
                       f"pipeline complete ({r.get('steps_run')} steps)")
            self._finished(task, r)
            return
        self._note("pipeline", target,
                   f"→ step {nxt.get('step')} ({nxt.get('role')}/"
                   f"{nxt.get('engine')}) on {nxt.get('cid')}")

    def _finished(self, task, result):
        """A pipeline reached its last step. The report is the whole point of
        having run it, so it goes to the operator rather than sitting in the
        ledger waiting to be asked for."""
        tid = task["id"]
        report = (result.get("report") or "").strip()
        head = f"✅ pipeline {tid} done — {(task.get('goal') or '')[:120]}"
        self.notify(head + ("\n\n" + report[:1500] if report else
                            "\n(no final answer was captured — check the last step)"))
        self.escalate({"question": f"{head} — task is in `review`; the final "
                                   f"report is get_step_output('{tid}', "
                                   f"{result.get('steps_run')})",
                       "machine": task.get("machine"), "urgency": "digest"})

    def _pipeline_sweep(self):
        """The no-hook fallback. For every running step: if its session has an
        answer that is new (≠ the step's baseline) and has stopped changing for
        `pipeline_idle_s`, advance. If its session is gone, force-close it. This
        is what keeps a codex step — whose Stop hook may never fire at all —
        from wedging the chain forever."""
        if not self.verbs or self._paused_reason():
            return
        now = time.time()
        # cid -> session, and which machines we can actually SEE right now. A
        # session is only "gone" if its own machine is connected and doesn't
        # list it: an offline or not-yet-synced machine used to get every
        # running step there force-failed, and the chain moved on empty.
        live, seen = {}, set()
        for mid, c in list((self.verbs.clients or {}).items()):
            try:
                st = c.state()
            except Exception:
                continue
            if st.get("connected", True) and st.get("synced", True):
                seen.add(mid)
            for s in st.get("sessions") or []:
                live[s["cid"]] = s
        for task in self.ledger.pipelines():
            for step in task.get("steps") or []:
                if step.get("status") != "running":
                    continue
                key, cid = (task["id"], step["n"]), step.get("cid")
                machine = step.get("machine") or task.get("machine")
                if cid and cid not in live:
                    if machine in seen:
                        self._advance(task, step, why="session gone", force=True)
                    continue
                # (Deliberately NOT skipped while the session reads `busy`: a
                # lost Stop hook leaves busy stuck on, and that lost-Stop case
                # is the one this sweep exists to rescue.)
                try:
                    out, _src = self.verbs._step_output(machine, cid)
                except Exception:
                    continue
                h = _hash(out)
                if not h or h == (step.get("base") or ""):
                    self._pipe_settle.pop(key, None)      # nothing new yet
                    continue
                seen_h, first = self._pipe_settle.get(key, (None, 0.0))
                if seen_h != h:
                    self._pipe_settle[key] = (h, now)     # still moving
                elif now - first >= self.pipeline_idle_s:
                    self._advance(task, step, why=f"settled {int(now - first)}s")

    def _turn(self, kind, prompt, target):
        self._log(f"{kind} turn → {target}")
        try:
            reply = self.run_pm(kind, prompt)
        except Exception as e:
            self._note(kind, target, f"turn failed: {e}")
            return False
        self._note(kind, target, (reply or "").strip()[:200])
        # The brain reports a dead turn (limit, stall, timeout, no CLI) as text.
        return not (reply or "").startswith(("⚠️", EMPTY_TURN_FALLBACK))

    # -- prompts ---------------------------------------------------------------------
    @staticmethod
    def _triage_prompt(ev):
        return (f"[autopilot] Session {ev.get('machine')}/{ev.get('cid')} just went "
                f"BLOCKED: {ev.get('summary') or 'needs input'}.\n"
                "Handle THIS ONE item per the sweep protocol: read the evidence "
                "first (transcript_tail; peek_screen if the tail is inconclusive). "
                "If it is trivial, clear it now (answer_prompt / ask) and say what "
                "you did. If it needs the operator, call escalate(machine, cid, "
                "question, urgency) with the concrete question — urgency 'digest' "
                "unless something is actively breaking. Do not touch other "
                "sessions, do not create tasks. Final reply: one short line.")

    @staticmethod
    def _verify_prompt(ev, task):
        acc = (task.get("acceptance") or "").strip()
        return (f"[autopilot] Task {task['id']} — \"{task.get('goal', '')[:200]}\" — "
                f"its session {ev.get('machine')}/{ev.get('cid')} finished a turn.\n"
                f"Acceptance: {acc or '(none recorded — judge against the goal)'}\n"
                "Follow through: read session_digest / transcript_tail and judge the "
                "actual work.\n"
                f"(a) meets acceptance → set_task_status('{task['id']}','review') and "
                "escalate a one-line 'ready for review' at urgency 'digest'.\n"
                "(b) parked on a question → escalate the concrete question.\n"
                "(c) incomplete or drifting → ONE corrective ask() to that session "
                f"and note_task('{task['id']}', what you nudged).\n"
                "Never spawn sessions or create tasks here. Final reply: one short line.")

    # -- escalations / digest -----------------------------------------------------------
    def _load_escalations(self):
        try:
            with open(self.escalations_path, encoding="utf-8") as f:
                return [i for i in json.load(f) if isinstance(i, dict)]
        except (OSError, TypeError, ValueError):
            return []

    def _save_escalations(self):
        """Call with _esc_lock held. The PM was told these are queued, so they
        must survive a restart."""
        if not self.escalations_path:
            return
        try:
            os.makedirs(os.path.dirname(self.escalations_path) or ".", exist_ok=True)
            tmp = self.escalations_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.escalations, f)
            os.replace(tmp, self.escalations_path)
        except OSError:
            pass

    def escalate(self, item):
        """Sink for the `escalate` verb. urgency 'now' pushes immediately;
        everything else waits for the windowed digest."""
        item = dict(item, t=time.time())
        if not self.has_channel:
            with self._esc_lock:
                self.escalations.append(item)
                del self.escalations[:-UNDELIVERED_MAX]
                self._save_escalations()
            self._note("escalate", item.get("cid") or "-", "no channel — kept")
            return {"ok": False, "error": "no push channel is configured, so "
                    "this was NOT sent — put the question in your reply instead "
                    "(it is kept on /api/autopilot)"}
        # notify answers False when nothing was delivered → keep it for the digest
        if item.get("urgency") == "now" and \
                self.notify("🚨 " + self._fmt(item)) is not False:
            self._note("escalate", item.get("cid") or "-", "pushed now")
            return {"ok": True, "pushed": "now"}
        with self._esc_lock:
            self.escalations.append(item)
            n = len(self.escalations)
            self._save_escalations()
        self._note("escalate", item.get("cid") or "-", "queued for digest")
        return {"ok": True, "queued": n,
                "flush_in_s": int(self.digest_window_s)}

    def _digest_loop(self):
        while not self._stop:
            time.sleep(max(30, self.digest_window_s))
            self.flush_digest()

    def flush_digest(self):
        if not self.has_channel:
            return 0                      # nowhere to send — keep them
        with self._esc_lock:
            items, self.escalations = self.escalations, []
        if not items:
            return 0
        lines = [f"🤖 PM digest — {len(items)} item(s) need you:"]
        for it in items[:10]:
            where = f"{it.get('machine')}/{str(it.get('cid') or '')[:8]}".rstrip("/")
            line = f"• {where}: {it.get('question', '')[:200]}"
            if it.get("url"):
                line += f"\n  {it['url']}"
            lines.append(line)
        if len(items) > 10:
            lines.append(f"…and {len(items) - 10} more (ask me for the rest)")
        sent = self.notify("\n".join(lines)) is not False
        with self._esc_lock:
            if not sent:
                self.escalations = (items + self.escalations)[-UNDELIVERED_MAX:]
            self._save_escalations()        # only now: a crash mid-send keeps them
        if not sent:
            self._log(f"digest NOT delivered: {len(items)} item(s) kept")
            return 0
        self._log(f"digest flushed: {len(items)} item(s)")
        return len(items)

    @staticmethod
    def _fmt(it):
        where = f"{it.get('machine')}/{str(it.get('cid') or '')[:8]}".rstrip("/")
        out = f"{where}: {it.get('question', '')[:300]}"
        if it.get("url"):
            out += f"\n{it['url']}"
        return out

    # -- observability --------------------------------------------------------------
    def status(self):
        now = time.time()
        with self.lock:
            hour = sum(1 for t in self._turns if now - t < 3600)
            day = sum(1 for t in self._turns if now - t < 86400)
            pending = len(self._q)
        with self._esc_lock:
            esc = len(self.escalations)
            undelivered = ([] if self.has_channel else
                           [{"t": it.get("t"), "machine": it.get("machine"),
                             "cid": it.get("cid"), "urgency": it.get("urgency"),
                             "question": it.get("question"), "url": it.get("url")}
                            for it in self.escalations])
        pipes = [{"task": t["id"], "step": t.get("step"),
                  "steps": len(t.get("steps") or []),
                  "goal": (t.get("goal") or "")[:80]}
                 for t in self.ledger.pipelines()]
        return {"enabled": self.enabled,
                "paused": self._paused_reason(),
                "turns_last_hour": hour, "max_per_hour": self.max_per_hour,
                "turns_last_day": day, "max_per_day": self.max_per_day,
                # pipelines advance deterministically — they spend no turn budget
                "pipelines": pipes,
                "pipeline_idle_s": self.pipeline_idle_s,
                "queue": pending, "digest_pending": esc,
                # escalations nobody was told about (no push channel)
                "push_channel": self.has_channel, "undelivered": undelivered,
                "digest_window_s": self.digest_window_s,
                "recent": [{"t": t, "kind": k, "target": tg, "note": n}
                           for t, k, tg, n in list(self.recent)]}

    def _note(self, kind, target, note):
        self.recent.append((time.time(), kind, target, note))
        self._log(f"{kind} {target}: {note}")

    @staticmethod
    def _log(msg):
        print("[auto] " + msg, flush=True)
