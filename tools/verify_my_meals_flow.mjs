/**
 * Headless Chrome E2E for My Meals (SPEC .scratch/my-meals).
 *
 * Starts two local demo servers on free loopback ports: one with accounts off (nothing may
 * change) and one with accounts on. Alice and Bob each get their own Chrome profile, so
 * their cookies never mix.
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

const MEAL_ONE = 'friday-hotpot-a8f2e9b4c1';
const MEAL_TWO = 'bob-brunch-0f1e2d3c4b';
const ALICE_PRIVATE = 'alice-solo-9a8b7c6d5e';
// A hostile diner name: it must render as text everywhere (review F7).
const BEN = 'Ben<img src=x onerror="window.__xss=1">';

const DELAY_HELPERS = `
  window.__delays = window.__delays || {};
  if (!window.__realFetch) {
    window.__realFetch = window.fetch;
    window.fetch = (u, o) => {
      const key = Object.keys(window.__delays).find((k) => String(u).includes(k));
      return key ? new Promise((r) => setTimeout(r, window.__delays[key])).then(() => window.__realFetch(u, o))
        : window.__realFetch(u, o);
    };
  }
  true;
`;

const MY_MEALS_PROBE = `(() => {
  const overflow = document.documentElement.scrollWidth - window.innerWidth;
  const small = [...document.querySelectorAll('#app a, #app button, #header-account a, .room-my-meals-link')]
    .filter((el) => el.offsetParent !== null
      && el.closest('.my-meals-card, .auth-card, #header-account, .welcome-account-hint, .room-status-breadcrumbs'))
    .map((el) => { const r = el.getBoundingClientRect(); return [el.id || el.textContent.trim().slice(0, 24), Math.round(r.width), Math.round(r.height)]; })
    .filter(([, w, h]) => w < 44 || h < 44);
  return JSON.stringify({ overflow, small });
})()`;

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

const myMealsReady = "document.querySelector('.my-meals-card') && !document.querySelector('.my-meals-loading')";

async function main() {
  console.log('--- My Meals E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-my-meals-'));
  let off, on, chromeA, chromeB;
  try {
    off = await startServer(dir, 'off', false);
    on = await startServer(dir, 'on', true);
    const chromeBin = resolveChromePath();
    chromeA = await startChrome(chromeBin, 0, join(dir, 'profile-alice'));
    chromeB = await startChrome(chromeBin, 0, join(dir, 'profile-bob'));
    const desktop = (page) => page.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    await desktop(chromeA.page);
    await desktop(chromeB.page);
    const A = browserHelpers(chromeA.page);
    const B = browserHelpers(chromeB.page);
    const O = on.origin;

    // 1. Accounts off: no My meals anywhere, and the API is never called.
    console.log('[1] Accounts off');
    await A.load(`${off.origin}/`, "document.getElementById('open-meal-form')");
    await A.go('#/my-meals', "location.hash === '#/my-meals' && document.getElementById('open-meal-form')");
    await new Promise((r) => setTimeout(r, 300));
    assert(await A.ev("!document.querySelector('.account-meals-link, .my-meals-card, .welcome-account-hint')"), 'no My meals UI with accounts off');
    assert(await A.ev("!performance.getEntriesByType('resource').some((e) => e.name.includes('/api/my-meals'))"),
      'accounts-off SPA must not call /api/my-meals');
    const offApi = await A.ev("__get('/api/my-meals').then((r) => r.status)");
    assert(offApi === 404, `accounts-off /api/my-meals: ${offApi}`);
    console.log('    ✓ unchanged with accounts off; API is 404');

    // 2. Signed out: #/my-meals goes to sign-in and comes back after signing in.
    console.log('[2] Sign-in returns to My meals');
    await A.load(`${O}/#/my-meals`, "document.getElementById('signin-form')");
    assert(await A.ev(`location.hash === '#/signin?next=' + encodeURIComponent('#/my-meals')`), `redirect: ${await A.ev('location.hash')}`);
    const reg = await A.ev(`(async () => {
      const r = await __post('/api/auth/register', { email: 'alice@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Alice' });
      await __post('/api/auth/logout', {});
      return r.status;
    })()`);
    assert(reg === 201, 'register Alice');
    await A.ev(`__setValue('signin-email', 'alice@example.com'); __setValue('signin-password', ${JSON.stringify(PASSWORD)});
      document.getElementById('signin-submit').click(); true`);
    await A.wait(`location.hash === '#/my-meals' && ${myMealsReady}`);
    assert(await A.ev("!!document.querySelector('.my-meals-empty-title')"), 'empty state shown');
    assert(await A.ev("document.querySelector('.account-meals-link').getAttribute('aria-current') === 'page'"), 'header link marks the page');
    assert(await A.ev("document.activeElement.id === 'auth-title'"), 'focus on the heading');
    console.log('    ✓ redirected to sign-in, returned to the empty dashboard');

    // 3. Alice creates two meals while signed in; both are listed as Organizer.
    console.log('[3] Alice creates meals');
    const create = (page, id, title, org, diners) => page.ev(`__post('/api/meals/public-create', { meal_title: ${JSON.stringify(title)},
      organizer_name: ${JSON.stringify(org)}, diners: ${JSON.stringify(diners)}, turnstile_token: null,
      idempotency_key: 'idemp-' + Math.random().toString(36).slice(2), custom_meal_id: ${JSON.stringify(id)} })
      .then((r) => JSON.stringify({ s: r.status, linked: r.body.account_linked }))`);
    let made = await create(A, MEAL_ONE, 'Friday Hotpot', 'Alice', [BEN, 'Cara']);
    assert(made === JSON.stringify({ s: 201, linked: true }), `create meal 1: ${made}`);
    made = await create(A, ALICE_PRIVATE, 'Alice solo', 'Alice', []);
    assert(made === JSON.stringify({ s: 201, linked: true }), `create private meal: ${made}`);
    await A.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    let lists = await A.list();
    assert(lists.length === 1 && lists[0].section === 'Active', `Alice sections: ${JSON.stringify(lists)}`);
    const one = lists[0].rows.find((r) => r.id === MEAL_ONE);
    assert(one && one.title === 'Friday hotpot', `readable title: ${JSON.stringify(one)}`);
    assert(one.status === 'Waiting for receipt' && one.meta.startsWith('Organizer') && one.meta.includes('3 people'), `row: ${JSON.stringify(one)}`);
    console.log('    ✓ both meals listed as Organizer, title from the meal id');

    // 4. Bob joins meal 1 from an invite while signed in and creates meal 2, then switches between them.
    console.log('[4] Bob joins, creates and switches');
    const benToken = await A.ev(`(async () => {
      const snap = await __get('/api/meals/${MEAL_ONE}/snapshot');
      const ben = snap.body.participants.find((p) => p.name === ${JSON.stringify(BEN)});
      const inv = await __post('/api/meals/${MEAL_ONE}/invitations', { participant_id: ben.id, invite_ttl: 3600 });
      return inv.body.token;
    })()`);
    await B.load(`${O}/`, "document.getElementById('open-meal-form')");
    const bobReg = await B.ev(`__post('/api/auth/register', { email: 'bob@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Bob' }).then((r) => r.status)`);
    assert(bobReg === 201, 'register Bob');
    await B.load(`${O}/#/invite/${benToken}`, "document.getElementById('redeem-btn')");
    await B.click('#redeem-btn');
    await B.wait("window.settletable?.state?.snapshot?.account_seat === true");
    made = await create(B, MEAL_TWO, 'Bob brunch', 'Bob', ['Dee']);
    assert(made === JSON.stringify({ s: 201, linked: true }), `create meal 2: ${made}`);
    await B.load(`${O}/#/`, "document.querySelector('.welcome-account-hint a')");
    assert(await B.ev("document.querySelector('.welcome-intro h1') && !document.querySelector('.welcome-account-note')"),
      'signed-in home page has no account note');
    await B.click('.welcome-account-hint a');
    await B.wait(`${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    lists = await B.list();
    const bobRows = lists.flatMap((s) => s.rows);
    assert(bobRows.map((r) => r.id).sort().join() === [MEAL_TWO, MEAL_ONE].sort().join(), `Bob's meals: ${JSON.stringify(bobRows)}`);
    assert(bobRows.find((r) => r.id === MEAL_ONE).meta.startsWith('Diner as Ben'), 'diner role line');
    assert(bobRows.find((r) => r.id === MEAL_TWO).meta.startsWith('Organizer'), 'organizer role line');
    const bobApi = await B.ev("__get('/api/my-meals').then((r) => r.body.meals.map((m) => m.meal_id).join())");
    assert(!bobApi.includes(ALICE_PRIVATE), "Bob never sees Alice's other meal");

    const openRow = async (id, participant) => {
      await B.click(`.my-meal-link[data-meal-id="${id}"]`);
      await B.wait(`window.settletable?.state?.snapshot?.meal_id === '${id}' && window.settletable.state.snapshot.current_participant_id === '${participant}'`);
    };
    const benId = await B.ev(`__get('/api/meals/${MEAL_ONE}/snapshot').then((r) => r.body.current_participant_id)`);
    await openRow(MEAL_ONE, benId);
    await B.click('.room-my-meals-link');
    await B.wait(`location.hash === '#/my-meals' && ${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    await openRow(MEAL_TWO, 'O');
    assert(await B.ev('window.settletable.state.isOrganizer === true'), 'organizer in meal 2');
    await B.click('#header-account .account-meals-link');
    await B.wait(`location.hash === '#/my-meals' && ${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    await openRow(MEAL_ONE, benId);
    const snapStatuses = await B.ev(`JSON.stringify(performance.getEntriesByType('resource')
      .filter((e) => e.name.includes('/snapshot') || e.name.includes('/api/my-meals')).map((e) => e.responseStatus))`);
    assert(JSON.parse(snapStatuses).every((s) => s === 200), `every switch returned 200: ${snapStatuses}`);
    assert(await B.ev("!document.getElementById('session-required-signin') && !document.querySelector('.auth-card')"), 'no sign-in prompt');
    console.log('    ✓ both meals listed with the right roles; four switches with no 401');

    // 4b. Hostile names and device titles render as text (review F7).
    console.log('[4b] Escaping');
    await B.ev(`localStorage.setItem('settletable_recent_meals', JSON.stringify([{ meal_id: '${MEAL_TWO}',
      title: '<img src=x onerror="window.__xss=2">', role: 'organizer' }])); true`);
    await B.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    await new Promise((r) => setTimeout(r, 300));
    assert(await B.ev("window.__xss === undefined && !document.querySelector('.my-meals-card img')"), 'no markup injected');
    const rowsText = (await B.list()).flatMap((x) => x.rows);
    assert(rowsText.find((r) => r.id === MEAL_TWO).title === '<img src=x onerror="window.__xss=2">', 'device title shown as text');
    assert(rowsText.find((r) => r.id === MEAL_ONE).meta.startsWith(`Diner as ${BEN}`), 'diner name shown as text');
    await B.ev("localStorage.removeItem('settletable_recent_meals'); true");
    console.log('    ✓ names and titles are escaped');

    // 4c. A slow load never draws over the screen the person moved to (review F1, F2).
    console.log('[4c] Stale loads');
    await B.ev(DELAY_HELPERS);
    await B.go('#/', "document.querySelector('.welcome-account-hint')");
    await B.ev("window.__delays = { '/api/my-meals': 1200 }; location.hash = '#/my-meals'; true");
    await B.wait("document.querySelector('.my-meals-loading')");
    await B.go('#/account', "document.getElementById('account-signout')");
    await new Promise((r) => setTimeout(r, 1800));
    assert(await B.ev("location.hash === '#/account' && !!document.getElementById('account-signout') && !document.querySelector('.my-meals-card')"),
      'late My meals response must not replace the account page');
    await B.ev("window.__delays = {}; location.hash = '#/my-meals'; true");
    await B.wait(`${myMealsReady} && document.querySelectorAll('.my-meal-link').length === 2`);
    await B.ev(`window.__delays = { '/snapshot': 1200 }; document.querySelector('.my-meal-link[data-meal-id="${MEAL_TWO}"]').click(); true`);
    await B.wait("document.querySelector('.loading-state') && !document.querySelector('.my-meals-card')");
    await B.click('#header-account .account-meals-link');
    await new Promise((r) => setTimeout(r, 1800));
    // window.settletable only exists once updateMealUI has run on this page load; it must not have.
    const late = await B.ev(`JSON.stringify({ hash: location.hash, card: !!document.querySelector('.my-meals-card'),
      room: !!document.querySelector('.room-title'), drawn: !!window.settletable })`);
    assert(late === JSON.stringify({ hash: '#/my-meals', card: true, room: false, drawn: false }),
      `late snapshot must not draw the meal over My meals: ${late}`);
    await B.ev("window.__delays = {}; true");
    console.log('    ✓ late responses are dropped');

    // 5. Finalize meal 1, then settle it: statuses, money lines and the Past section.
    console.log('[5] Finalized and settled');
    const finalize = await A.ev(`(async () => {
      const M = '${MEAL_ONE}';
      const apply = (body) => __post('/api/meals/' + M + '/apply', body);
      const snap = async () => (await __get('/api/meals/' + M + '/snapshot')).body;
      let s = await snap();
      const ben = s.participants.find((p) => p.name === ${JSON.stringify(BEN)}).id;
      let r = await apply({ kind: 'ReplaceReceipt', command_id: 'rc-1', expected_revision: s.revision,
        expected_financial_revision: s.financial_revision, receipt: { items: [
          { id: 'i1', label: 'Hotpot set', quantity: [1, 1], line_sen: 6000 }], adjustments: [],
          subtotal_sen: 6000, total_sen: 6000, included_tax_sen: 0 } });
      if (r.status !== 200) return 'receipt ' + JSON.stringify(r.body);
      s = await snap();
      const rev = () => s.items.find((i) => i.item_id === 'i1').item_revision;
      r = await apply({ kind: 'SetOwnQuantity', command_id: 'q-1', item_id: 'i1', quantity: [1, 2],
        expected_item_revision: rev(), expected_financial_revision: s.financial_revision });
      if (r.status !== 200) return 'own ' + JSON.stringify(r.body);
      s = await snap();
      r = await apply({ kind: 'AssignParticipantQuantity', command_id: 'q-2', participant_id: ben, item_id: 'i1',
        quantity: [1, 2], expected_item_revision: rev(), expected_financial_revision: s.financial_revision });
      if (r.status !== 200) return 'assign ' + JSON.stringify(r.body);
      s = await snap();
      r = await apply({ kind: 'ReviewReceipt', command_id: 'rv-1', expected_revision: s.revision,
        expected_financial_revision: s.financial_revision, receipt_digest: s.receipt_digest });
      if (r.status !== 200) return 'review ' + JSON.stringify(r.body);
      s = await snap();
      r = await apply({ kind: 'Finalize', command_id: 'fin-1', expected_revision: s.revision, expected_financial_revision: s.financial_revision });
      if (r.status !== 200) return 'finalize ' + JSON.stringify(r.body);
      s = await snap();
      r = await apply({ kind: 'RecordContribution', command_id: 'pay-1', expected_revision: s.revision,
        participant_id: 'O', amount_sen: 6000, payment_method: 'card' });
      if (r.status !== 200) return 'pay ' + JSON.stringify(r.body);
      return 'ok:' + ben;
    })()`);
    assert(finalize.startsWith('ok:'), `finalize setup: ${finalize}`);
    await B.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelector('.my-meal-balance')`);
    let row = (await B.list()).flatMap((s) => s.rows).find((r) => r.id === MEAL_ONE);
    assert(row.status === 'Settling up', `Bob status: ${JSON.stringify(row)}`);
    assert(row.money === 'Your share RM 30.00 You paid RM 0.00' && row.balance === 'You owe RM 30.00', `Bob money: ${JSON.stringify(row)}`);
    await A.load(`${O}/#/my-meals`, `${myMealsReady} && document.querySelector('.my-meal-balance')`);
    row = (await A.list()).flatMap((s) => s.rows).find((r) => r.id === MEAL_ONE);
    assert(row.balance === "You're owed RM 30.00", `Alice balance: ${JSON.stringify(row)}`);

    const transfer = await A.ev(`(async () => {
      const s = (await __get('/api/meals/${MEAL_ONE}/snapshot')).body;
      const r = await __post('/api/meals/${MEAL_ONE}/apply', { kind: 'RecordTransfer', command_id: 'xfer-1',
        expected_revision: s.revision, sender_id: '${finalize.slice(3)}', receiver_id: 'O', amount_sen: 3000 });
      return r.status;
    })()`);
    assert(transfer === 200, `transfer: ${transfer}`);
    await B.load(`${O}/#/my-meals`, `${myMealsReady} && document.getElementById('my-meals-past')`);
    lists = await B.list();
    const past = lists.find((s) => s.section === 'Past');
    assert(past && past.rows.length === 1 && past.rows[0].id === MEAL_ONE, `Past section: ${JSON.stringify(lists)}`);
    assert(past.rows[0].status === 'Settled' && past.rows[0].balance === 'All square', `settled row: ${JSON.stringify(past.rows[0])}`);
    assert(lists.find((s) => s.section === 'Active').rows[0].id === MEAL_TWO, 'meal 2 stays active');
    console.log('    ✓ Settling up with share and balance, then Settled under Past');

    // 6. Account page links to My meals; sign-out ends the listing.
    console.log('[6] Account page and sign-out');
    await B.go('#/account', "document.getElementById('account-my-meals')");
    await B.click('#account-my-meals');
    await B.wait(`location.hash === '#/my-meals' && ${myMealsReady}`);
    await B.ev("__post('/api/auth/logout', {})");
    const afterLogout = await B.ev("__get('/api/my-meals').then((r) => r.status)");
    assert(afterLogout === 401, `listing after sign-out: ${afterLogout}`);
    await B.ev(`__post('/api/auth/login', { email: 'bob@example.com', password: ${JSON.stringify(PASSWORD)} })`);
    console.log('    ✓ account page button; sign-out returns 401');

    // 7. Mobile widths.
    for (const width of [320, 375, 390, 430]) {
      console.log(`[7] Mobile ${width}px`);
      await chromeB.page.send('Emulation.setDeviceMetricsOverride', { width, height: 800, deviceScaleFactor: 2, mobile: true });
      for (const [hash, ready] of [
        ['#/my-meals', `${myMealsReady} && document.querySelector('.my-meal-link')`],
        ['#/account', "document.getElementById('account-my-meals')"],
        ['#/', "document.querySelector('.welcome-account-hint')"],
        [`#/meal/${MEAL_ONE}`, "document.querySelector('.room-my-meals-link')"],
      ]) {
        await B.load(`${O}/${hash}`, ready);
        const probe = JSON.parse(await B.ev(MY_MEALS_PROBE));
        assert(probe.overflow <= 0 && probe.small.length === 0, `${hash} @${width}: ${JSON.stringify(probe)}`);
      }
      console.log('    ✓ no overflow, targets ≥44px');
    }

    console.log('\n=== ALL MY MEALS SCENARIOS PASSED ===\n');
  } finally {
    for (const chrome of [chromeA, chromeB]) {
      if (chrome) {
        chrome.page.close();
        chrome.proc.kill();
      }
    }
    for (const server of [off, on]) {
      if (server) server.proc.kill();
    }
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
