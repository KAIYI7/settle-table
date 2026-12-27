/**
 * Headless Chrome E2E for payment details on the settle-up screen (.scratch/payment-details/SPEC.md).
 *
 * Alice is owed RM 20 by Bob and RM 10 by Cara, each in their own browser profile. Covers adding
 * text and a QR image, metadata removal and shrinking, who sees what, copy, the QR viewer, a change
 * or removal while a payer is looking, a half-filled form surviving a poll, hostile text, errors,
 * settling up, and the 320 and 375px layouts.
 */
import { spawn } from 'node:child_process';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:net';
import { installSettled } from './settled.mjs';
import { assertReadable } from './contrast.mjs';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

function resolveChromePath() {
  const envPath = process.env.CHROME_BIN || process.env.CHROME_PATH || process.env.PUPPETEER_EXECUTABLE_PATH;
  if (envPath && existsSync(envPath)) return envPath;

  const platform = process.platform;
  const candidates = [];
  if (platform === 'win32') {
    const programFiles = process.env.ProgramFiles || '';
    const programFilesX86 = process.env['ProgramFiles(x86)'] || '';
    const localAppData = process.env.LOCALAPPDATA || '';
    candidates.push(
      programFiles ? join(programFiles, 'Google', 'Chrome', 'Application', 'chrome.exe') : '',
      programFilesX86 ? join(programFilesX86, 'Google', 'Chrome', 'Application', 'chrome.exe') : '',
      localAppData ? join(localAppData, 'Google', 'Chrome', 'Application', 'chrome.exe') : '',
      programFilesX86 ? join(programFilesX86, 'Microsoft', 'Edge', 'Application', 'msedge.exe') : '',
      programFiles ? join(programFiles, 'Microsoft', 'Edge', 'Application', 'msedge.exe') : ''
    );
  } else {
    candidates.push('/usr/bin/google-chrome-stable', '/usr/bin/google-chrome', '/usr/bin/chromium');
  }

  for (const p of candidates) {
    if (p && existsSync(p)) return p;
  }
  throw new Error('Chrome executable not found.');
}

function resolvePythonPath() {
  const envPath = process.env.PYTHON_BIN || process.env.PYTHON_PATH;
  if (envPath && existsSync(envPath)) return envPath;
  if (process.platform === 'win32') {
    const sysDrive = process.env.SystemDrive || '';
    const py314 = sysDrive ? join(sysDrive, 'Python314', 'python.exe') : '';
    const py312 = sysDrive ? join(sysDrive, 'Python312', 'python.exe') : '';
    if (py314 && existsSync(py314)) return py314;
    if (py312 && existsSync(py312)) return py312;
    return 'python';
  }
  return 'python3';
}

class CDPPage {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.id = 0;
    this.callbacks = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    this.ws.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.method === 'Page.javascriptDialogOpening') {
        this.send('Page.handleJavaScriptDialog', { accept: true });
      }
      if (msg.id && this.callbacks.has(msg.id)) {
        const { resolve, reject } = this.callbacks.get(msg.id);
        this.callbacks.delete(msg.id);
        if (msg.error) reject(new Error(msg.error.message));
        else resolve(msg.result);
      }
    };
  }

  async send(method, params = {}) {
    await this.ready;
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.callbacks.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expr) {
    const exprStr = typeof expr === 'function' ? `(${expr.toString()})()` : expr;
    const res = await this.send('Runtime.evaluate', {
      expression: exprStr,
      returnByValue: true,
      awaitPromise: true,
    });
    if (res.exceptionDetails) {
      throw new Error(`Evaluation failed in browser: ${JSON.stringify(res.exceptionDetails)}`);
    }
    return res.result?.value;
  }

  async navigate(url) {
    await this.send('Page.navigate', { url });
  }

  async waitFor(expr, timeoutMs = 15000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      try {
        const val = await this.evaluate(expr);
        if (val) return val;
      } catch (e) {}
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error(`Timeout waiting for expression: ${expr}`);
  }

  close() {
    try {
      this.ws.close();
    } catch (e) {}
  }
}

async function startChrome(chromeBin, port, dataDir) {
  const proc = spawn(chromeBin, [
    '--headless=new',
    `--remote-debugging-port=${port}`,
    '--remote-debugging-address=127.0.0.1',
    `--user-data-dir=${dataDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-networking',
    '--disable-default-apps',
    '--disable-gpu',
    '--no-sandbox',
    '--disable-dev-shm-usage',
    'about:blank',
  ]);

  let stderr = '';
  let spawnError;
  proc.on('error', (error) => {
    spawnError = error;
  });
  proc.stderr?.on('data', (d) => {
    stderr += d.toString();
  });

  try {
    let target = null;
    for (let i = 0; i < 300; i++) {
      if (spawnError) throw spawnError;
      if (proc.exitCode !== null) {
        throw new Error(`Chrome exited prematurely with code ${proc.exitCode} on port ${port}: ${stderr}`);
      }
      try {
        const selectedPort = Number((await fs.promises.readFile(join(dataDir, 'DevToolsActivePort'), 'utf8')).split('\n')[0]);
        if (!selectedPort) throw Error('Chrome has not published its port');
        const endpoint = `http://127.0.0.1:${selectedPort}/json/list`;
        const res = await fetch(endpoint);
        const list = await res.json();
        target = list.find((t) => t.type === 'page');
        if (target && target.webSocketDebuggerUrl) break;
      } catch (e) {}
      await new Promise((r) => setTimeout(r, 100));
    }

    if (!target || !target.webSocketDebuggerUrl) {
      proc.kill();
      throw new Error(`Could not connect to Chrome on port ${port} after 30s. Stderr: ${stderr}`);
    }

    const page = new CDPPage(target.webSocketDebuggerUrl);
    await page.send('Page.enable');
    await page.send('Runtime.enable');
    await installSettled(page);
    return { proc, page };
  } catch (error) {
    proc.kill();
    throw error;
  }
}

function assert(condition, message) {
  if (!condition) {
    throw new Error(`Assertion failed: ${message}`);
  }
}


function freePort() {
  return new Promise((resolve, reject) => {
    const probe = createServer();
    probe.once('error', reject);
    probe.listen(0, '127.0.0.1', () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

async function startServer(dir, name, accounts) {
  const port = await freePort();
  const origin = `http://127.0.0.1:${port}`;
  const env = { ...process.env };
  delete env.SETTLETABLE_ACCOUNTS_ENABLED;
  delete env.SETTLETABLE_GOOGLE_CLIENT_ID;
  delete env.SETTLETABLE_GOOGLE_CLIENT_SECRET;
  delete env.SETTLETABLE_GOOGLE_REDIRECT_URI;
  if (accounts) {
    env.SETTLETABLE_ACCOUNTS_ENABLED = '1';
    env.SETTLETABLE_GOOGLE_CLIENT_ID = '123456789012-e2eplaceholderclient00.apps.googleusercontent.com';
    env.SETTLETABLE_GOOGLE_CLIENT_SECRET = 'GOCSPX-e2e-placeholder';
    env.SETTLETABLE_GOOGLE_REDIRECT_URI = `${origin}/api/auth/google/callback`;
  }
  const proc = spawn(resolvePythonPath(), ['-u', join(REPO_ROOT, 'tools', 'run_demo.py'), '--host', '127.0.0.1',
    '--port', String(port), '--db', join(dir, `${name}.sqlite`), '--mock-ocr', '--mock-notion'], { cwd: REPO_ROOT, env });
  let spawnError;
  proc.on('error', (error) => { spawnError = error; });
  proc.stderr.on('data', (d) => process.stderr.write(d));
  for (let i = 0; i < 150; i++) {
    if (spawnError) throw spawnError;
    if (proc.exitCode !== null) throw new Error(`${name} server exited with ${proc.exitCode}`);
    try {
      const res = await fetch(`${origin}/api/public-config`);
      if (res.ok) {
        const cfg = await res.json();
        if (Boolean(cfg.accounts_enabled) === accounts) return { proc, origin };
      }
    } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
  proc.kill();
  throw new Error(`${name} server did not start`);
}

const PAGE_HELPERS = `
  window.__post = (u, b) => fetch(u, { method: 'POST', credentials: 'same-origin',
    headers: { 'X-SettleTable-Action': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(b) })
    .then(async (r) => ({ status: r.status, body: await r.json().catch(() => null) }));
  window.__get = (u) => fetch(u, { credentials: 'same-origin' })
    .then(async (r) => ({ status: r.status, body: await r.json().catch(() => null) }));
  window.__setValue = (id, value) => {
    const el = document.getElementById(id);
    el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
  };
  true;
`;

function browserHelpers(page) {
  const ev = (expression) => page.evaluate(expression);
  const wait = (expression, ms = 15000) => page.waitFor(expression, ms);
  const load = async (url, ready) => {
    await page.navigate('about:blank');
    await wait("location.href === 'about:blank'");
    await page.navigate(url);
    await wait(`document.readyState === 'complete' && (${ready})`);
    await ev(PAGE_HELPERS);
  };
  const click = (selector) => ev(`document.querySelector(${JSON.stringify(selector)}).click(); true`);
  const text = (selector) => ev(`document.querySelector(${JSON.stringify(selector)})?.innerText ?? null`);
  return { ev, wait, load, click, text };
}

// Optional evidence: set SETTLETABLE_SCREENSHOT_DIR to save PNGs.
async function screenshot(page, name) {
  const outDir = process.env.SETTLETABLE_SCREENSHOT_DIR;
  if (!outDir) return;
  const shot = await page.send('Page.captureScreenshot', { format: 'png' });
  await fs.promises.mkdir(outDir, { recursive: true });
  await fs.promises.writeFile(join(outDir, `${name}.png`), Buffer.from(shot.data, 'base64'));
}

const MEAL = 'pay-details-e2e-1a2b3c';
const PAY = `/api/meals/${MEAL}/payment-details`;

// A large noisy JPEG that carries a fake GPS tag, as a phone photo would.
const CHOOSE_PHOTO = `(async () => {
  const c = document.createElement('canvas'); c.width = 2400; c.height = 1800;
  const x = c.getContext('2d'); const d = x.createImageData(c.width, c.height);
  let n = 7; for (let i = 0; i < d.data.length; i += 4) {
    n = (n * 1103515245 + 12345) & 0x7fffffff; const v = n & 255;
    d.data[i] = v; d.data[i + 1] = (v * 3) & 255; d.data[i + 2] = (v * 7) & 255; d.data[i + 3] = 255; }
  x.putImageData(d, 0, 0);
  const jpeg = new Uint8Array(await (await new Promise((r) => c.toBlob(r, 'image/jpeg', 0.8))).arrayBuffer());
  const tag = new TextEncoder().encode('Exif\\0\\0GPSSECRET-3.1390N-101.6869E');
  const seg = new Uint8Array(4 + tag.length); seg.set([0xff, 0xe1, 0, tag.length + 2]); seg.set(tag, 4);
  const file = new File([jpeg.slice(0, 2), seg, jpeg.slice(2)], 'qr.jpg', { type: 'image/jpeg' });
  window.__sourceSize = file.size;
  const t = new DataTransfer(); t.items.add(file);
  const input = document.getElementById('pay-qr-input'); input.files = t.files;
  input.dispatchEvent(new Event('change', { bubbles: true })); return true;
})()`;

const chooseFile = (bytes, type) => `(() => {
  const t = new DataTransfer(); t.items.add(new File([${bytes}], 'x', { type: '${type}' }));
  const input = document.getElementById('pay-qr-input'); input.files = t.files;
  input.dispatchEvent(new Event('change', { bubbles: true })); return true;
})()`;

const LAYOUT = `(() => JSON.stringify({
  overflow: document.documentElement.scrollWidth - window.innerWidth,
  small: [...document.querySelectorAll('.pay-to button, .pay-mine button, .pay-mine input:not([hidden]), #pay-qr-dialog a, #pay-qr-dialog button')]
    .map((el) => [el.id || el.textContent.trim(), Math.round(el.getBoundingClientRect().width), Math.round(el.getBoundingClientRect().height)])
    .filter(([, w, h]) => w < 44 || h < 44),
}))()`;

async function main() {
  console.log('--- Payment details E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-pay-e2e-'));
  const chromes = [];
  let server;
  try {
    server = await startServer(dir, 'pay', false);
    const O = server.origin;
    const chromeBin = resolveChromePath();
    for (const name of ['alice', 'bob', 'cara']) chromes.push(await startChrome(chromeBin, 0, join(dir, `profile-${name}`)));
    const [alice, bob, cara] = chromes.map((c) => ({ page: c.page, ...browserHelpers(c.page) }));
    for (const b of [alice, bob, cara]) {
      await b.page.send('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true });
      await b.page.send('Browser.grantPermissions', { origin: O, permissions: ['clipboardReadWrite', 'clipboardSanitizedWrite'] }).catch(() => {});
    }
    const inMeal = "document.getElementById('peer-settlement-card')";

    console.log('[1/11] Finalized meal: Alice paid RM 60; Bob owes 20, Cara owes 10...');
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: 'Bob', organizer: false },
      { id: 'cara', name: 'Cara', organizer: false }] })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const apply = async (body, meal = MEAL) => {
      const r = await alice.ev(`(async () => { const s = (await __get('/api/meals/${meal}/snapshot')).body;
        const fill = { revision: s.revision, fin: s.financial_revision, digest: s.receipt_digest,
          item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
        return __post('/api/meals/${meal}/apply', { command_id: 'c-' + crypto.randomUUID(), ...(${body})(fill) }); })()`);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
      return r.body;
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt: {
      items: [{ id: 'i1', label: 'Pasta', quantity: [1, 1], line_sen: 3000 }, { id: 'i2', label: 'Pizza', quantity: [1, 1], line_sen: 2000 },
        { id: 'i3', label: 'Soup', quantity: [1, 1], line_sen: 1000 }], adjustments: [], subtotal_sen: 6000, total_sen: 6000, included_tax_sen: 0 } })`);
    for (const [who, item] of [['alice', 'i1'], ['bob', 'i2'], ['cara', 'i3']]) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${item}', quantity: 1,
        expected_item_revision: f.item['${item}'], expected_financial_revision: f.fin })`);
    }
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_revision: f.revision, expected_financial_revision: f.fin })");
    await apply("(f) => ({ kind: 'RecordContribution', expected_revision: f.revision, participant_id: 'alice', amount_sen: 6000, payment_method: 'card' })");
    for (const [b, who] of [[bob, 'bob'], [cara, 'cara']]) {
      const invite = await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: '${who}', invite_ttl: 3600 })`);
      await b.load(`${O}/`, "document.getElementById('create-meal-form')");
      const joined = await b.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(invite.body.token)} })`);
      assert(joined.status === 200, `${who} could not join`);
      await b.load(`${O}/#/meal/${MEAL}`, inMeal);
    }
    await alice.load(`${O}/#/meal/${MEAL}`, inMeal);
    assert((await bob.text('.pay-to-empty'))?.includes("Alice hasn't added payment details yet"), 'Bob should see that nothing was added');
    assert(await bob.ev("document.getElementById('my-payment-details') === null"), 'someone who owes has nothing to fill in');

    console.log('[2/11] Form errors, and a half-filled form surviving a redraw...');
    await alice.click('#pay-edit-btn');
    assert(await alice.ev("document.activeElement.id") === 'pay-account-input', 'the form should take focus');
    await alice.click('#pay-save-btn');
    assert((await alice.text('#pay-form-error')).includes('Add a phone or account number'), 'an empty form explains what is missing');
    await alice.ev(`(async () => { ${chooseFile("'not an image'", 'image/png')}; return true; })()`);
    await alice.wait("document.getElementById('pay-form-error').textContent.includes(\"can't be used\")");
    await alice.ev("__setValue('pay-account-input', '\\u202a012\\u2011345\\u00a06789\\u202c'); __setValue('pay-label-input', 'Maybank, <b>Alice</b> & \"co\"'); true");
    await alice.ev("document.getElementById('pay-label-input').focus(); true");
    await alice.ev('__settled().then(updateMealUI)');
    assert(await alice.ev("document.getElementById('pay-account-input').value.includes('6789')"), 'typed text must survive a redraw');
    assert(await alice.ev("document.activeElement.id") === 'pay-label-input', 'focus must survive a redraw');

    console.log('[3/11] QR image is shrunk and loses its metadata...');
    await alice.ev(`window.__realBitmap = window.createImageBitmap; window.createImageBitmap = async (f) => {
      await new Promise((r) => { window.__releaseImage = r; }); return window.__realBitmap(f); }; true`);
    await alice.ev(`{ ${CHOOSE_PHOTO.replace('(async () => {', 'window.__photo = (async () => {')}; true }`);
    await alice.wait("document.getElementById('pay-save-btn').disabled && window.__releaseImage");
    assert((await alice.text('#pay-save-btn')).includes('Preparing image'), 'Save must wait for the image');
    await alice.ev("document.getElementById('pay-form').requestSubmit(); true");
    assert(await alice.ev(`fetch('${PAY}/alice/qr').then((r) => r.status)`) === 404, 'nothing is saved while the image is prepared');
    await alice.ev('window.__releaseImage(); window.createImageBitmap = window.__realBitmap; true');
    await alice.wait("document.querySelector('.pay-qr-preview')?.naturalWidth > 0", 30000);
    await screenshot(alice.page, 'owner-form-375');
    let layout = JSON.parse(await alice.ev(LAYOUT));
    assert(layout.overflow <= 0 && layout.small.length === 0, `form layout at 375px: ${JSON.stringify(layout)}`);
    await alice.click('#pay-save-btn');
    await alice.wait("!document.getElementById('pay-form') && document.getElementById('pay-qr-mine')");
    const stored = await alice.ev(`(async () => { const r = await fetch('${PAY}/alice/qr'); const b = new Uint8Array(await r.arrayBuffer());
      const bmp = await createImageBitmap(new Blob([b])); let s = ''; for (const v of b) s += String.fromCharCode(v);
      return { status: r.status, size: b.length, source: window.__sourceSize, w: bmp.width, h: bmp.height, gps: s.includes('GPSSECRET'), exif: s.includes('Exif') }; })()`);
    assert(stored.status === 200 && stored.size <= 512 * 1024 && Math.max(stored.w, stored.h) <= 1400, `stored image ${JSON.stringify(stored)}`);
    assert(!stored.gps && !stored.exif, 'photo metadata must not be stored');
    console.log(`   ${stored.source} bytes became ${stored.size} (${stored.w}x${stored.h})`);

    console.log('[4/11] The people told to pay see it without reloading; text is not treated as HTML...');
    for (const b of [bob, cara]) {
      await b.wait("document.querySelector('.pay-to .pay-to-account')");
      assert(await b.text('.pay-to-account') === '012-345 6789', 'account text');
      assert(await b.text('.pay-to-label') === 'Maybank, <b>Alice</b> & "co"', `label text, got ${await b.text('.pay-to-label')}`);
      assert(await b.ev("document.querySelectorAll('.pay-to').length") === 1, 'shown once, next to the amount');
      assert(await b.ev("document.getElementById('my-payment-details') === null"), 'no form for a payer');
    }
    await bob.ev("document.querySelector('.pay-to').scrollIntoView({ block: 'center' }); true");
    await screenshot(bob.page, 'payer-375');
    assert(await bob.ev(`(() => { const qr = document.querySelectorAll('.pay-qr-btn'); const sent = document.querySelectorAll('.diner-report-sent-btn');
      return qr.length === 1 && sent.length === 1 && qr[0].getBoundingClientRect().bottom <= sent[0].getBoundingClientRect().top; })()`), 'first how to pay, then "I\'ve Sent Payment", each once');
    await assertReadable(bob.ev, 'the payer', 'You Owe', '012-345 6789', "I've Sent Payment");

    console.log('[5/11] Copy, and the QR viewer...');
    await bob.ev("window.__copied = null; navigator.clipboard.writeText = async (t) => { window.__copied = t; }; true");
    await bob.click('.pay-copy-btn');
    await bob.wait("window.__copied !== null");
    assert(await bob.ev('window.__copied') === '012-345 6789', 'copies the number only');
    await bob.ev("document.querySelector('.pay-qr-btn').focus(); document.querySelector('.pay-qr-btn').click(); true");
    await bob.wait("document.querySelector('#pay-qr-dialog[open] .pay-qr-full')?.naturalWidth > 0");
    assert(await bob.ev("document.activeElement.id") === 'pay-qr-close-btn', 'the viewer takes focus');
    assert((await bob.text('#pay-qr-title')) === 'Pay Alice', 'the viewer names who is paid');
    const owed = await bob.ev("formatSen(state.snapshot.settlement.suggested_transfers.find((t) => t.sender_id === 'bob').amount_sen)");
    const amountAt = JSON.parse(await bob.ev(`JSON.stringify(['.pay-qr-amount', '.pay-qr-full'].map((s) => document.querySelector('#pay-qr-dialog ' + s)?.getBoundingClientRect()))`));
    assert(await bob.text('.pay-qr-amount') === owed && amountAt[0].bottom <= amountAt[1].top, `the amount stands above the code: ${owed}, ${JSON.stringify(amountAt)}`);
    await screenshot(bob.page, 'payer-qr-375');
    for (const width of [375, 320]) {
      await bob.page.send('Emulation.setDeviceMetricsOverride', { width, height: 640, deviceScaleFactor: 1, mobile: true });
      layout = JSON.parse(await bob.ev(LAYOUT));
      assert(layout.overflow <= 0 && layout.small.length === 0, `payer layout at ${width}px: ${JSON.stringify(layout)}`);
    }
    await bob.ev('__settled().then(updateMealUI)');
    assert(await bob.ev("Boolean(document.querySelector('#pay-qr-dialog[open]'))"), 'a redraw must not close the viewer');
    // Reported meanwhile, for example in another tab: only the rest is still to pay.
    const report = (sen) => bob.ev(`(async () => { const s = (await __get('/api/meals/' + state.mealId + '/snapshot')).body;
      return (await __post('/api/meals/' + state.mealId + '/apply', { kind: 'ReportTransfer', command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision,
        sender_id: 'bob', receiver_id: 'alice', amount_sen: ${sen}, note: null })).body.report_id; })()`);
    const takeBack = (id) => bob.ev(`(async () => { const s = (await __get('/api/meals/' + state.mealId + '/snapshot')).body;
      return (await __post('/api/meals/' + state.mealId + '/apply', { kind: 'CancelTransfer', command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision, report_id: '${id}' })).status; })()`);
    const owedSen = await bob.ev("state.snapshot.settlement.suggested_transfers.find((t) => t.sender_id === 'bob').amount_sen");
    const part = await report(100);
    await bob.wait(`document.querySelector('#pay-qr-dialog .pay-qr-amount').innerText === formatSen(${owedSen - 100})`);
    const rest = await report(owedSen - 100);
    await bob.wait("!document.getElementById('pay-qr-dialog')");
    assert((await bob.text('#alert-container')).includes("You don't need to send this payment now."), 'the payer is told why it closed');
    assert(await takeBack(rest) === 200, 'taken back');
    await bob.wait("document.querySelector('.pay-qr-btn')");
    await bob.click('.pay-qr-btn');
    await bob.wait("document.querySelector('#pay-qr-dialog[open]')");
    // Refused while the code is open: the amount to pay would grow by money that may be on its way.
    await alice.ev(`(async () => { const s = (await __get('/api/meals/' + state.mealId + '/snapshot')).body;
      return (await __post('/api/meals/' + state.mealId + '/apply', { kind: 'DeclineTransfer', command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision,
        report_id: '${part}', reason: null })).status; })()`);
    await bob.wait("!document.getElementById('pay-qr-dialog')");
    assert((await bob.text('#alert-container')).includes("Alice marked your RM 1.00 as not received. Don't send it again yet."), 'the payer is told why it closed');
    await bob.ev("document.querySelector('.pay-qr-btn').focus(); document.querySelector('.pay-qr-btn').click(); true");
    await bob.wait("document.querySelector('#pay-qr-dialog[open]')");
    assert((await bob.text('#pay-qr-dialog')).includes("Alice marked your RM 1.00 as not received. Don't send it again yet."), 'the viewer repeats the warning');
    await bob.page.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await bob.wait("!document.getElementById('pay-qr-dialog')");
    await bob.wait("document.activeElement.classList.contains('pay-qr-btn')");

    console.log('[6/11] A QR code replaced while the payer is looking is taken off their screen...');
    await bob.click('.pay-qr-btn');
    await bob.wait("document.querySelector('#pay-qr-dialog[open]')");
    await alice.click('#pay-edit-btn');
    assert(await alice.ev("document.getElementById('pay-account-input').value") === '012-345 6789', 'the form starts from what is saved');
    await alice.ev(`(async () => { const c = document.createElement('canvas'); c.width = c.height = 300; c.getContext('2d').fillRect(50, 50, 99, 99);
      const b = await new Promise((r) => c.toBlob(r)); const t = new DataTransfer(); t.items.add(new File([b], 'q.png', { type: 'image/png' }));
      const i = document.getElementById('pay-qr-input'); i.files = t.files; i.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await alice.wait("document.querySelector('.pay-qr-preview')?.naturalWidth === 300");
    await alice.click('#pay-save-btn');
    await bob.wait("!document.getElementById('pay-qr-dialog')");
    assert((await bob.text('#alert-container')).includes('Alice changed their payment details'), 'the payer is told why');

    console.log('[7/11] Text-only edits keep the image; leaving the form without saving changes nothing...');
    await alice.wait("document.getElementById('pay-edit-btn')");
    await alice.click('#pay-edit-btn');
    await alice.ev("__setValue('pay-account-input', '999'); true");
    await alice.click('#pay-cancel-btn');
    assert(await alice.text('.pay-mine .pay-to-account') === '012-345 6789', 'cancel keeps the saved number');
    await alice.click('#pay-edit-btn');
    await alice.ev("__setValue('pay-account-input', '555 <i>0000</i>'); true");
    await alice.click('#pay-save-btn');
    await bob.wait("document.querySelector('.pay-to-account')?.innerText === '555 <i>0000</i>' && document.querySelector('.pay-qr-btn')");

    console.log('[8/11] Settling ends access...');
    await alice.wait("document.getElementById('pay-edit-btn')");
    await alice.click('#pay-edit-btn');
    await alice.ev("__setValue('pay-account-input', '5550000'); true");
    await alice.click('#pay-save-btn');
    await bob.ev('stopPolling(); true');
    await alice.wait("document.querySelector('.pay-mine .pay-to-account')?.innerText === '5550000'");
    await bob.ev("window.__t = Date.now(); document.dispatchEvent(new Event('visibilitychange')); true");
    await bob.wait("document.querySelector('.pay-to-account')?.innerText === '5550000'");
    assert(await bob.ev('Date.now() - window.__t') < 2500, 'coming back to the tab must refresh at once');
    // No answer at all: requests that hang, not ones that fail. Another form must survive it.
    await bob.ev(`document.querySelector('.pay-to').closest('.card').insertAdjacentHTML('beforeend', '<input id="probe" value="typed">');
      window.__fetch = window.fetch; window.fetch = () => new Promise(() => {}); true`);
    const staleShown = "[...document.querySelectorAll('.pay-to-stale')].some((e) => e.offsetParent)";
    assert(!(await bob.ev(staleShown)), 'no warning while the server answers');
    await bob.wait(staleShown, 20000);
    assert(await bob.ev("document.getElementById('probe')?.value") === 'typed', 'the warning must not redraw the page');
    await bob.ev('window.fetch = window.__fetch; true');
    await bob.wait(`document.querySelector('.pay-to') && !${staleShown}`);
    assert(await bob.ev("document.getElementById('probe')?.value") === 'typed', 'recovering must not redraw the page');
    await bob.click('.pay-qr-btn');
    await bob.wait("document.querySelector('#pay-qr-dialog[open]')");
    await apply("(f) => ({ kind: 'RecordTransfer', expected_revision: f.revision, sender_id: 'bob', receiver_id: 'alice', amount_sen: 2000, note: null })");
    await bob.wait("!document.querySelector('.pay-to') && !document.getElementById('pay-qr-dialog')");
    assert((await bob.text('#alert-container')).includes("don't need to pay Alice"), 'a recorded payment must not read like a request to pay again');
    assert(await bob.ev(`fetch('${PAY}/alice/qr').then((r) => r.status)`) === 404, 'a settled payer can no longer load the image');
    assert(await cara.ev("Boolean(document.querySelector('.pay-to'))"), 'Cara still owes and still sees it');

    console.log('[9/11] Removing...');
    await alice.click('#pay-remove-btn');
    await alice.wait("document.getElementById('pay-edit-btn')?.textContent.includes('Add payment details')");
    await cara.wait("document.querySelector('.pay-to-empty')");
    assert((await cara.text('#alert-container')).includes("Alice's payment details were removed"), 'the payer is told they were removed');
    await apply("(f) => ({ kind: 'RecordTransfer', expected_revision: f.revision, sender_id: 'cara', receiver_id: 'alice', amount_sen: 1000, note: null })");
    await alice.wait("state.snapshot.settlement.is_settled && !document.getElementById('my-payment-details')");

    await alice.wait("document.getElementById('settlement-status-badge')?.innerText.includes('All Debts Settled')");
    await assertReadable(alice.ev, 'a settled bill', 'All Debts Settled');

    console.log('[10/11] An organizer who owes a diner sees that diner\'s details once...');
    const second = `${MEAL}-2`;
    await alice.ev(`__post('/api/meals/${second}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: 'Bob', organizer: false }] })`);
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt: {
      items: [{ id: 'i1', label: 'Tea', quantity: [1, 1], line_sen: 900 }], adjustments: [], subtotal_sen: 900, total_sen: 900, included_tax_sen: 0 } })`, second);
    await apply("(f) => ({ kind: 'AssignParticipantQuantity', participant_id: 'alice', item_id: 'i1', quantity: 1, expected_item_revision: f.item.i1, expected_financial_revision: f.fin })", second);
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt_digest: f.digest })", second);
    await apply("(f) => ({ kind: 'Finalize', expected_revision: f.revision, expected_financial_revision: f.fin })", second);
    await apply("(f) => ({ kind: 'RecordContribution', expected_revision: f.revision, participant_id: 'bob', amount_sen: 900, payment_method: 'cash' })", second);
    const again = await alice.ev(`__post('/api/meals/${second}/invitations', { participant_id: 'bob', invite_ttl: 3600 })`);
    await bob.ev(`__post('/api/meals/${second}/invitations/redeem', { invitation_token: ${JSON.stringify(again.body.token)} })`);
    await bob.load(`${O}/#/meal/${second}`, "document.getElementById('pay-edit-btn')");
    await bob.click('#pay-edit-btn');
    await bob.ev("__setValue('pay-account-input', '777'); true");
    await bob.ev(`(async () => { const c = document.createElement('canvas'); c.width = c.height = 200; c.getContext('2d').fillRect(9, 9, 99, 99);
      const b = await new Promise((r) => c.toBlob(r)); const t = new DataTransfer(); t.items.add(new File([b], 'q.png', { type: 'image/png' }));
      const i = document.getElementById('pay-qr-input'); i.files = t.files; i.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await bob.wait("document.querySelector('.pay-qr-preview')?.naturalWidth === 200");
    await bob.click('#pay-save-btn');
    await bob.wait("document.getElementById('pay-edit-btn')");
    await alice.load(`${O}/#/meal/${second}`, "document.querySelector('.pay-to')");
    assert(await alice.ev("document.querySelectorAll('.pay-to').length") === 1, 'shown once to the organizer');
    assert(await alice.text('.pay-to-account') === '777', 'the organizer sees the diner\'s number');

    await assertReadable(bob.ev, 'a diner who is owed', 'To Recover');

    console.log('[11/11] Another seat in the same browser, leaving the meal, and an ended session...');
    const viewerOpen = "document.querySelector('#pay-qr-dialog[open]')";
    await alice.click('.pay-qr-btn');
    await alice.wait(viewerOpen);
    await alice.ev(`location.hash = '#/join/${second}'; true`);
    await alice.wait("document.getElementById('join-name-input') && !document.getElementById('pay-qr-dialog')");
    assert(await alice.ev('state.mealId === null && !state.pollTimer'), 'the join page must stop polling the meal it came from');
    await alice.ev(`location.hash = '#/meal/${second}'; true`);
    await alice.wait("document.querySelector('.pay-qr-btn')");
    await alice.click('.pay-qr-btn');
    await alice.ev(`renderCredentialConflict('${second}'); true`);
    assert(await alice.ev("!document.querySelector('#pay-qr-dialog[open]')"), 'a seat conflict closes the viewer');
    await alice.load(`${O}/#/meal/${second}`, "document.querySelector('.pay-qr-btn')");
    await alice.click('.pay-qr-btn');
    await alice.wait(viewerOpen);
    await bob.click('#pay-edit-btn');
    await bob.ev("stopPolling(); __setValue('pay-account-input', 'bobs-number'); true");
    // Another tab moves this browser to Alice's seat: take over the cookie through organizer recovery.
    const claim = await alice.ev(`__post('/api/meals/${second}/organizer-claims', { claim_ttl: 600 })`);
    const moved = await bob.ev(`__post('/api/meals/${second}/organizer-claims/claim', { claim_token: ${JSON.stringify(claim.body.token)} })`);
    assert(moved.status === 200, `recovery ${JSON.stringify(moved)}`);
    await bob.click('#pay-save-btn');
    await bob.wait("document.querySelector('#alert-container').textContent.includes('different seat')");
    await bob.wait("state.currentUserId === 'alice' && !document.getElementById('pay-form') && !state.payForm");
    assert(await bob.ev("state.snapshot.payment_details.every((d) => d.account !== 'bobs-number')"), 'the number must not land on another seat');
    await alice.wait("document.querySelector('.pay-to-empty')?.textContent.includes('session ended')");
    assert((await alice.text('.pay-to-empty')).includes('organizer recovery link'), 'an organizer is pointed to the recovery link');
    assert(await alice.ev("!document.querySelector('.pay-to-account') && !document.getElementById('my-payment-details')"), 'details are hidden after the session ends');
    assert(await alice.ev("!document.querySelector('#pay-qr-dialog[open]') && !state.pollTimer"), 'an ended session closes the viewer');
    // A session that works again brings back live updates, and the notice does not follow them.
    await alice.ev(`window.__realFetch = window.fetch; window.fetch = async () => new Response(JSON.stringify({ ...window.__snap }), { status: 200 });
      window.__snap = { ...state.snapshot }; fetchSnapshot(true)`);
    assert(await alice.ev("Boolean(state.pollTimer) && state.payNotice === ''"), 'polling restarts after the session recovers');
    // A late 401 about a meal the person has left says nothing about the one on screen.
    await alice.ev(`window.fetch = () => new Promise((r) => { window.__late = () => r(new Response('{"error":"invalid_session"}', { status: 401 })); });
      stopPolling(); window.__pending = fetchSnapshot(); state.mealId = 'another-meal'; window.__late(); window.__pending.then(() => true)`);
    assert(await alice.ev("state.payNotice === ''"), 'a late 401 from another meal must be ignored');
    await alice.ev("hidePayDetails(); window.fetch = window.__realFetch; location.hash = '#/'; true");
    await alice.ev(`location.hash = '#/meal/${MEAL}'; true`);
    await alice.wait("state.payNotice === ''");
    await bob.ev("state.payForm = { mealId: 'x', seat: 'x' }; location.hash = '#/'; true");
    await bob.wait('state.payForm === null');

    console.log('✅ Payment details E2E passed');
  } finally {
    for (const c of chromes) { c.page.close(); c.proc.kill(); }
    server?.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error('❌ Payment details E2E failed:', error);
  process.exit(1);
});
