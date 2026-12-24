/**
 * Headless Chrome E2E for offline support (.scratch/offline-support/SPEC.md).
 *
 * The browser talks to a small proxy that can fail the way a real connection does: cut off, host
 * down behind Cloudflare (530), or never answering. Covers opening every kind of page without
 * signal, the saved bill and what it must not hold, recovery, a deploy, expiry, leaving, an ended
 * session, signing out, that only public files are stored, and that a transfer screenshot never is.
 */
import { spawn } from 'node:child_process';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import http from 'node:http';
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
    let timer;
    return new Promise((resolve, reject) => {
      timer = setTimeout(() => {
        this.callbacks.delete(id);
        reject(new Error(`No answer from Chrome in 60 s: ${method} ${params.expression?.slice(0, 200) ?? ''}`));
      }, 60000);
      this.callbacks.set(id, { resolve, reject });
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

async function startServer(dir, name, accounts, root = REPO_ROOT) {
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
  const proc = spawn(resolvePythonPath(), ['-u', join(root, 'tools', 'run_demo.py'), '--host', '127.0.0.1',
    '--port', String(port), '--db', join(dir, `${name}.sqlite`), '--mock-ocr', '--mock-notion'], { cwd: root, env });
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

const MEAL = 'offline-e2e-1a2b3c';
const KEY = 'settletable_saved_bill';
const SECRET = '0123456789012';
const PASSWORD = 'correct horse battery 9';
const OFFLINE = "document.getElementById('offline-title')";

// The worker itself, with a browser storage that fails. Damaging Chrome's own files is not repeatable.
async function checkWorkerWithBrokenStorage() {
  const source = await fs.promises.readFile(join(REPO_ROOT, 'settletable', 'static', 'sw.js'), 'utf8');
  for (const refusesSignal of [false, true]) {
    const handlers = {};
    const broken = async () => { throw new Error('damaged'); };
    const storage = refusesSignal ? { open: async () => ({ match: async () => 'stored shell' }) } : { open: broken, keys: broken };
    vm.runInNewContext(source, {
      self: { addEventListener: (type, fn) => { handlers[type] = fn; }, location: { origin: 'https://site.test' } },
      caches: storage, URL, AbortController, setTimeout, clearTimeout,
      Request: class { constructor() { throw new TypeError('not supported'); } },
      fetch: async () => ({ status: 200, from: 'network' }),
    });
    let answer;
    handlers.fetch({ request: { method: 'GET', mode: 'navigate', url: 'https://site.test/' }, respondWith: (p) => { answer = p; } });
    assert((await answer).from === 'network', 'a healthy site must load whatever the browser storage does');
  }
}

// Passes requests on to the app, or fails them. `log` holds what reached it, as "METHOD path".
async function startProxy(target) {
  const proxy = { mode: 'ok', log: [], api: null, hung: [], tamper: null, cutFor: null, cuts: 0 };
  const server = http.createServer(async (req, res) => {
    const mode = proxy.cutFor && req.headers['x-test-phone'] === proxy.cutFor ? 'cut'
      : (proxy.api && req.url.startsWith('/api/')) ? proxy.api : proxy.mode;
    proxy.log.push(`${req.method} ${req.url}`);
    if (mode === 'cut') { proxy.cuts += 1; req.socket.destroy(); return; }
    if (mode === 'hang') { proxy.hung.push(req); return; }
    if (mode === 'down') { res.writeHead(530, { 'Content-Type': 'text/html' }); res.end('<h1>Error 1033</h1>'); return; }
    if (mode === 'half') { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end('{"ok":tr'); return; }
    if (mode === 'busy') { res.writeHead(503, { 'Content-Type': 'application/json' }); res.end('{"ok":false,"error":"busy"}'); return; }
    if (mode === 'slow') await new Promise((r) => setTimeout(r, 6000));
    const to = new URL(target);
    const headers = { ...req.headers, host: to.host };
    if (headers.origin) headers.origin = target;
    if (headers.referer) headers.referer = `${target}/`;
    const onward = http.request({ host: to.hostname, port: to.port, method: req.method, path: req.url, headers }, (back) => {
      // What the worker's install would see if a deploy landed in the middle of it.
      if (proxy.tamper === 'shell' && req.url === '/' && !req.headers.cookie /* only the install leaves cookies out */) {
        res.writeHead(200, { 'Content-Type': 'text/html' });
        back.resume();
        res.end('<link href="/static/style.css?v=0000000000000000">');
        return;
      }
      if (proxy.tamper === 'asset' && req.url.startsWith('/static/style.css')) back.headers['cache-control'] = 'no-store';
      res.writeHead(back.statusCode, back.headers);
      back.pipe(res);
    });
    onward.on('error', () => req.socket.destroy());
    if (req.method === 'GET') onward.end(); // after a delay, piping an empty body would never end
    else req.pipe(onward);
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  proxy.origin = `http://127.0.0.1:${server.address().port}`;
  proxy.close = () => { server.closeAllConnections(); server.close(); };
  proxy.set = (mode) => { proxy.mode = mode; server.closeIdleConnections(); };
  return proxy;
}

async function main() {
  console.log('--- Offline support E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-offline-e2e-'));
  const chromes = [];
  let server;
  let proxy;
  try {
    const root = join(dir, 'app');
    for (const part of ['settletable', 'tools']) {
      await fs.promises.cp(join(REPO_ROOT, part), join(root, part), { recursive: true, filter: (f) => !f.includes('__pycache__') });
    }
    server = await startServer(dir, 'offline', true, root);
    proxy = await startProxy(server.origin);
    const O = proxy.origin;
    const chromeBin = resolveChromePath();
    for (const name of ['alice', 'bob']) chromes.push(await startChrome(chromeBin, 0, join(dir, `profile-${name}`)));
    const [alice, bob] = chromes.map((c) => ({ page: c.page, ...browserHelpers(c.page) }));
    for (const b of [alice, bob]) {
      await b.page.send('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true });
    }
    const inMeal = "document.getElementById('peer-settlement-card')";
    const home = "document.getElementById('create-meal-form')";
    const saved = (b) => b.ev(`localStorage.getItem('${KEY}')`);
    const meal = `${O}/#/meal/${MEAL}`;

    await checkWorkerWithBrokenStorage();
    console.log('[1/11] A finalized meal where Bob owes Alice, with payment details...');
    await alice.load(`${O}/`, home);
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: '<b>Bob</b>', organizer: false },
      { id: 'cara', name: 'Cara', organizer: false }] })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const apply = async (body) => {
      const r = await alice.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        const fill = { revision: s.revision, fin: s.financial_revision, digest: s.receipt_digest,
          item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
        return __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), ...(${body})(fill) }); })()`);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt: {
      items: [{ id: 'i1', label: 'Pasta', quantity: [1, 1], line_sen: 3000 }, { id: 'i2', label: 'Pizza <img src=x>', quantity: [2, 1], line_sen: 2000 },
        { id: 'i3', label: 'Soup', quantity: [1, 1], line_sen: 1000 }], adjustments: [], subtotal_sen: 6000, total_sen: 6000, included_tax_sen: 0 } })`);
    for (const [who, item, qty] of [['alice', 'i1', 1], ['bob', 'i2', 2], ['cara', 'i3', 1]]) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${item}', quantity: ${qty},
        expected_item_revision: f.item['${item}'], expected_financial_revision: f.fin })`);
    }
    const invite = async (who) => (await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: '${who}', invite_ttl: 3600 })`)).body.token;
    const bobToken = await invite('bob');
    const caraToken = await invite('cara');
    await bob.load(`${O}/`, home);
    const join1 = await bob.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(bobToken)} })`);
    assert(join1.status === 200, 'Bob joins');
    await bob.load(meal, "document.getElementById('allocation-section')");
    const draft = JSON.parse(await saved(bob));
    assert(draft.finalized === false && draft.share_sen === null && draft.items.length === 1, `draft bill ${JSON.stringify(draft)}`);
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_revision: f.revision, expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_revision: f.revision, expected_financial_revision: f.fin })");
    await apply("(f) => ({ kind: 'RecordContribution', expected_revision: f.revision, participant_id: 'alice', amount_sen: 6000, payment_method: 'card' })");
    await alice.load(meal, inMeal);
    await alice.click('#pay-edit-btn');
    await alice.ev(`__setValue('pay-account-input', '${SECRET}'); __setValue('pay-label-input', 'Secret Bank'); document.getElementById('pay-form').requestSubmit(); true`);
    await bob.wait(`document.querySelector('.pay-to-account')?.textContent.includes('${SECRET}')`);

    console.log('[2/11] What is kept on the device...');
    const bill = JSON.parse(await saved(bob));
    assert(Object.keys(bill).sort().join() === 'account,finalized,items,meal_id,name,saved_at,settled,share_sen,transfers,v', `saved fields ${Object.keys(bill)}`);
    assert(bill.share_sen === 2000 && JSON.stringify(bill.transfers) === '[{"pay":true,"name":"Alice","sen":2000}]', `saved bill ${JSON.stringify(bill)}`);
    assert(JSON.stringify(bill.items) === '[{"label":"Pizza <img src=x>","portion":"2","of":"2","line_sen":2000}]', `saved items ${JSON.stringify(bill.items)}`);
    for (const hidden of [SECRET, 'Secret Bank', 'Soup', 'Pasta', 'Cara', bobToken]) {
      assert(!(await saved(bob)).includes(hidden), `${hidden} must not be saved`);
    }
    await bob.wait("navigator.serviceWorker.getRegistration().then((r) => Boolean(r?.active))");
    const storedUrls = () => bob.ev("(async () => { const out = []; for (const n of await caches.keys()) for (const r of await (await caches.open(n)).keys()) { const u = new URL(r.url); out.push(u.pathname + u.search); } return out.sort(); })()");
    const onlyPublic = (urls) => urls.length === 4 && urls[0] === '/'
      && ['app.js', 'logo.png', 'style.css'].every((n, i) => new RegExp(`^/static/${n.replace('.', '\\.')}\\?v=[0-9a-f]{16}$`).test(urls[i + 1]));
    assert(onlyPublic(await storedUrls()), `stored files ${await storedUrls()}`);

    console.log('[3/11] Reload without signal, with the host down, and with a connection that never answers...');
    for (const mode of ['cut', 'down', 'hang']) {
      proxy.set(mode);
      const began = Date.now();
      await bob.load(meal, OFFLINE);
      await bob.wait("document.querySelector('#saved-bill')");
      const shown = await bob.text('#saved-bill');
      for (const part of ['offline-e2e-1a2b3c', '<b>Bob</b>', 'Your share RM 20.00', 'You pay RM 20.00 to Alice', 'Pizza <img src=x>', '2 of 2, item RM 20.00', 'not kept offline']) {
        assert(shown.includes(part), `${mode}: "${part}" missing from ${shown}`);
      }
      assert(await bob.ev("document.querySelectorAll('#saved-bill img, #saved-bill b').length") === 0, 'text must not become HTML');
      assert(await bob.ev('document.activeElement.id') === 'offline-title', 'the heading takes focus');
      assert(await bob.ev('!state.pollTimer && state.snapshot === null'), 'nothing polls the meal while offline');
      console.log(`   ${mode}: shown after ${Date.now() - began} ms`);
    }
    await screenshot(bob.page, 'offline-375');
    for (const width of [320, 375]) {
      await bob.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
      assert(await bob.ev('document.documentElement.scrollWidth <= window.innerWidth'), `no sideways scrolling at ${width}px`);
    }

    console.log('[4/11] Try again, links while offline, and opening by itself once the signal is back...');
    proxy.set('cut');
    await bob.click('#offline-retry-btn');
    await bob.wait("document.getElementById('offline-status').textContent === 'Still no connection.'");
    await bob.click('.brand-link');
    await bob.wait("location.hash === '#/'");
    assert(await bob.ev(`Boolean(${OFFLINE})`), 'Home stays on the offline screen before the app has started');
    await bob.ev(`location.hash = '#/meal/${MEAL}'; true`);
    proxy.set('ok');
    await bob.wait(inMeal, 12000);
    assert(await bob.ev(`!${OFFLINE} && Boolean(state.pollTimer) && offlineTimer === null`), 'the meal is live again and retrying stops');
    assert(await bob.ev('accountsEnabled()'), 'settings are read again after starting offline');
    // The browser reports a connection: no need to wait for the timer.
    proxy.set('cut');
    await bob.load(meal, OFFLINE);
    await bob.ev('clearInterval(offlineTimer); true');
    proxy.set('ok');
    await bob.ev("window.dispatchEvent(new Event('online')); true");
    await bob.wait(inMeal, 3000);
    // Out of sight it stays quiet.
    proxy.set('cut');
    await bob.load(meal, OFFLINE);
    await bob.ev("Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' }); true");
    await new Promise((r) => setTimeout(r, 500));
    const configReads = () => proxy.log.filter((l) => l === 'GET /api/public-config').length;
    const quiet = configReads();
    await new Promise((r) => setTimeout(r, 6000));
    assert(configReads() === quiet, 'no retries while the page is hidden');
    // A retry that hung before the person left and came back must not hold up the next ones.
    proxy.set('hang');
    await bob.load(meal, OFFLINE);
    await bob.click('#offline-retry-btn');
    assert(await bob.text('#offline-status') === 'Trying…', 'a tap is answered at once');
    await new Promise((r) => setTimeout(r, 1000));
    proxy.set('cut');
    await bob.load(meal, OFFLINE);
    proxy.set('ok');
    await bob.wait(inMeal, 12000);
    // A tap starts a fresh try instead of waiting out a hung one.
    proxy.set('hang');
    await bob.load(meal, OFFLINE);
    await new Promise((r) => setTimeout(r, 8500)); // a try with a 10 second wait is running
    proxy.set('ok');
    await bob.click('#offline-retry-btn');
    await bob.wait(inMeal, 5000);
    // An app that answers "busy" is not offline: the screen gives way to its error (rule F7).
    proxy.set('cut');
    await bob.load(meal, OFFLINE);
    proxy.set('ok');
    proxy.api = 'busy';
    await bob.wait("document.querySelector('#app .card-title')?.textContent === 'Error Loading Meal'", 12000);
    assert(await bob.ev(`!${OFFLINE} && offlineTimer === null`), 'no offline screen and no retrying');
    proxy.api = null;
    // Slow but working: every answer takes 6 seconds, longer than the first wait.
    proxy.api = 'slow';
    await bob.load(meal, OFFLINE);
    await bob.wait(inMeal, 45000);
    proxy.api = null;

    console.log('[5/11] Losing signal inside the app, and answers that are not "offline"...');
    await bob.ev("location.hash = '#/'; true");
    await bob.wait(home);
    proxy.set('cut');
    await bob.ev(`location.hash = '#/meal/${MEAL}'; true`);
    await bob.wait(`${OFFLINE} && document.getElementById('saved-bill')`);
    await bob.click('.brand-link');
    await bob.wait(`${home} && !${OFFLINE} && offlineTimer === null`);
    proxy.set('ok');
    proxy.api = 'half';
    await bob.ev(`location.hash = '#/meal/${MEAL}'; true`);
    await bob.wait(OFFLINE);
    proxy.api = null;
    await bob.wait(inMeal, 12000);
    await bob.ev("location.hash = '#/'; true");
    await bob.wait(home);
    proxy.api = 'busy';
    await bob.ev(`location.hash = '#/meal/${MEAL}'; true`);
    await bob.wait("document.querySelector('#app .card-title')?.textContent === 'Error Loading Meal'");
    assert(await saved(bob) !== null, 'a busy server does not delete the saved bill');
    proxy.api = null;

    console.log('[6/11] An invite link opened without signal works later, and its token is not stored...');
    proxy.set('cut');
    await bob.load(`${O}/invite/${caraToken}`, OFFLINE);
    proxy.set('ok');
    await bob.wait("!document.getElementById('offline-title') && document.querySelector('#app').textContent.includes('Cara')", 12000);
    assert(onlyPublic(await storedUrls()), `stored files after an invite ${await storedUrls()}`);

    console.log('[7/11] Other pages are left alone, and online pages come from the network...');
    proxy.set('cut');
    await bob.page.navigate(`${O}/privacy`);
    await bob.wait("location.href.startsWith('chrome-error:') || !document.querySelector('#app')");
    assert(await bob.ev("!document.getElementById('offline-title')"), '/privacy is not replaced by the app');
    proxy.set('ok');
    proxy.log.length = 0;
    await bob.load(meal, inMeal); // also proves that the hung load in step 3 no longer holds this one up
    assert(proxy.log.includes('GET /'), `an online load asks the server for the page: ${proxy.log}`);

    console.log('[8/11] A transfer screenshot is never kept, and is gone once deleted or the seat changes hands...');
    const SHOTS = `/api/meals/${MEAL}/transfer-screenshots`;
    const attach = async () => {
      const sent = await bob.ev(`(async () => {
        const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
        const r = await __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), kind: 'ReportTransfer',
          expected_revision: s.revision, sender_id: 'bob', receiver_id: 'alice', amount_sen: 100, note: null });
        const id = (await __get('/api/meals/${MEAL}/snapshot')).body.pending_transfers.find((t) => t.status === 'pending').report_id;
        const c = document.createElement('canvas'); c.width = 60; c.height = 120; c.getContext('2d').fillRect(5, 5, 20, 20);
        const data = c.toDataURL('image/png').split(',')[1];
        return { report: r.status, id, data, shot: (await __post('${SHOTS}/' + id, { content_type: 'image/png', data })).status }; })()`);
      assert(sent.report === 200 && sent.shot === 200, `report with a screenshot ${JSON.stringify(sent)}`);
      for (const b of [bob, alice]) {
        await b.wait(`document.querySelector('.shot-view-btn[data-report="${sent.id}"]')`);
        await b.click(`.shot-view-btn[data-report="${sent.id}"]`);
        await b.wait("document.querySelector('#shot-dialog .shot-full')?.naturalWidth === 60");
      }
      // The exact address the page used, version and all.
      sent.url = await bob.ev("(() => { const u = new URL(document.querySelector('#shot-dialog .shot-full').src); return u.pathname + u.search; })()");
      return sent;
    };
    // Every place a page can keep something, and the browser's own cache of what it has downloaded.
    const inHttpCache = (b, url) => b.ev(`fetch('${url}', { cache: 'only-if-cached', mode: 'same-origin' }).then((r) => r.ok, () => false)`);
    const nothingKept = async (b, { id, data, url }, when) => {
      const kept = await b.ev(`(async () => JSON.stringify([{ ...localStorage }, { ...sessionStorage },
        (await indexedDB.databases()).map((d) => d.name)]))()`);
      for (const part of [id, data.slice(0, 60), 'screenshot', 'data:image']) assert(!kept.includes(part), `${when}: "${part}" is kept in ${kept}`);
      assert(onlyPublic(await b.ev("(async () => { const out = []; for (const n of await caches.keys()) for (const r of await (await caches.open(n)).keys()) { const u = new URL(r.url); out.push(u.pathname + u.search); } return out.sort(); })()")), `${when}: only public files are stored`);
      assert(url.startsWith(`${SHOTS}/${id}?v=`), `checks the right image: ${url}`);
      assert(await inHttpCache(b, url) === false, `${when}: the browser has no copy of the image`);
    };
    const offlineWithoutIt = async (b, sent, when) => {
      await b.load(meal, `${OFFLINE} && document.getElementById('saved-bill')`);
      assert(await b.ev("!document.querySelector('#shot-dialog, .shot-panel, .shot-preview, .shot-full') && !/screenshot/i.test(document.getElementById('app').innerText)"), `${when}: the offline screen does not show or mention it`);
      await nothingKept(b, sent, when);
    };

    // The sender and the person paid have both just looked at it.
    const first = await attach();
    const icon = await bob.ev("fetch('/manifest.webmanifest').then((r) => r.json()).then((m) => m.icons.map((i) => i.src).find((s) => s.includes('icon-512')))");
    for (const b of [bob, alice]) {
      assert(await b.ev(`fetch('${first.url}').then((r) => r.status)`) === 200, 'the address works online');
      // A public file the worker leaves to the browser does get cached, so the check can tell.
      await b.ev(`fetch('${icon}').then((r) => r.blob()).then(() => true)`);
      assert(await inHttpCache(b, icon) === true, 'the cache check finds a file that is cached');
      await nothingKept(b, first, 'online');
    }
    for (const mode of ['cut', 'down']) {
      proxy.set(mode);
      for (const b of [bob, alice]) await offlineWithoutIt(b, first, mode);
    }
    // Answered while Bob's phone has no signal: he is the only one cut off.
    proxy.set('ok');
    await alice.wait(inMeal, 12000);
    await bob.wait(inMeal, 12000);
    await bob.click(`.shot-view-btn[data-report="${first.id}"]`);
    await bob.wait("document.querySelector('#shot-dialog[open]')");
    proxy.cutFor = 'settle-offline-bob';
    await bob.page.send('Network.enable');
    await bob.page.send('Network.setExtraHTTPHeaders', { headers: { 'X-Test-Phone': 'settle-offline-bob' } });
    const decline = (id) => apply(`(f) => ({ kind: 'DeclineTransfer', expected_revision: f.revision, report_id: '${id}', reason: null })`);
    await decline(first.id);
    await alice.wait(`!document.querySelector('.shot-view-btn[data-report="${first.id}"]')`);
    const cutsBefore = proxy.cuts;
    for (let i = 0; i < 100 && proxy.cuts === cutsBefore; i++) await new Promise((r) => setTimeout(r, 100));
    assert(proxy.cuts > cutsBefore && await bob.ev("Boolean(document.querySelector('#shot-dialog[open]'))"), 'Bob is cut off and cannot know yet');
    proxy.cutFor = null;
    await bob.wait("!document.getElementById('shot-dialog') && !document.querySelector('.shot-panel')");
    assert(await bob.ev(`fetch('${first.url}').then((r) => r.status)`) === 404, 'deleted with the answer');
    proxy.set('cut');
    await offlineWithoutIt(bob, first, 'after it was deleted');
    proxy.set('ok');
    await bob.wait(inMeal, 12000);

    // Someone new takes Bob's seat while his phone has no signal.
    const second = await attach();
    proxy.cutFor = 'settle-offline-bob';
    const redeem = async (token) => fetch(`${server.origin}/api/meals/${MEAL}/invitations/redeem`, { method: 'POST',
      headers: { Origin: server.origin, 'X-SettleTable-Action': '1', 'Content-Type': 'application/json' },
      body: JSON.stringify({ invitation_token: token }) });
    assert((await redeem(await invite('bob'))).status === 200, "someone new takes Bob's seat");
    await alice.wait("!document.getElementById('shot-dialog') && !document.querySelector('.shot-view-btn')");
    await offlineWithoutIt(bob, second, "offline, after Bob's seat changed hands");
    proxy.cutFor = null;
    await bob.wait("document.getElementById('clear-invalid-session-btn')", 12000);
    assert(await saved(bob) === null, "the old holder's saved bill goes too");
    await nothingKept(bob, second, "back online, after Bob's seat changed hands");
    // Give Bob his seat back for the steps below.
    const again = await bob.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(await invite('bob'))} })`);
    assert(again.status === 200, 'Bob is back');
    await bob.load(meal, inMeal);
    assert(await bob.ev(`state.snapshot.transfer_screenshots.length`) === 0, 'and a new holder of the seat sees none');
    await decline(second.id);
    await bob.wait("!state.snapshot.pending_transfers.some((t) => t.status === 'pending')");

    console.log('[9/11] A deploy reaches the browser, online and then offline...');
    // The browser's own update check hung in step 3 too. A page cannot cancel that one, and the next
    // check waits for it, until the phone drops the dead connection. The rest stay hung.
    const checks = proxy.hung.filter((req) => req.url === '/sw.js');
    console.log(`   ended ${checks.length} hung update check(s); ${proxy.hung.length - checks.length} other request(s) had hung`);
    for (const req of checks) req.socket.destroy();
    const css = join(root, 'settletable', 'static', 'style.css');
    await bob.page.send('Page.addScriptToEvaluateOnNewDocument', { source: `{ const real = ServiceWorkerRegistration.prototype.update;
      ServiceWorkerRegistration.prototype.update = function () { window.__updates = (window.__updates || 0) + 1; return real.call(this); }; }` });
    await fs.promises.appendFile(css, '\n:root { --deploy-marker: two; }\n');
    const marker = "getComputedStyle(document.documentElement).getPropertyValue('--deploy-marker').trim() === 'two'";
    const before = await storedUrls();
    for (const part of ['shell', 'asset']) {
      proxy.tamper = part;
      await bob.load(meal, inMeal);
      await bob.ev("navigator.serviceWorker.getRegistration().then((r) => r.update()).catch(() => {})");
      await new Promise((r) => setTimeout(r, 1500));
      assert((await storedUrls()).join() === before.join(), `a mixed ${part} must not replace the stored set`);
    }
    proxy.tamper = null;
    await bob.load(meal, inMeal);
    assert(await bob.ev('window.__updates') >= 1, 'the app asks for a new version itself');
    assert(await bob.ev(marker), 'the new file is used on the very next load');
    await bob.wait(`caches.keys().then(async (names) => names.length === 1 && !(await (await caches.open(names[0])).keys()).some((r) => r.url.endsWith(${JSON.stringify(before.find((u) => u.includes('style')))})))`);
    assert(onlyPublic(await storedUrls()), 'the old set is gone');
    proxy.set('cut');
    await bob.load(meal, OFFLINE);
    assert(await bob.ev(marker), 'offline uses the new files');
    proxy.set('ok');
    await bob.wait(inMeal, 12000);

    console.log('[10/11] The saved bill expires, and goes when the person leaves or their session ends...');
    const original = await saved(bob);
    for (const [why, change] of [['a day old', 'b.saved_at -= 24 * 3600 * 1000'], ['from the future', 'b.saved_at += 3600 * 1000'], ['another format', 'b.v = 2']]) {
      proxy.set('cut');
      await bob.load('about:blank', 'true');
      await bob.page.navigate(`${O}/#/`);
      await bob.wait(OFFLINE);
      await bob.ev(`{ const b = ${original}; b.saved_at = Date.now(); ${change}; localStorage.setItem('${KEY}', JSON.stringify(b)); true }`);
      await bob.load(`${O}/#/`, OFFLINE);
      assert(await bob.ev("!document.getElementById('saved-bill')") && await saved(bob) === null, `a bill ${why} is deleted, not shown`);
    }
    await bob.ev(`localStorage.setItem('${KEY}', '{broken'); true`);
    await bob.load(`${O}/#/`, OFFLINE);
    assert(await saved(bob) === null, 'an unreadable bill is deleted');
    proxy.set('ok');
    await bob.load(meal, inMeal);
    assert(await saved(bob) !== null, 'saved again');
    await bob.ev(`renderCredentialConflict('${MEAL}'); true`);
    assert(await saved(bob) === null, 'having to choose a seat deletes it');
    await bob.load(meal, inMeal);
    // An answer that lands while leaving must not bring it back.
    await bob.ev(`{ const real = window.fetch; window.fetch = async (u, o) => {
      if (u === '/api/session/clear') { window.fetch = real; await __settled(); window.__savedWhileLeaving = localStorage.getItem('${KEY}') !== null; }
      return real(u, o); }; true }`);
    await bob.click('#header-leave-btn');
    await bob.wait(home);
    await new Promise((r) => setTimeout(r, 500));
    assert(await bob.ev('window.__savedWhileLeaving') && await saved(bob) === null, 'Leave Room deletes it');
    // Alice's seat is taken over by another browser, which ends this session.
    assert(await saved(alice) !== null, 'Alice has one');
    const claim = await alice.ev(`__post('/api/meals/${MEAL}/organizer-claims', { claim_ttl: 600 })`);
    const moved = await bob.ev(`__post('/api/meals/${MEAL}/organizer-claims/claim', { claim_token: ${JSON.stringify(claim.body.token)} })`);
    assert(moved.status === 200, `recovery ${JSON.stringify(moved)}`);
    await alice.wait(`localStorage.getItem('${KEY}') === null`);
    await bob.load(meal, inMeal);
    await alice.ev(`localStorage.setItem('${KEY}', JSON.stringify({ ...${original}, meal_id: 'another-meal', saved_at: Date.now() })); true`);
    await alice.load(meal, "document.getElementById('clear-invalid-session-btn')");
    assert(await saved(alice) !== null, 'an ended session says nothing about another meal');
    await alice.ev(`localStorage.setItem('${KEY}', JSON.stringify({ ...${original}, saved_at: Date.now() })); true`);
    await alice.load(meal, "document.getElementById('clear-invalid-session-btn')");
    assert(await saved(alice) === null, 'opening a meal whose session ended deletes its bill');

    console.log('[11/11] Signing out, here or from another device...');
    const reg = await bob.ev(`__post('/api/auth/register', { email: 'bob@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Bob' }).then((r) => r.status)`);
    assert(reg === 201 || reg === 200, `register ${reg}`);
    await bob.load(`${O}/#/account`, "state.account?.signed_in");
    await bob.ev(`localStorage.setItem('${KEY}', JSON.stringify({ ...${original}, saved_at: Date.now() })); true`);
    await bob.ev("setSignedOut(); true");
    assert(await saved(bob) === null, 'signing out deletes it');
    await bob.ev(`localStorage.setItem('${KEY}', JSON.stringify({ ...${original}, account: true, saved_at: Date.now() })); true`);
    await bob.load(`${O}/#/`, home);
    assert(await saved(bob) !== null, 'kept while the account is signed in');
    proxy.api = 'down';
    await bob.load(`${O}/#/`, OFFLINE);
    assert(await saved(bob) !== null, 'not being able to ask is not being signed out');
    proxy.api = null;
    await bob.wait(home, 12000);
    await bob.ev("__post('/api/auth/logout', {})");
    await bob.load(`${O}/#/`, home);
    assert(await saved(bob) === null, 'a bill from an account goes once the account is found signed out');

    console.log('✅ Offline support E2E passed');
  } finally {
    for (const c of chromes) { c.page.close(); c.proc.kill(); }
    proxy?.close();
    server?.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error('❌ Offline support E2E failed:', error);
  process.exit(1);
});
