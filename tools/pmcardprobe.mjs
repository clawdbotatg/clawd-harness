// pmcardprobe — the PM's needs-you cards, driven from a phone-sized browser.
//
//   cd tools && node pmcardprobe.mjs
//
// The PM's `present_decisions` tool turns its needs-you list into cards
// (controller/decisions.py; index.html pmCardEl). This taps all four buttons
// on an emulated phone and checks what was POSTed, what the card shows after,
// and that it is all still there after a reload. A plain markdown reply must
// render as before.
//
// Needs no live controller: every /pm/* call is answered here, so it never
// touches a real session. Exit code is non-zero if a check fails.

import { chromium } from 'playwright-core';
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = dirname(HERE);
const PORT = process.env.HARNESS_PORT || '8787';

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
let token = '';
try { token = readFileSync(join(ROOT, '.clawd-harness.token'), 'utf8').trim(); } catch {}

const browser = await chromium.launch({ executablePath: exec });
const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
                                       deviceScaleFactor: 2, serviceWorkers: 'block' });
const page = await ctx.newPage();

// -- fake controller ---------------------------------------------------------
const link = (cid) => ({ url: `http://127.0.0.1:${PORT}/#/p/self/s/${cid}`, path: `/#/p/self/s/${cid}`, port: Number(PORT) });
const card = (id, cid, title, question) => ({ id, machine: 'clawd-heart', cid, title, question, link: link(cid),
                                             state: 'open', text: '', at: 1, resolved_at: null, reopened: false });
const cards = {
  d1: card('d1', 'c1', 'tax export', 'It can write the export as CSV or PDF. Which one do you want?'),
  d2: card('d2', 'c2', 'old auth spike with a very long session title that has to wrap', 'Idle 9 days after the spike. Still need it?'),
  d3: card('d3', 'c3', 'slow refactor', 'Tests pass. Merge the refactor into main now?'),
  d6: card('d6', 'c6', 'shipped feature', 'The feature is merged. Close this session?'),
  d7: card('d7', 'c7', 'autopilot run', 'Autopilot finished its list. Close it?'),
  d4: card('d4', 'c4', '<img src=x onerror=window.__xss=1>', 'A title from a model is text, <b>never</b> markup.'),
};
const msgs = [
  { who: 'me', text: 'hi', trace: [] },
  { who: 'bot', text: 'plain reply — [open it](http://127.0.0.1:' + PORT + '/#/p/self)\n- one\n- two', trace: [] },
  { who: 'me', text: 'check in', trace: [] },
  { who: 'bot', text: 'cleared: nothing. 4 need you, cards below.', trace: [], cards: ['d1', 'd2', 'd3', 'd6', 'd7', 'd4'] },
];
const posts = [];
let statusPolls = 0, docDone = false;
const hydrate = () => msgs.map(m => m.cards ? { ...m, cards: m.cards.map(id => ({ ...cards[id] })) } : m);
const threads = () => ({ threads: [{ id: 't1', title: 'alpha', archived: false, count: 2, msgs: msgs.length, current: true }],
                         current: 't1', archived_count: 0 });
const json = (route, body) => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });

await page.route('**/pm/**', async route => {
  const p = new URL(route.request().url()).pathname.replace(/^\/pm/, '');
  const post = () => { try { return JSON.parse(route.request().postData() || '{}'); } catch { return {}; } };
  if (p === '/api/state') return json(route, { autonomy: 'auto', backend: 'claude', model: 'x', models: [], machines: [],
                                               attention_count: 0, harness: { base: '', token: '', port: 8787 } });
  if (p === '/api/threads') return json(route, threads());
  if (p === '/api/thread/messages') return json(route, { messages: hydrate() });
  if (p === '/api/decision') {
    const b = post(); if (b.action !== 'status') posts.push(b);
    const c = cards[b.id];
    if (b.action === 'status') { statusPolls++; if (docDone && c.state === 'documenting') c.state = 'documented'; return json(route, { ok: true, card: { ...c } }); }
    if (b.action === 'document' && b.id === 'd7') return json(route, { ok: false, error: "can't document and close: autopilot is on — turn it off first", card: { ...c } });
    if (b.action === 'document') { c.state = 'documenting'; return json(route, { ok: true, card: { ...c } }); }
    if (b.action === 'answer') { c.state = 'answered'; c.text = b.text; }
    else if (b.action === 'close') c.state = 'closed';
    else if (b.action === 'leave') c.state = 'left';
    else if (b.action === 'undo') { if (c.state === 'closed') { c.cid = 'c9'; c.link = link('c9'); c.reopened = true; } c.state = 'open'; }
    return json(route, { ok: true, card: { ...c } });
  }
  if (p === '/api/chat') {
    cards.d5 = card('d5', 'c5', 'live one', 'Presented in a live turn. OK?');
    msgs.push({ who: 'me', text: post().message, trace: [] }, { who: 'bot', text: 'one more.', trace: [], cards: ['d5'] });
    return json(route, { reply: 'one more.', trace: [], cards: [{ ...cards.d5 }] });
  }
  return json(route, {});
});

const errors = [];
page.on('pageerror', e => errors.push(String(e)));
let failed = false;
const check = (name, ok, detail) => {
  console.log(`  ${ok ? '✓' : '✗'} ${name}${ok || !detail ? '' : ' — ' + detail}`);
  if (!ok) failed = true;
};
const URL0 = `http://127.0.0.1:${PORT}/?t=${token}#/pm`;
const load = async () => { await page.goto(URL0, { waitUntil: 'networkidle', timeout: 15000 }); await page.waitForTimeout(1200); };
try { await load(); }
catch (e) { console.error(`Could not load the harness on :${PORT} — is server.py running?  (${e.message})`); await browser.close(); process.exit(2); }

const C = (id) => page.locator(`#pmfeed .pmcard[data-did="${id}"]`);
const state = (id) => C(id).getAttribute('data-state');
const shown = async (id, sel) => (await C(id).locator(sel).count()) > 0 && await C(id).locator(sel).first().isVisible();
const tap = async (id, a) => { await C(id).locator(`button[data-a="${a}"]`).tap(); await page.waitForTimeout(350); };

// -- render -------------------------------------------------------------------
check('one card per session', await page.locator('#pmfeed .pmcard').count() === 6);
const plain = page.locator('#pmfeed .msg.assistant').nth(0);
check('a plain markdown reply still renders (link, bullets, no cards)',
      await plain.locator('a[href*="#/p/self"]').count() === 1 && /• one/.test(await plain.innerText())
      && await plain.locator('.pmcard').count() === 0, await plain.innerText());
check('card shows the title, the machine and the question',
      /tax export/.test(await C('d1').innerText()) && /clawd-heart/.test(await C('d1').innerText())
      && /CSV or PDF/.test(await C('d1').innerText()));
check('the title is the deep link', (await C('d1').locator('a.pmc-t').getAttribute('href') || '').endsWith('/#/p/self/s/c1'));
const labels = await C('d1').locator('.pmc-acts button').allInnerTexts();
check('four buttons: Custom response / Close and ignore / Document and close / Leave open',
      labels.length === 4 && /Custom response/.test(labels[0]) && /Close and ignore/.test(labels[1])
      && /Document and close/.test(labels[2]) && /Leave open/.test(labels[3]),
      JSON.stringify(labels));
// The layout width is read from the page: headless mobile emulation lays this
// app out a little wider than the viewport (its scrolling chip strips), with
// or without cards.
const vw = await page.evaluate(() => innerWidth);
const boxes = await page.$$eval('#pmfeed .pmcard', els => els.map(e => {
  const r = e.getBoundingClientRect();
  const btns = [...e.querySelectorAll('.pmc-acts button')].map(b => b.getBoundingClientRect());
  return { right: r.right, left: r.left, over: e.scrollWidth - e.clientWidth,
           btnRight: Math.max(...btns.map(b => b.right)), btn: Math.min(...btns.map(b => b.height)),
           rows: new Set(btns.map(b => Math.round(b.top))).size,
           even: btns.length !== 4 || (Math.abs(btns[0].height - btns[1].height) < 1 && Math.abs(btns[2].height - btns[3].height) < 1) };
}));
check('cards fit a phone screen (nothing runs off the side, no label is cut)',
      boxes.every(b => b.left >= 0 && b.right <= vw && b.over <= 0 && b.btnRight <= b.right)
      && await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), JSON.stringify({ vw, boxes }));
check('four buttons sit two per row, and no label is clipped', boxes.every(b => b.rows === 2)
      && await page.$$eval('#pmfeed .pmc-acts button', els => els.every(b => b.scrollWidth <= b.clientWidth)),
      JSON.stringify(boxes.map(b => b.rows)));
check('button labels take two lines at most, and both buttons in a row are the same height', await page.$$eval('#pmfeed .pmc-acts button',
      els => els.every(b => b.getBoundingClientRect().height < 58))
      && boxes.every(b => b.even));
check('buttons are thumb-sized (≥ 40px tall)', boxes.every(b => b.btn >= 40), JSON.stringify(boxes.map(b => b.btn)));
check('a model-written title is shown as text, not run as markup',
      await page.evaluate(() => !window.__xss) && await C('d4').locator('img').count() === 0
      && /<img src=x/.test(await C('d4').locator('.pmc-t').innerText()));
await page.screenshot({ path: join(HERE, 'pmcardprobe-open.png') });

// -- Custom response ------------------------------------------------------------
await tap('d1', 'answer');
check('Custom response opens a text box (and hides the four buttons)',
      await shown('d1', 'textarea') && !(await shown('d1', '.pmc-acts')));
check('  …with the keyboard focus in it', await page.evaluate(() => document.activeElement?.closest('.pmcard')?.dataset.did === 'd1'));
await tap('d1', 'send');
check('  …an empty answer is not sent', posts.length === 0 && await state('d1') === 'open' && await shown('d1', '.pmc-err'));
await page.keyboard.type('PDF, and email it to me');
check('  …typing lands in the card, not the main composer',
      await C('d1').locator('textarea').inputValue() === 'PDF, and email it to me' && await page.inputValue('#box') === '');
await tap('d1', 'send');
check('  …Send posts the text for THAT card', JSON.stringify(posts[0]) === JSON.stringify({ id: 'd1', action: 'answer', text: 'PDF, and email it to me' }),
      JSON.stringify(posts));
check('  …and the card shows what he typed, with no buttons left',
      await state('d1') === 'answered' && /you answered: “PDF, and email it to me”/.test(await C('d1').innerText())
      && !(await shown('d1', '.pmc-acts')) && !(await shown('d1', 'textarea')), await C('d1').innerText());

// -- Close and ignore + undo ----------------------------------------------------
await tap('d2', 'close');
check('Close and ignore: one tap, no confirm dialog', posts[1]?.action === 'close' && posts[1]?.id === 'd2' && await state('d2') === 'closed');
check('  …the card says closed, offers undo, and drops its dead link',
      /closed and ignored/.test(await C('d2').innerText()) && await shown('d2', 'button[data-a="undo"]')
      && await C('d2').locator('a.pmc-t').getAttribute('href') === null);
await tap('d2', 'undo');
check('  …undo reopens it: buttons are back and the link points at the new session',
      posts[2]?.action === 'undo' && await state('d2') === 'open' && await shown('d2', '.pmc-acts')
      && (await C('d2').locator('a.pmc-t').getAttribute('href') || '').endsWith('/s/c9') && /reopened/.test(await C('d2').innerText()));
await tap('d2', 'close');

// -- Leave open -----------------------------------------------------------------
await tap('d3', 'leave');
check('Leave open: marked acknowledged, with undo', posts[4]?.action === 'leave' && await state('d3') === 'left'
      && /left open/.test(await C('d3').innerText()) && await shown('d3', 'button[data-a="undo"]'));

// -- Document and close ---------------------------------------------------------
await tap('d6', 'document');
check('Document and close: one tap, and the card says documenting', posts[5]?.action === 'document' && posts[5]?.id === 'd6'
      && await state('d6') === 'documenting' && /documenting…/.test(await C('d6').innerText())
      && !(await shown('d6', '.pmc-acts')) && !(await shown('d6', 'button[data-a="undo"]')), await C('d6').innerText());
await page.waitForTimeout(5600);
check('  …it keeps asking the controller while the session writes its handoff', statusPolls >= 1 && await state('d6') === 'documenting');
docDone = true;
await page.waitForTimeout(5600);
check('  …and turns to documented and closed by itself, with undo and no dead link',
      await state('d6') === 'documented' && /documented and closed/.test(await C('d6').innerText())
      && await shown('d6', 'button[data-a="undo"]') && await C('d6').locator('a.pmc-t').getAttribute('href') === null,
      await C('d6').innerText());
const pollsDone = statusPolls;
await tap('d7', 'document');
check('Document and close refused: the reason shows and the four buttons stay',
      await state('d7') === 'open' && /autopilot is on/.test(await C('d7').innerText()) && await shown('d7', '.pmc-acts'),
      await C('d7').innerText());
await tap('d7', 'leave');
check('  …and another button still works', await state('d7') === 'left');

// -- a half-typed answer + everything above survive a reload --------------------
await tap('d4', 'answer');
await page.keyboard.type('half typed');
await load();
check('after a reload every card shows its resolved state',
      await state('d1') === 'answered' && await state('d2') === 'closed' && await state('d3') === 'left' && await state('d4') === 'open'
      && await state('d6') === 'documented' && await state('d7') === 'left');
check('  …the typed answer is still on its card', /PDF, and email it to me/.test(await C('d1').innerText()));
check('  …and a half-typed answer is still in its box', await shown('d4', 'textarea')
      && await C('d4').locator('textarea').inputValue() === 'half typed');
await tap('d4', 'cancel');
check('  …Cancel brings the four buttons back', await shown('d4', '.pmc-acts'));

// -- cards on a LIVE reply ------------------------------------------------------
await page.fill('#box', 'anything else?');
await page.click('#send').catch(async () => { await page.press('#box', 'Enter'); });
await page.waitForTimeout(1500);
check('a live reply draws its cards under the text', await C('d5').count() === 1 && await shown('d5', '.pmc-acts'));
await tap('d5', 'leave');
check('  …and they work', await state('d5') === 'left');

check('a settled card stops polling', statusPolls === pollsDone, `${pollsDone} -> ${statusPolls}`);
check('no uncaught page errors', errors.length === 0, errors.join(' | '));
await page.evaluate(() => { const f = document.getElementById('pmfeed'); f.scrollTop = 0; });
const shot = join(HERE, 'pmcardprobe.png');
await page.screenshot({ path: shot });
console.log('\nscreenshots ->', join(HERE, 'pmcardprobe-open.png'), shot);
await browser.close();
if (failed) { console.error('FAILED: needs-you cards.'); process.exit(1); }
console.log('PASSED: needs-you cards work on a phone.');
