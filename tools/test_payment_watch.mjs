/**
 * Unit tests for the "Confirm Received" buttons in the box that counts TNG payments: who gets one,
 * what is asked first and what is sent.
 *
 * Runs the real functions of settletable/static/app.js in a Node vm context with made-up data.
 * No server or browser is involved. Run: node tools/test_payment_watch.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SOURCE = readFileSync(path.join(REPO_ROOT, 'settletable/static/app.js'), 'utf8');

function slice(startMarker, endMarker) {
  const start = SOURCE.indexOf(startMarker);
  const end = SOURCE.indexOf(endMarker, start);
  assert.ok(start >= 0 && end > start, `app.js markers not found: ${startMarker}`);
  return SOURCE.slice(start, end);
}

const CODE = [
  slice('function formatSen(', '\nfunction formatOcrIssue('),
  slice('function escapeHtml(', '\nfunction extractNotionUuid('),
  slice('const SHOT_HINT', '\n'),
  slice('function samePayments(', '\nfunction pendingWarnings('),
  slice('// Behind "How this works"', '\nfunction renderCheckoutDemoCard('),
].join('\n');

const NAMES = { bob: 'Bob', cara: 'Cara' };
const report = (sender_id, amount_sen, report_id) => ({ report_id, sender_id, receiver_id: 'alice', amount_sen, status: 'pending' });

/** Bob and Cara each owe Alice RM 20.00, and her phone has seen one payment of it. */
function box({ reports = [], transfers = [], watch = {}, answers = [] } = {}) {
  const asked = [];
  const sent = [];
  const buttons = [];
  const watches = [{ amount_sen: 2000, state: 'WATCHING', owing: ['bob', 'cara'], seen: 1, confirmed: 0, to_check: 1, unclear: 0,
    fresh: true, elsewhere: false, ends_at: '2026-12-28T19:00:00+08:00', checked_at: 1, ...watch }];
  const snap = {
    payback_enabled: true, is_organizer: true, finalized: true, revision: 9, pending_transfers: reports, transfers,
    settlement: {
      suggested_transfers: Object.keys(NAMES).map((id) => ({ sender_id: id, receiver_id: 'alice', amount_sen: 2000 })),
      outstanding_net_balances: [{ participant_id: 'alice', name: 'Alice', outstanding_net_balance_sen: 4000 },
        ...Object.entries(NAMES).map(([id, name]) => ({ participant_id: id, name, outstanding_net_balance_sen: -2000 }))],
    },
  };
  const api = vm.runInContext(`${CODE}\n;({ renderPaymentWatch, bindPaymentWatch })`, vm.createContext({
    console, state: { currentUserId: 'alice', mealId: 'm', paymentWatch: { available: true, startable: [], watches, last_check: 'OK' }, watchHelpOpen: null },
    document: { querySelectorAll: (s) => (s === '.watch-confirm-btn' ? buttons : []), getElementById: () => null },
    confirm: (question) => { asked.push(question); return answers.shift() ?? true; },
    apiCall: async (url, method, body) => { sent.push(body); }, fetchSnapshot: async () => {}, showAlert: () => {},
  }));
  const html = api.renderPaymentWatch(snap);
  for (const [, sender, amountSen, reportId] of html.matchAll(/data-sender="([^"]*)" data-amount-sen="(\d+)" (?:data-report="([^"]*)")?/g)) {
    buttons.push({ dataset: { sender, amountSen, ...(reportId && { report: reportId }) }, addEventListener(type, run) { this.press = run; } });
  }
  api.bindPaymentWatch(snap);
  return {
    text: html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' '), who: buttons.map((b) => b.dataset.sender),
    press: async (id) => {
      await buttons.find((b) => b.dataset.sender === id).press();
      return { asked: asked.map((q) => q.split('\n')[0]), sent: sent.map((b) => [b.kind, b.report_id ?? null, b.separate_payment]), full: asked };
    },
  };
}
const TNG = 'Did Bob pay you RM 20.00?';

test('the button of someone who reported this amount answers that report', async () => {
  const page = box({ reports: [report('bob', 500, 'other'), report('bob', 2000, 'same')] });
  assert.deepEqual(page.who, ['bob', 'cara'], 'who says they paid comes first');
  assert.match(page.text, /Confirm Received from Bob \(says they paid\) .*Confirm Received from Cara /);
  const { asked, sent, full } = await page.press('bob');
  assert.deepEqual(asked, [TNG], 'one question');
  assert.match(full[0], /Open TNG and find this payment first\. The count does not say who paid\.\n\nPress OK only if TNG shows Bob's name on it\./);
  assert.deepEqual(sent, [['ConfirmTransfer', 'same', false]]);
});

test('someone without a report is recorded directly', async () => {
  const { asked, sent } = await box().press('bob');
  assert.deepEqual(asked, [TNG]);
  assert.deepEqual(sent, [['RecordTransfer', null, false]]);
});

test('a waiting report of another amount has no button here', () => {
  assert.deepEqual(box({ reports: [report('bob', 500, 'other')] }).who, ['cara']);
});

test('with money already counted, both questions are asked, and each no stops it', async () => {
  const counted = { reports: [report('bob', 2000, 'same')], transfers: [{ sender_id: 'bob', receiver_id: 'alice', amount_sen: 300, status: 'confirmed' }] };
  const yes = await box(counted).press('bob');
  assert.deepEqual(yes.asked, ['Is this a separate payment?', TNG]);
  assert.deepEqual(yes.sent, [['ConfirmTransfer', 'same', true]]);
  assert.deepEqual((await box({ ...counted, answers: [false] }).press('bob')).sent, []);
  assert.deepEqual((await box({ ...counted, answers: [true, false] }).press('bob')).sent, []);
  assert.deepEqual((await box({ reports: counted.reports, answers: [false] }).press('bob')).sent, []);
});

test('no button on an old count, an ended watch, an amount of two meals or with nothing left to check', () => {
  const reports = [report('bob', 2000, 'same')];
  for (const watch of [{ fresh: false }, { state: 'ENDED' }, { elsewhere: true }, { to_check: 0 }]) {
    assert.deepEqual(box({ reports, watch }).who, [], JSON.stringify(watch));
  }
  assert.match(box({ reports, watch: { fresh: false } }).text, /Bob says they paid\./);
});
