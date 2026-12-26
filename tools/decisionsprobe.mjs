// decisionsprobe — guards the small composer / accounts / header decisions of
// 2026-12-26. What has to hold (direct mode, phone emulation, REAL taps):
//   1. attachments are per draft: a chip added in session A is not on screen in
//      session B, B's send goes without it, and A still has it on return
//   2. 🕘 ↩ composer appends to a half-written message (new line), never replaces
//   3. `/new some text` spawns a session and delivers the text to it as the
//      first prompt; the session it was typed in keeps no "/new …" draft
//   4. ✕ on a 🧠 plan card is two taps: the first arms ("remove?") and sends
//      nothing, the armed state survives an accounts repaint, the second
//      removes; a tap elsewhere or the timeout disarms
//   5. a plan walled for fable only is not faded and reads "Fable full"; a
//      whole-plan wall still fades
//   6. a status message in the header survives a breadcrumb repaint for the
//      hold time, then the crumb returns; a progress line ("…") is not held
//   7. the PM strip has no model picker and no archived-thread state
//   8. the iron description context leaves out 🏠 qwen sessions
// Runs against tools/pageserver.py (HARNESS_PORT) — never a real harness.
//   python3 tools/pageserver.py > port & HARNESS_PORT=$(cat port) node tools/decisionsprobe.mjs
import { chromium } from 'playwright-core';
import { readdirSync, existsSync } from 'node:fs';
import { join } from 'node:path';
function findChromium(){const c=join(process.env.HOME,'Library/Caches/ms-playwright');
 for(const d of readdirSync(c).filter(d=>d.startsWith('chromium_headless_shell-')).sort().reverse())
  for(const a of ['mac-arm64','mac-x64']){const b=join(c,d,`chrome-headless-shell-${a}`,'chrome-headless-shell');if(existsSync(b))return b;}}
const PORT = process.env.HARNESS_PORT;
if (!PORT || PORT === '8787') { console.log('SKIP — needs HARNESS_PORT from tools/pageserver.py (never the live harness)'); process.exit(77); }
const A = '00000000-fake-session-0', B = '00000000-fake-session-1', NEW = '00000000-fake-session-new';
const browser = await chromium.launch({ executablePath: findChromium() });
let failed = false; const check = (n, ok, d) => { console.log(`  ${ok ? '✓' : '✗'} ${n}${ok || !d ? '' : ' — ' + d}`); if (!ok) failed = true; };
const errors = [];
const page = await browser.newPage({ viewport: { width: 430, height: 860 }, hasTouch: true, isMobile: true, deviceScaleFactor: 2 });
await page.addInitScript(() => {
  try { localStorage.clear(); sessionStorage.clear(); } catch {}
  window.__sent = [];
  const send = WebSocket.prototype.send;
  WebSocket.prototype.send = function (d) { try { window.__sent.push(JSON.parse(d)); } catch {} return send.call(this, d); };
  const realFetch = window.fetch.bind(window);
  window.fetch = (u, o) => String(u).includes('/upload')
    ? Promise.resolve({ ok: true, status: 200, json: async () => ({ path: '/fake/uploads/note.txt', name: 'note.txt' }) })
    : realFetch(u, o);
});
page.on('pageerror', e => errors.push(String(e)));
const W = { timeout: 20000 };
const frames = (type) => page.evaluate((t) => window.__sent.filter(f => f.type === t), type);
const tab = (cid) => page.locator(`#sessionbar .stab[data-cid="${cid}"]`);
const inSession = (cid) => page.waitForFunction((c) => currentView() === 'tty' && currentCid === c && activeDraftId === c, cid, W);
const type = async (text) => { await page.locator('#box').tap(); await page.keyboard.type(text); };

await page.goto(`http://127.0.0.1:${PORT}/#/p/self/s/${A}/tty`, { waitUntil: 'domcontentloaded', timeout: 20000 });
await inSession(A);
await tab(B).waitFor(W);

console.log('1. attachments are per draft');
await page.evaluate(() => { uploadFile(new File(['hello'], 'note.txt', { type: 'text/plain' })); });
await page.waitForSelector('#attachments .chip:not(.up)', W);
check('chip on session A', await page.locator('#attachments .chip').count() === 1);
await tab(B).tap(); await inSession(B);
check('no chip on session B', await page.locator('#attachments .chip').count() === 0);
await type('for b only');
await page.locator('#send').tap();
await page.waitForFunction(() => window.__sent.some(f => f.type === 'send'), null, W);
let sends = await frames('send');
// (direct mode: a typed send rides the subscription, so the frame names no cid)
check('B\'s send went without the file', sends.length === 1 && sends[0].text === 'for b only', JSON.stringify(sends));
await tab(A).tap(); await inSession(A);
check('chip is back on session A', await page.locator('#attachments .chip').count() === 1);
await type('for a');
await page.locator('#send').tap();
await page.waitForFunction(() => window.__sent.filter(f => f.type === 'send').length === 2, null, W);
sends = await frames('send');
check('A\'s send carries the file', sends[1].text === 'for a /fake/uploads/note.txt', JSON.stringify(sends[1]));
check('chips cleared after the send', await page.locator('#attachments .chip').count() === 0);

console.log('2. 🕘 ↩ composer appends');
await type('half written');
await page.evaluate(() => showSentLog());
const back = page.locator('#sentloglist .sl-item button', { hasText: '↩ composer' }).first();
await back.waitFor(W);
const logged = await page.evaluate(() => document.querySelector('#sentloglist .sl-text').textContent);
await back.tap();
await page.waitForFunction(() => document.getElementById('sentlog').hidden, null, W);
let v = await page.evaluate(() => box.value);
check('typed text kept, history text on a new line', v === 'half written\n' + logged, JSON.stringify(v));
check('the draft holds both', await page.evaluate((c) => localStorage.getItem(draftKey(c)) === box.value, A));
await page.evaluate(() => { box.value = ''; box.dispatchEvent(new Event('input', { bubbles: true })); showSentLog(); });
await back.waitFor(W); await back.tap();
await page.waitForFunction(() => document.getElementById('sentlog').hidden, null, W);
check('an empty box takes the text as is', await page.evaluate(() => box.value) === logged);
await page.evaluate(() => { box.value = ''; box.dispatchEvent(new Event('input', { bubbles: true })); });

console.log('3. /new some text');
await type('/new build the thing');
await page.locator('#send').tap();
await page.waitForFunction(() => window.__sent.some(f => f.type === 'new'), null, W);
check('a session was asked for', (await frames('new')).length === 1);
check('box is empty', await page.evaluate(() => box.value) === '');
check('no "/new …" draft left on the old session', await page.evaluate((c) => !localStorage.getItem(draftKey(c)), A));
check('nothing sent yet', (await frames('send')).length === 2);
await page.evaluate(([NEW]) => {
  const fresh = { ...sessionList[0], cid: NEW, title: 'new session', tab: 'fresh', promptCount: 0 };
  handleJson({ type: 'sessions', current: null, sessions: [...sessionList, fresh] });
  handleJson({ type: 'focus', cid: NEW });
  flushPendingSend();
}, [NEW]);
await page.waitForFunction(() => window.__sent.filter(f => f.type === 'send').length === 3, null, W);
sends = await frames('send');
check('the text went to the new session as its first prompt', sends[2].cid === NEW && sends[2].text === 'build the thing', JSON.stringify(sends[2]));
check('sent once', await page.evaluate(() => { flushPendingSend(); return window.__sent.filter(f => f.type === 'send').length; }) === 3);

console.log('4. ✕ on a plan card is two taps');
const acct = (o) => page.evaluate((o) => {
  const base = accountsInfo.accounts[0];
  const mk = (name, extra) => ({ ...base, name, email: name + '@example.com', orgUuid: 'org-' + name, orgName: name + ' org', active: false, ...extra });
  const soon = Date.now() / 1000 + 7200;
  handleJson({ ...accountsInfo, type: 'accounts', accounts: [base,
    mk('beta', {}),
    mk('gamma', { walledUntil: soon, wallModel: 'fable', wallKind: 'weekly' }),
    mk('delta', { walledUntil: soon, wallModel: '', wallKind: 'weekly' })], bump: o });
}, o);
await page.evaluate(() => openAccounts());
await page.waitForSelector('#accountsbody .acct', W);
await acct(1);
const card = (name) => page.locator('#accountsbody .acct', { hasText: name + '@example.com' });
const rm = card('beta').locator('button.arm');
await rm.waitFor(W);
await rm.tap();
await page.waitForFunction(() => [...document.querySelectorAll('#accountsbody button.arm')].some(b => b.textContent === 'remove?'), null, W);
check('first tap arms, removes nothing', (await rm.textContent()) === 'remove?' && (await frames('accountRemove')).length === 0);
await acct(2);
check('armed state survives an accounts repaint', (await rm.textContent()) === 'remove?');
check('only that card is armed', await page.locator('#accountsbody button.arm.armed').count() === 1);
await card('beta').locator('.aname').tap();
await page.waitForFunction(() => !document.querySelector('#accountsbody button.arm.armed'), null, W);
check('a tap elsewhere disarms', (await rm.textContent()) === '✕' && (await frames('accountRemove')).length === 0);
await page.evaluate(() => { ACCT_RM_ARM_MS = 600; });
await rm.tap();
await page.waitForFunction(() => !!document.querySelector('#accountsbody button.arm.armed'), null, W);
await page.waitForFunction(() => !document.querySelector('#accountsbody button.arm.armed'), null, W);
check('the timeout disarms', (await frames('accountRemove')).length === 0);
await page.evaluate(() => { ACCT_RM_ARM_MS = 60000; });
await rm.tap();
await page.waitForFunction(() => !!document.querySelector('#accountsbody button.arm.armed'), null, W);
await rm.tap();
await page.waitForFunction(() => window.__sent.some(f => f.type === 'accountRemove'), null, W);
const rms = await frames('accountRemove');
check('second tap removes that plan', rms.length === 1 && rms[0].name === 'beta', JSON.stringify(rms));

console.log('5. a fable-only wall is not faded');
check('fable-walled card is not faded', !(await card('gamma').getAttribute('class')).includes('nocap'));
check('it says "Fable full"', /Fable full/.test(await card('gamma').innerText()));
check('a whole-plan wall still fades', (await card('delta').getAttribute('class')).includes('nocap'));
await page.evaluate(() => { accountsModal.hidden = true; });

console.log('6. header status messages hold');
await page.evaluate(() => { STATUS_HOLD_MS = 1500; refreshBreadcrumb(); });
const crumb = await page.evaluate(() => meta.textContent);
await page.evaluate(() => { meta.textContent = 'alerts on'; refreshBreadcrumb(); });
check('a repaint in the same tick leaves the message', await page.evaluate(() => meta.textContent) === 'alerts on');
await page.evaluate(() => new Promise(r => setTimeout(() => { refreshBreadcrumb(); r(); }, 200)));
check('a later repaint leaves it too', await page.evaluate(() => meta.textContent) === 'alerts on');
await page.waitForFunction((c) => meta.textContent === c, crumb, W);
check('the crumb comes back by itself after the hold', true);
await page.evaluate(() => { meta.textContent = 'reconnecting…'; refreshBreadcrumb(); });
check('a progress line is not held', await page.evaluate(() => meta.textContent) === crumb);

console.log('7. PM strip: no model picker, no archived state');
check('dead state is gone', await page.evaluate(() => typeof pmArchOpen === 'undefined' && typeof pmState === 'undefined'));
await page.evaluate(() => {
  pmThreads = [{ id: 't1', title: 'live thread' }, { id: 't2', title: 'old thread', archived: true }]; pmCurrent = 't1';
  const bar = document.createElement('div'); document.body.appendChild(bar); bar.id = 'probebar';
  renderPmBar(bar, false);
});
check('archived threads are not listed', await page.locator('#probebar .pmtab').count() === 1);
check('no model <select>', await page.locator('#probebar select').count() === 0);

console.log('8. iron description leaves out 🏠 qwen sessions');
const ctx = await page.evaluate(() => {
  const local = { ...sessionList[0], cid: 'qwen-1', engine: 'qwen', title: 'private local notes', desc: 'secret plan' };
  handleJson({ type: 'sessions', current: null, sessions: [...sessionList, local] });
  return ironDescContext({ id: 'ix', title: 'probe iron', keys: ['self'], pids: ['self'] });
});
check('context was built', typeof ctx === 'string' && ctx.includes('walnut parser work'), String(ctx));
check('the qwen session is not in it', !!ctx && !ctx.includes('private local notes') && !ctx.includes('secret plan'));

check('no page errors', errors.length === 0, errors.join(' | '));
await browser.close();
console.log(failed ? 'FAIL' : 'PASS');
process.exit(failed ? 1 : 0);
