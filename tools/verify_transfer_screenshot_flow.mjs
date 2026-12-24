/**
 * Headless Chrome E2E for transfer screenshots on reported reimbursements
 * (.scratch/transfer-screenshot/SPEC.md).
 *
 * Alice organizes and paid half; Dee paid the other half. Bob and Cara owe. Covers the report form
 * surviving polls, attaching while reporting, metadata removal and readability of a tall bank
 * screenshot, who sees what, replace and remove while someone looks, a failed attach, deletion
 * when the report is answered, a seat changing hands, an ended session, the 320 and 375px layouts,
 * and an organizer who owes money reporting it like any diner.
 */
import { spawn } from 'node:child_process';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:net';
import { installSettled } from './settled.mjs';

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

const MEAL = 'shot-e2e-4d5e6f';
const SHOTS = `/api/meals/${MEAL}/transfer-screenshots`;

// A phone-sized banking app screenshot: small text, a reference number and a photo-like avatar.
// window.__bankShot(w, h, type) returns a Blob; a JPEG also carries a fake GPS tag.
const PAGE_SHOTS = `
  window.__drawBank = (w, h) => {
    const c = document.createElement('canvas'); c.width = w; c.height = h;
    const x = c.getContext('2d');
    x.fillStyle = '#ffffff'; x.fillRect(0, 0, w, h);
    x.fillStyle = '#ffc83d'; x.fillRect(0, 0, w, 260);
    const d = x.createImageData(300, 300); let n = 11;
    for (let i = 0; i < d.data.length; i += 4) { n = (n * 1103515245 + 12345) & 0x7fffffff;
      d.data[i] = n & 255; d.data[i + 1] = (n >> 8) & 255; d.data[i + 2] = (n >> 16) & 255; d.data[i + 3] = 255; }
    x.putImageData(d, 40, 300);
    x.fillStyle = '#222'; x.font = '26px sans-serif';
    for (let y = 680, k = 0; y < h - 40; y += 44, k++) {
      x.fillText(k === 3 ? 'Reference no. M2412170001234567  RM 10.00  17 Dec 2026 12:41:07'
        : 'Transfer to DEE TAN  account 1234 5678 9012  successful  line ' + k, 40, y);
    }
    return c;
  };
  window.__bankShot = async (w, h, type) => {
    const blob = await new Promise((r) => window.__drawBank(w, h).toBlob(r, type, 0.95));
    if (type !== 'image/jpeg') return blob;
    const jpeg = new Uint8Array(await blob.arrayBuffer());
    const tag = new TextEncoder().encode('Exif\\0\\0GPSSECRET-3.1390N-101.6869E');
    const seg = new Uint8Array(4 + tag.length); seg.set([0xff, 0xe1, 0, tag.length + 2]); seg.set(tag, 4);
    return new Blob([jpeg.slice(0, 2), seg, jpeg.slice(2)], { type });
  };
  window.__pick = (blob, name) => {
    const t = new DataTransfer(); t.items.add(new File([blob], name, { type: blob.type }));
    const input = document.getElementById('shot-file-input'); input.files = t.files;
    input.dispatchEvent(new Event('change', { bubbles: true })); return true;
  };
  // What the server stores: size, dimensions, metadata, and how far the text area moved from the source.
  window.__stored = async (report, w, h) => {
    const r = await fetch('${SHOTS}/' + report); if (r.status !== 200) return { status: r.status };
    const bytes = new Uint8Array(await r.arrayBuffer()); let s = ''; for (const v of bytes) s += String.fromCharCode(v);
    const bmp = await createImageBitmap(new Blob([bytes]));
    const out = { status: r.status, size: bytes.length, w: bmp.width, h: bmp.height, type: r.headers.get('content-type'),
      gps: s.includes('GPSSECRET'), exif: s.includes('Exif') };
    if (w) {
      const a = document.createElement('canvas'); a.width = w; a.height = h;
      a.getContext('2d').drawImage(bmp, 0, 0, w, h);
      const src = window.__drawBank(w, h).getContext('2d').getImageData(40, 680, 900, 180).data;
      const got = a.getContext('2d').getImageData(40, 680, 900, 180).data;
      let diff = 0; for (let i = 0; i < src.length; i += 4) diff += Math.abs(src[i] - got[i]);
      out.textDiff = diff / (src.length / 4);
    }
    return out;
  };
  true;
`;

const LAYOUT = `(() => JSON.stringify({
  overflow: document.documentElement.scrollWidth - window.innerWidth,
  small: [...document.querySelectorAll('.shot-panel button, .shot-field button, #shot-dialog a, #shot-dialog button')]
    .map((el) => [el.id || el.textContent.trim(), Math.round(el.getBoundingClientRect().width), Math.round(el.getBoundingClientRect().height)])
    .filter(([, w, h]) => w < 44 || h < 44),
}))()`;

async function main() {
  console.log('--- Transfer screenshot E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-shot-e2e-'));
  const chromes = [];
  let server;
  try {
    server = await startServer(dir, 'shot', false);
    const O = server.origin;
    const chromeBin = resolveChromePath();
    for (const name of ['alice', 'bob', 'cara', 'dee']) chromes.push(await startChrome(chromeBin, 0, join(dir, `profile-${name}`)));
    const [alice, bob, cara, dee] = chromes.map((c) => ({ page: c.page, ...browserHelpers(c.page) }));
    for (const b of [alice, bob, cara, dee]) {
      await b.page.send('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true });
    }
    const inMeal = "document.getElementById('peer-settlement-card')";
    const enter = async (b) => { await b.load(`${O}/#/meal/${MEAL}`, inMeal); await b.ev(PAGE_SHOTS); };

    console.log('[1/14] Finalized meal: Alice and Dee are owed RM 15 each; Bob owes 20 and Cara 10...');
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: 'Bob', organizer: false },
      { id: 'cara', name: 'Cara', organizer: false }, { id: 'dee', name: 'Dee', organizer: false }] })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const apply = async (body) => {
      const r = await alice.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        const fill = { revision: s.revision, fin: s.financial_revision, digest: s.receipt_digest,
          item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
        return __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), ...(${body})(fill) }); })()`);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
      return r.body;
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt: {
      items: [{ id: 'i1', label: 'Pasta', quantity: [1, 1], line_sen: 1500 }, { id: 'i2', label: 'Pizza', quantity: [1, 1], line_sen: 2000 },
        { id: 'i3', label: 'Soup', quantity: [1, 1], line_sen: 1000 }, { id: 'i4', label: 'Salad', quantity: [1, 1], line_sen: 1500 }],
      adjustments: [], subtotal_sen: 6000, total_sen: 6000, included_tax_sen: 0 } })`);
    for (const [who, item] of [['alice', 'i1'], ['bob', 'i2'], ['cara', 'i3'], ['dee', 'i4']]) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${item}', quantity: 1,
        expected_item_revision: f.item['${item}'], expected_financial_revision: f.fin })`);
    }
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_revision: f.revision, expected_financial_revision: f.fin })");
    for (const who of ['alice', 'dee']) {
      await apply(`(f) => ({ kind: 'RecordContribution', expected_revision: f.revision, participant_id: '${who}', amount_sen: 3000, payment_method: 'card' })`);
    }
    const report = async (b, to, amount) => {
      const r = await b.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        return __post('/api/meals/${MEAL}/apply', { kind: 'ReportTransfer', command_id: 'r-' + crypto.randomUUID(),
          expected_revision: s.revision, sender_id: s.current_participant_id, receiver_id: '${to}', amount_sen: ${amount}, note: null }); })()`);
      assert(r.status === 200, `report failed: ${JSON.stringify(r)}`);
      return r.body.report_id;
    };
    const invite = async (who) => (await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: '${who}', invite_ttl: 3600 })`)).body.token;
    for (const [b, who] of [[bob, 'bob'], [cara, 'cara'], [dee, 'dee']]) {
      const token = await invite(who);
      await b.load(`${O}/`, "document.getElementById('create-meal-form')");
      const joined = await b.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(token)} })`);
      assert(joined.status === 200, `${who} could not join`);
    }
    for (const b of [alice, bob, cara, dee]) await enter(b);
    assert(await alice.ev("!document.getElementById('toggle-custom-diner-transfer-btn')"), 'an organizer who is owed money has nothing to report');

    console.log('[2/14] A half-filled report survives polls and other people\'s changes...');
    await bob.click('#toggle-custom-diner-transfer-btn');
    await bob.wait("document.getElementById('diner-xfer-receiver-select')");
    assert(await bob.ev("document.getElementById('diner-xfer-receiver-select').value") === '', 'nobody is picked for the sender');
    await bob.click('#submit-diner-transfer-btn');
    assert((await bob.text('#xfer-form-error')).includes('Choose who you paid'), 'asks who was paid');
    await bob.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = 'dee';
      s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await bob.ev("__setValue('diner-xfer-amount-input', '10.00'); __setValue('diner-xfer-note-input', 'DuitNow ref 1234'); true");
    await bob.click('#xfer-shot-choose-btn');
    await bob.ev("(async () => { const b = await __bankShot(1290, 2796, 'image/jpeg'); window.__srcSize = b.size; return __pick(b, 'bank.jpg'); })()");
    await bob.wait("document.querySelector('.shot-field .shot-preview')?.naturalWidth > 0", 30000);
    await bob.ev('__settled().then(updateMealUI)');
    // Someone else's report changes the meal's revision while Bob is still typing.
    const before = await bob.ev('state.snapshot.revision');
    const caraReport = await report(cara, 'alice', 300);
    await bob.wait(`state.snapshot.revision > ${before}`);
    const kept = await bob.ev(`({ who: document.getElementById('diner-xfer-receiver-select').value,
      amount: document.getElementById('diner-xfer-amount-input').value, note: document.getElementById('diner-xfer-note-input').value,
      preview: Boolean(document.querySelector('.shot-field .shot-preview')) })`);
    assert(kept.who === 'dee' && kept.amount === '10.00' && kept.note === 'DuitNow ref 1234' && kept.preview, `form kept: ${JSON.stringify(kept)}`);
    await screenshot(bob.page, 'sender-form-375');
    let layout = JSON.parse(await bob.ev(LAYOUT));
    assert(layout.overflow <= 0 && layout.small.length === 0, `form layout at 375px: ${JSON.stringify(layout)}`);

    console.log('[3/14] Reporting attaches the screenshot; metadata is gone and the text keeps its detail...');
    await bob.click('#submit-diner-transfer-btn');
    await bob.wait("!document.getElementById('diner-report-transfer-form') && document.querySelector('.shot-panel .shot-view-btn')", 30000);
    const bobReport = await bob.ev("state.snapshot.pending_transfers.find((t) => t.sender_id === 'bob' && t.status === 'pending').report_id");
    let stored = await bob.ev(`__stored(${JSON.stringify(bobReport)}, 1290, 2796)`);
    const source = await bob.ev('window.__srcSize');
    console.log(`   phone screenshot: ${source} bytes became ${stored.size} (${stored.w}x${stored.h}, ${stored.type}), text area differs by ${stored.textDiff.toFixed(2)} of 255`);
    assert(stored.status === 200 && stored.size <= 512 * 1024, `stored ${JSON.stringify(stored)}`);
    assert(!stored.gps && !stored.exif, 'photo metadata must not be stored');
    assert(stored.w === 1290 && stored.h === 2796, 'a normal phone screenshot keeps its full size');
    assert(stored.textDiff < 6, `small text must stay sharp, got ${stored.textDiff}`);
    assert(await bob.ev("!JSON.stringify(state.snapshot.pending_transfers).includes('image')"), 'the report itself carries no image');

    console.log('[4/14] Only Dee, who is paid, and Bob, who paid, can see it...');
    await dee.wait(`document.querySelector('.shot-view-btn[data-report="${bobReport}"]')`);
    assert((await dee.text('.shot-panel')).includes('Bob attached a transfer screenshot for RM 10.00'), 'the receiver is told');
    assert((await dee.ev("[...document.querySelectorAll('.shot-hint')].map((e) => e.textContent).join()")).includes('Check your bank or e-wallet before confirming.'),
      'the hint sits beside Confirm Received');
    for (const b of [alice, cara]) {
      await b.ev('__settled()');
      assert(await b.ev("state.snapshot.transfer_screenshots.length === 0 && !document.querySelector('.shot-view-btn')"), 'others see nothing');
      assert(await b.ev(`fetch('${SHOTS}/${bobReport}').then((r) => r.status)`) === 404, 'others cannot load it');
    }
    await dee.ev(`document.querySelector('.shot-view-btn[data-report="${bobReport}"]').scrollIntoView({ block: 'center' }); true`);
    await screenshot(dee.page, 'receiver-panel-375');
    await dee.click(`.shot-view-btn[data-report="${bobReport}"]`);
    await dee.wait("document.querySelector('#shot-dialog[open] .shot-full')?.naturalWidth === 1290");
    assert(await dee.ev("document.activeElement.id") === 'shot-close-btn', 'the viewer takes focus');
    assert((await dee.text('#shot-dialog')).includes('not proof of payment'), 'the viewer says what it is not');
    await screenshot(dee.page, 'receiver-viewer-375');
    for (const width of [375, 320]) {
      await dee.page.send('Emulation.setDeviceMetricsOverride', { width, height: 640, deviceScaleFactor: 1, mobile: true });
      layout = JSON.parse(await dee.ev(LAYOUT));
      assert(layout.overflow <= 0 && layout.small.length === 0, `viewer layout at ${width}px: ${JSON.stringify(layout)}`);
    }
    await dee.ev('__settled().then(updateMealUI)');
    assert(await dee.ev("Boolean(document.querySelector('#shot-dialog[open]'))"), 'a redraw must not close the viewer');

    console.log('[5/14] Replaced or removed while Dee looks: the viewer closes and says why...');
    await bob.click('.shot-replace-btn');
    await bob.ev("(async () => __pick(await __bankShot(1080, 2400, 'image/png'), 'other.png'))()");
    await bob.wait("document.getElementById('shot-save-btn') && !document.getElementById('shot-save-btn').disabled", 30000);
    await bob.ev('__settled().then(updateMealUI)');
    assert(await bob.ev("Boolean(document.querySelector('.shot-panel .shot-preview'))"), 'a chosen image survives a redraw');
    await bob.click('#shot-save-btn');
    await dee.wait("!document.getElementById('shot-dialog')");
    assert((await dee.text('#alert-container')).includes('Bob changed the transfer screenshot'), 'the receiver is told');
    await dee.wait(`document.querySelector('.shot-view-btn[data-report="${bobReport}"]')`);
    await dee.click(`.shot-view-btn[data-report="${bobReport}"]`);
    await dee.wait("document.querySelector('#shot-dialog[open] .shot-full')?.naturalWidth === 1080");
    await bob.wait('document.querySelector(".shot-remove-btn")');
    await bob.click('.shot-remove-btn');
    await dee.wait("!document.getElementById('shot-dialog') && !document.querySelector('.shot-view-btn')");
    assert((await dee.text('#alert-container')).includes('The transfer screenshot from Bob was removed'), 'the receiver is told it was removed');
    await bob.wait("!document.querySelector('.shot-remove-btn')");
    assert(!(await bob.text('#alert-container')).includes('no longer attached'), 'removing your own is not reported as lost');

    console.log('[6/14] A very long screenshot is made to fit and stays readable...');
    await bob.click('.shot-replace-btn');
    await bob.ev("(async () => __pick(await __bankShot(1080, 6000, 'image/png'), 'long.png'))()");
    await bob.wait("document.getElementById('shot-save-btn') && !document.getElementById('shot-save-btn').disabled", 30000);
    await bob.click('#shot-save-btn');
    await bob.wait('document.querySelector(".shot-remove-btn")');
    stored = await bob.ev(`__stored(${JSON.stringify(bobReport)}, 1080, 6000)`);
    console.log(`   long screenshot stored as ${stored.w}x${stored.h}, ${stored.size} bytes`);
    assert(stored.h <= 4096 && stored.w >= 700 && stored.size <= 512 * 1024, `long screenshot ${JSON.stringify(stored)}`);
    await dee.wait(`document.querySelector('.shot-view-btn[data-report="${bobReport}"]')`);
    await dee.page.send('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true });
    await dee.click(`.shot-view-btn[data-report="${bobReport}"]`);
    await dee.wait("document.querySelector('#shot-dialog[open] .shot-full')?.naturalWidth > 0");
    await screenshot(dee.page, 'receiver-long-375');
    await dee.click('#shot-close-btn');

    console.log('[7/14] Confirming deletes it...');
    await dee.click(`.confirm-pending-transfer-btn[data-id="${bobReport}"]`);
    await dee.wait(`!state.snapshot.pending_transfers.some((t) => t.report_id === '${bobReport}' && t.status === 'pending')`);
    for (const b of [bob, dee]) {
      assert(await b.ev(`fetch('${SHOTS}/${bobReport}').then((r) => r.status)`) === 404, 'gone once answered');
    }
    await bob.wait("!document.querySelector('.shot-panel')");

    console.log('[8/14] A failed attach keeps the report and the image, ready to try again...');
    await bob.click('#toggle-custom-diner-transfer-btn');
    await bob.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = 'alice';
      s.dispatchEvent(new Event('change', { bubbles: true })); __setValue('diner-xfer-amount-input', '5.00'); return true; })()`);
    await bob.click('#xfer-shot-choose-btn');
    await bob.ev("(async () => __pick(await __bankShot(1080, 2400, 'image/png'), 'a.png'))()");
    await bob.wait("document.querySelector('.shot-field .shot-preview')?.naturalWidth > 0", 30000);
    await bob.ev(`window.__fetch = window.fetch; window.fetch = (u, o) => String(u).includes('/transfer-screenshots/') && o?.method === 'POST'
      ? Promise.resolve(new Response('{"ok":false,"error":"busy"}', { status: 503 })) : window.__fetch(u, o); true`);
    await bob.click('#submit-diner-transfer-btn');
    await bob.wait("document.getElementById('shot-save-btn')");
    assert((await bob.text('.shot-panel')).includes('Payment reported, but the screenshot was not attached'), 'says what happened');
    const toAlice = await bob.ev("state.shotEdit.reportId");
    assert(await bob.ev(`state.snapshot.pending_transfers.some((t) => t.report_id === '${toAlice}' && t.status === 'pending')`), 'the report stands');
    await bob.ev('window.fetch = window.__fetch; true');
    await bob.click('#shot-save-btn');
    await bob.wait('document.querySelector(".shot-remove-btn")');

    console.log('[9/14] The organizer sees one sent to her, and declining deletes it...');
    await alice.wait(`document.querySelector('.shot-view-btn[data-report="${toAlice}"]')`);
    assert(await alice.ev('state.snapshot.transfer_screenshots.length') === 1, 'only her own');
    await alice.click(`.decline-pending-transfer-btn[data-id="${toAlice}"]`);
    await alice.wait('state.snapshot.transfer_screenshots.length === 0');
    assert(await bob.ev(`fetch('${SHOTS}/${toAlice}').then((r) => r.status)`) === 404, 'declined: gone');

    console.log('[10/14] The organizer declining someone else\'s report deletes it too...');
    const caraToDee = await report(cara, 'dee', 200);
    await cara.ev(`(async () => __post('${SHOTS}/${caraToDee}', { content_type: 'image/png',
      data: await new Promise((r) => { const f = new FileReader(); f.onload = () => r(f.result.split(',')[1]); __bankShot(300, 600, 'image/png').then((b) => f.readAsDataURL(b)); }) }))()`);
    // Cara must have seen her own report, or waiting for it to be answered passes before it is.
    await cara.ev('__settled()');
    await alice.ev('__settled()');
    await alice.click(`.decline-pending-transfer-btn[data-id="${caraToDee}"]`);
    await cara.wait(`!state.snapshot.pending_transfers.some((t) => t.report_id === '${caraToDee}' && t.status === 'pending')`);
    assert(await cara.ev(`fetch('${SHOTS}/${caraToDee}').then((r) => r.status)`) === 404, 'declined by the organizer: gone');

    console.log('[11/14] Dee\'s seat gets a new holder: the image goes, Cara is told, and Dee\'s old browser loses it...');
    const caraAgain = await report(cara, 'dee', 200);
    await cara.wait(`document.querySelector('.shot-replace-btn[data-report="${caraAgain}"]')`);
    await cara.click(`.shot-replace-btn[data-report="${caraAgain}"]`);
    await cara.ev("(async () => __pick(await __bankShot(600, 1200, 'image/png'), 'c.png'))()");
    await cara.wait("document.getElementById('shot-save-btn') && !document.getElementById('shot-save-btn').disabled", 30000);
    await cara.click('#shot-save-btn');
    await dee.wait(`document.querySelector('.shot-view-btn[data-report="${caraAgain}"]')`);
    await dee.click(`.shot-view-btn[data-report="${caraAgain}"]`);
    await dee.wait("document.querySelector('#shot-dialog[open]')");
    // Two more pictures Cara means for Dee: a replacement ready to attach, and one still being prepared.
    await cara.wait(`document.querySelector('.shot-replace-btn[data-report="${caraAgain}"]')`);
    await cara.click(`.shot-replace-btn[data-report="${caraAgain}"]`);
    await cara.ev("(async () => __pick(await __bankShot(600, 1200, 'image/png'), 'c2.png'))()");
    await cara.wait("state.shotEdit?.image && !state.shotEdit.busy", 30000);
    await cara.click('#toggle-custom-diner-transfer-btn');
    await cara.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = 'dee';
      s.dispatchEvent(new Event('change', { bubbles: true }));
      const real = prepareShot;
      window.prepareShot = (file) => new Promise((done) => { window.__finishShot = () => real(file).then((image) => { done(image); return true; }); });
      window.__realPrepareShot = real; return true; })()`);
    await cara.click('#xfer-shot-choose-btn');
    await cara.ev("(async () => __pick(await __bankShot(600, 1200, 'image/png'), 'c3.png'))()");
    await cara.wait("state.transferForm?.busy === 'image' && window.__finishShot");
    const token = await invite('dee');
    const moved = await fetch(`${O}/api/meals/${MEAL}/invitations/redeem`, { method: 'POST',
      headers: { Origin: O, 'X-SettleTable-Action': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify({ invitation_token: token }) });
    assert(moved.status === 200, 'someone new takes Dee\'s seat');
    await cara.wait("document.querySelector('#alert-container').textContent.includes('no longer attached')");
    assert(await cara.ev(`document.querySelector('.shot-replace-btn[data-report="${caraAgain}"]')?.textContent.includes('Add screenshot')`), 'Cara can add it again');
    assert(await cara.ev('state.shotEdit === null'), 'the replacement meant for the old holder is dropped');
    await cara.ev('window.__finishShot()');
    await cara.ev('new Promise((r) => setTimeout(r, 200))');
    assert(await cara.ev("state.transferForm?.image === null && !state.transferForm.busy && !document.querySelector('.shot-preview')"), 'so is the one still being prepared');
    await cara.ev('window.prepareShot = window.__realPrepareShot; true');
    await cara.click('#cancel-diner-transfer-form-btn');
    await dee.wait("!document.getElementById('shot-dialog') && !document.querySelector('.shot-panel')");
    assert(await dee.ev('state.payNotice') === 'ended', 'the old holder\'s session has ended');

    console.log('[12/14] A screenshot never moves to another recipient...');
    await bob.click('#toggle-custom-diner-transfer-btn');
    const pickFor = async (who) => {
      await bob.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = '${who}';
        s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
      await bob.click('#xfer-shot-choose-btn');
      await bob.ev("(async () => __pick(await __bankShot(600, 1200, 'image/png'), 'p.png'))()");
      await bob.wait("document.querySelector('.shot-field .shot-preview')?.naturalWidth > 0", 30000);
    };
    await pickFor('alice');
    await bob.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = 'dee';
      s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await bob.wait("!document.querySelector('.shot-field .shot-preview')");
    assert((await bob.text('#xfer-form-error')).includes('changed who you paid'), 'says why the image went');
    await pickFor('dee');
    // Dee is paid in full while Bob's form still names her. Cara's report of RM 2 is still waiting, so this is a separate payment.
    await apply("(f) => ({ kind: 'RecordTransfer', expected_revision: f.revision, sender_id: 'cara', receiver_id: 'dee', amount_sen: 500, note: null, separate_payment: true })");
    await bob.wait("document.getElementById('diner-xfer-receiver-select')?.value === '' && !document.querySelector('.shot-field .shot-preview')");
    assert((await bob.text('#xfer-form-error')).includes('no longer owed money'), 'asks again who was paid');
    assert(await bob.ev('state.transferForm.receiver === "" && state.transferForm.image === null'), 'nothing is left aimed at Dee');
    await bob.click('#cancel-diner-transfer-form-btn');

    console.log('[13/14] Bad files, leaving the meal, and the layout at 320px...');
    await cara.click(`.shot-replace-btn[data-report="${caraAgain}"]`);
    await cara.ev("__pick(new Blob(['%PDF-1.7 not an image'], { type: 'application/pdf' }), 'r.pdf')");
    await cara.wait("document.querySelector('.shot-panel .pay-form-error')?.textContent.includes('not a PDF')");
    for (const width of [375, 320]) {
      await cara.page.send('Emulation.setDeviceMetricsOverride', { width, height: 640, deviceScaleFactor: 1, mobile: true });
      layout = JSON.parse(await cara.ev(LAYOUT));
      assert(layout.overflow <= 0 && layout.small.length === 0, `panel layout at ${width}px: ${JSON.stringify(layout)}`);
    }
    await screenshot(cara.page, 'sender-panel-320');
    await cara.ev("location.hash = '#/'; true");
    await cara.wait('state.shotEdit === null && state.transferForm === null');

    console.log('[14/14] An organizer who owes reports it like any diner, and the person paid confirms...');
    const deeToken = await invite('dee');
    await dee.load(`${O}/`, "document.getElementById('create-meal-form')");
    assert((await dee.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(deeToken)} })`)).status === 200, 'Dee is back');
    await enter(dee);
    // It turns out that Dee paid the whole bill: Alice now owes her own RM 15.
    const aliceCard = await alice.ev("state.snapshot.contributions.find((c) => c.participant_id === 'alice' && c.status !== 'reversed').contribution_id");
    await apply(`(f) => ({ kind: 'ReverseContribution', expected_revision: f.revision, contribution_id: '${aliceCard}', reason: null })`);
    await apply("(f) => ({ kind: 'RecordContribution', expected_revision: f.revision, participant_id: 'dee', amount_sen: 3000, payment_method: 'card', separate_payment: true })");
    const owes = (who) => `state.snapshot.settlement.outstanding_net_balances.find((b) => b.participant_id === '${who}').outstanding_net_balance_sen`;
    await alice.wait(`${owes('alice')} === -1500 && document.querySelector('.diner-report-sent-btn')`);
    await alice.click('.diner-report-sent-btn');
    const opened = await alice.ev(`(() => { const f = document.getElementById('diner-report-transfer-form'); const r = f?.getBoundingClientRect();
      return { forms: document.querySelectorAll('#diner-report-transfer-form').length, visible: Boolean(r?.height),
        who: document.getElementById('diner-xfer-receiver-select')?.value, amount: document.getElementById('diner-xfer-amount-input')?.value,
        focus: document.activeElement.id }; })()`);
    assert(opened.forms === 1 && opened.visible && opened.who === 'dee' && opened.amount === '15.00' && opened.focus === 'diner-xfer-amount-input',
      `the button opens the filled-in form: ${JSON.stringify(opened)}`);
    await alice.click('#cancel-diner-transfer-form-btn');
    assert(await alice.ev("!document.getElementById('diner-report-transfer-form') && document.activeElement.id === 'toggle-custom-diner-transfer-btn'"), 'Cancel closes it');
    await alice.click('.diner-report-sent-btn');
    await alice.click('#xfer-shot-choose-btn');
    await alice.ev("(async () => __pick(await __bankShot(1080, 2400, 'image/png'), 'o.png'))()");
    await alice.wait("document.querySelector('.shot-field .shot-preview')?.naturalWidth > 0", 30000);
    await alice.ev('__settled().then(updateMealUI)');
    assert(await alice.ev("Boolean(document.querySelector('.shot-field .shot-preview'))"), 'the form survives a redraw');
    for (const width of [320, 375]) {
      await alice.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
      layout = JSON.parse(await alice.ev(LAYOUT));
      assert(layout.overflow <= 0 && layout.small.length === 0, `organizer form layout at ${width}px: ${JSON.stringify(layout)}`);
    }
    await alice.ev("document.getElementById('diner-report-transfer-form').scrollIntoView({ block: 'center' }); true");
    await screenshot(alice.page, 'organizer-form-375');
    await alice.click('#submit-diner-transfer-btn');
    await alice.wait("!document.getElementById('diner-report-transfer-form') && document.querySelector('.shot-remove-btn')", 30000);
    const fromAlice = await alice.ev("state.snapshot.pending_transfers.find((t) => t.sender_id === 'alice' && t.status === 'pending').report_id");
    assert(await alice.ev(`${owes('alice')} === -1500 && !document.querySelector('.confirm-pending-transfer-btn[data-id="${fromAlice}"]')`),
      'nothing is settled yet, and the organizer cannot confirm her own payment');
    await dee.wait(`document.querySelector('.shot-view-btn[data-report="${fromAlice}"]')`);
    await dee.click(`.shot-view-btn[data-report="${fromAlice}"]`);
    await dee.wait("document.querySelector('#shot-dialog[open] .shot-full')?.naturalWidth > 0");
    await dee.click('#shot-close-btn');
    await dee.click(`.confirm-pending-transfer-btn[data-id="${fromAlice}"]`);
    await alice.wait(`${owes('alice')} === 0 && !document.querySelector('.diner-report-sent-btn')`);
    assert(await alice.ev("!document.getElementById('toggle-custom-diner-transfer-btn')"), 'nothing left to report');
    assert((await alice.text('#peer-settlement-card')).includes('Reported by Alice, confirmed by Dee'), 'the ledger says who confirmed');

    console.log('✅ Transfer screenshot E2E passed');
  } finally {
    for (const c of chromes) { c.page.close(); c.proc.kill(); }
    server?.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error('❌ Transfer screenshot E2E failed:', error);
  process.exit(1);
});
