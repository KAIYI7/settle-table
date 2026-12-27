/**
 * Headless Chrome E2E: counting TNG payments per amount (payback mode, docs/checkout-demo.md). The bridge
 * is the stub in tests/checkout_demo_stub.py. One browser context per person. Disposable database, free
 * ports, test values. No real bridge, phone or wallet.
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

const MEAL = 'watch-e2e-3c1d';
const SHARES = { alice: 1000, bob: 2000, cara: 2000, dan: 2350 };
const PEOPLE = Object.keys(SHARES);
const NAME = (id) => id[0].toUpperCase() + id.slice(1);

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
  const proc = spawn(resolvePythonPath(), ['-u', join(REPO_ROOT, 'tools', 'verify_payment_watch_runner.py'), '--port', String(port),
    '--db', join(dir, 'watch.sqlite'), '--mock-ocr', '--mock-notion'], { cwd: REPO_ROOT, env });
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
  console.log('--- Counting TNG payments E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-watch-e2e-'));
  const nonce = randomBytes(32).toString('hex');
  const persons = [];
  let chrome, server;
  try {
    server = await startServer(dir, nonce);
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const O = server.origin;
    const control = async (action, ...args) => {
      const body = action === 'fail' ? { fail: args[0] } : { args };
      const r = await fetch(`${server.stub}/__control/${nonce}/${action}`, { method: 'POST', body: JSON.stringify(body) });
      assert(r.ok, `stub ${action}: ${r.status}`);
      return r.json();
    };
    const person = async (width) => {
      const p = await newPerson(chrome, width);
      persons.push(p);
      return p;
    };
    // Every question is recorded; the answer is OK unless a test changes it.
    const open = async (p) => {
      await p.load(`${O}/#/meal/${MEAL}`, "document.getElementById('peer-settlement-card')");
      await p.ev(MEAL_HELPERS + 'window.__asked = []; window.__answer = true; window.confirm = (m) => { __asked.push(m); return window.__answer; }; true');
    };
    const flat = async (p, selector) => (await p.text(selector) || '').replace(/\s+/g, ' ');
    const row = (sen) => `[data-watch-amount="${sen}"]`;
    const says = async (p, selector, words) => {
      try {
        await p.wait(`(document.querySelector(${JSON.stringify(selector)})?.innerText || '').replace(/\\s+/g, ' ').includes(${JSON.stringify(words)})`, 20000);
      } catch {
        throw new Error(`"${words}" is not in "${await flat(p, selector)}"`);
      }
    };
    const silent = async (p, selector, words, what) => {
      const text = await flat(p, selector);
      assert(!text.includes(words), `${what}: "${words}" is in "${text}"`);
    };
    const confirmable = (p) => p.ev("[...document.querySelectorAll('.watch-confirm-btn')].map((b) => b.dataset.sender).join()");
    const fits = async (p, what) => assert(await p.ev('document.documentElement.scrollWidth <= innerWidth'), `${what} scrolls sideways`);

    console.log('[1/7] A funded bill with two equal shares; nothing is watched before the organizer starts...');
    const alice = await person(1100);
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: ${JSON.stringify(PEOPLE.map((id) => ({ id, name: NAME(id), organizer: id === 'alice' })))} })`);
    assert(boot.status === 201, `bootstrap: ${JSON.stringify(boot)}`);
    await alice.load(`${O}/#/meal/${MEAL}`, "state.snapshot?.meal_id === '" + MEAL + "'");
    await alice.ev(MEAL_HELPERS);
    await alice.ev(`(async () => {
      const shares = ${JSON.stringify(SHARES)};
      const items = Object.entries(shares).map(([id, line_sen]) => ({ id: 'i-' + id, label: 'Dish', quantity: [1, 1], line_sen }));
      const total = items.reduce((n, i) => n + i.line_sen, 0);
      await __apply('ReplaceReceipt', (s) => ({ expected_financial_revision: s.financial_revision,
        receipt: { items, adjustments: [], subtotal_sen: total, total_sen: total, included_tax_sen: 0 } }));
      for (const id of Object.keys(shares)) {
        const s = await __snap();
        const r = await __post('/api/meals/${MEAL}/apply', { kind: 'AssignParticipantQuantity', command_id: 'a-' + id, participant_id: id, item_id: 'i-' + id,
          quantity: [1, 1], expected_item_revision: s.items.find((i) => i.item_id === 'i-' + id).item_revision, expected_financial_revision: s.financial_revision });
        if (r.status !== 200) throw new Error(JSON.stringify(r));
      }
      await __apply('ReviewReceipt', (s) => ({ expected_financial_revision: s.financial_revision, receipt_digest: s.receipt_digest }));
      await __apply('Finalize', (s) => ({ expected_financial_revision: s.financial_revision }));
      await __apply('RecordContribution', () => ({ participant_id: 'alice', amount_sen: total, payment_method: 'card' }));
      return true;
    })()`);
    const bob = await person(320);
    const invite = await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: 'bob', invite_ttl: 3600 })`);
    await bob.load(`${O}/`, "document.getElementById('create-meal-form')");
    const joined = await bob.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(invite.body.token)} })`);
    assert(joined.status === 200, `bob joins: ${JSON.stringify(joined)}`);
    await open(bob);
    await open(alice);
    await says(alice, '#payment-watch-start-btn', 'Start watching TNG for RM 20.00 and RM 23.50');
    // Many amounts: the button grows instead of running out of the card.
    for (const width of [320, 375]) {
      await alice.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
      const over = await alice.ev(`(() => { const kept = state.paymentWatch.startable; state.paymentWatch.startable = [123456, 234567, 345678, 456789, 567890];
        updateMealUI(); const b = document.getElementById('payment-watch-start-btn'); const box = document.getElementById('payment-watch').getBoundingClientRect();
        const r = b.getBoundingClientRect(); const over = [r.right - box.right, b.scrollWidth - b.clientWidth, 44 - r.height];
        state.paymentWatch.startable = kept; updateMealUI(); return Math.max(...over); })()`);
      assert(over <= 0, `the start button at ${width}px: ${over}`);
    }
    await alice.page.send('Emulation.setDeviceMetricsOverride', { width: 1100, height: 812, deviceScaleFactor: 1, mobile: true });
    await says(alice, '.payment-watch-read-out', 'My phone will count TNG payments of the amounts you owe me, for 24 hours.');
    assert(!await bob.ev("!!document.querySelector('.payment-watch, .payment-watch-notice')"), 'the diner sees nothing yet');
    assert(!await alice.ev("!!document.querySelector('.checkout-demo-card')"), 'the old demo cards are gone');

    console.log('[2/7] Alice starts with the keyboard and keeps a half-filled form; Bob sees the notice, not a count...');
    await alice.ev("document.getElementById('transfer-amount-input').value = '3.21'; document.getElementById('transfer-note-input').value = 'half typed'; true");
    // The server starts the watches, but its answer gets lost on the way to the page.
    await alice.ev(`window.__fetch = window.fetch; window.fetch = async (u, o) => {
      const r = await __fetch(u, o);
      if (!String(u).includes('payment-watch')) return r;
      window.fetch = __fetch;
      throw new TypeError('lost');
    }; true`);
    await alice.ev("document.getElementById('payment-watch-start-btn').focus(); true");
    await press(alice.page, 'Enter', 13, '\r');
    await says(alice, row(2000), 'No payment of RM 20.00 seen yet (2 expected).');
    await says(alice, row(2350), 'No payment of RM 23.50 seen yet (1 expected).');
    const watchBox = await flat(alice, '#payment-watch');
    assert(watchBox.split('Watching until').length === 2 && watchBox.includes('A count is not proof.'), `the end is said once: ${watchBox}`);
    // The long text is one press away, whole, and stays open when the page is redrawn.
    const help = async (p, id, words) => {
      assert(!(await flat(p, '#' + id)).includes(words), `${id} is closed at first`);
      await p.click(`#${id} summary`);
      await says(p, '#' + id, words);
      await p.wait(`state.watchHelpOpen === '${id}'`);
      await p.ev(`document.getElementById('${id}-summary').focus(); __settled().then(updateMealUI)`);
      await says(p, '#' + id, words);
      assert(await p.ev('document.activeElement.id') === `${id}-summary`, `${id} keeps the keyboard`);
    };
    await help(alice, 'watch-help', 'Someone else may have paid the same amount, and TNG may repeat a notification. If the phone or this computer was offline for hours, the count may be too low. Press Retry in the phone app.');
    assert(await alice.ev("['amount-input', 'note-input'].map((i) => document.getElementById('transfer-' + i).value).join('|')") === '3.21|half typed', 'the form keeps its text');
    assert(!await alice.ev("!!document.getElementById('payment-watch-start-btn')"), 'nothing left to start');
    await says(bob, '.payment-watch-notice', "Pay the full RM 20.00. The organizer's phone counts TNG payments of this amount until");
    await help(bob, 'watched-help', 'TNG shows the organizer your name and amount. SettleTable and the bridge keep only the amount, the time and technical IDs, never your name. The organizer checks TNG before marking you paid.');
    const day = await bob.ev("new Date(state.snapshot.watched_amounts[0].ends_at).toLocaleDateString([], { weekday: 'short' })");
    assert((await flat(bob, '.payment-watch-notice')).includes(`until ${day}`), 'the end names its day');
    await fits(bob, 'the diner at 320 px');
    await bob.ev("document.getElementById('diner-personal-settlement-card').scrollIntoView(); true");
    await screenshot(bob.page, 'diner-320');

    console.log('[3/7] Two equal payments: a count without a name; the diner learns nothing...');
    const bobSaw = await flat(bob, '#diner-personal-settlement-card');
    await control('pay', 2000);
    await says(alice, row(2000), '1 of 2 payments of RM 20.00 seen. Unverified: check the names in TNG.');  // the page asks by itself
    assert(await confirmable(alice) === 'bob,cara', `either may have paid: ${await confirmable(alice)}`);
    await silent(alice, row(2000), 'Only', 'no name for a shared amount');
    await alice.page.send('Emulation.setDeviceMetricsOverride', { width: 320, height: 812, deviceScaleFactor: 1, mobile: true });
    await fits(alice, 'the organizer at 320 px');
    const heights = JSON.parse(await alice.ev("JSON.stringify([...document.querySelectorAll('#payment-watch button')].map((b) => b.getBoundingClientRect().height))"));
    assert(heights.length === 3 && heights.every((h) => h >= 44), `buttons at least 44 px high: ${heights}`);
    await alice.ev("document.getElementById('payment-watch').scrollIntoView(); true");
    await screenshot(alice.page, 'organizer-320');
    await alice.page.send('Emulation.setDeviceMetricsOverride', { width: 1100, height: 812, deviceScaleFactor: 1, mobile: true });
    const check = async () => {
      await alice.wait('!state.paymentWatchBusy');
      await alice.click('#payment-watch-refresh-btn');
      await alice.wait('!state.paymentWatchBusy');
    };
    await control('pay', 2350);
    await check();
    await says(alice, row(2350), '1 of 1 payments of RM 23.50 seen. Only Dan owes this amount. Unverified: check the name in TNG.');

    console.log('[4/7] Cancel records nothing; OK records exactly the full share, once...');
    await alice.ev('window.__answer = false; true');
    await alice.click('#watch-confirm-cara');
    assert((await alice.ev('__asked.join()')).includes("Did Cara pay you RM 20.00?"), 'the question');
    assert((await alice.ev('__asked.join()')).includes("Press OK only if TNG shows Cara's name on it."), 'the question asks for the name');
    assert((await alice.ev('__snap()')).transfers.length === 0, 'nothing recorded after Cancel');
    await alice.ev(`window.__answer = true; window.__late = [];
      new MutationObserver(() => {
        if (state.snapshot.transfers.length && document.getElementById('watch-confirm-bob')) __late.push(1);
      }).observe(document.body, { childList: true, subtree: true }); true`);
    await alice.click('#watch-confirm-cara');
    // One payment was seen and it is confirmed now: Bob must not look paid.
    await says(alice, row(2000), '1 of 2 payments of RM 20.00 seen. 1 of this amount already confirmed. If that was cash or an earlier payment, check TNG again.');
    assert(await alice.ev('__late.length') === 0, 'not even for a moment a button for Bob');
    assert(await confirmable(alice) === 'dan', `no button for Bob: ${await confirmable(alice)}`);
    await silent(alice, row(2000), 'Only Bob', 'no hint at Bob');
    const transfers = (await alice.ev('__snap()')).transfers;
    assert(transfers.length === 1 && transfers[0].sender_id === 'cara' && transfers[0].amount_sen === 2000, `one transfer: ${JSON.stringify(transfers)}`);
    assert(await flat(bob, '#diner-personal-settlement-card') === bobSaw, 'the diner page did not change');

    const words = (w) => alice.ev(`paymentWatchLines({ amount_sen: 100, state: 'WATCHING', seen: 1, unclear: 0, confirmed: 0, to_check: 1, owing: ['dan'],
      ends_at: '2026-01-01T00:00:00Z', ...${JSON.stringify(w)} }, () => 'Dan', []).join(' ')`);
    assert((await words({})).includes('Only Dan owes'), 'a name when nobody else can have paid');
    assert(!(await words({ elsewhere: true })).includes('Dan'), 'no name when another meal has the amount');

    console.log('[5/7] A report uses the usual confirmation; extra and changed notifications are explained...');
    await control('pay', 2000);
    await check();
    assert(await confirmable(alice) === 'bob,dan', `Bob's payment can be confirmed: ${await confirmable(alice)}`);
    await bob.ev("__apply('ReportTransfer', () => ({ sender_id: 'bob', receiver_id: 'alice', amount_sen: 2000 }))");
    await says(alice, row(2000), 'Confirm Received from Bob (says they paid)');
    assert(await confirmable(alice) === 'bob,dan', 'a waiting report is answered here');
    for (const width of [375, 1280]) {
      await alice.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: width < 1000 });
      await alice.ev("document.getElementById('payment-watch').scrollIntoView({ block: 'center' }); true");
      await screenshot(alice.page, `organizer-report-${width}`);
    }
    await alice.page.send('Emulation.setDeviceMetricsOverride', { width: 1100, height: 812, deviceScaleFactor: 1, mobile: true });
    await control('pay', 2000);
    await control('pay', 2000);
    await control('change', 2000);
    await check();
    await says(alice, row(2000), '3 payments of RM 20.00 seen, but only 2 expected. One may be from someone else, or counted twice.');
    await says(alice, row(2000), '1 more notification changed after arriving, so the count may be too low.');

    console.log('[6/7] A silent bridge: the old count stays, without a button...');
    await control('fail', 'drop');
    await check();
    await says(alice, row(2000), 'Bob says they paid.');
    await says(alice, '#payment-watch', "The count can't be updated now. Last checked");
    assert(await confirmable(alice) === '', 'no button on an old count');
    await control('fail', null);
    await check();
    await silent(alice, '#payment-watch', "can't be updated", 'after the bridge is back');
    assert(await confirmable(alice) === 'bob,dan', 'the buttons are back');
    // Bob's button answers his report. A second transfer would count his money twice.
    await alice.ev('window.__asked = []; window.__answer = false; true');
    await alice.click('#watch-confirm-bob');
    assert((await alice.ev('__asked.join()')).startsWith('Did Bob pay you RM 20.00?') && (await alice.ev('__asked.join()')).includes("Press OK only if TNG shows Bob's name on it.")
      && await alice.ev('__asked.length') === 1, `one question, with the name: ${await alice.ev('__asked.join()')}`);
    assert((await alice.ev('__snap()')).transfers.length === 1, 'nothing recorded after Cancel');
    await alice.ev('window.__answer = true; true');
    await alice.click('#watch-confirm-bob');
    await alice.wait("state.snapshot.transfers.length === 2 && !state.snapshot.pending_transfers.some((t) => t.status === 'pending')");
    const answered = await alice.ev('__snap()');
    const his = answered.pending_transfers.find((t) => t.sender_id === 'bob');
    assert(his.status === 'confirmed' && answered.transfers.filter((t) => t.sender_id === 'bob').length === 1
      && answered.transfers.some((t) => t.transfer_id === his.transfer_id), `his report became the one transfer: ${JSON.stringify(his)}`);

    console.log('[7/7] After 24 hours: the watch ends and a new one counts from zero...');
    await control('advance', 86400);
    await check();
    await says(alice, row(2350), 'Watching ended. Check TNG for later payments. Starting again counts from zero.');
    assert(await confirmable(alice) === '', 'no button after the end');
    await alice.click('#payment-watch-start-btn');
    await says(alice, row(2350), 'No payment of RM 23.50 seen yet (1 expected).');
    for (const p of persons) assert(!p.page.console.some((line) => /error/i.test(line)), `console: ${p.page.console}`);
    console.log('PASS: counting TNG payments');
  } finally {
    for (const p of persons) p.page.close();
    if (chrome) { chrome.browser.close(); chrome.proc.kill(); }
    if (server) server.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
