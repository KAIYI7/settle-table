/**
 * Unit tests for the place of the KaiPay demo: the restaurant card, and nowhere else.
 *
 * Runs the real rendering functions of settletable/static/app.js in a Node vm context with made-up
 * snapshots, for every simulated state, funding and reader. No server, browser or KaiPay is involved.
 * Run: node tools/test_kaipay_demo_placement.mjs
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
  slice('function simulationHint(', '\nfunction showSimulation('),
  slice('function payButtonId(', '\n/** Ask for the link'),
  slice('function renderFinalizedCalculation(', '\nfunction '),
  slice('function samePayments(', '\n// --- How to pay someone'),
].join('\n');

const STATES = ['NO_PAYMENT_NEEDED', 'NOT_SENT', 'REQUEST_UNKNOWN', 'PENDING', 'AUTHORIZED', 'DECLINED', 'FAILED',
  'CONFLICT', 'UNAVAILABLE', 'UNEXPECTED_STATUS'];
const SILENT = ['NO_PAYMENT_NEEDED', 'NOT_SENT', undefined]; // nothing to say once the bill is funded
const FINAL = ['NO_PAYMENT_NEEDED', 'AUTHORIZED', 'DECLINED', 'FAILED', 'CONFLICT', 'UNEXPECTED_STATUS'];

const PEOPLE = [['ann', 2000], ['bob', 2000], ['cat', 3000]];
const NOT_COUNTED = "Not real money, so it isn't counted here.";

function fundingOf(people, paid) {
  const total = people.reduce((sum, [, sen]) => sum + (sen ?? 0), 0);
  return {
    receipt_total_sen: total, total_contributed_sen: paid, unfunded_sen: total - paid,
    status: paid === 0 ? 'not_funded' : paid < total ? 'partially_funded' : 'fully_funded',
    net_balances: people.map(([id, sen], i) => ({ participant_id: id, participant_name: id, consumption_sen: sen ?? 0,
      contributed_sen: i ? 0 : paid, net_sen: (i ? 0 : paid) - (sen ?? 0), is_active: true })),
  };
}

/** Both cards as the page draws them. `results` maps a person to a state; `me` is the reader, `ann` the organizer. */
function draw({ people = PEOPLE, results = {}, me = 'ann', paid = 0, checkout = true, on = true, inactive = [], names = {},
  busy = [], extra = {}, snapshot = {} } = {}) {
  const state = {
    mealId: 'meal-1', currentUserId: me, isOrganizer: me === 'ann', notionExport: null,
    paymentSimulations: new Map(Object.entries(results).map(([id, value]) => [id, { state: value, exists: value !== 'NOT_SENT', ...extra }])),
    paymentBusy: new Set(busy), paymentLeavingId: null, paymentWaitUntil: new Map(),
  };
  const snap = {
    meal_id: 'meal-1', is_organizer: me === 'ann', current_participant_id: me, finalized: true,
    participants: people.map(([id]) => ({ id, name: names[id] ?? id, organizer: id === 'ann' })),
    inactive_participant_ids: inactive, receipt: { total_sen: fundingOf(people, paid).receipt_total_sen },
    calculation: { consumption: people.filter(([, sen]) => sen !== null).map(([id, sen]) => ({ participant_id: id, sen })) },
    funding: fundingOf(people, paid), contributions: [], pending_contributions: [],
    ...(on ? { payment_simulation_enabled: true, ...(checkout ? { payment_checkout_enabled: true } : {}) } : {}),
    ...snapshot,
  };
  const context = vm.createContext({ state, console });
  const api = vm.runInContext(`${CODE}\n;({ renderFinalizedCalculation, renderRestaurantFundingCard })`, context);
  const card = api.renderRestaurantFundingCard(snap);
  const section = card.match(/\n {6}<section id="kaipay-demo-section"[\s\S]*?<\/section>/)?.[0] ?? null;
  const line = card.match(/<p id="simulated-funding-line"[^>]*>([\s\S]*?)<\/p>/);
  return {
    shares: api.renderFinalizedCalculation(snap), card, section, line: line?.[1] ?? null,
    rows: [...(section ?? '').matchAll(/data-simulation-participant="([^"]*)"/g)].map(m => m[1]),
    actions: [...(section ?? '').matchAll(/data-simulation-action="([^"]*)" data-participant-id="([^"]*)"/g)].map(m => `${m[1]} ${m[2]}`),
    // The card without the demo: this is what no simulated result may change.
    real: card.replace(section ?? '', '').replace(line?.[0] ?? '', ''),
  };
}

test('the demo is in the restaurant card, between the real status and the real payment forms', () => {
  for (const me of ['ann', 'bob']) {
    const page = draw({ me, results: { ann: 'AUTHORIZED', bob: 'AUTHORIZED' } });
    assert.doesNotMatch(page.shares, /simulat|kaipay/i, 'the apportionment table keeps names and shares only');
    const places = ['id="funding-status-badge"', 'id="simulated-funding-line"', 'id="funding-progress-bar-fill"', 'remaining</strong> to cover',
      'id="kaipay-demo-section"', me === 'ann' ? 'Record Restaurant Payment' : 'id="toggle-diner-contrib-panel-btn"'].map(t => page.card.indexOf(t));
    assert.ok(places.every((at, i) => at > (places[i - 1] ?? -1)), `order: ${places}`);
    assert.match(page.section, /<h3 id="kaipay-demo-heading">Demo: pay the restaurant with KaiPay<\/h3>/);
    assert.match(page.section, />Simulation only\. No money moves and the bill stays as it is\. The demo always uses the whole share\.</);
  }
  const waiting = draw({ snapshot: { pending_contributions: [{ report_id: 'r', status: 'pending', participant_id: 'bob',
    participant_name: 'bob', amount_sen: 100, payment_method: 'cash', created_at: 1, created_by: 'bob' }] } }).card;
  assert.ok(waiting.indexOf('Pending Restaurant Payments') < waiting.indexOf('id="kaipay-demo-section"'), 'after the waiting reports');
});

test('each reader sees the rows they may see, with the whole share', () => {
  assert.deepEqual(draw().rows, ['ann', 'bob', 'cat']);
  assert.match(draw().section, /<strong>cat<\/strong> <span class="simulation-share">RM 30\.00<\/span>/);
  for (const paid of [0, 7000]) {
    const results = { ann: 'AUTHORIZED', bob: 'PENDING', cat: 'AUTHORIZED' };
    assert.deepEqual(draw({ me: 'bob', results, paid }).rows, ['bob'], 'a diner sees only their own row');
    assert.equal(draw({ me: 'bob', results, paid }).line, null, 'and nothing of what others did');
  }
  assert.deepEqual(draw({ inactive: ['bob'] }).rows, ['ann', 'cat']);
  assert.equal(draw({ me: 'bob', inactive: ['bob'], results: { bob: 'AUTHORIZED' } }).section, null);
  assert.deepEqual(draw({ people: [['ann', 2000], ['bob', null]] }).rows, ['ann'], 'without an amount there is no row');
  assert.doesNotThrow(() => draw({ snapshot: { calculation: { consumption: null } } }));
  assert.equal(draw({ snapshot: { calculation: { consumption: {} } } }).section, null);
});

test('every state, funding and reader: what is shown and offered', () => {
  // A bill that is open again after a reversal is a partly paid one here. The reversal itself is in the browser test.
  for (const paid of [0, 3000, 7000]) {
    for (const checkout of [true, false]) {
      for (const me of ['ann', 'bob']) {
        for (const value of [...STATES, undefined]) {
          const page = draw({ me, paid, checkout, results: value ? { bob: value } : {} });
          const what = `${paid} ${checkout} ${me} ${value}`;
          const mine = page.actions.filter(a => a.endsWith(' bob')).map(a => a.split(' ')[0]);
          if (paid === 7000) {
            assert.deepEqual(page.rows, SILENT.includes(value) ? [] : ['bob'], what);
            assert.equal(page.section === null, SILENT.includes(value), `${what}: no empty section`);
            assert.deepEqual(mine, SILENT.includes(value) ? [] : ['refresh'], what);
            continue;
          }
          assert.deepEqual(page.rows, me === 'ann' ? ['ann', 'bob', 'cat'] : ['bob'], what);
          const expected = checkout ? (value && !FINAL.includes(value) ? ['pay'] : [])
            : me === 'ann' && (!value || value === 'NOT_SENT') ? ['initiate'] : [];
          assert.deepEqual(mine, [...expected, 'refresh'], what);
        }
      }
    }
  }
});

test('the button says that it is a demo, the old simulation keeps its words', () => {
  assert.match(draw({ results: { bob: 'NOT_SENT' } }).section, />Pay with KaiPay \(demo\)<\/button>/);
  const old = draw({ checkout: false, results: { ann: 'NOT_SENT', bob: 'REQUEST_UNKNOWN' }, extra: { refreshed: true } });
  assert.match(old.section, />Simulate authorization<\/button>/);
  assert.match(old.section, />Retry same simulation<\/button>/);
  const funded = draw({ checkout: false, paid: 7000, results: { ann: 'NOT_SENT', bob: 'REQUEST_UNKNOWN' }, extra: { refreshed: true } });
  assert.deepEqual(funded.actions, ['refresh bob'], 'no retry once the bill is funded');
});

test('no payment is offered next to a status that was not read, or one that has a payment', () => {
  assert.deepEqual(draw().actions.filter(a => !a.startsWith('refresh')), []);
  assert.deepEqual(draw({ results: { bob: 'PENDING' }, extra: { paymentId: 'p' } }).actions, ['refresh ann', 'refresh bob', 'refresh cat']);
  assert.match(draw({ results: { bob: 'NOT_SENT' }, busy: ['bob'] }).section, /data-participant-id="bob" disabled>Pay with KaiPay \(demo\)/);
});

test('while a status is read again, a funded bill keeps its row and its line', () => {
  const page = draw({ paid: 7000, results: { bob: 'AUTHORIZED' }, busy: ['ann', 'bob', 'cat'] });
  assert.deepEqual(page.rows, ['bob']);
  assert.match(page.section, /Checking simulation…/);
  assert.match(page.line, /^Simulated: RM 20\.00 approved/);
});

test("the organizer's line: whole shares of approved people, counted among those who owe a share", () => {
  const line = (options) => draw(options).line;
  assert.equal(line(), null);
  assert.equal(line({ results: { ann: 'DECLINED', bob: 'UNAVAILABLE', cat: 'PENDING' } }), null);
  for (const paid of [0, 3000, 7000]) {
    assert.equal(line({ paid, results: { ann: 'AUTHORIZED', bob: 'DECLINED', cat: 'AUTHORIZED' } }),
      `Simulated: RM 50.00 approved in KaiPay at the last check (2 of 3 people). ${NOT_COUNTED}`);
  }
  assert.equal(line({ results: { ann: 'AUTHORIZED', bob: 'AUTHORIZED', cat: 'AUTHORIZED' } }),
    `Simulated: RM 70.00 approved in KaiPay at the last check (3 of 3 people). ${NOT_COUNTED}`);
  // Dee has no share, Eli is no longer active, Fay's status could not be read, Gus has no amount.
  const people = [...PEOPLE, ['dee', 0], ['eli', 900], ['fay', 500], ['gus', null]];
  assert.equal(line({ people, inactive: ['eli'], results: { ann: 'AUTHORIZED', bob: 'DECLINED', cat: 'AUTHORIZED',
    dee: 'NO_PAYMENT_NEEDED', eli: 'AUTHORIZED', fay: 'UNAVAILABLE', gus: 'AUTHORIZED' } }),
  `Simulated: RM 50.00 approved in KaiPay at the last check (2 of 4 people). ${NOT_COUNTED}`);
  assert.equal(line({ people: [['ann', 2000], ['dee', 0]], results: { ann: 'AUTHORIZED' } }),
    `Simulated: RM 20.00 approved in KaiPay at the last check (1 of 1 person). ${NOT_COUNTED}`);
});

test("the diner's line is about the diner's own share", () => {
  const all = { ann: 'AUTHORIZED', bob: 'AUTHORIZED', cat: 'AUTHORIZED' };
  for (const paid of [0, 7000]) {
    assert.equal(draw({ me: 'cat', paid, results: all }).line, `Simulated: your RM 30.00 was approved in KaiPay. ${NOT_COUNTED}`);
    for (const value of [...STATES.filter(s => s !== 'AUTHORIZED'), undefined]) {
      assert.equal(draw({ me: 'cat', paid, results: value ? { ann: 'AUTHORIZED', cat: value } : { ann: 'AUTHORIZED' } }).line, null, `${value}`);
    }
  }
});

test('no simulated result changes the real card, and without the setting there is no trace of the demo', () => {
  for (const me of ['ann', 'bob']) {
    for (const paid of [0, 3000, 7000]) {
      const off = draw({ me, paid, on: false, results: { ann: 'AUTHORIZED', bob: 'AUTHORIZED' } });
      assert.equal(off.section, null);
      assert.equal(off.line, null);
      assert.doesNotMatch(off.card + off.shares, /simulat|kaipay/i);
      for (const value of [...STATES, undefined]) {
        const page = draw({ me, paid, results: value ? { ann: value, bob: value, cat: value } : {} });
        assert.equal(page.real, off.card, `${me} ${paid} ${value}: badge, progress, balances and forms`);
        assert.equal(page.shares, off.shares, `${me} ${paid} ${value}: shares`);
      }
    }
  }
});

test('a name with HTML in it stays text', () => {
  const page = draw({ names: { bob: '<img src=x onerror=alert(1)>' }, results: { bob: 'DECLINED' } });
  assert.match(page.section, /<strong>&lt;img src=x/);
  assert.doesNotMatch(page.section, /<img/);
});
