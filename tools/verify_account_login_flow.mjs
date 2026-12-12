/**
 * Headless Chrome E2E for the account sign-in / sign-up UI (SPEC .scratch/account-login-ui).
 *
 * Starts two local demo servers on free loopback ports: one with accounts off (nothing may
 * change) and one with accounts on plus a placeholder Google client configuration (the
 * Google round trip itself is never followed; the start redirect is checked opaquely).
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
const NEW_PASSWORD = 'quiet meadow compass 77';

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

const LAYOUT_PROBE = `(() => {
  const overflow = document.documentElement.scrollWidth - window.innerWidth;
  const small = [...document.querySelectorAll('#app a, #app button, #app input, #header-account a')]
    .filter((el) => el.offsetParent !== null && el.closest('.auth-card, .account-save-card, #header-account, .account-landing-hint'))
    .map((el) => { const r = el.getBoundingClientRect(); return [el.id || el.textContent.trim().slice(0, 24), Math.round(r.width), Math.round(r.height)]; })
    .filter(([, w, h]) => w < 44 || h < 44);
  return JSON.stringify({ overflow, small });
})()`;

async function main() {
  console.log('--- Account sign-in UI E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-account-ui-'));
  let off, on, chrome;
  try {
    off = await startServer(dir, 'off', false);
    on = await startServer(dir, 'on', true);
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const p = chrome.page;
    const ev = (expression) => p.evaluate(expression);
    const wait = (expression, ms = 15000) => p.waitFor(expression, ms);
    const desktop = () => p.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    const load = async (url, ready) => {
      // Always a full document load, even when only the hash differs.
      await p.navigate('about:blank');
      await wait("location.href === 'about:blank'");
      await p.navigate(url);
      await wait(`document.readyState === 'complete' && (${ready})`);
      await ev(PAGE_HELPERS);
    };
    const go = async (hash, ready) => {
      await ev(`location.hash = ${JSON.stringify(hash)}; true`);
      await wait(ready);
    };
    await desktop();

    // 1. Accounts off: nothing new appears and /api/auth/* is never called.
    console.log('[1] Accounts off');
    await load(`${off.origin}/`, "document.getElementById('open-meal-form')");
    assert(await ev("document.querySelector('.welcome-intro h1') && !document.querySelector('.welcome-account-note')"),
      'home page describes the app, without the account note when accounts are off');
    await go('#/signin', "location.hash === '#/signin' && document.getElementById('open-meal-form')");
    await new Promise((r) => setTimeout(r, 300));
    await go('#/', "document.getElementById('open-meal-form')");
    assert(await ev("document.getElementById('header-account').innerHTML.trim() === ''"), 'header account control must stay empty');
    assert(await ev("!document.querySelector('.auth-card')"), 'no sign-in screen with accounts off');
    const offMeal = await ev(`(async () => {
      const c = await __post('/api/meals/public-create', { meal_title: 'Off Meal', organizer_name: 'Olivia', diners: ['Ben'],
        turnstile_token: null, idempotency_key: 'idemp-off-' + Date.now(), custom_meal_id: 'off-meal' });
      return c.body.meal_id;
    })()`);
    await go(`#/meal/${offMeal}`, "document.querySelector('.room-title')");
    assert(await ev("!('account_seat' in window.settletable.state.snapshot) && !document.querySelector('.account-save-card')"),
      'meal page unchanged with accounts off');
    assert(await ev("!performance.getEntriesByType('resource').some((e) => e.name.includes('/api/auth/'))"),
      'accounts-off SPA must not call /api/auth/*');
    console.log('    ✓ unchanged with accounts off');

    // 2. Sign-up: inline weak-password error, then success.
    console.log('[2] Sign-up');
    const O = on.origin;
    await load(`${O}/`, "document.querySelector('.account-signin-link')");
    assert(await ev("document.querySelector('.welcome-intro .welcome-account-note a')?.getAttribute('href') === '/privacy'"),
      'signed-out home page says what the name and email are for');
    await go('#/signup', "document.getElementById('signup-form')");
    assert(await ev("!!document.getElementById('google-signin-btn')"), 'Google button shown when configured');
    await ev(`__setValue('signup-name', 'Alice Tan'); __setValue('signup-email', 'alice@example.com');
      __setValue('signup-password', 'password1234'); document.getElementById('signup-submit').click(); true`);
    await wait("!document.getElementById('signup-error').hidden");
    const weak = await ev("document.getElementById('signup-error').textContent");
    assert(weak.includes('at least 12 characters'), `weak password copy: ${weak}`);
    assert(await ev("document.activeElement.id === 'signup-password'"), 'focus moves to the password field');
    await ev(`__setValue('signup-password', ${JSON.stringify(PASSWORD)}); document.getElementById('signup-submit').click(); true`);
    await wait("location.hash === '#/' && document.querySelector('#header-account .account-chip')");
    assert((await ev("document.querySelector('.account-chip').getAttribute('aria-label')")).includes('Alice Tan'), 'chip names the account');
    console.log('    ✓ weak password rejected inline; account created and shown in header');

    // 3. Sign out from the account page.
    console.log('[3] Sign out');
    await go('#/account', "document.getElementById('account-signout')");
    assert((await ev("document.querySelector('.account-facts').textContent")).includes('alice@example.com'), 'account facts');
    await ev("document.getElementById('account-signout').click(); true");
    await wait("location.hash === '#/' && document.querySelector('.account-signin-link')");
    assert(!(await ev("__get('/api/auth/session')")).body.signed_in, 'server session ended');
    console.log('    ✓ signed out');

    // 4. Google error copy, wrong then right password, return to next.
    console.log('[4] Sign-in errors');
    await go('#/signin?error=google_cancelled', "document.getElementById('google-error') && !document.getElementById('google-error').hidden");
    assert((await ev("document.getElementById('google-error').textContent")).includes('cancelled'), 'google_cancelled copy');
    assert(await ev("location.hash === '#/signin'"), 'error code removed from the address');
    await go('#/signin?error=%3Cimg%20src%3Dx%3E', "!document.getElementById('google-error').hidden");
    assert(await ev("document.getElementById('google-error').textContent.startsWith(\"Sign-in couldn't\")"), 'unknown code shows generic copy');
    await ev(`__setValue('signin-email', 'alice@example.com'); __setValue('signin-password', 'not the password');
      document.getElementById('signin-submit').click(); true`);
    await wait("!document.getElementById('signin-error').hidden");
    assert((await ev("document.getElementById('signin-error').textContent")).includes("don't match"), 'invalid credentials copy');
    assert(await ev("document.getElementById('google-error').hidden"), 'stale Google error cleared on submit');
    await ev(`__setValue('signin-password', ${JSON.stringify(PASSWORD)}); document.getElementById('signin-submit').click(); true`);
    await wait("location.hash === '#/' && document.querySelector('.account-chip')");
    console.log('    ✓ redirect error copy, inline credential error, sign-in');

    // 5. Guest meal, then save it to the account.
    console.log('[5] Save a guest meal to the account');
    const created = await ev(`(async () => {
      await __post('/api/auth/logout', {});
      const c = await __post('/api/meals/public-create', { meal_title: 'Guest Dinner', organizer_name: 'Olivia',
        diners: ['Ben', 'Cara'], turnstile_token: null, idempotency_key: 'idemp-' + Date.now(), custom_meal_id: 'guest-dinner' });
      const l = await __post('/api/auth/login', { email: 'alice@example.com', password: ${JSON.stringify(PASSWORD)} });
      return JSON.stringify({ c: c.status, meal: c.body.meal_id, l: l.status });
    })()`);
    const { meal, c: createStatus, l: loginStatus } = JSON.parse(created);
    assert(createStatus === 201 && loginStatus === 200, `setup failed: ${created}`);
    await load(`${O}/#/meal/${meal}`, "document.getElementById('account-save-btn')");
    assert(await ev('window.settletable.state.snapshot.account_seat === false'), 'snapshot reports a guest seat');
    await ev("document.getElementById('account-save-btn').click(); true");
    await wait("window.settletable.state.snapshot?.account_seat === true && !document.querySelector('.account-save-card')");
    console.log('    ✓ save card shown for a guest seat and gone after saving');

    // 6. Seat conflict raised by polling; both ways out.
    console.log('[6] Seat conflict');
    const benId = await ev("window.settletable.state.snapshot.participants.find((x) => x.name === 'Ben').id");
    const conflictSetup = await ev(`(async () => {
      const inv = await __post('/api/meals/${meal}/invitations', { participant_id: '${benId}', invite_ttl: 3600 });
      const red = await __post('/api/meals/${meal}/invitations/redeem', { invitation_token: inv.body.token });
      return JSON.stringify({ inv: inv.status, red: red.status, linked: red.body.account_linked });
    })()`);
    assert(conflictSetup === JSON.stringify({ inv: 201, red: 200, linked: false }), `conflict setup: ${conflictSetup}`);
    await wait("document.getElementById('conflict-title')", 12000);
    assert(await ev("document.getElementById('header-user-status').innerHTML.trim() === ''"), 'stale meal header cleared');
    assert(await ev("document.activeElement.id === 'conflict-title'"), 'focus moves to the conflict heading');
    assert(await ev("!document.querySelector('#alert-container .alert-banner')"), 'no stray banner over the conflict card');
    await ev("document.getElementById('conflict-use-guest').click(); true");
    await wait(`window.settletable?.state?.snapshot?.current_participant_id === '${benId}' && document.querySelector('.account-signin-link')`);
    console.log('    ✓ polling raised the conflict; guest seat chosen and account signed out');
    await ev(`__post('/api/auth/login', { email: 'alice@example.com', password: ${JSON.stringify(PASSWORD)} })`);
    await load(`${O}/#/meal/${meal}`, "document.getElementById('conflict-title')");
    await ev("document.getElementById('conflict-use-account').click(); true");
    await wait("window.settletable?.state?.snapshot?.current_participant_id === 'O' && window.settletable.state.snapshot.account_seat === true");
    console.log("    ✓ conflict on load resolved to the account's seat");

    // 7. Pending Google sign-in finishes at the stored destination; unsafe ones are ignored.
    console.log('[7] Return after Google');
    await ev(`sessionStorage.setItem('settletable_signin_next', '#/meal/${meal}'); true`);
    await load(`${O}/`, `location.hash === '#/meal/${meal}' && document.querySelector('.room-title')`);
    assert(await ev("sessionStorage.getItem('settletable_signin_next') === null"), 'marker consumed');
    await ev("sessionStorage.setItem('settletable_signin_next', 'javascript:alert(1)'); true");
    await load(`${O}/`, "document.getElementById('open-meal-form')");
    assert(await ev("location.hash === '#/' && location.pathname === '/'"), `unsafe next ignored, got ${await ev('location.href')}`);
    await ev("__post('/api/auth/logout', {})");
    await load(`${O}/#/signin?next=${encodeURIComponent(`#/meal/${meal}`)}`, "document.getElementById('google-signin-btn')");
    await ev(`document.addEventListener('click', (e) => e.preventDefault(), { once: true });
      document.getElementById('google-signin-btn').click(); true`);
    assert(await ev(`sessionStorage.getItem('settletable_signin_next') === '#/meal/${meal}'`), 'Google button records next');
    assert(await ev("fetch('/api/auth/google/start', { redirect: 'manual', credentials: 'same-origin' }).then((r) => r.type === 'opaqueredirect')"),
      'Google start redirects');
    // A cancelled Google attempt comes back with the destination intact for the retry.
    await load(`${O}/#/signin?error=google_cancelled`, "document.getElementById('google-error') && !document.getElementById('google-error').hidden");
    assert(await ev(`location.hash === '#/signin?next=' + encodeURIComponent('#/meal/${meal}')`), `retry keeps next: ${await ev('location.hash')}`);
    await ev("sessionStorage.removeItem('settletable_signin_next'); true");
    const relogin = await ev(`__post('/api/auth/login', { email: 'alice@example.com', password: ${JSON.stringify(PASSWORD)} }).then((r) => r.status)`);
    assert(relogin === 200, 'sign back in');
    console.log('    ✓ pending sign-in, unsafe destination and Google start');

    // 8. Mobile layouts, signed in.
    for (const width of [320, 390]) {
      console.log(`[8] Mobile ${width}px (signed in)`);
      await p.send('Emulation.setDeviceMetricsOverride', { width, height: 760, deviceScaleFactor: 2, mobile: true });
      await load(`${O}/#/account`, "document.getElementById('account-signout')");
      let probe = JSON.parse(await ev(LAYOUT_PROBE));
      assert(probe.overflow <= 0 && probe.small.length === 0, `account page @${width}: ${JSON.stringify(probe)}`);
      await go(`#/meal/${meal}`, "document.querySelector('.room-title')");
      probe = JSON.parse(await ev(LAYOUT_PROBE));
      assert(probe.overflow <= 0, `meal page overflow @${width}: ${JSON.stringify(probe)}`);
      assert(await ev("getComputedStyle(document.getElementById('header-account')).display === 'none'"),
        'account control hidden in the narrow meal header');
      console.log('    ✓ no overflow, targets ≥44px');
    }
    await desktop();

    // 9. Change password, then sign out everywhere.
    console.log('[9] Password change and sign out everywhere');
    await load(`${O}/#/account`, "document.getElementById('password-form')");
    await ev(`__setValue('current-password', 'wrong wrong wrong'); __setValue('new-password', ${JSON.stringify(NEW_PASSWORD)});
      document.getElementById('password-submit').click(); true`);
    await wait("!document.getElementById('password-error').hidden");
    assert((await ev("document.getElementById('password-error').textContent")).includes('current password is incorrect'), 'wrong current password copy');
    await ev(`__setValue('current-password', ${JSON.stringify(PASSWORD)}); __setValue('new-password', ${JSON.stringify(NEW_PASSWORD)});
      document.getElementById('password-submit').click(); true`);
    await wait("!document.getElementById('password-success').hidden");
    assert(await ev("document.getElementById('password-error').hidden && document.getElementById('current-password').value === ''"), 'form reset');
    await ev("document.getElementById('account-signout-all').click(); true");
    await wait("!document.getElementById('account-signout-all-confirm').hidden && document.activeElement.id === 'account-signout-all-confirm-btn'");
    await ev("document.getElementById('account-signout-all-confirm-btn').click(); true");
    await wait("location.hash === '#/' && document.querySelector('.account-signin-link')");
    assert(!(await ev("__get('/api/auth/session')")).body.signed_in, 'signed out everywhere');
    const newLogin = await ev(`__post('/api/auth/login', { email: 'alice@example.com', password: ${JSON.stringify(NEW_PASSWORD)} }).then((r) => r.status)`);
    assert(newLogin === 200, 'new password works');
    await ev("__post('/api/auth/logout', {})");
    console.log('    ✓ password changed; every session ended');

    // 10. Mobile layouts, signed out.
    for (const width of [320, 390]) {
      console.log(`[10] Mobile ${width}px (signed out)`);
      await p.send('Emulation.setDeviceMetricsOverride', { width, height: 760, deviceScaleFactor: 2, mobile: true });
      for (const hash of ['#/signin', '#/signup', `#/join/${meal}`]) {
        await load(`${O}/${hash}`, "document.querySelector('.auth-card, #join-name-input')");
        const probe = JSON.parse(await ev(LAYOUT_PROBE));
        assert(probe.overflow <= 0 && probe.small.length === 0, `${hash} @${width}: ${JSON.stringify(probe)}`);
      }
      console.log('    ✓ no overflow, targets ≥44px');
    }

    // 11. Shared browser: a signed-in invite leaves no guest cookie, so signing out ends access.
    console.log('[11] Signed-in invite, Leave Room, sign out');
    await desktop();
    await load(`${O}/`, "document.getElementById('open-meal-form')");
    const caraToken = await ev(`(async () => {
      await __post('/api/auth/login', { email: 'alice@example.com', password: ${JSON.stringify(NEW_PASSWORD)} });
      const snap = await __get('/api/meals/${meal}/snapshot');
      const cara = snap.body.participants.find((x) => x.name === 'Cara');
      const inv = await __post('/api/meals/${meal}/invitations', { participant_id: cara.id, invite_ttl: 3600 });
      await __post('/api/auth/logout', {});
      await __post('/api/session/clear', {});
      return inv.body.token;
    })()`);
    await load(`${O}/#/invite/${caraToken}`, "document.getElementById('redeem-btn')");
    const hintHref = await ev("document.querySelector('.account-landing-hint a').getAttribute('href')");
    assert(hintHref === `#/signin?next=${encodeURIComponent(`#/invite/${caraToken}`)}`, `signed-out landing hint: ${hintHref}`);
    const reg = await ev(`__post('/api/auth/register', { email: 'cara@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Cara' }).then((r) => r.status)`);
    assert(reg === 201, 'second account');
    await load(`${O}/#/invite/${caraToken}`, "document.getElementById('redeem-btn')");
    assert((await ev("document.querySelector('.account-landing-hint').textContent")).includes('Signed in as Cara'), 'signed-in landing hint');
    await ev("document.getElementById('redeem-btn').click(); true");
    await wait("window.settletable?.state?.snapshot?.account_seat === true && document.getElementById('header-leave-btn')");
    await ev("document.getElementById('header-leave-btn').click(); true");
    await wait("document.getElementById('open-meal-form') && document.querySelector('#alert-container .alert-message')");
    assert((await ev("document.querySelector('#alert-container .alert-message').textContent")).includes('stays saved to your account'), 'leave copy');
    await ev("__post('/api/auth/logout', {})");
    const after = await ev(`__get('/api/meals/${meal}/snapshot').then((r) => r.status)`);
    assert(after === 401, `meal still open after sign-out: ${after}`);
    await load(`${O}/#/meal/${meal}`, "document.getElementById('session-required-signin')");
    assert(await ev(`document.getElementById('session-required-signin').getAttribute('href') === '#/signin?next=' + encodeURIComponent('#/meal/${meal}')`),
      'Session Required offers sign-in back to the meal');
    console.log('    ✓ landing hints, Leave Room keeps the account seat, sign-out ends access');

    console.log('\n=== ALL ACCOUNT UI SCENARIOS PASSED ===\n');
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
