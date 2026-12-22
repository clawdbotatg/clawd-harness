# Deep-linking into projects & sessions

How to construct a URL (or notification) that opens the harness UI **straight on
a specific session** — including the multi-machine fleet case. Written for anyone
(human or agent) building something that needs to link into the app.

Nav state lives entirely in the **URL hash** (the `?t=` token, if any, stays in
the query). So a hash is a shareable, reload-survivable pointer to a place in the
app. The page parses it on boot (`parseHash()` in `index.html`) and resolves it
against live server data (`resolvePendingNav()` / `resolvePendingNavFleet()`).

There are **two modes**, and they use **different hash grammars** — get this
wrong and the link silently falls back to a list view.

---

## Direct mode (talking to one harness — `127.0.0.1:8787`)

Here a project is identified by its **local pid**.

| Target | Hash |
|---|---|
| Projects list | `#/` |
| One project's sessions | `#/p/<pid>` |
| A session (also opens the terminal) | `#/p/<pid>/s/<cid>` |
| A session (terminal) | `#/p/<pid>/s/<cid>/tty` |
| 🔥 the irons list | `#/irons` |
| One iron | `#/i/<ironId>` — dives into its warmest session; a sessionless iron lands on its page |
| A session inside an iron's scope | `#/i/<ironId>/s/<cid>[/tty]` |
| 📌 pin board | `#/pins` |

`<pid>` = the project id (the self-project is `self`). `<cid>` = the stable
console session id (NOT claude's rotating `session_id`).

---

## ⏏ Breakout window — one session, no chrome

```
<any session hash>  +  ?breakout=1 in the QUERY
https://h.atg.link/?breakout=1#/m/clawd-heart/p/github.com%2Fclawdbotatg%2Fclawd-harness/s/<cid>/tty
```

`?breakout=1` is a **mode**, not a destination: the page hides everything above
the session pane (header, iron row, tab strip, needs-you bar) and shows just
the terminal + the composer — the session alone in its own window. Because nav
lives in the hash and the flag lives in the query, hash routing never touches
it: hop, reload, close-and-land-on-a-neighbour all stay broken out, and a link
copied *without* the query opens the normal app. The window is titled by the
session's name.

The ⏏ button beside 📌/✕ on a session (desktop only) opens exactly this URL in a
`popup` window named `breakout:<cid>`, so pressing it again on the same session
focuses the window you already have. Guard: `tools/breakoutprobe.mjs`.

**An ejected session hides from the other tabs of the same browser while its
window lives.** No server is involved: the popup heartbeats its cid over a
`BroadcastChannel` (`cc_breakout`, every 1.5 s); every normal tab hides any cid
heard from in the last 6 s — off the tab strip, the rail cycling, the sessions
rung and the boot landing — and the tab that pressed ⏏ hops to a neighbour
(the sessions rung if it was the only one). Close the window (or kill the
browser) and the beats stop: the tab is back within ~6 s. Focusing a hidden
session from the main tab (picker, needs bar, deep link, a session card) brings
its window forward instead of opening it in the tab. A reload of the popup does
not flash the tab back (`gone` only shortens the expiry). Your phone or another
browser can't see the popup, so they keep showing the session — deliberate.

## Compose link — open a project with a message ready (or already sent)

```
#/p/<key>/new?q=<urlencoded text>            → the text waits in the project's new-session box
#/p/<key>/new?q=<urlencoded text>&send=1     → a session is spawned and the text delivered to it
#/m/<machine>/p/<key>/new?q=…&send=1         → same, on a specific machine (fleet)
```

Built for the browser extension's "open a session about this tab" button, but
generic: anything that can open a URL (a notification, a share sheet, the PM)
can start a conversation with it. `send=1` rides the sessions rung's own send
path (`dispatchSend` → `newSession` → `flushPendingSend`), so every recovery net
a typed message gets applies. Without `send`, the text joins the project's
`cc_draft:new:<pid>` draft (appended, never replacing what you'd typed).

**In direct mode `<key>` may be the pid, the fleet projectKey, or the project
name** — a link built off-box (the extension knows a repo, never a local pid)
resolves the same way in both modes.

The query is consumed and stripped from the address bar the moment the hash is
parsed (`parseHash` → `history.replaceState`), so a reload never spawns a second
session. If the page reloads between the spawn and the delivery (the one-time
service-worker reload right after a deploy is the known case), the text lands in
the composer via the normal `cc_pendingsend` recovery and the fresh session waits
empty — hit Enter. Guarded by `tools/composelinkprobe.mjs`.

## Fleet mode (through the relay — `h.atg.link`)

The fleet unifies the *same project across machines* under one **projectKey**, so
the hash keys on that, not a per-machine pid. Two forms:

| Target | Hash |
|---|---|
| A session, machine inferred | `#/p/<projectKey>/s/<cid>` |
| A session on a **specific machine** | `#/m/<machine>/p/<projectKey>/s/<cid>` |
| …its terminal | `#/m/<machine>/p/<projectKey>/s/<cid>/tty` |

The `#/irons`, `#/i/<ironId>` and `#/i/<ironId>/s/<cid>[/tty]` routes work the
same in fleet mode (irons span machines; no `m/` prefix — the session resolver
finds the cid anywhere on the fleet).

### ⚠️ Always include the machine for a session deep-link

A project (e.g. `clawd-harness`) often exists on **several machines**. Without the
`m/<machine>` prefix the router can't tell which host holds the session and falls
back to the project's **default machine** — landing you on the *wrong machine's
session list*. The `#/m/<machine>/…` prefix makes it unambiguous; the resolver
honors the explicit machine first. **For any session link in fleet mode, include
the machine.** (The prefix is optional in the grammar only for backward compat.)

### projectKey — how to compute it

```
projectKey = kind == "local" ? "local:" + machineId + ":" + path
           : normRepo(repoUrl) || "name:" + name
```

**Local (private folder) projects** (`kind:"local"` in projectMeta) key
machine-qualified: the same path on two machines is two different folders, so
they must never unify into one card, and the `local:` prefix keeps them out of
the name↔URL basename folding. They have no `repoUrl` by contract.

`normRepo` canonicalizes the git remote so the same repo unifies across machines:

```
strip "git@host:" → "host/"      (git@github.com:o/r → github.com/o/r)
strip scheme       (https:// etc.)
drop trailing ".git"
drop trailing "/"
lowercase
```

So `https://github.com/clawdbotatg/clawd-harness.git` → `github.com/clawdbotatg/clawd-harness`.
A project with no remote falls back to `name:<project name>`.

**URL-encode the projectKey** when putting it in the hash — it contains slashes:

```
github.com/clawdbotatg/clawd-harness
→ github.com%2Fclawdbotatg%2Fclawd-harness
```

Canonical implementations (keep these three in sync if you touch any):
- JS: `normRepo()` / `projectKey()` in `index.html`
- Python: `Worker._norm_repo()` / `Worker._project_key()` in `fleet/worker.py`
- Python: `Verbs._norm_repo()` / `Verbs._project_key()` in `controller/verbs.py`
  (every PM deep link — `open_session`, `find`, `sweep`, escalations)

---

## Recipe: build a fleet session deep-link

Given `machine`, the project's `repoUrl` (or `name`), and the session `cid`:

```js
const key = normRepo(repoUrl) || ("name:" + name);
const url = `/#/m/${encodeURIComponent(machine)}/p/${encodeURIComponent(key)}/s/${cid}`;
// → /#/m/clawd-head/p/github.com%2Fclawdbotatg%2Fclawd-harness/s/<cid>
```

Python (e.g. building a notification on a worker):

```python
from urllib.parse import quote
key = Worker._norm_repo(repo_url) or ("name:" + name)
url = f"/#/m/{quote(machine, safe='')}/p/{quote(key, safe='')}/s/{cid}"
```

Open it by setting `location.href`/`location.hash`, or from a service worker
`clients.openWindow(url)` / `client.navigate(url)`.

**A link home is navigation, not an outbound link.** Anything rendered *inside*
the app that points back at it (a PM reply's markdown link, a URL an agent
printed into the terminal, the ↗ open button) must route through the hash, never
`target="_blank"` / `window.open` — a new tab has to boot the whole UI again, and
on iOS it throws you out of the installed PWA into Safari. `index.html` has one
pair of helpers for this: `inAppHash(href)` (same origin + a `#/…` hash → the
hash to go to, else `null` for a genuinely external link) and `navInApp(hash)`
(sets the hash, or force-re-resolves when it's already the current one), plus a
delegated `click` handler that applies them to every `<a>` in the page. Guarded
by `tools/pmprobe.mjs`.

---

## How push notifications use this

The notification path is the live example: the worker watches its harness for a
session blocking on the user (`waiting=true`), builds exactly this deep-link, and
sends it (encrypted) in the push payload; the service worker opens it on tap.

- `fleet/worker.py` → `_push_payload()` builds `/#/m/<machine>/p/<key>/s/<cid>`
  (caches pid→name/repoUrl from the roster stream to compute the key); tag =
  `<machine>:<cid>` so distinct sessions don't clobber each other's notifications.
- `sw.js` → `notificationclick` opens `notification.data.url` via `openWindow()`,
  and also stashes it in the Cache as a fallback pickup.

### ⚠️ iOS limitation: deep-link on tap only works when the PWA is CLOSED

A notification tap deep-links into the right session **only when the installed PWA
is fully terminated** (cold launch via `openWindow`). When the app is already
**open or backgrounded**, iOS does not fire `notificationclick` in a way that can
navigate — it just foregrounds the app where you left off. This is an Apple
constraint, not fixable in our code.

**The cover for the already-open case is the "needs you" bar** (`renderNeedsBar`
in `index.html`): whenever you return to the app it scans every machine's sessions
for `s.waiting` and shows each blocked session as a tap-to-jump chip (which just
sets the machine-qualified hash → `resolvePendingNav`). So: closed app → tap
notif lands you in the session; open app → return and tap the chip.

See `docs/fleet/` and the fleet-push-notifications memory for the full design.

---

## How resolution works (so you can debug a link)

1. `parseHash()` → `{ machine, key, cid, view }`. An unknown/empty hash → projects.
2. `resolvePendingNav()` runs on boot **and is re-driven on every projects/sessions
   frame + roster change** — it waits (leaving `pendingNav` set) until the data the
   URL names arrives, so a link works even before the server snapshots land.
3. Fleet (`resolvePendingNavFleet`): find the project group by `key` → pick the
   machine (**explicit `machine` wins**, else the one already holding the cid, else
   the default) → `attachMachine()` (loads that machine's sessions) → find the
   `cid` → `subscribe()` + show the view.

**Gotchas that make a link land on a list instead of the session:**
- projectKey doesn't match (e.g. forgot to URL-encode, or `normRepo` drift) → no
  group found → projects list. **The classic: passing the machine-local `pid`
  where fleet wants the projectKey** — it looks like a perfectly formed URL and
  resolves to nothing (the PM shipped exactly this until 2026-08-08).
- Missing `m/<machine>` in fleet mode → default machine → wrong session list.
- Stale page: an installed PWA caches the old `index.html`; if the grammar
  changed, **force-quit + reopen** before testing (it won't auto-reload).

A reload (or shared link) lands back on the same place because `syncUrl()` writes
the current location — including the `m/<machine>` prefix in fleet mode — back to
the hash as you navigate.
