/**
 * Headless Chrome E2E: "Pay with KaiPay" (docs/payment-simulation.md).
 *
 * This script plays KaiPay: its integration API, and its payer page at http://localhost:<port>/pay, which
 * links back to http://127.0.0.1:<port>/?reference=... Those are two sites, so the way back also proves
 * that the SameSite=Strict session still works. One browser context per person. Disposable database, free
 * ports, test values.
 */
import { spawn } from 'node:child_process';
import { randomBytes, randomUUID } from 'node:crypto';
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

const MEAL = 'checkout-e2e-7f8a9b';
const PEOPLE = ['alice', 'bob', 'cara', 'dan', 'eve', 'fay', 'gil'];

const PAYER_PAGE = `<!doctype html><title>KaiPay</title><h1>Pay (simulation)</h1><p id="state">…</p>
<button id="pay" hidden>Pay</button> <a id="back" hidden>Back to SettleTable</a>
<script>
  const ask = async (method) => {
    const r = await (await fetch('/payer', { method, headers: { Authorization: 'Bearer ' + location.hash.slice(1) } })).json();
    document.getElementById('state').textContent = r.state;
    document.getElementById('pay').hidden = r.state !== 'READY';
    if (r.back) { const a = document.getElementById('back'); a.href = r.back; a.hidden = false; }
  };
  document.getElementById('pay').onclick = () => ask('POST');
  ask('GET');
</script>`;

// KaiPay as far as this flow sees it. A new link replaces the earlier one for the same reference.
async function startKaiPay() {
  const kaipay = { payments: new Map(), links: new Map(), tokens: [], calls: [], decision: 'AUTHORIZED', refuse: 0,
    returnOrigin: null, gate: { page: null, status: null }, referrers: [] };
  const server = createHttpServer((req, res) => {
    let raw = '';
    req.on('data', (d) => { raw += d; });
    req.on('end', async () => {
      const json = (status, value) => {
        res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
        res.end(JSON.stringify(value));
      };
      const { pathname } = new URL(req.url, 'http://localhost');
      if (pathname === '/pay') {
        kaipay.referrers.push(req.headers.referer ?? null, req.headers.cookie ?? null);
        await kaipay.gate.page;
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
        return res.end(PAYER_PAGE);
      }
      if (pathname === '/payer') {
        const reference = kaipay.links.get(req.headers.authorization?.slice(7));
        if (!reference) return json(404, { state: 'NOT FOUND' });
        if (req.method === 'POST' && !kaipay.payments.has(reference)) {
          kaipay.payments.set(reference, { clientReference: reference, paymentId: randomUUID(), amountCents: 800, currency: 'MYR',
            status: kaipay.decision, version: 2, simulation: true, updatedAt: '2026-12-24T00:00:00Z' });
        }
        return json(200, { state: kaipay.payments.get(reference)?.status ?? 'READY',
          back: `${kaipay.returnOrigin}/?reference=${reference}` });
      }
      if (!pathname.startsWith('/v1/integrations/')) return json(404, {});
      const [, , , kind, reference] = pathname.split('/');
      kaipay.calls.push(`${req.method} ${kind}`);
      const payment = kaipay.payments.get(reference) ?? null;
      if (kind === 'payments') {
        if (req.method === 'GET') await kaipay.gate.status;
        return json(payment ? 200 : 404, { success: Boolean(payment), data: payment });
      }
      if (kaipay.refuse) return json(kaipay.refuse, { success: false });
      const token = randomBytes(32).toString('base64url');
      kaipay.tokens.push(token);
      for (const [old, ref] of kaipay.links) if (ref === reference) kaipay.links.delete(old);
      kaipay.links.set(token, reference);
      return json(200, { success: true, message: 'OK', timestamp: 'now', data: { clientReference: reference, ...JSON.parse(raw),
        checkoutUrl: payment ? null : `${kaipay.page}/pay#${token}`, expiresAt: payment ? null : '2099-01-01T00:00:00Z',
        payment, simulation: true } });
    });
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  return Object.assign(kaipay, { api: `http://127.0.0.1:${port}`, page: `http://localhost:${port}`,
    stop: () => { server.closeAllConnections(); return new Promise((resolve) => server.close(resolve)); } });
}

async function startServer(dir, kaipay) {
  const port = await freePort();
  const origin = `http://127.0.0.1:${port}`;
  const env = { ...process.env, SETTLETABLE_KAIPAY_ENABLED: '1', SETTLETABLE_KAIPAY_BASE_URL: kaipay.api,
    SETTLETABLE_KAIPAY_CREDENTIAL: `kp_int_fixture.${'A'.repeat(43)}`, SETTLETABLE_KAIPAY_INTEGRATION_ID: randomUUID(),
    SETTLETABLE_KAIPAY_NAMESPACE: randomUUID(), SETTLETABLE_KAIPAY_CHECKOUT_ORIGIN: kaipay.page };
  for (const name of ['SETTLETABLE_ACCOUNTS_ENABLED', 'SETTLETABLE_KAIPAY_WEBHOOK_MERCHANT_ID', 'SETTLETABLE_KAIPAY_WEBHOOK_KEYS']) delete env[name];
  const proc = spawn(resolvePythonPath(), ['-u', join(REPO_ROOT, 'tools', 'run_demo.py'), '--host', '127.0.0.1',
    '--port', String(port), '--db', join(dir, 'checkout.sqlite'), '--mock-ocr', '--mock-notion'], { cwd: REPO_ROOT, env });
  const server = { proc, origin, output: '' };
  let spawnError;
  proc.on('error', (error) => { spawnError = error; });
  for (const stream of [proc.stdout, proc.stderr]) {
    stream.on('data', (d) => {
      server.output += d;
      if (process.env.SETTLETABLE_E2E_VERBOSE) process.stderr.write(d);
    });
  }
  for (let i = 0; i < 150; i++) {
    if (spawnError) throw spawnError;
    if (proc.exitCode !== null) throw new Error(`server exited with ${proc.exitCode}: ${server.output}`);
    try {
      if ((await fetch(`${origin}/api/public-config`)).ok) return server;
    } catch {}
    await new Promise((r) => setTimeout(r, 100));
  }
  proc.kill();
  throw new Error('server did not start');
}

// A person: their own cookies and storage.
async function newPerson(chrome, width = 375) {
  const { browserContextId } = await chrome.browser.send('Target.createBrowserContext');
  const { targetId } = await chrome.browser.send('Target.createTarget', { url: 'about:blank', browserContextId });
  const page = new CDPPage(`ws://${chrome.endpoint}/devtools/page/${targetId}`);
  await page.send('Page.enable');
  await page.send('Runtime.enable');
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

function gate() {
  let open;
  const promise = new Promise((resolve) => { open = resolve; });
  return { promise, open };
}

async function main() {
  console.log('--- Pay with KaiPay E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-checkout-e2e-'));
  let chrome, server, kaipay;
  const persons = [];
  const person = async (width) => {
    const p = await newPerson(chrome, width);
    persons.push(p);
    return p;
  };
  try {
    kaipay = await startKaiPay();
    server = await startServer(dir, kaipay);
    const O = server.origin;
    kaipay.returnOrigin = O;
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));

    const control = (id) => `[data-simulation-participant="${id}"]`;
    const pay = (id) => `${control(id)} [data-simulation-action="pay"]`;
    const NOT_YET = 'No payment has arrived yet';
    const shows = (p, id, words) => p.wait(`document.querySelector('${control(id)} .simulation-status')?.innerText === ${JSON.stringify(words)}`);
    const ready = (p, id) => p.wait(`document.querySelector('${pay(id)}:not([disabled])')`);
    const alerts = (p, words) => p.wait(`document.querySelector('.alert-message')?.textContent === ${JSON.stringify(words)}`);
    const atKaiPay = (p, state = 'READY') => p.wait(`location.origin === '${kaipay.page}' && document.getElementById('state')?.textContent === '${state}'`);
    const stored = (p) => p.ev("sessionStorage.getItem('settletable_checkout_return')");
    const inMeal = async (p) => {
      await p.wait(`location.href === '${O}/#/meal/${MEAL}'`);
      await p.ev(PAGE_HELPERS);
    };
    const open = async (p) => {
      await p.load(`${O}/#/meal/${MEAL}`, "document.querySelector('.allocation-simulation')");
    };

    console.log('[1/9] A finalized bill of RM 56 for seven people...');
    const alice = await person();
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: ${JSON.stringify(PEOPLE)}
      .map((id) => ({ id, name: id, organizer: id === 'alice' })) })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const apply = async (body) => {
      const r = await alice.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        const f = { fin: s.financial_revision, digest: s.receipt_digest, item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
        return __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision, ...(${body})(f) }); })()`);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_financial_revision: f.fin, receipt: {
      items: ${JSON.stringify(PEOPLE)}.map((id) => ({ id, label: 'Set for ' + id, quantity: [1, 1], line_sen: 800 })),
      adjustments: [], subtotal_sen: 5600, total_sen: 5600, included_tax_sen: 0 } })`);
    for (const who of PEOPLE) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${who}', quantity: 1,
        expected_item_revision: f.item['${who}'], expected_financial_revision: f.fin })`);
    }
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_financial_revision: f.fin })");
    const bill = () => alice.ev(`__get('/api/meals/${MEAL}/snapshot').then((r) => JSON.stringify([r.body.funding, r.body.settlement, r.body.financial_revision, r.body.calculation]))`);
    const before = await bill();
    const join_ = async (id, width) => {
      const inv = await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: '${id}', invite_ttl: 3600 })`);
      const p = await person(width);
      await p.load(`${O}/`, "document.getElementById('create-meal-form')");
      const red = await p.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(inv.body.token)} })`);
      assert(red.status === 200 || red.status === 201, `redeem ${red.status}`);
      await open(p);
      await shows(p, id, NOT_YET);
      return p;
    };

    console.log('[2/9] Bob pays with the keyboard only, at 320 px...');
    const bob = await join_('bob', 320);
    await ready(bob, 'bob');
    assert(await bob.ev("document.querySelectorAll('.allocation-simulation').length") === 1, 'a diner sees only their own share');
    assert(!/Simulate authorization|Retry same|Not requested|not paid/i.test(await bob.text('#app')), 'the old wording is gone');
    assert((await bob.text('.simulation-notice')) === 'Simulation only — no money moved; reimbursement unchanged.', 'the notice stays');
    for (const width of [320, 375, 1280]) {
      await bob.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: width < 1000 });
      const sizes = await bob.ev(`[document.documentElement.scrollWidth - innerWidth, ...[...document.querySelectorAll('.simulation-actions .btn')].map((b) => b.getBoundingClientRect().height)]`);
      assert(sizes.length === 3 && sizes[0] <= 0 && sizes[1] >= 40 && sizes[2] >= 40, `layout at ${width}px: ${sizes}`);
    }
    await bob.page.send('Emulation.setDeviceMetricsOverride', { width: 320, height: 812, deviceScaleFactor: 1, mobile: true });
    await tabTo(bob, pay('bob'));
    await screenshot(bob.page, 'checkout-diner-320');
    await press(bob.page, 'Enter', 13, '\r');
    await atKaiPay(bob);
    assert(kaipay.referrers.every((value) => value === null), 'no referrer and no cookie reach the payer page');
    await tabTo(bob, '#pay');
    await press(bob.page, 'Enter', 13, '\r');
    await atKaiPay(bob, 'AUTHORIZED');
    await tabTo(bob, '#back');
    await press(bob.page, 'Enter', 13, '\r');
    await inMeal(bob);
    await shows(bob, 'bob', 'Simulated authorization approved');
    assert(await stored(bob) === null, 'the return is used up');
    assert(!await bob.ev(`document.querySelector('${pay('bob')}')`), 'nothing left to pay');
    await screenshot(bob.page, 'checkout-approved-320');

    console.log('[3/9] Cara: the button stays locked until the page is gone, and comes back unpaid...');
    const cara = await join_('cara');
    await ready(cara, 'cara');
    // Chrome answers no debugger command while the next page is on its way, so the page checks itself:
    // still locked after a redraw, then restored from memory (status first, then the button).
    await cara.ev(`window.__probe = (async () => {
      const button = () => document.querySelector('${pay('cara')}');
      const status = () => document.querySelector('${control('cara')} .simulation-status').innerText;
      const until = async (done) => { for (let i = 0; i < 500 && !done(); i++) await new Promise((r) => setTimeout(r, 10)); };
      const saved = () => sessionStorage.getItem('settletable_checkout_return');
      const seen = {};
      await until(saved);
      settletable.updateMealUI(); // as after a poll
      Object.assign(seen, { locked: button().disabled, leaving: status(), keys: Object.keys(JSON.parse(saved())).join(),
        kept: document.documentElement.outerHTML + JSON.stringify({ ...sessionStorage, ...localStorage })
          + JSON.stringify(settletable.state, (k, v) => (v instanceof Map || v instanceof Set ? [...v] : v)) });
      window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
      seen.reading = status();
      await until(() => { seen.offeredEarly ||= status() === seen.reading && Boolean(button()); return status() !== seen.reading; });
      Object.assign(seen, { after: status(), unlocked: button()?.disabled === false });
      sessionStorage.setItem('e2e_seen', JSON.stringify(seen));
      await __get('/api/meals/${MEAL}/participants/cara/payment-simulation'); // tells KaiPay's side that this is done
    })(); true`);
    const reads = async (count) => {
      for (let i = 0; kaipay.calls.filter((c) => c === 'GET payments').length < count; i++) {
        assert(i < 200, `KaiPay is asked for the status (${count})`);
        await new Promise((r) => setTimeout(r, 50));
      }
    };
    const readsBefore = kaipay.calls.filter((c) => c === 'GET payments').length;
    const slowPage = gate();
    const slowStatus = gate();
    kaipay.gate = { page: slowPage.promise, status: slowStatus.promise };
    await cara.click(pay('cara'));
    await reads(readsBefore + 1);
    await new Promise((r) => setTimeout(r, 200));
    slowStatus.open();
    await reads(readsBefore + 2);
    kaipay.gate = { page: null, status: null };
    slowPage.open();
    await atKaiPay(cara);
    await cara.click('#back');
    await inMeal(cara);
    const seen = JSON.parse(await cara.ev("sessionStorage.getItem('e2e_seen')"));
    assert(seen.locked && seen.leaving === 'Opening KaiPay…', 'locked while leaving');
    assert(seen.keys === 'mealId,reference', 'only the meal and the reference are remembered');
    assert(seen.kept.includes(MEAL) && !seen.kept.includes(kaipay.tokens.at(-1)), 'the link is nowhere in the page, storage or state');
    assert(seen.reading === 'Checking simulation…' && !seen.offeredEarly, 'nothing is offered before the status is read');
    assert(seen.after === NOT_YET && seen.unlocked, 'then the button is back');
    await shows(cara, 'cara', NOT_YET);
    await ready(cara, 'cara');
    await cara.click(pay('cara'));
    await cara.wait("/^Wait \\d+ seconds?, then try again\\.$/.test(document.querySelector('.alert-message')?.textContent)");
    await ready(cara, 'cara');
    assert(await cara.ev(`document.activeElement === document.querySelector('${pay('cara')}')`), 'the keyboard is back on the button');

    console.log('[4/9] Dan goes back with the browser, then forward, and is declined...');
    const dan = await join_('dan');
    await ready(dan, 'dan');
    await dan.click(pay('dan'));
    await atKaiPay(dan);
    await dan.ev('history.back(); true');
    await inMeal(dan);
    await shows(dan, 'dan', NOT_YET);
    await ready(dan, 'dan');
    await dan.ev('history.forward(); true');
    await atKaiPay(dan);
    kaipay.decision = 'DECLINED';
    await dan.click('#pay');
    await atKaiPay(dan, 'DECLINED');
    kaipay.decision = 'AUTHORIZED';
    await dan.click('#back');
    await inMeal(dan);
    await shows(dan, 'dan', 'Simulated authorization declined');
    assert(!await dan.ev(`document.querySelector('${pay('dan')}')`), 'a final result is not offered again');

    console.log('[5/9] The organizer sees everybody and pays for Eve; a forged return changes nothing...');
    await open(alice);
    for (const id of ['alice', 'cara', 'eve', 'fay']) await ready(alice, id);
    await shows(alice, 'bob', 'Simulated authorization approved');
    await shows(alice, 'dan', 'Simulated authorization declined');
    await alice.click(pay('eve'));
    await atKaiPay(alice);
    const startPage = async (p, query) => {
      const calls = kaipay.calls.length;
      await p.page.navigate(`${O}/${query}`);
      await p.wait(`location.origin === '${O}' && document.getElementById('create-meal-form')`);
      assert(await p.ev('location.search + location.hash') === '', `the address is cleaned: ${await p.ev('location.href')}`);
      assert(!await p.ev("document.querySelector('.alert-message') || document.querySelector('.allocation-simulation')"), 'no message and no result');
      assert(kaipay.calls.length === calls, 'KaiPay is not asked');
    };
    const bobReference = [...kaipay.payments.keys()][0];
    for (const reference of [randomUUID(), bobReference, '', '%3Cscript%3E']) {
      const entry = await (async () => { await startPage(alice, `?reference=${reference}`); return stored(alice); })();
      assert(entry !== null, 'a forged return does not use up the real one');
    }
    const eveReference = JSON.parse(await stored(alice)).reference;
    await alice.page.navigate(`${O}/?reference=${eveReference}`); // the real one, without having paid
    await inMeal(alice);
    await shows(alice, 'eve', NOT_YET);
    await alice.page.navigate(`${kaipay.page}/pay#${kaipay.tokens.at(-1)}`);
    await atKaiPay(alice);
    await alice.click('#pay');
    await atKaiPay(alice, 'AUTHORIZED');
    await open(alice);
    await shows(alice, 'eve', 'Simulated authorization approved');

    console.log('[6/9] A stranger with a real reference gets the start page and no access...');
    const stranger = await person();
    await startPage(stranger, `?reference=${bobReference}`);
    await stranger.ev(`sessionStorage.setItem('settletable_checkout_return', JSON.stringify({ mealId: '${MEAL}', reference: '${bobReference}' })); true`);
    await stranger.page.navigate(`${O}/?reference=${bobReference}`);
    await stranger.wait(`location.hash === '#/meal/${MEAL}' && !document.querySelector('.loading-state')`);
    assert(!await stranger.ev("document.querySelector('.allocation-simulation')"), 'the return gives no access');
    await stranger.ev(`sessionStorage.setItem('settletable_checkout_return', JSON.stringify({ mealId: '../../evil', reference: 'x' })); true`);
    await startPage(stranger, '?reference=x');
    await stranger.ev("sessionStorage.setItem('settletable_checkout_return', '{'); true");
    await startPage(stranger, '?reference=x');

    console.log('[7/9] KaiPay is switched off, or does not answer...');
    await open(alice);
    await ready(alice, 'alice');
    kaipay.refuse = 404;
    await alice.click(pay('alice'));
    await alerts(alice, "KaiPay's payment page isn't available now.");
    await ready(alice, 'fay');
    kaipay.refuse = 500;
    await alice.click(pay('fay'));
    await alerts(alice, "KaiPay didn't answer. Try again.");
    await shows(alice, 'fay', NOT_YET);
    await ready(alice, 'fay');
    kaipay.refuse = 0;

    console.log('[8/9] Gil opens the meal in the background, and later stops the browser on its way...');
    const gil = await join_('gil');
    await gil.page.send('Page.addScriptToEvaluateOnNewDocument', { source: `window.__shown = 'hidden';
      Object.defineProperty(document, 'visibilityState', { get: () => window.__shown });
      const later = window.setTimeout; window.setTimeout = (f, ms, ...rest) => later(f, ms === 20000 ? 500 : ms, ...rest);` });
    await open(gil);
    await shows(gil, 'gil', 'Simulation status not loaded');
    assert(!await gil.ev(`document.querySelector('${pay('gil')}')`), 'nothing is offered before the status is read');
    await gil.ev("window.__shown = 'visible'; document.dispatchEvent(new Event('visibilitychange')); true");
    await shows(gil, 'gil', NOT_YET);
    await ready(gil, 'gil');
    const stopped = gate();
    kaipay.gate = { page: stopped.promise, status: null };
    await gil.ev(`(async () => { while (!sessionStorage.getItem('settletable_checkout_return')) await new Promise((r) => setTimeout(r, 10));
      window.stop(); })(); true`);
    await gil.click(pay('gil'));
    await gil.wait("sessionStorage.getItem('settletable_checkout_return')");
    await shows(gil, 'gil', NOT_YET);
    await ready(gil, 'gil'); // the 20 seconds are shortened above
    assert(await gil.ev('location.origin') === O, 'the page was never left');
    kaipay.gate = { page: null, status: null };
    stopped.open();

    console.log('[9/9] The bill never changed, and no link is left anywhere...');
    assert(await bill() === before, 'funding, settlement, shares and revision are unchanged');
    const kept = [server.output, ...persons.map((p) => p.page.console.join()),
      ...(await fs.promises.readdir(dir)).filter((name) => name.startsWith('checkout.sqlite')).map((name) => fs.readFileSync(join(dir, name), 'latin1'))].join('\n');
    assert(kaipay.tokens.length === 5 && kept.includes(bobReference), `the check looks in the right place (${kaipay.tokens.length} links)`);
    for (const link of kaipay.tokens) assert(!kept.includes(link), 'a link is in the database, a log or a console');

    console.log('PASS: Pay with KaiPay E2E');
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
    await kaipay?.stop();
    await rm(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
