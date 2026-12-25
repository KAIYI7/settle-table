/**
 * Headless Chrome E2E: KaiPay's signed simulated-payment callbacks (docs/payment-simulation.md).
 *
 * This script plays KaiPay: a loopback payment API that never gets past PROCESSING, and callbacks signed
 * with the published test secret. The result must reach the page by callback, marked as such, also after a
 * reload and with KaiPay gone, while the bill stays unpaid. Disposable database, free ports, test values.
 */
import { spawn } from 'node:child_process';
import { createHmac, randomUUID } from 'node:crypto';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer as createHttpServer } from 'node:http';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:net';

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

const MEAL = 'callback-e2e-3c4d5e';
const MERCHANT = '99999999-8888-4777-8666-555555555555';
const KID = '11111111-2222-4333-8444-555555555555';
const SECRET = 'AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8'; // published example in KaiPay's docs/webhooks.md

// KaiPay's payment API as far as SettleTable uses it. Every payment stays in PROCESSING.
async function startKaiPay() {
  const payments = new Map();
  const server = createHttpServer((req, res) => {
    let raw = '';
    req.on('data', (d) => { raw += d; });
    req.on('end', () => {
      const reference = req.url.split('/').pop();
      if (req.method === 'PUT' && !payments.has(reference)) {
        payments.set(reference, { clientReference: reference, paymentId: randomUUID(), ...JSON.parse(raw),
          status: 'PROCESSING', version: 1, simulation: true, updatedAt: '2026-12-23T00:00:00Z' });
      }
      const data = payments.get(reference);
      res.writeHead(data ? 200 : 404, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ success: Boolean(data), data }));
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  return { payments, origin: `http://127.0.0.1:${server.address().port}`,
    stop: () => { server.closeAllConnections(); return new Promise((resolve) => server.close(resolve)); } };
}

async function startServer(dir, kaipayOrigin) {
  const port = await freePort();
  const origin = `http://127.0.0.1:${port}`;
  const env = { ...process.env, SETTLETABLE_KAIPAY_ENABLED: '1', SETTLETABLE_KAIPAY_BASE_URL: kaipayOrigin,
    SETTLETABLE_KAIPAY_CREDENTIAL: `kp_int_fixture.${'A'.repeat(43)}`, SETTLETABLE_KAIPAY_INTEGRATION_ID: randomUUID(),
    SETTLETABLE_KAIPAY_NAMESPACE: randomUUID(), SETTLETABLE_KAIPAY_WEBHOOK_MERCHANT_ID: MERCHANT,
    SETTLETABLE_KAIPAY_WEBHOOK_KEYS: `${KID}:${SECRET}` };
  delete env.SETTLETABLE_ACCOUNTS_ENABLED;
  const proc = spawn(resolvePythonPath(), ['-u', join(REPO_ROOT, 'tools', 'run_demo.py'), '--host', '127.0.0.1',
    '--port', String(port), '--db', join(dir, 'callback.sqlite'), '--mock-ocr', '--mock-notion'], { cwd: REPO_ROOT, env });
  let spawnError;
  proc.on('error', (error) => { spawnError = error; });
  proc.stderr.on('data', (d) => process.env.SETTLETABLE_E2E_VERBOSE && process.stderr.write(d));
  for (let i = 0; i < 150; i++) {
    if (spawnError) throw spawnError;
    if (proc.exitCode !== null) throw new Error(`server exited with ${proc.exitCode}`);
    try {
      if ((await fetch(`${origin}/api/public-config`)).ok) return { proc, origin };
    } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
  proc.kill();
  throw new Error('server did not start');
}

async function sendCallback(origin, payment, type, status, amount = payment.amountCents) {
  const id = randomUUID();
  const body = JSON.stringify({ id, type, version: 1, occurred_at: new Date().toISOString(), merchant_id: MERCHANT,
    data: { payment_id: payment.paymentId, amount_cents: amount, currency: 'MYR', status } });
  const t = Math.floor(Date.now() / 1000);
  const v1 = createHmac('sha256', Buffer.from(SECRET, 'base64url')).update(`v1\n${KID}\n${t}\n${body}`).digest('hex');
  const res = await fetch(`${origin}/api/integrations/kaipay/events`, { method: 'POST', body, headers: {
    'Content-Type': 'application/json; charset=UTF-8', 'Webhook-Id': id, 'Webhook-Signature': `t=${t},kid=${KID},v1=${v1}` } });
  assert(res.status === 200, `callback answered ${res.status}`);
}

async function main() {
  console.log('--- Payment callback E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-callback-e2e-'));
  let chrome, server, kaipay;
  try {
    kaipay = await startKaiPay();
    server = await startServer(dir, kaipay.origin);
    const O = server.origin;
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const b = browserHelpers(chrome.page);
    await chrome.page.send('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true });

    console.log('[1/6] A finalized bill of RM 40 for Alice and Bob...');
    await b.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await b.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: 'Bob', organizer: false }] })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const apply = async (body) => {
      const r = await b.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        const f = { fin: s.financial_revision, digest: s.receipt_digest, item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
        return __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision, ...(${body})(f) }); })()`);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_financial_revision: f.fin, receipt: {
      items: ['alice', 'bob'].map((id) => ({ id, label: 'Set for ' + id, quantity: [1, 1], line_sen: 2000 })),
      adjustments: [], subtotal_sen: 4000, total_sen: 4000, included_tax_sen: 0 } })`);
    for (const who of ['alice', 'bob']) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${who}', quantity: 1,
        expected_item_revision: f.item['${who}'], expected_financial_revision: f.fin })`);
    }
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_financial_revision: f.fin })");

    const control = (who) => `[data-simulation-participant="${who}"]`;
    const shows = (who, words) => b.wait(`document.querySelector('${control(who)} .simulation-status')?.innerText === ${JSON.stringify(words)}`);
    const open = () => b.load(`${O}/#/meal/${MEAL}`, `document.querySelector('${control('bob')}')`);
    const bill = () => b.ev(`__get('/api/meals/${MEAL}/snapshot').then((r) => JSON.stringify([r.body.funding, r.body.settlement, r.body.revision]))`);
    const refresh = (who) => b.click(`${control(who)} [data-simulation-action="refresh"]`);
    const initiate = async (who) => {
      await b.wait(`document.querySelector('${control(who)} [data-simulation-action="initiate"]:not([disabled])')`);
      const known = new Set(kaipay.payments.keys());
      await b.click(`${control(who)} [data-simulation-action="initiate"]`);
      await shows(who, 'Pending simulated authorization');
      return [...kaipay.payments].find(([reference]) => !known.has(reference))[1];
    };

    console.log("[2/6] Bob's simulation is accepted, and the poll stays pending...");
    await open();
    const before = await bill();
    const payment = await initiate('bob');

    console.log('[3/6] The page is closed; KaiPay reports the result...');
    await chrome.page.navigate('about:blank');
    await sendCallback(O, payment, 'payment.authorized', 'AUTHORIZED');
    await open();
    await shows('bob', 'Simulated authorization approved, confirmed by callback');
    assert(await b.text(`${control('bob')} [role="status"] .simulation-hint`) === 'Simulation only: no money moved and the bill is unchanged.',
      'the approved result says that no money moved');
    assert(await b.ev(`!document.querySelector('${control('bob')} [data-simulation-action="initiate"]')`), 'nothing left to request');
    assert((await b.text('#restaurant-funding-card #kaipay-demo-section .simulation-notice')).includes('Simulation only'), 'the notice stays');
    assert(await b.text('#simulated-funding-line') ===
      "Simulated: RM 20.00 approved in KaiPay at the last check (1 of 2 people). Not real money, so it isn't counted here.", 'the simulated line');
    for (const width of [320, 375]) {
      await chrome.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
      assert(await b.ev('document.documentElement.scrollWidth - window.innerWidth') <= 0, `no sideways scrolling at ${width}px`);
    }
    await b.ev(`document.querySelector('${control('bob')}').scrollIntoView({ block: 'center' }); true`);
    await screenshot(chrome.page, 'callback-approved-375');

    console.log('[4/6] A callback for another amount asks for a review...');
    await sendCallback(O, await initiate('alice'), 'payment.declined', 'DECLINED', 1);
    await refresh('alice');
    await shows('alice', 'Request conflict — operator review needed');

    console.log('[5/6] KaiPay stops: the result stays, and the bill never changed...');
    await kaipay.stop();
    kaipay = null;
    await open();
    await shows('bob', 'Simulated authorization approved, confirmed by callback');
    assert(await bill() === before, 'funding, settlement and revision are unchanged');

    console.log('[6/6] The bill is paid and the meal is opened in a background tab, without "Pay with KaiPay"...');
    await apply("() => ({ kind: 'RecordContribution', participant_id: 'alice', amount_sen: 4000, payment_method: 'cash' })");
    await chrome.page.send('Page.addScriptToEvaluateOnNewDocument', { source: `window.__shown = 'hidden';
      Object.defineProperty(document, 'visibilityState', { get: () => window.__shown });
      window.__statusReads = 0; // counted when they start: with KaiPay gone, an answer takes a while
      const ask = window.fetch; window.fetch = (url, ...rest) => {
        if (String(url).endsWith('/payment-simulation')) window.__statusReads++;
        return ask(url, ...rest);
      };` });
    const turn = (to) => b.ev(`window.__shown = '${to}'; document.dispatchEvent(new Event('visibilitychange')); true`);
    const statusReads = () => b.ev('window.__statusReads');
    const settle = () => new Promise((r) => setTimeout(r, 1000));
    await b.load(`${O}/#/meal/${MEAL}`, "document.getElementById('restaurant-funding-card')");
    await settle();
    assert(await b.ev('settletable.state.snapshot.payment_simulation_enabled === true && !settletable.state.snapshot.payment_checkout_enabled'),
      'only the simulation is on');
    assert(await b.ev("settletable.state.snapshot.funding.unfunded_sen") === 0, 'the bill is paid');
    assert(await statusReads() === 0 && !await b.ev("document.querySelector('#kaipay-demo-section, #simulated-funding-line')"),
      'nothing was read in the background, so nothing is shown');
    await turn('visible');
    await shows('bob', 'Simulated authorization approved, confirmed by callback');
    await shows('alice', 'Request conflict — operator review needed');
    assert((await b.text('#simulated-funding-line'))?.includes('RM 20.00 approved'), 'the simulated line is there without a reload');
    assert(await b.ev("!document.querySelector('[data-simulation-action=\"initiate\"]')"), 'nothing to request on a paid bill');
    assert(await statusReads() === 2, `one read for each person, not ${await statusReads()}`);
    await turn('hidden');
    await turn('visible');
    await settle();
    assert(await statusReads() === 2, `showing the tab again reads nothing more, but there are ${await statusReads()} reads`);

    console.log('PASS: payment callback E2E');
  } finally {
    chrome?.page.close();
    for (const proc of [chrome?.proc, server?.proc]) {
      if (proc && proc.exitCode === null) {
        const gone = new Promise((resolve) => proc.once('exit', resolve));
        proc.kill();
        await gone;
      }
    }
    await kaipay?.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
