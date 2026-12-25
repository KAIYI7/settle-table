/**
 * Headless Chrome E2E: exact amounts and TNG detection in the settlement card (payback mode of the
 * checkout demo, docs/checkout-demo.md). The bridge is the stub in tests/checkout_demo_stub.py. One
 * browser context per person. Disposable database, free ports, test values. No real bridge, phone or wallet.
 */
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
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
    this.console = [];
    this.ready = new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    this.ws.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.method === 'Runtime.consoleAPICalled') this.console.push(JSON.stringify(msg.params.args));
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
    let timer;
    return new Promise((resolve, reject) => {
      this.callbacks.set(id, { resolve, reject });
      // Going to another site can swap the renderer, and an answer on its way is then lost for good.
      timer = setTimeout(() => { this.callbacks.delete(id); reject(new Error(`no answer to ${method}`)); }, 4000);
      this.ws.send(JSON.stringify({ id, method, params }));
    }).finally(() => clearTimeout(timer));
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
    let endpoint;
    for (let i = 0; i < 300; i++) {
      if (spawnError) throw spawnError;
      if (proc.exitCode !== null) {
        throw new Error(`Chrome exited prematurely with code ${proc.exitCode} on port ${port}: ${stderr}`);
      }
      try {
        const selectedPort = Number((await fs.promises.readFile(join(dataDir, 'DevToolsActivePort'), 'utf8')).split('\n')[0]);
        if (!selectedPort) throw Error('Chrome has not published its port');
        endpoint = `127.0.0.1:${selectedPort}`;
        const res = await fetch(`http://${endpoint}/json/list`);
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

    const { webSocketDebuggerUrl } = await (await fetch(`http://${endpoint}/json/version`)).json();
    return { proc, endpoint, browser: new CDPPage(webSocketDebuggerUrl) };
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

const PAGE_HELPERS = `
  window.__post = (u, b) => fetch(u, { method: 'POST', credentials: 'same-origin',
    headers: { 'X-SettleTable-Action': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(b) })
    .then(async (r) => ({ status: r.status, body: await r.json().catch(() => null) }));
  window.__get = (u) => fetch(u, { credentials: 'same-origin' })
    .then(async (r) => ({ status: r.status, body: await r.json().catch(() => null) }));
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

// A person: their own cookies and storage.
async function newPerson(chrome, width = 375) {
  const { browserContextId } = await chrome.browser.send('Target.createBrowserContext');
  const { targetId } = await chrome.browser.send('Target.createTarget', { url: 'about:blank', browserContextId });
  const page = new CDPPage(`ws://${chrome.endpoint}/devtools/page/${targetId}`);
  await page.send('Page.enable');
  await page.send('Runtime.enable');
  await installSettled(page);
  await page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
  return { page, ...browserHelpers(page) };
}

async function press(page, key, windowsVirtualKeyCode, text) {
  await page.send('Input.dispatchKeyEvent', { type: 'keyDown', key, code: key, windowsVirtualKeyCode, text });
  await page.send('Input.dispatchKeyEvent', { type: 'keyUp', key, code: key, windowsVirtualKeyCode });
}

async function tabTo(who, selector) {
  for (let i = 0; i < 80; i++) {
    if (await who.ev(`document.activeElement?.matches(${JSON.stringify(selector)}) ?? false`)) return;
    await press(who.page, 'Tab', 9);
  }
  throw new Error(`the keyboard does not reach ${selector}`);
}

const MEAL = 'payback-e2e-3c1d';
const SHARES = { alice: 1000, bob: 2000, cara: 2000, dan: 500, eve: 700, fay: 900, gil: 1100, hal: 1300, ivy: 2000, jay: 4000, kay: 1600, lea: 2500, moe: 2500 };
const PEOPLE = Object.keys(SHARES);
const NAME = (id) => id[0].toUpperCase() + id.slice(1);
const NOTICE = "The organizer's phone reads its own TNG payment notifications to help find your payment. TNG shows the organizer your name and amount. From the notification, SettleTable and the bridge keep only the amount, the time and technical IDs, never your name. The organizer checks TNG before marking you paid.";
const AGAIN = "Already sent it, or paid RM 20.00 instead? Don't pay again. Press I've Sent Payment.";

const MEAL_HELPERS = `
  window.__snap = async () => (await __get('/api/meals/${MEAL}/snapshot')).body;
  window.__apply = async (kind, make) => {
    const s = await __snap();
    const r = await __post('/api/meals/${MEAL}/apply', { kind, command_id: 'c' + Math.random().toString(36).slice(2), expected_revision: s.revision, ...make(s) });
    if (r.status !== 200) throw new Error(kind + JSON.stringify(r));
  };
  true;
`;

async function startServer(dir, nonce) {
  const port = await freePort();
  const origin = `http://127.0.0.1:${port}`;
  const env = { ...process.env, SETTLETABLE_TEST_NONCE: nonce };
  for (const name of Object.keys(env)) if (/^SETTLETABLE_(ACCOUNTS|KAIPAY)_/.test(name)) delete env[name];
  const proc = spawn(resolvePythonPath(), ['-u', join(REPO_ROOT, 'tools', 'verify_payback_detection_runner.py'), '--port', String(port),
    '--db', join(dir, 'payback.sqlite'), '--mock-ocr', '--mock-notion'], { cwd: REPO_ROOT, env });
  let output = '';
  for (const stream of [proc.stdout, proc.stderr]) stream.on('data', (d) => { output += d; });
  for (let i = 0; i < 150; i++) {
    if (proc.exitCode !== null) throw new Error(`server exited with ${proc.exitCode}: ${output}`);
    try {
      const text = await (await fetch(`${origin}/__checkout_demo_ready/${nonce}`)).text();
      if (text.startsWith('owned-test-server:')) return { proc, origin, stub: `http://127.0.0.1:${text.split(':')[1]}` };
    } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
  proc.kill();
  throw new Error('server did not start');
}

async function main() {
  console.log('--- Exact amounts and TNG detection E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-payback-e2e-'));
  const nonce = randomBytes(32).toString('hex');
  const persons = [];
  let chrome, server;
  try {
    server = await startServer(dir, nonce);
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const O = server.origin;
    const control = async (action, body, method = 'POST') => {
      const r = await fetch(`${server.stub}/__control/${nonce}/${action}`, { method, ...(body ? { body: JSON.stringify(body) } : {}) });
      assert(r.ok, `stub ${action}: ${r.status}`);
      return r.json();
    };
    const fail = (mode) => fetch(`${O}/__stub_fail/${nonce}/${mode}`);
    const calls = async () => (await control('state', null, 'GET')).calls;
    const person = async (width) => {
      const p = await newPerson(chrome, width);
      persons.push(p);
      return p;
    };
    // Every question is recorded; the answer is OK unless a test changes it.
    const record = (p) => p.ev(MEAL_HELPERS + "window.__asked = []; window.__answer = true; window.confirm = (m) => { __asked.push(m); return window.__answer; }; true");
    const open = async (p) => {
      await p.load(`${O}/#/meal/${MEAL}`, "document.getElementById('peer-settlement-card')");
      await record(p);
    };
    const exact = (p, kind) => p.wait(`document.getElementById('exact-own')?.dataset.exactState === '${kind}'`);
    const has = async (p, selector, words, what) => {
      const text = (await p.text(selector) || '').replace(/\s+/g, ' ');
      assert(text.includes(words), `${what}: "${words}" is not in "${text}"`);
    };
    const hasNot = async (p, selector, words, what) => {
      const text = (await p.text(selector) || '').replace(/\s+/g, ' ');
      assert(!text.includes(words), `${what}: "${words}" is in "${text}"`);
    };
    const line = (id) => `[data-exact-sender="${id}"]`;
    const says = async (p, id, words) => {
      try {
        await p.wait(`document.querySelector('${line(id)}')?.textContent === ${JSON.stringify(words)}`);
      } catch {
        throw new Error(`${id}: ${await p.text(line(id))} instead of ${words}`);
      }
    };
    const noButton = async (p, id, what) => assert(!await p.ev(`!!document.getElementById('confirm-exact-${id}')`), `${what}: no confirm button`);
    const tall = async (p, selector) => {
      const box = await p.ev(`JSON.stringify([...document.querySelectorAll('${selector}')].map((b) => b.getBoundingClientRect().height))`);
      assert(JSON.parse(box).length && JSON.parse(box).every((h) => h >= 44), `${selector}: at least 44 px high, not ${box}`);
    };
    const fits = async (p, what) => assert(await p.ev('document.documentElement.scrollWidth <= innerWidth'), `${what} scrolls sideways`);

    console.log('[1/11] A funded bill; the diner reads the notice and can ask for an exact amount...');
    const alice = await person(1100);
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: ${JSON.stringify(PEOPLE.map((id) => ({ id, name: NAME(id), organizer: id === 'alice' })))} })`);
    assert(boot.status === 201, `bootstrap: ${JSON.stringify(boot)}`);
    await alice.load(`${O}/#/meal/${MEAL}`, "state.snapshot?.meal_id === '" + MEAL + "'");
    await alice.ev(MEAL_HELPERS);
    await alice.ev(`(async () => {
      const shares = ${JSON.stringify(SHARES)};
      const snap = __snap, apply = __apply;
      const items = Object.entries(shares).map(([id, line_sen]) => ({ id: 'i-' + id, label: 'Dish', quantity: [1, 1], line_sen }));
      const total = items.reduce((n, i) => n + i.line_sen, 0);
      await apply('ReplaceReceipt', (s) => ({ expected_financial_revision: s.financial_revision,
        receipt: { items, adjustments: [], subtotal_sen: total, total_sen: total, included_tax_sen: 0 } }));
      for (const id of Object.keys(shares)) {
        const s = await snap();
        const r = await __post('/api/meals/${MEAL}/apply', { kind: 'AssignParticipantQuantity', command_id: 'a-' + id, participant_id: id, item_id: 'i-' + id,
          quantity: [1, 1], expected_item_revision: s.items.find((i) => i.item_id === 'i-' + id).item_revision, expected_financial_revision: s.financial_revision });
        if (r.status !== 200) throw new Error(JSON.stringify(r));
      }
      await apply('ReviewReceipt', (s) => ({ expected_financial_revision: s.financial_revision, receipt_digest: s.receipt_digest }));
      await apply('Finalize', (s) => ({ expected_financial_revision: s.financial_revision }));
      await apply('RecordContribution', () => ({ participant_id: 'alice', amount_sen: total, payment_method: 'card' }));
      const c = document.createElement('canvas'); c.width = c.height = 40;
      const qr = await __post('/api/meals/${MEAL}/payment-details/alice', { label: null, account: '0123456789', qr: { content_type: 'image/png', data: c.toDataURL('image/png').split(',')[1] } });
      if (qr.status !== 200) throw new Error(JSON.stringify(qr));
      return true;
    })()`);
    const join_ = async (p, who) => {
      const invite = await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: '${who}', invite_ttl: 3600 })`);
      await p.load(`${O}/`, "document.getElementById('create-meal-form')");
      const joined = await p.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(invite.body.token)} })`);
      assert(joined.status === 200, `${who} joins: ${JSON.stringify(joined)}`);
      await open(p);
    };
    const bob = await person(320);
    const cara = await person(375);
    await join_(bob, 'bob');
    await join_(cara, 'cara');
    await open(alice);
    await exact(bob, 'offer');
    await has(bob, '#exact-own', "Scanning Alice's TNG QR code? Get an exact amount first, so Alice's phone can spot your payment. It can be up to 9 sen less.", 'offer');
    assert(await bob.text('#exact-notice') === NOTICE, 'the notice, word for word');
    assert(await bob.ev("!!document.querySelector('.pay-qr-btn')"), 'paying as usual stays possible');
    assert(!await alice.ev("!!document.querySelector('.checkout-demo-card')"), 'the separate demo cards are gone');
    assert(await alice.ev("document.querySelectorAll('#checkout-demo-refresh-btn').length") === 1, 'one refresh button');
    assert((await calls()).length === 0, 'nothing was asked of the bridge yet');

    console.log('[2/11] Keyboard only, 320 px: Bob asks; Alice sees it without a reload and keeps her half-filled form...');
    await alice.ev(`document.getElementById('transfer-sender-select').value = 'dan'; document.getElementById('transfer-amount-input').value = '3.21';
      document.getElementById('transfer-note-input').value = 'half typed'; document.getElementById('transfer-note-input').focus(); true`);
    const form = async (what) => assert(await alice.ev(`['sender-select', 'amount-input', 'note-input'].map((i) => document.getElementById('transfer-' + i).value).join('|')`)
      === 'dan|3.21|half typed', `${what}: the record form keeps its text`);
    await tabTo(bob, '#exact-get-btn');
    await press(bob.page, 'Enter', 13, '\r');
    await exact(bob, 'ready');
    await has(bob, '#exact-own', 'Pay exactly RM 19.99 to Alice', 'ready');
    await has(bob, '#exact-own', 'That is 1 sen less than RM 20.00, to help tell payments apart. When Alice confirms it, the last 1 sen is closed too.', 'ready');
    await has(bob, '#exact-own', AGAIN, 'ready');
    const time = await bob.ev(`new Date(new Date(state.snapshot.exact_amount.expires_at).getTime() - 120000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })`);
    assert(await bob.text('#exact-time') === `Pay before ${time} if you can. You can pay later too, but Alice's phone may not spot it.`, `time: ${await bob.text('#exact-time')}`);
    await fits(bob, 'the diner at 320 px');
    await tall(bob, '#peer-settlement-card .btn');
    await screenshot(bob.page, 'diner-ready-320');
    await says(alice, 'bob', 'No TNG notification matched for RM 19.99 yet.');
    await form('a diner started');
    assert(await alice.ev("document.activeElement.id === 'transfer-note-input'"), 'the cursor stays in the form');
    await has(alice, '.checkout-demo-hint', 'My phone reads my TNG payment alerts to help find your payment.', 'read-out text');
    // Reads that change nothing do not even redraw.
    await alice.ev("document.getElementById('transfer-amount-input').__same = true; window.__before = state.checkoutDemoSeq; true");
    await alice.wait('state.checkoutDemoSeq > __before + 1 && !state.checkoutDemoBusy', 20000);
    assert(await alice.ev("document.getElementById('transfer-amount-input').__same === true"), 'an unchanged status read leaves the page alone');

    console.log('[3/11] The QR window and the report form use the exact amount...');
    await tabTo(bob, '.pay-qr-btn');
    await press(bob.page, 'Enter', 13, '\r');
    await bob.wait("document.getElementById('pay-qr-dialog')?.open");
    assert(await bob.text('#pay-qr-exact') === 'Exactly RM 19.99', 'the QR window names the amount');
    assert(await bob.ev("document.getElementById('pay-qr-exact').compareDocumentPosition(document.querySelector('.pay-qr-full')) & 4"), 'above the code');
    await fits(bob, 'the QR window at 320 px');
    await screenshot(bob.page, 'qr-window-320');
    await press(bob.page, 'Escape', 27);
    await bob.wait("!document.getElementById('pay-qr-dialog')");
    await tabTo(bob, '.diner-report-sent-btn');
    await press(bob.page, 'Enter', 13, '\r');
    await bob.wait("document.getElementById('diner-xfer-amount-input')?.value === '19.99'");
    assert(await bob.text('#xfer-exact-hint') === '', 'no hint for the asked amount');
    const type = (p, value) => p.ev(`(() => { const i = document.getElementById('diner-xfer-amount-input'); i.value = '${value}'; i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
    await type(bob, '20.00');
    assert(await bob.text('#xfer-exact-hint') === 'SettleTable asked for RM 19.99. Enter what you really sent.', 'another amount');
    await bob.click('#cancel-diner-transfer-form-btn');

    console.log('[4/11] A notification: unverified for Alice, invisible for Bob...');
    const reference = (id) => alice.ev(`state.checkoutDemo.intents.find((i) => i.senderId === '${id}').reference`);
    const refresh = async () => {
      await alice.wait('!state.checkoutDemoBusy');
      await alice.click('#checkout-demo-refresh-btn');
      await alice.wait('!state.checkoutDemoBusy');
    };
    const bobSaw = await bob.text('#exact-own');
    await control('notification', { reference: await reference('bob') });
    await refresh();
    const seen = (rm) => `TNG notification seen for ${rm}. Unverified: it shows an amount and a time, not who paid. Check the sender's name in TNG.`;
    await says(alice, 'bob', seen('RM 19.99'));
    assert(await alice.ev("!!document.getElementById('confirm-exact-bob')"), 'Alice can confirm without a report');
    await form('a changed status');
    // Alice sees an old status when a diner's request keeps the bridge busy, or when its time has passed.
    const button = (change) => alice.ev(`(() => { const kept = state.checkoutDemo, real = Date.now;
      const st = { sender_id: 'bob', receiver_id: 'alice', amount_sen: 2000 };
      ${change}; const shown = renderExactSuggestion(state.snapshot, st, 'Bob').includes('confirm-exact-bob');
      state.checkoutDemo = kept; Date.now = real; return shown; })()`);
    assert(await button(''), 'the button is there for a fresh match');
    assert(!await button("state.checkoutDemo = { ...kept, lastCheck: 'BUSY' }"), 'no button while the status could not be read');
    assert(!await button("Date.now = () => checkoutDemoInstant(exactIntent('bob').reviewExpiresAt)"), 'no button after the review time');
    assert(!await button("state.checkoutDemo = { ...kept, intents: kept.intents.map((i) => ({ ...i, skipped: true })) }"), 'no button from a status that is not read any more');
    await bob.ev('__settled()');
    assert(await bob.text('#exact-own') === bobSaw, 'the diner is not told');
    await tall(alice, '#peer-settlement-card .btn');
    await alice.ev(`document.querySelector('${line('bob')}').scrollIntoView({ block: 'center' }); true`);
    await screenshot(alice.page, 'organizer-seen');
    await control('ambiguous', { reference: await reference('bob') });
    await refresh();
    await says(alice, 'bob', "More than one TNG notification, or a changed one, for RM 19.99. SettleTable can't tell which is right. Check TNG.");
    await noButton(alice, 'bob', 'ambiguous');
    await control('review-expire', { reference: await reference('bob') });
    await refresh();
    const earlier = (rm) => `A TNG notification for ${rm} was seen earlier. Unverified, and it may not be the only one. Check TNG.`;
    await says(alice, 'bob', earlier('RM 19.99'));
    await noButton(alice, 'bob', 'ambiguous, then expired');

    console.log('[5/11] A lost start: checked, retried and noticed by Alice...');
    await fail('drop');
    await cara.click('#exact-get-btn');
    await exact(cara, 'try-again');
    const NOT_READY = "The exact amount isn't ready. If you haven't paid yet, try again, or pay RM 20.00 as usual.";
    await has(cara, '#exact-own', NOT_READY, 'lost start');
    await hasNot(cara, '#peer-settlement-card', '19.98', 'no amount before the bridge confirmed it');
    await says(alice, 'cara', 'No exact amount is set for Cara.');
    // Stop Alice's own reads, so that only the version can tell her about the retry.
    await alice.wait('!state.checkoutDemoBusy');
    await alice.ev('clearCheckoutDemoTimers(); true');
    await fail('none');
    await cara.click('#exact-get-btn');
    await cara.wait('!state.exactBusy');
    await exact(cara, 'try-again');
    await cara.click('#exact-get-btn');
    await exact(cara, 'ready');
    await has(cara, '#exact-own', 'Pay exactly RM 19.98 to Alice', 'the retry, with another amount than Bob');
    // This one did reach the bridge. Ivy may have paid the full amount in the meantime.
    const ivy = await person(375);
    await join_(ivy, 'ivy');
    await fail('lost');
    await ivy.click('#exact-get-btn');
    await exact(ivy, 'try-again');
    await says(alice, 'ivy', 'No exact amount is set for Ivy.');
    // Ivy's next try only reads. With Alice's own reads stopped, only the version can tell her page.
    await alice.wait('!state.checkoutDemoBusy');
    await alice.ev('clearCheckoutDemoTimers(); true');
    await fail('none');
    const dispatched = (await calls()).filter((c) => (c.method || c[0]) === 'PUT').length;
    await ivy.click('#exact-get-btn');
    await exact(ivy, 'ready');
    await has(ivy, '#exact-own', 'Pay exactly RM 19.97 to Alice', 'a start that did arrive');
    await has(ivy, '#exact-own', AGAIN, 'a start that did arrive');
    assert((await calls()).filter((c) => (c.method || c[0]) === 'PUT').length === dispatched, 'nothing was sent again');
    await says(alice, 'ivy', 'No TNG notification matched for RM 19.97 yet.');
    await says(alice, 'cara', 'No TNG notification matched for RM 19.98 yet.');
    await form('a retried start');

    console.log('[6/11] Alice sets amounts for the others, and every other status...');
    const set = async (id) => {
      await alice.wait(`document.getElementById('set-exact-${id}') && !document.getElementById('set-exact-${id}').disabled`);
      await alice.click(`#set-exact-${id}`);
    };
    for (const [id, rm] of [['dan', '5.00'], ['eve', '7.00'], ['fay', '9.00'], ['gil', '11.00']]) {
      await set(id);
      await says(alice, id, `No TNG notification matched for RM ${rm} yet.`);
    }
    await control('expire', { reference: await reference('dan') });
    await control('notification', { reference: await reference('eve') });
    await control('review-expire', { reference: await reference('eve') });
    await control('notification', { reference: await reference('fay') });
    await control('confirm', { reference: await reference('fay') });
    await control('notification', { reference: await reference('gil') });
    await refresh();
    await says(alice, 'dan', "No single TNG notification was matched in time. That doesn't mean Dan didn't pay. Check TNG.");
    await says(alice, 'eve', earlier('RM 7.00'));
    await says(alice, 'fay', "Confirmed on the bridge's page only. The bill has not changed. Check TNG, then confirm Fay's report or record the payment here.");
    await says(alice, 'gil', seen('RM 11.00'));
    for (const id of ['dan', 'eve', 'fay']) await noButton(alice, id, id);
    await fail('drop');
    await refresh();
    await says(alice, 'gil', "The notification status can't be read now. Check TNG as usual.");
    await noButton(alice, 'gil', 'an unread status');
    await says(alice, 'dan', "No single TNG notification was matched in time. That doesn't mean Dan didn't pay. Check TNG."); // finished, so not read
    await fail('spent');
    await set('hal');
    await says(alice, 'hal', 'No exact amount is set for Hal.');
    await fail('none');
    await form('all of that');
    // A checkout that changed under SettleTable's feet stops the automatic checks.
    await alice.wait('!state.checkoutDemoBusy');
    await alice.ev(`(() => { const d = state.checkoutDemo; window.__kept = d;
      state.checkoutDemo = { ...d, intents: d.intents.map((i) => i.senderId === 'gil' ? { ...i, state: 'CONFLICT', latched: true } : i) }; updateMealUI(); return true; })()`);
    assert(await alice.text(line('gil')) === 'Automatic checking stopped for this payment. Check TNG as usual.', 'stopped');
    await noButton(alice, 'gil', 'stopped');
    await alice.ev('state.checkoutDemo = __kept; updateMealUI(); true');

    console.log('[7/11] Confirming without a report records the exact amount once...');
    await refresh();
    await says(alice, 'gil', seen('RM 11.00'));
    await alice.ev('window.__asked = []; window.__answer = false; true');
    await alice.click('#confirm-exact-gil');
    const question = (rm, who) => `Confirm you received ${rm} from ${who}? Open TNG first and check that ${who} sent it and that the amount is ${rm}. A notification alone doesn't show who paid.`;
    const closing = (rm, who, sen) => `${question(rm, who)} SettleTable then also closes the last RM 0.0${sen}, so ${who} owes nothing.`;
    // What the last request really asked for, and what the bill says now.
    const written = (id) => alice.ev(`JSON.stringify(state.snapshot.transfers.filter((t) => t.sender_id === '${id}' && t.status === 'confirmed').map((t) => [t.amount_sen, t.written_off_sen ?? null]))`);
    const owes = (id, sen) => alice.wait(`state.snapshot.settlement.outstanding_net_balances.find((b) => b.participant_id === '${id}').outstanding_net_balance_sen === ${-sen}`);
    assert(await alice.ev('JSON.stringify(__asked)') === JSON.stringify([question('RM 11.00', 'Gil')]), `question: ${await alice.ev('JSON.stringify(__asked)')}`);
    assert(await alice.ev('state.snapshot.transfers.length') === 0, 'Cancel records nothing');
    await alice.ev('window.__answer = true; true');
    await alice.click('#confirm-exact-gil');
    await alice.wait("state.snapshot.transfers.some((t) => t.sender_id === 'gil' && t.amount_sen === 1100)");
    assert(await written('gil') === '[[1100,null]]', 'a full share has nothing to write off');
    assert(!(await alice.text('#peer-settlement-card')).includes('written off'), 'nothing is said about it either');
    await alice.wait(`!document.querySelector('${line('gil')}')`);
    await form('a recorded payment');

    console.log('[8/11] Bob reports; Alice confirms once, and the last sen closes too...');
    await bob.ev('__settled()');
    await bob.click('.diner-report-sent-btn');
    await bob.wait("document.getElementById('submit-diner-transfer-btn')");
    await bob.click('#submit-diner-transfer-btn');
    await exact(bob, 'waiting');
    await has(bob, '#diner-personal-settlement-card', "RM 19.99 reported. Waiting for Alice. Don't pay again.", 'waiting');
    const asksNothing = async (what) => {
      for (const words of ['Pay exactly', '👉 Pay', 'Show QR code', "💸 I've Sent Payment"]) await hasNot(bob, '#diner-personal-settlement-card', words, what);
    };
    await asksNothing('no request to pay while waiting');
    await alice.wait(`document.querySelector('.exact-report-row ${line('bob')}')`); // the line moves under the report
    await says(alice, 'bob', earlier('RM 19.99'));
    // The page says that the last sen closes only if every condition it can see holds.
    const closes = (change, amount = 1999) => alice.ev(`(() => { const s = structuredClone(state.snapshot), kept = state.checkoutDemo;
      const d = structuredClone(kept), i = d.intents.find((x) => x.senderId === 'bob'), debt = s.settlement.outstanding_net_balances.find((b) => b.participant_id === 'bob');
      const asked = s.settlement.suggested_transfers.find((t) => t.sender_id === 'bob'); let to = 'alice';
      ${change}; state.checkoutDemo = d; const sen = exactWriteOff(s, 'bob', to, ${amount}); state.checkoutDemo = kept; return sen; })()`);
    assert(await closes('') === 1, 'all conditions hold');
    for (const [change, amount] of [['', 1998], ['', 2000], ["to = 'cara'"], ['s.payback_enabled = false'], ['s.is_organizer = false'], ['i.checkoutId = null'],
      ["i.receiverId = 'cara'"], ['debt.outstanding_net_balance_sen = -2001'], ['asked.amount_sen = 1500'], ['s.settlement.suggested_transfers = []'],
      ["s.transfers.push({ sender_id: 'bob', receiver_id: 'alice', amount_sen: 1999, status: 'confirmed' })"], ['d.intents = []']]) {
      assert(await closes(change, amount) === 0, `nothing closes: ${change || amount}`);
    }
    await alice.ev('window.__asked = []; true');
    await alice.click('.confirm-pending-transfer-btn');
    await alice.wait("state.snapshot.transfers.some((t) => t.sender_id === 'bob' && t.amount_sen === 1999)");
    assert(await alice.ev('JSON.stringify(__asked)') === JSON.stringify([closing('RM 19.99', 'Bob', 1)]), `the question says it before the press counts: ${await alice.ev('JSON.stringify(__asked)')}`);
    assert(await written('bob') === '[[1999,1]]', 'one row with both numbers');
    await owes('bob', 0);
    await alice.wait(`!document.querySelector('${line('bob')}')`);
    await noButton(alice, 'bob', 'confirmed');
    const rows = (p, words) => p.ev(`[...document.querySelectorAll('#peer-settlement-card tr')].map((r) => r.innerText.replace(/\\s+/g, ' ')).filter((t) => t.includes(${JSON.stringify(words)})).join(' || ')`);
    for (const p of [alice, bob]) {
      await p.wait("document.querySelectorAll('#peer-settlement-card .written-off').length === 3");
      const shown = await rows(p, 'written off');
      assert(shown.includes('Bob → Alice') && shown.split('RM 19.99 RM 0.01 written off').length === 3 && shown.includes('RM 30.99 RM 0.01 written off'),
        `the list and both people's balances: ${shown}`);
    }
    await fits(bob, 'the balances of a diner at 320 px');
    await hasNot(bob, '#peer-settlement-card', 'stays open', 'nothing is open for Bob');
    await asksNothing('a settled diner');
    assert(await bob.ev('JSON.stringify(summarizeBill(state.snapshot).transfers)') === '[]', 'the offline copy has nothing left to pay');
    await bob.ev("document.querySelector('.written-off').scrollIntoView({ block: 'center' }); true");
    await screenshot(bob.page, 'diner-written-off-320');
    await alice.ev("document.querySelector('.written-off').scrollIntoView({ block: 'center' }); true");
    await screenshot(alice.page, 'organizer-written-off');
    // Taken back: the whole share is open again. Confirmed without the write-off, one sen stays open.
    await alice.ev(`__apply('ReverseTransfer', (s) => ({ transfer_id: s.transfers.find((t) => t.sender_id === 'bob').transfer_id, reason: null }))`);
    await owes('bob', 2000);
    await exact(bob, 'ready');
    assert(!(await rows(alice, 'Alice')).split(' || ').some((t) => t.includes('written off') && !t.includes('→')), 'a reversed write-off is out of the balances');
    await alice.ev("__apply('RecordTransfer', () => ({ sender_id: 'bob', receiver_id: 'alice', amount_sen: 1999, note: null }))");
    await owes('bob', 1);
    await exact(bob, 'last-sen');
    await has(bob, '#exact-own', 'RM 19.99 is confirmed. The last RM 0.01 stays open until Alice closes it.', 'last sen');
    await asksNothing('no request to pay the last sen');

    console.log("[9/11] A debt that changes while Cara's QR window is open; a report of another amount...");
    await cara.click('.pay-qr-btn');
    await cara.wait("document.getElementById('pay-qr-exact')?.textContent === 'Exactly RM 19.98'");
    await alice.ev("__apply('RecordTransfer', () => ({ sender_id: 'cara', receiver_id: 'alice', amount_sen: 500, note: null }))");
    await cara.wait("!document.getElementById('pay-qr-dialog')");
    await exact(cara, 'changed');
    await has(cara, '#exact-own', "What you owe changed, so don't pay RM 19.98. The card above shows what you owe now. If you already sent RM 19.98, tell Alice.", 'changed');
    await has(cara, '.alert-message', "What you owe changed, so don't pay RM 19.98.", 'why the window closed');
    await screenshot(cara.page, 'diner-changed');
    await cara.ev('__settled()');
    await cara.click('.diner-report-sent-btn');
    await cara.wait("document.getElementById('diner-xfer-amount-input')?.value === '15.00'");
    await cara.click('#submit-diner-transfer-btn');
    await says(alice, 'cara', 'No TNG notification matched for RM 19.98 yet. Cara reported RM 15.00, but was asked for RM 19.98. Check the amount in TNG.');
    await alice.page.send('Emulation.setDeviceMetricsOverride', { width: 320, height: 812, deviceScaleFactor: 1, mobile: true });
    await fits(alice, 'the organizer at 320 px');
    assert(await alice.ev(`document.querySelector('.exact-report-row ${line('cara')}').getBoundingClientRect().right <= innerWidth`), 'the line under a report fits at 320 px');
    await tall(alice, '#peer-settlement-card .btn');
    await alice.ev(`document.querySelector('${line('cara')}').scrollIntoView({ block: 'center' }); true`);
    await screenshot(alice.page, 'organizer-320');
    await tabTo(alice, '#checkout-demo-refresh-btn');

    console.log('[10/11] Late and coming back: still "Don\'t pay again"; finished amounts are not read...');
    await alice.click('.decline-pending-transfer-btn');
    await alice.wait("!document.querySelector('.exact-report-row')");
    // Jay's exact amount is counted, and then the debt is the very same number again.
    const pay = (sender, amount) => alice.ev(`__apply('RecordTransfer', () => ({ sender_id: '${sender}', receiver_id: 'alice', amount_sen: ${amount}, note: null, separate_payment: true }))`);
    const jayOwes = (sen) => alice.wait(`state.snapshot.settlement.suggested_transfers.find((t) => t.sender_id === 'jay')?.amount_sen === ${sen}`);
    await pay('jay', 1700);
    await jayOwes(2300);
    await set('jay');
    await says(alice, 'jay', 'No TNG notification matched for RM 23.00 yet.');
    await control('notification', { reference: await reference('jay') });
    await refresh();
    await says(alice, 'jay', seen('RM 23.00'));
    await alice.click('#confirm-exact-jay');
    await jayOwes(undefined);
    await alice.ev(`__apply('ReverseTransfer', (s) => ({ transfer_id: s.transfers.find((t) => t.sender_id === 'jay' && t.amount_sen === 1700).transfer_id, reason: null }))`);
    await jayOwes(1700);
    // Nobody is asked for RM 23.00 twice, so the page is told that the debt is that number again.
    assert(await alice.ev(`(() => { const st = { sender_id: 'jay', receiver_id: 'alice', amount_sen: 2300 };
      return exactIntent('jay').state === 'EVIDENCE_DETECTED' && renderExactSuggestion(state.snapshot, st, 'Jay') === ''; })()`), 'a counted exact amount gives no line and no button again');
    await pay('jay', 1700);
    await jayOwes(undefined);
    // Half of Kay's debt is confirmed, so the other half is asked for with another amount.
    await pay('kay', 800);
    await alice.wait("state.snapshot.settlement.suggested_transfers.find((t) => t.sender_id === 'kay')?.amount_sen === 800");
    await set('kay');
    await says(alice, 'kay', 'No TNG notification matched for RM 7.99 yet.');
    await control('notification', { reference: await reference('kay') });
    await refresh();
    await says(alice, 'kay', seen('RM 7.99'));
    assert(await alice.ev("!!document.getElementById('confirm-exact-kay')"), 'the second half can be confirmed too');
    await alice.ev('window.__asked = []; true');
    await alice.click('#confirm-exact-kay');
    await owes('kay', 0);
    const askedKay = JSON.parse(await alice.ev('JSON.stringify(__asked)'));
    assert(askedKay.length === 2 && askedKay[0].startsWith('Is this a separate payment?') && askedKay[1] === closing('RM 7.99', 'Kay', 1), `both questions, with the last sen: ${askedKay.join(' / ')}`);
    assert(await written('kay') === '[[800,null],[799,1]]', "only the exact amount closes a sen");

    console.log("[11/11] The record form after an expired review, by keyboard at 320 px; a refused write-off...");
    await set('lea');
    await says(alice, 'lea', 'No TNG notification matched for RM 24.99 yet.');
    await control('notification', { reference: await reference('lea') });
    await control('review-expire', { reference: await reference('lea') });
    await refresh();
    await says(alice, 'lea', earlier('RM 24.99'));
    await noButton(alice, 'lea', 'an expired review');
    const fill = async (id, rm) => {
      await alice.ev('__settled()');
      await alice.ev(`document.getElementById('transfer-sender-select').value = '${id}'; document.getElementById('transfer-amount-input').value = ''; document.getElementById('transfer-note-input').value = ''; window.__asked = [];
        document.getElementById('transfer-receiver-select').focus(); true`);
      await tabTo(alice, '#transfer-amount-input');
      await alice.page.send('Input.insertText', { text: rm });
      await tabTo(alice, '#record-transfer-btn');
      await press(alice.page, 'Enter', 13, '\r');
    };
    // Another amount closes nothing and asks nothing new; Cancel records nothing.
    await alice.ev('window.__answer = false; true');
    await fill('lea', '24.99');
    assert(await alice.ev('JSON.stringify(__asked)') === JSON.stringify([closing('RM 24.99', 'Lea', 1)]), 'the form asks too');
    assert(await written('lea') === '[]', 'Cancel records nothing');
    await alice.ev('window.__answer = true; true');
    await fill('lea', '24.98');
    await owes('lea', 2);
    assert(await alice.ev('__asked.length') === 0 && await written('lea') === '[[2498,null]]', 'another amount closes nothing');
    await alice.ev(`__apply('ReverseTransfer', (s) => ({ transfer_id: s.transfers.find((t) => t.sender_id === 'lea').transfer_id, reason: null }))`);
    await owes('lea', 2500);
    await fill('lea', '24.99');
    await owes('lea', 0);
    assert(await written('lea') === '[[2499,1]]', 'the form closes the last sen');
    await fits(alice, 'the balances of the organizer at 320 px');
    // Moe has no checkout, but the page believes so: the server refuses and nothing is recorded.
    await alice.wait('!state.checkoutDemoBusy');
    await alice.ev(`state.checkoutDemo = { ...state.checkoutDemo, intents: [...state.checkoutDemo.intents,
      { ...exactIntent('lea'), senderId: 'moe', amountSen: 2500, paySen: 2498 }] }; true`);
    await fill('moe', '24.98');
    await alice.wait("document.querySelector('.alert-message')?.textContent.includes('Something changed, so nothing was recorded. Check the amount and confirm again.')");
    assert(await alice.ev('JSON.stringify(__asked)') === JSON.stringify([closing('RM 24.98', 'Moe', 2)]) && await written('moe') === '[]', 'refused and unchanged');
    await alice.wait("!document.getElementById('record-transfer-btn').disabled && !state.checkoutDemoBusy && !exactIntent('moe')");
    await alice.wait("document.activeElement?.id === 'transfer-amount-input'");
    // The same for Moe's report: focus stays on its button, and the next press counts the money alone.
    const moe = await person(375);
    await join_(moe, 'moe');
    await moe.ev("__apply('ReportTransfer', () => ({ sender_id: 'moe', receiver_id: 'alice', amount_sen: 2498, note: null }))");
    await alice.wait("document.querySelector('.confirm-pending-transfer-btn')");
    await alice.ev('__settled()');
    await alice.wait('!state.checkoutDemoBusy');
    await alice.ev(`state.checkoutDemo = { ...state.checkoutDemo, intents: [...state.checkoutDemo.intents,
      { ...exactIntent('lea'), senderId: 'moe', amountSen: 2500, paySen: 2498 }] }; window.__asked = []; document.activeElement.blur(); document.querySelector('.alert-message')?.remove();
      document.querySelector('.confirm-pending-transfer-btn').focus(); true`);
    await press(alice.page, 'Enter', 13, '\r');
    await alice.wait("document.querySelector('.alert-message')?.textContent.includes('Something changed, so nothing was recorded.')");
    await alice.wait("!exactIntent('moe') && document.activeElement?.matches('.confirm-pending-transfer-btn')");
    assert(await written('moe') === '[]', 'the report is not confirmed either');
    await alice.click('.decline-pending-transfer-btn');
    await alice.wait("!document.querySelector('.confirm-pending-transfer-btn')");
    await fill('moe', '25.00');
    await owes('moe', 0);
    assert(await written('moe') === '[[2500,null]]', 'the next try works');
    const dan = await person(375);
    await join_(dan, 'dan');
    await exact(dan, 'ready');
    await has(dan, '#exact-own', "Already sent it? Don't pay again. Press I've Sent Payment.", 'opening the page again');
    await dan.ev('(() => { const real = Date.now; Date.now = () => real() + 9 * 60000; updateExactTime(); return true; })()');
    assert(await dan.text('#exact-time') === "Alice's phone may not spot this payment any more, so Alice checks TNG by hand.", 'after the time');
    await has(dan, '#exact-own', "Don't pay again", 'after the time too');
    // Ivy's debt becomes the very number she was asked for, so the page must not say "don't pay" it.
    await alice.ev("__apply('RecordTransfer', () => ({ sender_id: 'ivy', receiver_id: 'alice', amount_sen: 3, note: null }))");
    await exact(ivy, 'same');
    await has(ivy, '#diner-personal-settlement-card', '👉 Pay Alice: RM 19.97', 'the same number');
    await has(ivy, '#exact-own', "Already sent RM 19.97? Don't pay again. Press I've Sent Payment.", 'the same number');
    await hasNot(ivy, '#exact-own', "don't pay RM", 'the same number');
    const hal = await person(375);
    await join_(hal, 'hal');
    await exact(hal, 'unavailable');
    await has(hal, '#exact-own', "An exact amount isn't available. Pay RM 13.00 as usual.", 'refused for good');
    await alice.ev("__apply('RecordTransfer', () => ({ sender_id: 'cara', receiver_id: 'alice', amount_sen: 1500, note: null, separate_payment: true }))");
    await alice.ev("__apply('RecordTransfer', () => ({ sender_id: 'ivy', receiver_id: 'alice', amount_sen: 1997, note: null, separate_payment: true }))");
    await alice.ev('__settled()');
    await refresh();
    const before = (await calls()).length;
    await refresh();
    assert((await calls()).length === before, 'nothing is open any more, so the bridge is not asked');
    assert(await alice.ev('!checkoutDemoNeedsPolling(state.checkoutDemo) && state.checkoutDemoTimers.length === 0'), 'and no read is planned');

    console.log('PASS: exact amounts and TNG detection E2E');
  } catch (error) {
    for (const p of persons) console.error('PAGE', await p.text('#peer-settlement-card').catch(() => null), await p.text('.alert-message').catch(() => null));
    throw error;
  } finally {
    for (const p of persons) p.page.close();
    chrome?.browser.close();
    for (const proc of [chrome?.proc, server?.proc]) {
      if (proc && proc.exitCode === null) {
        const gone = new Promise((resolve) => proc.once('exit', resolve));
        proc.kill();
        await gone;
      }
    }
    await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
