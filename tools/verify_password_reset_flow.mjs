/**
 * Headless Chrome check of password reset by email (.scratch/password-reset/SPEC.md).
 *
 * Runs against a local server that writes its emails to a file instead of sending them.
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

async function startServer(dir, name, outbox) {
  const port = await freePort();
  const origin = `http://127.0.0.1:${port}`;
  const args = ['-u', join(REPO_ROOT, 'tools', 'verify_password_reset_runner.py'), '--port', String(port),
    '--db', join(dir, `${name}.sqlite`)];
  if (outbox) args.push('--outbox', outbox);
  const proc = spawn(resolvePythonPath(), args, { cwd: REPO_ROOT });
  proc.stderr.on('data', (d) => process.stderr.write(d));
  for (let i = 0; i < 150; i++) {
    if (proc.exitCode !== null) throw new Error(`${name} server exited with ${proc.exitCode}`);
    try {
      if ((await fetch(`${origin}/api/public-config`)).ok) return { proc, origin };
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
  console.log('--- Password reset E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-password-reset-'));
  const outbox = join(dir, 'outbox.jsonl');
  const emails = () => (existsSync(outbox) ? fs.readFileSync(outbox, 'utf8') : '').split('\n').filter(Boolean).map((l) => JSON.parse(l));
  const emailNumber = async (n) => {
    for (let i = 0; i < 100; i++) {
      if (emails().length >= n) return emails()[n - 1];
      await new Promise((r) => setTimeout(r, 100));
    }
    throw new Error(`email ${n} never arrived`);
  };
  let on, off, chrome;
  try {
    on = await startServer(dir, 'on', outbox);
    off = await startServer(dir, 'off', null);
    chrome = await startChrome(resolveChromePath(), 0, join(dir, 'profile'));
    const p = chrome.page;
    const ev = (expression) => p.evaluate(expression);
    const wait = (expression, ms = 15000) => p.waitFor(expression, ms);
    const load = async (url, ready) => {
      await p.navigate('about:blank');
      await wait("location.href === 'about:blank'");
      await p.navigate(url);
      await wait(`document.readyState === 'complete' && (${ready})`);
      await ev(PAGE_HELPERS);
    };
    const layout = async (name) => {
      for (const width of [320, 390]) {
        await p.send('Emulation.setDeviceMetricsOverride', { width, height: 780, deviceScaleFactor: 2, mobile: true });
        await new Promise((r) => setTimeout(r, 150));
        const { overflow, small } = JSON.parse(await ev(LAYOUT_PROBE));
        assert(overflow <= 0, `${name} at ${width}px overflows by ${overflow}px`);
        assert(small.length === 0, `${name} at ${width}px has small targets: ${JSON.stringify(small)}`);
        if (process.env.SHOT_DIR && width === 390) {
          const shot = await p.send('Page.captureScreenshot', { format: 'png' });
          fs.writeFileSync(join(process.env.SHOT_DIR, `${name.replace(/ /g, '-')}.png`), Buffer.from(shot.data, 'base64'));
        }
      }
      await p.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    };

    console.log('[1] Off without email settings');
    await load(`${off.origin}/#/signin`, "document.getElementById('signin-form')");
    assert(await ev("!document.getElementById('signin-forgot')"), 'no reset link when email is off');
    await ev("location.hash = '#/forgot-password'; true");
    await wait("location.hash === '#/signin' && document.getElementById('signin-form')");
    await ev(`location.hash = '#/reset-password?token=${'x'.repeat(43)}'; true`);
    await wait("location.hash === '#/signin' && document.getElementById('signin-form')");
    console.log('    ✓ sign-in page unchanged');

    console.log('[2] Ask for a link');
    const O = on.origin;
    await load(`${O}/`, "document.querySelector('.account-signin-link')");
    const made = await ev(`__post('/api/auth/register', { email: 'alice@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Alice Tan' })`);
    assert(made.status === 201, 'account created');
    await ev("__post('/api/auth/logout', {})");
    await load(`${O}/#/signin`, "document.getElementById('signin-forgot')");
    await layout('sign in');
    await ev("__setValue('signin-email', 'alice@example.com'); document.getElementById('signin-forgot').click(); true");
    await wait("document.getElementById('forgot-form')");
    assert(await ev("document.getElementById('forgot-email').value === 'alice@example.com'"), 'email carried over from sign-in');
    await layout('forgot password');
    await ev("__setValue('forgot-email', 'nope'); document.getElementById('forgot-submit').click(); true");
    await wait("!document.getElementById('forgot-error').hidden");
    assert((await ev("document.getElementById('forgot-error').textContent")).includes('valid email'), 'bad address explained');
    await ev("__setValue('forgot-email', 'nobody@example.com'); document.getElementById('forgot-submit').click(); true");
    await wait("document.getElementById('reset-link-sent')");
    const unknown = await ev("document.getElementById('reset-link-sent').innerText.replace('nobody@example.com', 'X')");
    await ev("document.getElementById('forgot-again').click(); true");
    await wait("document.getElementById('forgot-form')");
    await ev("__setValue('forgot-email', 'alice@example.com'); document.getElementById('forgot-submit').click(); true");
    await wait("document.getElementById('reset-link-sent')");
    const known = await ev("document.getElementById('reset-link-sent').innerText.replace('alice@example.com', 'X')");
    assert(known === unknown, 'the page says the same for known and unknown addresses');
    assert(await ev("document.activeElement.id === 'auth-title'"), 'focus moves to the new heading');
    await layout('check your email');
    const first = await emailNumber(1);
    assert(first.to === 'alice@example.com' && emails().length === 1, 'one email, to the account that exists');
    const link = first.text.match(/http\S+\/#\/reset-password\?token=\S+/)[0];
    assert(link.startsWith(`${O}/#/`), 'link points at this site');
    console.log('    ✓ same answer for everyone; one email sent');

    console.log('[3] Choose a new password');
    await load(link, "document.getElementById('reset-form')");
    assert(await ev("location.hash === '#/reset-password' && !location.href.includes('token')"), 'token leaves the address bar');
    assert(await ev(`(() => { const t = ${JSON.stringify(link.split('token=')[1])};
      return ![localStorage, sessionStorage].some((s) => JSON.stringify({ ...s }).includes(t)) && !document.body.innerHTML.includes(t); })()`),
      'token is not stored or shown');
    await layout('choose a new password');
    const submit = async (a, b) => {
      await ev(`__setValue('reset-password', ${JSON.stringify(a)}); __setValue('reset-password-again', ${JSON.stringify(b)});
        document.getElementById('reset-submit').click(); true`);
    };
    const error = () => ev("document.getElementById('reset-error').textContent");
    await submit('short', 'short');
    await wait("!document.getElementById('reset-error').hidden");
    assert((await error()).includes('at least 12 characters'), 'short password explained');
    await submit(NEW_PASSWORD, NEW_PASSWORD + 'x');
    await wait("document.getElementById('reset-error').textContent.includes('match')");
    await submit('password1234', 'password1234');
    await wait("document.getElementById('reset-error').textContent.includes('common passwords') && !document.getElementById('reset-submit').disabled");
    await submit(NEW_PASSWORD, NEW_PASSWORD);
    await wait("location.hash === '#/signin' && document.getElementById('signin-form')");
    await wait("document.body.innerText.includes('Password changed. Sign in with your new password.')");
    assert((await emailNumber(2)).subject.includes('password was changed'), 'notice email sent');
    await ev(`__setValue('signin-email', 'alice@example.com'); __setValue('signin-password', ${JSON.stringify(PASSWORD)}); document.getElementById('signin-submit').click(); true`);
    await wait("!document.getElementById('signin-error').hidden");
    await ev(`__setValue('signin-password', ${JSON.stringify(NEW_PASSWORD)}); document.getElementById('signin-submit').click(); true`);
    await wait("document.querySelector('#header-account .account-chip')");
    console.log('    ✓ old password refused, new one works');

    console.log('[4] A used link, and resetting while signed in');
    await load(link, "document.getElementById('reset-form')");
    await submit(PASSWORD, PASSWORD);
    await wait("document.getElementById('reset-link-dead')");
    await layout('dead link');
    assert((await ev("document.getElementById('auth-title').textContent")) === 'This link no longer works', 'used link explained');
    await load(`${O}/#/reset-password`, "document.getElementById('reset-link-dead')");
    assert((await ev("document.getElementById('auth-title').textContent")) === 'Open the link again', 'a reload does not call the link dead');
    await load(`${O}/#/account`, "document.getElementById('account-forgot')");
    await layout('account');
    await ev("document.getElementById('account-forgot').click(); true");
    await wait("document.getElementById('forgot-form')");
    assert(await ev("document.getElementById('forgot-email').value === 'alice@example.com'"), 'account email filled in');
    await ev("document.getElementById('forgot-submit').click(); true");
    const third = await emailNumber(3);
    // Following the link in a tab that already has the app open.
    await ev(`location.href = ${JSON.stringify(third.text.match(/http\S+\/#\/reset-password\?token=\S+/)[0])}; true`);
    await wait("document.getElementById('reset-form')");
    await submit(PASSWORD, PASSWORD);
    await wait("location.hash === '#/signin' && document.getElementById('signin-form')");
    assert(await ev("!document.querySelector('.account-chip')"), 'this browser is signed out too');
    console.log('    ✓ link works once; reset signs this browser out');

    console.log('[5] Resetting one account while signed in to another');
    const bob = await ev(`__post('/api/auth/register', { email: 'bob@example.com', password: ${JSON.stringify(PASSWORD)}, display_name: 'Bob Lim' })`);
    assert(bob.status === 201, 'second account created');
    await ev("__post('/api/auth/password-reset/request', { email: 'alice@example.com' })");
    const fifth = await emailNumber(5);
    await load(fifth.text.match(/http\S+\/#\/reset-password\?token=\S+/)[0], "document.getElementById('reset-form')");
    assert(await ev("document.body.innerText.includes('the account the email was sent to')"), 'says which account it is for');
    await submit(NEW_PASSWORD, NEW_PASSWORD);
    await wait("location.hash === '#/account' && document.body.innerText.includes('still signed in as Bob Lim')");
    console.log('    ✓ the other account stays signed in, and the page says so');
    console.log('Password reset E2E passed.');
  } finally {
    chrome?.page.close();
    chrome?.proc.kill();
    on?.proc.kill();
    off?.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
