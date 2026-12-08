/**
 * Multi-context headless Chrome E2E for accounts, My Meals and signed-in devices
 * (roadmap §13.3; SPEC .scratch/account-phase4 §6).
 *
 * Three Chrome profiles: Alice, Bob's laptop and Bob's phone, so cookies never mix.
 * One local demo server with accounts on, on a free loopback port.
 */
import { spawn } from 'node:child_process';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:net';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const PASSWORD = 'plum harbor lantern 42';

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

const LIST_STATE = `JSON.stringify([...document.querySelectorAll('.my-meals-section')].map((s) => ({
  section: s.querySelector('.my-meals-section-title').firstChild.textContent.trim(),
  rows: [...s.querySelectorAll('.my-meal-link')].map((a) => ({
    id: a.dataset.mealId,
    title: a.querySelector('.my-meal-title').textContent,
    status: a.querySelector('.my-meal-status').textContent,
    meta: a.querySelector('.my-meal-meta').textContent,
    money: a.querySelector('.my-meal-money')?.textContent.replace(/\\s+/g, ' ').trim() || '',
    balance: a.querySelector('.my-meal-balance')?.textContent || '',
  })),
})))`;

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
  const go = async (hash, ready) => {
    await ev(`location.hash = ${JSON.stringify(hash)}; true`);
    await wait(ready);
  };
  const click = (selector) => ev(`document.querySelector(${JSON.stringify(selector)}).click(); true`);
  const list = async () => JSON.parse(await ev(LIST_STATE));
  return { ev, wait, load, go, click, list };
}

const MEAL_ONE = 'friday-hotpot-a8f2e9b4c1';
const myMealsReady = "document.querySelector('.my-meals-card') && !document.querySelector('.my-meals-loading')";
const UA_WINDOWS = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const UA_ANDROID = 'Mozilla/5.0 (Linux; Android 14; 23113RKC6G) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.6778.135 Mobile Safari/537.36';


const MEAL_TWO = 'bob-brunch-0f1e2d3c4b';
const BEN = 'Ben';

const devicesReady = "document.querySelector('#account-devices .device-list') && !document.getElementById('account-devices').hasAttribute('aria-busy')";

const DEVICES_STATE = `JSON.stringify([...document.querySelectorAll('#account-devices .device-row')].map((li) => ({
  name: li.querySelector('.device-name').firstChild.textContent.trim(),
  current: !!li.querySelector('.device-current'),
  meta: li.querySelector('.device-meta').textContent.replace(/\\s+/g, ' ').trim(),
})))`;

const LAYOUT_PROBE = `(() => {
  const overflow = document.documentElement.scrollWidth - window.innerWidth;
  const small = [...document.querySelectorAll('#app a, #app button, #header-account a')]
    .filter((el) => el.offsetParent !== null
      && el.closest('.my-meals-card, .auth-card, #header-account'))
    .map((el) => { const r = el.getBoundingClientRect(); return [el.id || el.textContent.trim().slice(0, 24), Math.round(r.width), Math.round(r.height)]; })
    .filter(([, w, h]) => w < 44 || h < 44);
  return JSON.stringify({ overflow, small });
})()`;

// Optional evidence: set SETTLETABLE_SCREENSHOT_DIR to save PNGs of the account page.
async function screenshot(page, name) {
  const outDir = process.env.SETTLETABLE_SCREENSHOT_DIR;
  if (!outDir) return;
  const shot = await page.send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true });
  await fs.promises.mkdir(outDir, { recursive: true });
  await fs.promises.writeFile(join(outDir, `${name}.png`), Buffer.from(shot.data, 'base64'));
}

async function main() {
  console.log('--- Account and My Meals multi-context E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-account-e2e-'));
  let server, chromeA, chromeB, chromeC;
  try {
    server = await startServer(dir, 'accounts', true);
    const O = server.origin;
    const chromeBin = resolveChromePath();
    chromeA = await startChrome(chromeBin, 0, join(dir, 'profile-alice'));
    chromeB = await startChrome(chromeBin, 0, join(dir, 'profile-bob-laptop'));
    chromeC = await startChrome(chromeBin, 0, join(dir, 'profile-bob-phone'));
    const desktop = (page) => page.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    await desktop(chromeA.page);
    await desktop(chromeB.page);
    await chromeB.page.send('Emulation.setUserAgentOverride', { userAgent: UA_WINDOWS });
    await chromeC.page.send('Emulation.setUserAgentOverride', { userAgent: UA_ANDROID });
    await chromeC.page.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
    const A = browserHelpers(chromeA.page);
    const B = browserHelpers(chromeB.page);
    const C = browserHelpers(chromeC.page);

    const create = (page, id, title, org, diners) => page.ev(`__post('/api/meals/public-create', { meal_title: ${JSON.stringify(title)},
      organizer_name: ${JSON.stringify(org)}, diners: ${JSON.stringify(diners)}, turnstile_token: null,
      idempotency_key: 'idemp-' + Math.random().toString(36).slice(2), custom_meal_id: ${JSON.stringify(id)} })
      .then((r) => JSON.stringify({ s: r.status, linked: r.body.account_linked }))`);
    const signUp = async (H, name, email) => {
      await H.load(`${O}/#/signup`, "document.getElementById('signup-form')");
      await H.ev(`__setValue('signup-name', ${JSON.stringify(name)}); __setValue('signup-email', ${JSON.stringify(email)});
        __setValue('signup-password', ${JSON.stringify(PASSWORD)}); document.getElementById('signup-submit').click(); true`);
      await H.wait("!document.getElementById('signup-form') && document.querySelector('#header-account .account-chip')");
    };

    // 1. Alice (context A) signs up and creates meal 1 as its organizer.
    console.log('[1] Alice creates meal 1');
    await signUp(A, 'Alice', 'alice@example.com');
    let made = await create(A, MEAL_ONE, 'Friday Hotpot', 'Alice', [BEN, 'Cara']);
    assert(made === JSON.stringify({ s: 201, linked: true }), `create meal 1: ${made}`);
    const benToken = await A.ev(`(async () => {
      const snap = await __get('/api/meals/${MEAL_ONE}/snapshot');
      const ben = snap.body.participants.find((p) => p.name === ${JSON.stringify(BEN)});
      const inv = await __post('/api/meals/${MEAL_ONE}/invitations', { participant_id: ben.id, invite_ttl: 3600 });
      return inv.body.token;
    })()`);
    assert(typeof benToken === 'string' && benToken.length === 43, 'invitation token');
    console.log('    ✓ meal 1 created and saved to Alice');

    // 2. Bob (context B, laptop) signs up, joins meal 1 from the invite and sees it in My meals.
    console.log('[2] Bob joins meal 1 on his laptop');
    await signUp(B, 'Bob', 'bob@example.com');
    await B.load(`${O}/#/invite/${benToken}`, "document.getElementById('redeem-btn')");
    await B.click('#redeem-btn');
    await B.wait("window.settletable?.state?.snapshot?.account_seat === true");
    await B.go('#/my-meals', `${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 1`);
    let rows = (await B.list()).flatMap((s) => s.rows);
    assert(rows[0].id === MEAL_ONE && rows[0].meta.startsWith(`Diner as ${BEN}`), `Bob's My meals: ${JSON.stringify(rows)}`);
    console.log('    ✓ meal 1 listed as Diner');

    // 3. Bob creates meal 2 and switches between the two meals with no session loss.
    console.log('[3] Bob creates meal 2 and switches');
    made = await create(B, MEAL_TWO, 'Bob brunch', 'Bob', ['Dee']);
    assert(made === JSON.stringify({ s: 201, linked: true }), `create meal 2: ${made}`);
    await B.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    const benId = await B.ev(`__get('/api/meals/${MEAL_ONE}/snapshot').then((r) => r.body.current_participant_id)`);
    const openRow = async (H, id, participant) => {
      await H.click(`.my-meal-link[data-meal-id="${id}"]`);
      await H.wait(`window.settletable?.state?.snapshot?.meal_id === '${id}' && window.settletable.state.snapshot.current_participant_id === '${participant}'`);
      await H.click('.room-my-meals-link');
      await H.wait(`location.hash === '#/my-meals' && ${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    };
    await openRow(B, MEAL_ONE, benId);
    await openRow(B, MEAL_TWO, 'O');
    await openRow(B, MEAL_ONE, benId);
    await openRow(B, MEAL_TWO, 'O');
    let statuses = JSON.parse(await B.ev(`JSON.stringify(performance.getEntriesByType('resource')
      .filter((e) => e.name.includes('/snapshot') || e.name.includes('/api/my-meals')).map((e) => e.responseStatus))`));
    assert(statuses.length >= 6 && statuses.every((s) => s === 200), `every switch returned 200: ${statuses}`);
    console.log(`    ✓ four switches, ${statuses.length} requests, all 200`);

    // 4. Bob signs in on his phone (context C): both meals are there, with organizer control of meal 2.
    console.log('[4] Bob signs in on his phone');
    await C.load(`${O}/#/signin?next=${encodeURIComponent('#/my-meals')}`, "document.getElementById('signin-form')");
    await C.ev(`__setValue('signin-email', 'bob@example.com'); __setValue('signin-password', ${JSON.stringify(PASSWORD)});
      document.getElementById('signin-submit').click(); true`);
    await C.wait(`location.hash === '#/my-meals' && ${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    await C.click(`.my-meal-link[data-meal-id="${MEAL_TWO}"]`);
    await C.wait(`window.settletable?.state?.snapshot?.meal_id === '${MEAL_TWO}' && window.settletable.state.isOrganizer === true`);
    console.log('    ✓ same meals on the second device, organizer in meal 2');

    // 5. Both devices are listed on the account page, each marking itself.
    console.log('[5] Signed-in devices');
    await B.load(`${O}/#/account`, devicesReady);
    let devices = JSON.parse(await B.ev(DEVICES_STATE));
    assert(devices.length === 2, `laptop sees two devices: ${JSON.stringify(devices)}`);
    assert(devices[0].current && devices[0].name === 'Chrome on Windows' && devices[0].meta.startsWith('Active now'),
      `laptop first: ${JSON.stringify(devices)}`);
    assert(!devices[1].current && devices[1].name === 'Chrome on Android', `phone second: ${JSON.stringify(devices)}`);
    assert(await B.ev("!!document.getElementById('account-signout-others')"), 'sign out others offered');
    const raw = await B.ev("__get('/api/auth/sessions').then((r) => JSON.stringify(r.body))");
    assert(!/verifier|token|account_id|Mozilla/.test(raw), `no secrets in the device list: ${raw}`);
    await C.load(`${O}/#/account`, devicesReady);
    devices = JSON.parse(await C.ev(DEVICES_STATE));
    assert(devices[0].current && devices[0].name === 'Chrome on Android', `phone marks itself: ${JSON.stringify(devices)}`);
    await screenshot(chromeB.page, 'account-devices-desktop');
    await screenshot(chromeC.page, 'account-devices-390');
    console.log('    ✓ both devices listed, current one first, no secrets');

    // 6. The phone signs out the other devices; the laptop loses access, the phone and Alice keep theirs.
    console.log('[6] Sign out other devices');
    await C.click('#account-signout-others');
    await C.wait("document.getElementById('account-devices-status')?.textContent === 'Signed out 1 other device.'");
    devices = JSON.parse(await C.ev(DEVICES_STATE));
    assert(devices.length === 1 && devices[0].current, `only the phone remains: ${JSON.stringify(devices)}`);
    assert(await C.ev("!document.getElementById('account-signout-others') && !!document.querySelector('.device-alone')"), 'nothing left to sign out');
    assert(await C.ev("document.activeElement.id === 'account-devices-status'"), 'focus moves to the result');
    await screenshot(chromeC.page, 'account-devices-after-390');
    // The laptop still believes it is signed in; reopening its account page loads the
    // device list with the dead session and is sent to sign-in with an explanation.
    assert(await B.ev("location.hash === '#/account'"), `laptop still on its account page: ${await B.ev('location.hash')}`);
    await B.ev("location.hash = '#/account?reload=1'; true");
    await B.wait("location.hash.startsWith('#/signin') && !!document.getElementById('signin-form')"
      + " && /Sign in again/.test(document.querySelector('#alert-container .alert-message')?.textContent || '')");
    await B.load(`${O}/#/my-meals`, "document.getElementById('signin-form')");
    assert(await B.ev(`location.hash.startsWith('#/signin')`), `laptop sent to sign-in: ${await B.ev('location.hash')}`);
    const laptopApi = await B.ev(`Promise.all([__get('/api/my-meals'), __get('/api/meals/${MEAL_ONE}/snapshot')]).then((r) => r.map((x) => x.status).join())`);
    assert(laptopApi === '401,401', `laptop is signed out everywhere: ${laptopApi}`);
    await C.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    const phoneApi = await C.ev(`__get('/api/meals/${MEAL_TWO}/snapshot').then((r) => r.status)`);
    assert(phoneApi === 200, `phone still works: ${phoneApi}`);
    const aliceApi = await A.ev(`__get('/api/meals/${MEAL_ONE}/snapshot').then((r) => r.status)`);
    assert(aliceApi === 200, `Alice is unaffected: ${aliceApi}`);
    console.log('    ✓ laptop signed out, phone and Alice unaffected');

    // 7. The laptop signs back in and gets its meals back.
    console.log('[7] Laptop signs back in');
    await B.ev(`__setValue('signin-email', 'bob@example.com'); __setValue('signin-password', ${JSON.stringify(PASSWORD)});
      document.getElementById('signin-submit').click(); true`);
    await B.wait(`location.hash === '#/my-meals' && ${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    console.log('    ✓ meals are back after signing in again');

    // 8. Mobile widths for the account page and My meals.
    for (const width of [320, 375, 390, 430]) {
      console.log(`[8] Mobile ${width}px`);
      await chromeC.page.send('Emulation.setDeviceMetricsOverride', { width, height: 800, deviceScaleFactor: 2, mobile: true });
      for (const [hash, ready] of [
        ['#/account', `${devicesReady} && document.getElementById('account-signout-others')`],
        ['#/my-meals', `${myMealsReady} && document.querySelector('.my-meal-link')`],
      ]) {
        await C.load(`${O}/${hash}`, ready);
        const probe = JSON.parse(await C.ev(LAYOUT_PROBE));
        if (hash === '#/account' && width === 320) await screenshot(chromeC.page, 'account-devices-320');
        assert(probe.overflow <= 0 && probe.small.length === 0, `${hash} @${width}: ${JSON.stringify(probe)}`);
      }
      console.log('    ✓ no overflow, targets ≥44px');
    }

    // 9. The organizer recovery banner after creating a meal from Home matches the sign-in state.
    console.log('[9] Recovery banner wording');
    const bannerAfterCreate = async (title) => {
      await A.load(`${O}/#/`, "document.getElementById('create-meal-form')");
      await A.ev(`__setValue('create-meal-id', ${JSON.stringify(title)}); __setValue('create-org-name', 'Alice');
        document.getElementById('create-meal-form').requestSubmit(); true`);
      await A.wait("document.querySelector('#organizer-emergency-banner .recovery-banner-intro') && document.getElementById('emergency-claim-url-input').value");
      return A.ev("document.querySelector('#organizer-emergency-banner .recovery-banner-intro').textContent.replace(/\\s+/g, ' ').trim()");
    };
    const signedInCopy = await bannerAfterCreate('Alice Signed In');
    assert(signedInCopy.startsWith('This meal is saved to your account') && !signedInCopy.includes('instead of accounts'),
      `signed-in banner: ${signedInCopy}`);
    const out = await A.ev("__post('/api/auth/logout', {}).then((r) => r.status)");
    assert(out === 200, `Alice signs out: ${out}`);
    const guestCopy = await bannerAfterCreate('Alice Guest');
    assert(guestCopy.startsWith('Your organizer access is kept in a private cookie') && !guestCopy.includes('instead of accounts'),
      `signed-out banner: ${guestCopy}`);
    console.log('    ✓ signed-in and guest organizers get matching recovery wording');

    console.log('\n=== ALL ACCOUNT AND MY MEALS SCENARIOS PASSED ===\n');
  } finally {
    for (const chrome of [chromeA, chromeB, chromeC]) {
      if (chrome) {
        chrome.page.close();
        chrome.proc.kill();
      }
    }
    if (server) server.proc.kill();
    await new Promise((r) => setTimeout(r, 300));
    try {
      await rm(dir, { recursive: true, force: true });
    } catch {}
  }
}

main().catch((err) => {
  console.error('\n❌ Verification Failed:', err);
  process.exit(1);
});
