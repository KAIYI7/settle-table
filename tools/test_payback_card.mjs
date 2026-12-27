/**
 * Unit tests for what a payer is asked to pay, and for refused payments.
 *
 * Runs the real functions of settletable/static/app.js in a Node vm context with made-up snapshots.
 * No server or browser is involved. Run: node tools/test_payback_card.mjs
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
  slice('function finalShares(', '\n/**'),
  slice('function samePayments(', '\nfunction pendingWarnings('),
  slice('function renderWatchedNotice(', '\nfunction bindPaymentWatch('),
  slice('/** What this person still has to pay', '\nfunction renderPeerSettlementCard('),
  "const PAYBACK_NOTICE = 'NOTICE'; const renderWatchHelp = (id, text) => text; const watchTime = () => 'Sat'; const renderPayTo = (snap, id) => `[details of ${id}]`;",
].join('\n');

const NAMES = { alice: 'Alice', bob: 'Bob', dave: 'Dave' };

/** `me` is the payer; `net` is what each person is owed (negative: owes). Times are plain numbers. */
function meal({ me = 'bob', net = { bob: -2000, alice: 2000 }, suggested = [['alice', 2000]], reports = [], transfers = [], watched = [], unpaid = 0, counter = [], paid = 0 } = {}) {
  const snap = {
    current_participant_id: me, participants: Object.entries(NAMES).map(([id, name]) => ({ id, name })), watched_amounts: watched,
    calculation: { consumption: [{ participant_id: me, sen: 800 }] }, funding: { total_contributed_sen: paid },
    pending_contributions: counter.map(([participant_id, amount_sen]) => ({ participant_id, amount_sen, status: 'pending' })),
    settlement: {
      unfunded_blocker_sen: unpaid,
      suggested_transfers: suggested.map(([receiver_id, amount_sen]) => ({ sender_id: me, receiver_id, amount_sen })),
      outstanding_net_balances: Object.entries(net).map(([id, sen]) => ({ participant_id: id, name: NAMES[id], outstanding_net_balance_sen: sen })),
    },
    pending_transfers: reports.map((r, i) => ({ report_id: `r${i}`, sender_id: me, receiver_id: 'alice', status: 'pending', transfer_id: null, ...r })),
    transfers: transfers.map((t, i) => ({ transfer_id: `t${i}`, sender_id: me, receiver_id: 'alice', status: 'confirmed', ...t })),
  };
  const told = [];
  const api = vm.runInContext(`${CODE}\n;({ myPayments, refusedPayments, renderRefusedPayments, renderMyPayment, noticeRefusals, renderUnpaidBill })`,
    vm.createContext({ state: { currentUserId: me }, console, closePayQr: () => told.push('closed'), showAlert: (text) => told.push(text) }));
  const text = (html) => html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim();
  return {
    note: () => text(api.renderUnpaidBill(snap, me, -net[me])),
    snap, arrives: (before) => { told.length = 0; api.noticeRefusals(before.snap, snap); return [...told]; },
    left: Object.fromEntries(api.myPayments(snap).map((l) => [l.receiver_id, l.left_sen])),
    refused: Array.from(api.refusedPayments(snap), (r) => r.amount_sen),
    cards: text(api.renderRefusedPayments(snap)), html: api.renderRefusedPayments(snap),
    line: (receiver, named = false) => text(api.renderMyPayment(snap, api.myPayments(snap).find((l) => l.receiver_id === receiver), NAMES[receiver], named)),
  };
}
const declined = (amount_sen, created_at, resolved_at, more = {}) => ({ amount_sen, created_at, resolved_at, status: 'declined', resolved_by: 'alice', rejection_reason: null, ...more });

test('amounts have one format, and what the page writes can be typed back', () => {
  const { formatSen, parseSen } = vm.runInNewContext(`${slice('function formatSen(', '\nfunction formatOcrIssue(')}
    ${slice('function parseSen(', '\nfunction ')};({ formatSen, parseSen })`);
  for (const [sen, text] of [[0, 'RM 0.00'], [-0, 'RM 0.00'], [5, 'RM 0.05'], [-3200, '-RM 32.00'], [99999, 'RM 999.99'], [100000, 'RM 1,000.00'],
    [1234567, 'RM 12,345.67'], [-1234567, '-RM 12,345.67'], [1000000000, 'RM 10,000,000.00']]) {
    assert.equal(formatSen(sen), text);
    assert.equal(parseSen(text, true), sen === 0 ? 0 : sen, text);
  }
  assert.equal(formatSen(null), 'RM 0.00');
  for (const wrong of ['12,50', '1,2345', ',100', '1,,000', '1.000,00', '1000,000']) assert.throws(() => parseSen(wrong), /Invalid price/, wrong);
});

test('reported money is taken off what is still to pay', () => {
  assert.deepEqual(meal().left, { alice: 2000 });
  assert.deepEqual(meal({ reports: [{ amount_sen: 500, created_at: 1 }, { amount_sen: 300, created_at: 2 }] }).left, { alice: 1200 });
  assert.deepEqual(meal({ reports: [{ amount_sen: 2000, created_at: 1 }] }).left, { alice: 0 });
});

test('an unpaid restaurant bill: only money that is really still open is called open', () => {
  const page = (more) => meal({ net: { bob: -800, alice: 2200 }, suggested: [], unpaid: 3400, paid: 3000, ...more }).note();
  const LATER = "RM 34.00 of the restaurant bill isn't paid yet. When someone pays your share for you, this page shows whom to pay back.";
  assert.equal(page({}), `Your share is RM 8.00. ${LATER}`);
  assert.equal(page({ paid: 0 }), 'Your share is RM 8.00. Nobody has paid the restaurant yet. When someone pays your share for you, this page shows whom to pay back.');
  assert.equal(page({ suggested: [['alice', 600]] }), `Another RM 2.00 of your share is still open. ${LATER}`);
  assert.equal(page({ net: { bob: -300, alice: 2200 } }), `RM 3.00 of your share is still open. ${LATER}`);
  for (const none of [{ suggested: [['alice', 800]] }, { unpaid: 0 }, { suggested: [['alice', 600]], reports: [{ amount_sen: 800, created_at: 1 }] },
    { reports: [{ amount_sen: 800, created_at: 1 }] }]) assert.equal(page(none), '');
  assert.equal(page({ reports: [{ amount_sen: 500, created_at: 1 }] }), `Another RM 3.00 of your share is still open. ${LATER}`);
  assert.equal(page({ counter: [['bob', 800]] }), "Your share is RM 8.00. Your RM 8.00 payment to the restaurant is waiting for the organizer. Don't pay it again.");
  assert.equal(page({ counter: [['bob', 300], ['dave', 800]] }), "Your share is RM 8.00. Your RM 3.00 payment to the restaurant is waiting for the organizer. Don't pay that part again.");
  assert.equal(page({ counter: [['dave', 800]] }), 'Your share is RM 8.00. A payment to the restaurant is waiting for the organizer. If it covers your share too, this page then shows whom to pay back.');
});

test('a report waiting for somebody the suggestions no longer name still counts', () => {
  const page = meal({ reports: [{ amount_sen: 800, created_at: 1, receiver_id: 'dave' }], watched: [{ receiver_id: 'alice', amount_sen: 2000, ends_at: 1 }] });
  assert.deepEqual(page.left, { alice: 1200, dave: 0 });
  assert.match(page.line('alice'), /Pay Alice : RM 12\.00/);
  assert.doesNotMatch(page.line('alice'), /Pay the full/, 'one amount, not two');
  assert.match(page.line('alice', true), /Pay Alice : RM 12\.00/, 'also where the row names another amount');
  assert.match(page.line('dave'), /RM 8\.00 reported\. Waiting for Dave\. Don't send this money again\. It counts only after Dave confirms\./);
  assert.doesNotMatch(meal().line('alice', true), /RM/, 'the row above already says it');
});

test('a partly paid restaurant bill: a report elsewhere does not hide what can be paid now', () => {
  const page = meal({ net: { bob: -2000, alice: 800, dave: 0 }, suggested: [['alice', 800]], reports: [{ amount_sen: 800, created_at: 1, receiver_id: 'dave' }] });
  assert.deepEqual(page.left, { alice: 800, dave: 0 });
});

test('a refusal says what was marked, why, and what is already counted', () => {
  const page = meal({ net: { bob: -1500, alice: 1500 }, suggested: [['alice', 1500]],
    reports: [declined(500, 1, 3, { rejection_reason: '<b>already counted</b>' })], transfers: [{ amount_sen: 500, created_at: 2 }] });
  assert.match(page.cards, /Alice marked your RM 5\.00 as not received\. Reason: &lt;b&gt;already counted&lt;\/b&gt;/);
  assert.match(page.cards, /RM 5\.00 already counted\. Report it again only if this is another payment\./);
  assert.match(page.cards, /Don't send it again yet\. Check your banking app and ask Alice first\./);
  assert.match(meal({ reports: [declined(500, 1, 3, { resolved_by: 'dave' })] }).cards, /Dave marked your RM 5\.00 to Alice as not received\..*ask Dave first/);
  assert.match(meal({ reports: [declined(500, 1, 3)] }).line('alice'), /You owe Alice : RM 20\.00/, 'nobody is told to pay at once');
});

test('a newer report or record answers a refusal, an older one does not', () => {
  const old = declined(500, 1, 5);
  assert.deepEqual(meal({ reports: [old] }).refused, [500]);
  for (const [status, answers] of [['pending', true], ['confirmed', true], ['declined', true], ['cancelled', false]]) {
    const refused = meal({ reports: [old, { amount_sen: 500, created_at: 6, status, resolved_at: 7, resolved_by: 'alice' }] }).refused;
    assert.equal(refused.length, status === 'declined' ? 1 : answers ? 0 : 1, status);
  }
  assert.deepEqual(meal({ reports: [old, { amount_sen: 500, created_at: 4 }] }).refused, [500], 'sent before the refusal');
  assert.deepEqual(meal({ reports: [old, { amount_sen: 500, created_at: 4, status: 'confirmed', transfer_id: 't0' }],
    transfers: [{ amount_sen: 500, created_at: 9 }] }).refused, [500], 'sent before, confirmed after');
  assert.deepEqual(meal({ reports: [old], transfers: [{ amount_sen: 500, created_at: 6 }] }).refused, [], 'recorded by the organizer');
  assert.deepEqual(meal({ reports: [old, { amount_sen: 500, created_at: 6, receiver_id: 'dave' }] }).refused, [500], 'paid to somebody else');
});

test('several refusals: one report answers its own amount', () => {
  const two = [declined(500, 1, 5), declined(1000, 2, 6)];
  const report = (amount_sen) => meal({ reports: [...two, { amount_sen, created_at: 7 }] });
  assert.deepEqual(meal({ reports: two }).refused, [1000, 500]);
  assert.deepEqual(report(500).refused, [1000]);
  assert.match(report(500).line('alice'), /You still owe Alice : RM 15\.00/, 'the other amount is still disputed');
  assert.deepEqual(report(1500).refused, [], 'both in one report');
  assert.deepEqual(report(700).refused, [500], 'a part answers the refusal it can be a part of');
  const capped = [declined(1000, 1, 5), declined(500, 2, 6), { amount_sen: 800, created_at: 7 }];
  assert.deepEqual(meal({ net: { bob: -800, alice: 800 }, suggested: [['alice', 800]], reports: capped }).refused, [500], 'also when it is the older one');
});

test('a refusal that arrives is said, and closes any open QR code: another amount can grow by it', () => {
  const waiting = { amount_sen: 800, created_at: 1, receiver_id: 'dave' };
  const before = meal({ reports: [waiting] });
  const after = meal({ reports: [{ ...waiting, status: 'declined', resolved_at: 2, resolved_by: 'dave' }] });
  assert.deepEqual([before.left.alice, after.left.alice], [1200, 2000]);
  assert.deepEqual(after.arrives(before), ['closed', "Dave marked your RM 8.00 as not received. Don't send it again yet."]);
  assert.deepEqual(after.arrives(after), [], 'only once');
});

test('nothing owed, nothing refused; a reversal names who did it', () => {
  assert.deepEqual(meal({ net: { bob: 0, alice: 0 }, suggested: [], reports: [declined(500, 1, 5)] }).refused, []);
  const reversed = { amount_sen: 500, created_at: 1, status: 'reversed', reversed_at: 5, reversed_by: 'dave', reversal_reason: 'wrong meal' };
  assert.match(meal({ transfers: [reversed] }).cards, /Your RM 5\.00 to Alice no longer counts\. Dave reversed it\. Reason: wrong meal .*ask Dave first/);
  assert.match(meal({ transfers: [{ ...reversed, reversed_by: 'bob' }] }).cards, /You reversed it\..*ask Alice first/, 'nobody is told to ask themselves');
  assert.deepEqual(meal({ transfers: [reversed, { amount_sen: 500, created_at: 6 }] }).refused, []);
});
