// keepwordsprobe — typed words never vanish and never land in another session.
//
//   cd tools && node keepwordsprobe.mjs          (PAGE=/path/index.html to test another copy)
//
// The 12-21 audit's cases, each a real way text was lost, sent to the wrong
// session, or painted over. Direct mode first, then fleet mode, both against a
// stubbed WebSocket on a made-up host: no harness, no relay, no session.
// Exit code is non-zero if a check fails.

import { chromium } from 'playwright-core';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
function findChromium() {
  const cache = join(process.env.HOME, 'Library/Caches/ms-playwright');
  if (!existsSync(cache)) return null;
  for (const d of readdirSync(cache).filter(d => d.startsWith('chromium_headless_shell-')).sort().reverse())
    for (const arch of ['mac-arm64', 'mac-x64']) {
      const bin = join(cache, d, `chrome-headless-shell-${arch}`, 'chrome-headless-shell');
      if (existsSync(bin)) return bin;
    }
  return null;
}
const exec = findChromium();
if (!exec) { console.error('No cached playwright chromium found. Run: cd tools && npx playwright install chromium'); process.exit(2); }
const html = readFileSync(process.env.PAGE || join(ROOT, 'index.html'), 'utf8');
const browser = await chromium.launch({ executablePath: exec });

let failed = false;
const errors = [];
const check = (name, ok, got) => {
  console.log(`  ${ok ? '✓' : '✗'} ${name}${ok ? '' : ' — ' + JSON.stringify(got)}`);
  if (!ok) failed = true;
};
// `extra(route, url)` answers the page's own API calls; true = handled.
async function open(host, body, extra, query = '') {
  const page = await browser.newPage({ viewport: { width: 1000, height: 900 } });
  page.on('pageerror', e => errors.push(String(e)));
  await page.addInitScript(() => {
    window.__sent = []; window.__socks = [];
    class FakeWS {
      constructor(url) {
        this.url = url; this.readyState = 0; window.__socks.push(this);
        setTimeout(() => { this.readyState = 1; this.onopen && this.onopen({}); }, 0);
      }
      send(d) { window.__sent.push(d); }
      close() { this.readyState = 3; this.onclose && this.onclose({}); }
    }
    FakeWS.prototype.addEventListener = function () {};
    window.WebSocket = FakeWS;
    window.__rx = o => window.__socks[window.__socks.length - 1].onmessage({ data: JSON.stringify(o) });
    window.__sends = () => window.__sent.map(s => { try { return JSON.parse(s); } catch { return {}; } }).filter(f => f.type === 'send');
    window.__wait = ms => new Promise(r => setTimeout(r, ms));
  });
  await page.route(host + '/**', async route => {
    const url = route.request().url();
    if (extra && await extra(route, url)) return;
    if (new URL(url).pathname === '/') return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body });
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto(host + '/' + query, { waitUntil: 'domcontentloaded', timeout: 15000 });
  await page.waitForTimeout(600);
  return page;
}

// ── direct mode ─────────────────────────────────────────────────────────────
const PROJECTS = [{ pid: 'p1', name: 'alpha', repoUrl: 'https://github.com/x/alpha', kind: 'gh', status: 'ready', sessionCount: 2 }];
const SESSIONS = [{ cid: 'c1', pid: 'p1', title: 'one', alive: true, busy: false, pinned: 0, promptedAt: 1 },
                  { cid: 'c2', pid: 'p1', title: 'two', alive: true, busy: false, pinned: 5, promptedAt: 1 }];
let pmUp = true, turns = 0;
const p = await open('https://keepwords.probe', html, async (route, url) => {
  if (url.includes('/pm/api/chat')) {
    if (!pmUp) { await route.fulfill({ status: 502, json: { error: 'controller unreachable: refused' } }); return true; }
    setTimeout(() => { turns++; route.fulfill({ json: { reply: 'ok', trace: [] } }).catch(() => {}); }, 1200);
    return true;
  }
  if (url.includes('/pm/api/threads')) { await route.fulfill({ json: { threads: [{ id: 't1', title: 't', msgs: turns * 2 }], current: 't1' } }); return true; }
  if (url.includes('/pm/api/thread/messages')) { await route.fulfill({ json: { messages: [] } }); return true; }
  if (url.includes('/pm/')) { await route.fulfill({ json: {} }); return true; }
}, '?t=probe');
await p.evaluate(([projects, sessions]) => {
  __rx({ type: 'projects', projects, boot: 'b' }); __rx({ type: 'sessions', sessions }); currentPid = 'p1';
}, [PROJECTS, SESSIONS]);
await p.waitForTimeout(200);
let r;

console.log('markdown');
r = await p.evaluate(() => {
  const d = document.createElement('div');
  d.innerHTML = mdToHtml('see [r](https://a.co/`" onmouseover="alert(1)" x="`) and [ok](https://a.co/?a=1&b=2) `a "b"`') +
                mdToHtml('`x" onclick="y`[r](https://a.co/\uE0020\uE003)');
  const at = [...d.querySelectorAll('*')].flatMap(e => [...e.attributes].map(a => a.name));
  return { at, ok: [...d.querySelectorAll('a')].map(a => a.getAttribute('href')), code: [...d.querySelectorAll('code')].map(c => c.textContent) };
});
check('a link cannot smuggle an event handler in', !r.at.some(a => /^on/.test(a)), r);
check('…a plain link and quoted code still render', r.ok.includes('https://a.co/?a=1&b=2') && r.code.includes('a "b"'), r);

console.log('while a session spawns');
await p.evaluate(() => { openSession('c1'); newSession(); box.focus(); });
await p.keyboard.type('half a thought');
await p.evaluate(s => { __rx({ type: 'sessions', sessions: [...s, { cid: 'c3', pid: 'p1', title: 'new', alive: true }] }); __rx({ type: 'focus', cid: 'c3' }); }, SESSIONS);
r = await p.evaluate(() => [currentCid, box.value, localStorage.getItem('cc_draft:c3')]);
check('words typed in the gap are in the new session\'s composer', r[0] === 'c3' && r[1] === 'half a thought' && r[2] === r[1], r);

r = await p.evaluate(() => {
  box.value = ''; saveDraft(); openSession('c1'); newSession();
  __rx({ type: 'hello', cid: 'c1', cols: 1, rows: 1 });
  __sent.length = 0; box.value = 'typed for new'; sendMessage();
  return [currentCid, pendingSendText, __sends()];
});
check('a late hello from the old session does not take the next Enter', r[0] === null && r[1] === 'typed for new' && !r[2].length, r);

r = await p.evaluate(async () => {
  pendingNewFocus = false; pendingSendText = null; stashPending(null); clearNewFocusWatch();
  openSession('c1'); box.value = ''; saveDraft(); newSession();
  let ok; const a = { pending: true, name: 'x.png', done: new Promise(res => ok = res) };
  attachments = [a]; box.value = 'look at this photo'; sendMessage();
  __sent.length = 0; __rx({ type: 'focus', cid: 'c3' });
  a.pending = false; a.path = '/tmp/x.png'; ok(); await __wait(50);
  const kept = sessionStorage.getItem('cc_outbox:c3');
  await __wait(8200);
  return [kept, __sends()];
});
check('a photo message from the gap is kept for the new session', (r[0] || '').startsWith('look at this photo'), r);
check('…and delivered to it', r[1].length === 1 && r[1][0].cid === 'c3' && r[1][0].text === 'look at this photo /tmp/x.png', r);

r = await p.evaluate(async () => {
  navTo('sessions'); box.value = 'for the NEW session'; sendMessage();
  __sent.length = 0; location.hash = '#/p/p1/s/c2/tty'; await __wait(100);
  __rx({ type: 'focus', cid: 'c3' }); location.hash = '#/p/p1/s/c2/tty';
  await __wait(8300);
  return __sends();
});
check('a prompt queued for the new session never lands in the one on screen', !r.some(f => f.cid !== 'c3'), r);

console.log('composer');
r = await p.evaluate(async () => {
  pendingNewFocus = false; pendingSendText = null; stashPending(null); clearNewFocusWatch();
  openSession('c1'); localStorage.setItem('cc_draft:c2', 'unfinished draft for two'); box.value = 'dictated'; saveDraft();
  recOn = true; recEngine = 'sr'; rec = { stop() {} };
  __sent.length = 0; sendMessage(); openSession('c2'); await __wait(1100);
  return [__sends(), box.value, localStorage.getItem('cc_draft:c1')];
});
check('Enter with the mic on, then a tab switch: the other draft is not sent', !r[0].length && r[1] === 'unfinished draft for two', r);
check('…and the dictated words wait in their own session', r[2] === 'dictated', r);

r = await p.evaluate(async () => {
  openSession('c1'); await new Promise(res => term.write('OLD SCREEN', res));
  const line = () => term.buffer.active.getLine(0).translateToString(true);
  subscribe('c1', { soft: true });
  __rx({ type: 'hello', cid: 'c1', cols: term.cols, rows: term.rows }); await __wait(30);
  const during = line();
  paintPty(new TextEncoder().encode('NEW SCREEN')); await __wait(400);
  return [during, line()];
});
check('a reconnect keeps the screen until the replay is in', r[0] === 'OLD SCREEN' && r[1] === 'NEW SCREEN', r);

console.log('pin board');
await p.evaluate(() => navTo('pins'));
await p.click('.pinrow input'); await p.keyboard.type('go test');
const frame = () => p.evaluate(s => __rx({ type: 'sessions', sessions: s }), SESSIONS.map(s => ({ ...s, title: s.title + '!' })));
await frame();
r = await p.evaluate(() => { const i = document.querySelector('.pinrow input'); return [i.value, document.activeElement === i]; });
check('a sessions frame leaves the prompt being typed alone', r[0] === 'go test' && r[1], r);
await p.evaluate(() => document.activeElement.blur());
await p.waitForFunction(() => document.querySelector('.pincard .stitle').textContent === 'two!', null, { timeout: 5000 }).catch(() => {});
r = await p.evaluate(() => [document.querySelector('.pincard .stitle').textContent, document.querySelector('.pinrow input').value]);
check('leaving the input lets the repaint through, text kept', r[0] === 'two!' && r[1] === 'go test', r);
r = await p.evaluate(() => {
  const real = hsend; hsend = () => false;
  document.querySelector('.pinrow button').click(); hsend = real;
  const i = document.querySelector('.pinrow input'); return [i.value, i.placeholder];
});
check('link down: the prompt stays, no "sent ✓"', r[0] === 'go test' && !/sent/.test(r[1]), r);
await p.click('.pinrow input'); await p.evaluate(() => { __sent.length = 0; });
await p.click('.pinrow button');
r = await p.evaluate(() => [__sends(), document.querySelector('.pinrow input').value]);
check('a real click on 📤 sends it to that session', r[0].length === 1 && r[0][0].cid === 'c2' && r[1] === '', r);

console.log('PM');
await p.evaluate(() => openPM()); await p.waitForTimeout(400);
await p.evaluate(() => { box.value = 'first'; sendMessage(); }); await p.waitForTimeout(100);
r = await p.evaluate(() => { box.value = 'second message'; saveDraft(); sendMessage(); return [box.value, localStorage.getItem('cc_draft:pm:t1'), pmMessages.length]; });
check('Enter while the PM is answering keeps the message', r[0] === 'second message' && r[1] === r[0] && r[2] === 1, r);
await p.evaluate(() => { const e = pmCardEl({ id: 'd1', state: 'open', title: 't', question: 'q' }); pmfeed.appendChild(e); e.querySelector('[data-a=answer]').click(); });
await p.keyboard.type('abc'); await p.waitForTimeout(1700); await p.keyboard.type('def');
r = await p.evaluate(() => [document.querySelector('.pmcard textarea').value, box.value]);
check('a reply does not take the focus from a card answer', r[0] === 'abcdef' && r[1] === 'second message', r);
pmUp = false;
await p.evaluate(() => sendMessage()); await p.waitForTimeout(400);
r = await p.evaluate(() => [box.value, localStorage.getItem('cc_draft:pm:t1')]);
check('controller down: the message is back in the box', r[0] === 'second message' && r[1] === r[0], r);

r = await p.evaluate(() => {
  const old = { id: 'd8', state: 'open', machine: 'm', cid: 's', title: 't', question: 'q' };
  pmMessages.push({ who: 'bot', text: '', cards: [old] }); pmfeed.appendChild(pmCardEl(old));
  if (typeof pmSupersede === 'function') pmSupersede([{ ...old, id: 'd9' }]);
  const off = pmCardEl({ ...old, id: 'd7' }), on = pmCardEl({ ...old, id: 'd7' }); pmfeed.appendChild(on);
  pmCardGot(off, { ...old, id: 'd7', state: 'closed' }, true);
  return [pmfeed.querySelector('[data-did=d8]').dataset.state, on.dataset.state];
});
check('a newer card for a session retires the old one; an answer reaches the card on screen', r[0] === 'superseded' && r[1] === 'closed', r);

console.log('voice and Escape');
r = await p.evaluate(async () => {
  ttsOn = true; serverTts = true; const said = []; synth.speak = u => said.push(u.text);
  const real = window.fetch;
  window.fetch = (u, o) => new Promise((_, rej) => o.signal.addEventListener('abort', () => rej(new Error('abort'))));
  speak('stale line'); stopSpeech(); await __wait(50); window.fetch = real; ttsOn = false; return said;
});
check('a stopped line is not read by the other voice', !r.length, r);
r = await p.evaluate(() => {
  openSession('c1'); document.activeElement.blur(); showClosedLog();
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }));
  return [currentView(), closedlogEl.hidden];
});
const moves = await p.evaluate(async () => {
  __rx({ type: 'closed', closed: ['a', 'b', 'c'].map((c, i) => ({ cid: c, pid: 'p1', title: c, closed: 100 - i })) });
  showClosedLog(); renderClosedLog(); let n = 0;
  const mo = new MutationObserver(l => { n += l.filter(m => m.target === closedListEl).length; }); mo.observe(closedListEl, { childList: true });
  renderClosedLog(); await __wait(20); mo.disconnect(); closedlogEl.hidden = true;
  return [closedListEl.children.length, n];
});
check('repainting the closed list moves no row', moves[0] === 3 && moves[1] === 0, moves);
check('Escape closes the closed-sessions list, not the session', r[0] === 'tty' && r[1], r);
r = await p.evaluate(async () => {
  openSession('c1'); box.value = ''; saveDraft();
  recOn = true; recEngine = 'dg'; recPre = ''; recPost = ''; recWrote = ''; recCtx = activeDraftId; recTail = ''; recSkip = 0;
  const d = { q: [], tries: 0, done: false, got: false, creds: { proto: 'token', secret: 'x' }, t0: Date.now() };
  dg = d; dgOpen(d); await __wait(20);
  d.ws.onmessage({ data: JSON.stringify({ type: 'Results', is_final: false, channel: { alternatives: [{ transcript: 'hello there' }] } }) });
  d.ws.close(); await __wait(700);
  const mine = __socks.filter(s => /deepgram\.com/.test(s.url)).length;
  __socks = __socks.filter(s => !/deepgram\.com/.test(s.url));
  const out = [recOn, box.value, mine]; stopRec(); return out;
});
check('a Deepgram drop mid-dictation keeps the words and reconnects', r[0] && r[1].trim().toLowerCase() === 'hello there' && r[2] === 2, r);
await p.close();

// ── fleet mode ──────────────────────────────────────────────────────────────
console.log('fleet');
let words = 'oldword';
const f = await open('https://keepwordsfleet.probe', html.replace('<head>', '<head><script>window.__FLEET__=true;</script>'), async (route, url) => {
  if (!url.includes('/stt/words')) return false;
  if (route.request().method() === 'POST') { words = route.request().postData(); await route.fulfill({ body: 'ok' }); }
  else await route.fulfill({ body: words });
  return true;
});
const MACHINES = { type: 'machines', machines: [{ id: 'clawd-a', kind: 'machine', online: true }, { id: 'clawd-b', kind: 'machine', online: true }] };
await f.evaluate(m => { __rx({ type: 'prefs', inactive: [], irons: [] }); __rx(m); }, MACHINES);
await f.waitForTimeout(300);
await f.evaluate(() => openSettings()); await f.waitForTimeout(200);
await f.click('.settext'); await f.keyboard.press('End'); await f.keyboard.type('\nnewword');
await f.evaluate(() => document.activeElement.blur());
await f.evaluate(m => __rx(m), MACHINES); await f.waitForTimeout(1300);
r = await f.evaluate(() => localStorage.cc_stt_words);
check('a roster frame does not undo a fresh 🎤 word', r === 'oldword\nnewword' && words === r, [r, words]);
r = await f.evaluate(() => {
  handleMachineJson('clawd-a', { type: 'projects', projects: [{ pid: 'a1', name: 'zed', repoUrl: 'https://github.com/x/zed', kind: 'gh', status: 'ready' }] });
  applyIrons([{ id: 'i1', title: 'I', desc: '', tags: [], keys: ['name:zed'], created: 1 }]);
  const row = projectRows().find(x => x.name === 'zed'), was = !!ironForRow(row.id);
  ironAssign(row.id, 'i1'); const same = ironList[0].keys.length;
  ironAssign(row.id, ''); return [was, same, ironList[0].keys];
});
check('a project stored under its old key can leave the iron', r[0] && r[1] === 1 && !r[2].length, r);
r = await f.evaluate(async () => {
  handleMachineJson('clawd-a', { type: 'sessions', sessions: [{ cid: 's1', pid: 'a1', title: 'x', alive: true }] });
  currentMachine = 'clawd-a'; currentProjectKey = projectRows()[0].id; openSession('s1');
  await new Promise(res => term.write('SCREEN', res));
  let sentTo; const real = window.fetch, shrink = shrinkImage;
  window.fetch = async u => { sentTo = u; return new Response('{"path":"/tmp/x.png"}'); };
  shrinkImage = async x => { currentMachine = 'clawd-b'; return x; };
  await uploadFile(new File(['x'], 'x.png', { type: 'image/png' }));
  window.fetch = real; shrinkImage = shrink; currentMachine = 'clawd-a';
  __socks[__socks.length - 1].readyState = 3;
  reopenClosed({ cid: 'q', pid: 'b1', machine: 'clawd-b' });
  return [sentTo, currentMachine, currentCid, term.buffer.active.getLine(0).translateToString(true)];
});
check('an upload goes to the machine it was dropped on', /machine=clawd-a/.test(r[0]), r);
check('↩ bring back with the link down leaves the screen alone', r[1] === 'clawd-a' && r[2] === 's1' && r[3] === 'SCREEN', r);

check('no uncaught page errors', errors.length === 0, errors);
await browser.close();
process.exit(failed ? 1 : 0);
