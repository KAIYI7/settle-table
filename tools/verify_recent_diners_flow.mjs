/**
 * Headless Chrome E2E for recent diners on the create-meal form (SPEC .scratch/recent-diners).
 *
 * Starts two local demo servers on free loopback ports: one with accounts off (nothing may
 * change) and one with accounts on.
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
const SHOTS = process.env.RECENT_DINERS_SHOTS; // a folder for pictures, when someone wants to look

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

const API = '/api/recent-diners';
const HOSTILE = '<img src=x onerror="window.__xss=1">';
const COMMA = 'Tan, Wei';
const LONG = 'Maximiliana-Alexandrina_von_Hohenzollern';

// Holds back, fails or records the calls to this feature, and nothing else.
const PAGE_HELPERS = `
  window.__post = (u, b) => fetch(u, { method: 'POST', credentials: 'same-origin',
    headers: { 'X-SettleTable-Action': '1', 'Content-Type': 'application/json' }, body: JSON.stringify(b) })
    .then(async (r) => ({ status: r.status, body: await r.json().catch(() => null) }));
  window.__type = (id, value) => {
    const el = document.getElementById(id);
    el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
  };
  window.__net = { mode: 'pass', sent: [], held: [], answered: 0 };
  if (!window.__realFetch) {
    window.__realFetch = window.fetch;
    window.fetch = (u, o) => {
      if (String(u).includes('/api/meals/public-create')) window.__net.sent.push(JSON.parse(o.body));
      if (!String(u).startsWith('${API}')) return window.__realFetch(u, o);
      const net = window.__net;
      net.limited = Boolean(o.signal);
      if (net.fail && String(o.body).includes(net.fail)) return Promise.reject(new TypeError('offline'));
      if (net.reply) return Promise.resolve(new Response(JSON.stringify(net.reply)));
      if (net.mode === 'offline') return Promise.reject(new TypeError('offline'));
      if (net.mode === 'broken') return Promise.resolve(new Response('{"ok":false,"error":"storage_error"}', { status: 500 }));
      if (net.mode === 'expired') return Promise.resolve(new Response('{"ok":false,"error":"invalid_session"}', { status: 401 }));
      const answer = window.__realFetch(u, { ...o, signal: undefined });
      if (net.mode !== 'hold') return answer;
      return new Promise((resolve) => net.held.push(() => answer.then((r) => { resolve(r); setTimeout(() => { net.answered += 1; }, 50); })));
    };
  }
  true;
`;

const CHIPS = `JSON.stringify([...document.querySelectorAll('.recent-diner')].map((b) =>
  [b.dataset.action, b.lastElementChild.textContent, b.getAttribute('aria-pressed')]))`;

const PROBE = `(() => {
  const small = [...document.querySelectorAll('#recent-diners button')]
    .map((el) => { const r = el.getBoundingClientRect(); return [el.textContent, Math.round(r.width), Math.round(r.height), Math.round(r.right)]; })
    .filter(([, w, h, right]) => w < 44 || h < 44 || right > innerWidth);
  return JSON.stringify({ overflow: document.documentElement.scrollWidth - innerWidth, small });
})()`;

async function main() {
  console.log('--- Recent diners E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-recent-diners-'));
  let off, on, chrome;
  try {
    off = await startServer(dir, 'off', false);
    on = await startServer(dir, 'on', true);
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const { page } = chrome;
    const ev = (expression) => page.evaluate(expression);
    const wait = (expression) => page.waitFor(expression);
    const size = (width, height = 900) => page.send('Emulation.setDeviceMetricsOverride',
      { width, height, deviceScaleFactor: width < 768 ? 2 : 1, mobile: width < 768 });
    const load = async (url, ready = "document.getElementById('create-meal-form')") => {
      await page.navigate('about:blank');
      await wait("location.href === 'about:blank'");
      await page.navigate(url);
      await wait(`document.readyState === 'complete' && (${ready})`);
      await ev(PAGE_HELPERS);
    };
    // The form is opened again inside the page, so __net already decides about its request.
    const openForm = async (mode = 'pass', ready = "document.querySelector('.recent-diner')") => {
      await ev(`__net.mode = '${mode}'; location.hash = '#/account'; true`);
      await wait("document.getElementById('account-my-meals')");
      await ev("location.hash = '#/'; true");
      await wait(`document.getElementById('create-meal-form') && (${ready})`);
    };
    const chips = async () => JSON.parse(await ev(CHIPS));
    const names = async (action) => (await chips()).filter(([a]) => a === action).map(([, name]) => name);
    const pressed = async () => (await chips()).filter(([, , p]) => p === 'true').map(([, name]) => name);
    const tap = (name) => ev(`[...document.querySelectorAll('.recent-diner')].find((b) => b.lastElementChild.textContent === ${JSON.stringify(name)}).click(); true`);
    const status = () => ev("document.querySelector('.recent-diners-status').textContent");
    const type = (id, value) => ev(`__type('${id}', ${JSON.stringify(value)}); true`);
    const edit = () => ev("document.querySelector('.recent-diners-edit').click(); true");
    const press = async (key, code) => {
      for (const kind of ['rawKeyDown', 'char', 'keyUp']) {
        await page.send('Input.dispatchKeyEvent', { type: kind, key, code: key === ' ' ? 'Space' : key, windowsVirtualKeyCode: code, ...(kind === 'char' ? { text: key === 'Enter' ? '\r' : key } : {}) });
      }
    };
    const shoot = async (name) => {
      if (!SHOTS) return;
      const { data } = await page.send('Page.captureScreenshot', { format: 'png' });
      await fs.promises.writeFile(join(SHOTS, `${name}.png`), Buffer.from(data, 'base64'));
    };
    const same = (actual, expected, what) => assert(JSON.stringify(actual) === JSON.stringify(expected),
      `${what}: ${JSON.stringify(actual)}, expected ${JSON.stringify(expected)}`);
    const notAsked = `!performance.getEntriesByType('resource').some((e) => e.name.includes('${API}'))`;
    const account = (route, email, name) => ev(`__post('/api/auth/${route}', { email: '${email}', password: '${PASSWORD}'
      ${name ? `, display_name: '${name}'` : ''} }).then((r) => r.status)`);
    const meal = async (id, organizer, diners) => {
      const people = [{ id: 'O', name: organizer, organizer: true }, ...diners.map((name, i) => ({ id: `D${i}`, name, organizer: false }))];
      const made = await ev(`__post('/api/meals/${id}/bootstrap', { participants: ${JSON.stringify(people)} }).then((r) => r.status)`);
      assert(made === 201, `meal ${id}: ${made}`);
    };
    await size(1280);

    console.log('[1] Accounts off, and guests: no request, same form');
    const formOf = () => ev("document.getElementById('create-meal-form').outerHTML");
    await load(`${off.origin}/`);
    const plain = await formOf();
    await new Promise((r) => setTimeout(r, 300));
    assert(await ev(`!document.getElementById('recent-diners') && ${notAsked}`), 'accounts off');
    await load(`${on.origin}/`);
    await new Promise((r) => setTimeout(r, 300));
    assert(await ev(`!document.getElementById('recent-diners') && ${notAsked}`), 'guest');
    same(await formOf(), plain, 'guest form');

    console.log('[2] Signed in with no past meals: silent');
    same(await account('register', 'alice@example.com', 'Alice'), 201, 'register');
    await load(`${on.origin}/`, `document.getElementById('create-meal-form') && !(${notAsked})`);
    await new Promise((r) => setTimeout(r, 300));
    same(await formOf(), plain, 'form without past meals');

    console.log('[3] Names from past meals, most shared first');
    await meal('one', 'Alice', ['Bob', 'Cara', COMMA]);
    await meal('two', 'Alice', ['Bob', HOSTILE, LONG]);
    await load(`${on.origin}/`, "document.querySelector('.recent-diner')");
    let shown = await names('pick');
    same(shown[0], 'Bob', 'first name');
    same([...shown].sort(), ['Bob', 'Cara', COMMA, HOSTILE, LONG].sort(), 'names');
    assert(await ev("!window.__xss && !document.querySelector('#recent-diners img')"), 'a name is only text');
    same(await ev("document.getElementById('recent-diners').previousElementSibling.id"), 'create-diners', 'place in the form');

    console.log('[4] Pick, take out, and names typed by hand');
    await tap('Bob');
    same(await pressed(), ['Bob'], 'picked');
    same(await ev("document.getElementById('create-diners').value"), '', 'the box is left alone');
    await tap('Bob');
    same(await pressed(), [], 'taken out');
    await type('create-diners', 'dora,  CARA , Eve');
    same(await pressed(), ['Cara'], 'typed name presses its chip');
    await tap('Cara');
    same(await ev("document.getElementById('create-diners').value"), 'dora, Eve', 'typed name taken out');
    same(await pressed(), [], 'nothing pressed');
    await ev(`[...document.querySelectorAll('.recent-diner')][0].focus(); true`);
    await press(' ', 32);
    same(await pressed(), ['Bob'], 'Space picks');
    await press('Enter', 13);
    same(await pressed(), [], 'Enter takes out and does not send the form');
    same(await ev('__net.sent.length'), 0, 'nothing sent');

    console.log('[5] Own name and the limit are explained');
    await type('create-org-name', ' bob ');
    await tap('Bob');
    assert((await status()).includes('already your own name'), `own name: ${await status()}`);
    same(await pressed(), [], 'own name not picked');
    await type('create-org-name', 'Alice');
    const max = await ev("fetch('/api/public-config').then((r) => r.json()).then((c) => c.max_diners)");
    await type('create-diners', Array.from({ length: max - 2 }, (_, i) => `P${i}`).join(','));
    await tap('Cara');
    same([await pressed(), await status()], [['Cara'], ''], 'last free place');
    await tap('Bob');
    assert((await status()).includes(`up to ${max} people`), `limit: ${await status()}`);
    same(await pressed(), ['Cara'], 'limit kept');
    await type('create-meal-id', 'Too many');
    await type('create-diners', Array.from({ length: max - 1 }, (_, i) => `P${i}`).join(','));
    await ev("document.getElementById('create-meal-submit-btn').click(); true");
    await wait("document.querySelector('.alert-error')?.textContent.includes('people, including you')");
    await type('create-diners', '');
    await type('create-org-name', 'CARA');
    await ev("document.getElementById('create-meal-submit-btn').click(); true");
    await wait("document.querySelector('.alert-error')?.textContent.includes('your own name')");
    same(await ev('__net.sent.length'), 0, 'neither was sent');

    console.log('[6] Create with typed and picked names');
    await type('create-org-name', 'Alice');
    await type('create-meal-id', 'Picked dinner');
    await tap('Bob');
    await tap(COMMA);
    await tap(HOSTILE);
    await type('create-diners', 'Finn, cara');
    await shoot('desktop-picked');
    await ev("document.getElementById('create-meal-submit-btn').click(); true");
    await wait("window.settletable?.state?.snapshot?.is_organizer === true");
    same(await ev('__net.sent[0].diners'), ['Finn', 'cara', 'Bob', COMMA, HOSTILE], 'names sent');
    same(await ev('window.settletable.state.snapshot.participants.map((p) => p.name).sort()'),
      ['Alice', 'Finn', 'cara', 'Bob', COMMA, HOSTILE].sort(), 'people in the meal');

    console.log('[7] Hide and bring back');
    await openForm();
    same((await names('pick'))[0], 'Bob', 'three shared meals');
    await tap('Bob');
    await edit();
    same(await ev("document.activeElement.textContent"), 'Done', 'focus stays on the button');
    await ev("[...document.querySelectorAll('.recent-diner')][0].focus(); true");
    await press('Enter', 13);
    await wait("document.querySelector('[data-action=\"unhide\"]')");
    same(await names('unhide'), ['Bob'], 'hidden names');
    assert((await status()).includes('taken out of this meal'), `hide: ${await status()}`);
    assert(await ev("document.activeElement.classList.contains('recent-diner')"), 'focus moves to a neighbour');
    same(await ev("document.querySelector('[data-action=\"unhide\"]').getAttribute('aria-label')"), 'Suggest Bob again', 'label');
    await shoot('desktop-edit');
    await edit();
    assert(!(await names('pick')).includes('Bob'), 'Bob is gone');
    same(await pressed(), [], 'and is not in the meal');
    await load(`${on.origin}/`, "document.querySelector('.recent-diner')");
    assert(!(await names('pick')).includes('Bob'), 'still gone after a reload');
    await ev("__net.mode = 'offline'; true");
    await edit();
    await tap('Bob');
    await wait("document.querySelector('.recent-diners-status').textContent.includes('may not have been saved')");
    same(await names('unhide'), ['Bob'], 'a failed change shows nothing new');
    await ev("__net.mode = 'expired'; true");
    await tap('Bob');
    await wait("document.querySelector('.recent-diners-status').textContent.includes('sign-in expired')");
    await ev("__net.mode = 'pass'; true");
    const rest = (await names('hide')).length;
    await ev("document.querySelectorAll('[data-action=\"hide\"]').forEach((b) => b.click()); true"); // faster than the answers
    await wait(`document.querySelectorAll('[data-action="unhide"]').length === ${rest + 1}`);
    const release = async () => {
      const before = await ev('__net.answered');
      await ev('__net.held.splice(0).forEach((go) => go()); true');
      await wait(`__net.answered > ${before}`);
    };
    await openForm('pass', "document.querySelector('.recent-diners-edit')");
    same(await chips(), [], 'all hidden: only the edit button');
    await edit();
    for (const name of await names('unhide')) {
      await tap(name);
      await wait(`[...document.querySelectorAll('[data-action="hide"]')].some((b) => b.dataset.name === ${JSON.stringify(name)})`);
    }
    await edit();
    same((await names('pick'))[0], 'Bob', 'all back in order');

    await edit();
    await ev("__net.mode = 'hold'; true");
    await tap('cara');
    await wait('__net.held.length === 1');
    same(await status(), 'Saving…', 'a change is on its way');
    await edit();
    await release();
    same([await ev('document.activeElement.textContent'), (await names('pick')).includes('cara')], ['Edit suggestions', false],
      'a late answer leaves the focus where the person put it');
    await edit();
    await tap('cara');
    await wait('__net.held.length === 1');
    await release();
    await ev("__net.mode = 'pass'; __net.fail = 'Tan, Wei'; true");
    await ev(`for (const name of ['Bob', 'Tan, Wei', 'Finn']) {
      [...document.querySelectorAll('.recent-diner')].find((b) => b.dataset.name === name).click();
    } true`);
    await wait("[...document.querySelectorAll('[data-action=\"unhide\"]')].some((b) => b.dataset.name === 'Finn')");
    await wait("document.querySelector('.recent-diners-status').textContent.startsWith('Tan, Wei may not')");
    same(await names('unhide'), ['Bob', 'Finn'], 'the others are saved, and the failure is still named');
    await ev('delete __net.fail; true');
    await tap('Finn');
    await tap('Bob');
    await wait("document.querySelectorAll('[data-action=\"unhide\"]').length === 0");
    await wait("document.querySelector('.recent-diners-status').textContent === 'Bob is suggested again.'");
    await edit();
    await tap('Bob');
    await edit();
    await ev("__net.reply = { ok: true, names: ['Newcomer'], hidden: [] }; true");
    await tap('Finn');
    await wait("[...document.querySelectorAll('.recent-diner')].some((b) => b.dataset.name === 'Newcomer')");
    await edit();
    same([await names('pick'), await pressed()], [['Newcomer', 'Bob'], ['Bob']], 'a picked name stays in sight');
    await ev('delete __net.reply; true');

    console.log('[8] No answer, an error and a late answer');
    for (const mode of ['offline', 'broken', 'expired']) {
      await openForm(mode, 'true');
      await new Promise((r) => setTimeout(r, 200));
      same(await formOf(), plain, `form when ${mode}`);
      assert(await ev("!document.querySelector('.alert-banner')"), `no message when ${mode}`);
    }
    await openForm('hold', '__net.held.length === 1');
    assert(await ev('__net.limited'), 'the request has a time limit');
    await type('create-diners', 'Finn, bob');
    await release();
    same([await pressed(), await ev("document.getElementById('create-diners').value")], [['Bob', 'Finn'], 'Finn, bob'],
      'a slow answer finds what was typed meanwhile');
    await openForm('hold', '__net.held.length === 1');
    await ev("location.hash = '#/account'; true");
    await wait("document.getElementById('account-my-meals')");
    await release();
    assert(await ev("!document.getElementById('recent-diners')"), 'left the page');
    for (const [what, account_] of [['signed out', { signed_in: false, account: null }],
      ['switched account', { signed_in: true, account: { email: 'bob@example.com', display_name: 'Bob' } }]]) {
      await openForm('hold', '__net.held.length === 1');
      await ev(`window.__was = state.account; state.account = ${JSON.stringify(account_)}; true`);
      await release();
      assert(await ev("!document.getElementById('recent-diners')"), what);
      await ev('state.account = window.__was; true');
    }

    console.log('[9] Another account sees nothing of it, and nothing is kept in the browser');
    await openForm();
    const kept = await ev(`(async () => {
      const found = [JSON.stringify({ ...localStorage }), JSON.stringify({ ...sessionStorage })];
      for (const name of await caches.keys()) {
        for (const request of await (await caches.open(name)).keys()) found.push(request.url);
      }
      return found.join(' ');
    })()`);
    assert(!kept.includes('recent-diners') && !kept.toLowerCase().includes('cara') && !kept.includes('Wei'), `kept: ${kept}`);
    await ev("__post('/api/auth/logout', {}).then(() => true)");
    same(await account('register', 'bob@example.com', 'Bob'), 201, 'register Bob');
    await load(`${on.origin}/`, `document.getElementById('create-meal-form') && !(${notAsked})`);
    await new Promise((r) => setTimeout(r, 300));
    assert(await ev("!document.getElementById('recent-diners')"), 'nothing for Bob');
    await ev("__post('/api/auth/logout', {}).then(() => true)");
    same(await account('login', 'alice@example.com'), 200, 'sign in again');

    for (const width of [320, 375, 430]) {
      console.log(`[10] ${width}px`);
      await size(width, 800);
      await load(`${on.origin}/`, "document.querySelector('.recent-diner')");
      await tap('Bob');
      await tap(LONG);
      await ev("document.getElementById('create-org-name').scrollIntoView(); true");
      same(JSON.parse(await ev(PROBE)), { overflow: 0, small: [] }, 'picking');
      await shoot(`phone-${width}-picked`);
      await edit();
      same(JSON.parse(await ev(PROBE)), { overflow: 0, small: [] }, 'editing');
      await shoot(`phone-${width}-edit`);
    }

    console.log('\n=== ALL RECENT DINERS SCENARIOS PASSED ===\n');
  } finally {
    if (chrome) {
      chrome.page.close();
      chrome.proc.kill();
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
