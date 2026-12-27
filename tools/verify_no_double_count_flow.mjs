/**
 * Headless Chrome E2E: one payment is not counted twice by accident (.scratch/no-double-count/SPEC.md).
 *
 * Alice organizes and paid the bill; Bob and Cara owe her. Covers money between diners and restaurant
 * payments, in both orders, saying no and saying yes to "Is this a separate payment?", what the server
 * says when nobody was asked, and the waiting message that replaces "I've Sent Payment".
 */
import { spawn } from 'node:child_process';
import fs, { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path, { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'node:net';
import { installSettled } from './settled.mjs';
import { assertReadable } from './contrast.mjs';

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

const MEAL = 'double-e2e-7a8b9c';

async function main() {
  console.log('--- No double count E2E ---');
  const dir = await mkdtemp(join(tmpdir(), 'settletable-double-e2e-'));
  const chromes = [];
  let server;
  try {
    server = await startServer(dir, 'double', false);
    const O = server.origin;
    const chromeBin = resolveChromePath();
    for (const name of ['alice', 'bob']) chromes.push(await startChrome(chromeBin, 0, join(dir, `profile-${name}`)));
    const [alice, bob] = chromes.map((c) => ({ page: c.page, ...browserHelpers(c.page) }));
    const size = (b, width) => b.page.send('Emulation.setDeviceMetricsOverride', { width, height: 812, deviceScaleFactor: 1, mobile: true });
    const enter = async (b) => {
      await b.load(`${O}/#/meal/${MEAL}`, "document.getElementById('peer-settlement-card')");
      await b.ev('window.__asked = []; window.__answer = true; window.confirm = (m) => { __asked.push(m); return __answer; }; window.prompt = () => ""; true');
    };
    // Clicks with the given answer ready, and returns what the page asked.
    const clickAndAnswer = (b, selector, answer) => b.ev(`(() => { __asked = []; __answer = ${answer};
      document.querySelector(${JSON.stringify(selector)}).click(); return __asked.join('|'); })()`);
    const settled = (b) => b.ev('__settled()');
    for (const b of [alice, bob]) await size(b, 375);

    console.log('[1/10] A finalized bill of RM 60; Alice, Bob and Cara ate RM 20 each...');
    await alice.load(`${O}/`, "document.getElementById('create-meal-form')");
    const boot = await alice.ev(`__post('/api/meals/${MEAL}/bootstrap', { participants: [
      { id: 'alice', name: 'Alice', organizer: true }, { id: 'bob', name: 'Bob', organizer: false }, { id: 'cara', name: 'Cara', organizer: false }] })`);
    assert(boot.status === 201, `bootstrap ${JSON.stringify(boot)}`);
    const send = (body, b = alice) => b.ev(`(async () => { const s = (await __get('/api/meals/${MEAL}/snapshot')).body;
      const fill = { fin: s.financial_revision, digest: s.receipt_digest, item: Object.fromEntries(s.items.map((i) => [i.item_id, i.item_revision])) };
      return __post('/api/meals/${MEAL}/apply', { command_id: 'c-' + crypto.randomUUID(), expected_revision: s.revision, ...(${body})(fill) }); })()`);
    const apply = async (body, b) => {
      const r = await send(body, b);
      assert(r.status === 200, `apply failed: ${JSON.stringify(r)} for ${body}`);
      return r.body;
    };
    await apply(`(f) => ({ kind: 'ReplaceReceipt', expected_financial_revision: f.fin, receipt: {
      items: ['alice', 'bob', 'cara'].map((id) => ({ id, label: 'Set for ' + id, quantity: [1, 1], line_sen: 2000 })),
      adjustments: [], subtotal_sen: 6000, total_sen: 6000, included_tax_sen: 0 } })`);
    for (const who of ['alice', 'bob', 'cara']) {
      await apply(`(f) => ({ kind: 'AssignParticipantQuantity', participant_id: '${who}', item_id: '${who}', quantity: 1,
        expected_item_revision: f.item['${who}'], expected_financial_revision: f.fin })`);
    }
    await apply("(f) => ({ kind: 'ReviewReceipt', expected_financial_revision: f.fin, receipt_digest: f.digest })");
    await apply("(f) => ({ kind: 'Finalize', expected_financial_revision: f.fin })");
    const token = (await alice.ev(`__post('/api/meals/${MEAL}/invitations', { participant_id: 'bob', invite_ttl: 3600 })`)).body.token;
    await bob.load(`${O}/`, "document.getElementById('create-meal-form')");
    assert((await bob.ev(`__post('/api/meals/${MEAL}/invitations/redeem', { invitation_token: ${JSON.stringify(token)} })`)).status === 200, 'Bob joins');
    for (const b of [alice, bob]) await enter(b);

    // Both answers must be inside the phone's screen, not in a table column that needs a sideways swipe.
    const answersFit = async (b, name, selectors) => {
      for (const width of [320, 375]) {
        await size(b, width);
        for (const selector of selectors) {
          const r = JSON.parse(await b.ev(`(() => { const e = document.querySelector(${JSON.stringify(selector)}); e.scrollIntoView({ block: 'center' });
            const r = e.getBoundingClientRect(); return JSON.stringify({ left: r.left, right: r.right, height: r.height, width: innerWidth,
              hit: [r.left + 3, r.right - 3].every((x) => e.contains(document.elementFromPoint(x, (r.top + r.bottom) / 2))) }); })()`));
          assert(r.left >= 0 && r.right <= r.width && r.height >= 44 && r.hit, `${name} at ${width}px, ${selector}: ${JSON.stringify(r)}`);
        }
      }
    };
    const card = async () => (await bob.text('#diner-personal-settlement-card')).replace(/\s+/g, ' ');

    const funded = () => alice.ev('state.snapshot.funding.total_contributed_sen');
    const recordBill = async (who, amount, answer) => {
      await settled(alice);
      await alice.ev(`document.getElementById('payer-participant-select').value = '${who}'; __setValue('payer-amount-input', '${amount}'); true`);
      return clickAndAnswer(alice, '#record-contribution-btn', answer);
    };

    await bob.wait("document.getElementById('toggle-diner-contrib-panel-btn')");
    await assertReadable(bob.ev, 'a diner, unpaid bill', 'I Paid the Restaurant Counter', 'You Owe');
    await assertReadable(alice.ev, 'the organizer, unpaid bill', 'Unfunded Restaurant Bill', 'placeholder');
    console.log('[2/10] Restaurant: Bob reports RM 5, and Alice records the same RM 5 herself...');
    await bob.click('#toggle-diner-contrib-panel-btn');
    await bob.ev("__setValue('diner-payer-amount-input', '5.00'); true");
    await bob.click('#submit-diner-contrib-btn');
    await bob.wait("state.snapshot.pending_contributions.some((p) => p.status === 'pending')");
    let asked = await recordBill('bob', '5.00', false);
    assert(asked.includes('Is this a separate payment?') && asked.includes('Restaurant payment by Bob') && asked.includes('waiting for an answer: RM 5.00'),
      `asks about the waiting report: ${asked}`);
    await settled(alice);
    assert(await funded() === 0, 'saying no records nothing');
    let refused = await send("(f) => ({ kind: 'RecordContribution', participant_id: 'bob', amount_sen: 500, payment_method: 'cash' })");
    assert(refused.status === 409 && refused.body.error === 'possible_double_count', `the server refuses by itself: ${JSON.stringify(refused)}`);
    await answersFit(alice, 'the restaurant answers', ['.confirm-pending-contrib-btn', '.decline-pending-contrib-btn']);
    await screenshot(alice.page, 'restaurant-answers-375');
    await answersFit(bob, 'taking back a restaurant report', ['.cancel-pending-contrib-btn']);
    asked = await clickAndAnswer(alice, '.confirm-pending-contrib-btn', true);
    assert(asked.startsWith('Confirm that Bob paid RM 5.00'), `an ordinary confirm asks the ordinary question: ${asked}`);
    await alice.wait('state.snapshot.funding.total_contributed_sen === 500');

    console.log('[3/10] Restaurant, the other order: recorded by Alice, then reported by Bob...');
    await settled(bob);
    await bob.click('#toggle-diner-contrib-panel-btn');
    assert((await bob.text('#diner-contrib-panel')).includes('RM 5.00 already counted. Report only if this is another payment.'), 'Bob is told before he reports');
    await bob.ev("__setValue('diner-payer-amount-input', '5.00'); true");
    await bob.click('#submit-diner-contrib-btn');
    await alice.wait("document.querySelector('.confirm-pending-contrib-btn')");
    assert((await alice.text('#restaurant-funding-card')).includes('Bob: RM 5.00 already counted. Confirm only if this is another payment.'), 'Alice sees it above the report');
    asked = await clickAndAnswer(alice, '.confirm-pending-contrib-btn', false);
    assert(asked.includes('press Cancel, then use Decline'), `says how to remove it: ${asked}`);
    await settled(alice);
    assert(await funded() === 500, 'saying no counts nothing');
    await clickAndAnswer(alice, '.decline-pending-contrib-btn', true);
    await alice.wait("!document.querySelector('.confirm-pending-contrib-btn')");
    asked = await recordBill('alice', '55.00', true);
    assert(asked === '', `the first payment by someone is not questioned: ${asked}`);
    await alice.wait('state.snapshot.funding.unfunded_sen === 0');

    const owes = async (who) => { await settled(alice); return alice.ev(`0 - state.snapshot.settlement.outstanding_net_balances.find((b) => b.participant_id === '${who}').outstanding_net_balance_sen`); };
    const recordTransfer = async (amount, answer) => {
      await settled(alice);
      await alice.ev(`document.getElementById('transfer-sender-select').value = 'bob'; document.getElementById('transfer-receiver-select').value = 'alice';
        __setValue('transfer-amount-input', '${amount}'); true`);
      return clickAndAnswer(alice, '#record-transfer-btn', answer);
    };
    const reportForm = async (opener, amount) => {
      await settled(bob);
      await bob.click(opener);
      await bob.ev(`(() => { const s = document.getElementById('diner-xfer-receiver-select'); s.value = 'alice';
        s.dispatchEvent(new Event('change', { bubbles: true })); __setValue('diner-xfer-amount-input', '${amount}'); return true; })()`);
    };
    const waitingReport = "state.snapshot.pending_transfers.some((t) => t.sender_id === 'bob' && t.status === 'pending')";

    console.log('[4/10] Between diners: Bob reports RM 5; his button gives way to a waiting message...');
    assert(await owes('bob') === 1500, 'Bob owes RM 15');
    await reportForm('.diner-report-sent-btn', '5.00');
    assert(await bob.ev("!document.querySelector('#diner-report-transfer-form .same-payment-hint')"), 'nothing to warn about yet');
    await bob.click('#submit-diner-transfer-btn');
    await bob.wait(`${waitingReport} && !document.getElementById('diner-report-transfer-form')`);
    assert(await bob.ev("!document.querySelector('.diner-report-sent-btn') && Boolean(document.getElementById('toggle-custom-diner-transfer-btn'))"),
      'the button is gone while the report waits, and another payment can still be reported');
    assert((await bob.text('#toggle-custom-diner-transfer-btn')) === 'Paid another amount?' && !(await bob.text('#diner-personal-settlement-card')).includes("I've Sent Payment"),
      'another payment has its own button, and nothing names a button that is not there');
    assert((await bob.text('.sent-payment-waiting')).includes('RM 5.00 reported. Waiting for Alice.'), 'says what is waiting');
    let said = await card();
    assert(said.includes("Don't send this money again. It counts only after Alice confirms.") && said.includes('Still to pay Alice: RM 10.00') && !said.includes('👉 Pay'),
      `only the rest is asked for: ${said}`);
    await answersFit(bob, 'taking a mistaken report back', ['#diner-personal-settlement-card .cancel-pending-transfer-btn', '#toggle-custom-diner-transfer-btn']);
    await bob.ev("document.getElementById('diner-personal-settlement-card').scrollIntoView({ block: 'center' }); true");
    await screenshot(bob.page, 'sender-waiting-375');
    await size(bob, 1280);
    await screenshot(bob.page, 'sender-waiting-1280');
    await size(bob, 375);
    await clickAndAnswer(bob, '#diner-personal-settlement-card .cancel-pending-transfer-btn', true);
    await bob.wait("document.querySelector('.diner-report-sent-btn')");
    said = await card();
    assert(said.includes('👉 Pay Alice: RM 15.00') && !said.includes('waiting') && !await bob.ev("!!document.querySelector('.refused-payment')"), `a report taken back is no refusal: ${said}`);
    await reportForm('.diner-report-sent-btn', '15.00');
    await bob.click('#submit-diner-transfer-btn');
    await bob.wait(`${waitingReport} && !document.getElementById('diner-report-transfer-form')`);
    said = await card();
    assert(said.includes('RM 15.00 reported. Waiting for Alice.') && !/(Still to p|P)ay Alice/.test(said) && !await bob.ev("!!document.querySelector('.pay-to')"),
      `nothing asks for the money again: ${said}`);
    await clickAndAnswer(bob, '#diner-personal-settlement-card .cancel-pending-transfer-btn', true);
    await bob.wait("document.querySelector('.diner-report-sent-btn')");
    await reportForm('.diner-report-sent-btn', '5.00');
    await bob.click('#submit-diner-transfer-btn');
    await bob.wait(`${waitingReport} && !document.getElementById('diner-report-transfer-form')`);

    console.log('[5/10] Alice records it directly as well: no keeps it single, yes is possible for a separate one...');
    asked = await recordTransfer('5.00', false);
    assert(asked.includes('Bob to Alice') && asked.includes('waiting for an answer: RM 5.00') && asked.includes('can be confirmed instead'), `asks: ${asked}`);
    assert(await owes('bob') === 1500, 'saying no records nothing');
    refused = await send("(f) => ({ kind: 'RecordTransfer', sender_id: 'bob', receiver_id: 'alice', amount_sen: 500, note: null })");
    assert(refused.status === 409 && refused.body.error === 'possible_double_count', `the server refuses by itself: ${JSON.stringify(refused)}`);
    await recordTransfer('5.00', true);
    await alice.wait("state.snapshot.transfers.filter((t) => t.status === 'confirmed').length === 1");
    assert(await owes('bob') === 1000, 'a separate payment is recorded');

    console.log('[6/10] Alice confirms the report: she is asked again, and is told what is already counted...');
    for (const width of [320, 375]) {
      await size(alice, width);
      assert(await alice.ev('document.documentElement.scrollWidth - window.innerWidth') <= 0, `no sideways scrolling at ${width}px`);
    }
    assert((await alice.text('#peer-settlement-card')).includes('Bob: RM 5.00 already counted. Confirm only if this is another payment.'), 'a warning above the report');
    const hint = await alice.ev(`(() => { const e = document.querySelector('#peer-settlement-card .same-payment-hint'); e.scrollIntoView({ block: 'center' });
      const r = e.getBoundingClientRect(); return { left: r.left, right: r.right, scrolls: Boolean(e.closest('table')) }; })()`);
    assert(hint.left >= 0 && hint.right <= 375 && !hint.scrolls, `the warning is fully on screen: ${JSON.stringify(hint)}`);
    await screenshot(alice.page, 'receiver-warning-375');
    await answersFit(alice, "the answers to a friend's report", ['.confirm-pending-transfer-btn', '.decline-pending-transfer-btn']);
    await screenshot(alice.page, 'receiver-answers-375');
    await size(alice, 1280);
    await screenshot(alice.page, 'receiver-answers-1280');
    await assertReadable(alice.ev, 'reports to answer', 'Confirm Received', 'Not Received', 'To Recover', 'Still Owes');
    await size(alice, 375);
    asked = await clickAndAnswer(alice, '.confirm-pending-transfer-btn', false);
    assert(asked.includes('Already counted: RM 5.00') && asked.includes('press Cancel, then use Not Received'), `asks: ${asked}`);
    assert(await owes('bob') === 1000, 'saying no counts nothing');
    await clickAndAnswer(alice, '.confirm-pending-transfer-btn', true);
    await alice.wait("state.snapshot.transfers.filter((t) => t.status === 'confirmed').length === 2");
    assert(await owes('bob') === 500, 'two equal, separate payments are both counted');

    console.log('[7/10] Bob starts another report: he is told what is counted, and his button is back...');
    await reportForm('.diner-report-sent-btn', '5.00');
    await bob.wait("document.querySelector('#diner-report-transfer-form .same-payment-hint')");
    assert((await bob.text('#diner-report-transfer-form .same-payment-hint')).includes('RM 5.00 and RM 5.00 already counted. Report only if this is another payment.'), 'told before reporting');
    for (const width of [320, 375]) {
      await size(bob, width);
      assert(await bob.ev('document.documentElement.scrollWidth - window.innerWidth') <= 0, `no sideways scrolling at ${width}px`);
    }
    await bob.ev("document.getElementById('diner-report-transfer-form').scrollIntoView({ block: 'center' }); true");
    await screenshot(bob.page, 'sender-form-warning-375');

    console.log('[8/10] Alice says it did not arrive: Bob is told in his own card, with her reason as plain text...');
    const refusal = "document.querySelector('#diner-personal-settlement-card .refused-payment')";
    const submit = async () => {
      await bob.click('#submit-diner-transfer-btn');
      await bob.wait(`${waitingReport} && !document.getElementById('diner-report-transfer-form')`);
    };
    const refuse = async (reason) => {
      await settled(alice);
      await alice.ev(`window.prompt = () => ${JSON.stringify(reason)}; true`);
      await clickAndAnswer(alice, '.decline-pending-transfer-btn', true);
      await bob.wait(refusal);
      return (await bob.text('.refused-payment')).replace(/\s+/g, ' ');
    };
    await submit();
    said = await refuse('<img src=x onerror="window.__hacked=1"> not in TNG');
    assert(said.includes('Alice marked your RM 5.00 as not received.') && said.includes('Reason: <img src=x onerror="window.__hacked=1"> not in TNG')
      && said.includes("Don't send it again yet. Check your banking app and ask Alice first."), `what happened and what to do: ${said}`);
    assert(said.includes('RM 5.00 and RM 5.00 already counted. Report it again only if this is another payment.'), `what is counted already: ${said}`);
    assert((await bob.text('#alert-container')).includes("Alice marked your RM 5.00 as not received. Don't send it again yet."), 'and he is told when it arrives');
    assert(await bob.ev("!window.__hacked && !document.querySelector('.refused-payment img')"), 'the reason is text, not HTML');
    said = await card();
    assert(said.includes('You owe Alice: RM 5.00') && !said.includes('👉 Pay') && !await bob.ev("!!document.querySelector('#diner-personal-settlement-card .diner-report-sent-btn')"),
      `nothing asks him to pay at once: ${said}`);
    await answersFit(bob, 'reporting again', ['.report-again-btn']);
    await bob.ev("document.getElementById('diner-personal-settlement-card').scrollIntoView({ block: 'start' }); true");
    await screenshot(bob.page, 'sender-refused-375');
    await size(bob, 1280);
    await screenshot(bob.page, 'sender-refused-1280');
    await size(bob, 375);
    await bob.click('.report-again-btn');
    assert(await bob.ev("document.getElementById('diner-xfer-amount-input').value + document.getElementById('diner-xfer-receiver-select').value") === '5.00alice', 'the form is filled in');
    await submit();
    assert(!await bob.ev(`!!${refusal}`), 'a newer waiting report replaces the refusal');
    // Names have no spaces to break at, or many words.
    for (const name of ['W'.repeat(60), 'Nur Aisyah binti Mohd Kamaruddin Abdullah bin Long']) {
      await size(bob, 320);
      const over = await bob.ev(`(() => { const kept = state.snapshot; const name = ${JSON.stringify(name)};
        state.snapshot = { ...kept, pending_transfers: kept.pending_transfers.map((t) => ({ ...t, receiver_name: name })) };
        updateMealUI(); const over = document.documentElement.scrollWidth - innerWidth; state.snapshot = kept; updateMealUI(); return over; })()`);
      assert(over <= 0, `a long name makes the page ${over}px too wide`);
    }
    await size(bob, 375);
    assert((await refuse('')).includes('No reason was given.') && await bob.ev("document.querySelectorAll('.refused-payment').length") === 1, 'only the latest refusal');

    console.log('[9/10] A newer confirmed payment clears it; a payment taken back is told the same way...');
    await bob.click('.report-again-btn');
    await submit();
    await settled(alice);
    await clickAndAnswer(alice, '.confirm-pending-transfer-btn', true);
    await bob.wait("document.getElementById('diner-personal-settlement-card').innerText.includes('All Settled')");
    assert(!await bob.ev("!!document.querySelector('.refused-payment')"), 'nothing owed, nothing refused');
    await alice.ev("window.prompt = () => 'wrong meal'; true");
    await settled(alice);
    const last = await alice.ev("state.snapshot.transfers.filter((t) => t.status === 'confirmed').at(-1).transfer_id");
    await clickAndAnswer(alice, `.reverse-transfer-btn[data-id="${last}"]`, true);
    await bob.wait(refusal);
    said = (await bob.text('.refused-payment')).replace(/\s+/g, ' ');
    assert(said.includes('Your RM 5.00 to Alice no longer counts. Alice reversed it.') && said.includes('Reason: wrong meal') && said.includes("Don't send it again yet."), `reversed: ${said}`);
    await screenshot(bob.page, 'sender-reversed-375');

    console.log('[10/10] The debt is settled while his last report waits: it can only be removed...');
    await bob.click('.report-again-btn');
    await submit();
    await recordTransfer('5.00', true);
    await alice.wait("state.snapshot.transfers.filter((t) => t.status === 'confirmed').length === 3");
    await alice.ev('window.prompt = () => ""; true');
    assert(await owes('bob') === 0, 'Bob owes nothing');
    asked = await clickAndAnswer(alice, '.confirm-pending-transfer-btn', true);
    assert(asked === '', `no question whose OK cannot work: ${asked}`);
    assert((await alice.text('#alert-container')).includes('only RM 0.00 is left to pay') && (await alice.text('#alert-container')).includes('use Not Received'),
      'says why, and what to do');
    await clickAndAnswer(alice, '.decline-pending-transfer-btn', true);
    await alice.wait("!document.querySelector('.confirm-pending-transfer-btn')");
    assert(await owes('bob') === 0, 'still exactly settled');
    await settled(bob);
    assert(!await bob.ev("!!document.querySelector('.refused-payment')"), 'nothing is owed, so the refused report is only in the list below');

    await assertReadable(alice.ev, 'the organizer at the end', 'Reversed', '↩ Reverse');
    await assertReadable(bob.ev, 'a diner who is done', "You're All Settled!");

    console.log('✅ No double count E2E passed');
  } finally {
    for (const c of chromes) { c.page.close(); c.proc.kill(); }
    server?.proc.kill();
    await new Promise((r) => setTimeout(r, 500));
    await rm(dir, { recursive: true, force: true, maxRetries: 5, retryDelay: 300 }).catch(() => {});
  }
}

main().catch((error) => {
  console.error('❌ No double count E2E failed:', error);
  process.exit(1);
});
