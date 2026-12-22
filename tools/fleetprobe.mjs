// fleetprobe — drive the page in FLEET mode against a fake relay, and assert the
// two things that decide how many passkeys you pay at dawn.
//
//   cd tools && node fleetprobe.mjs
//
// 1. ACTIVE MACHINES. Talking to a machine costs one passkey per 24h, so a fleet
//    of N boxes costs N ceremonies even when you only wanted one of them. A
//    machine switched off in the machines tab must receive ZERO frames — no
//    channel, no handshake, no prompt — and its projects must leave the rungs.
//    The set is stored on the relay (`prefs`), so this also checks the page
//    honours a set pushed from another device.
//
// 2. MODAL OWNERSHIP. The relay re-broadcasts the roster every 20s as a liveness
//    heartbeat, and the edge auth and each machine's E2E handshake share ONE
//    #passkey modal. The `machines` handler used to hide it blindly, which yanked
//    a half-finished per-machine unlock off the screen: the button that fires the
//    assertion vanished, the handshake never completed, and the page sat blank
//    until a manual reload ("I authed once, got a blank screen, had to reload").
//
// Needs no relay and no worker: window.WebSocket is stubbed before the page
// loads, so nothing leaves this machine and no real session is touched. The page
// itself is read off disk with the relay's own __FLEET__ injection.
//
// Exit code is non-zero if a check fails — so it works in a verify flow.

import { chromium } from 'playwright-core';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = dirname(HERE);

function findChromium() {
  const cache = join(process.env.HOME, 'Library/Caches/ms-playwright');
  if (!existsSync(cache)) return null;
  const shells = readdirSync(cache).filter(d => d.startsWith('chromium_headless_shell-')).sort().reverse();
  for (const d of shells) {
    for (const arch of ['mac-arm64', 'mac-x64']) {
      const bin = join(cache, d, `chrome-headless-shell-${arch}`, 'chrome-headless-shell');
      if (existsSync(bin)) return bin;
    }
  }
  return null;
}

const exec = findChromium();
if (!exec) { console.error('No cached playwright chromium found. Run: cd tools && npx playwright install chromium'); process.exit(2); }

// The page exactly as the relay serves it (fleet mode).
const html = readFileSync(join(ROOT, 'index.html'), 'utf8')
  .replace('<head>', '<head><script>window.__FLEET__=true;</script>');

const browser = await chromium.launch({ executablePath: exec });
const page = await browser.newPage({ viewport: { width: 500, height: 900 }, hasTouch: true });

// -- fake relay --------------------------------------------------------------
// A WebSocket stand-in the probe drives from Node: __relayRx(frame) pushes a
// frame at the page, __relaySent() returns everything the page has sent.
await page.addInitScript(() => {
  window.__sent = [];
  const sockets = [];
  class FakeWS {
    constructor(url) {
      this.url = url; this.readyState = 0; this.binaryType = 'arraybuffer';
      sockets.push(this);
      setTimeout(() => { this.readyState = 1; this.onopen && this.onopen({}); }, 0);
    }
    send(data) { window.__sent.push(data); }
    close() { this.readyState = 3; this.onclose && this.onclose({}); }
  }
  FakeWS.prototype.addEventListener = function () {};
  window.WebSocket = FakeWS;
  window.__relayRx = (obj) => {
    const s = sockets[sockets.length - 1];
    if (s && s.onmessage) s.onmessage({ data: JSON.stringify(obj) });
  };
  // Storage starts clean so a previous run's choices can't colour this one.
  try { localStorage.clear(); } catch {}
  // Give every machine unexpired E2E resume material — i.e. the ordinary
  // "seen it earlier today" state. fleetBootstrap deliberately serializes the
  // machines that need a FRESH passkey (one shared modal), each with a 20s
  // timeout, so without this a 3-machine probe would take a minute to prove
  // something that has nothing to do with ordering. Resumable machines all
  // reach out at once, which is what we're counting. Nobody answers, so no
  // channel ever opens — we only care WHO was spoken to.
  for (const m of ['clawd-atg', 'clawd-head', 'clawd-heart']) {
    try { localStorage.setItem('cc_e2e_rs_' + m,
      JSON.stringify({ id: 'probe-' + m, master: 'AAAA', exp: Date.now() + 3600e3 })); } catch {}
  }
});

const errors = [];
page.on('pageerror', e => errors.push(String(e)));

await page.route('https://fleet.probe/', route =>
  route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: html }));

let failed = false;
const check = (name, ok, detail) => {
  console.log(`  ${ok ? '✓' : '✗'} ${name}${ok || !detail ? '' : ' — ' + detail}`);
  if (!ok) failed = true;
};

const ROSTER = {
  type: 'machines',
  machines: [
    { id: 'clawd-atg',   host: 'atg',   kind: 'machine', online: true, lastSeen: 0, stats: { projects: 2, sessions: 3, active: 1 } },
    { id: 'clawd-head',  host: 'head',  kind: 'machine', online: true, lastSeen: 0, stats: { projects: 1, sessions: 1, active: 0 } },
    { id: 'clawd-heart', host: 'heart', kind: 'machine', online: true, lastSeen: 0, stats: { projects: 1, sessions: 0, active: 0 } },
    { id: 'clawd-nerve-cord', host: 'hub', kind: 'relay', online: true, lastSeen: 0, stats: null },
  ],
};

const rx = (obj) => page.evaluate(o => window.__relayRx(o), obj);
const sent = async () => (await page.evaluate(() => window.__sent))
  .map(s => { try { return JSON.parse(s); } catch { return null; } }).filter(Boolean);
// Which machines has the page tried to open a channel to? An E2E hello/resume is
// the first frame of a handshake — and the handshake is what costs a passkey.
const reached = async () => [...new Set((await sent())
  .filter(f => f.type === 'toMachine')
  .map(f => f.machine))].sort();
const clearSent = () => page.evaluate(() => { window.__sent = []; });

await page.goto('https://fleet.probe/', { waitUntil: 'domcontentloaded', timeout: 15000 });
await page.waitForTimeout(600);

// -- 1. everything on: the page reaches every real machine (today's behaviour) --
await rx({ type: 'prefs', inactive: [] });
await rx(ROSTER);
await page.waitForTimeout(900);
let got = await reached();
check('all machines on → a channel is opened to each (one passkey each)',
      got.length === 3 && got.join() === 'clawd-atg,clawd-head,clawd-heart', JSON.stringify(got));
check('the relay hub is never handshaked', !got.includes('clawd-nerve-cord'), JSON.stringify(got));

// -- 2. switch two off from the machines tab ---------------------------------
await page.evaluate(() => window.openMachines && window.openMachines());
await page.evaluate(() => {
  // the checkbox the user actually taps, found by its label text
  for (const lab of document.querySelectorAll('#machinelist .cdefault')) {
    if (!/talk to this machine/.test(lab.textContent)) continue;
    const id = lab.closest('.scard').querySelector('.stitle').textContent;
    if (id === 'clawd-head' || id === 'clawd-heart') {
      const cb = lab.querySelector('input');
      cb.checked = false; cb.onchange();
    }
  }
});
await page.waitForTimeout(300);

const wrote = (await sent()).filter(f => f.type === 'prefs').pop();
check('unchecking writes the set to the relay (so other devices follow)',
      wrote && (wrote.inactive || []).sort().join() === 'clawd-head,clawd-heart',
      JSON.stringify(wrote));

const cards = await page.$$eval('#machinelist .scard', els => els.map(e => ({
  id: e.querySelector('.stitle')?.textContent || '',
  tag: e.querySelector('.scount')?.textContent || '',
})));
check('the off machines are still listed (so you can switch them back on)',
      cards.filter(c => c.tag === 'off').map(c => c.id).sort().join() === 'clawd-head,clawd-heart',
      JSON.stringify(cards));

// -- 2b. the roster is the relay's pulse (~1/s): the cards and the checkbox must
// survive it. They used to be wiped and rebuilt on every pulse, so a tap on
// "talk to this machine" that spanned one was lost (landmine 4, 2026-11-09).
const pulse = n => ({ ...ROSTER, machines: ROSTER.machines.map(m =>
  m.stats ? { ...m, stats: { ...m.stats, sessions: m.stats.sessions + n } } : m) });
await page.evaluate(() => {
  window.__mnodes = [...document.querySelectorAll('#machinelist .scard')].map(c => [c, c.querySelector('.cdefault input')]);
});
for (let i = 1; i <= 4; i++) await rx(pulse(i));
const keptM = await page.evaluate(() => {
  const now = [...document.querySelectorAll('#machinelist .scard')];
  return { n: now.length,
           same: now.length === window.__mnodes.length && now.every((c, i) =>
             c === window.__mnodes[i][0] && c.querySelector('.cdefault input') === window.__mnodes[i][1]),
           fresh: document.getElementById('machinelist').innerText.includes('7 sessions') };
});
check('roster pulses keep every machine card and checkbox node', keptM.same, JSON.stringify(keptM));
check('…while the numbers on the card still update', keptM.fresh, JSON.stringify(keptM));
// a REAL click on the checkbox, with pulses landing while the button is down
const cbBox = await page.evaluate(() => {
  const card = [...document.querySelectorAll('#machinelist .scard')].find(c => c.querySelector('.stitle').textContent === 'clawd-atg');
  const cb = card.querySelector('.cdefault input');
  cb.scrollIntoView({ block: 'center' });
  const r = cb.getBoundingClientRect();
  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
});
await clearSent();
await page.mouse.move(cbBox.x, cbBox.y);
await page.mouse.down();
await rx(pulse(5)); await rx(pulse(6));
await page.mouse.up();
await page.waitForTimeout(300);
const wrote2 = (await sent()).filter(f => f.type === 'prefs').pop();
check('a click on the checkbox that spans roster pulses still lands',
      !!wrote2 && (wrote2.inactive || []).includes('clawd-atg'), JSON.stringify(wrote2));

// -- 3. THE POINT: tomorrow morning, only the machine you kept costs a passkey -
// A fresh load with the stored set — the relay always sends `prefs` before the
// first roster, which is what stops the page unlocking boxes you switched off.
await page.reload({ waitUntil: 'domcontentloaded', timeout: 15000 });
await page.waitForTimeout(600);
await rx({ type: 'prefs', inactive: ['clawd-head', 'clawd-heart'] });
await rx(ROSTER);
await page.waitForTimeout(1200);
got = await reached();
check('next load: only the machine you kept is contacted (one passkey, not three)',
      got.length === 1 && got[0] === 'clawd-atg', JSON.stringify(got));

// -- 4. a set pushed from another device is honoured here ---------------------
await clearSent();
await rx({ type: 'prefs', inactive: ['clawd-atg', 'clawd-head', 'clawd-heart'] });
await rx(ROSTER);
await page.waitForTimeout(900);
got = await reached();
check('a set pushed from another device switches machines off here too',
      got.length === 0, JSON.stringify(got));

await clearSent();
await rx({ type: 'prefs', inactive: ['clawd-head', 'clawd-heart'] });
await page.waitForTimeout(900);
got = await reached();
check('…and switching one back on there opens its channel here',
      got.join() === 'clawd-atg', JSON.stringify(got));

// -- 5. the heartbeat must not close a machine's passkey prompt ---------------
// The real prompt is raised mid-handshake (after a worker ServerHello we can't
// fake without keys), so drive the same modal through the same ownership path.
await page.evaluate(() => window.showPasskey('unlock clawd-atg — whisper the safe word', 'clawd-atg'));
const upBefore = await page.$eval('#passkey', e => !e.hidden);
check('a machine can raise the passkey modal', upBefore);
await rx(ROSTER);                       // the 20s liveness heartbeat lands mid-prompt
await rx({ type: 'authOk' });           // …and so does an edge re-auth
await page.waitForTimeout(300);
check('the roster heartbeat does NOT close it (the blank-screen bug)',
      await page.$eval('#passkey', e => !e.hidden));
await page.evaluate(() => window.hidePasskey('clawd-atg'));
check('its owner can close it', await page.$eval('#passkey', e => e.hidden));

// and the edge prompt is still closable by the roster, as it always was
await page.evaluate(() => window.showPasskey('prove it\'s you', 'edge'));
await rx(ROSTER);
await page.waitForTimeout(200);
check('an EDGE prompt still closes on the roster that follows authOk',
      await page.$eval('#passkey', e => e.hidden));

// Gate reconnects must not repeatedly launch the OS passkey prompt.
await page.evaluate(() => {
  clearSession(); lastEdgeAuth = null; edgeAutoPrompted = false;
  window.__edgePrompts = 0;
  Object.defineProperty(navigator, 'credentials', { configurable: true, value: {
    get: async () => { window.__edgePrompts++; throw new Error('test cancelled'); }
  }});
});
const authReq = { type: 'authRequired', enrolled: true, credentialIds: ['YQ'], challenge: 'YQ', rpId: 'h.atg.link' };
await rx(authReq);
await page.waitForTimeout(600);
await rx(authReq); // the next socket after the unauthenticated deadline
await page.waitForTimeout(600);
check('gate reconnect prompts automatically only once', await page.evaluate(() => window.__edgePrompts) === 1);
await page.locator('#passkeybtn').tap();
await page.waitForTimeout(100);
check('unlock button still retries the passkey', await page.evaluate(() => window.__edgePrompts) === 2);

// -- 6. the roster pulse must NOT re-list the fleet ---------------------------
// The relay broadcasts this same `machines` frame on every worker stats report
// (~1/s fleet-wide) and every 20s heartbeat. Each `list` answer is 150-250KB
// (sessions + projects + the whole closed history); re-listing every machine on
// every pulse × every open viewer drowned the relay (2026-09-18: send queues
// full, e2e replies stuck behind list traffic, "resuming clawd-x…" forever).
// Only a machine that JUST became live may be listed.
await page.evaluate(() => {
  window.__lists = [];
  window.e2eSendFrame = (m, f) => { if (f && f.type === 'list') window.__lists.push(m); };
  for (const m of ['clawd-atg', 'clawd-head', 'clawd-heart']) e2eChans[m] = { status: 'open', inst: 0, queue: [], sendChain: Promise.resolve(), recvChain: Promise.resolve() };
});
await rx({ type: 'prefs', inactive: [] });
await rx(ROSTER);                         // the live set changes here (head/heart back on) — lists allowed
await page.waitForTimeout(300);
await page.evaluate(() => { window.__lists = []; });
for (let i = 0; i < 10; i++) { await rx(ROSTER); await page.waitForTimeout(40); }   // ten pulses, nothing changed
await page.waitForTimeout(300);
let lists = await page.evaluate(() => window.__lists);
check('ten roster pulses with no change → zero lists', lists.length === 0, JSON.stringify(lists));
const flap = JSON.parse(JSON.stringify(ROSTER));
flap.machines.find(m => m.id === 'clawd-head').online = false;
await rx(flap);                           // head drops…
await page.waitForTimeout(100);
await page.evaluate(() => { window.__lists = []; });
await rx(ROSTER);                         // …and comes back: only head is listed
await page.waitForTimeout(300);
lists = await page.evaluate(() => window.__lists);
check('a machine coming back online lists only itself', lists.join() === 'clawd-head', JSON.stringify(lists));

// -- 7. 🧠 accounts frames repaint the open page, they don't rebuild it ----------
const acct = (org, at, headroom) => ({ name: org, active: org === 'orga', status: 'ready', orgUuid: org, orgName: org, email: org + '@x', headroom, checkedAt: at, windows: [{ label: '7d', used: 100 - headroom }] });
const accounts = (id, at, h) => page.evaluate(([id, list]) => handleMachineJson(id, { type: 'accounts', auto: false, active: 'orga', accounts: list }),
  [id, [acct('orga', at, h), acct('orgb', at, h)]]);
const now = Math.floor(Date.now() / 1000);
await page.evaluate(() => { document.querySelectorAll('#machinesmodal').forEach(e => { e.hidden = true; }); });
await accounts('clawd-atg', now, 80); await accounts('clawd-head', now - 60, 70); await accounts('clawd-heart', now - 120, 60);
await page.evaluate(() => openAccounts());
const secs = () => page.evaluate(() => {
  const all = [...document.querySelectorAll('#accountsbody > .amach-sec:not(.asum)')];
  if (!window.__secs) window.__secs = all;
  return { order: all.map(s => s.querySelector('.amach-hd').innerText.trim().split('\n')[0]),
           same: all.length === window.__secs.length && all.every((s, i) => s === window.__secs[i]), text: document.getElementById('accountsbody').innerText };
});
const s0 = await secs();
await accounts('clawd-heart', now + 5, 42);           // now the freshest reading: it used to jump to the top
const s1 = await secs();
check('an accounts frame keeps every machine section and its place', s1.same && s1.order.join() === s0.order.join(), JSON.stringify([s0.order, s1.order]));
check('…while the numbers update', s1.text.includes('42%'));
const useBox = await page.evaluate(() => {
  const b = [...document.querySelectorAll('#accountsbody button.ause')].find(e => e.textContent === 'use this plan');
  b.scrollIntoView({ block: 'center' });
  const r = b.getBoundingClientRect();
  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
});
await page.evaluate(() => { window.__uses = []; window.__send = window.hsendTo; window.hsendTo = (id, f) => { window.__uses.push([id, f.type, f.name]); return true; }; });
await page.mouse.move(useBox.x, useBox.y);
await page.mouse.down();
await accounts('clawd-atg', now + 9, 79); await accounts('clawd-head', now + 10, 69);
await page.mouse.up();
await page.waitForTimeout(100);
const uses = await page.evaluate(() => { window.hsendTo = window.__send; return window.__uses; });
check('a click on "use this plan" that spans accounts frames still lands', JSON.stringify(uses) === '[["clawd-atg","accountUse","orgb"]]', JSON.stringify(uses));
await page.evaluate(() => { accountsModal.hidden = true; });

// -- 8. the needs-you bar takes its height from the terminal: refit when it flips --
const refits = await page.evaluate(() => {
  const real = [window.refitTTY, window.needsYouSessions];
  let n = 0; window.refitTTY = () => { n++; };
  const out = [];
  const paint = items => { window.needsYouSessions = () => items; renderNeedsBar(); out.push(n); };
  const it = { machine: 'clawd-atg', cid: 'zz1', title: 'one', ask: 'ok?', hash: '#/' };
  paint([]); n = 0; out.length = 0;
  paint([it]); paint([it]); paint([]); paint([]);
  [window.refitTTY, window.needsYouSessions] = real;
  return out;
});
check('showing and hiding the needs-you bar each refit the terminal once', refits.join() === '1,1,2,2', refits.join());

// -- 9. a create/clone that could not be sent keeps what was typed ----------------
const typed = await page.evaluate(() => {
  ensureProjectChrome(); syncMachineSelect();
  const click = t => [...document.querySelectorAll('#addProject button')].find(b => b.textContent.includes(t)).click();
  const live = ws; ws = { readyState: 3, close() {} };
  const out = [];
  for (const m of ['', 'clawd-atg']) for (const t of ['create', 'clone URL']) {
    projMachine = m; setProjectFilter('keep-me'); meta.textContent = ''; click(t);
    out.push([projFilterInp.value, meta.textContent]);
  }
  ws = live; projMachine = ''; setProjectFilter('keep-me'); click('create');
  out.push(projFilterInp.value);
  return out;
});
check('with the socket down, create/clone keep the text and say so',
      typed.slice(0, 4).every(([v, m]) => v === 'keep-me' && /not connected/.test(m)), JSON.stringify(typed));
check('…and a create that was sent clears the box', typed[4] === '', JSON.stringify(typed[4]));

check('no uncaught page errors', errors.length === 0, errors.join(' | '));

const shot = join(HERE, 'fleetprobe.png');
await page.evaluate(() => window.openMachines && window.openMachines());
await page.screenshot({ path: shot, fullPage: false });
console.log('\nscreenshot ->', shot);
await browser.close();
process.exit(failed ? 1 : 0);
