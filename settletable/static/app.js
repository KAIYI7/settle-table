/**
 * SettleTable Mobile-Friendly Single-Page Application
 * Zero external dependencies, pure vanilla ES2022.
 */

// --- Global Utilities & State ---
const state = {
  mealId: null,
  snapshot: null,
  currentUserId: null,
  isOrganizer: false,
  loading: false,
  pollTimer: null,
  pollSeq: 0,
  mutationActive: false,
  allocationConflictPending: false,
  issuedTokens: {},
  ocrCandidate: null,
  localPhotoUrl: null,
  photoModalZoom: 1,
  photoModalPan: { x: 0, y: 0 },
  photoModalDragging: false,
  photoModalDragStart: { x: 0, y: 0 },
  photoModalTrigger: null,
  notionParentId: '',
  notionToken: '',
  notionExport: null,
  notionPollTimer: null,
  paymentSimulations: new Map(),
  paymentBusy: new Set(),
  paymentReadSeq: new Map(),
  paymentTimers: new Map(),
  paymentEpoch: 0,
  paymentLeavingId: null, // the share whose KaiPay page is being opened
  paymentWaitUntil: new Map(), // share to the time KaiPay's page may be asked for again
  watchHelpOpen: null, // the open "How this works" text
  paymentReturn: null, // the meal and reference this tab just came back from KaiPay with
  checkoutDemo: null,
  checkoutDemoBusy: false,
  checkoutDemoTimers: [],
  checkoutDemoSeq: 0,
  checkoutDemoEpoch: 0,
  checkoutDemoRereadPending: null,
  checkoutDemoTail: false,
  checkoutDemoTailTimer: null,
  paymentWatch: null, // payback mode: the counts of TNG payments
  paymentWatchBusy: false,
  paymentWatchAgain: false,
  paymentWatchTimer: null,
  paymentWatchEpoch: 0,
  allocationTargetId: null,
  expandedHybridItemIds: new Set(),
  activeMobileSheetItemId: null,
  editingReceiptItemId: null,
  selectedSplitDiners: new Map(),
  publicConfig: null,
  turnstileWidgetId: undefined,
  emergencyRecoveryUrl: null,
  emergencyRecoveryMealId: null,
  account: null,
  credentialConflict: false,
  payForm: null,
  payNotice: '', // '' | 'offline' | 'ended': whether payment details on screen can be trusted
  payFreshAt: 0,
  transferForm: null, // the "I've Sent Payment" form, kept here so a poll's redraw does not empty it
  shotEdit: null,     // a transfer screenshot the sender has chosen but not yet attached
  shotRemoving: new Set(),
};

// The allocation sheet is rebuilt on each snapshot, so retain descriptors rather
// than references to DOM nodes that will be replaced.
let sheetTrigger = null;
const sheetFocusableSelector = 'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';
function focusDescriptor(element) {
  if (!element) return null;
  return ['data-action', 'data-item', 'data-target', 'data-frac', 'data-step', 'id']
    .map(name => [name, element.getAttribute(name)]);
}
function findDescribedElement(root, descriptor) {
  if (!descriptor) return null;
  return [...root.querySelectorAll(sheetFocusableSelector)].find(el =>
    descriptor.every(([name, value]) => el.getAttribute(name) === value));
}
function sheetFocusables(sheet) {
  return [...sheet.querySelectorAll(sheetFocusableSelector)].filter(el => el.getClientRects().length);
}
function closeMobileSheet() {
  state.activeMobileSheetItemId = null;
  updateMealUI();
}

// --- Fullscreen / Zoom Receipt Photo Modal Controller ---
let receiptModalInitialized = false;

function openReceiptModal(src, triggerEl) {
  if (!src) return;
  state.photoModalTrigger = triggerEl || document.activeElement;
  state.photoModalZoom = 1;
  state.photoModalPan = { x: 0, y: 0 };
  state.photoModalDragging = false;

  const modal = document.getElementById('receipt-modal');
  const img = document.getElementById('receipt-modal-img');
  const zoomLevel = document.getElementById('receipt-zoom-level');
  const closeBtn = document.getElementById('receipt-modal-close');

  if (modal && img) {
    img.src = src;
    img.style.transform = 'translate(0px, 0px) scale(1)';
    if (zoomLevel) zoomLevel.textContent = '100%';
    modal.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    if (closeBtn) closeBtn.focus();
  }
}

function closeReceiptModal() {
  const modal = document.getElementById('receipt-modal');
  if (!modal || modal.style.display === 'none') return;
  modal.style.display = 'none';
  document.body.style.overflow = '';
  state.photoModalDragging = false;

  if (state.photoModalTrigger && typeof state.photoModalTrigger.focus === 'function') {
    state.photoModalTrigger.focus();
  }
  state.photoModalTrigger = null;
}

function updateReceiptModalTransform() {
  const img = document.getElementById('receipt-modal-img');
  const zoomLevel = document.getElementById('receipt-zoom-level');
  if (img) {
    img.style.transform = `translate(${state.photoModalPan.x}px, ${state.photoModalPan.y}px) scale(${state.photoModalZoom})`;
  }
  if (zoomLevel) {
    zoomLevel.textContent = `${Math.round(state.photoModalZoom * 100)}%`;
  }
}

function zoomReceiptModal(factor, reset = false) {
  if (reset) {
    state.photoModalZoom = 1;
    state.photoModalPan = { x: 0, y: 0 };
  } else {
    state.photoModalZoom = Math.min(4.0, Math.max(0.5, state.photoModalZoom * factor));
  }
  updateReceiptModalTransform();
}

function initReceiptModalEvents() {
  if (receiptModalInitialized) return;
  receiptModalInitialized = true;

  const modal = document.getElementById('receipt-modal');
  const backdrop = document.getElementById('receipt-modal-backdrop');
  const closeBtn = document.getElementById('receipt-modal-close');
  const zoomIn = document.getElementById('receipt-zoom-in');
  const zoomOut = document.getElementById('receipt-zoom-out');
  const zoomReset = document.getElementById('receipt-zoom-reset');
  const viewport = document.getElementById('receipt-modal-viewport');

  if (closeBtn) closeBtn.addEventListener('click', closeReceiptModal);
  if (backdrop) backdrop.addEventListener('click', closeReceiptModal);
  if (zoomIn) zoomIn.addEventListener('click', () => zoomReceiptModal(1.25));
  if (zoomOut) zoomOut.addEventListener('click', () => zoomReceiptModal(0.8));
  if (zoomReset) zoomReset.addEventListener('click', () => zoomReceiptModal(1, true));

  if (viewport) {
    // Wheel zoom
    viewport.addEventListener('wheel', (e) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.15 : 0.85;
      zoomReceiptModal(factor);
    }, { passive: false });

    // Mouse drag pan
    viewport.addEventListener('mousedown', (e) => {
      if (e.target.closest('button')) return;
      e.preventDefault();
      state.photoModalDragging = true;
      state.photoModalDragStart = {
        x: e.clientX - state.photoModalPan.x,
        y: e.clientY - state.photoModalPan.y,
      };
      viewport.classList.add('is-dragging');
    });

    window.addEventListener('mousemove', (e) => {
      if (!state.photoModalDragging) return;
      state.photoModalPan = {
        x: e.clientX - state.photoModalDragStart.x,
        y: e.clientY - state.photoModalDragStart.y,
      };
      updateReceiptModalTransform();
    });

    window.addEventListener('mouseup', () => {
      if (state.photoModalDragging) {
        state.photoModalDragging = false;
        if (viewport) viewport.classList.remove('is-dragging');
      }
    });

    // Touch support for mobile pan
    viewport.addEventListener('touchstart', (e) => {
      if (e.touches && e.touches.length === 1) {
        state.photoModalDragging = true;
        state.photoModalDragStart = {
          x: e.touches[0].clientX - state.photoModalPan.x,
          y: e.touches[0].clientY - state.photoModalPan.y,
        };
      }
    }, { passive: true });

    viewport.addEventListener('touchmove', (e) => {
      if (!state.photoModalDragging || !e.touches || e.touches.length !== 1) return;
      e.preventDefault();
      state.photoModalPan = {
        x: e.touches[0].clientX - state.photoModalDragStart.x,
        y: e.touches[0].clientY - state.photoModalDragStart.y,
      };
      updateReceiptModalTransform();
    }, { passive: false });

    viewport.addEventListener('touchend', () => {
      state.photoModalDragging = false;
    });
  }

  // Escape key listener
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && modal && modal.style.display !== 'none') {
      closeReceiptModal();
    }
  });
}

function freshReceiptItemId(items, adjustments) {
  const occupied = new Set([...items, ...adjustments].map(source => source.id));
  let id;
  do { id = `item-${crypto.randomUUID()}`; } while (occupied.has(id));
  return id;
}

function gcd(a, b) {
  a = Math.abs(a);
  b = Math.abs(b);
  while (b) {
    const t = b;
    b = a % b;
    a = t;
  }
  return a || 1;
}

function makeReducedFraction(num, den) {
  if (den === 0) return 0;
  if (num % den === 0) {
    return num / den;
  }
  const g = gcd(num, den);
  return [num / g, den / g];
}

function toRat(q) {
  if (Array.isArray(q)) {
    return [q[0], q[1] || 1];
  }
  const n = parseInt(q, 10) || 0;
  return [n, 1];
}

function addFractions(q1, q2) {
  const [n1, d1] = toRat(q1);
  const [n2, d2] = toRat(q2);
  const num = n1 * d2 + n2 * d1;
  const den = d1 * d2;
  return makeReducedFraction(num, den);
}

function subtractFractions(q1, q2) {
  const [n1, d1] = toRat(q1);
  const [n2, d2] = toRat(q2);
  const num = n1 * d2 - n2 * d1;
  const den = d1 * d2;
  if (num <= 0) return 0;
  return makeReducedFraction(num, den);
}

function ratToNum(q) {
  if (Array.isArray(q)) {
    return q[1] ? q[0] / q[1] : 0;
  }
  return typeof q === 'number' ? q : 0;
}

function formatRat(q) {
  if (Array.isArray(q)) {
    if (q[1] === 1) return `${q[0]}`;
    if (q[0] === 1 && q[1] === 2) return '½';
    if (q[0] === 1 && q[1] === 3) return '⅓';
    if (q[0] === 2 && q[1] === 3) return '⅔';
    if (q[0] === 1 && q[1] === 4) return '¼';
    if (q[0] === 3 && q[1] === 4) return '¾';
    return `${q[0]}/${q[1]}`;
  }
  return `${q}`;
}

// Pure-JS SHA-256 for synchronous tie-breaking matching Python hashlib.sha256
function sha256Hex(ascii) {
  function rightRotate(value, amount) {
    return (value >>> amount) | (value << (32 - amount));
  }
  const words = [];
  const asciiBitLength = ascii.length * 8;
  let hash = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
  ];
  const k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ];

  for (let i = 0; i < ascii.length; i++) {
    words[i >> 2] |= (ascii.charCodeAt(i) & 0xff) << (24 - (i % 4) * 8);
  }
  words[asciiBitLength >> 5] |= 0x80 << (24 - (asciiBitLength % 32));
  words[(((asciiBitLength + 64) >> 9) << 4) + 15] = asciiBitLength;

  for (let i = 0; i < words.length; i += 16) {
    const w = [];
    for (let j = 0; j < 16; j++) w[j] = words[i + j] || 0;
    for (let j = 16; j < 64; j++) {
      const s0 = rightRotate(w[j - 15], 7) ^ rightRotate(w[j - 15], 18) ^ (w[j - 15] >>> 3);
      const s1 = rightRotate(w[j - 2], 17) ^ rightRotate(w[j - 2], 19) ^ (w[j - 2] >>> 10);
      w[j] = (w[j - 16] + s0 + w[j - 7] + s1) | 0;
    }

    let [a, b, c, d, e, f, g, h] = hash;
    for (let j = 0; j < 64; j++) {
      const s1 = rightRotate(e, 6) ^ rightRotate(e, 11) ^ rightRotate(e, 25);
      const ch = (e & f) ^ ((~e) & g);
      const temp1 = (h + s1 + ch + k[j] + w[j]) | 0;
      const s0 = rightRotate(a, 2) ^ rightRotate(a, 13) ^ rightRotate(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (s0 + maj) | 0;

      h = g;
      g = f;
      f = e;
      e = (d + temp1) | 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + temp2) | 0;
    }

    hash[0] = (hash[0] + a) | 0;
    hash[1] = (hash[1] + b) | 0;
    hash[2] = (hash[2] + c) | 0;
    hash[3] = (hash[3] + d) | 0;
    hash[4] = (hash[4] + e) | 0;
    hash[5] = (hash[5] + f) | 0;
    hash[6] = (hash[6] + g) | 0;
    hash[7] = (hash[7] + h) | 0;
  }

  let result = '';
  for (let i = 0; i < 8; i++) {
    for (let j = 3; j >= 0; j--) {
      const b = (hash[i] >> (j * 8)) & 0xff;
      result += (b < 16 ? '0' : '') + b.toString(16);
    }
  }
  return result;
}

/**
 * Apportions an item's base amount (lineSen) deterministically among claimants
 * using the Largest Remainder (Hamilton-Hare) method with SHA-256 tie-breaker,
 * exactly matching the backend calculator (_apportion in calculation.py).
 */
function apportionItemBase(lineSen, claims, itemId, itemTotalQty) {
  const result = new Map();
  if (!lineSen || lineSen <= 0) {
    if (Array.isArray(claims)) {
      for (const c of claims) result.set(c.participant_id, 0);
    }
    return result;
  }

  const [totN, totD] = toRat(itemTotalQty);
  const totalQtyRat = { n: BigInt(totN), d: BigInt(totD) };
  if (totalQtyRat.n <= 0n) return result;

  let sumClaimed = { n: 0n, d: 1n };
  const participants = [];
  if (Array.isArray(claims)) {
    for (const c of claims) {
      const [n, d] = toRat(c.quantity);
      if (n > 0) {
        const weight = { n: BigInt(n), d: BigInt(d) };
        participants.push({ id: c.participant_id, weight });
        const num = sumClaimed.n * weight.d + weight.n * sumClaimed.d;
        const den = sumClaimed.d * weight.d;
        sumClaimed = { n: num, d: den };
      } else {
        result.set(c.participant_id, 0);
      }
    }
  }

  if (participants.length === 0) {
    return result;
  }

  const unassignedNum = totalQtyRat.n * sumClaimed.d - sumClaimed.n * totalQtyRat.d;
  const unassignedDen = totalQtyRat.d * sumClaimed.d;

  const weights = [...participants];
  if (unassignedNum > 0n) {
    weights.push({ id: '__unassigned__', weight: { n: unassignedNum, d: unassignedDen } });
  }

  const quotas = [];
  let floorSum = 0;
  for (const w of weights) {
    const num = BigInt(lineSen) * w.weight.n * totalQtyRat.d;
    const den = w.weight.d * totalQtyRat.n;
    const floor = Number(num / den);
    const remNum = num % den;
    floorSum += floor;
    quotas.push({
      id: w.id,
      floor,
      remNum,
      remDen: den,
      hash: sha256Hex(JSON.stringify(['tabwise-apportion-v1', itemId, w.id]))
    });
  }

  const remainderCents = lineSen - floorSum;
  quotas.sort((a, b) => {
    const crossA = a.remNum * b.remDen;
    const crossB = b.remNum * a.remDen;
    if (crossA > crossB) return -1;
    if (crossA < crossB) return 1;
    if (a.hash < b.hash) return -1;
    if (a.hash > b.hash) return 1;
    return a.id < b.id ? -1 : 1;
  });

  for (let i = 0; i < remainderCents && i < quotas.length; i++) {
    quotas[i].floor += 1;
  }

  for (const q of quotas) {
    if (q.id !== '__unassigned__') {
      result.set(q.id, q.floor);
    }
  }
  return result;
}

function formatSen(sen) {
  if (sen === null || sen === undefined) return 'RM 0.00';
  const [whole, cents] = (Math.abs(Number(sen)) / 100).toFixed(2).split('.');
  return `${Number(sen) < 0 ? '-' : ''}RM ${whole.replace(/\B(?=(\d{3})+$)/g, ',')}.${cents}`;
}

function formatOcrIssue(issue, cand) {
  if (issue === 'candidate_receipt_mismatch') {
    const printedTotal = cand && cand.total_sen != null ? formatSen(cand.total_sen) : 'unknown';
    const adjSum = ((cand && cand.adjustments) || []).reduce((acc, a) => acc + (a.amount_sen || 0), 0);
    const computedTotal = ((cand && cand.subtotal_sen) || 0) + adjSum;
    const diff = cand && cand.discrepancy_sen != null ? formatSen(Math.abs(cand.discrepancy_sen)) : '0';
    return `Charges mismatch: Sum of extracted items + adjustments (${formatSen(computedTotal)}) does not reconcile with printed bill total (${printedTotal}) [Discrepancy: ${diff}]. Please verify items or adjustments.`;
  }
  if (issue === 'low_confidence') return 'Low scan confidence (< 85%). Please verify item names and prices carefully.';
  if (issue === 'unidentified_items') return 'Some item descriptions could not be clearly identified.';
  if (issue === 'missing_items') return 'No receipt items recognized from photo.';
  if (issue === 'missing_receipt_total') return 'Printed total could not be determined.';
  if (issue === 'invalid_rounding_adjustment') return 'Extracted rounding adjustment exceeds standard BNM 5-sen guidelines.';
  return issue;
}

function parseSen(input, allowNegative = false) {
  if (typeof input !== 'string') {
    throw new Error('Price must be a string');
  }
  let s = input.trim();
  let isNegative = false;
  if (s.startsWith('-')) {
    isNegative = true;
    s = s.slice(1).trim();
  }
  if (s.toUpperCase().startsWith('RM')) {
    s = s.slice(2).trim();
  }
  if (s.startsWith('-')) {
    isNegative = true;
    s = s.slice(1).trim();
  }
  // Commas only where the page itself writes them, so "12,50" stays an error.
  if (/^[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,2})?$/.test(s)) s = s.replace(/,/g, '');
  if (!s || !/^[0-9]+(?:\.[0-9]{1,2})?$/.test(s)) {
    throw new Error(`Invalid price '${input}'. Enter an amount like 12.50 or RM 12.50`);
  }
  if (isNegative && !allowNegative) {
    throw new Error(`Negative amount not allowed for '${input}'`);
  }
  const parts = s.split('.');
  const whole = parseInt(parts[0], 10);
  const fracStr = (parts[1] || '').padEnd(2, '0');
  const frac = parseInt(fracStr, 10);
  const totalSen = whole * 100 + frac;
  if (totalSen < 0 || totalSen > 1_000_000_000) {
    throw new Error('Price out of bounds: maximum RM 10,000,000.00');
  }
  return isNegative ? -totalSen : totalSen;
}

function escapeHtml(str) {
  if (str === null || str === undefined) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function extractNotionUuid(val) {
  if (!val || typeof val !== 'string') return null;
  const trimmed = val.trim();
  const hyphenMatch = trimmed.match(/\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b/);
  if (hyphenMatch) return hyphenMatch[1].toLowerCase();

  const hexMatch = trimmed.match(/([0-9a-fA-F]{32})/);
  if (hexMatch) {
    const h = hexMatch[1].toLowerCase();
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20, 32)}`;
  }
  return null;
}

let alertTimer = null;
let alertKeyHandler = null;

function syncHeaderHeight() {
  const header = document.querySelector('.app-header');
  if (header) {
    const height = Math.ceil(header.getBoundingClientRect().height);
    if (height > 0) {
      document.documentElement.style.setProperty('--app-header-height', `${height}px`);
    }
  }
}

function syncAlertContainerPlacement() {
  const container = document.getElementById('alert-container');
  const hasBottomSheet = Boolean(state?.activeMobileSheetItemId && window.innerWidth < 768);
  if (container) {
    container.classList.toggle('alert-container-top', hasBottomSheet);
  }
  document.body.classList.toggle('has-bottom-sheet', hasBottomSheet);
}

function dismissAlert() {
  if (alertTimer) {
    clearTimeout(alertTimer);
    alertTimer = null;
  }
  if (alertKeyHandler) {
    window.removeEventListener('keydown', alertKeyHandler);
    alertKeyHandler = null;
  }
  const container = document.getElementById('alert-container');
  if (container) {
    container.innerHTML = '';
  }
  syncAlertContainerPlacement();
}

/**
 * Smoothly scrolls the viewport to a target workflow section and sets focus
 * for keyboard and assistive-technology users without duplicate scroll jumps.
 * Clears the sticky header via CSS scroll-margin-top.
 * Respects prefers-reduced-motion.
 *
 * @param {string|HTMLElement} target - Section ID or element to scroll into view
 * @param {string|HTMLElement} [focusTarget] - Specific element to focus
 */
function navigateToWorkflowSection(target, focusTarget = null) {
  const elem = typeof target === 'string' ? document.getElementById(target) : target;
  if (!elem) return;

  const prefersReduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const behavior = prefersReduced ? 'auto' : 'smooth';

  elem.scrollIntoView({ behavior, block: 'start' });

  // Programmatic focus management
  let toFocus = null;
  if (focusTarget) {
    toFocus = typeof focusTarget === 'string' ? document.getElementById(focusTarget) : focusTarget;
  }
  if (!toFocus) {
    toFocus = elem.querySelector('[tabindex="-1"], input:not([disabled]), button:not([disabled]), h3, .card-title') || elem;
  }

  if (toFocus && typeof toFocus.focus === 'function') {
    if (!toFocus.hasAttribute('tabindex') && !['INPUT', 'BUTTON', 'A', 'SELECT', 'TEXTAREA'].includes(toFocus.tagName)) {
      toFocus.setAttribute('tabindex', '-1');
    }
    try {
      toFocus.focus({ preventScroll: true });
    } catch {
      toFocus.focus();
    }
  }
}

/**
 * Determines the next workflow destination from the authoritative refreshed snapshot
 * after a successful Approve & Seal Receipt action:
 * - If any paid items still need allocation, navigate to Item Allocation.
 * - Complimentary RM0.00 items are ignored when determining allocation completeness.
 * - If all paid items are fully allocated and finalization is available, navigate to Seal & Finalize Meal.
 * - If other blocking issues exist, navigate to and highlight the actionable warning.
 */
function navigateAfterReceiptReview() {
  const snap = state.snapshot;
  if (!snap) return;

  const receipt = snap.receipt;
  const items = receipt?.items || [];
  const issues = snap.issues || [];
  const reviewConfirmed = Boolean(snap.review);

  // 1. Paid items allocation check (complimentary RM0.00 items are ignored)
  const paidItems = items.filter(it => it.line_sen > 0);
  const hasUnallocatedPaidItem = paidItems.some(it => {
    const claims = (snap.claims || []).filter(c => c.item_id === it.id && c.financial_revision === snap.financial_revision);
    const totalClaimedRat = claims.reduce((acc, c) => addFractions(acc, c.quantity), 0);
    const totalClaimed = ratToNum(totalClaimedRat);
    const itemTotalQty = ratToNum(it.quantity);
    return Math.abs(totalClaimed - itemTotalQty) >= 0.0001;
  });

  const hasClaimIssues = issues.includes('incomplete_quantity') || issues.includes('pending_claim');
  const needsAllocation = (paidItems.length > 0 && hasUnallocatedPaidItem) || hasClaimIssues;

  if (needsAllocation) {
    navigateToWorkflowSection('allocation-section', 'allocation-heading');
    return;
  }

  // 2. All paid items are allocated (or receipt is complimentary-only). Check finalization availability.
  const hasItems = items.length > 0;
  const canFinalize = hasItems && reviewConfirmed && issues.length === 0;

  if (canFinalize) {
    navigateToWorkflowSection('finalize-section', 'finalize-btn');
    return;
  }

  // 3. Other blocking issues exist (e.g. issues in issues array, or no items)
  const warningEl = document.querySelector('.finalize-warning');
  if (warningEl) {
    if (!warningEl.hasAttribute('tabindex')) warningEl.setAttribute('tabindex', '-1');
    navigateToWorkflowSection('finalize-section', warningEl);
  } else {
    navigateToWorkflowSection('finalize-section', 'finalize-heading');
  }
}

function showFinalizeBlockedReason(snap) {
  if (!snap) return;
  const issues = snap.issues || [];
  const hasItems = Boolean(snap.receipt?.items?.length > 0);
  const reviewConfirmed = Boolean(snap.review);

  if (!hasItems) {
    showAlert('Add receipt items before finalization.', 'error');
    navigateToWorkflowSection('review-section', 'new-item-label');
  } else if (!reviewConfirmed) {
    showAlert('Receipt must be verified and sealed before finalization.', 'error');
    navigateToWorkflowSection('review-section', 'review-heading');
  } else if (issues.includes('pending_claim')) {
    showAlert('Item allocations need re-confirmation after receipt changes.', 'error');
    navigateToWorkflowSection('allocation-section', 'allocation-heading');
  } else if (issues.includes('incomplete_quantity')) {
    showAlert('All items must be fully claimed before finalization.', 'error');
    navigateToWorkflowSection('allocation-section', 'allocation-heading');
  } else if (issues.length > 0) {
    showAlert(`Cannot finalize: ${issues.join(', ')}`, 'error');
    navigateToWorkflowSection('finalize-section', 'finalize-heading');
  }
}

function showAlert(message, type = 'error', dismissible = true) {
  syncHeaderHeight();
  syncAlertContainerPlacement();
  const container = document.getElementById('alert-container');
  if (!container) return;

  // Prevent duplicate flash if identical message & type are already showing
  const existingMsg = container.querySelector('.alert-message')?.textContent;
  const existingDiv = container.querySelector('.alert-banner');
  if (existingDiv && existingMsg === message && existingDiv.classList.contains(`alert-${type}`)) {
    if (type !== 'conflict') {
      if (alertTimer) clearTimeout(alertTimer);
      alertTimer = setTimeout(dismissAlert, 5000);
    }
    return;
  }

  dismissAlert();

  const div = document.createElement('div');
  div.className = `alert-banner alert-${type}`;
  div.setAttribute('role', type === 'error' || type === 'conflict' ? 'alert' : 'status');
  div.setAttribute('aria-live', type === 'error' || type === 'conflict' ? 'assertive' : 'polite');

  const msgSpan = document.createElement('span');
  msgSpan.className = 'alert-message';
  msgSpan.textContent = message;
  div.appendChild(msgSpan);

  if (dismissible) {
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'alert-close-btn';
    closeBtn.setAttribute('aria-label', 'Dismiss notification');
    closeBtn.setAttribute('title', 'Dismiss notification (Esc)');
    closeBtn.textContent = '✕';
    closeBtn.addEventListener('click', dismissAlert);
    div.appendChild(closeBtn);

    alertKeyHandler = (e) => {
      if (e.key === 'Escape') {
        dismissAlert();
      }
    };
    window.addEventListener('keydown', alertKeyHandler);
  }

  container.appendChild(div);

  if (type !== 'conflict') {
    alertTimer = setTimeout(() => {
      dismissAlert();
    }, 5000);
  }
}

function clearAlerts() {
  dismissAlert();
}

// --- API Layer ---
/** With timeoutMs the request is cancelled, not just abandoned: a browser allows only a few
 *  connections to one site, and hung ones would block every later request. */
async function apiCall(endpoint, method = 'GET', body = null, extraHeaders = {}, timeoutMs = 0) {
  const headers = Object.assign({}, extraHeaders);
  if (method === 'POST' || method === 'DELETE') {
    headers['X-SettleTable-Action'] = '1';
    if (body !== null && !headers['Content-Type']) {
      headers['Content-Type'] = 'application/json';
    }
  }

  const opts = {
    method,
    headers,
    credentials: 'same-origin',
    cache: 'no-store', // or Chrome holds a request behind a hung one for the same address
  };
  if (body !== null) {
    opts.body = JSON.stringify(body);
  }

  let res;
  let data;
  let timer;
  if (timeoutMs) {
    const controller = new AbortController();
    opts.signal = controller.signal;
    timer = setTimeout(() => controller.abort(), timeoutMs);
  }
  try {
    res = await fetch(endpoint, opts);
    data = await res.json().catch(() => null);
  } catch (err) {
    throw Object.assign(new Error(err?.message || 'network error'), { unreachable: true });
  } finally {
    clearTimeout(timer);
  }

  if (!res.ok) {
    const err = new Error(data?.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = data?.error || 'unknown_error';
    // The app always names its errors, so a 5xx without a name came from the proxy: the host is down.
    err.unreachable = res.status >= 500 && !data?.error;
    if (data?.retry_after) err.retryAfter = data.retry_after;
    throw err;
  }
  // Every answer is JSON, so this one was cut off on the way.
  if (data === null) throw Object.assign(new Error('incomplete answer'), { unreachable: true });
  return data;
}

// --- Accounts (SPEC account-login-ui) ---
// Everything here is inert unless /api/public-config reports accounts_enabled.
const SIGNIN_NEXT_KEY = 'settletable_signin_next';
const SAFE_NEXT_RE = /^#\/(?:|my-meals|meal\/[A-Za-z0-9_-]+|invite\/[A-Za-z0-9_-]+|claim\/[A-Za-z0-9_-]+|join\/[A-Za-z0-9_-]+)$/;
const MY_MEALS_ROUTE = '#/my-meals';
const RESET_ROUTES = ['#/forgot-password', '#/reset-password'];
const ACCOUNT_ROUTES = ['#/signin', '#/signup', '#/account', ...RESET_ROUTES];

const GOOGLE_REDIRECT_ERRORS = {
  google_unavailable: "Google sign-in isn't available right now. Use your email and password instead.",
  google_cancelled: 'Google sign-in was cancelled. Nothing was changed.',
  google_state_mismatch: 'That sign-in attempt expired or was started in another tab. Start again.',
  google_exchange_failed: "We couldn't reach Google to finish signing in. Try again.",
  google_token_invalid: "Google's reply couldn't be verified. Try again.",
  rate_limited: 'Too many sign-in attempts from this network. Wait a few minutes and try again.',
  signin_failed: "Sign-in couldn't be completed. Try again, or use your email and password.",
};

const ACCOUNT_ERROR_COPY = {
  invalid_credentials: "That email and password don't match an account.",
  account_exists: 'An account with this email already exists.',
  weak_password: "Use at least 12 characters, avoid common passwords and don't base it on your email.",
  invalid_email: 'Enter a valid email address.',
  invalid_password: "Password can't be empty or longer than 128 characters.",
  invalid_input: 'Check the form and try again.',
  login_throttled: 'Too many attempts for this account. Wait a few minutes and try again.',
  busy: 'The server is busy. Try again in a moment.',
  no_password: 'This account signs in with Google, so it has no password to change.',
  invalid_session: 'Your sign-in expired. Sign in again.',
};

const GOOGLE_MARK_SVG = `<svg class="google-mark" viewBox="0 0 48 48" width="18" height="18" aria-hidden="true" focusable="false"><path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/><path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/><path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/><path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.15 1.45-4.92 2.3-8.16 2.3-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/></svg>`;

function safeNextHash(value) {
  return typeof value === 'string' && SAFE_NEXT_RE.test(value) ? value : null;
}

function accountsEnabled() {
  return Boolean(state.publicConfig?.accounts_enabled);
}

function isSignedIn() {
  return accountsEnabled() && Boolean(state.account?.signed_in);
}

function passwordResetEnabled() {
  return accountsEnabled() && Boolean(state.publicConfig?.password_reset_enabled);
}

function accountName() {
  const acct = state.account?.account;
  return (acct?.display_name || acct?.email || 'your account').trim();
}

function parseHashRoute(hash) {
  const index = hash.indexOf('?');
  if (index < 0) return { hashPath: hash, params: new URLSearchParams() };
  return { hashPath: hash.slice(0, index), params: new URLSearchParams(hash.slice(index + 1)) };
}

function accountErrorMessage(err) {
  if (err?.code === 'rate_limit_exceeded') {
    const minutes = Math.max(1, Math.ceil(Number(err.retryAfter || 60) / 60));
    return `Too many attempts from this network. Try again in ${minutes} minute${minutes === 1 ? '' : 's'}.`;
  }
  if (err?.status === 503) return ACCOUNT_ERROR_COPY.busy;
  return ACCOUNT_ERROR_COPY[err?.code] || "Something went wrong. Check your connection and try again.";
}

async function ensurePublicConfig() {
  if (state.publicConfig) return state.publicConfig;
  try {
    const cfg = await apiCall('/api/public-config', 'GET', null, {}, 5000);
    state.publicConfig = cfg?.ok ? cfg : { public_creation_enabled: false };
  } catch (err) {
    // Unreachable says nothing about the settings: leave them unset, so start() can ask again.
    if (!err.unreachable) state.publicConfig = { public_creation_enabled: false };
  }
  return state.publicConfig;
}

async function refreshAccountSession() {
  if (!accountsEnabled()) {
    state.account = null;
    renderHeaderAccount();
    return null;
  }
  try {
    const res = await apiCall('/api/auth/session', 'GET', null, {}, 5000);
    state.account = {
      signed_in: Boolean(res?.signed_in),
      account: res?.account || null,
      google_enabled: Boolean(res?.google_enabled),
    };
    if (!state.account.signed_in && readSavedBill()?.account) forgetSavedBill();
  } catch {
    // Keep what we knew; a failed read must not sign the person out of the UI.
    state.account = state.account || {
      signed_in: false, account: null, google_enabled: Boolean(state.publicConfig?.google_signin_enabled),
    };
  }
  renderHeaderAccount();
  return state.account;
}

function setSignedOut() {
  forgetSavedBill();
  if (state.account) {
    state.account = { signed_in: false, account: null, google_enabled: state.account.google_enabled };
  }
  renderHeaderAccount();
}

/** The current screen as a hash route, including landings opened by path (/invite/<token>). */
function currentLandingHash() {
  if (window.location.hash) return window.location.hash;
  const m = window.location.pathname.match(/^\/(invite|claim-organizer|claim|join)\/([A-Za-z0-9_-]+)$/);
  if (!m) return '#/';
  return `#/${m[1] === 'claim-organizer' ? 'claim' : m[1]}/${m[2]}`;
}

function signinHref(next) {
  const safe = safeNextHash(next);
  return safe && safe !== '#/' ? `#/signin?next=${encodeURIComponent(safe)}` : '#/signin';
}

function renderHeaderAccount() {
  const el = document.getElementById('header-account');
  if (!el) return;
  if (!accountsEnabled() || !state.account) {
    el.innerHTML = '';
    syncHeaderHeight();
    return;
  }
  if (state.account.signed_in) {
    const name = accountName();
    const initial = (Array.from(name)[0] || '?').toUpperCase();
    const onMyMeals = parseHashRoute(window.location.hash).hashPath === MY_MEALS_ROUTE;
    el.innerHTML = `
      <a href="${MY_MEALS_ROUTE}" class="account-meals-link"${onMyMeals ? ' aria-current="page"' : ''}>My meals</a>
      <a href="#/account" class="account-chip" title="Your account" aria-label="Your account, signed in as ${escapeHtml(name)}">
        <span class="account-avatar" aria-hidden="true">${escapeHtml(initial)}</span>
        <span class="account-chip-name" aria-hidden="true">${escapeHtml(name)}</span>
      </a>`;
  } else {
    const { hashPath } = parseHashRoute(window.location.hash);
    if (ACCOUNT_ROUTES.includes(hashPath)) {
      el.innerHTML = '';
    } else {
      el.innerHTML = `<a href="${escapeHtml(signinHref(currentLandingHash()))}" class="account-signin-link">Sign in</a>`;
    }
  }
  syncHeaderHeight();
}

/** After a Google round trip the server lands on "/": finish the pending sign-in once. */
function consumePendingSignin() {
  let pending = null;
  try {
    pending = sessionStorage.getItem(SIGNIN_NEXT_KEY);
    sessionStorage.removeItem(SIGNIN_NEXT_KEY);
  } catch {
    return;
  }
  if (pending === null) return;
  const hash = window.location.hash;
  if (!isSignedIn()) {
    // A failed or cancelled Google attempt: carry the destination into the retry.
    const safe = safeNextHash(pending);
    const { hashPath, params } = parseHashRoute(hash);
    if (safe && safe !== '#/' && hashPath === '#/signin' && !params.has('next')) {
      params.set('next', safe);
      window.history.replaceState(null, '', `/#/signin?${params.toString()}`);
    }
    return;
  }
  if (hash && hash !== '#' && hash !== '#/') return;
  const target = safeNextHash(pending) || '#/';
  window.history.replaceState(null, '', `/${target}`);
  const name = accountName();
  setTimeout(() => showAlert(`Signed in as ${name}.`, 'success'), 50);
}

function rememberSigninNext(next) {
  try {
    sessionStorage.setItem(SIGNIN_NEXT_KEY, safeNextHash(next) || '#/');
  } catch {
    // Without storage the person simply lands on the home page after Google.
  }
}

function resetToStandaloneView() {
  stopPolling();
  clearJoinPolling();
  state.mealId = null;
  state.snapshot = null;
  state.currentUserId = null;
  state.isOrganizer = false;
  const headerStatus = document.getElementById('header-user-status');
  if (headerStatus) headerStatus.innerHTML = '';
  renderHeaderAccount();
}

function accountLandingHint(nextHash) {
  if (!accountsEnabled() || !state.account) return '';
  if (state.account.signed_in) {
    return `<p class="account-landing-hint">Signed in as <strong>${escapeHtml(accountName())}</strong>. This meal will be saved to your account.</p>`;
  }
  return `<p class="account-landing-hint">Have an account? <a href="${escapeHtml(signinHref(nextHash))}">Sign in first</a> and this meal is saved to it.</p>`;
}

function googleButtonHtml(label) {
  if (!state.account?.google_enabled) return '';
  return `
    <a href="/api/auth/google/start" class="btn btn-google btn-block" id="google-signin-btn">
      ${GOOGLE_MARK_SVG}<span>${escapeHtml(label)}</span>
    </a>
    <div class="auth-divider" role="presentation"><span>or</span></div>`;
}

function passwordFieldHtml(id, autocomplete, describedBy = '') {
  return `
    <div class="password-field">
      <input type="password" id="${id}" autocomplete="${autocomplete}" required
        autocapitalize="none" spellcheck="false"${describedBy ? ` aria-describedby="${describedBy}"` : ''}>
      <button type="button" class="btn btn-secondary password-toggle" aria-controls="${id}" aria-pressed="false">Show</button>
    </div>`;
}

function bindPasswordToggles(root) {
  root.querySelectorAll('.password-toggle').forEach((btn) => {
    btn.addEventListener('click', () => {
      const input = document.getElementById(btn.getAttribute('aria-controls'));
      if (!input) return;
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      btn.textContent = show ? 'Hide' : 'Show';
      btn.setAttribute('aria-pressed', String(show));
    });
  });
}

function showFormError(id, message, focusEl = null) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = message;
  el.hidden = !message;
  if (message && focusEl) focusEl.focus();
}

function setPending(btn, pendingLabel) {
  if (!btn) return () => {};
  const label = btn.textContent;
  btn.disabled = true;
  btn.setAttribute('aria-busy', 'true');
  btn.textContent = pendingLabel;
  return () => {
    btn.disabled = false;
    btn.removeAttribute('aria-busy');
    btn.textContent = label;
  };
}

function goAfterSignin(next) {
  const target = safeNextHash(next) || '#/';
  if (window.location.hash === target) {
    route();
  } else {
    window.location.hash = target;
  }
}

function renderAccountRoute(hashPath, params) {
  resetToStandaloneView();
  const next = safeNextHash(params.get('next'));
  const signedIn = isSignedIn();
  if ((hashPath === '#/signin' || hashPath === '#/signup') && signedIn) {
    window.history.replaceState(null, '', '/#/account');
    hashPath = '#/account';
  } else if (hashPath === '#/account' && !signedIn) {
    window.history.replaceState(null, '', '/#/signin');
    hashPath = '#/signin';
  } else if (RESET_ROUTES.includes(hashPath) && !passwordResetEnabled()) {
    hashPath = signedIn ? '#/account' : '#/signin';
    window.history.replaceState(null, '', `/${hashPath}`);
  }
  renderHeaderAccount();
  if (hashPath === '#/forgot-password') renderForgotPassword();
  else if (hashPath === '#/reset-password') renderResetPassword(params.get('token'));
  else if (hashPath === '#/signin') renderSignin(next, params.get('error'));
  else if (hashPath === '#/signup') renderSignup(next);
  else renderAccountPage();
  const heading = document.getElementById('auth-title');
  if (heading && !document.getElementById('app').contains(document.activeElement)) {
    heading.setAttribute('tabindex', '-1');
    heading.focus({ preventScroll: true });
  }
}

function renderSignin(next, errorCode) {
  const app = document.getElementById('app');
  const nextQuery = next ? `?next=${encodeURIComponent(next)}` : '';
  if (errorCode !== null) {
    // Drop the code from the address so a refresh does not repeat it.
    window.history.replaceState(null, '', `/#/signin${nextQuery}`);
  }
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title">Sign in</h2>
      <p class="card-desc">Keep your meals with you on any device. You can still join any meal as a guest without an account.</p>
      <p class="auth-form-error" id="google-error" role="alert" hidden></p>
      ${googleButtonHtml('Continue with Google')}
      <form id="signin-form" class="auth-form" novalidate>
        <div class="form-group">
          <label for="signin-email">Email</label>
          <input type="email" id="signin-email" autocomplete="email" inputmode="email" maxlength="254" required
            autocapitalize="none" spellcheck="false">
        </div>
        <div class="form-group">
          <label for="signin-password">Password</label>
          ${passwordFieldHtml('signin-password', 'current-password')}
        </div>
        <p class="auth-form-error" id="signin-error" role="alert" hidden></p>
        <button type="submit" class="btn btn-primary btn-block" id="signin-submit">Sign in</button>
      </form>
      ${passwordResetEnabled() ? '<p class="auth-switch"><a href="#/forgot-password" id="signin-forgot">Forgot your password?</a></p>' : ''}
      <p class="auth-switch">New to SettleTable? <a href="#/signup${nextQuery}">Create an account</a></p>
    </section>`;
  bindPasswordToggles(app);
  document.getElementById('google-signin-btn')?.addEventListener('click', () => rememberSigninNext(next));
  if (errorCode !== null) {
    showFormError('google-error', GOOGLE_REDIRECT_ERRORS[errorCode] || GOOGLE_REDIRECT_ERRORS.signin_failed);
  }

  document.getElementById('signin-forgot')?.addEventListener('click', () => {
    forgotPasswordEmail = document.getElementById('signin-email').value.trim();
  });

  const form = document.getElementById('signin-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const emailEl = document.getElementById('signin-email');
    const passwordEl = document.getElementById('signin-password');
    const email = emailEl.value.trim();
    const password = passwordEl.value;
    if (!email) return showFormError('signin-error', 'Enter your email address.', emailEl);
    if (!password) return showFormError('signin-error', 'Enter your password.', passwordEl);
    showFormError('signin-error', '');
    showFormError('google-error', '');
    const restore = setPending(document.getElementById('signin-submit'), 'Signing in…');
    try {
      const res = await apiCall('/api/auth/login', 'POST', { email, password });
      state.account = { signed_in: true, account: res.account, google_enabled: Boolean(state.account?.google_enabled) };
      renderHeaderAccount();
      goAfterSignin(next);
      setTimeout(() => showAlert(`Signed in as ${accountName()}.`, 'success'), 50);
    } catch (err) {
      restore();
      passwordEl.value = '';
      showFormError('signin-error', accountErrorMessage(err), err.code === 'invalid_email' ? emailEl : passwordEl);
    }
  });
}

// --- Password reset (SPEC password-reset) ---
let forgotPasswordEmail = '';  // typed on the sign-in screen, offered on the next one
let passwordResetToken = null;  // kept in memory only, once taken out of the address bar

function focusAuthTitle() {
  const heading = document.getElementById('auth-title');
  heading?.setAttribute('tabindex', '-1');
  heading?.focus({ preventScroll: true });
}

function renderForgotPassword() {
  const app = document.getElementById('app');
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title">Reset your password</h2>
      <p class="card-desc">Enter the email you signed up with and we'll send you a link to choose a new password.${state.account?.google_enabled ? ' If you signed up with Google, go back and choose Continue with Google instead.' : ''}</p>
      <form id="forgot-form" class="auth-form" novalidate>
        <div class="form-group">
          <label for="forgot-email">Email</label>
          <input type="email" id="forgot-email" autocomplete="email" inputmode="email" maxlength="254" required
            autocapitalize="none" spellcheck="false" value="${escapeHtml(forgotPasswordEmail)}">
        </div>
        <p class="auth-form-error" id="forgot-error" role="alert" hidden></p>
        <button type="submit" class="btn btn-primary btn-block" id="forgot-submit">Email me a link</button>
      </form>
      <p class="auth-switch"><a href="${isSignedIn() ? '#/account' : '#/signin'}">${isSignedIn() ? 'Back to your account' : 'Back to sign in'}</a></p>
    </section>`;
  const form = document.getElementById('forgot-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const emailEl = document.getElementById('forgot-email');
    const email = emailEl.value.trim();
    if (!email) return showFormError('forgot-error', 'Enter your email address.', emailEl);
    showFormError('forgot-error', '');
    const restore = setPending(document.getElementById('forgot-submit'), 'Sending…');
    try {
      await apiCall('/api/auth/password-reset/request', 'POST', { email });
      if (form.isConnected) renderResetLinkSent(email);
    } catch (err) {
      restore();
      showFormError('forgot-error', accountErrorMessage(err), emailEl);
    }
  });
}

function renderResetLinkSent(email) {
  forgotPasswordEmail = email;
  document.getElementById('app').innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title" id="reset-link-sent">
      <h2 class="auth-title" id="auth-title">Check your email</h2>
      <p>If <strong class="auth-email">${escapeHtml(email)}</strong> has a SettleTable account with a password, a link is on its way. It works for 30 minutes.</p>
      <p class="card-desc">Nothing after a few minutes? Look in your spam folder and check the address. We send at most 3 links an hour and 5 a day.${state.account?.google_enabled ? ' If you signed up with Google, you have no password to reset: choose Continue with Google to sign in.' : ''}</p>
      <p class="auth-switch"><a href="#/forgot-password" id="forgot-again">Try again or use another email</a></p>
      <p class="auth-switch"><a href="${isSignedIn() ? '#/account' : '#/signin'}">${isSignedIn() ? 'Back to your account' : 'Back to sign in'}</a></p>
    </section>`;
  // The address is already #/forgot-password, so the link alone would do nothing.
  document.getElementById('forgot-again').addEventListener('click', (e) => {
    e.preventDefault();
    renderForgotPassword();
    document.getElementById('forgot-email').focus();
  });
  focusAuthTitle();
}

function renderResetPassword(token) {
  if (token !== null) {
    passwordResetToken = token;
    window.history.replaceState(null, '', '/#/reset-password');
  }
  if (!passwordResetToken) {
    // Nothing to judge here: a reload drops the link's secret, but the link itself may still work.
    renderDeadResetLink('Open the link again', 'To choose a new password, open the link in your email again. It works for 30 minutes.');
    return;
  }
  const app = document.getElementById('app');
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title">Choose a new password</h2>
      <p class="card-desc">${isSignedIn()
    ? 'This is for the account the email was sent to. That account will be signed out on every device.'
    : "You'll be signed out on every device, then sign in with the new password."} Your saved meals stay saved.</p>
      <form id="reset-form" class="auth-form" novalidate>
        <div class="form-group">
          <label for="reset-password">New password</label>
          ${passwordFieldHtml('reset-password', 'new-password', 'reset-password-hint')}
          <p class="field-hint" id="reset-password-hint">At least 12 characters. A short phrase is easier to remember than symbols.</p>
        </div>
        <div class="form-group">
          <label for="reset-password-again">New password again</label>
          ${passwordFieldHtml('reset-password-again', 'new-password')}
        </div>
        <p class="auth-form-error" id="reset-error" role="alert" hidden></p>
        <button type="submit" class="btn btn-primary btn-block" id="reset-submit">Save new password</button>
      </form>
    </section>`;
  bindPasswordToggles(app);
  const form = document.getElementById('reset-form');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const newEl = document.getElementById('reset-password');
    const againEl = document.getElementById('reset-password-again');
    if (Array.from(newEl.value.normalize('NFKC')).length < 12) return showFormError('reset-error', ACCOUNT_ERROR_COPY.weak_password, newEl);
    if (newEl.value !== againEl.value) return showFormError('reset-error', "The two passwords don't match.", againEl);
    showFormError('reset-error', '');
    const usedToken = passwordResetToken;
    const restore = setPending(document.getElementById('reset-submit'), 'Saving…');
    try {
      await apiCall('/api/auth/password-reset/complete', 'POST', { token: usedToken, new_password: newEl.value });
    } catch (err) {
      if (err.code === 'invalid_reset_link') {
        if (passwordResetToken === usedToken) passwordResetToken = null;
        if (form.isConnected) {
          renderDeadResetLink();
          focusAuthTitle();
        }
        return;
      }
      restore();
      showFormError('reset-error', accountErrorMessage(err), newEl);
      return;
    }
    if (passwordResetToken === usedToken) passwordResetToken = null;
    // The reset ended this browser's session too, unless it belongs to another account.
    const known = state.account;
    await refreshAccountSession();
    if (form.isConnected) window.location.hash = '#/signin';
    // A failed read leaves the old answer in place, which says nothing about who is signed in now.
    const done = state.account === known ? 'Password changed. Use it the next time you sign in.' : isSignedIn()
      ? `Password changed for the account the email was sent to. You're still signed in as ${accountName()}.`
      : 'Password changed. Sign in with your new password.';
    setTimeout(() => showAlert(done, 'success'), 50);
  });
}

function renderDeadResetLink(title = 'This link no longer works',
  text = "Reset links work once and expire after 30 minutes. If you've already changed your password, sign in with the new one.") {
  document.getElementById('app').innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title" id="reset-link-dead">
      <h2 class="auth-title" id="auth-title">${title}</h2>
      <p class="card-desc">${text}</p>
      <a href="#/forgot-password" class="btn btn-primary btn-block" id="reset-new-link">Email me a new link</a>
      <p class="auth-switch"><a href="#/signin">Back to sign in</a></p>
    </section>`;
}

function renderSignup(next) {
  const app = document.getElementById('app');
  const nextQuery = next ? `?next=${encodeURIComponent(next)}` : '';
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title">Create an account</h2>
      <p class="card-desc">Save the meals you join or organize and open them again on any device.</p>
      ${googleButtonHtml('Sign up with Google')}
      <form id="signup-form" class="auth-form" novalidate>
        <div class="form-group">
          <label for="signup-name">Your name</label>
          <input type="text" id="signup-name" autocomplete="name" maxlength="80" required>
        </div>
        <div class="form-group">
          <label for="signup-email">Email</label>
          <input type="email" id="signup-email" autocomplete="email" inputmode="email" maxlength="254" required
            autocapitalize="none" spellcheck="false">
        </div>
        <div class="form-group">
          <label for="signup-password">Password</label>
          ${passwordFieldHtml('signup-password', 'new-password', 'signup-password-hint')}
          <p class="field-hint" id="signup-password-hint">At least 12 characters. A short phrase is easier to remember than symbols.</p>
        </div>
        <p class="auth-form-error" id="signup-error" role="alert" hidden></p>
        <button type="submit" class="btn btn-primary btn-block" id="signup-submit">Create account</button>
      </form>
      <p class="auth-switch">Already have an account? <a href="#/signin${nextQuery}">Sign in</a></p>
    </section>`;
  bindPasswordToggles(app);
  document.getElementById('google-signin-btn')?.addEventListener('click', () => rememberSigninNext(next));

  document.getElementById('signup-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const nameEl = document.getElementById('signup-name');
    const emailEl = document.getElementById('signup-email');
    const passwordEl = document.getElementById('signup-password');
    const displayName = nameEl.value.trim();
    const email = emailEl.value.trim();
    const password = passwordEl.value;
    if (!displayName) return showFormError('signup-error', 'Enter your name.', nameEl);
    if (!email) return showFormError('signup-error', 'Enter your email address.', emailEl);
    if (Array.from(password.normalize('NFKC')).length < 12) {
      return showFormError('signup-error', ACCOUNT_ERROR_COPY.weak_password, passwordEl);
    }
    showFormError('signup-error', '');
    const restore = setPending(document.getElementById('signup-submit'), 'Creating account…');
    try {
      const res = await apiCall('/api/auth/register', 'POST', { email, password, display_name: displayName });
      state.account = { signed_in: true, account: res.account, google_enabled: Boolean(state.account?.google_enabled) };
      renderHeaderAccount();
      goAfterSignin(next);
      setTimeout(() => showAlert(`Account created. You're signed in as ${accountName()}.`, 'success'), 50);
    } catch (err) {
      restore();
      const errorEl = document.getElementById('signup-error');
      if (err.code === 'account_exists') {
        errorEl.innerHTML = `${escapeHtml(ACCOUNT_ERROR_COPY.account_exists)} <a href="#/signin${nextQuery}">Sign in instead</a>.`;
        errorEl.hidden = false;
        emailEl.focus();
        return;
      }
      const focusEl = err.code === 'invalid_email' ? emailEl
        : (err.code === 'weak_password' || err.code === 'invalid_password') ? passwordEl
          : err.code === 'invalid_input' ? nameEl : null;
      showFormError('signup-error', accountErrorMessage(err), focusEl);
    }
  });
}

function providerLabel(provider) {
  if (provider === 'google') return 'Google';
  if (provider === 'password') return 'Email and password';
  return provider;
}

function renderAccountPage() {
  const app = document.getElementById('app');
  const acct = state.account?.account || {};
  const providers = Array.isArray(acct.providers) ? acct.providers : [];
  const hasPassword = providers.includes('password');
  const emailLine = acct.email
    ? `${escapeHtml(acct.email)}${acct.email_verified ? ' <span class="account-verified">Verified</span>' : ''}`
    : '<span class="account-muted">No email on this account</span>';
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title">Your account</h2>
      <dl class="account-facts">
        <div><dt>Name</dt><dd>${escapeHtml(acct.display_name || '')}</dd></div>
        <div><dt>Email</dt><dd>${emailLine}</dd></div>
        <div><dt>Signs in with</dt><dd>${escapeHtml(providers.map(providerLabel).join(', ') || '—')}</dd></div>
      </dl>
      <div class="account-actions">
        <a href="${MY_MEALS_ROUTE}" class="btn btn-primary btn-block" id="account-my-meals">My meals</a>
        <button type="button" class="btn btn-secondary btn-block" id="account-signout">Sign out</button>
        <button type="button" class="btn btn-secondary btn-block" id="account-signout-all" aria-expanded="false" aria-controls="account-signout-all-confirm">Sign out everywhere</button>
      </div>
      <div class="account-confirm" id="account-signout-all-confirm" hidden>
        <p>This signs you out on every device, including this one. Meals saved to your account stay saved.</p>
        <div class="account-confirm-actions">
          <button type="button" class="btn btn-danger account-danger-btn" id="account-signout-all-confirm-btn">Sign out on all devices</button>
          <button type="button" class="btn btn-secondary" id="account-signout-all-cancel">Cancel</button>
        </div>
      </div>
      <p class="auth-form-error" id="account-error" role="alert" hidden></p>
    </section>
    <section class="card auth-card" aria-labelledby="devices-title">
      <h2 class="auth-title auth-title-sm" id="devices-title">Signed-in devices</h2>
      <p class="card-desc">Where your account is signed in now. Signing out other devices keeps this one signed in.</p>
      <div class="account-devices" id="account-devices"></div>
    </section>
    ${hasPassword ? `
    <section class="card auth-card" aria-labelledby="password-title">
      <h2 class="auth-title auth-title-sm" id="password-title">Change password</h2>
      <p class="card-desc">Other devices are signed out when your password changes. This one stays signed in.</p>
      <form id="password-form" class="auth-form" novalidate>
        <div class="form-group">
          <label for="current-password">Current password</label>
          ${passwordFieldHtml('current-password', 'current-password')}
        </div>
        <div class="form-group">
          <label for="new-password">New password</label>
          ${passwordFieldHtml('new-password', 'new-password', 'new-password-hint')}
          <p class="field-hint" id="new-password-hint">At least 12 characters.</p>
        </div>
        <p class="auth-form-error" id="password-error" role="alert" hidden></p>
        <p class="auth-form-success" id="password-success" role="status" hidden></p>
        <button type="submit" class="btn btn-primary btn-block" id="password-submit">Change password</button>
      </form>
      ${passwordResetEnabled() ? '<p class="auth-switch"><a href="#/forgot-password" id="account-forgot">Forgot your current password?</a></p>' : ''}
    </section>` : ''}`;
  bindPasswordToggles(app);
  document.getElementById('account-forgot')?.addEventListener('click', () => { forgotPasswordEmail = acct.email || ''; });
  loadAccountDevices();

  document.getElementById('account-signout').addEventListener('click', async (e) => {
    const restore = setPending(e.currentTarget, 'Signing out…');
    try {
      await apiCall('/api/auth/logout', 'POST', {});
      setSignedOut();
      window.location.hash = '#/';
      setTimeout(() => showAlert('Signed out.', 'info'), 50);
    } catch (err) {
      restore();
      showFormError('account-error', accountErrorMessage(err));
    }
  });

  const allBtn = document.getElementById('account-signout-all');
  const confirmBox = document.getElementById('account-signout-all-confirm');
  allBtn.addEventListener('click', () => {
    confirmBox.hidden = false;
    allBtn.setAttribute('aria-expanded', 'true');
    document.getElementById('account-signout-all-confirm-btn').focus();
  });
  document.getElementById('account-signout-all-cancel').addEventListener('click', () => {
    confirmBox.hidden = true;
    allBtn.setAttribute('aria-expanded', 'false');
    allBtn.focus();
  });
  document.getElementById('account-signout-all-confirm-btn').addEventListener('click', async (e) => {
    const restore = setPending(e.currentTarget, 'Signing out everywhere…');
    try {
      await apiCall('/api/auth/logout-all', 'POST', {});
      setSignedOut();
      window.location.hash = '#/';
      setTimeout(() => showAlert('Signed out on every device.', 'info'), 50);
    } catch (err) {
      restore();
      if (err.code === 'invalid_session') {
        setSignedOut();
        window.location.hash = '#/signin';
        setTimeout(() => showAlert(ACCOUNT_ERROR_COPY.invalid_session, 'error'), 50);
        return;
      }
      showFormError('account-error', accountErrorMessage(err));
    }
  });

  document.getElementById('password-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const currentEl = document.getElementById('current-password');
    const newEl = document.getElementById('new-password');
    showFormError('password-success', '');
    if (!currentEl.value) return showFormError('password-error', 'Enter your current password.', currentEl);
    if (Array.from(newEl.value.normalize('NFKC')).length < 12) return showFormError('password-error', ACCOUNT_ERROR_COPY.weak_password, newEl);
    showFormError('password-error', '');
    const restore = setPending(document.getElementById('password-submit'), 'Changing password…');
    try {
      await apiCall('/api/auth/password', 'POST', { current_password: currentEl.value, new_password: newEl.value });
      restore();
      currentEl.value = '';
      newEl.value = '';
      showFormError('password-success', 'Password changed. Other devices were signed out.');
    } catch (err) {
      restore();
      if (err.code === 'invalid_session') {
        setSignedOut();
        window.location.hash = '#/signin';
        setTimeout(() => showAlert(ACCOUNT_ERROR_COPY.invalid_session, 'error'), 50);
        return;
      }
      const focusEl = err.code === 'invalid_credentials' ? currentEl : newEl;
      const message = err.code === 'invalid_credentials' ? 'Your current password is incorrect.' : accountErrorMessage(err);
      showFormError('password-error', message, focusEl);
    }
  });
}

// --- Signed-in devices (SPEC account-phase4 §5.3) ---
let devicesTicket = 0;

function devicesMounted() {
  return parseHashRoute(window.location.hash).hashPath === '#/account'
    && !!document.getElementById('account-devices');
}

/** A device-list load is stale once another started or the person left the account page. */
function devicesStale(ticket) {
  return ticket !== devicesTicket || !devicesMounted();
}

/** Activity is stored at most every 5 minutes, so anything within 10 reads as "now". */
function deviceActivity(session) {
  if (session.current) return 'Active now';
  const seconds = Math.max(0, Date.now() / 1000 - session.last_active_at);
  if (!Number.isFinite(seconds) || seconds < 600) return 'Active now';
  if (seconds < 3600) return `Active ${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `Active ${Math.floor(seconds / 3600)} h ago`;
  const date = myMealDate(session.last_active_at);
  return date ? `Active on ${date}` : '';
}

function deviceRowHtml(session) {
  const name = session.device ? escapeHtml(session.device) : 'Unknown device';
  const since = myMealDate(session.created_at);
  const meta = [deviceActivity(session), since ? `Signed in ${since}` : '']
    .filter(Boolean).join('<span class="my-meal-sep" aria-hidden="true"> · </span>');
  return `
    <li class="device-row">
      <span class="device-name">${name}${session.current ? ' <span class="device-current">This device</span>' : ''}</span>
      <span class="device-meta">${meta}</span>
    </li>`;
}

function devicesSignedOut() {
  setSignedOut();
  window.location.hash = '#/signin';
  setTimeout(() => showAlert(ACCOUNT_ERROR_COPY.invalid_session, 'error'), 50);
}

/**
 * Load the device list. ``message`` is a result line shown under the list (``tone``
 * 'error' for a failed sign-out); ``focus`` moves focus to the new content, for a
 * retry whose button disappears.
 */
async function loadAccountDevices({ message = '', tone = 'success', focus = false } = {}) {
  const box = document.getElementById('account-devices');
  if (!box) return;
  const ticket = ++devicesTicket;
  box.setAttribute('aria-busy', 'true');
  if (!message) {
    box.innerHTML = '<p class="device-loading" role="status" tabindex="-1">Loading devices…</p>';
    if (focus) box.firstElementChild.focus({ preventScroll: true });
  }
  let data;
  try {
    data = await apiCall('/api/auth/sessions');
  } catch (err) {
    if (devicesStale(ticket)) return;
    box.removeAttribute('aria-busy');
    if (err.code === 'invalid_session') return devicesSignedOut();
    box.innerHTML = `
      <p class="auth-form-error" role="alert">${escapeHtml(accountErrorMessage(err))}</p>
      <button type="button" class="btn btn-secondary btn-block" id="account-devices-retry">Try again</button>`;
    const retry = document.getElementById('account-devices-retry');
    retry.addEventListener('click', () => loadAccountDevices({ focus: true }));
    if (focus || message) retry.focus({ preventScroll: true });
    return;
  }
  if (devicesStale(ticket)) return;
  box.removeAttribute('aria-busy');
  const sessions = Array.isArray(data?.sessions) ? data.sessions : [];
  const others = sessions.filter(s => !s.current).length;
  const status = message
    ? (tone === 'error'
      ? `<p class="auth-form-error" id="account-devices-status" role="alert" tabindex="-1">${escapeHtml(message)}</p>`
      : `<p class="auth-form-success" id="account-devices-status" role="status" tabindex="-1">${escapeHtml(message)}</p>`)
    : '';
  box.innerHTML = `
    <ul class="device-list" id="account-device-list" aria-label="Signed-in devices" tabindex="-1">${sessions.map(deviceRowHtml).join('')}</ul>
    ${status}
    ${others
      ? '<button type="button" class="btn btn-secondary btn-block" id="account-signout-others">Sign out other devices</button>'
      : '<p class="field-hint device-alone">Only this device is signed in.</p>'}`;
  if (message) document.getElementById('account-devices-status').focus({ preventScroll: true });
  else if (focus) document.getElementById('account-device-list').focus({ preventScroll: true });
  document.getElementById('account-signout-others')?.addEventListener('click', async (e) => {
    setPending(e.currentTarget, 'Signing out other devices…');
    let result;
    try {
      result = await apiCall('/api/auth/logout-others', 'POST', {});
    } catch (err) {
      // Even a failed or uncertain sign-out may have signed devices out, so a card that is
      // still on screen always reloads the list to show what is true now.
      if (!devicesMounted()) return;
      if (err.code === 'invalid_session') return devicesSignedOut();
      // The button stays disabled; the reload below replaces it.
      const message = err.code === 'commit_uncertain'
        ? "We couldn't confirm the sign-out finished. The list shows which devices are still signed in."
        : accountErrorMessage(err);
      loadAccountDevices({ message, tone: 'error' });
      return;
    }
    if (!devicesMounted()) return;
    const n = Number(result?.revoked) || 0;
    loadAccountDevices({ message: n === 1 ? 'Signed out 1 other device.' : `Signed out ${n} other devices.` });
  });
}

// Why the organizer should keep the one-time recovery link. Static copy only.
function recoveryBannerIntro(snap) {
  const link = 'this <strong>one-time recovery link</strong>';
  if (isSignedIn() && snap.account_seat === true) {
    return `This meal is saved to your account, so you can open it from My meals on any device where you sign in. As a backup, save ${link} to restore organizer access without signing in:`;
  }
  if (accountsEnabled()) {
    return `Your organizer access is kept in a private cookie on this browser. Save ${link} to restore it if you switch devices or clear browser data:`;
  }
  return `SettleTable uses private browser cookies instead of accounts. Save ${link} to restore organizer access if you switch devices or clear browser data:`;
}

function renderAccountSaveCard(snap) {
  if (!isSignedIn() || snap.account_seat !== false) return '';
  return `
    <section class="card account-save-card" aria-labelledby="account-save-title">
      <h3 class="account-save-title" id="account-save-title">Save this meal to your account</h3>
      <p class="card-desc">You're in this meal as a guest on this browser. Save it to your account to open it after signing in on any device.</p>
      <p class="auth-form-error" id="account-save-error" role="alert" hidden></p>
      <button type="button" class="btn btn-primary" id="account-save-btn">Save to my account</button>
    </section>`;
}

function bindAccountSaveCard() {
  const btn = document.getElementById('account-save-btn');
  if (!btn) return;
  btn.addEventListener('click', async () => {
    const mealId = state.mealId;
    const restore = setPending(btn, 'Saving…');
    try {
      await apiCall(`/api/meals/${encodeURIComponent(mealId)}/associate-account`, 'POST', {});
      document.querySelector('.account-save-card')?.remove();
      showAlert('Saved to your account.', 'success');
      await fetchSnapshot(true);
    } catch (err) {
      restore();
      if (err.code === 'invalid_session') {
        await refreshAccountSession();
        if (!isSignedIn()) {
          document.querySelector('.account-save-card')?.remove();
          showAlert('Your sign-in expired. Sign in again to save this meal.', 'error');
          return;
        }
      }
      const message = err.code === 'membership_conflict'
        ? 'This seat is already saved to a different account, or your account holds another seat in this meal.'
        : accountErrorMessage(err);
      showFormError('account-save-error', message);
    }
  });
}

function renderCredentialConflict(mealId) {
  stopPolling();
  clearAlerts();
  closePayQr();
  state.payForm = null;
  dropTransferDrafts();
  state.mutationActive = false;
  state.allocationConflictPending = false;
  state.credentialConflict = true;
  forgetSavedBill();
  // Which seat this browser acts as is undecided until the person chooses.
  state.snapshot = null;
  state.currentUserId = null;
  state.isOrganizer = false;
  const headerStatus = document.getElementById('header-user-status');
  if (headerStatus) headerStatus.innerHTML = '';
  syncHeaderHeight();
  const app = document.getElementById('app');
  app.innerHTML = `
    <section class="card auth-card" aria-labelledby="conflict-title">
      <h2 class="auth-title" id="conflict-title" tabindex="-1">Two seats for this meal</h2>
      <p class="card-desc">This browser holds two different seats in <strong>${escapeHtml(mealId)}</strong>: one saved to your account (${escapeHtml(accountName())}) and one from a guest link. Choose the seat to use. Nothing in the meal changes.</p>
      <div class="conflict-choices">
        <div>
          <button type="button" class="btn btn-primary btn-block" id="conflict-use-account">Use my account's seat</button>
          <p class="field-hint">Removes the guest seat from this browser. You'd need a new invite to get it back.</p>
        </div>
        <div>
          <button type="button" class="btn btn-secondary btn-block" id="conflict-use-guest">Use the guest seat and sign out</button>
          <p class="field-hint">Your account stays as it is. Sign in again later to use its seat.</p>
        </div>
        <a href="#/" class="btn btn-secondary btn-block">Back to Home</a>
      </div>
      <p class="auth-form-error" id="conflict-error" role="alert" hidden></p>
    </section>`;
  document.getElementById('conflict-title').focus({ preventScroll: true });
  document.getElementById('conflict-use-account').addEventListener('click', async (e) => {
    const restore = setPending(e.currentTarget, 'Switching…');
    try {
      await apiCall('/api/session/clear', 'POST', {});
      loadMeal(mealId);
    } catch (err) {
      restore();
      showFormError('conflict-error', accountErrorMessage(err));
    }
  });
  document.getElementById('conflict-use-guest').addEventListener('click', async (e) => {
    const restore = setPending(e.currentTarget, 'Signing out…');
    try {
      await apiCall('/api/auth/logout', 'POST', {});
      setSignedOut();
      loadMeal(mealId);
    } catch (err) {
      restore();
      showFormError('conflict-error', accountErrorMessage(err));
    }
  });
}

// --- My Meals (SPEC my-meals) ---
const MY_MEAL_STATUS = {
  setup: 'Waiting for receipt',
  splitting: 'Splitting items',
  settling: 'Settling up',
  settled: 'Settled',
  unavailable: 'Details unavailable',
};
let myMealsTicket = 0;

/** A My meals load is stale once another load started or the person left the screen (review F1). */
function myMealsStale(ticket) {
  return ticket !== myMealsTicket || parseHashRoute(window.location.hash).hashPath !== MY_MEALS_ROUTE;
}

/** The title this device saved for the meal, else its id made readable. */
function readableMealTitle(mealId) {
  const recent = getRecentMeals().find(m => m.meal_id === mealId);
  if (typeof recent?.title === 'string' && recent.title.trim()) return recent.title.trim();
  const base = mealId.replace(/-[0-9a-f]{10}$/, '').replace(/[-_]+/g, ' ').trim() || mealId;
  return base.charAt(0).toUpperCase() + base.slice(1);
}

function myMealDate(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '';
  try {
    return new Date(seconds * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
  } catch {
    return '';
  }
}

function myMealBalance(money) {
  const owed = money.outstanding_sen;
  if (owed > 0) return { tone: 'owed', text: `You're owed ${formatSen(owed)}` };
  if (owed < 0) return { tone: 'owe', text: `You owe ${formatSen(-owed)}` };
  return { tone: 'square', text: 'All square' };
}

function myMealRowHtml(meal) {
  const status = MY_MEAL_STATUS[meal.status] ? meal.status : 'setup';
  const role = meal.is_organizer ? 'Organizer' : `Diner as ${escapeHtml(meal.participant_name || '')}`;
  const people = meal.people_count > 0 ? `${meal.people_count} ${meal.people_count === 1 ? 'person' : 'people'}` : '';
  const date = myMealDate(meal.created_at ?? meal.saved_at);
  const meta = [role, people, date].filter(Boolean).join('<span class="my-meal-sep" aria-hidden="true"> · </span>');
  let money = '';
  if (meal.money) {
    const balance = myMealBalance(meal.money);
    money = `
      <span class="my-meal-money">
        <span>Your share <strong>${formatSen(meal.money.share_sen)}</strong></span>
        <span>You paid <strong>${formatSen(meal.money.paid_sen)}</strong></span>
      </span>
      <span class="my-meal-balance my-meal-balance--${balance.tone}">${balance.text}</span>`;
  } else if (typeof meal.receipt_total_sen === 'number') {
    money = `<span class="my-meal-money"><span>Bill <strong>${formatSen(meal.receipt_total_sen)}</strong></span></span>`;
  }
  return `
    <li class="my-meal">
      <a class="my-meal-link" href="#/meal/${encodeURIComponent(meal.meal_id)}" data-meal-id="${escapeHtml(meal.meal_id)}">
        <span class="my-meal-body">
          <span class="my-meal-head">
            <span class="my-meal-title">${escapeHtml(readableMealTitle(meal.meal_id))}</span>
            <span class="my-meal-status my-meal-status--${status}">${MY_MEAL_STATUS[status]}</span>
          </span>
          <span class="my-meal-meta">${meta}</span>
          ${money}
        </span>
        <svg class="my-meal-chevron" viewBox="0 0 20 20" width="20" height="20" aria-hidden="true" focusable="false"><path d="M7.5 4.5 13 10l-5.5 5.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </a>
    </li>`;
}

function myMealsSectionHtml(id, title, meals) {
  if (!meals.length) return '';
  return `
    <section class="my-meals-section" aria-labelledby="${id}">
      <h3 class="my-meals-section-title" id="${id}">${title} <span class="my-meals-count">${meals.length}</span></h3>
      <ul class="my-meals-list">${meals.map(myMealRowHtml).join('')}</ul>
    </section>`;
}

function myMealsShell(inner) {
  return `
    <section class="card my-meals-card" aria-labelledby="auth-title">
      <h2 class="auth-title" id="auth-title" tabindex="-1">My meals</h2>
      <p class="card-desc">Meals saved to ${escapeHtml(accountName())}. Open one to pick up where you left off.</p>
      ${inner}
      <p class="my-meals-footer"><a href="#/account">Account settings</a></p>
    </section>`;
}

function focusMyMealsHeading() {
  const heading = document.getElementById('auth-title');
  if (heading && !document.getElementById('app').contains(document.activeElement)) {
    heading.focus({ preventScroll: true });
  }
}

async function renderMyMeals() {
  resetToStandaloneView();
  if (!isSignedIn()) {
    window.history.replaceState(null, '', `/${signinHref(MY_MEALS_ROUTE)}`);
    route();
    return;
  }
  const ticket = ++myMealsTicket;
  const app = document.getElementById('app');
  app.innerHTML = myMealsShell(`
    <div class="loading-state my-meals-loading" role="status">
      <div class="spinner"></div>
      <p>Loading your meals…</p>
    </div>`);
  focusMyMealsHeading();

  let data;
  try {
    data = await apiCall('/api/my-meals');
  } catch (err) {
    if (myMealsStale(ticket)) return;
    if (err.status === 401) {
      await refreshAccountSession();
      if (myMealsStale(ticket)) return;
      if (!isSignedIn()) {
        window.history.replaceState(null, '', `/${signinHref(MY_MEALS_ROUTE)}`);
        route();
        setTimeout(() => showAlert(ACCOUNT_ERROR_COPY.invalid_session, 'error'), 50);
        return;
      }
    }
    app.innerHTML = myMealsShell(`
      <div class="my-meals-empty">
        <p class="auth-form-error" role="alert">${escapeHtml(accountErrorMessage(err))}</p>
        <button type="button" class="btn btn-secondary btn-block" id="my-meals-retry">Try again</button>
      </div>`);
    document.getElementById('my-meals-retry').addEventListener('click', () => renderMyMeals());
    return;
  }
  if (myMealsStale(ticket)) return;

  const meals = Array.isArray(data?.meals) ? data.meals : [];
  if (!meals.length) {
    app.innerHTML = myMealsShell(`
      <div class="my-meals-empty">
        <p class="my-meals-empty-title">No meals saved yet.</p>
        <p class="card-desc">A meal is saved here when you create it or join it from an invite while signed in. For a meal you joined as a guest, open it and choose <strong>Save to my account</strong>.</p>
        <a href="#/" class="btn btn-primary btn-block">Go to Home</a>
      </div>`);
    focusMyMealsHeading();
    return;
  }
  const active = meals.filter(m => m.status !== 'settled');
  const past = meals.filter(m => m.status === 'settled');
  app.innerHTML = myMealsShell(`
    ${myMealsSectionHtml('my-meals-active', 'Active', active)}
    ${myMealsSectionHtml('my-meals-past', 'Past', past)}
    ${data.truncated ? `<p class="field-hint my-meals-truncated">Showing your ${meals.length} most recent meals.</p>` : ''}`);
  focusMyMealsHeading();
}

// --- Router ---
let joinPollTimer = null;

function clearJoinPolling() {
  if (joinPollTimer) {
    clearInterval(joinPollTimer);
    joinPollTimer = null;
  }
}

function route() {
  if (!state.publicConfig) return; // not started yet: the offline screen stays until start() gets through
  stopOfflineRetry();
  myMealsTicket += 1;
  clearAlerts();
  clearJoinPolling();
  const path = window.location.pathname;
  const hash = window.location.hash;
  renderHeaderAccount();

  // 0a. Account screens (SPEC account-login-ui); only while accounts are enabled.
  const { hashPath, params: hashParams } = parseHashRoute(hash);
  if (accountsEnabled() && ACCOUNT_ROUTES.includes(hashPath)) {
    if (path !== '/') {
      window.history.replaceState(null, '', `/${hash}`);
    }
    renderAccountRoute(hashPath, hashParams);
    return;
  }
  if (accountsEnabled() && hashPath === MY_MEALS_ROUTE) {
    if (path !== '/') {
      window.history.replaceState(null, '', `/${MY_MEALS_ROUTE}`);
    }
    renderMyMeals();
    return;
  }

  // 0. If user explicitly requested home hash (#/ or #/welcome), prioritize home over path-based landing
  if (hash === '#/' || hash === '#/welcome') {
    if (path !== '/') {
      window.history.replaceState(null, '', '/#/');
    }
    renderWelcome();
    return;
  }

  // 0b. If user explicitly navigated to a hash route while on a path-based landing, prioritize hash and normalize path
  if (hash.startsWith('#/meal/')) {
    const mealId = hash.replace('#/meal/', '').trim();
    if (mealId) {
      if (path !== '/') {
        window.history.replaceState(null, '', `/#/meal/${mealId}`);
      }
      loadMeal(mealId);
      return;
    }
  }

  if (hash.startsWith('#/invite/')) {
    const token = hash.replace('#/invite/', '').trim();
    if (token) {
      if (path !== '/') {
        window.history.replaceState(null, '', `/#/invite/${token}`);
      }
      renderInviteLanding(token);
      return;
    }
  }

  if (hash.startsWith('#/claim-organizer/') || hash.startsWith('#/claim/')) {
    const token = hash.replace(/^#\/(?:claim-organizer|claim)\//, '').trim();
    if (token) {
      if (path !== '/') {
        window.history.replaceState(null, '', `/#/claim/${token}`);
      }
      renderOrganizerClaimLanding(token);
      return;
    }
  }

  if (hash.startsWith('#/join/')) {
    const mealId = hash.replace('#/join/', '').trim();
    if (mealId) {
      if (path !== '/') {
        window.history.replaceState(null, '', `/#/join/${mealId}`);
      }
      renderGeneralJoinLanding(mealId);
      return;
    }
  }

  // 1. Check path for invitation landing /invite/{token}
  const inviteMatch = path.match(/^\/invite\/([A-Za-z0-9_-]{43})$/);
  if (inviteMatch) {
    renderInviteLanding(inviteMatch[1]);
    return;
  }

  // 1b. Check path for organizer claim landing /(claim-organizer|claim)/{token}
  const claimMatch = path.match(/^\/(?:claim-organizer|claim)\/([A-Za-z0-9_-]{43})$/);
  if (claimMatch) {
    renderOrganizerClaimLanding(claimMatch[1]);
    return;
  }

  // 1c. Check path for general meal join landing /join/{mealId}
  const joinMatch = path.match(/^\/join\/([A-Za-z0-9_-]+)$/);
  if (joinMatch) {
    renderGeneralJoinLanding(joinMatch[1]);
    return;
  }

  renderWelcome();
}

window.addEventListener('hashchange', () => {
  syncHeaderHeight();
  closePayQr();
  state.payForm = null;
  dropTransferDrafts();
  route();
});
window.addEventListener('DOMContentLoaded', async () => {
  syncHeaderHeight();
  document.querySelectorAll('.brand-link, #nav-home-btn').forEach((link) => {
    link.addEventListener('click', (e) => {
      clearJoinPolling();
      if (window.location.pathname !== '/' || (window.location.hash !== '#/' && window.location.hash !== '')) {
        e.preventDefault();
        window.history.replaceState(null, '', '/#/');
        route();
      }
    });
  });
  readSavedBill(); // deletes one that is too old
  consumePaymentReturn();
  await start();
});

async function start() {
  // The account cookie is SameSite=Strict, so it is not sent on the navigation back from
  // Google; this same-origin read after load is what sees it.
  await ensurePublicConfig();
  if (!state.publicConfig) {
    renderOffline(start);
    return;
  }
  // Only now that the site answers: an update check that hangs cannot be cancelled and blocks the next.
  // Asked for, because Chrome puts its own check off while the 3 second polling keeps the worker busy.
  navigator.serviceWorker?.register('/sw.js').then(r => r.update()).catch(() => {});
  if (accountsEnabled()) {
    await refreshAccountSession();
    consumePendingSignin();
  }
  route();
}
window.addEventListener('beforeunload', () => {
  if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
    URL.revokeObjectURL(state.localPhotoUrl);
  }
});
window.addEventListener('resize', () => {
  syncHeaderHeight();
  syncAlertContainerPlacement();
});
window.addEventListener('keydown', (e) => {
  const sheet = document.getElementById('hybrid-bottom-sheet');
  if (sheet && e.key === 'Tab') {
    const controls = sheetFocusables(sheet);
    const index = controls.indexOf(document.activeElement);
    if (!controls.length) {
      e.preventDefault();
      sheet.focus();
    } else if (index < 0 || (e.shiftKey && index === 0) || (!e.shiftKey && index === controls.length - 1)) {
      e.preventDefault();
      controls[e.shiftKey ? controls.length - 1 : 0].focus();
    }
  }
  if (e.key === 'Escape') {
    if (state.activeMobileSheetItemId) {
      closeMobileSheet();
    } else if (state.expandedHybridItemIds && state.expandedHybridItemIds.size > 0) {
      state.expandedHybridItemIds.clear();
      updateMealUI();
    }
  }
});

document.addEventListener('focusin', (e) => {
  const sheet = document.getElementById('hybrid-bottom-sheet');
  if (sheet && !sheet.contains(e.target)) {
    (sheetFocusables(sheet)[0] || sheet).focus();
  }
});

// Document visibility to pause polling
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'hidden') {
    stopPolling();
    clearSimulationTimers();
    clearCheckoutDemoTimers();
    clearTimeout(state.paymentWatchTimer);
  } else if (state.mealId && !state.pollTimer && !state.credentialConflict) {
    startPolling();
    fetchSnapshot(); // someone may be back to pay: do not show old details for another 3 seconds
    for (const [id, value] of state.paymentSimulations) {
      if (['PENDING', 'REQUEST_UNKNOWN'].includes(value.state)) scheduleSimulationReads(id);
    }
    resumeCheckoutDemoReads();
    if (state.paymentWatch) {
      outdatePaymentWatch();
      updateMealUI();
    }
    loadPaymentWatch();
  }
});

function startPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  state.pollTimer = setInterval(pollSnapshot, 3000);
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (state.notionPollTimer) {
    clearInterval(state.notionPollTimer);
    state.notionPollTimer = null;
  }
}

function pollNotionExportStatus(onDone) {
  if (state.notionPollTimer) {
    clearInterval(state.notionPollTimer);
    state.notionPollTimer = null;
  }
  let pollAttempts = 0;
  state.notionPollTimer = setInterval(async () => {
    pollAttempts++;
    try {
      const pollRes = await fetch(`/api/meals/${state.mealId}/export/notion`);
      const pollData = await pollRes.json();
      if (pollData.ok && pollData.export && (pollData.export.status === 'completed' || pollData.export.status === 'already_exported')) {
        clearInterval(state.notionPollTimer);
        state.notionPollTimer = null;
        state.notionExport = pollData.export;
        updateMealUI();
        showAlert('Report exported to Notion successfully!', 'success');
        if (onDone) onDone(true);
      } else if (pollData.ok && pollData.export && pollData.export.status === 'failed') {
        clearInterval(state.notionPollTimer);
        state.notionPollTimer = null;
        state.notionExport = pollData.export;
        updateMealUI();
        const errDetail = pollData.export.export_digest || 'notion_error';
        showAlert(`Notion export failed: ${errDetail}`, 'error');
        if (onDone) onDone(false);
      } else if (pollAttempts >= 70) {
        clearInterval(state.notionPollTimer);
        state.notionPollTimer = null;
        if (onDone) onDone(false);
        showAlert('Notion export is taking longer than expected. Please check back shortly.', 'conflict');
      }
    } catch {
      clearInterval(state.notionPollTimer);
      state.notionPollTimer = null;
      if (onDone) onDone(false);
      showAlert('Failed to poll Notion export status.', 'error');
    }
  }, 1000);
}

async function fetchSnapshot(force = false) {
  if (!state.mealId || state.credentialConflict) return;
  if (!force && state.mutationActive) return;
  const seq = ++state.pollSeq;
  const requestMealId = state.mealId;
  try {
    const snap = await apiCall(`/api/meals/${requestMealId}/snapshot`, 'GET', null, {}, 15000);
    if (seq >= state.pollSeq && snap?.ok && requestMealId === state.mealId) {
      const prevSnap = state.snapshot;
      const prevRev = prevSnap ? prevSnap.revision : -1;
      const prevFinRev = prevSnap ? prevSnap.financial_revision : -1;
      const prevFinalized = prevSnap ? prevSnap.finalized : null;
      const prevUser = state.currentUserId;
      const prevIsOrg = state.isOrganizer;

      state.snapshot = snap;
      state.currentUserId = snap.current_participant_id;
      state.isOrganizer = snap.is_organizer;

      const prevJrJson = JSON.stringify(prevSnap?.join_requests || []);
      const currJrJson = JSON.stringify(snap.join_requests || []);
      const prevInvJson = JSON.stringify(prevSnap?.invitations || []);
      const currInvJson = JSON.stringify(snap.invitations || []);

      const hasChanged = !prevSnap 
        || snap.revision !== prevRev 
        || snap.financial_revision !== prevFinRev
        || snap.finalized !== prevFinalized
        || snap.current_participant_id !== prevUser
        || snap.is_organizer !== prevIsOrg
        || prevJrJson !== currJrJson
        || prevInvJson !== currInvJson
        || JSON.stringify(prevSnap?.payment_details || []) !== JSON.stringify(snap.payment_details || [])
        || JSON.stringify(prevSnap?.transfer_screenshots || []) !== JSON.stringify(snap.transfer_screenshots || [])
        || JSON.stringify(prevSnap?.watched_amounts || []) !== JSON.stringify(snap.watched_amounts || [])
        || state.payNotice === 'ended'
        || snap.account_seat !== prevSnap?.account_seat;

      // A 401 stopped the polling; details must not come back without live updates.
      if (state.payNotice === 'ended' && !state.pollTimer && document.visibilityState === 'visible') startPolling();
      saveBill(snap);
      rememberOrganizerSession(snap);
      trustPayDetails();
      if (state.payForm && (state.payForm.mealId !== snap.meal_id || state.payForm.seat !== snap.current_participant_id)) {
        state.payForm = null;
      }
      noticeRefusals(prevSnap, snap);
      noticePayChanges(prevSnap, snap);
      noticeShotChanges(prevSnap, snap);
      const watchChanged = Boolean(prevFinalized) && snap.finalized
        && (checkoutDemoSuggestionKey(prevSnap) !== checkoutDemoSuggestionKey(snap)
          || JSON.stringify(prevSnap.watched_amounts) !== JSON.stringify(snap.watched_amounts));
      if (watchChanged) outdatePaymentWatch();
      if (force || hasChanged) {
        updateMealUI();
        if (snap.finalized && !prevFinalized) {
          loadSimulationReads(snap);
          loadCheckoutDemo(snap);
          loadPaymentWatch();
        }
      }
      // After finalize, contributions and confirmed transfers change the suggested transfers
      // (the demo's eligible targets and stale flag) with no finalize transition: re-read once.
      if (prevFinalized && snap.finalized
          && checkoutDemoSuggestionKey(prevSnap) !== checkoutDemoSuggestionKey(snap)) {
        loadCheckoutDemo(snap, false);
      }
      if (watchChanged) loadPaymentWatch();
      if (state.allocationConflictPending) {
        state.allocationConflictPending = false;
        showAlert('⚠️ Allocation Conflict: Latest state reloaded. Review the allocations before trying again.', 'conflict');
      }
      return true;
    }
    if (seq === state.pollSeq && state.allocationConflictPending) {
      showAlert('⚠️ Allocation Conflict: Refresh failed. Check your connection or session, close Details / Split if open, then use the refresh button to retry.', 'conflict');
    }
    return false;
  } catch (err) {
    if (err.code === 'conflicting_credentials') {
      // Only for the meal this request was about, and only if no newer read superseded it.
      if (seq === state.pollSeq && requestMealId === state.mealId) renderCredentialConflict(requestMealId);
      return false;
    }
    if (seq === state.pollSeq && requestMealId === state.mealId) {
      if (err.status === 401) {
        stopPolling();
        hidePayDetails();
        forgetSavedBill(requestMealId);
      }
      if (state.allocationConflictPending) {
        showAlert('⚠️ Allocation Conflict: Refresh failed. Check your connection or session, close Details / Split if open, then use the refresh button to retry.', 'conflict');
      } else if (err.status === 401) {
        showAlert('Session expired. Please rejoin or request a new invite.', 'error');
      }
    }
    return false;
  }
}

function pollSnapshot() {
  markStalePayDetails();
  return fetchSnapshot(false);
}

// --- Recent diners on the create form (SPEC recent-diners) ---
/** The same for names that differ only in case, Unicode form or spacing, like diner_key on the server. */
function dinerKey(name) {
  return name.normalize('NFKC').toLowerCase().replace(/ß/g, 'ss').normalize('NFKC').trim().replace(/\s+/g, ' ');
}

function typedDiners(text) {
  return text.split(',').map(d => d.trim()).filter(Boolean);
}

/** Offers names from the person's past meals under the Diners box, once they arrive. Picked names are kept here and
 *  not in the box, which is limited to 200 characters and split at commas. Never holds up or breaks the form. */
function setupRecentDiners() {
  const typedBox = document.getElementById('create-diners');
  const orgBox = document.getElementById('create-org-name');
  const whose = state.account.account?.email;
  // The form was replaced, or someone else is signed in: whatever arrives now is not for this page.
  const samePerson = () => isSignedIn() && state.account.account?.email === whose;
  const live = () => typedBox.isConnected && samePerson();
  const picked = new Map(); // key -> name
  let names = [];
  let hidden = [];
  let editing = false;
  let saving = Promise.resolve(); // one change at a time, in the order of the taps
  let waiting = 0;
  let failed = [];

  const box = document.createElement('div');
  box.id = 'recent-diners';
  box.className = 'recent-diners';
  box.setAttribute('role', 'group');
  box.setAttribute('aria-label', 'People from your past meals');
  box.innerHTML = '<div class="recent-diners-body"></div><p class="recent-diners-status" role="status"></p>';
  const body = box.firstElementChild;
  const say = (message) => { box.lastElementChild.textContent = message; };

  const isTyped = (key) => typedDiners(typedBox.value).some(d => dinerKey(d) === key);
  const addTo = (typed) => {
    const keys = new Set(typed.map(dinerKey));
    return [...typed, ...[...picked].filter(([key]) => !keys.has(key)).map(([, name]) => name)];
  };
  const ownName = (name) => `${name} is already your own name in this meal. Type this person's name a little differently.`;
  const tooMany = (count) => {
    const max = state.publicConfig?.max_diners;
    return max && 1 + count > max ? `A meal can have up to ${max} people, including you.` : '';
  };

  const chip = (action, icon, name, attribute) => `
    <button type="button" class="recent-diner" data-action="${action}" data-key="${escapeHtml(dinerKey(name))}" data-name="${escapeHtml(name)}" ${attribute}><span class="recent-diner-icon" aria-hidden="true">${icon}</span><span>${escapeHtml(name)}</span></button>`;

  /** Shows which chips are in the meal, typed names included. */
  const sync = () => body.querySelectorAll('[data-action="pick"]').forEach((el) => {
    const on = picked.has(el.dataset.key) || isTyped(el.dataset.key);
    el.setAttribute('aria-pressed', String(on));
    el.firstElementChild.textContent = on ? '✓' : '+';
  });

  const render = () => {
    // A picked name stays in sight even when it is no longer among the suggestions.
    const shown = [...new Map([...names.map(n => [dinerKey(n), n]), ...picked]).values()];
    box.hidden = !editing && !shown.length && !hidden.length;
    body.innerHTML = editing ? `
      ${shown.length ? `<p class="field-hint">Tap a name to stop suggesting it.</p>
      <div class="recent-diners-list">${shown.map(n => chip('hide', '✕', n, `aria-label="Stop suggesting ${escapeHtml(n)}"`)).join('')}</div>` : ''}
      ${hidden.length ? `<p class="field-hint">Hidden names. Tap one to suggest it again.</p>
      <div class="recent-diners-list">${hidden.map(n => chip('unhide', '↺', n, `aria-label="Suggest ${escapeHtml(n)} again"`)).join('')}</div>` : ''}
      <button type="button" class="recent-diners-edit" data-action="edit">Done</button>` : `
      ${shown.length ? `<p class="field-hint">Tap to add people from your past meals:</p>
      <div class="recent-diners-list">${shown.map(n => chip('pick', '+', n, 'aria-pressed="false"')).join('')}</div>` : ''}
      <button type="button" class="recent-diners-edit" data-action="edit">Edit suggestions</button>`;
    sync();
  };

  const take = (data) => {
    [names, hidden] = [data?.names, data?.hidden].map(list => (Array.isArray(list) ? list.filter(n => typeof n === 'string') : []));
    render();
  };

  const pick = (key, name) => {
    say('');
    if (picked.has(key) || isTyped(key)) {
      picked.delete(key);
      if (isTyped(key)) typedBox.value = typedDiners(typedBox.value).filter(d => dinerKey(d) !== key).join(', ');
    } else {
      const refusal = dinerKey(orgBox.value) === key ? ownName(name) : tooMany(addTo(typedDiners(typedBox.value)).length + 1);
      if (refusal) say(refusal);
      else picked.set(key, name);
    }
    sync();
  };

  const change = async (action, key, name) => {
    let message;
    try {
      if (!samePerson()) return; // but a tap still counts after leaving the page
      const data = await apiCall(`/api/recent-diners/${action}`, 'POST', { name }, {}, 5000);
      if (!live()) return;
      const position = [...body.querySelectorAll('.recent-diner')].findIndex(el => el.dataset.key === key);
      const wasPicked = action === 'hide' && picked.delete(key);
      const focused = body.contains(document.activeElement) ? document.activeElement.dataset : null;
      take(data);
      message = action === 'unhide' ? `${name} is suggested again.`
        : `${name} is no longer suggested${wasPicked ? ' and was taken out of this meal' : ''}.`;
      // Focus stays where the person has moved it meanwhile, and goes to a neighbour only when its own chip is gone.
      const chips = [...body.querySelectorAll('.recent-diner')];
      const editButton = body.querySelector('.recent-diners-edit');
      if (focused?.action === 'edit') editButton.focus();
      else if (focused) {
        const same = focused.key !== key && chips.find(el => el.dataset.key === focused.key);
        (same || chips[Math.min(Math.max(position, 0), chips.length - 1)] || editButton).focus();
      }
    } catch (err) {
      if (!live()) return;
      if (err.status === 401) message = ACCOUNT_ERROR_COPY.invalid_session;
      else failed.push(name);
    } finally {
      waiting -= 1;
      // One failure among several quick taps must not be covered by the next success.
      if (failed.length) message = `${failed.join(' and ')} may not have been saved. Check your connection and try again.`;
      if (!waiting) failed = [];
      if (live()) say(waiting && !failed.length ? 'Saving…' : message || '');
    }
  };

  box.addEventListener('click', (e) => {
    const button = e.target.closest('button');
    if (!button) return;
    const { action, key, name } = button.dataset;
    if (action === 'pick') pick(key, name);
    else if (action === 'edit') {
      editing = !editing;
      say('');
      render();
      body.querySelector('.recent-diners-edit').focus();
    } else {
      say('Saving…');
      waiting += 1;
      saving = saving.then(() => change(action, key, name));
    }
  });
  typedBox.addEventListener('input', sync);

  apiCall('/api/recent-diners', 'GET', null, {}, 5000).then((data) => {
    if (!live()) return;
    take(data);
    if (!box.hidden) typedBox.after(box);
  }).catch(() => {}); // the form works without it

  return {
    addTo,
    /** Why the picked names cannot be sent, or ''. Typed names alone are left to the server, as before. */
    problem: (typed) => {
      if (!picked.size) return '';
      const own = picked.get(dinerKey(orgBox.value));
      return own ? ownName(own) : tooMany(addTo(typed).length);
    },
  };
}

// --- View 1: Welcome Screen ---
async function handleLeaveRoom() {
  const mealId = state.mealId || 'the room';
  // An account seat is not held by the guest cookie: clearing it would not remove access
  // and could drop an unrelated guest seat for another meal.
  const accountSeat = isSignedIn() && Boolean(state.mealId)
    && state.snapshot?.meal_id === state.mealId && state.snapshot?.account_seat === true;
  if (!accountSeat) {
    try {
      await apiCall('/api/session/clear', 'POST', {});
    } catch (err) {
      console.warn('Session clear error:', err);
    }
  }
  stopPolling();
  resetSimulationView();
  resetCheckoutDemoView();
  resetPaymentWatch();
  if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
    URL.revokeObjectURL(state.localPhotoUrl);
  }
  state.localPhotoUrl = null;
  state.mealId = null;
  state.snapshot = null;
  forgetSavedBill(); // after mealId is cleared, so a late answer cannot save it again
  state.allocationConflictPending = false;
  state.currentUserId = null;
  state.isOrganizer = false;
  state.ocrCandidate = null;
  state.notionParentId = '';
  state.notionToken = '';
  state.notionExport = null;
  state.allocationTargetId = null;
  state.expandedHybridItemIds.clear();
  state.activeMobileSheetItemId = null;
  state.selectedSplitDiners.clear();
  const headerStatus = document.getElementById('header-user-status');
  if (headerStatus) headerStatus.innerHTML = '';
  syncHeaderHeight();
  if (window.location.hash === '#/') {
    renderWelcome();
  } else {
    window.location.hash = '#/';
  }
  setTimeout(() => {
    showAlert(accountSeat
      ? `You left ${mealId}. It stays saved to your account.`
      : `You have left ${mealId} and exited your session. Session cookie cleared.`, 'info');
  }, 50);
}

// --- Local Storage & Recent Meals Registry ---
function getRecentMeals() {
  try {
    const raw = localStorage.getItem('settletable_recent_meals');
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function saveRecentMeal(meal) {
  try {
    let meals = getRecentMeals();
    meals = meals.filter(m => m.meal_id !== meal.meal_id);
    meals.unshift(meal);
    if (meals.length > 10) meals = meals.slice(0, 10);
    localStorage.setItem('settletable_recent_meals', JSON.stringify(meals));
  } catch (err) {
    console.warn('Failed to save recent meal', err);
  }
}

function removeRecentMeal(mealId) {
  try {
    let meals = getRecentMeals();
    meals = meals.filter(m => m.meal_id !== mealId);
    localStorage.setItem('settletable_recent_meals', JSON.stringify(meals));
  } catch (err) {
    console.warn('Failed to remove recent meal', err);
  }
  renderWelcome();
}

// --- The last bill, kept for when there is no signal (SPEC offline-support) ---
const SAVED_BILL_KEY = 'settletable_saved_bill';
const SAVED_BILL_MAX_MS = 24 * 60 * 60 * 1000;
const OFFLINE_RETRY_MS = 5000;
let offlineTimer = null;
let offlineAttempt = null;

/** Only what this person needs to remember their own part. Never payment details or credentials. */
function summarizeBill(snap) {
  const me = snap.current_participant_id;
  const nameOf = id => snap.participants?.find(p => p.id === id)?.name || id;
  return {
    v: 1,
    meal_id: snap.meal_id,
    name: nameOf(me),
    account: snap.account_seat === true,
    finalized: Boolean(snap.finalized),
    settled: Boolean(snap.settlement?.is_settled),
    share_sen: snap.calculation?.consumption?.find(c => c.participant_id === me)?.sen ?? null,
    items: (snap.claims || []).filter(c => c.participant_id === me).flatMap(c => {
      const item = snap.receipt?.items?.find(i => i.id === c.item_id);
      return item ? [{ label: item.label, portion: formatRat(c.quantity), of: formatRat(item.quantity), line_sen: item.line_sen }] : [];
    }),
    transfers: (snap.settlement?.suggested_transfers || []).filter(t => t.sender_id === me || t.receiver_id === me)
      .map(t => ({ pay: t.sender_id === me, name: nameOf(t.sender_id === me ? t.receiver_id : t.sender_id), sen: t.amount_sen })),
  };
}

function saveBill(snap) {
  try {
    localStorage.setItem(SAVED_BILL_KEY, JSON.stringify({ ...summarizeBill(snap), saved_at: Date.now() }));
  } catch {
    forgetSavedBill(); // better none than one that is out of date
  }
}

/** The saved bill, or null. Deletes one that is too old or cannot be read. */
function readSavedBill() {
  try {
    const bill = JSON.parse(localStorage.getItem(SAVED_BILL_KEY));
    if (!bill) return null;
    const age = Date.now() - bill.saved_at;
    if (bill.v === 1 && age >= -60000 && age < SAVED_BILL_MAX_MS && Array.isArray(bill.items) && Array.isArray(bill.transfers)) return bill;
  } catch {
    // Deleted below.
  }
  forgetSavedBill();
  return null;
}

function forgetSavedBill(mealId = null) {
  try {
    if (mealId && JSON.parse(localStorage.getItem(SAVED_BILL_KEY))?.meal_id !== mealId) return;
  } catch {
    // Unreadable: delete it.
  }
  try {
    localStorage.removeItem(SAVED_BILL_KEY);
  } catch {
    // Without storage there is nothing to delete.
  }
}

function renderSavedBill(bill) {
  const when = new Date(bill.saved_at).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' });
  const items = bill.items.map(i => `
        <li><span><bdi>${escapeHtml(String(i.label))}</bdi></span>
          <span class="saved-bill-portion">${escapeHtml(String(i.portion))} of ${escapeHtml(String(i.of))}${i.line_sen ? `, item ${formatSen(i.line_sen)}` : ''}</span></li>`).join('');
  const transfers = bill.transfers.map(t => `
        <li>${t.pay ? 'You pay' : 'You get'} <strong>${formatSen(t.sen)}</strong> ${t.pay ? 'to' : 'from'} <bdi>${escapeHtml(String(t.name))}</bdi></li>`).join('');
  return `
    <section class="card saved-bill" id="saved-bill" aria-labelledby="saved-bill-title">
      <h2 class="card-title" id="saved-bill-title"><bdi>${escapeHtml(String(bill.meal_id))}</bdi></h2>
      <p class="card-desc">The last bill you opened, as <bdi>${escapeHtml(String(bill.name))}</bdi>. Saved ${escapeHtml(when)}; it may have changed since.</p>
      ${bill.share_sen === null ? '' : `<p class="saved-bill-share">Your share <strong>${formatSen(bill.share_sen)}</strong></p>`}
      ${bill.finalized ? '' : '<p class="card-desc">This bill was not final yet.</p>'}
      ${transfers ? `<ul class="saved-bill-transfers">${transfers}</ul>` : bill.settled ? '<p>Everyone had settled up.</p>' : ''}
      ${bill.transfers.some(t => t.pay) ? '<p class="card-desc">Payment numbers and QR codes are not kept offline.</p>' : ''}
      ${items ? `<h3 class="saved-bill-subtitle">Your items</h3><ul class="saved-bill-items">${items}</ul>` : '<p class="card-desc">You had no items yet.</p>'}
    </section>`;
}

function stopOfflineRetry() {
  clearInterval(offlineTimer);
  if (offlineAttempt) window.removeEventListener('online', offlineAttempt);
  offlineTimer = null;
  offlineAttempt = null;
}

/** Shown when the site cannot be reached. Calls retry once it can. Asks for the settings, which
 *  start() needs anyway, and waits longer each time, so a slow connection gets through too. */
function renderOffline(retry) {
  stopOfflineRetry();
  clearAlerts();
  resetToStandaloneView();
  const bill = readSavedBill();
  const app = document.getElementById('app');
  app.innerHTML = `
    <section class="card offline-card" aria-labelledby="offline-title">
      <h1 class="card-title" id="offline-title" tabindex="-1">Can't reach SettleTable</h1>
      <p class="card-desc">Check your connection. This page opens by itself once it gets through.</p>
      <button type="button" class="btn btn-primary btn-block" id="offline-retry-btn">Try again</button>
      <p class="card-desc offline-status" id="offline-status" role="status"></p>
    </section>
    ${bill ? renderSavedBill(bill) : ''}`;
  document.getElementById('offline-title').focus({ preventScroll: true });

  let tries = 0;
  let running = null; // { id, started } of the try in progress
  let asked = false;
  let waitMs = 5000;
  const status = document.getElementById('offline-status');
  const attempt = async (event) => {
    const urgent = event?.type === 'click' || event?.type === 'online';
    if (event?.type === 'click') {
      asked = true;
      status.textContent = 'Trying…';
    }
    // A tap or a new connection starts afresh rather than wait out a try that may hang for 20 seconds.
    // Not more often than every 3 seconds, so taps cannot pile up hung requests.
    if (running && !(urgent && Date.now() - running.started > 3000)) return;
    const id = ++tries;
    running = { id, started: Date.now() };
    waitMs = Math.min(waitMs * 2, 20000);
    try {
      const cfg = await apiCall('/api/public-config', 'GET', null, {}, waitMs);
      if (offlineAttempt !== attempt || running?.id !== id) return; // the person moved on, or a newer try runs
      if (cfg.ok) state.publicConfig = cfg;
      stopOfflineRetry();
      retry();
    } catch (err) {
      if (offlineAttempt !== attempt || running?.id !== id) return;
      if (!err.unreachable) {
        // The app answered, with an error such as busy: that is not being offline. Show it as before.
        stopOfflineRetry();
        retry();
        return;
      }
      if (asked) status.textContent = 'Still no connection.';
      asked = false;
    } finally {
      if (running?.id === id) running = null;
    }
  };
  offlineAttempt = attempt;
  offlineTimer = setInterval(() => { if (document.visibilityState === 'visible') attempt(); }, OFFLINE_RETRY_MS);
  window.addEventListener('online', attempt);
  document.getElementById('offline-retry-btn').addEventListener('click', attempt);
}

function loadTurnstileScript() {
  if (window.turnstile || document.getElementById('cf-turnstile-script')) {
    return Promise.resolve();
  }
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.id = 'cf-turnstile-script';
    s.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
    s.async = true;
    s.defer = true;
    s.onload = () => resolve();
    s.onerror = (e) => reject(new Error('Failed to load Turnstile script'));
    document.head.appendChild(s);
  });
}

async function renderWelcome() {
  stopPolling();
  state.mealId = null;
  state.snapshot = null;
  state.currentUserId = null;
  state.isOrganizer = false;
  const headerStatus = document.getElementById('header-user-status');
  if (headerStatus) headerStatus.innerHTML = '';
  syncHeaderHeight();

  await ensurePublicConfig();
  renderHeaderAccount();

  const isCreationEnabled = Boolean(state.publicConfig?.public_creation_enabled);
  const sitekey = state.publicConfig?.turnstile_sitekey;
  const recentMeals = getRecentMeals();

  const app = document.getElementById('app');

  let createSectionHtml = '';
  if (isCreationEnabled) {
    createSectionHtml = `
      <div class="card">
        <h2 class="card-title">Create a Meal Room</h2>
        
        <form id="create-meal-form">
          <div class="form-group">
            <label for="create-meal-id">Meal Name / Title</label>
            <input type="text" id="create-meal-id" placeholder="e.g. Friday Hai Di Lao" required maxlength="60">
          </div>
          
          <div class="form-group">
            <label for="create-org-name">Your Name (Organizer)</label>
            <input type="text" id="create-org-name" placeholder="e.g. Alice" required maxlength="40">
          </div>

          <div class="form-group">
            <label for="create-diners">Diners (Optional, comma-separated)</label>
            <input type="text" id="create-diners" placeholder="e.g. Bob, Charlie, Dave" maxlength="200">
          </div>

          ${sitekey ? `<div class="form-group"><div id="turnstile-container" style="min-height: 65px; display: flex; align-items: center;"></div></div>` : ''}

          <button type="submit" id="create-meal-submit-btn" class="btn btn-primary btn-block">Create Meal Room</button>
        </form>
      </div>
    `;
  } else {
    createSectionHtml = `
      <div class="card" style="border-left: 4px solid var(--accent-indigo, #6366f1);">
        <h2 class="card-title" style="color: var(--text-heading);">Host Administrative Mode</h2>
        <p class="card-desc">Public self-service meal room creation is currently disabled on this server.</p>
        <div class="alert alert-info" style="margin: 0; font-size: 0.85rem; line-height: 1.45;">
          If you have been invited to an existing meal, enter the room ID below or click the invitation link provided by your meal organizer.
        </div>
      </div>
    `;
  }

  let recentMealsHtml = '';
  if (recentMeals.length > 0) {
    const rows = recentMeals.map(m => {
      const isOrg = m.role === 'organizer';
      const badgeClass = isOrg ? 'badge-organizer' : 'badge-diner';
      const roleText = isOrg ? 'Organizer' : 'Diner';
      const dateStr = m.created_at ? new Date(m.created_at).toLocaleDateString() : '';
      return `
        <div class="recent-meal-row">
          <div class="recent-meal-info">
            <div class="recent-meal-title-line">
              <span>${escapeHtml(m.title || m.meal_id)}</span>
              <span class="badge ${badgeClass}">${roleText}</span>
            </div>
            <div class="recent-meal-meta">${escapeHtml(m.meal_id)}${dateStr ? ` &bull; ${dateStr}` : ''}</div>
          </div>
          <div class="recent-meal-actions">
            <button type="button" class="btn btn-secondary btn-sm recent-meal-open-btn" data-meal="${escapeHtml(m.meal_id)}">Open Room</button>
            <button type="button" class="btn-remove-recent" data-remove="${escapeHtml(m.meal_id)}" title="Remove from device list" aria-label="Remove ${escapeHtml(m.title || m.meal_id)} from list">✕</button>
          </div>
        </div>
      `;
    }).join('');

    recentMealsHtml = `
      <div class="card" id="recent-meals-card">
        <h2 class="card-title">Recent Meals on this Device</h2>
        <div class="recent-meals-list">
          ${rows}
        </div>
        <details class="session-info-details">
          <summary>About device sessions</summary>
          <p>Rooms reopen automatically while your browser session remains active. SettleTable uses private cookies instead of passwords.</p>
        </details>
      </div>
    `;
  }

  const myMealsHint = isSignedIn()
    ? `<p class="account-landing-hint welcome-account-hint">Signed in as <strong>${escapeHtml(accountName())}</strong>. <a href="${MY_MEALS_ROUTE}">Open My meals</a></p>`
    : '';

  // Google's app check needs the home page to say what SettleTable does and why it asks for an account.
  const accountNote = state.publicConfig?.accounts_enabled && !isSignedIn()
    ? `<p class="welcome-account-note">You don't need an account. If you sign in, your name and email are used to sign you in and keep your meals together on any device. See the <a href="/privacy" target="_blank" rel="noopener">Privacy policy</a>.</p>`
    : '';

  app.innerHTML = `
    <section class="welcome-intro">
      <h1>Split the restaurant bill fairly</h1>
      <p>Scan or type in the receipt, let everyone pick what they ate, and SettleTable works out what each person owes, including tax and service charge.</p>
      ${accountNote}
    </section>
    ${myMealsHint}
    ${createSectionHtml}
    ${recentMealsHtml}
    <div class="card">
      <h2 class="card-title">Open Existing Meal</h2>
      <form id="open-meal-form">
        <div class="form-group">
          <label for="open-meal-id">Meal ID</label>
          <input type="text" id="open-meal-id" placeholder="e.g. friday-hotpot-a8f2k9b4c1" required>
        </div>
        <button type="submit" class="btn btn-secondary btn-block">Enter Meal Room</button>
      </form>
    </div>

    <div style="text-align: center; margin-top: 16px;">
      <button id="welcome-clear-session-btn" class="btn btn-secondary btn-sm" style="font-size: 0.85rem; color: var(--text-muted);" title="Clear current session cookie">
        Log Out / Clear Active Session
      </button>
    </div>
  `;

  // Attach event listeners
  document.getElementById('welcome-clear-session-btn')?.addEventListener('click', handleLeaveRoom);

  // Recent meals actions
  document.querySelectorAll('.recent-meal-open-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const mealId = btn.getAttribute('data-meal');
      if (mealId) window.location.hash = `#/meal/${mealId}`;
    });
  });

  document.querySelectorAll('.btn-remove-recent').forEach(btn => {
    btn.addEventListener('click', () => {
      const mealId = btn.getAttribute('data-remove');
      if (mealId) removeRecentMeal(mealId);
    });
  });

  document.getElementById('open-meal-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    const mealId = document.getElementById('open-meal-id').value.trim();
    if (mealId) {
      window.location.hash = `#/meal/${mealId}`;
    }
  });

  // Render Turnstile widget if enabled and container exists
  if (isCreationEnabled && sitekey) {
    loadTurnstileScript().then(() => {
      if (window.turnstile && document.getElementById('turnstile-container')) {
        try {
          state.turnstileWidgetId = window.turnstile.render('#turnstile-container', {
            sitekey: sitekey,
            action: 'public_create_meal',
            theme: 'dark',
          });
        } catch (err) {
          console.warn('Failed to render Turnstile widget:', err);
        }
      }
    }).catch(err => {
      console.warn('Turnstile script failed to load:', err);
    });
  }

  const recentDiners = isCreationEnabled && isSignedIn() ? setupRecentDiners() : null;

  // Handle Create Meal submission
  document.getElementById('create-meal-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const title = (document.getElementById('create-meal-id')?.value || '').trim();
    const customMealId = title || null;
    const orgName = document.getElementById('create-org-name').value.trim();
    let diners = typedDiners(document.getElementById('create-diners').value);
    if (recentDiners) {
      const problem = recentDiners.problem(diners);
      if (problem) {
        showAlert(problem, 'error');
        return;
      }
      diners = recentDiners.addTo(diners);
    }

    let turnstileToken = null;
    if (window.turnstile && state.turnstileWidgetId !== undefined) {
      turnstileToken = window.turnstile.getResponse(state.turnstileWidgetId);
      if (!turnstileToken && sitekey) {
        showAlert('Please complete the anti-abuse verification before creating your room.', 'error');
        return;
      }
    }

    let idempotencyKey;
    if (window.crypto && window.crypto.getRandomValues) {
      const bytes = new Uint8Array(16);
      window.crypto.getRandomValues(bytes);
      idempotencyKey = 'idemp-' + Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
    } else {
      idempotencyKey = 'idem-' + Math.random().toString(36).substring(2) + Date.now().toString(36);
    }

    const submitBtn = document.getElementById('create-meal-submit-btn');
    try {
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = 'Creating private room...';
      }
      showAlert('Creating your private meal room...', 'info');

      const payload = {
        meal_title: title,
        organizer_name: orgName,
        diners: diners,
        turnstile_token: turnstileToken,
        idempotency_key: idempotencyKey,
        custom_meal_id: customMealId,
      };

      const res = await apiCall('/api/meals/public-create', 'POST', payload);
      if (res?.ok && res.meal_id) {
        saveRecentMeal({
          meal_id: res.meal_id,
          title: res.meal_title || title,
          role: 'organizer',
          created_at: Date.now(),
        });
        if (res.organizer_claim?.claim_url) {
          state.emergencyRecoveryUrl = res.organizer_claim.claim_url;
          state.emergencyRecoveryMealId = res.meal_id;
        }
        showAlert('Meal room created! Establishing your organizer session...', 'success');
        window.location.hash = `#/meal/${res.meal_id}`;
      } else {
        throw new Error(res?.error || 'Unknown error');
      }
    } catch (err) {
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = '🚀 Create Private Meal Room';
      }
      if (window.turnstile && state.turnstileWidgetId !== undefined) {
        try { window.turnstile.reset(state.turnstileWidgetId); } catch {}
      }
      let msg = err.message || '';
      if (msg.includes('rate_limit_exceeded')) {
        msg = 'Too many rooms created recently. Please wait a moment before trying again.';
      } else if (msg.includes('capacity_exceeded')) {
        msg = 'Server room capacity reached. Please contact the administrator.';
      } else if (msg.includes('public_creation_disabled')) {
        msg = 'Public self-service meal creation is currently disabled by the host administrator.';
      } else if (msg.includes('turnstile_verification_failed') || msg.includes('turnstile_token_reused')) {
        msg = 'Anti-bot verification failed or expired. Please solve the challenge again.';
      } else if (msg.includes('ambiguous_participant_name')) {
        msg = 'Participant names must be distinct. Two diners cannot share the same name.';
      }
      showAlert(`Failed to create meal: ${msg}`, 'error');
    }
  });
}

// --- Does joining replace an organizer session? ---
// The browser holds one guest session, in a cookie the page can't read. So remember which meal it organizes, and ask.
const ORGANIZER_MEAL_KEY = 'settletable_organizer_meal';

function rememberOrganizerSession(snap) {
  try {
    if (snap.is_organizer && !snap.account_seat) localStorage.setItem(ORGANIZER_MEAL_KEY, snap.meal_id);
    else if (localStorage.getItem(ORGANIZER_MEAL_KEY) === snap.meal_id) localStorage.removeItem(ORGANIZER_MEAL_KEY);
  } catch {
    // Without storage there is no warning.
  }
}

/** A warning when joining here would end a live organizer session, else ''. When it can't be checked: the warning. */
async function organizerSessionNotice(joining) {
  let last = null;
  try { last = localStorage.getItem(ORGANIZER_MEAL_KEY); } catch { /* no storage */ }
  // The list of recent meals also covers a meal made before this was remembered.
  const meals = new Set([last, ...getRecentMeals().filter(m => m?.role === 'organizer').map(m => m.meal_id)].filter(Boolean));
  const held = await Promise.all([...meals].map(async (mealId) => {
    try {
      const snap = await apiCall(`/api/meals/${encodeURIComponent(mealId)}/snapshot`, 'GET', null, {}, 5000);
      return snap.is_organizer && !snap.account_seat;
    } catch (err) {
      return ![401, 403, 404].includes(err.status);
    }
  }));
  if (!held.includes(true)) return '';
  return `
        <div class="alert alert-conflict" style="margin-bottom: 20px; font-size: 0.85rem; line-height: 1.45;">
          <div>
            <strong>⚠️ Same-Browser Profile Notice:</strong> ${joining} will <strong>replace your Organizer session</strong> in this browser. To join as a diner as well, use a <strong>Private / Incognito window</strong>.
          </div>
        </div>`;
}

/** Fills the page's place for the warning. The answer is a question to ask before joining: may it go on? Not when
    the warning came only after the button was pressed, so that nobody misses it, and not when the page was left. */
function showOrganizerNotice(joining) {
  const place = document.getElementById('organizer-session-notice');
  let checked = false;
  const notice = organizerSessionNotice(joining).then((html) => { place.innerHTML = html; checked = true; return html; });
  return async () => checked || (!await notice && place.isConnected);
}

// --- View 2: Invitation Landing Screen ---
async function renderInviteLanding(token) {
  stopPolling();
  document.getElementById('header-user-status').innerHTML = '';
  const app = document.getElementById('app');
  app.innerHTML = `
    <div class="loading-state">
      <div class="spinner"></div>
      <p>Verifying invitation token...</p>
    </div>
  `;

  try {
    // Send token strictly in request body to POST /api/invitations/inspect to prevent token exposure in access logs
    const inspection = await apiCall('/api/invitations/inspect', 'POST', { invitation_token: token });
    if (!inspection?.ok || !inspection.valid) {
      const reasonMap = {
        expired: 'This invitation has expired.',
        consumed: 'This invitation was already used.',
        revoked: 'This invitation was revoked by the organizer.',
        not_found: 'Invitation not found. Please check your link.',
        invalid_token: 'Invalid invitation link format.',
      };
      app.innerHTML = `
        <div class="card">
          <h2 class="card-title" style="color: var(--accent-rose)">Invitation Invalid</h2>
          <p class="card-desc">${reasonMap[inspection?.reason] || 'This link cannot be redeemed.'}</p>
          <a href="#/" class="btn btn-secondary btn-block">Go to Home</a>
        </div>
      `;
      return;
    }

    // Valid invitation card
    app.innerHTML = `
      <div class="card">
        <h2 class="card-title">You're Invited to Dine!</h2>
        <p class="card-desc">Join meal <strong>${escapeHtml(inspection.meal_id)}</strong> to view the bill and claim your portion.</p>
        
        <div style="background: var(--bg-main); padding: 14px; border-radius: var(--radius-md); margin-bottom: 16px;">
          <div style="font-size: 0.85rem; color: var(--text-muted);">Joining as:</div>
          <div style="font-size: 1.25rem; font-weight: 700; color: #a7f3d0;">${escapeHtml(inspection.participant_name)}</div>
        </div>

        <div id="organizer-session-notice" role="alert"></div>

        ${accountLandingHint(`#/invite/${token}`)}

        <button id="redeem-btn" class="btn btn-success btn-block" style="font-size: 1.05rem; margin-bottom: 10px;">
          Accept & Join Meal
        </button>

        <a href="#/" class="btn btn-secondary btn-block">Cancel & Return to Home</a>
      </div>
    `;

    const mayJoin = showOrganizerNotice('Accepting this invitation');
    document.getElementById('redeem-btn').addEventListener('click', async () => {
      try {
        const btn = document.getElementById('redeem-btn');
        btn.disabled = true;
        btn.textContent = 'Joining...';
        if (!await mayJoin()) {
          btn.disabled = false;
          btn.textContent = 'Accept & Join Meal';
          return;
        }

        // Send token strictly in request body to prevent URL logging in reverse proxy / Gunicorn access logs
        const redeemRes = await apiCall(`/api/meals/${inspection.meal_id}/invitations/redeem`, 'POST', { invitation_token: token });
        if (redeemRes?.ok) {
          // Sanitize URL immediately so refreshing doesn't re-trigger consumed token
          window.history.replaceState(null, '', `/#/meal/${inspection.meal_id}`);
          loadMeal(inspection.meal_id);
        }
      } catch (err) {
        showAlert(`Failed to join: ${err.message}`, 'error');
        document.getElementById('redeem-btn').disabled = false;
        document.getElementById('redeem-btn').textContent = 'Accept & Join Meal';
      }
    });

  } catch (err) {
    app.innerHTML = `
      <div class="card">
        <h2 class="card-title" style="color: var(--accent-rose)">Network Error</h2>
        <p class="card-desc">Could not connect to SettleTable server. ${escapeHtml(err.message)}</p>
        <a href="#/" class="btn btn-secondary btn-block">Go to Home</a>
      </div>
    `;
  }
}

// --- View 2-org: Organizer Claim & Recovery Landing Screen ---
async function renderOrganizerClaimLanding(token) {
  stopPolling();
  document.getElementById('header-user-status').innerHTML = '';
  const app = document.getElementById('app');
  app.innerHTML = `
    <div class="loading-state">
      <div class="spinner"></div>
      <p>Verifying organizer token...</p>
    </div>
  `;

  try {
    // Send token strictly in request body to POST /api/organizer-claims/inspect to prevent token exposure in access logs
    const inspection = await apiCall('/api/organizer-claims/inspect', 'POST', { claim_token: token });
    if (!inspection?.ok || !inspection.valid) {
      const reasonMap = {
        expired: 'This organizer setup / recovery link has expired.',
        consumed: 'This link has already been used to activate an organizer session.',
        revoked: 'This link was replaced or revoked by a newer recovery request.',
        not_found: 'Organizer link not found. Please verify the URL or ask the host administrator to run recovery.',
        invalid_token: 'Invalid organizer link format.',
      };
      app.innerHTML = `
        <div class="card" style="max-width: 500px; margin: 40px auto;">
          <h2 class="card-title" style="color: var(--accent-rose)">Organizer Link Invalid</h2>
          <p class="card-desc">${reasonMap[inspection?.reason] || 'This link cannot be redeemed.'}</p>
          <a href="#/" class="btn btn-secondary btn-block">Go to Home</a>
        </div>
      `;
      return;
    }

    // Valid organizer claim card
    app.innerHTML = `
      <div class="card" style="max-width: 500px; margin: 40px auto;">
        <h2 class="card-title">Organizer Access Setup</h2>
        <p class="card-desc">Activate your organizer session for meal <strong>${escapeHtml(inspection.meal_id)}</strong>.</p>
        
        <div style="background: var(--bg-main); padding: 14px; border-radius: var(--radius-md); margin-bottom: 16px;">
          <div style="font-size: 0.85rem; color: var(--text-muted);">Organizer:</div>
          <div style="font-size: 1.25rem; font-weight: 700; color: #a7f3d0;">${escapeHtml(inspection.organizer_name || 'Organizer')}</div>
        </div>

        <div class="alert alert-info" style="margin-bottom: 20px; font-size: 0.85rem; line-height: 1.45;">
          <div>
            <strong>🔑 Organizer Browser Activation:</strong><br>
            Activating will establish an authenticated Organizer session on this browser.
            Your session is stored in an encrypted, secure browser cookie.
          </div>
        </div>

        ${accountLandingHint(`#/claim/${token}`)}

        <button id="claim-org-btn" class="btn btn-success btn-block" style="font-size: 1.05rem; margin-bottom: 10px;">
          Activate Organizer Session
        </button>

        <a href="#/" class="btn btn-secondary btn-block">Cancel & Return to Home</a>
      </div>
    `;

    document.getElementById('claim-org-btn').addEventListener('click', async () => {
      const btn = document.getElementById('claim-org-btn');
      btn.disabled = true;
      btn.textContent = 'Activating session...';
      try {
        // Send token strictly in request body to prevent URL logging in reverse proxy / Gunicorn access logs
        const res = await apiCall(`/api/meals/${inspection.meal_id}/organizer-claims/claim`, 'POST', { claim_token: token });
        if (res?.ok) {
          window.history.replaceState(null, '', `/#/meal/${inspection.meal_id}`);
          loadMeal(inspection.meal_id);
        }
      } catch (err) {
        btn.disabled = false;
        btn.textContent = 'Activate Organizer Session';
        showAlert(`Failed to activate organizer session: ${err.message}`, 'error');
      }
    });

  } catch (err) {
    app.innerHTML = `
      <div class="card" style="max-width: 500px; margin: 40px auto;">
        <h2 class="card-title" style="color: var(--accent-rose)">Network Error</h2>
        <p class="card-desc">Could not connect to SettleTable server. ${escapeHtml(err.message)}</p>
        <a href="#/" class="btn btn-secondary btn-block">Go to Home</a>
      </div>
    `;
  }
}

// --- View 2b: General Table Join Landing ---
async function renderGeneralJoinLanding(mealId, infoMessage = null) {
  resetToStandaloneView(); // or a poll of the meal they came from could draw over this form
  const app = document.getElementById('app');

  app.innerHTML = `
    <div class="card" style="max-width: 500px; margin: 40px auto;">
      <h2 class="card-title">Join Dining Table</h2>
      <p class="card-desc">Request to join meal room <strong>${escapeHtml(mealId)}</strong></p>

      ${infoMessage ? `<div class="alert alert-info" style="margin-bottom: 16px;">${escapeHtml(infoMessage)}</div>` : ''}

      <div style="margin-bottom: 20px;">
        <label for="join-name-input" style="display: block; font-size: 0.85rem; font-weight: 600; margin-bottom: 6px; color: var(--text-heading);">
          Your Name at the Table
        </label>
        <input id="join-name-input" type="text" placeholder="e.g. Charlie" class="input" style="width: 100%; box-sizing: border-box; font-size: 1rem; padding: 10px 12px;" />
        <div style="font-size: 0.8rem; color: var(--text-dim); margin-top: 4px;">
          Enter your name to request access.
        </div>
      </div>

      <div id="organizer-session-notice" role="alert"></div>

      <div id="join-error-box" style="display: none; margin-bottom: 16px;"></div>

      ${accountLandingHint(`#/join/${mealId}`)}

      <button id="submit-join-req-btn" class="btn btn-primary btn-block" style="font-size: 1.05rem; margin-bottom: 10px; min-height: 44px;">
        Request to Join
      </button>

      <button id="join-cancel-home-btn" class="btn btn-secondary btn-block" style="text-align: center; min-height: 44px; display: flex; align-items: center; justify-content: center; width: 100%;">
        Cancel & Return to Home
      </button>
    </div>
  `;

  const mayJoin = showOrganizerNotice('Joining');
  const nameInput = document.getElementById('join-name-input');
  const submitBtn = document.getElementById('submit-join-req-btn');
  const errorBox = document.getElementById('join-error-box');
  const cancelHomeBtn = document.getElementById('join-cancel-home-btn');

  if (cancelHomeBtn) {
    cancelHomeBtn.addEventListener('click', (e) => {
      e.preventDefault();
      clearJoinPolling();
      window.history.replaceState(null, '', '/#/');
      renderWelcome();
    });
  }

  nameInput.focus();

  const handleSubmit = async () => {
    const name = nameInput.value.trim();
    if (!name) {
      errorBox.className = 'alert alert-error';
      errorBox.textContent = 'Please enter your name.';
      errorBox.style.display = 'block';
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = 'Submitting Request...';
    errorBox.style.display = 'none';
    if (!await mayJoin()) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Request to Join';
      return;
    }

    try {
      const res = await apiCall(`/api/meals/${mealId}/join-requests`, 'POST', { display_name: name });
      if (res?.ok) {
        renderJoinWaitingState(mealId, res.request_id, res.claim_token, res.display_name);
      }
    } catch (err) {
      submitBtn.disabled = false;
      submitBtn.textContent = 'Request to Join';
      errorBox.className = 'alert alert-error';
      errorBox.style.display = 'block';
      const msg = err.message || '';
      if (msg.includes('active_join_request_exists') || msg.includes('409')) {
        errorBox.textContent = 'A join request is already pending for this diner. Please wait for the table organizer to approve your request.';
      } else if (msg.includes('resource_limit') || msg.includes('429')) {
        errorBox.textContent = 'Too many join requests have been made for this meal table. Please speak to the organizer directly.';
      } else if (msg.includes('invalid_join_target') || msg.includes('400') || msg.includes('404')) {
        errorBox.textContent = `Unable to request access for "${name}". Please check the spelling or ask the table organizer to add you.`;
      } else {
        errorBox.textContent = `Could not submit request: ${msg}`;
      }
    }
  };

  submitBtn.addEventListener('click', handleSubmit);
  nameInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') handleSubmit();
  });
}

function renderJoinWaitingState(mealId, requestId, claimToken, displayName) {
  clearJoinPolling();
  const app = document.getElementById('app');

  app.innerHTML = `
    <div class="card" style="max-width: 500px; margin: 40px auto;">
      <h2 class="card-title">Join Request Submitted</h2>
      <p class="card-desc">Waiting for the organizer to approve access for <strong>${escapeHtml(displayName)}</strong>.</p>

      <div class="loading-state" style="padding: 24px 0; text-align: center;">
        <div class="spinner"></div>
        <p style="margin-top: 14px; font-weight: 600; color: #a7f3d0;" id="join-poll-status-text">
          Awaiting table organizer confirmation...
        </p>
      </div>

      <div style="font-size: 0.85rem; color: var(--text-dim); text-align: center; margin-bottom: 20px; line-height: 1.4;">
        Please ask the organizer at the table to tap <strong>Approve</strong> on their screen.
      </div>

      <div id="join-status-alert" style="display: none; margin-bottom: 16px;"></div>

      <div style="display: flex; flex-direction: column; gap: 10px;">
        <button id="cancel-join-btn" class="btn btn-secondary btn-block" style="min-height: 44px;">
          Cancel Request
        </button>
        <button id="cancel-join-home-btn" class="btn btn-secondary btn-block" style="min-height: 44px; opacity: 0.85;">
          Cancel & Return to Home
        </button>
      </div>
    </div>
  `;

  const cancelBtn = document.getElementById('cancel-join-btn');
  if (cancelBtn) {
    cancelBtn.addEventListener('click', async () => {
      cancelBtn.disabled = true;
      cancelBtn.textContent = 'Cancelling Request...';
      clearJoinPolling();
      try {
        await apiCall(`/api/meals/${mealId}/join-requests/${requestId}/cancel`, 'POST', { claim_token: claimToken });
      } catch (err) {
        console.warn('Error cancelling join request on server:', err);
      }
      renderGeneralJoinLanding(mealId, 'Your join request was cancelled.');
    });
  }

  const cancelHomeBtn = document.getElementById('cancel-join-home-btn');
  if (cancelHomeBtn) {
    cancelHomeBtn.addEventListener('click', async () => {
      cancelHomeBtn.disabled = true;
      cancelHomeBtn.textContent = 'Cancelling...';
      clearJoinPolling();
      try {
        await apiCall(`/api/meals/${mealId}/join-requests/${requestId}/cancel`, 'POST', { claim_token: claimToken });
      } catch (err) {
        console.warn('Error cancelling join request on server:', err);
      }
      window.history.replaceState(null, '', '/#/');
      renderWelcome();
    });
  }

  const pollStatus = async () => {
    try {
      const inspectRes = await apiCall(`/api/meals/${mealId}/join-requests/${requestId}`, 'GET', null, {
        'X-Claim-Token': claimToken,
      });
      if (!joinPollTimer || !inspectRes?.ok) return;

      if (inspectRes.status === 'approved') {
        clearJoinPolling();
        const statusText = document.getElementById('join-poll-status-text');
        if (statusText) {
          statusText.textContent = 'Approved! Connecting to table...';
          statusText.style.color = 'var(--accent-emerald)';
        }

        const claimRes = await apiCall(`/api/meals/${mealId}/join-requests/${requestId}/claim`, 'POST', {
          claim_token: claimToken,
        });
        if (claimRes?.ok) {
          window.history.replaceState(null, '', `/#/meal/${mealId}`);
          loadMeal(mealId);
        }
      } else if (inspectRes.status === 'rejected') {
        clearJoinPolling();
        const alertBox = document.getElementById('join-status-alert');
        if (alertBox) {
          alertBox.className = 'alert alert-error';
          alertBox.textContent = 'The organizer declined your request to join.';
          alertBox.style.display = 'block';
        }
        const spinner = document.querySelector('.spinner');
        if (spinner) spinner.style.display = 'none';
        const statusText = document.getElementById('join-poll-status-text');
        if (statusText) statusText.textContent = 'Request Declined';
        if (cancelBtn) {
          cancelBtn.disabled = false;
          cancelBtn.textContent = 'Back to Table Join';
          cancelBtn.onclick = () => renderGeneralJoinLanding(mealId);
        }
      } else if (inspectRes.status === 'cancelled') {
        clearJoinPolling();
        const alertBox = document.getElementById('join-status-alert');
        if (alertBox) {
          alertBox.className = 'alert alert-info';
          alertBox.textContent = 'This join request was cancelled.';
          alertBox.style.display = 'block';
        }
        const spinner = document.querySelector('.spinner');
        if (spinner) spinner.style.display = 'none';
        const statusText = document.getElementById('join-poll-status-text');
        if (statusText) statusText.textContent = 'Request Cancelled';
        if (cancelBtn) {
          cancelBtn.disabled = false;
          cancelBtn.textContent = 'Back to Table Join';
          cancelBtn.onclick = () => renderGeneralJoinLanding(mealId);
        }
      } else if (inspectRes.status === 'expired') {
        clearJoinPolling();
        const alertBox = document.getElementById('join-status-alert');
        if (alertBox) {
          alertBox.className = 'alert alert-error';
          alertBox.textContent = 'This join request has expired.';
          alertBox.style.display = 'block';
        }
        const spinner = document.querySelector('.spinner');
        if (spinner) spinner.style.display = 'none';
        const statusText = document.getElementById('join-poll-status-text');
        if (statusText) statusText.textContent = 'Request Expired';
        if (cancelBtn) {
          cancelBtn.disabled = false;
          cancelBtn.textContent = 'Back to Table Join';
          cancelBtn.onclick = () => renderGeneralJoinLanding(mealId);
        }
      }
    } catch (err) {
      // transient network retry
    }
  };

  joinPollTimer = setInterval(pollStatus, 1500);
}

// --- View 3: Meal Room ---
async function loadMeal(mealId) {
  resetSimulationView();
  resetCheckoutDemoView();
  resetPaymentWatch();
  if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
    URL.revokeObjectURL(state.localPhotoUrl);
  }
  state.localPhotoUrl = null;
  state.mealId = mealId;
  state.notionParentId = '';
  state.notionToken = '';
  state.notionExport = null;
  state.allocationTargetId = null;
  state.expandedHybridItemIds.clear();
  state.activeMobileSheetItemId = null;
  state.selectedSplitDiners.clear();
  state.snapshot = null;
  state.payNotice = '';
  state.credentialConflict = false;
  renderHeaderAccount();
  const app = document.getElementById('app');
  app.innerHTML = `
    <div class="loading-state">
      <div class="spinner"></div>
      <p>Loading meal details...</p>
    </div>
  `;

  try {
    const snap = await apiCall(`/api/meals/${mealId}/snapshot`, 'GET', null, {}, 15000);
    // The person may have left, or opened another meal, while this was loading.
    if (state.mealId !== mealId) return;
    if (snap?.ok) {
      trustPayDetails();
      state.snapshot = snap;
      state.currentUserId = snap.current_participant_id;
      state.isOrganizer = snap.is_organizer;
      saveBill(snap);
      rememberOrganizerSession(snap);

      // If finalized, check Notion export status (both organizer and diners)
      if (snap.finalized) {
        try {
          const expRes = await apiCall(`/api/meals/${mealId}/export/notion`);
          if (expRes?.ok && expRes.export) {
            const expStatus = expRes.export.status;
            if (expStatus === 'completed' || expStatus === 'already_exported' || expStatus === 'failed' || expStatus === 'in_progress') {
              state.notionExport = expRes.export;
            }
          }
        } catch {
          // Non-critical, ignore
        }
        if (state.mealId !== mealId) return;
      }

      updateMealUI();
      loadSimulationReads(snap);
      loadCheckoutDemo(snap);
      loadPaymentWatch();
      startPolling();

      // If in-progress export, resume active polling for organizer
      if (snap.finalized && snap.is_organizer && state.notionExport && state.notionExport.status === 'in_progress') {
        pollNotionExportStatus();
      }
    }
  } catch (err) {
    if (state.mealId !== mealId) return;
    if (err.code === 'conflicting_credentials') {
      renderCredentialConflict(mealId);
      return;
    }
    if (err.unreachable) {
      renderOffline(() => loadMeal(mealId));
      return;
    }
    if (err.status === 401) {
      forgetSavedBill(mealId);
      if (accountsEnabled() && state.account?.signed_in) refreshAccountSession();
      const recent = getRecentMeals().find(m => m.meal_id === mealId);
      const isKnownOrg = recent?.role === 'organizer';
      const desc = isKnownOrg
        ? `Your organizer session for meal <strong>${escapeHtml(mealId)}</strong> is no longer active on this browser (it may have expired, been cleared, or replaced by another room).<br><br>To regain organizer access, use your saved <strong>Organizer Recovery Link</strong>, or generate a fresh link using the host CLI.`
        : `You are not authenticated for meal <strong>${escapeHtml(mealId)}</strong>. If you are a diner, open the invitation link sent by your organizer.`;

      app.innerHTML = `
        <div class="card">
          <h2 class="card-title" style="color: var(--accent-rose)">Session Required</h2>
          <p class="card-desc">${desc}</p>
          ${accountsEnabled() && !isSignedIn() ? `<a href="${escapeHtml(signinHref(`#/meal/${mealId}`))}" class="btn btn-primary btn-block" id="session-required-signin" style="margin-bottom: 10px;">Sign in to open this meal</a>` : ''}
          <a href="#/" class="btn btn-secondary btn-block">Back to Home</a>
          <button id="clear-invalid-session-btn" class="btn btn-secondary btn-block" style="margin-top: 10px;">Clear Active Session</button>
        </div>
      `;
      document.getElementById('clear-invalid-session-btn')?.addEventListener('click', handleLeaveRoom);
    } else {
      app.innerHTML = `
        <div class="card">
          <h2 class="card-title">Error Loading Meal</h2>
          <p class="card-desc">${escapeHtml(err.message)}</p>
          <a href="#/" class="btn btn-secondary btn-block">Back to Home</a>
        </div>
      `;
    }
  }
}

function updateMealUI() {
  window.settletable = { state, updateMealUI, navigateToWorkflowSection, navigateAfterReceiptReview };
  const snap = state.snapshot;
  if (!snap) return;

  // Preserve receipt drafts during conflict recovery, including closing the sheet.
  const draftSelector = state.allocationConflictPending
    ? '#new-item-label, #new-item-qty, #new-item-price, [id^="ocr-item-"], [id^="ocr-adj-"], #ocr-edit-included-tax, [id^="edit-item-"]'
    : '#new-item-label, #new-item-qty, #new-item-price, [id^="edit-item-"]';
  const conflictDrafts = Array.from(document.querySelectorAll(draftSelector)).map(el => [el.id, el.value]);
  const scopeDrafts = Array.from(document.querySelectorAll('details[data-service-scope]')).map(details => {
    const inputs = [...details.querySelectorAll('.service-scope-item')];
    const dirty = inputs.some(input => input.checked !== input.defaultChecked);
    return { adjustment: details.dataset.serviceScope, open: details.open,
      revision: details.dataset.financialRevision, warned: !!details.querySelector('.scope-draft-warning'),
      selected: dirty ? inputs.map(input => [input.value, input.checked]) : null };
  }).filter(draft => draft.open || draft.selected);
  const moneyDrafts = readMoneyDrafts();
  const activeElem = document.activeElement;
  const previousSheet = document.getElementById('hybrid-bottom-sheet');
  const sheetFocus = previousSheet?.contains(activeElem) ? focusDescriptor(activeElem) : null;
  const activeId = activeElem?.id;
  const selectionStart = activeElem?.selectionStart;
  const selectionEnd = activeElem?.selectionEnd;

  const currentParentId = document.getElementById('notion-parent-id')?.value;
  if (currentParentId !== undefined && currentParentId !== '') {
    state.notionParentId = currentParentId;
  }
  const currentToken = document.getElementById('notion-token')?.value;
  if (currentToken !== undefined && currentToken !== '') {
    state.notionToken = currentToken;
  }

  const restoreFocus = () => {
    restoreMoneyDrafts(moneyDrafts);
    for (const [id, value] of conflictDrafts) {
      const el = document.getElementById(id);
      if (el) el.value = value;
    }
    for (const draft of scopeDrafts) {
      const details = Array.from(document.querySelectorAll('details[data-service-scope]'))
        .find(el => el.dataset.serviceScope === draft.adjustment);
      if (!details) continue;
      details.open = draft.open;
      if (draft.selected) {
        if (draft.warned || draft.revision !== String(snap.financial_revision)) {
          details.open = true;
          const warning = document.createElement('p');
          warning.className = 'scope-draft-warning';
          warning.setAttribute('role', 'status');
          warning.textContent = 'Receipt changed while you were editing this selection. Review the latest receipt and your selection before applying it.';
          details.insertBefore(warning, details.querySelector('summary')?.nextSibling || null);
        }
        const selected = new Map(draft.selected);
        for (const input of details.querySelectorAll('.service-scope-item')) {
          if (selected.has(input.value)) input.checked = selected.get(input.value);
        }
      }
    }
    const sheet = document.getElementById('hybrid-bottom-sheet');
    if (sheet) {
      (findDescribedElement(sheet, sheetFocus) || sheetFocusables(sheet)[0] || sheet).focus({ preventScroll: true });
      return;
    }
    if (previousSheet) {
      const trigger = findDescribedElement(document, sheetTrigger);
      sheetTrigger = null;
      if (trigger) trigger.focus({ preventScroll: true });
      return;
    }
    if (activeId) {
      const el = document.getElementById(activeId);
      if (el) {
        // A result shown once after KaiPay keeps the keyboard's place, but never pulls the page back to it.
        el.focus({ preventScroll: el.classList.contains('allocation-simulation') });
        if (typeof selectionStart === 'number' && typeof selectionEnd === 'number') {
          try {
            el.setSelectionRange(selectionStart, selectionEnd);
          } catch {}
        }
      }
    }
  };

  // Header Status
  const user = snap.participants?.find(p => p.id === state.currentUserId);
  const userName = user ? user.name : 'Unknown';
  const roleBadge = state.isOrganizer 
    ? '<span class="badge badge-organizer" title="Organizer">👑 <span class="badge-role-text">Organizer</span></span>' 
    : '<span class="badge badge-diner" title="Diner">🍽️ <span class="badge-role-text">Diner</span></span>';
  
  document.getElementById('header-user-status').innerHTML = `
    <div class="header-participant-info">
      ${roleBadge}
      <span class="header-username" title="Participant: ${escapeHtml(userName)}">${escapeHtml(userName)}</span>
    </div>
    <button id="manual-refresh-btn" class="btn btn-secondary btn-sm" title="Refresh Snapshot">⟳</button>
    <button id="header-leave-btn" class="btn btn-secondary btn-sm btn-leave" title="Exit room and clear session cookie">Leave Room</button>
  `;
  document.getElementById('manual-refresh-btn')?.addEventListener('click', () => fetchSnapshot(true));
  document.getElementById('header-leave-btn')?.addEventListener('click', handleLeaveRoom);
  syncHeaderHeight();

  const app = document.getElementById('app');
  let html = '';

  // 1. Status Bar Card
  const finalized = snap.finalized;
  const reviewConfirmed = Boolean(snap.review);
  const issues = snap.issues || [];

  let statusBadge = '<span class="badge badge-pending">Drafting</span>';
  if (finalized) {
    statusBadge = '<span class="badge badge-verified">Finalized ✓</span>';
  } else if (reviewConfirmed) {
    statusBadge = '<span class="badge badge-verified">Review Verified ✓</span>';
  }

  html += `
    <div class="card room-status-card">
      <div class="room-status-inner">
        <div class="room-status-left">
          <div class="room-status-breadcrumbs">
            ${isSignedIn() ? `
            <a href="${MY_MEALS_ROUTE}" class="room-home-link room-my-meals-link" title="Back to My meals">
              <span class="room-home-arrow" aria-hidden="true">←</span> My meals
            </a>` : `
            <a href="#/" class="room-home-link" title="Return to Home Screen">
              <span class="room-home-arrow">←</span> Home
            </a>`}
            <span class="room-breadcrumb-sep">/</span>
            <span class="room-badge-label">Room</span>
          </div>
          <h2 class="room-title">${escapeHtml(snap.meal_id)}</h2>
        </div>
        <div class="room-status-right">
          ${statusBadge}
          <div class="room-revision-label">Revision ${snap.revision}</div>
        </div>
      </div>
    </div>
  `;

  if (state.emergencyRecoveryUrl && state.emergencyRecoveryMealId === (state.mealId || snap.meal_id)) {
    html += `
      <div class="alert alert-warning" id="organizer-emergency-banner" style="margin-bottom: 16px;">
        <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 6px;">
          <div style="font-weight: 600;">⚠️ One-Time Organizer Recovery Link</div>
          <button type="button" id="dismiss-emergency-claim-btn" class="btn btn-secondary btn-sm" style="padding: 2px 8px; font-size: 0.75rem;">Dismiss</button>
        </div>
        <p class="recovery-banner-intro" style="margin: 0 0 8px 0; font-size: 0.85rem; line-height: 1.4;">
          ${recoveryBannerIntro(snap)}
        </p>
        <div style="display: flex; gap: 8px; align-items: center; flex-wrap: wrap;">
          <input type="text" readonly value="${escapeHtml(state.emergencyRecoveryUrl)}" id="emergency-claim-url-input" style="flex: 1; min-width: 220px; font-size: 0.8rem; background: var(--surface-bg); padding: 6px 10px; border: 1px solid var(--border-subtle); border-radius: 4px;" />
          <button type="button" class="btn btn-secondary btn-sm" id="copy-emergency-claim-btn">Copy Link</button>
        </div>
      </div>
    `;
  }

  html += renderAccountSaveCard(snap);

  // Quick navigation for organizers
  if (state.isOrganizer) {
    html += `
      <div class="organizer-quick-nav" style="display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap;">
        <button type="button" class="btn btn-secondary btn-sm" id="quick-nav-sharing-btn" style="border-color: #818cf8; color: #818cf8; font-weight: 600;">
          👥 Sharing & Access ▾
        </button>
      </div>
    `;
  }

  // 2. Finalized View: Apportionment Breakdown, Restaurant Funding & Peer Settlements
  if (finalized && snap.calculation) {
    html += renderFinalizedCalculation(snap);
    html += renderRestaurantFundingCard(snap);
    html += renderPeerSettlementCard(snap);
    html += renderCheckoutDemoCard(snap);
    if (state.isOrganizer) {
      html += renderSharingAndAccessSection(snap);
    }
    app.innerHTML = html;
    bindEvents(snap);
    bindAccountSaveCard();
    restoreFocus();
    syncAlertContainerPlacement();
    return;
  }

  // 3. Organizer Section: Receipt Entry & Review
  if (state.isOrganizer) {
    html += renderOrganizerSection(snap);
  }

  // 4. Claims Section (Both Organizer & Diners)
  html += renderClaimsSection(snap);

  // 5. Organizer Finalize Action
  if (state.isOrganizer && !finalized) {
    const issues = snap.issues || [];
    const hasItems = Boolean(snap.receipt?.items?.length > 0);
    const hasClaimIssues = issues.includes('incomplete_quantity') || issues.includes('pending_claim');
    const canFinalize = hasItems && reviewConfirmed && issues.length === 0;

    let warningHtml = '';
    if (!reviewConfirmed) {
      warningHtml += '<div class="finalize-warning" role="status" aria-live="polite" tabindex="-1" style="color: var(--accent-amber); font-size: 0.85rem; margin-bottom: 8px;">⚠️ Receipt must be verified before finalization.</div>';
    }
    if (!hasItems) {
      warningHtml += '<div class="finalize-warning" role="status" aria-live="polite" tabindex="-1" style="color: var(--accent-amber); font-size: 0.85rem; margin-bottom: 8px;">⚠️ Add receipt items before finalization.</div>';
    } else if (issues.includes('pending_claim')) {
      warningHtml += `<div class="finalize-warning" role="status" aria-live="polite" tabindex="-1" style="color: var(--accent-amber); font-size: 0.85rem; margin-bottom: 8px;">
        ⚠️ Item allocations need re-confirmation after receipt changes.
        <button type="button" id="reconfirm-all-btn" class="btn btn-warning btn-sm" style="margin-left: 8px; padding: 2px 10px; font-size: 0.8rem; vertical-align: middle;">Re-confirm Allocations</button>
      </div>`;
    } else if (issues.includes('incomplete_quantity')) {
      warningHtml += '<div class="finalize-warning" role="status" aria-live="polite" tabindex="-1" style="color: var(--accent-amber); font-size: 0.85rem; margin-bottom: 8px;">⚠️ All items must be fully claimed before finalization.</div>';
    } else if (issues.length > 0) {
      warningHtml += `<div class="finalize-warning" role="status" aria-live="polite" tabindex="-1" style="color: var(--accent-amber); font-size: 0.85rem; margin-bottom: 8px;">⚠️ Issues detected: ${escapeHtml(issues.join(', '))}</div>`;
    }

    html += `
      <div id="finalize-section" class="card" style="border-color: ${canFinalize ? 'var(--accent-emerald)' : 'var(--border-subtle)'};">
        <h3 id="finalize-heading" class="card-title workflow-section-heading" tabindex="-1">Seal & Finalize Meal</h3>
        <p class="card-desc">Once all items are claimed and verified, finalize to lock claims and compute individual shares.</p>
        
        ${warningHtml}

        <div id="finalize-btn-wrapper" class="finalize-btn-wrapper ${!canFinalize ? 'is-disabled' : ''}">
          <button id="finalize-btn" class="btn btn-success btn-block" ${!canFinalize ? 'disabled' : ''}>
            Finalize & Calculate Bill
          </button>
        </div>
      </div>
    `;
  }

  // 6. Persistent Organizer Sharing & Access Section
  if (state.isOrganizer) {
    html += renderSharingAndAccessSection(snap);
  }

  app.innerHTML = html;
  bindEvents(snap);
  bindAccountSaveCard();
  restoreFocus();
  syncAlertContainerPlacement();
}

// --- Sub-renderers ---
function renderOrganizerSection(snap) {
  const mealId = state.mealId || snap.meal_id;
  const receipt = snap.receipt;
  const items = receipt?.items || [];
  const reviewConfirmed = Boolean(snap.review);
  const reviewer = snap.review ? snap.participants?.find(p => p.id === snap.review.participant_id) : null;
  const reviewerName = reviewer ? reviewer.name : 'Organizer';
  const shortDigest = snap.review?.receipt_digest ? snap.review.receipt_digest.slice(0, 8) : '';
  const photoUrl = state.localPhotoUrl || (snap.has_receipt_photo ? `/api/meals/${mealId}/receipt/photo` : null);
  const photoFilename = snap.receipt_photo?.filename || 'scanned_receipt.jpg';
  const photoMeta = snap.receipt_photo
    ? `${(snap.receipt_photo.byte_size / 1024).toFixed(0)} KB • ${snap.receipt_photo.width}×${snap.receipt_photo.height}px`
    : 'Local Source';
  
  let itemsRowsHtml = items.map((it, idx) => {
    const isComplimentary = it.line_sen === 0;
    const isEditing = state.editingReceiptItemId === it.id;

    if (isEditing) {
      const qtyNum = ratToNum(it.quantity);
      const priceVal = (it.line_sen / 100).toFixed(2);
      return `
        <div class="review-item-edit-box" id="edit-item-box-${escapeHtml(it.id)}" data-editing-id="${escapeHtml(it.id)}">
          <form class="review-item-edit-form" data-item-id="${escapeHtml(it.id)}">
            <div class="review-item-edit-header">
              <span class="review-item-edit-title">✏️ Edit Receipt Item</span>
              <span class="review-item-edit-id">${escapeHtml(it.id)}</span>
            </div>
            <div class="review-item-edit-fields">
              <div class="form-group" style="margin-bottom: 8px;">
                <label for="edit-item-label-${escapeHtml(it.id)}" style="display: block; font-size: 0.75rem; color: var(--text-muted); margin-bottom: 3px; font-weight: 600;">Item Name</label>
                <input type="text" id="edit-item-label-${escapeHtml(it.id)}" class="form-input edit-item-label" value="${escapeHtml(it.label)}" placeholder="Item name" required style="width: 100%;">
              </div>
              <div class="review-item-edit-row">
                <div style="flex: 1;">
                  <label for="edit-item-qty-${escapeHtml(it.id)}" style="display: block; font-size: 0.75rem; color: var(--text-muted); margin-bottom: 3px; font-weight: 600;">Quantity</label>
                  <div class="numeric-stepper" role="group" aria-label="Item quantity">
                    <button type="button" class="stepper-btn edit-item-qty-dec" data-item-id="${escapeHtml(it.id)}" aria-label="Decrease quantity" ${qtyNum <= 1 ? 'disabled aria-disabled="true"' : ''}>−</button>
                    <input type="number" id="edit-item-qty-${escapeHtml(it.id)}" class="stepper-input edit-item-qty" value="${qtyNum}" min="1" step="1" required aria-label="Item quantity">
                    <button type="button" class="stepper-btn edit-item-qty-inc" data-item-id="${escapeHtml(it.id)}" aria-label="Increase quantity">+</button>
                  </div>
                </div>
                <div style="flex: 1;">
                  <label for="edit-item-price-${escapeHtml(it.id)}" style="display: block; font-size: 0.75rem; color: var(--text-muted); margin-bottom: 3px; font-weight: 600;">Line Price (RM)</label>
                  <input type="text" id="edit-item-price-${escapeHtml(it.id)}" class="form-input edit-item-price" value="${priceVal}" placeholder="0.00" inputmode="decimal" required style="width: 100%;">
                </div>
              </div>
            </div>
            <div class="review-item-edit-buttons">
              <button type="submit" class="btn btn-primary btn-sm save-edit-item-btn" data-item-id="${escapeHtml(it.id)}" style="flex: 1;">Save Changes</button>
              <button type="button" class="btn btn-secondary btn-sm cancel-edit-item-btn" data-item-id="${escapeHtml(it.id)}" style="flex: 1;">Cancel</button>
            </div>
          </form>
        </div>
      `;
    }

    const priceDisplay = isComplimentary
      ? `<span class="complimentary-badge">Complimentary · RM 0.00</span>`
      : `<span style="font-weight: 600;">${formatSen(it.line_sen)}</span>`;
    return `
    <div class="review-item-row ${isComplimentary ? 'is-complimentary' : ''}">
      <div class="review-item-label-group">
        <strong>${escapeHtml(it.label)}</strong>
        <span style="color: var(--text-dim); font-size: 0.85rem;">(x${formatRat(it.quantity)})</span>
      </div>
      <div class="review-item-meta-group">
        <div class="review-item-price-group">${priceDisplay}</div>
        <div class="review-item-actions">
          <button type="button" class="review-item-action-btn edit-receipt-item-btn" data-item-id="${escapeHtml(it.id)}" title="Edit item" aria-label="Edit item ${escapeHtml(it.label)}" ${state.ocrCandidate ? 'disabled title="Accept or discard staged candidate first"' : ''}>✏️</button>
          <button type="button" class="review-item-action-btn delete-receipt-item-btn" data-item-id="${escapeHtml(it.id)}" title="Delete item" aria-label="Delete item ${escapeHtml(it.label)}" ${state.ocrCandidate ? 'disabled title="Accept or discard staged candidate first"' : ''}>🗑️</button>
        </div>
      </div>
    </div>
  `;
  }).join('');

  let totalsHtml = '';
  if (items.length > 0 && receipt?.subtotal_sen !== null && receipt?.subtotal_sen !== undefined) {
    let adjRows = (receipt?.adjustments || []).map(a => `
      <div style="display: flex; justify-content: space-between; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 2px;">
        <span>${escapeHtml(a.label || a.kind)} ${a.scope_mode === 'all_items' ? '(all receipt items)' : '(selected items)'}
          ${a.kind === 'service' && !state.ocrCandidate ? `<details data-service-scope="${escapeHtml(a.id)}" data-financial-revision="${escapeHtml(snap.financial_revision)}"><summary>Change service charge scope</summary><small>Changing the scope changes who shares this charge; its amount stays the same and receipt review is required again.</small>
            <div>${items.map(it => `<label style="display:inline-block; margin:4px 8px 4px 0"><input type="checkbox" class="service-scope-item" data-adjustment="${escapeHtml(a.id)}" value="${escapeHtml(it.id)}" ${(a.eligible_item_ids || []).includes(it.id) ? 'checked' : ''}> ${escapeHtml(it.label)}</label>`).join('')}</div>
            <button type="button" class="btn btn-secondary btn-sm" data-action="service-fixed-items" data-adjustment="${escapeHtml(a.id)}">Apply to selected items</button>
            <button type="button" class="btn btn-secondary btn-sm" data-action="service-all-items" data-adjustment="${escapeHtml(a.id)}">Apply to all receipt items</button></details>` : ''}</span>
        <span>${formatSen(a.amount_sen)}</span>
      </div>
    `).join('');

    totalsHtml = `
      <div style="border-top: 1px solid var(--border-subtle); padding-top: 10px; margin-top: 10px;">
        <div style="display: flex; justify-content: space-between; font-size: 0.9rem; color: var(--text-muted); margin-bottom: 4px;">
          <span>Items Subtotal</span>
          <span>${formatSen(receipt.subtotal_sen)}</span>
        </div>
        ${adjRows}
        <div style="display: flex; justify-content: space-between; font-weight: 700; font-size: 1.05rem; margin-top: 4px;">
          <span>Receipt Total</span>
          <span style="color: #a7f3d0;">${formatSen(receipt.total_sen)}</span>
        </div>
      </div>
    `;
  }

  return `
    <div class="card">
      <div class="card-title">
        <span>Receipt & Charges</span>
        ${reviewConfirmed ? '<span class="badge badge-verified">Review Verified ✓</span>' : '<span class="badge badge-pending">Needs Review</span>'}
      </div>

      <div style="margin-bottom: 16px;">
        ${itemsRowsHtml || '<p style="color: var(--text-muted); font-size: 0.9rem;">No items added yet.</p>'}
        ${totalsHtml}
      </div>

      ${photoUrl ? `
        <!-- Attached Receipt Photo Card -->
        <div class="receipt-photo-card" id="receipt-photo-container">
          <div class="receipt-photo-header">
            <span class="receipt-photo-title">📷 Scanned Receipt Photo</span>
            <span class="badge badge-verified">Saved</span>
          </div>
          <div class="receipt-photo-body">
            <div class="receipt-thumbnail-wrapper" id="receipt-thumb-btn" role="button" tabindex="0" title="Click to view and zoom receipt photo" aria-label="View receipt photo fullscreen">
              <img src="${escapeHtml(photoUrl)}" alt="Thumbnail of original receipt" class="receipt-thumbnail-img" id="receipt-card-thumb" />
            </div>
            <div class="receipt-photo-info">
              <span class="receipt-photo-filename">${escapeHtml(photoFilename)}</span>
              <span class="receipt-photo-meta">${photoMeta}</span>
              <div class="receipt-photo-actions">
                <button type="button" class="btn btn-secondary btn-sm" id="view-photo-modal-btn">🔍 View & Zoom</button>
                <input type="file" id="replace-photo-input" accept="image/jpeg,image/png,image/webp" style="display: none;">
                <button type="button" class="btn btn-secondary btn-sm" id="replace-photo-btn">🔄 Replace Photo</button>
                <button type="button" class="btn btn-secondary btn-sm" id="delete-photo-btn" style="color: var(--text-rose);">🗑️ Remove Photo</button>
              </div>
            </div>
          </div>
        </div>
      ` : ''}

      <!-- Local OCR Receipt Scanner -->
      <div style="background: var(--bg-main); padding: 14px; border-radius: var(--radius-md); margin-bottom: 16px;">
        <div style="font-weight: 600; font-size: 0.85rem; color: var(--text-muted); margin-bottom: 6px;">RECEIPT SCANNER</div>
        <p style="font-size: 0.8rem; color: var(--text-dim); margin-bottom: 10px;">
          Upload a photo to automatically extract receipt items.
        </p>
        <input type="file" id="ocr-file-input" accept="image/jpeg,image/png,image/webp" style="display: none;">
        <button type="button" id="ocr-upload-btn" class="btn btn-secondary btn-sm btn-block">📷 Scan Receipt</button>
        <div id="ocr-spinner" style="display: none; text-align: center; margin-top: 8px; font-size: 0.85rem; color: var(--accent-indigo);">
          Scanning receipt image...
        </div>
      </div>

      ${state.ocrCandidate ? `
        <!-- Staged OCR Candidate Card with Polished Responsive Editor -->
        <div id="ocr-candidate-card" class="ocr-candidate-card">
          <div class="ocr-candidate-header" style="margin-bottom: 10px;">
            <span class="ocr-candidate-title">📋 Scanned Receipt Draft</span>
            ${state.ocrCandidate.route === 'manual_correction'
              ? '<span class="badge ocr-badge-correction">⚠️ Needs Correction</span>'
              : '<span class="badge ocr-badge-ready">✓ Ready for Review</span>'}
          </div>
          ${state.ocrCandidate.issues && state.ocrCandidate.issues.length > 0 ? `
            <div class="ocr-verification-note" role="alert">
              <strong>Verification Note:</strong>
              <ul style="margin: 4px 0 0 16px; padding: 0;">
                ${state.ocrCandidate.issues.map(iss => `<li>${escapeHtml(formatOcrIssue(iss, state.ocrCandidate))}</li>`).join('')}
              </ul>
            </div>
          ` : ''}
          <div class="ocr-meta-bar">
            <span>Merchant: <strong>${escapeHtml(state.ocrCandidate.merchant || 'Unknown')}</strong></span>
            <span>Confidence: <strong>${((state.ocrCandidate.mean_confidence || 0) * 100).toFixed(1)}%</strong></span>
          </div>

          ${photoUrl ? `
            <!-- Staged OCR Source Preview Bar -->
            <div class="ocr-source-preview-bar">
              <div style="display: flex; align-items: center; gap: 10px;">
                <div class="receipt-thumbnail-wrapper" style="width: 44px; height: 56px; cursor: pointer;" id="ocr-source-thumb-btn" role="button" tabindex="0" title="Click to view original source" aria-label="Zoom source receipt">
                  <img src="${escapeHtml(photoUrl)}" alt="Source receipt thumbnail" class="receipt-thumbnail-img" />
                </div>
                <div>
                  <strong style="font-size: 0.85rem; color: var(--text-main);">Original Scanned Receipt</strong>
                </div>
              </div>
              <button type="button" class="btn btn-secondary btn-sm" id="ocr-source-zoom-btn">🔍 Zoom Photo</button>
            </div>
          ` : ''}

          <!-- Section: Scanned Items -->
          <div class="ocr-section-title">
            <span>Receipt Items</span>
          </div>

          <!-- Candidate Items Table (Responsive Desktop Table + Mobile Stacked Cards) -->
          <div class="ocr-table-container">
            <table class="ocr-items-table">
              <thead>
                <tr>
                  <th class="col-item-name">Item Name</th>
                  <th class="col-qty">Qty</th>
                  <th class="col-amount">Line Total</th>
                  <th class="col-action"></th>
                </tr>
              </thead>
              <tbody id="ocr-cand-items-body">
                ${state.ocrCandidate.items.map((it, idx) => {
                  const qtyVal = Array.isArray(it.quantity) ? it.quantity[0] : (it.quantity || 1);
                  const lineSen = it.line_sen || 0;
                  const unitSen = qtyVal > 0 ? Math.round(lineSen / qtyVal) : lineSen;
                  return `
                  <tr class="ocr-cand-item-row" data-idx="${idx}">
                    <td class="cell-label">
                      <div class="ocr-mobile-only ocr-field-label">Item Name</div>
                      <input type="text" id="ocr-item-label-${idx}" class="ocr-edit-item-label form-input" data-idx="${idx}" value="${escapeHtml(it.label)}" placeholder="Item name" />
                    </td>

                    <td class="cell-qty">
                      <div class="ocr-mobile-only ocr-field-label">Qty</div>
                      <div class="ocr-qty-stepper numeric-stepper" role="group" aria-label="Item quantity">
                        <button type="button" class="ocr-qty-btn stepper-btn ocr-qty-dec" data-idx="${idx}" aria-label="Decrease quantity" ${qtyVal <= 1 ? 'disabled aria-disabled="true"' : ''}>−</button>
                        <input type="number" id="ocr-item-qty-${idx}" class="ocr-edit-item-qty stepper-input form-input" data-idx="${idx}" min="1" step="1" value="${qtyVal}" inputmode="numeric" />
                        <button type="button" class="ocr-qty-btn stepper-btn ocr-qty-inc" data-idx="${idx}" aria-label="Increase quantity">+</button>
                      </div>
                    </td>

                    <td class="cell-amount">
                      <div class="ocr-mobile-only ocr-field-label">Line Total (RM)</div>
                      <div class="ocr-amount-wrapper">
                        <span class="ocr-currency-prefix">RM</span>
                        <input type="text" id="ocr-item-price-${idx}" class="ocr-edit-item-price form-input" data-idx="${idx}" value="${(lineSen / 100).toFixed(2)}" placeholder="0.00" inputmode="decimal" title="${qtyVal > 1 ? `Estimated unit price: ~${formatSen(unitSen)} each` : (lineSen === 0 ? 'Complimentary item (RM 0.00)' : 'Line total')}" />
                      </div>
                    </td>

                    <td class="cell-action">
                      <button type="button" class="ocr-del-btn ocr-del-item-btn" data-idx="${idx}" title="Remove item" aria-label="Remove ${escapeHtml(it.label || 'item')}">✕</button>
                    </td>
                  </tr>
                `;}).join('')}
              </tbody>
            </table>
            <div class="ocr-table-footer">
              <button type="button" id="ocr-add-item-btn" class="btn btn-secondary btn-sm">+ Add Missing Item</button>
              <span style="font-size: 0.8rem; color: var(--text-muted);">${state.ocrCandidate.items.length} item(s)</span>
            </div>
          </div>

          <!-- Section: Adjustments, Taxes & BNM Rounding -->
          <div class="ocr-adjustments-section">
            <div class="ocr-section-title">
              <span>Adjustments, Taxes & Discounts</span>
            </div>
            <div class="ocr-adj-grid-header ocr-desktop-only">
              <span>Adjustment Label</span>
              <span>Type</span>
              <span style="text-align: right;">Amount (RM)</span>
              <span></span>
            </div>
            <div id="ocr-cand-adjustments-list">
              ${(state.ocrCandidate.adjustments || []).map((adj, idx) => `
                <div class="ocr-cand-adj-row" data-adj-idx="${idx}">
                  <div class="ocr-adj-field ocr-adj-field-label">
                    <div class="ocr-mobile-only ocr-field-label">Adjustment Label</div>
                    <input type="text" id="ocr-adj-label-${idx}" class="ocr-edit-adj-label form-input" data-adj-idx="${idx}" value="${escapeHtml(adj.label || '')}" placeholder="Label (e.g. Service Charge)" />
                  </div>
                  <div class="ocr-adj-field-details">
                    <div class="ocr-adj-field ocr-adj-field-kind">
                      <div class="ocr-mobile-only ocr-field-label">Type</div>
                      <select id="ocr-adj-kind-${idx}" class="ocr-edit-adj-kind form-input" data-adj-idx="${idx}">
                        <option value="service" ${adj.kind === 'service' ? 'selected' : ''}>Service Charge</option>
                        <option value="tax" ${adj.kind === 'tax' ? 'selected' : ''}>SST / Tax</option>
                        <option value="discount" ${adj.kind === 'discount' ? 'selected' : ''}>Discount</option>
                        <option value="rounding" ${adj.kind === 'rounding' ? 'selected' : ''}>BNM Rounding</option>
                      </select>
                    </div>
                    <div class="ocr-adj-field ocr-adj-field-amount">
                      <div class="ocr-mobile-only ocr-field-label">Amount (RM)</div>
                      <div class="ocr-amount-wrapper">
                        <span class="ocr-currency-prefix">RM</span>
                        <input type="text" id="ocr-adj-amount-${idx}" class="ocr-edit-adj-amount form-input" data-adj-idx="${idx}" value="${adj.kind === 'discount' ? (Math.abs(adj.amount_sen || 0) / 100).toFixed(2) : ((adj.amount_sen || 0) / 100).toFixed(2)}" placeholder="-0.00" inputmode="decimal" />
                      </div>
                    </div>
                  </div>
                  <div class="ocr-adj-field ocr-adj-field-action">
                    <button type="button" class="ocr-del-btn ocr-del-adj-btn" data-adj-idx="${idx}" title="Remove adjustment" aria-label="Remove adjustment ${escapeHtml(adj.label || '')}">✕</button>
                  </div>
                  <div>
                    <label>Applies to <select class="ocr-adj-scope form-input" data-adj-idx="${idx}">
                      <option value="all_items" ${adj.scope_mode === 'all_items' ? 'selected' : ''}>All receipt items, including later additions</option>
                      <option value="fixed" ${adj.scope_mode !== 'all_items' ? 'selected' : ''}>Selected items only</option>
                    </select></label>
                    ${adj.kind === 'service' ? '<small>Check this scope against the printed receipt; scanning cannot determine item-specific charges.</small>' : ''}
                    <div>${state.ocrCandidate.items.map(it => `<label style="display:inline-block; margin:4px 8px 4px 0"><input type="checkbox" class="ocr-scope-item" data-adj-idx="${idx}" value="${escapeHtml(it.id)}" ${adj.scope_mode === 'all_items' || (adj.eligible_item_ids || []).includes(it.id) ? 'checked' : ''} ${adj.scope_mode === 'all_items' ? 'disabled' : ''}> ${escapeHtml(it.label)}</label>`).join('')}</div>
                  </div>
                </div>
              `).join('')}
            </div>
            <div class="ocr-adj-add-bar">
              <button type="button" id="ocr-add-adj-btn" class="btn btn-secondary btn-sm">+ Add Fee / Tax / Rounding</button>
            </div>

            <!-- Tax-inclusive Included SST -->
            <div class="ocr-included-tax-bar">
              <span>Included SST (tax-inclusive, informational):</span>
              <div class="ocr-amount-wrapper" style="width: 120px;">
                <span class="ocr-currency-prefix">RM</span>
                <input type="text" id="ocr-edit-included-tax" class="form-input" value="${((state.ocrCandidate.included_tax_sen || 0) / 100).toFixed(2)}" placeholder="0.00" inputmode="decimal" />
              </div>
            </div>

            <!-- Dynamic Recalculated Totals Display -->
            <div class="ocr-totals-card">
              <div class="ocr-total-row">
                <span class="ocr-total-label">Candidate Subtotal (sum of line totals):</span>
                <span id="ocr-cand-subtotal-val" class="ocr-total-val">${formatSen(state.ocrCandidate.subtotal_sen)}</span>
              </div>
              <div class="ocr-total-row ocr-total-final">
                <span>Candidate Final Total:</span>
                <span id="ocr-cand-total-val" class="ocr-total-val-highlight">${formatSen(state.ocrCandidate.total_sen)}</span>
              </div>
            </div>
          </div>

          ${snap.receipt && snap.receipt.items && snap.receipt.items.length > 0 ? `
            <div style="background: rgba(245, 158, 11, 0.1); border: 1px solid rgba(245, 158, 11, 0.3); border-radius: var(--radius-sm); padding: 8px 12px; margin-bottom: 12px; font-size: 0.8rem; color: #fde68a;">
              ⚠️ Applying candidate will replace the ${snap.receipt.items.length} existing items on the draft receipt.
            </div>
          ` : ''}
          <div style="display: flex; gap: 10px; flex-wrap: wrap;">
            <button type="button" id="ocr-accept-btn" class="btn btn-primary" style="flex: 2; min-height: 48px; font-size: 1rem;">Accept & Apply to Receipt</button>
            <button type="button" id="ocr-discard-btn" class="btn btn-secondary" style="flex: 1; min-height: 48px; font-size: 1rem;">Discard</button>
          </div>
        </div>
      ` : ''}

      <!-- Add Item Form (Paused during active OCR candidate staging to prevent competing draft mutations) -->
      ${state.ocrCandidate ? `
        <div class="ocr-staging-active-notice" style="background: var(--bg-main); border: 1px dashed var(--border-subtle); padding: 12px 16px; border-radius: var(--radius-md); margin-bottom: 16px; font-size: 0.85rem; color: var(--text-muted); text-align: center;">
          <span>Staged receipt review in progress. Accept or discard the scanned candidate above before adding manual items.</span>
        </div>
      ` : `
        <!-- Add Item Form -->
        <form id="add-item-form" style="background: var(--bg-main); padding: 14px; border-radius: var(--radius-md); margin-bottom: 16px;">
          <div style="font-weight: 600; font-size: 0.85rem; margin-bottom: 8px; color: var(--text-muted);">ADD RECEIPT ITEM</div>
          <div class="add-item-grid">
            <input type="text" id="new-item-label" placeholder="Item name" required>
            <div class="numeric-stepper" role="group" aria-label="Item quantity">
              <button type="button" class="stepper-btn" id="new-item-qty-dec" aria-label="Decrease quantity" disabled>−</button>
              <input type="number" id="new-item-qty" class="stepper-input" value="1" min="1" step="1" required aria-label="Item quantity">
              <button type="button" class="stepper-btn" id="new-item-qty-inc" aria-label="Increase quantity">+</button>
            </div>
            <input type="text" id="new-item-price" placeholder="RM 0.00" inputmode="decimal" required>
          </div>
          <button type="submit" class="btn btn-secondary btn-sm btn-block">+ Add Item</button>
        </form>
      `}

      <!-- Review & Verification Card -->
      <div id="review-section" class="review-section" style="background: var(--bg-main); padding: 14px; border-radius: var(--radius-md);">
        <div id="review-heading" class="review-heading workflow-section-heading" style="font-weight: 600; font-size: 0.85rem; margin-bottom: 8px; color: var(--text-muted);" tabindex="-1">VERIFY RECEIPT TOTALS</div>
        <label class="review-confirm-label">
          <input type="checkbox" id="review-confirm-check" ${reviewConfirmed ? 'checked disabled' : ''} ${state.ocrCandidate && !reviewConfirmed ? 'disabled title="Accept or discard staged candidate before confirming physical bill"' : ''}>
          <span>I confirm totals match the physical bill.</span>
        </label>
        ${state.ocrCandidate && !reviewConfirmed ? `
          <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 6px;">
            ⚠️ Accept or discard the scanned candidate above before verifying and sealing the receipt.
          </div>
        ` : ''}
        ${!reviewConfirmed ? `
          <div id="review-submit-wrapper" class="review-submit-wrapper ${state.ocrCandidate ? 'is-disabled' : ''}" style="margin-top: 10px;">
            <button id="review-submit-btn" class="btn btn-primary btn-sm btn-block" ${state.ocrCandidate ? 'disabled' : ''}>
              Approve & Seal Receipt
            </button>
          </div>
        ` : `
          <div id="receipt-verified-status" class="receipt-verified-banner" role="status" aria-live="polite">
            <span class="verified-icon" aria-hidden="true">✓</span>
            <div class="verified-details">
              <div class="verified-heading">Receipt Verified & Sealed</div>
              <div class="verified-subtext">
                Totals confirmed by ${escapeHtml(reviewerName)} &bull; Verification ID <code>${escapeHtml(shortDigest)}</code>
              </div>
            </div>
          </div>
        `}
      </div>
    </div>

  `;
}

function renderSharingAndAccessSection(snap) {
  const isFinalized = Boolean(snap.finalized);
  const isExported = Boolean(state.notionExport && (state.notionExport.status === 'completed' || state.notionExport.status === 'already_exported'));
  const notionPublicUrl = snap.notion_public_url || state.notionExport?.public_url || '';

  return `
    <div class="card" id="sharing-access-section" style="border-color: rgba(99, 102, 241, 0.4); margin-top: 1.5rem;">
      <div id="sharing-access-heading" class="card-title workflow-section-heading" style="color: #818cf8; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 14px;" tabindex="-1">
        <span>👥 Sharing & Access Hub</span>
        <span class="badge" style="background: rgba(99, 102, 241, 0.15); color: #818cf8; font-size: 0.72rem;">Organizer Only</span>
      </div>

      <!-- 1. Diner Access & Invitations -->
      <div id="invitation-hub-card" class="sharing-subsection" style="background: var(--bg-main); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px; margin-bottom: 14px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; flex-wrap: wrap; gap: 4px;">
          <div style="font-weight: 700; font-size: 0.9rem; color: var(--text-heading);">
            1. Diner Access & Invitations
          </div>
          <span class="badge" style="font-size: 0.7rem; background: rgba(59, 130, 246, 0.15); color: #93c5fd;">Diner Permissions</span>
        </div>

        <!-- General Table Join Link Box -->
        <div style="background: var(--surface-primary); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px; margin-bottom: 12px;">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;">
            <div>
              <div style="font-weight: 600; font-size: 0.85rem; color: var(--text-heading);">🔗 General Table Join Link</div>
              <div style="font-size: 0.78rem; color: var(--text-dim);">Share link with diners to request table access.</div>
            </div>
            <button id="copy-general-join-btn" class="btn btn-secondary btn-sm" data-meal="${escapeHtml(snap.meal_id)}">
              📋 Copy Join Link
            </button>
          </div>
        </div>

        <!-- Pending Join Requests Queue -->
        ${renderPendingJoinRequests(snap)}

        <div style="font-size: 0.85rem; font-weight: 600; color: var(--text-heading); margin-bottom: 6px;">
          Personal One-Time Invitation Links
        </div>
        <div id="invitation-list">
          ${renderInvitationList(snap)}
        </div>
      </div>

      <!-- 2. Share Notion Report -->
      <div id="sharing-notion-card" class="sharing-subsection" style="background: var(--bg-main); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px; margin-bottom: 14px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; flex-wrap: wrap; gap: 4px;">
          <div style="font-weight: 700; font-size: 0.9rem; color: var(--text-heading);">
            2. Notion Report Sharing
          </div>
          <span class="badge" style="font-size: 0.7rem; background: rgba(16, 185, 129, 0.15); color: #6ee7b7;">View-Only Document</span>
        </div>

        ${!isFinalized ? `
          <div style="font-size: 0.8rem; color: var(--text-muted); padding: 8px; border-radius: 4px; background: var(--surface-primary);">
            🔒 Notion report export becomes available after the meal is finalized.
          </div>
        ` : !isExported ? `
          <div style="font-size: 0.8rem; color: var(--text-muted); padding: 8px; border-radius: 4px; background: var(--surface-primary); display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px;">
            <span>Meal is finalized. Export to Notion in the summary section above to generate a shareable report.</span>
            <button type="button" class="btn btn-secondary btn-sm" id="jump-to-notion-export-btn">Go to Notion Export ↑</button>
          </div>
        ` : `
          <div style="background: var(--surface-primary); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px;">
            <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 6px;">
              <span style="font-size: 0.85rem; font-weight: 600; color: ${notionPublicUrl ? '#10b981' : 'var(--text-dim)'};">
                ${notionPublicUrl ? '✓ Active: Shared with Diners' : '🔒 Private: Not Shared with Diners'}
              </span>
              <button type="button" class="btn btn-secondary btn-sm" id="jump-to-notion-card-btn" style="font-size: 0.75rem;">Manage in Notion Section ↑</button>
            </div>
            ${notionPublicUrl ? `
              <div style="font-size: 0.78rem; word-break: break-all; color: var(--text-muted);">
                Link: <a href="${escapeHtml(notionPublicUrl)}" target="_blank" rel="noopener noreferrer" style="color: #6ee7b7;">${escapeHtml(notionPublicUrl)} ↗</a>
              </div>
            ` : `
              <div style="font-size: 0.78rem; color: var(--text-dim);">
                Export complete. Use "Share Exported Report with Diners" in the Notion section above to share access.
              </div>
            `}
          </div>
        `}
      </div>

      <!-- 3. Organizer Recovery Link -->
      <div id="sharing-recovery-card" class="sharing-subsection" style="background: var(--bg-main); border: 1px solid var(--border-subtle); border-radius: var(--radius-md); padding: 14px;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; flex-wrap: wrap; gap: 4px;">
          <div style="font-weight: 700; font-size: 0.9rem; color: var(--accent-rose);">
            3. Organizer Recovery Link
          </div>
          <span class="badge" style="font-size: 0.7rem; background: rgba(239, 68, 68, 0.15); color: #fca5a5;">⚠️ Secret Key</span>
        </div>
        <p style="font-size: 0.8rem; color: var(--text-dim); margin: 0 0 10px 0; line-height: 1.4;">
          ⚠️ Administrative credential. <strong>NEVER share with diners.</strong>
        </p>
        <div style="background: var(--surface-primary); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm); padding: 10px;">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;">
            <div>
              <div style="font-weight: 600; font-size: 0.85rem; color: var(--text-heading);">🛡️ Emergency Recovery Link</div>
              <div style="font-size: 0.78rem; color: var(--text-dim);">Restores organizer access if browser data is cleared.</div>
            </div>
            <button id="gen-recovery-link-btn" class="btn btn-secondary btn-sm" data-meal="${escapeHtml(snap.meal_id)}">
              ${state.recoveryLink ? '📋 Copy Recovery Link' : '🔑 Create Recovery Link'}
            </button>
          </div>
          <div style="margin-top: 8px; font-size: 0.75rem; color: var(--text-dim); line-height: 1.3;">
            🔄 <em>Accidentally disclosed?</em> Clicking "Create Recovery Link" creates a fresh recovery link and immediately revokes all previous recovery links.
          </div>
        </div>
      </div>
    </div>
  `;
}

function renderPendingJoinRequests(snap) {
  const pending = snap.join_requests?.filter(r => r.status === 'pending') || [];
  if (pending.length === 0) {
    return '';
  }

  return `
    <div id="pending-join-requests-container" style="background: rgba(245, 158, 11, 0.08); border: 1px solid rgba(245, 158, 11, 0.3); border-radius: var(--radius-md); padding: 12px; margin-bottom: 16px;">
      <div style="font-weight: 700; font-size: 0.85rem; color: #f59e0b; margin-bottom: 8px; display: flex; align-items: center; gap: 6px;">
        <span>🔔 Pending Diner Join Requests (${pending.length})</span>
      </div>
      <div style="display: flex; flex-direction: column; gap: 8px;">
        ${pending.map(r => `
          <div style="display: flex; justify-content: space-between; align-items: center; background: var(--bg-card); padding: 8px 12px; border-radius: var(--radius-sm); border: 1px solid var(--border-subtle); flex-wrap: wrap; gap: 8px;">
            <div>
              <span style="font-weight: 600;">${escapeHtml(r.display_name)}</span>
              <span style="font-size: 0.75rem; color: var(--text-dim); margin-left: 6px;">wants to join as diner</span>
            </div>
            <div style="display: flex; gap: 6px;">
              <button class="btn btn-success btn-sm approve-join-req-btn" data-req="${escapeHtml(r.id)}" style="padding: 4px 10px; font-size: 0.8rem; min-height: 32px;">
                Approve
              </button>
              <button class="btn btn-secondary btn-sm reject-join-req-btn" data-req="${escapeHtml(r.id)}" style="padding: 4px 10px; font-size: 0.8rem; min-height: 32px;">
                Decline
              </button>
            </div>
          </div>
        `).join('')}
      </div>
    </div>
  `;
}

function renderInvitationList(snap) {
  const diners = snap.participants?.filter(p => !p.organizer) || [];
  if (diners.length === 0) {
    return '<p style="color: var(--text-dim); font-size: 0.85rem;">No other diners declared in this meal room.</p>';
  }

  const now = Math.floor(Date.now() / 1000);

  return diners.map(d => {
    const dinInvs = (snap.invitations || []).filter(i => i.participant_id === d.id);
    const hasConsumed = dinInvs.some(i => i.consumed);
    const activeInv = dinInvs.find(i => !i.revoked && !i.consumed && i.expires > now);
    const expiredInv = !activeInv && !hasConsumed ? dinInvs.find(i => !i.revoked && !i.consumed && i.expires <= now) : null;
    const cachedUrl = state.issuedTokens[d.id];

    let actionHtml = '';

    if (hasConsumed) {
      actionHtml = '<span class="badge badge-verified">Joined ✓</span>';
    } else if (activeInv) {
      if (cachedUrl) {
        actionHtml = `
          <div style="display: flex; gap: 6px; align-items: center;">
            <button class="btn btn-primary btn-sm copy-invite-btn" data-part="${d.id}" title="Copy Invite Link">
              📋 Copy Link
            </button>
            <button class="btn btn-secondary btn-sm revoke-invite-btn" data-part="${d.id}" title="Revoke Link" style="color: var(--text-rose); padding: 2px 8px; font-size: 0.75rem;">
              Revoke
            </button>
          </div>
        `;
      } else {
        actionHtml = `
          <div style="display: flex; gap: 6px; align-items: center; flex-wrap: wrap;">
            <span class="badge" style="background: rgba(99, 102, 241, 0.15); color: #818cf8; font-size: 0.72rem;">Active (link not cached)</span>
            <button class="btn btn-secondary btn-sm reissue-invite-btn" data-part="${d.id}" title="Revoke lost link and create fresh invitation">
              🔄 Revoke & Reissue
            </button>
          </div>
        `;
      }
    } else if (expiredInv) {
      actionHtml = `
        <div style="display: flex; gap: 6px; align-items: center;">
          <span class="badge" style="background: rgba(245, 158, 11, 0.15); color: #f59e0b; font-size: 0.72rem;">Expired</span>
          <button class="btn btn-secondary btn-sm issue-invite-btn" data-id="${d.id}">
            🔄 Reissue Link
          </button>
        </div>
      `;
    } else {
      actionHtml = `
        <button class="btn btn-secondary btn-sm issue-invite-btn" data-id="${d.id}">
          Create Link
        </button>
      `;
    }

    return `
      <div style="display: flex; justify-content: space-between; align-items: center; padding: 8px 0; border-bottom: 1px solid var(--border-subtle); flex-wrap: wrap; gap: 6px;">
        <span style="font-weight: 600;">${escapeHtml(d.name)}</span>
        <div>${actionHtml}</div>
      </div>
    `;
  }).join('');
}

function openItemEditor(itemId, trigger = document.activeElement) {
  if (window.innerWidth < 768) {
    sheetTrigger = focusDescriptor(trigger);
    state.activeMobileSheetItemId = itemId;
  } else {
    state.expandedHybridItemIds.add(itemId);
  }
  updateMealUI();
}

function toggleItemEditor(itemId, trigger = document.activeElement) {
  if (window.innerWidth < 768) {
    if (state.activeMobileSheetItemId === itemId) {
      state.activeMobileSheetItemId = null;
    } else {
      sheetTrigger = focusDescriptor(trigger);
      state.activeMobileSheetItemId = itemId;
    }
  } else {
    if (state.expandedHybridItemIds.has(itemId)) {
      state.expandedHybridItemIds.delete(itemId);
    } else {
      state.expandedHybridItemIds.add(itemId);
    }
  }
  updateMealUI();
}

async function executeSetItemAllocations(itemId, allocations, expectedItemRevision) {
  const snap = state.snapshot;
  if (!snap || !snap.meal_id) return;
  if (state.allocationConflictPending) {
    showAlert('⚠️ Allocation Conflict: Refresh failed. Check your connection or session, close Details / Split if open, then use the refresh button to retry.', 'conflict');
    return;
  }

  const payload = {
    command_id: `alloc-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
    kind: 'SetItemAllocations',
    item_id: itemId,
    allocations: allocations,
    expected_item_revision: expectedItemRevision,
    expected_financial_revision: snap.financial_revision,
  };

  state.mutationActive = true;
  try {
    await apiCall(`/api/meals/${snap.meal_id}/apply`, 'POST', payload);
    state.mutationActive = false;
    await fetchSnapshot(true);
  } catch (err) {
    state.mutationActive = false;
    if (err.code === 'conflicting_credentials') {
      renderCredentialConflict(snap.meal_id);
    } else if (err.status === 409 || err.code === 'item_revision_conflict' || err.code === 'financial_revision_conflict' || err.code === 'revision_conflict') {
      state.allocationConflictPending = true;
      showAlert('⚠️ Allocation Conflict: Another diner or organizer modified this item or receipt. Refreshing latest state…', 'conflict');
      await fetchSnapshot(true);
    } else if (err.code === 'quantity_capacity') {
      showAlert('⚠️ Capacity Exceeded: Total allocated quantity cannot exceed item quantity.', 'error');
    } else if (err.code === 'forbidden') {
      showAlert('⚠️ Forbidden: Only the meal organizer can modify participant allocations.', 'error');
    } else {
      handleApiError(err, itemId);
    }
  } finally {
    state.mutationActive = false;
  }
}

/**
 * Automatically re-commits valid allocations for specified items after a receipt modification
 * (such as item deletion, editing, or addition) that bumped the financial revision.
 * This preserves unaffected diner allocations across organizer receipt adjustments.
 */
async function recommitAllocationsForItems(itemsToRecommit) {
  for (const entry of itemsToRecommit) {
    const currentSnap = state.snapshot;
    if (!currentSnap || !currentSnap.meal_id) break;
    const stateItem = currentSnap.items?.find(i => i.item_id === entry.itemId);
    const itemRev = stateItem ? stateItem.item_revision : 0;
    try {
      await apiCall(`/api/meals/${currentSnap.meal_id}/apply`, 'POST', {
        command_id: `alloc-p-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
        kind: 'SetItemAllocations',
        item_id: entry.itemId,
        allocations: entry.allocations,
        expected_item_revision: itemRev,
        expected_financial_revision: currentSnap.financial_revision,
      });
      await fetchSnapshot(true);
    } catch (e) {
      console.warn('Failed to re-commit allocation for item', entry.itemId, e);
    }
  }
}

/**
 * Re-confirms pending allocations for a single item under the current financial revision.
 */
async function reconfirmItemAllocations(itemId) {
  const snap = state.snapshot;
  if (!snap || !snap.meal_id) return;
  const stateItem = snap.items?.find(i => i.item_id === itemId);
  const itemRev = stateItem ? stateItem.item_revision : 0;
  const itemClaims = (snap.claims || []).filter(c => c.item_id === itemId);
  const allocations = itemClaims.map(c => ({
    participant_id: c.participant_id,
    quantity: c.quantity,
  }));
  state.mutationActive = true;
  try {
    await apiCall(`/api/meals/${snap.meal_id}/apply`, 'POST', {
      command_id: `reconf-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
      kind: 'SetItemAllocations',
      item_id: itemId,
      allocations: allocations,
      expected_item_revision: itemRev,
      expected_financial_revision: snap.financial_revision,
    });
    await fetchSnapshot(true);
    showAlert('Item allocations re-confirmed ✓', 'success');
  } catch (err) {
    handleApiError(err);
  } finally {
    state.mutationActive = false;
  }
}

/**
 * Re-confirms all pending item allocations under the current financial revision.
 */
async function reconfirmAllPendingAllocations() {
  const snap = state.snapshot;
  if (!snap || !snap.meal_id || !snap.receipt?.items) return;
  const pendingClaims = (snap.claims || []).filter(c => c.status === 'pending' || (c.financial_revision !== undefined && c.financial_revision !== snap.financial_revision));
  const pendingItemIds = [...new Set(pendingClaims.map(c => c.item_id))];
  if (pendingItemIds.length === 0) {
    showAlert('No pending allocations to re-confirm.', 'info');
    return;
  }

  state.mutationActive = true;
  try {
    for (const itemId of pendingItemIds) {
      const currentSnap = state.snapshot;
      const stateItem = currentSnap.items?.find(i => i.item_id === itemId);
      const itemRev = stateItem ? stateItem.item_revision : 0;
      const itemClaims = (currentSnap.claims || []).filter(c => c.item_id === itemId);
      const allocations = itemClaims.map(c => ({
        participant_id: c.participant_id,
        quantity: c.quantity,
      }));
      await apiCall(`/api/meals/${currentSnap.meal_id}/apply`, 'POST', {
        command_id: `reconf-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`,
        kind: 'SetItemAllocations',
        item_id: itemId,
        allocations: allocations,
        expected_item_revision: itemRev,
        expected_financial_revision: currentSnap.financial_revision,
      });
      await fetchSnapshot(true);
    }
    showAlert('All allocations re-confirmed successfully ✓', 'success');
  } catch (err) {
    handleApiError(err);
  } finally {
    state.mutationActive = false;
  }
}

function renderHybridDetailContent(item, snap, activeParts, isModal = false) {
  if (item.line_sen === 0) {
    return `
      <div style="padding: 12px; text-align: center; color: var(--text-muted); font-size: 0.9rem;">
        This item is complimentary (RM 0.00) and does not require diner allocation.
      </div>
      <div class="hybrid-drawer-footer" style="display: flex; justify-content: flex-end; margin-top: 12px;">
        <button type="button" class="btn btn-secondary btn-sm" data-action="${isModal ? 'close-sheet' : 'hybrid-close-details'}" data-item="${item.id}">
          ✓ Close
        </button>
      </div>
    `;
  }
  const claims = snap.claims?.filter(c => c.item_id === item.id) || [];
  const stateItem = snap.items?.find(i => i.item_id === item.id);
  const itemRevision = stateItem ? stateItem.item_revision : 0;
  const itemTotalQty = ratToNum(item.quantity);

  const provisionalShares = apportionItemBase(item.line_sen, claims, item.id, item.quantity);

  if (!state.selectedSplitDiners.has(item.id)) {
    state.selectedSplitDiners.set(item.id, new Set(activeParts.map(p => p.id)));
  }
  const splitSet = state.selectedSplitDiners.get(item.id);
  const selectedCount = splitSet.size;

  let splitDesc = '';
  if (selectedCount > 0) {
    const shareRat = makeReducedFraction(itemTotalQty, selectedCount);
    const eachSen = Math.round(item.line_sen / selectedCount);
    splitDesc = `Split among ${selectedCount} diners → <strong>${formatRat(shareRat)} portion</strong> each (~${formatSen(eachSen)} base)`;
  } else {
    splitDesc = 'Select diners below to split equally';
  }

  let overwriteWarningHtml = '';
  if (claims.length > 0) {
    const existingList = claims.map(c => {
      const p = activeParts.find(part => part.id === c.participant_id);
      return `${p ? p.name : c.participant_id} (${formatRat(c.quantity)})`;
    }).join(', ');
    overwriteWarningHtml = `
      <div class="split-affected-warning">
        <strong>⚠️ Note:</strong> Applying equal split will replace current allocations: <em>${escapeHtml(existingList)}</em>.
      </div>
    `;
  }

  const selectorToggles = activeParts.map(p => {
    const isSel = splitSet.has(p.id);
    return `
      <label class="subset-diner-toggle ${isSel ? 'is-selected' : ''}">
        <input type="checkbox" data-action="toggle-split-diner" data-item="${item.id}" data-target="${p.id}" ${isSel ? 'checked' : ''}>
        <span>${p.organizer ? '👑' : '🍽️'} ${escapeHtml(p.name)}</span>
      </label>
    `;
  }).join('');

  const dinerRows = activeParts.map(p => {
    const claim = claims.find(c => c.participant_id === p.id);
    const currentRat = claim ? claim.quantity : [0, 1];
    const currentQty = ratToNum(currentRat);
    const dinerSen = currentQty > 0 ? (provisionalShares.get(p.id) || 0) : 0;

    const otherClaimsForP = claims.filter(c => c.participant_id !== p.id);
    const otherSumRatForP = otherClaimsForP.reduce((acc, c) => addFractions(acc, c.quantity), 0);
    const remForP = subtractFractions(item.quantity, otherSumRatForP);
    const remQtyForP = ratToNum(remForP);
    const isAllDisabled = remQtyForP <= 0 || (currentQty >= remQtyForP && currentQty > 0);

    return `
      <div class="diner-allocation-row">
        <div class="diner-row-header">
          <div class="diner-name-col">
            <span>${p.organizer ? '👑' : '🍽️'}</span>
            <span>${escapeHtml(p.name)}</span>
          </div>
          <span class="diner-portion-badge ${currentQty > 0 ? 'is-active' : ''}">${formatRat(currentRat)} portion</span>
          <span class="diner-share-preview" title="Provisional item base share. Taxes, service charge, discounts, and rounding are apportioned at finalization.">${currentQty > 0 ? `~${formatSen(dinerSen)} base` : 'RM 0.00'}</span>
        </div>
        <div class="diner-row-controls">
          <div class="quantity-stepper numeric-stepper" role="group" aria-label="Portion for ${escapeHtml(p.name)}">
            <button type="button" class="btn btn-secondary btn-sm stepper-btn hybrid-step-btn" data-action="hybrid-step" data-step="-1" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" ${currentQty <= 0 ? 'disabled' : ''} aria-label="Decrease portion for ${escapeHtml(p.name)}">−</button>
            <span class="step-val" aria-live="polite">${formatRat(currentRat)}</span>
            <button type="button" class="btn btn-secondary btn-sm stepper-btn hybrid-step-btn" data-action="hybrid-step" data-step="1" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" aria-label="Increase portion for ${escapeHtml(p.name)}">+</button>
          </div>
          <div class="fraction-btn-group">
            <button type="button" class="btn-fraction" data-action="hybrid-fraction" data-frac="1/3" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" title="Set 1/3 portion" aria-label="Set 1/3 portion for ${escapeHtml(p.name)}">⅓</button>
            <button type="button" class="btn-fraction" data-action="hybrid-fraction" data-frac="1/2" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" title="Set 1/2 portion" aria-label="Set 1/2 portion for ${escapeHtml(p.name)}">½</button>
            <button type="button" class="btn-fraction" data-action="hybrid-fraction" data-frac="all" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" ${isAllDisabled ? 'disabled' : ''} title="${isAllDisabled ? 'No unassigned portion remains' : 'Set remaining portion'}" aria-label="Set remaining portion for ${escapeHtml(p.name)}">All</button>
            <button type="button" class="btn-fraction btn-fraction-clear" data-action="hybrid-fraction" data-frac="0" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" ${currentQty <= 0 ? 'disabled' : ''} title="Remove assignment" aria-label="Remove assignment for ${escapeHtml(p.name)}">✕</button>
          </div>
        </div>
      </div>
    `;
  }).join('');

  return `
    <div class="subset-split-panel">
      <div class="subset-split-header">
        <div class="subset-split-title">⚡ Selective Equal Split</div>
        <div class="subset-split-formula">${splitDesc}</div>
      </div>

      ${overwriteWarningHtml}

      <div class="subset-diners-grid">
        ${selectorToggles}
      </div>

      <div class="subset-action-bar">
        <div class="subset-helpers">
          <button type="button" class="btn btn-ghost btn-sm" data-action="split-select-all" data-item="${item.id}">Select All</button>
          <button type="button" class="btn btn-ghost btn-sm" data-action="split-clear-all" data-item="${item.id}">Clear</button>
        </div>
        <button type="button" class="btn btn-primary btn-sm" data-action="apply-equal-split" data-item="${item.id}" data-rev="${itemRevision}" ${selectedCount === 0 ? 'disabled' : ''}>
          ⚡ Apply Equal Split (${selectedCount})
        </button>
      </div>
    </div>

    <div class="diner-allocation-section-title">
      <span>Per-Diner Exact Portions &amp; Base Share</span>
      <span class="diner-allocation-section-hint">Provisional item base • Taxes and service charge apportioned at finalization</span>
    </div>
    <div class="diner-allocation-table">
      ${dinerRows}
    </div>

    <div class="hybrid-footer-actions">
      <button type="button" class="btn btn-danger-ghost btn-sm" data-action="hybrid-clear-item" data-item="${item.id}" data-rev="${itemRevision}" ${claims.length === 0 ? 'disabled' : ''}>
        🗑️ Clear All Claims
      </button>
      <button type="button" class="btn btn-secondary btn-sm" data-action="${isModal ? 'close-sheet' : 'hybrid-close-details'}" data-item="${item.id}">
        ✓ Done
      </button>
    </div>
  `;
}

function renderClaimsSection(snap) {
  const receipt = snap.receipt;
  const items = receipt?.items || [];
  if (items.length === 0) {
    return `
      <div id="allocation-section" class="card">
        <h3 id="allocation-heading" class="card-title workflow-section-heading" tabindex="-1">${snap.is_organizer ? 'Item Allocation' : 'Item Claims'}</h3>
        <p class="card-desc">No receipt items to claim. The organizer must add items first.</p>
      </div>
    `;
  }

  const activeParts = snap.participants?.filter(p => !snap.inactive_participant_ids?.includes(p.id)) || [];

  // 1. DINER VIEW: Preserved untouched
  if (!snap.is_organizer) {
    const itemsHtml = items.map(item => {
      const stateItem = snap.items?.find(i => i.item_id === item.id);
      const itemRevision = stateItem ? stateItem.item_revision : 0;
      const isComplimentary = item.line_sen === 0;
      const claims = snap.claims?.filter(c => c.item_id === item.id) || [];
      const targetClaim = claims.find(c => c.participant_id === state.currentUserId);
      const isPending = targetClaim && (targetClaim.status === 'pending' || (targetClaim.financial_revision !== undefined && targetClaim.financial_revision !== snap.financial_revision));
      const targetQty = targetClaim ? (Array.isArray(targetClaim.quantity) ? targetClaim.quantity[0]/targetClaim.quantity[1] : targetClaim.quantity) : 0;

      const totalClaimed = claims.reduce((acc, c) => acc + ratToNum(c.quantity), 0);
      const itemTotalQty = ratToNum(item.quantity);
      const pct = Math.min(100, Math.round((totalClaimed / itemTotalQty) * 100));
      const unassigned = Math.max(0, itemTotalQty - totalClaimed);

      let statusBadge = '';
      if (isComplimentary) {
        statusBadge = '<span class="badge badge-complimentary">Complimentary · No allocation needed</span>';
      } else if (isPending) {
        statusBadge = '<span class="badge badge-pending">⚠️ Re-confirmation Needed</span>';
      } else if (Math.abs(totalClaimed - itemTotalQty) < 0.0001) {
        statusBadge = '<span class="badge badge-verified">✓ Fully Allocated</span>';
      } else if (totalClaimed < itemTotalQty) {
        statusBadge = `<span class="badge badge-pending">⚠️ ${unassigned} unassigned</span>`;
      } else {
        statusBadge = '<span class="badge" style="background: rgba(244,63,94,0.2); color: #fecdd3; border: 1px solid var(--accent-rose);">⚠️ Over-allocated</span>';
      }

      const chipsHtml = claims.map(c => {
        const p = snap.participants?.find(part => part.id === c.participant_id);
        const name = p ? p.name : c.participant_id;
        const isSelected = c.participant_id === state.currentUserId;
        const qStr = formatRat(c.quantity);
        let badgeLabel = '';
        if (c.assigned_by && c.assigned_by !== c.participant_id) {
          badgeLabel = ' <span style="font-size: 0.68rem; color: #a5b4fc;">(Organizer Assigned)</span>';
        } else if (!p?.organizer) {
          badgeLabel = ' <span style="font-size: 0.68rem; color: #6ee7b7;">(Diner Claim)</span>';
        }
        return `<span class="chip ${isSelected ? 'own-chip' : ''}">${escapeHtml(name)}: ${qStr}${badgeLabel}</span>`;
      }).join('');

      const priceDisplay = isComplimentary
        ? '<span class="complimentary-badge">Complimentary · RM 0.00</span>'
        : formatSen(item.line_sen);

      const metaDisplay = isComplimentary
        ? `Total Qty: ${itemTotalQty} &bull; ${statusBadge}`
        : `Total: ${itemTotalQty} &bull; Allocated: ${totalClaimed} / ${itemTotalQty} &bull; ${statusBadge}`;

      const progressBarHtml = isComplimentary ? '' : `
        <div class="progress-bar-wrap">
          <div class="progress-bar-fill ${totalClaimed > itemTotalQty ? 'overclaimed' : ''}" style="width: ${pct}%"></div>
        </div>
      `;

      const actionsHtml = isComplimentary ? `
        <div style="font-size: 0.85rem; color: var(--text-muted); padding: 4px 0;">
          Complimentary (Free)
        </div>
      ` : `
        <div class="claim-actions">
          <div style="display: flex; align-items: center; gap: 8px;">
            <span style="font-size: 0.85rem; font-weight: 600; color: var(--text-muted);">Your Portion:</span>
            <div class="quantity-stepper numeric-stepper" role="group" aria-label="Your portion">
              <button type="button" class="btn btn-secondary btn-sm stepper-btn claim-dec-btn" data-id="${item.id}" data-current="${targetQty}" data-target="${state.currentUserId}" data-rev="${itemRevision}" aria-label="Decrease portion" ${targetQty <= 0 ? 'disabled' : ''}>−</button>
              <span class="step-val" aria-live="polite">${targetQty}</span>
              <button type="button" class="btn btn-secondary btn-sm stepper-btn claim-inc-btn" data-id="${item.id}" data-current="${targetQty}" data-target="${state.currentUserId}" data-rev="${itemRevision}" aria-label="Increase portion" ${targetQty >= itemTotalQty ? 'disabled' : ''}>+</button>
            </div>
          </div>
          <div>
            <button class="btn btn-secondary btn-sm claim-all-btn" data-id="${item.id}" data-target="${state.currentUserId}" data-rev="${itemRevision}" data-total="${itemTotalQty}" data-unassigned="${unassigned}">
              Claim All
            </button>
          </div>
        </div>
      `;

      return `
        <div class="item-card ${isComplimentary ? 'is-complimentary' : ''}" id="item-card-${item.id}" data-item-id="${item.id}" data-revision="${itemRevision}">
          <div class="item-header">
            <div>
              <div class="item-label">${escapeHtml(item.label)}</div>
              <div class="item-meta">${metaDisplay}</div>
            </div>
            <div class="item-price">${priceDisplay}</div>
          </div>

          ${progressBarHtml}
          ${actionsHtml}
          ${chipsHtml ? `<div class="chips-row">${chipsHtml}</div>` : ''}
        </div>
      `;
    }).join('');

    return `
      <div id="allocation-section" class="card">
        <h3 id="allocation-heading" class="card-title workflow-section-heading" tabindex="-1">Claim Your Portions</h3>
        <p class="card-desc">Set your portion for each item you shared.</p>
        ${itemsHtml}
      </div>
    `;
  }

  // 2. ORGANIZER VIEW: Concept C (Unified Expandable Hybrid)
  const itemsHtml = items.map(item => {
    const stateItem = snap.items?.find(i => i.item_id === item.id);
    const itemRevision = stateItem ? stateItem.item_revision : 0;
    const isComplimentary = item.line_sen === 0;
    const claims = snap.claims?.filter(c => c.item_id === item.id) || [];
    const hasPendingClaims = claims.length > 0 && claims.some(c => c.status === 'pending' || (c.financial_revision !== undefined && c.financial_revision !== snap.financial_revision));

    const totalClaimedRat = claims.reduce((acc, c) => addFractions(acc, c.quantity), 0);
    const totalClaimed = ratToNum(totalClaimedRat);
    const itemTotalQty = ratToNum(item.quantity);
    const isComplete = Math.abs(totalClaimed - itemTotalQty) < 0.0001;
    const isOver = totalClaimed > itemTotalQty;
    const unassignedRat = subtractFractions(item.quantity, totalClaimedRat);
    const canQuickAssign = !hasPendingClaims && ratToNum(unassignedRat) >= 1;
    const quickAssignHelp = hasPendingClaims
      ? 'Allocations need re-confirmation after receipt changes.'
      : (ratToNum(unassignedRat) <= 0
        ? 'Fully allocated. Use Details / Split to reallocate.'
        : 'Use Details / Split for fractional portions.');
    const pct = Math.min(100, Math.round((totalClaimed / itemTotalQty) * 100));
    const isExpanded = state.expandedHybridItemIds.has(item.id);

    let statusBadge = '';
    let cardStatusClass = 'is-unassigned';
    if (isComplimentary) {
      statusBadge = '<span class="badge badge-complimentary">Complimentary · No allocation needed</span>';
      cardStatusClass = 'is-complimentary';
    } else if (hasPendingClaims) {
      statusBadge = '<span class="badge badge-pending">⚠️ Re-confirmation Needed</span>';
      cardStatusClass = 'is-pending-confirmation';
    } else if (isComplete) {
      statusBadge = '<span class="badge badge-verified">✓ Fully Allocated</span>';
      cardStatusClass = 'is-complete';
    } else if (isOver) {
      statusBadge = '<span class="badge badge-danger">⚠️ Over-allocated</span>';
      cardStatusClass = 'is-over';
    } else {
      statusBadge = `<span class="badge badge-pending">⚠️ ${formatRat(unassignedRat)} unassigned</span>`;
      cardStatusClass = 'is-unassigned';
    }

    const priceDisplay = isComplimentary
      ? '<span class="complimentary-badge">Complimentary · RM 0.00</span>'
      : formatSen(item.line_sen);

    const metaDisplay = isComplimentary
      ? `Total Qty: ${itemTotalQty} &bull; ${statusBadge}`
      : `Total Qty: ${itemTotalQty} &bull; Allocated: ${formatRat(totalClaimedRat)} / ${itemTotalQty} &bull; ${statusBadge}`;

    const progressBarHtml = isComplimentary ? '' : `
      <div class="progress-bar-wrap">
        <div class="progress-bar-fill ${isOver ? 'overclaimed' : (hasPendingClaims ? 'pending-confirmation' : '')}" style="width: ${pct}%"></div>
      </div>
    `;

    const clusterHtml = isComplimentary ? `
      <div class="complimentary-notice" style="font-size: 0.85rem; color: var(--text-muted); padding: 6px 0;">
        Complimentary (Free)
      </div>
    ` : `
      <div class="hybrid-pill-cluster">
        ${activeParts.map(p => {
          const claim = claims.find(c => c.participant_id === p.id);
          const claimedQty = claim ? ratToNum(claim.quantity) : 0;
          const isClaimed = claimedQty > 0;
          const qStr = claim ? formatRat(claim.quantity) : '0';

          if (!isClaimed) {
            const title = canQuickAssign
              ? `Assign 1 portion to ${escapeHtml(p.name)}`
              : `Quick assignment unavailable for ${escapeHtml(p.name)}. ${quickAssignHelp}`;
            return `
              <button type="button" class="hybrid-pill hybrid-pill-available" data-action="hybrid-quick-assign" data-item="${item.id}" data-target="${p.id}" data-rev="${itemRevision}" title="${title}" ${canQuickAssign ? '' : `disabled aria-describedby="quick-assign-help-${item.id}"`}>
                <span class="pill-plus">+</span>
                <span class="pill-avatar">${p.organizer ? '👑' : '🍽️'}</span>
                <span class="pill-name">${escapeHtml(p.name)}</span>
              </button>
            `;
          } else {
            const isOrgAssigned = Boolean(claim.assigned_by && claim.assigned_by !== claim.participant_id);
            const title = `${escapeHtml(p.name)}: allocated ${qStr} portion${qStr === '1' ? '' : 's'}. Tap to edit in Details / Split`;
            return `
              <button type="button" class="hybrid-pill hybrid-pill-allocated ${isOrgAssigned ? 'is-org-assigned' : 'is-diner-claimed'}" data-action="hybrid-open-details" data-item="${item.id}" data-target="${p.id}" title="${title}">
                <span class="pill-avatar">${p.organizer ? '👑' : '🍽️'}</span>
                <span class="pill-name">${escapeHtml(p.name)}</span>
                <span class="pill-sep">·</span>
                <span class="pill-qty">${qStr}</span>
              </button>
            `;
          }
        }).join('')}
        <button type="button" class="btn btn-secondary btn-sm hybrid-details-btn" data-action="hybrid-toggle-details" data-item="${item.id}" aria-expanded="${isExpanded}">
          <span>${isExpanded ? '▴ Close' : '▾ Details / Split'}</span>
        </button>
      </div>
      ${canQuickAssign ? '' : `<p class="item-meta" id="quick-assign-help-${item.id}">${quickAssignHelp}</p>`}
      ${hasPendingClaims ? `
        <div style="margin-top: 8px;">
          <button type="button" class="btn btn-warning btn-sm reconfirm-item-btn" data-item="${item.id}" data-rev="${itemRevision}" style="font-size: 0.8rem; padding: 4px 10px;">
            ✓ Re-confirm Allocation
          </button>
        </div>
      ` : ''}
    `;

    let drawerHtml = '';
    if (isExpanded && !isComplimentary) {
      drawerHtml = `
        <div class="hybrid-drawer" id="hybrid-drawer-${item.id}">
          ${renderHybridDetailContent(item, snap, activeParts, false)}
        </div>
      `;
    }

    return `
      <div class="hybrid-item-card ${cardStatusClass}" id="item-card-${item.id}" data-item-id="${item.id}" data-revision="${itemRevision}">
        <div class="item-header">
          <div>
            <div class="item-label">${escapeHtml(item.label)}</div>
            <div class="item-meta">${metaDisplay}</div>
          </div>
          <div class="item-price">${priceDisplay}</div>
        </div>

        ${progressBarHtml}
        ${clusterHtml}
        ${drawerHtml}
      </div>
    `;
  }).join('');

  let mobileSheetHtml = '';
  if (state.activeMobileSheetItemId) {
    const sheetItem = items.find(it => it.id === state.activeMobileSheetItemId);
    if (sheetItem) {
      const claims = snap.claims?.filter(c => c.item_id === sheetItem.id) || [];
      const totalClaimedRat = claims.reduce((acc, c) => addFractions(acc, c.quantity), 0);
      const totalClaimed = ratToNum(totalClaimedRat);
      const itemTotalQty = ratToNum(sheetItem.quantity);
      let badgeHtml = '';
      if (Math.abs(totalClaimed - itemTotalQty) < 0.0001) badgeHtml = '<span class="badge badge-verified">✓ Fully Allocated</span>';
      else if (totalClaimed > itemTotalQty) badgeHtml = '<span class="badge badge-danger">⚠️ Over-allocated</span>';
      else badgeHtml = `<span class="badge badge-pending">⚠️ ${formatRat(subtractFractions(sheetItem.quantity, totalClaimedRat))} unassigned</span>`;

      mobileSheetHtml = `
        <div class="bottom-sheet-scrim" data-action="close-sheet"></div>
        <div class="bottom-sheet-modal" role="dialog" aria-modal="true" aria-labelledby="bottom-sheet-title" id="hybrid-bottom-sheet" tabindex="-1">
          <div class="bottom-sheet-handle"></div>
          <div class="bottom-sheet-header">
            <div>
              <h3 id="bottom-sheet-title" class="bottom-sheet-item-title">${escapeHtml(sheetItem.label)}</h3>
              <div class="bottom-sheet-item-meta">Total Qty: ${itemTotalQty} &bull; ${formatSen(sheetItem.line_sen)} &bull; ${badgeHtml}</div>
            </div>
            <button type="button" class="bottom-sheet-close-btn" data-action="close-sheet" aria-label="Close sheet">✕</button>
          </div>
          <div class="bottom-sheet-body">
            ${renderHybridDetailContent(sheetItem, snap, activeParts, true)}
          </div>
        </div>
      `;
    }
  }

  return `
    <div id="allocation-section" class="card">
      <h3 id="allocation-heading" class="card-title workflow-section-heading" tabindex="-1">Item Allocation</h3>
      ${itemsHtml}
    </div>
    ${mobileSheetHtml}
  `;
}

function clearSimulationTimers(id = null) {
  for (const [participant, timers] of state.paymentTimers) {
    if (id === null || participant === id) {
      timers.forEach(clearTimeout);
      state.paymentTimers.delete(participant);
    }
  }
}

function resetSimulationView() {
  clearSimulationTimers();
  state.paymentEpoch++;
  state.paymentSimulations.clear();
  state.paymentBusy.clear();
  state.paymentReadSeq.clear();
  state.paymentLeavingId = null;
}

/**
 * What a final simulated result means for the person looking at it. A finalized share has one payment
 * reference and KaiPay takes one payment for it, so nobody, the organizer included, can start another try.
 */
function simulationHint(result, participant, snap) {
  if (result === 'AUTHORIZED') return 'Simulation only: no money moved and the bill is unchanged.';
  const own = participant.id === snap.current_participant_id;
  // The balance of the settlement card further down: the hint must not send someone who owes nothing to pay.
  const balance = snap.settlement?.outstanding_net_balances?.find(b => b.participant_id === participant.id)?.outstanding_net_balance_sen;
  const next = balance >= 0 ? `but ${own ? "you don't" : `${participant.name} doesn't`} owe anything on this bill`
    : !own ? `so agree with ${participant.name} on how to settle this share`
      : snap.is_organizer ? 'so settle your share as usual, without KaiPay' : 'so ask the organizer how to settle your share';
  return `This simulated payment ${result === 'DECLINED' ? 'was declined' : 'failed'} and can't be tried again, ${next}.`;
}

/** The whole share of each person who has one in the finalized calculation: participant id to sen. */
function finalShares(snap) {
  const shares = new Map();
  const consumption = snap.calculation?.consumption;
  for (const entry of Array.isArray(consumption) ? consumption : []) {
    if (entry && entry.participant_id !== undefined && entry.sen !== undefined) {
      shares.set(entry.participant_id, entry.sen);
    }
  }
  return shares;
}

/** Whose simulated payment this reader may see: a diner only their own, the organizer every active person's. */
function simulationPeople(snap) {
  if (!snap.payment_simulation_enabled) return [];
  const shares = finalShares(snap);
  return (snap.participants ?? [])
    .filter(p => shares.has(p.id) && (snap.is_organizer || p.id === snap.current_participant_id)
      && !snap.inactive_participant_ids?.includes(p.id))
    .map(participant => ({ participant, sen: shares.get(participant.id) }));
}

/**
 * Approved simulated payments, on a line of their own next to the real funding status. Display only:
 * nothing may add this sum to the funding, the progress bar or a balance.
 */
function renderSimulatedLine(snap) {
  const people = simulationPeople(snap).filter(({ sen }) => sen > 0);
  const approved = people.filter(({ participant }) => state.paymentSimulations.get(participant.id)?.state === 'AUTHORIZED');
  if (!approved.length) return '';
  const sum = formatSen(approved.reduce((total, { sen }) => total + sen, 0));
  const what = snap.is_organizer
    ? `${sum} approved in KaiPay at the last check (${approved.length} of ${people.length} ${people.length === 1 ? 'person' : 'people'})`
    : `your ${sum} was approved in KaiPay`;
  return `<p id="simulated-funding-line" class="simulated-line">Simulated: ${what}. Not real money, so it isn't counted here.</p>`;
}

// Once the bill is funded nothing is left to pay, so only a row that says something is worth showing.
const SIMULATION_STATES_WHEN_FUNDED = ['AUTHORIZED', 'DECLINED', 'FAILED', 'CONFLICT', 'UNEXPECTED_STATUS', 'PENDING',
  'REQUEST_UNKNOWN', 'UNAVAILABLE'];

/** The KaiPay demo of the restaurant card. It is no way to pay the bill, and the page says so. */
function renderSimulationSection(snap) {
  const billOpen = snap.funding.unfunded_sen > 0;
  const people = simulationPeople(snap).filter(({ participant }) => billOpen
    || SIMULATION_STATES_WHEN_FUNDED.includes(state.paymentSimulations.get(participant.id)?.state));
  if (!people.length) return '';
  return `
      <section id="kaipay-demo-section" class="simulation-section" aria-labelledby="kaipay-demo-heading">
        <h3 id="kaipay-demo-heading">Demo: pay the restaurant with KaiPay</h3>
        <p class="simulation-notice">Simulation only. No money moves and the bill stays as it is. The demo always uses the whole share.</p>
        <ul class="simulation-people" role="list">
          ${people.map(({ participant, sen }) => `<li>
            <div class="simulation-person"><strong>${escapeHtml(participant.name)}</strong> <span class="simulation-share">${formatSen(sen)}</span></div>
            ${renderSimulationControl(participant, snap, billOpen)}
          </li>`).join('')}
        </ul>
      </section>`;
}

function renderSimulationControl(participant, snap, billOpen) {
  const value = state.paymentSimulations.get(participant.id);
  const busy = state.paymentBusy.has(participant.id);
  const checkout = Boolean(snap.payment_checkout_enabled);
  const labels = {
    NO_PAYMENT_NEEDED: 'No payment needed (zero allocation)', NOT_SENT: checkout ? 'No payment has arrived yet' : 'Not requested',
    REQUEST_UNKNOWN: 'Request uncertain — refresh status first', PENDING: 'Pending simulated authorization',
    AUTHORIZED: 'Simulated authorization approved', DECLINED: 'Simulated authorization declined',
    FAILED: 'Simulated authorization failed', CONFLICT: 'Request conflict — operator review needed',
    UNAVAILABLE: 'Status unavailable — refresh to check again', UNEXPECTED_STATUS: 'Unsupported payment status — operator review needed',
  };
  // The server learned this result from KaiPay's signed callback, not from a status check.
  const fromCallback = value?.source === 'callback' && ['AUTHORIZED', 'DECLINED', 'FAILED'].includes(value.state);
  const terminal = ['NO_PAYMENT_NEEDED', 'AUTHORIZED', 'DECLINED', 'FAILED', 'CONFLICT', 'UNEXPECTED_STATUS'].includes(value?.state);
  // Offered only once the status was read, so never next to a payment that is already there.
  const canPay = billOpen && checkout && value && !terminal && !value.paymentId;
  const canInitiate = billOpen && !checkout && snap.is_organizer && !terminal && (!value?.exists || value?.state === 'NOT_SENT' || value?.refreshed);
  const status = busy ? (state.paymentLeavingId === participant.id ? 'Opening KaiPay…' : 'Checking simulation…')
    : (labels[value?.state] || 'Simulation status not loaded') + (fromCallback ? ', confirmed by callback' : '');
  // Approved, declined and failed differ by icon and words, not only by colour.
  const icon = busy ? undefined : { AUTHORIZED: '✓', DECLINED: '✕', FAILED: '!' }[value?.state];
  return `<div class="allocation-simulation" id="${escapeHtml(simulationRowId(participant.id))}" tabindex="-1" role="group" aria-label="KaiPay demo for ${escapeHtml(participant.name)}" aria-describedby="${escapeHtml(simulationRowId(participant.id))}-result" data-simulation-participant="${escapeHtml(participant.id)}">
    ${icon ? `<div class="simulation-result simulation-result-${value.state.toLowerCase()}" id="${escapeHtml(simulationRowId(participant.id))}-result" role="status">
      <span class="simulation-icon" aria-hidden="true">${icon}</span>
      <strong class="simulation-status">${status}</strong>
      <span class="simulation-hint">${escapeHtml(simulationHint(value.state, participant, snap))}</span>
      ${value.clientReference ? `<span class="simulation-reference">KaiPay reference: ${escapeHtml(value.clientReference.slice(0, 8))}</span>` : ''}
    </div>` : `<span class="simulation-status" id="${escapeHtml(simulationRowId(participant.id))}-result" role="status">${status}</span>`}
    ${value?.observedAt ? `<span class="simulation-observed">Last observed ${escapeHtml(new Date(value.observedAt * 1000).toLocaleTimeString())}</span>` : ''}
    <div class="simulation-actions">
      ${canPay ? `<button type="button" class="btn btn-primary" id="${escapeHtml(payButtonId(participant.id))}" data-simulation-action="pay" data-participant-id="${escapeHtml(participant.id)}" ${payWait(participant.id) ? 'aria-disabled="true" aria-label="Pay with KaiPay (demo), wait a moment" ' : ''}${busy || state.paymentLeavingId !== null ? 'disabled' : ''}>${payButtonText(participant.id)}</button>` : ''}
      ${canInitiate ? `<button type="button" class="btn btn-secondary" data-simulation-action="initiate" data-participant-id="${escapeHtml(participant.id)}" ${busy ? 'disabled' : ''}>${value?.exists && value.state !== 'NOT_SENT' ? 'Retry same simulation' : 'Simulate authorization'}</button>` : ''}
      <button type="button" class="btn btn-secondary" data-simulation-action="refresh" data-participant-id="${escapeHtml(participant.id)}" ${busy ? 'disabled' : ''}>Refresh status</button>
    </div>
  </div>`;
}

function showSimulation(participantId, next, refreshed, schedule) {
  const prior = state.paymentSimulations.get(participantId);
  if (prior?.paymentVersion != null && next.paymentVersion != null && next.paymentVersion < prior.paymentVersion) return;
  next.refreshed = refreshed;
  state.paymentSimulations.set(participantId, next);
  if (['PENDING', 'REQUEST_UNKNOWN'].includes(next.state) && schedule) scheduleSimulationReads(participantId);
  else if (!['PENDING', 'REQUEST_UNKNOWN'].includes(next.state)) clearSimulationTimers(participantId);
}

async function requestSimulation(participantId, initiate = false, schedule = true) {
  if (!state.mealId || state.paymentBusy.has(participantId) || document.visibilityState === 'hidden') return;
  const meal = state.mealId;
  const epoch = state.paymentEpoch;
  const seq = (state.paymentReadSeq.get(participantId) || 0) + 1;
  state.paymentReadSeq.set(participantId, seq);
  state.paymentBusy.add(participantId);
  updateMealUI();
  try {
    const result = await apiCall(`/api/meals/${encodeURIComponent(meal)}/participants/${encodeURIComponent(participantId)}/payment-simulation`,
      initiate ? 'POST' : 'GET', initiate ? {} : null);
    if (state.mealId !== meal || state.paymentEpoch !== epoch || state.paymentReadSeq.get(participantId) !== seq) return;
    showSimulation(participantId, result.payment_simulation, !initiate, schedule);
  } catch (err) {
    if (state.mealId !== meal || state.paymentEpoch !== epoch) return;
    if (err.status === 401 || err.status === 403) {
      resetSimulationView();
      showAlert('Simulation access expired or was revoked. Reload your meal session.', 'error');
    } else {
      const prior = state.paymentSimulations.get(participantId);
      state.paymentSimulations.set(participantId, {...prior, exists: prior?.exists || initiate,
        state: initiate ? 'REQUEST_UNKNOWN' : 'UNAVAILABLE', refreshed: !initiate});
      if (initiate && schedule) scheduleSimulationReads(participantId);
    }
  } finally {
    if (state.mealId === meal && state.paymentEpoch === epoch) {
      state.paymentBusy.delete(participantId);
      updateMealUI();
      showPaymentReturn(participantId);
    }
  }
}

// --- "Pay with KaiPay" (docs/payment-simulation.md) ---
const CHECKOUT_RETURN_KEY = 'settletable_checkout_return';
const CHECKOUT_LEAVING_MS = 20000;

function payButtonId(participantId) {
  return `pay-with-kaipay-${participantId}`;
}

function simulationRowId(participantId) {
  return `kaipay-demo-${participantId}`;
}

// Short IDs like D1 are the same in every meal, so the meal belongs to the key.
const payWaitKey = (participantId) => `${state.mealId}/${participantId}`;

/** Seconds until KaiPay's page may be asked for again. The limit belongs to one share. */
function payWait(participantId) {
  return Math.max(0, Math.ceil(((state.paymentWaitUntil.get(payWaitKey(participantId)) || 0) - Date.now()) / 1000));
}

function payButtonText(participantId) {
  const seconds = payWait(participantId);
  return seconds ? `Pay with KaiPay (demo) in ${seconds} s` : 'Pay with KaiPay (demo)';
}

// Changes only the button: a redraw every second would disturb half-filled forms. It stays focusable while it counts,
// and its spoken name does not count.
function countPayWait(participantId, seconds) {
  const key = payWaitKey(participantId);
  state.paymentWaitUntil.set(key, Date.now() + seconds * 1000);
  const tick = () => {
    const over = state.paymentWaitUntil.get(key) <= Date.now();
    if (over) state.paymentWaitUntil.delete(key);
    const button = payWaitKey(participantId) === key && document.getElementById(payButtonId(participantId));
    if (button) {
      button.textContent = payButtonText(participantId);
      if (over) ['aria-disabled', 'aria-label'].forEach(name => button.removeAttribute(name));
    }
    if (state.paymentWaitUntil.has(key)) setTimeout(tick, 1000);
  };
  setTimeout(tick, 1000);
}

/** Ask for the link to KaiPay's page and go there in this tab. The link is used once and kept nowhere. */
async function openKaiPay(participantId) {
  if (!state.mealId || state.paymentBusy.has(participantId) || state.paymentLeavingId !== null || payWait(participantId)) return;
  const meal = state.mealId;
  const epoch = state.paymentEpoch;
  const current = () => state.mealId === meal && state.paymentEpoch === epoch;
  state.paymentBusy.add(participantId);
  state.paymentLeavingId = participantId;
  updateMealUI();
  let leaving = false;
  try {
    const result = await apiCall(`/api/meals/${encodeURIComponent(meal)}/participants/${encodeURIComponent(participantId)}/payment-checkout`,
      'POST', {});
    if (!current()) return;
    showSimulation(participantId, result.payment_simulation, true, true);
    if (result.checkout_url) {
      try {
        sessionStorage.setItem(CHECKOUT_RETURN_KEY,
          JSON.stringify({ mealId: meal, reference: result.payment_simulation.clientReference }));
      } catch {
        // Without storage the way back simply ends on the start page.
      }
      leaving = true; // the button stays locked until this page is gone
      window.location.assign(result.checkout_url);
      // Still here after a while: the person stopped the browser on its way. Do not stay locked for good.
      setTimeout(() => { if (current()) readSimulationsAgain(); }, CHECKOUT_LEAVING_MS);
    }
  } catch (err) {
    if (!current()) return;
    if (err.status === 401 || err.status === 403) {
      resetSimulationView();
      updateMealUI();
      showAlert('Simulation access expired or was revoked. Reload your meal session.', 'error');
    } else if (err.code === 'conflicting_credentials') {
      handleApiError(err);
    } else if (err.code === 'rate_limit_exceeded') {
      countPayWait(participantId, err.retryAfter);
      showAlert(`Wait ${err.retryAfter} ${err.retryAfter === 1 ? 'second' : 'seconds'}, then try again.`, 'info');
    } else if (err.code === 'checkout_unavailable' || err.code === 'checkout_disabled') {
      showAlert("KaiPay's payment page isn't available now.", 'error');
    } else if (err.code === 'checkout_retry') {
      if (err.retryAfter) countPayWait(participantId, err.retryAfter);
      showAlert(`KaiPay didn't answer. Try again${err.retryAfter ? ` in ${err.retryAfter} ${err.retryAfter === 1 ? 'second' : 'seconds'}` : ''}.`, 'error');
    } else {
      showAlert("The payment page couldn't be opened. Refresh the status, then try again.", 'error');
    }
  } finally {
    if (!leaving && current()) {
      state.paymentBusy.delete(participantId);
      state.paymentLeavingId = null;
      updateMealUI();
      // The locked button lost the keyboard's place; give it back unless the person moved on.
      if (document.activeElement === document.body) document.getElementById(payButtonId(participantId))?.focus({ preventScroll: true });
    }
  }
}

const RETURN_INPUTS = ['wheel', 'touchstart', 'pointerdown', 'keydown'];

/** Someone just back from KaiPay is taken to that share once, unless they already move around by themselves. */
function watchPaymentReturn(mealId, reference) {
  state.paymentReturn = { mealId, reference };
  RETURN_INPUTS.forEach(type => window.addEventListener(type, endPaymentReturn, { passive: true, capture: true }));
}

function endPaymentReturn() {
  state.paymentReturn = null;
  RETURN_INPUTS.forEach(type => window.removeEventListener(type, endPaymentReturn, { capture: true }));
}

/** After a share was read: is it the one the person came back for? Then show it, and never again. */
function showPaymentReturn(participantId) {
  const back = state.paymentReturn;
  if (!back) return;
  if (back.mealId !== state.mealId) { endPaymentReturn(); return; }
  if (state.paymentSimulations.get(participantId)?.clientReference !== back.reference) return;
  endPaymentReturn();
  // On a paid bill a payment that never arrived has no row.
  const row = document.getElementById(simulationRowId(participantId));
  if (!row) return;
  row.scrollIntoView({ block: 'center' });
  row.focus({ preventScroll: true });
}

/** KaiPay's way back is /?reference=<id>. It proves nothing: at most it reopens the meal this tab left. */
function consumePaymentReturn() {
  const params = new URLSearchParams(window.location.search);
  if (!params.has('reference')) return;
  let target = null;
  try {
    const left = JSON.parse(sessionStorage.getItem(CHECKOUT_RETURN_KEY));
    if (left && left.reference === params.get('reference')) {
      sessionStorage.removeItem(CHECKOUT_RETURN_KEY);
      target = safeNextHash(`#/meal/${left.mealId}`);
      if (target) watchPaymentReturn(left.mealId, left.reference);
    }
  } catch {
    // No storage, or not ours: the normal start page.
  }
  window.history.replaceState(null, '', target ? `/${target}` : window.location.pathname + window.location.hash);
}

// A page opened in the background skipped its reads. "Pay with KaiPay" waits for them, and on a paid bill a
// status that was never read has no row to refresh. Only those are read here, so not again at every return.
document.addEventListener('visibilitychange', () => {
  const snap = state.snapshot;
  if (document.visibilityState === 'visible' && state.mealId && snap?.payment_simulation_enabled) {
    loadSimulationReads(snap, id => !state.paymentSimulations.has(id));
  }
});

/** Unlock the buttons, but offer nothing before the status was read. */
function readSimulationsAgain() {
  resetSimulationView();
  updateMealUI();
  loadSimulationReads(state.snapshot);
}

// Back from KaiPay's page to this one as it was left, with its button still locked.
window.addEventListener('pageshow', (event) => {
  if (event.persisted && state.mealId && state.snapshot?.payment_checkout_enabled) readSimulationsAgain();
});

function scheduleSimulationReads(participantId) {
  clearSimulationTimers(participantId);
  const epoch = state.paymentEpoch;
  state.paymentTimers.set(participantId, [2, 5, 10, 30, 60, 90, 120].map(seconds => setTimeout(() => {
    if (state.paymentEpoch === epoch && document.visibilityState !== 'hidden') requestSimulation(participantId, false, false);
  }, seconds * 1000)));
}

async function loadSimulationReads(snap, wanted = () => true) {
  if (!snap.finalized || !snap.payment_simulation_enabled) return;
  const epoch = state.paymentEpoch;
  for (const participant of snap.participants || []) {
    if (state.paymentEpoch !== epoch) return;
    if ((snap.is_organizer || participant.id === snap.current_participant_id)
        && !snap.inactive_participant_ids?.includes(participant.id) && wanted(participant.id)) await requestSimulation(participant.id);
  }
}

// --- Experimental checkout demo (synthetic or observed-evidence, display only) ---
// Reads use their own endpoint on the allocation simulation schedule; they are
// never part of the 3 s snapshot poll. Copy never claims that money moved.
const CHECKOUT_DEMO_POLL_SECONDS = [2, 5, 10, 30, 60, 90, 120];
// Observed-evidence mode only: after the last fixed read, read every 15 s while the bridge's
// payment window (expiresAt) is open, then every 30 s until its review deadline
// (reviewExpiresAt). Both come from the status response; the client never invents a deadline.
const CHECKOUT_DEMO_OBSERVED_WINDOW_MS = 15000;
const CHECKOUT_DEMO_OBSERVED_REVIEW_MS = 30000;
const CHECKOUT_DEMO_LABELS = {
  REQUEST_UNKNOWN: 'Request outcome unknown — refresh status before requesting again',
  AWAITING_EVIDENCE: 'Awaiting synthetic evidence',
  EVIDENCE_DETECTED: 'Synthetic evidence detected — awaiting organizer review',
  NEEDS_REVIEW: 'Needs organizer review in the demo checkout',
  MANUALLY_CONFIRMED: 'Organizer marked the synthetic demo checkout confirmed — no money moved; balance unchanged',
  EXPIRED: 'Expired — you may request again',
  CONFLICT: 'Demo checkout conflict — automatic actions stopped',
  UNEXPECTED_STATUS: 'Unexpected demo checkout status — automatic actions stopped',
  UNAVAILABLE: 'Demo checkout status unavailable — refresh to check again',
};

// Observed-evidence mode: the bridge observed the organizer's own wallet notification.
// Display only; the first five rows are the documented observed mapping, word for word.
const CHECKOUT_DEMO_OBSERVED_LABELS = {
  AWAITING_EVIDENCE: "Waiting for the organizer's own wallet notification. Nothing is recorded in SettleTable. Transfer at most once; if already sent, do not send again.",
  EVIDENCE_DETECTED: 'Notification observed — unverified. The organizer checks their own wallet history in the bridge.',
  MANUALLY_CONFIRMED: 'Notification observed, unverified, manually confirmed by the organizer — SettleTable balance unchanged',
  NEEDS_REVIEW: 'Needs organizer review — not confirmed. Do not transfer again.',
  EXPIRED: 'Ended without confirmation. If money was sent, check your wallet history; do not transfer again.',
  REQUEST_UNKNOWN: 'Request outcome unknown — do not transfer. Refresh status before anything else.',
  CONFLICT: 'Demo checkout conflict — automatic actions stopped. Do not transfer.',
  UNEXPECTED_STATUS: 'Unexpected demo checkout status — automatic actions stopped. Do not transfer.',
  UNAVAILABLE: 'Demo checkout status unavailable — refresh to check again. Do not send money while it is unavailable.',
};
const CHECKOUT_DEMO_OBSERVED_PAYER_LINE = "Test transfer between the organizer's own wallets; the named diner did not pay.";

function checkoutDemoObservedLabel(intent) {
  if (intent.state === 'CONFLICT' && ['OBSERVED_CHECKOUT_SPENT', 'OBSERVED_AMOUNT_MISMATCH'].includes(intent.notCreatedReason)) {
    return 'Not created — do not transfer';
  }
  if (intent.state === 'UNEXPECTED_STATUS' && intent.notCreatedReason === 'EVIDENCE_MODE_MISMATCH') {
    return 'Bridge mode does not match this SettleTable configuration — do not transfer';
  }
  if (intent.state === 'NOT_CREATED') {
    return intent.notCreatedReason === 'REFERENCE_NOT_FOUND'
      ? 'Demo checkout was not created — do not transfer. You may request the same checkout again.'
      : 'Demo checkout was not created — do not transfer.';
  }
  if (intent.referenceLost) return 'Demo checkout record missing from the bridge — unavailable until the operator checks it. Do not transfer again.';
  return CHECKOUT_DEMO_OBSERVED_LABELS[intent.state] || CHECKOUT_DEMO_OBSERVED_LABELS.UNEXPECTED_STATUS;
}

function checkoutDemoIsObserved(snap) {
  return snap?.checkout_demo_observed === true || state.checkoutDemo?.observed === true;
}

function checkoutDemoLabel(intent, observed = false) {
  if (observed) return checkoutDemoObservedLabel(intent);
  if (intent.state === 'NOT_CREATED') {
    return intent.notCreatedReason === 'SAME_AMOUNT_HELD'
      ? 'Another demo checkout holds this amount. It can last up to 40 minutes.'
      : 'Demo checkout was not created — you may request it again';
  }
  if (intent.referenceLost) return 'Demo checkout record missing from the bridge — unavailable until the operator checks it';
  return CHECKOUT_DEMO_LABELS[intent.state] || CHECKOUT_DEMO_LABELS.UNEXPECTED_STATUS;
}

// Multi-diner observed mode: one card per diner who owes the organizer, each with its own
// observed checkout at the diner's share less a sen offset. Copy is factual and unverified.
const CHECKOUT_DEMO_MULTI_LABELS = {
  AWAITING_EVIDENCE: 'Waiting — no TNG payment notification has been matched to this checkout. Nothing is recorded in SettleTable.',
  EVIDENCE_DETECTED: 'Notification observed — unverified. The organizer checks TNG before confirming in the bridge.',
  MANUALLY_CONFIRMED: 'Manually confirmed by the organizer — notification unverified',
  NEEDS_REVIEW: 'Ambiguous — not confirmed; notification unverified. The organizer checks TNG history; any reimbursement is recorded manually in SettleTable.',
  EXPIRED: 'Ended without confirmation. The organizer checks TNG history; any reimbursement is recorded manually in SettleTable.',
  REQUEST_UNKNOWN: 'Request outcome unknown — it is not known whether this checkout exists. Refresh status.',
  CONFLICT: 'Checkout conflict — automatic actions stopped.',
  UNEXPECTED_STATUS: 'Unexpected checkout status — automatic actions stopped.',
  UNAVAILABLE: 'Checkout status unavailable — refresh to check again.',
};
const CHECKOUT_DEMO_MULTI_NOTICE = "The organizer's phone reads its own TNG payment notifications to update this status. TNG shows the organizer your name and amount. From the notification, SettleTable and the bridge keep only the amount, the time and technical IDs, never your name. The organizer checks TNG before marking you paid.";
const CHECKOUT_DEMO_MULTI_AMOUNT_LINE = 'A notification shows an amount and time only; it does not show that this diner paid.';
const CHECKOUT_DEMO_MULTI_NO_FREE = 'No distinct amount within 9 sen of this share is free right now. It is offered again when a held amount frees up.';

function checkoutDemoSpokenHint(paySen) {
  return `My phone reads my TNG payment alerts to update the bill. It keeps the amount and time, not your name. I still check TNG myself before marking you paid. Please pay exactly ${formatSen(paySen)}.`;
}

function checkoutDemoMultiLabel(intent) {
  if (intent.state === 'CONFLICT' && intent.notCreatedReason === 'OBSERVED_CHECKOUT_SPENT') {
    return 'Not created — the bridge has no observed checkouts left. No checkout exists for this diner.';
  }
  if (intent.state === 'CONFLICT' && intent.notCreatedReason === 'OBSERVED_AMOUNT_MISMATCH') {
    return 'Not created — the bridge refused this amount. No checkout exists for this diner.';
  }
  if (intent.state === 'UNEXPECTED_STATUS' && intent.notCreatedReason === 'EVIDENCE_MODE_MISMATCH') {
    return 'Bridge mode does not match this SettleTable configuration — automatic actions stopped.';
  }
  if (intent.state === 'NOT_CREATED') {
    return intent.notCreatedReason === 'REFERENCE_NOT_FOUND'
      ? 'Not created — the bridge has no checkout for this diner. You may request the same checkout again.'
      : 'Not created — the bridge reports that another checkout holds this amount. No checkout exists for this diner.';
  }
  if (intent.referenceLost) return 'Checkout record missing from the bridge — unavailable until the operator checks it.';
  return CHECKOUT_DEMO_MULTI_LABELS[intent.state] || CHECKOUT_DEMO_MULTI_LABELS.UNEXPECTED_STATUS;
}

function checkoutDemoIsMulti(snap) {
  return snap?.checkout_demo_multi === true || state.checkoutDemo?.multi === true;
}

// The intents the read schedule follows: every open intent in multi-diner mode, else the latest.
function checkoutDemoOpenIntents(result) {
  const open = intent => Boolean(intent) && !intent.terminal && !intent.latched;
  if (result?.multi === true) return (Array.isArray(result.intents) ? result.intents : []).filter(open);
  return open(result?.intent) ? [result.intent] : [];
}

function checkoutDemoNeedsPolling(result) {
  return checkoutDemoOpenIntents(result).length > 0;
}

function clearCheckoutDemoTimers() {
  state.checkoutDemoTimers.forEach(clearTimeout);
  state.checkoutDemoTimers = [];
  clearTimeout(state.checkoutDemoTailTimer);
  state.checkoutDemoTailTimer = null;
  state.checkoutDemoTail = false;
}

// An RFC 3339 timestamp as carried by the status response, in epoch milliseconds, or NaN.
// Any form this does not parse (NaN) safely ends the observed reads after the fixed schedule.
function checkoutDemoInstant(value) {
  const m = typeof value === 'string'
    && /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|([+-])(\d{2}):(\d{2}))$/.exec(value);
  if (!m) return NaN;
  const ms = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0), +((m[7] || '0') + '00').slice(0, 3));
  const offset = m[8] === 'Z' ? 0 : (m[9] === '-' ? -1 : 1) * (+m[10] * 60 + +m[11]) * 60000;
  return ms - offset;
}

// Observed mode: the delay before the next read after the fixed schedule, or null to stop.
// Decided from the latest response, so one read always follows each deadline.
// In multi-diner mode the earliest need wins: 15 s while any open checkout's window is open,
// else 30 s while any open checkout's review deadline is ahead.
function checkoutDemoObservedNextDelay(result, nowMs) {
  if (result?.observed !== true) return null;
  let review = false;
  for (const intent of checkoutDemoOpenIntents(result)) {
    const windowEnd = checkoutDemoInstant(intent.expiresAt);
    if (!Number.isFinite(windowEnd)) continue;
    if (nowMs < windowEnd) return CHECKOUT_DEMO_OBSERVED_WINDOW_MS;
    const reviewEnd = checkoutDemoInstant(intent.reviewExpiresAt);
    if (Number.isFinite(reviewEnd) && nowMs < reviewEnd) review = true;
  }
  return review ? CHECKOUT_DEMO_OBSERVED_REVIEW_MS : null;
}

function scheduleCheckoutDemoTailRead() {
  clearTimeout(state.checkoutDemoTailTimer);
  state.checkoutDemoTailTimer = null;
  const delay = document.visibilityState === 'hidden' ? null : checkoutDemoObservedNextDelay(state.checkoutDemo, Date.now());
  if (delay === null) {
    state.checkoutDemoTail = false;
    return;
  }
  const epoch = state.checkoutDemoEpoch;
  state.checkoutDemoTailTimer = setTimeout(() => {
    state.checkoutDemoTailTimer = null;
    if (state.checkoutDemoEpoch === epoch && document.visibilityState !== 'hidden') requestCheckoutDemo(null, false);
  }, delay);
}

function resumeCheckoutDemoReads() {
  if (checkoutDemoNeedsPolling(state.checkoutDemo)) scheduleCheckoutDemoReads();
  const reread = state.checkoutDemoRereadPending;
  if (reread && !state.checkoutDemoBusy) {
    state.checkoutDemoRereadPending = null;
    requestCheckoutDemo(null, reread.schedule);
  }
}

function resetCheckoutDemoView() {
  clearCheckoutDemoTimers();
  state.checkoutDemoEpoch++;
  state.checkoutDemo = null;
  state.checkoutDemoBusy = false;
  state.checkoutDemoRereadPending = null;
}

function scheduleCheckoutDemoReads() {
  clearCheckoutDemoTimers();
  const epoch = state.checkoutDemoEpoch;
  const last = CHECKOUT_DEMO_POLL_SECONDS[CHECKOUT_DEMO_POLL_SECONDS.length - 1];
  state.checkoutDemoTimers = CHECKOUT_DEMO_POLL_SECONDS.map(seconds => setTimeout(() => {
    if (state.checkoutDemoEpoch === epoch && document.visibilityState !== 'hidden') {
      // Observed mode: the last fixed read hands over to the deadline-bounded reads.
      if (seconds === last && state.checkoutDemo?.observed === true) state.checkoutDemoTail = true;
      requestCheckoutDemo(null, false);
    }
  }, seconds * 1000));
}

function checkoutDemoSuggestionKey(snap) {
  return JSON.stringify((snap?.settlement?.suggested_transfers || [])
    .map(t => [t.sender_id, t.receiver_id, t.amount_sen]));
}

function loadCheckoutDemo(snap, schedule = true) {
  if (!snap.finalized || !snap.is_organizer || !snap.checkout_demo_enabled) return;
  if (state.checkoutDemoBusy || document.visibilityState === 'hidden') {
    // The read in flight may have been answered before this change: read again once it settles
    // (or once the page is visible again).
    state.checkoutDemoRereadPending = {schedule: schedule || Boolean(state.checkoutDemoRereadPending?.schedule)};
    return;
  }
  requestCheckoutDemo(null, schedule);
}

async function requestCheckoutDemo(target = null, schedule = true) {
  if (!state.mealId || state.checkoutDemoBusy || document.visibilityState === 'hidden') return;
  const meal = state.mealId;
  const epoch = state.checkoutDemoEpoch;
  const seq = ++state.checkoutDemoSeq;
  let refreshAfter = false;
  state.checkoutDemoBusy = true;
  updateMealUI();
  try {
    // Multi-diner mode also sends the exact amount to pay that the card showed (a consent check).
    const body = !target ? null : (target.paySen !== undefined
      ? {sender_id: target.senderId, amount_sen: target.amountSen, pay_sen: target.paySen}
      : {sender_id: target.senderId, amount_sen: target.amountSen});
    const result = await apiCall(`/api/meals/${encodeURIComponent(meal)}/checkout-demo`, target ? 'POST' : 'GET', body);
    if (state.mealId !== meal || state.checkoutDemoEpoch !== epoch || state.checkoutDemoSeq !== seq) return;
    const next = result.checkout_demo;
    const prior = state.checkoutDemo?.intent;
    if (prior && next.intent && prior.attempt === next.intent.attempt && prior.revision != null
        && next.intent.revision != null && next.intent.revision < prior.revision) return;
    state.checkoutDemo = next;
    if (!checkoutDemoNeedsPolling(next)) clearCheckoutDemoTimers();
    else if (schedule || target) scheduleCheckoutDemoReads();
  } catch (err) {
    if (state.mealId !== meal || state.checkoutDemoEpoch !== epoch) return;
    if (err.status === 401 || err.status === 403) {
      resetCheckoutDemoView();
      showAlert('Demo checkout access expired or was revoked. Reload your meal session.', 'error');
    } else if (['checkout_demo_stale', 'checkout_demo_active', 'checkout_demo_already_confirmed',
                'checkout_demo_amount_changed', 'checkout_demo_no_free_amount'].includes(err.code)) {
      showAlert({
        checkout_demo_stale: 'Balances changed. Review the current suggestion before requesting a demo checkout.',
        checkout_demo_active: state.checkoutDemo?.multi === true
          ? "This diner's checkout is still open."
          : 'Another experimental checkout demo is still open for this meal.',
        checkout_demo_already_confirmed: 'This suggestion already has an organizer-confirmed demo checkout.',
        checkout_demo_amount_changed: 'The amount to pay changed. No checkout was created. Review the new amount on the card.',
        checkout_demo_no_free_amount: 'No distinct amount is free for this diner right now. No checkout was created.',
      }[err.code], 'conflict');
      refreshAfter = true;
    } else {
      // A failed request may still have reached the server: never assume it did not.
      state.checkoutDemo = {...(state.checkoutDemo || {intent: null}), eligible: [],
        lastCheck: target ? 'REQUEST_UNKNOWN' : 'UNAVAILABLE'};
      if (target) scheduleCheckoutDemoReads();
    }
  } finally {
    if (state.mealId === meal && state.checkoutDemoEpoch === epoch) {
      state.checkoutDemoBusy = false;
      updateMealUI();
      // A read that settles while the observed schedule runs sets the next one (or stops it).
      if (state.checkoutDemoTail) scheduleCheckoutDemoTailRead();
      const reread = state.checkoutDemoRereadPending;
      // While hidden a queued re-read is kept for the visibilitychange handler.
      if ((refreshAfter || reread) && document.visibilityState !== 'hidden') {
        state.checkoutDemoRereadPending = null;
        requestCheckoutDemo(null, refreshAfter || reread.schedule);
      }
    }
  }
}

// --- Payback mode: counting TNG payments per amount (docs/checkout-demo.md) ---
// Equal payments can't be told apart, so this is a count, never "Bob paid". Only the organizer's button counts money.
const PAYMENT_WATCH_POLL_MS = 15000;
// Behind "How this works", next to the sentence that says what is counted and why.
const PAYBACK_NOTICE = "TNG shows the organizer your name and amount. SettleTable and the bridge keep only the amount, the time and technical IDs, never your name. The organizer checks TNG before marking you paid.";
const COUNT_LIMITS = 'Someone else may have paid the same amount, and TNG may repeat a notification. If the phone or this computer was offline for hours, the count may be too low. Press Retry in the phone app.';
const PAYBACK_READ_OUT = 'My phone will count TNG payments of the amounts you owe me, for 24 hours. SettleTable keeps the amount and the time, not your name. I still check TNG before I mark you paid.';

function resetPaymentWatch() {
  clearTimeout(state.paymentWatchTimer);
  state.paymentWatchTimer = null;
  state.paymentWatch = null;
  state.paymentWatchBusy = false;
  state.paymentWatchAgain = false;
  state.paymentWatchEpoch++;
}

function schedulePaymentWatch(delay = PAYMENT_WATCH_POLL_MS, always = false) {
  clearTimeout(state.paymentWatchTimer);
  const open = (state.paymentWatch?.watches || []).some(w => ['ASKED', 'WATCHING'].includes(w.state));
  state.paymentWatchTimer = (open || always) && document.visibilityState !== 'hidden' ? setTimeout(() => loadPaymentWatch(), delay) : null;
}

/** Before a redraw: money or time moved on, so the shown count may no longer offer a confirm button. */
function outdatePaymentWatch() {
  if (state.paymentWatch) state.paymentWatch = { ...state.paymentWatch, watches: state.paymentWatch.watches.map(w => ({ ...w, fresh: false })) };
}

/** Reads the counts, or with `start` asks the bridge to watch every amount owed now. */
async function loadPaymentWatch(start = false) {
  const snap = state.snapshot;
  if (!snap?.payback_enabled || !snap.finalized || !snap.is_organizer || document.visibilityState === 'hidden') return;
  if (state.paymentWatchBusy) {
    state.paymentWatchAgain = true; // the read in flight may be from before this change
    return;
  }
  const epoch = state.paymentWatchEpoch;
  const shown = JSON.stringify(state.paymentWatch, (key, value) => (key === 'checked_at' ? undefined : value));
  let delay;
  let failed = false;
  state.paymentWatchBusy = start ? 'start' : 'read';
  if (start) updateMealUI();
  try {
    const { payment_watch: next } = await apiCall(`/api/meals/${encodeURIComponent(state.mealId)}/payment-watch`, start ? 'POST' : 'GET', start ? {} : null, {}, 30000);
    if (state.paymentWatchEpoch !== epoch) return;
    if (next.last_check === 'BUSY') delay = (next.retry_after || 2) * 1000;
    state.paymentWatch = next;
    if (state.paymentWatchAgain) outdatePaymentWatch(); // something changed while this was on its way
    if (start && next.last_check === 'BUSY') showAlert('Another check was running. Press Start again.', 'conflict');
  } catch (err) {
    if (state.paymentWatchEpoch !== epoch) return;
    if (err.status === 401 || err.status === 403) {
      resetPaymentWatch(); // no more reads, and no old counts, without access
      state.paymentWatch = { available: true, startable: [], watches: [], last_check: 'DENIED' };
      updateMealUI();
      return;
    }
    if (start && err.code === 'payment_watch_not_available') {
      showAlert('Nothing was started: these amounts are already watched, or the balances changed.', 'conflict');
      state.paymentWatchAgain = true;
    } else if (start) {
      showAlert('No answer. Watching may have started: the list shows it once the connection is back.', 'conflict');
    }
    state.paymentWatch = { ...(state.paymentWatch || { available: true, startable: [], watches: [] }), last_check: 'UNAVAILABLE' };
    outdatePaymentWatch();
    failed = true; // read again also without a known watch: the lost answer may have started one
    if (start) delay = 5000;
  } finally {
    if (state.paymentWatchEpoch === epoch) {
      state.paymentWatchBusy = false;
      const now = JSON.stringify(state.paymentWatch, (key, value) => (key === 'checked_at' ? undefined : value));
      if (start || now !== shown) updateMealUI();
      const again = state.paymentWatchAgain;
      state.paymentWatchAgain = false;
      if (again) loadPaymentWatch();
      else schedulePaymentWatch(delay, failed || delay !== undefined);
    }
  }
}

function watchTime(value) {
  const at = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
  // An end is a day ahead, so it needs its weekday; a check is minutes old.
  return at.toLocaleString([], { ...(typeof value === 'number' ? {} : { weekday: 'short' }), hour: '2-digit', minute: '2-digit' });
}

function namesList(names) {
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

/** "How this works": stays open when the page is redrawn. */
function renderWatchHelp(id, text) {
  return `<details class="payment-watch-help" id="${id}" ${state.watchHelpOpen === id ? 'open' : ''}><summary id="${id}-summary">How this works</summary><p>${escapeHtml(text)}</p></details>`;
}

/** The sentences for one amount. Pure, so the wording has one place. The end is said here unless all rows share it. */
function paymentWatchLines(w, nameOf, reporters, showEnd = true) {
  const rm = formatSen(w.amount_sen);
  const lines = [];
  const expected = w.owing.length + w.confirmed;
  if (w.state === 'ASKED') return [`The bridge has not answered yet, so ${rm} may not be watched. Press Start to ask again.`];
  if (w.state === 'REFUSED') {
    if (w.reason === 'NOT_STARTED') return [`The request did not reach the bridge, so ${rm} is not watched. Press Start to ask again.`];
    return [w.reason === 'SAME_AMOUNT_HELD'
      ? `${rm} is already watched for another meal, for up to 24 hours. It is not counted here. Check TNG for this amount.`
      : `The bridge can't take more amounts, so ${rm} is not watched. Check TNG for this amount.`];
  }
  if (!w.seen) lines.push(`No payment of ${rm} seen${w.state === 'WATCHING' ? ' yet' : ''}${w.owing.length ? ` (${expected} expected)` : ''}.`);
  else if (w.seen > expected) lines.push(`${w.seen} payments of ${rm} seen, but only ${expected} expected. One may be from someone else, or counted twice.`);
  else lines.push(`${w.seen} of ${expected} payments of ${rm} seen.`);
  if (w.seen && w.confirmed) {
    lines.push(`${w.confirmed} of this amount already confirmed.${w.owing.length && !w.to_check ? ' If that was cash or an earlier payment, check TNG again.' : ''}`);
  }
  if (w.to_check && w.owing.length) {
    // A name only when nobody else can have been counted here.
    lines.push(w.owing.length === 1 && !w.confirmed && !w.elsewhere
      ? `Only ${nameOf(w.owing[0])} owes this amount. Unverified: check the name in TNG.`
      : 'Unverified: check the names in TNG.');
  }
  if (w.unclear) lines.push(`${w.unclear} more notification${w.unclear > 1 ? 's' : ''} changed after arriving, so the count may be too low.`);
  if (w.owing.length && reporters.length) lines.push(`${namesList(reporters.map(nameOf))} ${reporters.length > 1 ? 'say' : 'says'} they paid.`);
  if (w.elsewhere) lines.push('Another meal has the same amount. A payment seen here may belong to that one.');
  if (w.state === 'WATCHING' && showEnd) lines.push(`Watching until ${watchTime(w.ends_at)}.`);
  if (w.state === 'ENDED') lines.push('Watching ended. Check TNG for later payments. Starting again counts from zero.');
  if (w.state === 'STOPPED') lines.push('Counting stopped, because the bridge no longer has this count. Check TNG. Starting again counts from zero.');
  return lines;
}

function renderPaymentWatch(snap) {
  if (!snap.payback_enabled || !snap.is_organizer || !snap.finalized) return '';
  const result = state.paymentWatch;
  const owed = (snap.settlement?.suggested_transfers || []).filter(t => t.receiver_id === state.currentUserId);
  if (!result ? !owed.length : !owed.length && !result.watches.length) return '';
  const people = snap.settlement?.outstanding_net_balances || [];
  const nameOf = id => people.find(b => b.participant_id === id)?.name || id;
  const waiting = id => samePayments(snap, { sender_id: id, receiver_id: state.currentUserId }).waiting;
  const starting = state.paymentWatchBusy === 'start';
  let body = '<p class="payment-watch-note">Checking…</p>';
  if (result) {
    const ends = result.watches.filter(w => w.state === 'WATCHING').map(w => watchTime(w.ends_at));
    const oneEnd = new Set(ends).size === 1;
    const rows = result.watches.map(w => {
      const reportOf = id => waiting(id).find(p => p.amount_sen === w.amount_sen);
      const reporters = w.owing.filter(reportOf);
      // One tap records money, so only with a count just read, a payment left to check and nothing that blurs it.
      const direct = w.state === 'WATCHING' && w.fresh && w.to_check > 0 && !w.elsewhere;
      // Who says they paid comes first, and their button answers that report. A report of another amount has its own above.
      const people = direct ? [...reporters, ...w.owing.filter(id => !waiting(id).length)] : [];
      return `
        <li class="payment-watch-row" data-watch-amount="${w.amount_sen}">
          ${paymentWatchLines(w, nameOf, direct ? [] : reporters, !oneEnd).map((line, i) => `<p class="${i ? 'payment-watch-note' : 'payment-watch-count'}">${escapeHtml(line)}</p>`).join('')}
          ${people.length ? `<div class="checkout-demo-actions">${people.map(id => `
            <button type="button" class="btn ${reportOf(id) ? 'btn-answer-yes' : 'btn-secondary'} btn-sm checkout-demo-btn watch-confirm-btn" id="watch-confirm-${escapeHtml(id)}"
                    data-sender="${escapeHtml(id)}" data-amount-sen="${w.amount_sen}" ${reportOf(id) ? `data-report="${escapeHtml(reportOf(id).report_id)}"` : ''}>Confirm Received from ${escapeHtml(nameOf(id))}${reportOf(id) ? ' (says they paid)' : ''}</button>`).join('')}</div>` : ''}
        </li>`;
    }).join('');
    const checked = result.watches.map(w => w.checked_at).filter(Boolean);
    const start = result.startable;
    body = `
      ${result.last_check === 'DENIED' ? '<p class="payment-watch-note">You no longer have access to the counts. Reload the page.</p>' : ''}
      ${rows ? `<ul class="checkout-demo-options">${rows}</ul>` : ''}
      ${result.last_check === 'UNAVAILABLE' ? `<p class="checkout-demo-stale" role="status">The count can't be updated now.${checked.length ? ` Last checked ${watchTime(Math.min(...checked))}.` : ''}</p>` : ''}
      ${ends.length || result.watches.some(w => w.seen) ? `<p class="payment-watch-note">${oneEnd ? `Watching until ${ends[0]}. ` : ''}A count is not proof.</p>${renderWatchHelp('watch-help', COUNT_LIMITS)}` : ''}
      ${!result.available && owed.length ? '<p class="payment-watch-note">Counting can start once the restaurant bill is fully paid and you are the only person owed money.</p>' : ''}
      ${start.length ? `
        <p class="payment-watch-note">Everyone pays their full share. Start before they pay: earlier payments are not counted. First read this out:</p>
        <blockquote class="payment-watch-read-out">${escapeHtml(PAYBACK_READ_OUT)}</blockquote>` : ''}
      <div class="checkout-demo-actions">
        ${start.length ? `<button type="button" class="btn btn-primary checkout-demo-btn" id="payment-watch-start-btn" ${starting ? 'disabled' : ''}>${starting ? 'Starting…' : `Start watching TNG for ${escapeHtml(namesList(start.map(formatSen)))}`}</button>` : ''}
        ${result.watches.length ? '<button type="button" class="btn btn-secondary checkout-demo-btn" id="payment-watch-refresh-btn">Check now</button>' : ''}
      </div>`;
  }
  return `
    <section class="payment-watch" id="payment-watch" aria-labelledby="payment-watch-title">
      <h3 class="payment-watch-title" id="payment-watch-title">TNG payments your phone has seen</h3>
      ${body}
    </section>`;
}

/** For someone about to pay: that the receiver's phone counts this amount, and until when. Never what it saw. */
function renderWatchedNotice(snap, transfer, toPay) {
  const watched = (snap.watched_amounts || []).find(w => w.receiver_id === transfer.receiver_id && w.amount_sen === transfer.amount_sen);
  if (!watched) return '';
  const amount = formatSen(transfer.amount_sen);
  return `<div class="payment-watch-notice"><p>${toPay ? `Pay the full ${amount}. ` : ''}The organizer's phone counts TNG payments of ${toPay ? 'this amount' : amount} until ${watchTime(watched.ends_at)}, to help find yours.</p>
    ${renderWatchHelp('watched-help', PAYBACK_NOTICE)}</div>`;
}

function bindPaymentWatch(snap) {
  document.querySelectorAll('.payment-watch-help').forEach(el => el.addEventListener('toggle', () => {
    if (el.open) state.watchHelpOpen = el.id;
    else if (state.watchHelpOpen === el.id) state.watchHelpOpen = null;
  }));
  document.getElementById('payment-watch-start-btn')?.addEventListener('click', () => {
    if (state.paymentWatchBusy === 'read') showAlert('A check is running. Try again in a moment.', 'conflict');
    else loadPaymentWatch(true);
  });
  document.getElementById('payment-watch-refresh-btn')?.addEventListener('click', () => loadPaymentWatch());
  document.querySelectorAll('.watch-confirm-btn').forEach(btn => btn.addEventListener('click', async () => {
    const senderId = btn.dataset.sender;
    const receiverId = state.currentUserId;
    const amountSen = Number(btn.dataset.amountSen);
    const name = snap.settlement.outstanding_net_balances.find(b => b.participant_id === senderId)?.name || senderId;
    const keys = { sender_id: senderId, receiver_id: receiverId };
    const reportId = btn.dataset.report;
    const question = `Did ${name} pay you ${formatSen(amountSen)}?\n\nOpen TNG and find this payment first. The count does not say who paid.\n\nPress OK only if TNG shows ${name}'s name on it.`;
    // With nothing counted yet, the question about a report is this one, so it is not asked twice.
    const separate = reportId ? askBeforeConfirming(snap, keys, amountSen, `${name} to you`, 'Not Received', question)
      : askBeforeRecording(snap, keys, amountSen, `${name} to you`);
    if (separate === null) return;
    if ((!reportId || separate) && !confirm(question)) return;
    btn.disabled = true;
    try {
      await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
        command_id: `xfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, expected_revision: snap.revision, separate_payment: separate,
        ...(reportId ? { kind: 'ConfirmTransfer', report_id: reportId }
          : { kind: 'RecordTransfer', sender_id: senderId, receiver_id: receiverId, amount_sen: amountSen, note: null }),
      });
      showAlert(`${reportId ? 'Confirmed' : 'Recorded'} ${formatSen(amountSen)} from ${name} ✓`, 'success');
    } catch (err) {
      showAlert(`Not recorded: ${err.message || 'try again'}`, 'error');
      btn.disabled = false;
    }
    await fetchSnapshot(true);
  }));
}

function renderCheckoutDemoCard(snap) {
  if (!snap.checkout_demo_enabled || !snap.is_organizer || !snap.finalized) return '';
  if (checkoutDemoIsMulti(snap)) return renderCheckoutDemoMultiCards(snap);
  const demo = state.checkoutDemo;
  const busy = state.checkoutDemoBusy;
  const observed = checkoutDemoIsObserved(snap);
  const labels = observed ? CHECKOUT_DEMO_OBSERVED_LABELS : CHECKOUT_DEMO_LABELS;
  const names = new Map((snap.participants || []).map(p => [p.id, p.name]));
  const who = id => escapeHtml(names.get(id) || id);
  const intent = demo?.intent;
  const status = text => `<p class="checkout-demo-status" id="checkout-demo-status" role="status">${escapeHtml(text)}</p>`;
  let statusHtml = status('Demo checkout status not loaded');
  if (busy) {
    statusHtml = status('Checking demo checkout…');
  } else if (intent) {
    const lastKnown = intent.state === 'UNAVAILABLE' && !intent.referenceLost && intent.lastKnownState !== 'UNAVAILABLE'
      ? `<p class="checkout-demo-note">Last known: ${escapeHtml(checkoutDemoLabel({...intent, state: intent.lastKnownState}, observed))}</p>` : '';
    statusHtml = `
      <div class="checkout-demo-intent" data-checkout-demo-state="${escapeHtml(intent.state)}">
        <p class="checkout-demo-target">${who(intent.senderId)} → ${who(intent.receiverId)} ${formatSen(intent.amountSen)} <span class="checkout-demo-attempt">(demo request ${Number(intent.attempt)})</span></p>
        ${status(checkoutDemoLabel(intent, observed))}
        ${intent.stale ? '<p class="checkout-demo-stale" id="checkout-demo-stale">Stale — balances changed. No further request is sent for this demo checkout.</p>' : ''}
        ${lastKnown}
        <p class="checkout-demo-note">Demo reference ${escapeHtml(intent.reference)}${intent.observedAt ? ` · last checked ${escapeHtml(new Date(intent.observedAt * 1000).toLocaleTimeString())}` : ''}</p>
      </div>`;
  } else if (demo && demo.lastCheck === 'REQUEST_UNKNOWN') {
    statusHtml = status(labels.REQUEST_UNKNOWN);
  } else if (demo && demo.lastCheck === 'UNAVAILABLE') {
    statusHtml = status(labels.UNAVAILABLE);
  } else if (demo) {
    statusHtml = status('No demo checkout requested yet');
  }
  const busyNote = demo?.lastCheck === 'BUSY'
    ? '<p class="checkout-demo-note">Another demo checkout check is in progress. Try again in a moment.</p>' : '';
  const options = (demo?.eligible || []).map(e => `
      <li class="checkout-demo-option">
        <span>${who(e.senderId)} → ${who(e.receiverId)} ${formatSen(e.amountSen)}</span>
        <button type="button" class="btn btn-secondary checkout-demo-btn" data-checkout-demo-action="request"
                data-sender-id="${escapeHtml(e.senderId)}" data-amount-sen="${Number(e.amountSen)}" ${busy ? 'disabled' : ''}>
          ${observed
            ? (e.action === 'RETRY' ? 'Request the same checkout again' : 'Request observed-notification checkout')
            : (e.action === 'RETRY' ? 'Request the same demo checkout again' : 'Request experimental checkout (synthetic demo)')}
        </button>
      </li>`).join('');
  if (observed) {
    return `
    <div class="card checkout-demo-card" id="checkout-demo-card" data-checkout-demo-mode="observed">
      <h3 class="card-title">🧪 Experimental checkout demo (observed notification)</h3>
      <p class="checkout-demo-notice">Display only. The experimental checkout bridge observes the organizer's own wallet notification; it does not verify or settle payments. This card never records a contribution or transfer, and SettleTable balances stay unchanged. SettleTable does not execute or independently verify bank, card, or e-wallet transactions.</p>
      <p class="checkout-demo-payer" id="checkout-demo-payer-line">${escapeHtml(CHECKOUT_DEMO_OBSERVED_PAYER_LINE)}</p>
      ${statusHtml}
      ${busyNote}
      ${options ? `<ul class="checkout-demo-options">${options}</ul>` : ''}
      <div class="checkout-demo-actions">
        <button type="button" class="btn btn-secondary checkout-demo-btn" data-checkout-demo-action="refresh" id="checkout-demo-refresh-btn" ${busy ? 'disabled' : ''}>Refresh demo status</button>
      </div>
    </div>`;
  }
  return `
    <div class="card checkout-demo-card" id="checkout-demo-card">
      <h3 class="card-title">🧪 Experimental checkout demo (synthetic)</h3>
      <p class="checkout-demo-notice">Synthetic and nonpayable: no money moves and balances stay unchanged. You give the payer code and review the demo in the separate checkout bridge. This card only shows the outcome and never records a transfer.</p>
      ${statusHtml}
      ${busyNote}
      ${options ? `<ul class="checkout-demo-options">${options}</ul>` : ''}
      <div class="checkout-demo-actions">
        <button type="button" class="btn btn-secondary checkout-demo-btn" data-checkout-demo-action="refresh" id="checkout-demo-refresh-btn" ${busy ? 'disabled' : ''}>Refresh demo status</button>
      </div>
    </div>`;
}

// Multi-diner observed mode: a short shared card (boundary notice, refresh) and then one card
// per diner who owes the organizer or has a checkout. Status reads cover every open checkout.
function renderCheckoutDemoMultiCards(snap) {
  const demo = state.checkoutDemo;
  const busy = state.checkoutDemoBusy;
  const names = new Map((snap.participants || []).map(p => [p.id, p.name]));
  const who = id => escapeHtml(names.get(id) || id);
  const intents = new Map((demo?.intents || []).map(i => [i.senderId, i]));
  const offers = new Map((demo?.eligible || []).map(e => [e.senderId, e]));
  const waiting = new Map((demo?.noFreeAmount || []).map(e => [e.senderId, e]));
  const order = (snap.participants || []).map(p => p.id);
  const senders = [...new Set([...intents.keys(), ...offers.keys(), ...waiting.keys()])]
    .sort((x, y) => (order.indexOf(x) + 1 || 1e9) - (order.indexOf(y) + 1 || 1e9));
  const status = text => `<p class="checkout-demo-status" role="status">${escapeHtml(text)}</p>`;
  let overall = '';
  if (busy) overall = status('Checking checkouts…');
  else if (!demo) overall = status('Checkout status not loaded');
  else if (demo.lastCheck === 'REQUEST_UNKNOWN') overall = status(CHECKOUT_DEMO_MULTI_LABELS.REQUEST_UNKNOWN);
  else if (demo.lastCheck === 'UNAVAILABLE') overall = status(CHECKOUT_DEMO_MULTI_LABELS.UNAVAILABLE);
  else if (!senders.length) overall = status('No diner owes the organizer.');
  const busyNote = demo?.lastCheck === 'BUSY'
    ? '<p class="checkout-demo-note">Another checkout check is in progress. Try again in a moment.</p>' : '';
  // "Pay exactly" only while a created, current checkout waits for its notification inside its
  // payment window (device clock). An offer is not fixed until the checkout is created, and a
  // finished, stale or already-observed checkout must never read as a request to pay.
  const amounts = (share, offset, pay, kind) => `
        <p class="checkout-demo-amounts" data-checkout-demo-amounts>Share ${formatSen(share)} − ${Number(offset)} sen offset = ${
          kind === 'open' ? `pay exactly <strong>${formatSen(pay)}</strong>`
          : kind === 'offer' ? `<strong>${formatSen(pay)}</strong> if requested now (fixed when the checkout is created)`
          : `checkout amount <strong>${formatSen(pay)}</strong>`}</p>`;
  const openForPayment = intent => intent.state === 'AWAITING_EVIDENCE' && Boolean(intent.checkoutId) && !intent.stale
    && !intent.terminal && !intent.latched && Date.now() < checkoutDemoInstant(intent.expiresAt);
  const dinerCards = senders.map(sender => {
    const intent = intents.get(sender);
    const offer = offers.get(sender);
    const wait = waiting.get(sender);
    let body = '';
    if (intent) {
      const lastKnown = intent.state === 'UNAVAILABLE' && !intent.referenceLost && intent.lastKnownState !== 'UNAVAILABLE'
        ? `<p class="checkout-demo-note">Last known: ${escapeHtml(checkoutDemoMultiLabel({...intent, state: intent.lastKnownState}))}</p>` : '';
      // The read-out hint only while a created checkout waits for its notification.
      const open = openForPayment(intent);
      const hint = open
        ? `<p class="checkout-demo-hint" data-checkout-demo-hint><span class="checkout-demo-hint-label">Read out:</span> “${escapeHtml(checkoutDemoSpokenHint(intent.paySen))}”</p>` : '';
      body = `
        ${amounts(intent.amountSen, intent.offsetSen, intent.paySen, open ? 'open' : 'closed')}
        <div class="checkout-demo-intent" data-checkout-demo-state="${escapeHtml(intent.state)}">
          ${status(checkoutDemoMultiLabel(intent))}
          ${intent.stale ? '<p class="checkout-demo-stale">Stale — balances changed. No further request is sent for this checkout.</p>' : ''}
          ${lastKnown}
          ${hint}
          <p class="checkout-demo-note">Reference ${escapeHtml(intent.reference)}${intent.observedAt ? ` · last checked ${escapeHtml(new Date(intent.observedAt * 1000).toLocaleTimeString())}` : ''}</p>
        </div>`;
    } else if (offer) {
      body = `
        ${amounts(offer.amountSen, offer.offsetSen, offer.paySen, 'offer')}
        ${status('No checkout requested yet')}`;
    } else if (wait) {
      body = `
        <p class="checkout-demo-amounts" data-checkout-demo-amounts>Share ${formatSen(wait.amountSen)}</p>
        <div class="checkout-demo-intent" data-checkout-demo-state="NO_FREE_AMOUNT">${status(CHECKOUT_DEMO_MULTI_NO_FREE)}</div>`;
    }
    const button = offer ? `
        <div class="checkout-demo-actions">
          <button type="button" class="btn btn-secondary checkout-demo-btn" data-checkout-demo-action="request"
                  data-sender-id="${escapeHtml(offer.senderId)}" data-amount-sen="${Number(offer.amountSen)}"
                  data-pay-sen="${Number(offer.paySen)}" ${busy ? 'disabled' : ''}>
            ${offer.action === 'RETRY' ? 'Request the same checkout again' : `Request observed checkout for ${formatSen(offer.paySen)}`}
          </button>
        </div>` : '';
    return `
    <div class="card checkout-demo-card checkout-demo-diner-card" data-checkout-demo-mode="multi" data-checkout-demo-sender="${escapeHtml(sender)}">
      <h3 class="card-title">${who(sender)} → ${who((intent || offer || wait).receiverId)}</h3>
      ${body}
      <p class="checkout-demo-notice" data-checkout-demo-multi-notice>${escapeHtml(CHECKOUT_DEMO_MULTI_NOTICE)}</p>
      <p class="checkout-demo-payer" data-checkout-demo-amount-line>${escapeHtml(CHECKOUT_DEMO_MULTI_AMOUNT_LINE)}</p>
      ${button}
    </div>`;
  }).join('');
  return `
    <div class="card checkout-demo-card" id="checkout-demo-card" data-checkout-demo-mode="multi">
      <h3 class="card-title">🧪 Experimental checkout demo (observed notifications, per diner)</h3>
      <p class="checkout-demo-notice">Display only. Each diner below has at most one checkout, at their share less a small offset so that every open amount differs. The experimental checkout bridge observes the organizer's own TNG notifications; it does not verify or settle payments. This card never records a contribution or transfer, and SettleTable balances stay unchanged. SettleTable does not execute or independently verify bank, card, or e-wallet transactions.</p>
      ${overall}
      ${busyNote}
      <div class="checkout-demo-actions">
        <button type="button" class="btn btn-secondary checkout-demo-btn" data-checkout-demo-action="refresh" id="checkout-demo-refresh-btn" ${busy ? 'disabled' : ''}>Refresh demo status</button>
      </div>
    </div>${dinerCards}`;
}

// Half-filled payment forms, kept through a redraw: any change in the meal redraws the whole page.
const MONEY_FORMS = {
  transfer: ['transfer-sender-select', 'transfer-receiver-select', 'transfer-amount-input', 'transfer-note-input'],
  restaurant: ['payer-participant-select', 'payer-method-select', 'payer-amount-input'],
  counter: ['diner-payer-method-select', 'diner-payer-amount-input'],
};
const COUNTER_PANEL_ID = 'diner-contrib-panel';

function moneyFields(name) {
  const fields = MONEY_FORMS[name].map(id => document.getElementById(id));
  return fields.every(Boolean) ? fields : null;
}

function readMoneyDrafts() {
  const drafts = [];
  for (const name of Object.keys(MONEY_FORMS)) {
    const fields = moneyFields(name);
    if (!fields) continue;
    const panel = name === 'counter' ? document.getElementById(COUNTER_PANEL_ID) : null;
    // The diner's form is folded: open is worth keeping, closed (also with Cancel) is given up.
    const keep = panel ? panel.style.display !== 'none'
      : fields.some(el => (el.tagName === 'SELECT' ? el.selectedIndex > 0 : el.value));
    if (keep) drafts.push({ name, values: fields.map(el => el.value), key: panel?.dataset.draftKey });
  }
  return drafts;
}

function restoreMoneyDrafts(drafts) {
  for (const { name, values, key } of drafts) {
    const fields = moneyFields(name);
    if (!fields) continue;
    // Money typed for one person is never moved to another.
    if (fields.some((el, i) => el.tagName === 'SELECT' && ![...el.options].some(o => o.value === values[i]))) continue;
    if (name === 'counter') {
      const panel = document.getElementById(COUNTER_PANEL_ID);
      if (panel.dataset.draftKey !== key) continue;
      panel.style.display = 'block';
    }
    fields.forEach((el, i) => { el.value = values[i]; });
  }
}

/** After a payment is saved, so that the next redraw starts with an empty form. */
function clearMoneyDraft(name) {
  for (const el of moneyFields(name) || []) {
    if (el.tagName === 'SELECT') el.selectedIndex = 0;
    else el.value = '';
  }
  if (name === 'counter') document.getElementById(COUNTER_PANEL_ID)?.style.setProperty('display', 'none');
}

function validateNotionSharingUrl(rawUrl) {
  if (!rawUrl || typeof rawUrl !== 'string') {
    return { valid: false, error: 'Please enter a valid URL.' };
  }
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return { valid: false, error: 'Please enter a valid URL.' };
  }

  // 1. Explicitly check for Organizer Recovery / Claim URL
  if (trimmed.includes('claim-organizer') || trimmed.includes('/claim-organizer/')) {
    return {
      valid: false,
      isSensitive: true,
      kind: 'organizer_claim',
      error: '⚠️ Sensitive Credential Detected: You entered an Organizer Recovery Link. This grants administrative control over this meal and must NEVER be shared with diners! If this link was exposed, click "Create Recovery Link" in Sharing & Access to immediately revoke it.',
    };
  }

  // 2. Check for Diner Invitation URL
  if (trimmed.includes('/invite/') || trimmed.includes('#/invite/')) {
    return {
      valid: false,
      isSensitive: true,
      kind: 'diner_invite',
      error: '⚠️ Diner Invitation Detected: You entered a personal Diner Invitation Link. These links are for individual diners to join, not for Notion report sharing. Use the Sharing & Access section below.',
    };
  }

  // 3. Check for General Table Join URL
  if (trimmed.includes('/join/')) {
    return {
      valid: false,
      isSensitive: true,
      kind: 'table_join',
      error: '⚠️ Table Join Link Detected: You entered a Table Join Link, not a Notion report URL.',
    };
  }

  // 4. Check for internal SettleTable URLs
  try {
    const locOrigin = window.location.origin.toLowerCase();
    const candidate = new URL(trimmed, window.location.origin);
    if (candidate.origin.toLowerCase() === locOrigin && !trimmed.startsWith('https://notion.')) {
      return {
        valid: false,
        error: '⚠️ SettleTable URL Detected: Please enter a Notion report URL (https://...notion.site/..., https://...notion.so/..., or https://...notion.com/...), not a SettleTable application link.',
      };
    }
  } catch {
    // If invalid relative URL
  }

  // 5. Must parse as complete HTTPS URL
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return {
      valid: false,
      error: '⚠️ Invalid URL Format: Please provide a complete HTTPS URL starting with https://',
    };
  }

  if (parsed.protocol !== 'https:') {
    return {
      valid: false,
      error: '⚠️ Insecure Protocol: Notion links must use HTTPS (https://).',
    };
  }

  if (parsed.username || parsed.password) {
    return {
      valid: false,
      error: '⚠️ Invalid URL: URLs containing embedded user credentials are not permitted.',
    };
  }

  const host = (parsed.hostname || '').toLowerCase();
  const isNotionHost = host === 'notion.site' || host.endsWith('.notion.site') ||
                       host === 'notion.so' || host.endsWith('.notion.so') ||
                       host === 'notion.com' || host.endsWith('.notion.com');
  if (!isNotionHost) {
    return {
      valid: false,
      error: `⚠️ Unrecognized Domain: "${host}" is not a Notion domain. Please provide a link from notion.site, notion.so, or notion.com.`,
    };
  }

  if (trimmed.length > 512) {
    return {
      valid: false,
      error: '⚠️ URL Too Long: Notion links must not exceed 512 characters.',
    };
  }

  return { valid: true, url: trimmed };
}

function formatNotionSuccessHtml(exp) {
  if (!exp) return '';
  const pageId = exp.page_id || '';
  const pageUrl = exp.page_url || '#';
  const publicUrl = exp.public_url || '';
  const exportTimeStr = exp.exported_at ? new Date(exp.exported_at * 1000).toLocaleString() : '';
  const hasPageUrl = Boolean(exp.page_url && exp.page_url !== '#');

  return `
    <div id="notion-export-result" style="display: block; margin-top: 0.75rem; padding: 0.85rem; border-radius: 8px; background-color: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.3); color: #6ee7b7;">
      <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; flex-wrap: wrap; gap: 6px;">
        <div style="font-weight: 700; font-size: 0.95rem;">✓ Export Successful — Meal Archived to Notion</div>
        ${exportTimeStr ? `<small style="color: var(--text-dim);">${escapeHtml(exportTimeStr)}</small>` : ''}
      </div>
      <div style="font-size: 0.82rem; color: var(--text-muted); margin-bottom: 8px;">
        Page ID: <code style="font-size: 0.8rem; color: #a7f3d0;">${escapeHtml(pageId)}</code>
      </div>
      <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 12px;">
        <a href="${escapeHtml(pageUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-success" style="font-weight: 700; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; padding: 6px 14px;" id="notion-page-link">
          Open Report in Notion ↗
        </a>
        ${hasPageUrl ? `
          <button type="button" class="btn btn-secondary btn-sm" id="test-notion-incognito-btn" data-url="${escapeHtml(pageUrl)}" title="Copy link to test anonymous view-only access in a private/incognito window">
            🔍 Test Link in Private Window
          </button>
        ` : ''}
      </div>

      <!-- Public Link Sharing with Diners -->
      <div style="margin-top: 1rem; padding: 0.85rem; border-radius: 6px; background-color: var(--surface-primary); border: 1px solid var(--border-subtle); text-align: left;">
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; flex-wrap: wrap; gap: 4px;">
          <div style="font-weight: 600; color: #818cf8; font-size: 0.85rem;">
            🔗 Diner Sharing: View-Only Web Link
          </div>
          <span class="badge" style="font-size: 0.72rem; ${publicUrl ? 'background: rgba(16, 185, 129, 0.2); color: #6ee7b7;' : 'background: rgba(148, 163, 184, 0.15); color: var(--text-dim);'}">
            ${publicUrl ? '✓ Shared with Diners' : '🔒 Private (Disabled)'}
          </span>
        </div>

        ${publicUrl ? `
          <!-- State A: Already Shared -->
          <p style="margin: 0 0 6px 0; color: var(--text-dim); font-size: 0.8rem;">
            Diners viewing this meal can open this view-only Notion report:
          </p>
          <div style="background: var(--bg-main); padding: 8px; border-radius: 4px; border: 1px solid var(--border-subtle); margin-bottom: 8px; word-break: break-all; font-family: monospace; font-size: 0.8rem; color: #a7f3d0;">
            ${escapeHtml(publicUrl)}
          </div>
          <div style="display: flex; gap: 6px; flex-wrap: wrap; align-items: center; margin-bottom: 8px;">
            <a href="${escapeHtml(publicUrl)}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-sm" style="color: #6ee7b7; font-weight: 600; text-decoration: none;">
              Open Shared Report ↗
            </a>
            <button type="button" class="btn btn-secondary btn-sm" id="test-shared-incognito-btn" data-url="${escapeHtml(publicUrl)}">
              🔍 Test in Private Window
            </button>
            <button type="button" class="btn btn-secondary btn-sm" id="clear-notion-public-url-btn" style="color: var(--text-rose);" title="Remove this report link from SettleTable (does not change Notion permissions)">
              Remove Shared Link
            </button>
          </div>
          <div style="font-size: 0.75rem; color: var(--text-dim); margin-top: 6px;">
            ℹ️ Saved in SettleTable. This does not change your Notion permissions. Verify view access in a private window.
          </div>

          <!-- Option to update link -->
          <details id="notion-custom-url-details" style="margin-top: 10px;">
            <summary style="font-size: 0.8rem; color: var(--text-muted); cursor: pointer;">Change shared link ▾</summary>
            <div style="margin-top: 8px; padding: 8px; border-radius: 6px; background: var(--bg-main); border: 1px solid var(--border-subtle);">
              <div style="display: flex; gap: 6px; flex-wrap: wrap;">
                <input type="url" id="notion-public-url-input" value="${escapeHtml(publicUrl)}" placeholder="https://...notion.site/..." class="form-input" style="flex: 1; min-width: 200px; font-size: 0.82rem; font-family: monospace;" />
                <button type="button" class="btn btn-secondary btn-sm" id="save-notion-public-url-btn">Update Link</button>
              </div>
              <div id="notion-url-validation-alert" style="display: none; margin-top: 6px; font-size: 0.78rem;"></div>
            </div>
          </details>
        ` : `
          <!-- State B: Not Shared Yet (Disabled by default) -->
          <p style="margin: 0 0 8px 0; color: var(--text-dim); font-size: 0.8rem; line-height: 1.4;">
            Report sharing is disabled by default. If your Notion parent page is published or allows public link viewing (inherited permissions), you can share the exported report URL directly with diners.
          </p>

          ${hasPageUrl ? `
            <div style="margin-bottom: 10px;">
              <button type="button" class="btn btn-primary btn-sm" id="share-candidate-notion-url-btn" data-url="${escapeHtml(pageUrl)}">
                📢 Share Exported Report with Diners
              </button>
            </div>

            <!-- Confirmation Prompt for Candidate Sharing -->
            <div id="notion-candidate-share-confirm" style="display: none; margin-bottom: 12px; padding: 10px; border-radius: 6px; background: rgba(99, 102, 241, 0.08); border: 1px solid rgba(99, 102, 241, 0.25);">
              <div style="font-weight: 700; font-size: 0.85rem; color: #818cf8; margin-bottom: 6px;">
                Share Exported Notion Report with Diners?
              </div>
              <div style="font-size: 0.8rem; color: var(--text-main); margin-bottom: 6px;">
                This will make the following report URL accessible to all diners viewing this meal:
                <div style="font-family: monospace; font-size: 0.78rem; word-break: break-all; margin: 4px 0; color: #a7f3d0; background: var(--bg-main); padding: 4px 8px; border-radius: 4px; border: 1px solid var(--border-subtle);">
                  ${escapeHtml(pageUrl)}
                </div>
              </div>
              <ul style="font-size: 0.75rem; color: var(--text-muted); margin: 0 0 10px 16px; padding: 0; line-height: 1.4;">
                <li><strong>Access Verification:</strong> SettleTable cannot verify whether your Notion page is accessible without login. Always test the link in a private/incognito window first.</li>
                <li><strong>Privacy Notice:</strong> If you published your parent page in Notion to enable inherited permissions, ensure no sensitive personal pages or unrelated subpages are located inside that parent page.</li>
                <li>Saving this link does not alter your Notion workspace permissions; it simply makes the URL visible to diners.</li>
              </ul>
              <div style="display: flex; gap: 6px; flex-wrap: wrap;">
                <button type="button" class="btn btn-success btn-sm" id="confirm-share-candidate-btn" data-url="${escapeHtml(pageUrl)}">
                  Confirm & Share with Diners
                </button>
                <button type="button" class="btn btn-secondary btn-sm" id="cancel-share-candidate-btn">
                  Cancel
                </button>
              </div>
            </div>
          ` : ''}

          <!-- Manual Published URL Fallback -->
          <details id="notion-custom-url-details" style="margin-top: 8px;">
            <summary style="font-size: 0.8rem; color: var(--text-muted); cursor: pointer;">Need to paste a separate published web link (e.g. notion.site)? ▾</summary>
            <div style="margin-top: 8px; padding: 8px; border-radius: 6px; background: var(--bg-main); border: 1px solid var(--border-subtle);">
              <p style="font-size: 0.78rem; color: var(--text-dim); margin: 0 0 6px 0;">
                If your Notion parent page is private, publish the page in Notion (Share &rarr; Publish &rarr; Publish to web) and paste the published link:
              </p>
              <div style="display: flex; gap: 6px; flex-wrap: wrap;">
                <input type="url" id="notion-public-url-input" placeholder="https://...notion.site/... or https://...notion.so/..." class="form-input" style="flex: 1; min-width: 200px; font-size: 0.82rem; font-family: monospace;" />
                <button type="button" class="btn btn-secondary btn-sm" id="save-notion-public-url-btn">Save Custom Link</button>
              </div>
              <div id="notion-url-validation-alert" style="display: none; margin-top: 6px; font-size: 0.78rem;"></div>
            </div>
          </details>
        `}
      </div>
    </div>
  `;
}

function renderFinalizedCalculation(snap) {
  const mealId = state.mealId || snap.meal_id;
  const calc = snap.calculation;
  if (!calc || !Array.isArray(calc.consumption)) {
    return `
      <div class="card">
        <div class="card-title" style="color: var(--accent-rose);">Calculation Data Missing</div>
        <p class="card-desc">Finalized calculation records could not be loaded.</p>
      </div>
    `;
  }

  const consumptionMap = finalShares(snap);

  let grandTotalSen = snap.receipt?.total_sen;
  if (grandTotalSen === null || grandTotalSen === undefined) {
    grandTotalSen = calc.consumption.reduce((sum, c) => sum + (c.sen ?? 0), 0);
  }

  const dinersRows = snap.participants?.map(p => {
    if (!consumptionMap.has(p.id)) {
      return `
        <tr>
          <td><strong>${escapeHtml(p.name)}</strong> ${p.organizer ? '(Organizer)' : ''}</td>
          <td class="amount" style="color: var(--accent-rose);">Amount Missing</td>
        </tr>
      `;
    }
    const totalSen = consumptionMap.get(p.id);
    return `
      <tr>
        <td><strong>${escapeHtml(p.name)}</strong> ${p.organizer ? '(Organizer)' : ''}</td>
        <td class="amount" style="color: #6ee7b7; font-weight: 700;">${formatSen(totalSen)}</td>
      </tr>
    `;
  }).join('');

  const parentVal = state.notionParentId || '';
  const tokenVal = state.notionToken || '';

  const isExported = Boolean(state.notionExport && (state.notionExport.status === 'completed' || state.notionExport.status === 'already_exported'));
  let exportResultHtml = '';
  if (isExported) {
    exportResultHtml = formatNotionSuccessHtml(state.notionExport);
  } else if (state.notionExport && state.notionExport.status === 'failed') {
    exportResultHtml = `
      <div id="notion-export-result" style="display: block; margin-top: 0.75rem; padding: 0.75rem; border-radius: 6px; background-color: rgba(239, 68, 68, 0.1); border: 1px solid rgba(239, 68, 68, 0.3); color: var(--accent-rose);">
        Export failed: ${escapeHtml(state.notionExport.export_digest || 'notion_error')}
      </div>
    `;
  } else {
    exportResultHtml = `<div id="notion-export-result" style="display: none; margin-top: 0.75rem; padding: 0.75rem; border-radius: 6px;"></div>`;
  }

  const exportControlsHtml = `
    <div id="notion-export-controls">
      <div style="display: flex; flex-direction: column; gap: 0.35rem; margin-bottom: 0.75rem;">
        <label style="font-size: 0.8rem; color: var(--text-muted);">Notion Page URL or ID:</label>
        <input type="text" id="notion-parent-id" value="${escapeHtml(parentVal)}" placeholder="Paste Notion page URL or ID (e.g. 3fb0ffe1-72a6-815e-b59d-ef81c6e8eb4d)" class="form-input" style="font-family: monospace; font-size: 0.85rem;" />
      </div>
      <div style="display: flex; flex-direction: column; gap: 0.35rem; margin-bottom: 0.75rem;">
        <label style="font-size: 0.8rem; color: var(--text-muted);">Integration Token (optional if set on server):</label>
        <input type="password" id="notion-token" value="${escapeHtml(tokenVal)}" placeholder="secret_..." class="form-input" style="font-family: monospace; font-size: 0.85rem;" />
      </div>
      <div style="display: flex; align-items: center; gap: 8px; margin-bottom: 0.75rem;">
        <input type="checkbox" id="notion-include-photo" ${snap.has_receipt_photo ? '' : 'disabled'} />
        <label for="notion-include-photo" style="font-size: 0.85rem; color: ${snap.has_receipt_photo ? 'var(--text-main)' : 'var(--text-dim)'}; cursor: ${snap.has_receipt_photo ? 'pointer' : 'not-allowed'}; margin: 0;">
          Include original receipt photo in Notion report
          ${!snap.has_receipt_photo ? '<small style="display:block; color:var(--text-dim);">(No receipt photo attached to this meal)</small>' : ''}
        </label>
      </div>
      <button id="notion-export-btn" class="btn btn-primary" style="width: 100%;">
        Export Finalized Report to Notion
      </button>
    </div>
  `;

  return `
    <div id="apportionment-section" class="card">
      <div id="apportionment-heading" class="card-title workflow-section-heading" style="color: var(--accent-emerald);" tabindex="-1">Final Apportionment Summary</div>
      <p class="card-desc">Final share per participant.</p>

      <div style="overflow-x: auto; -webkit-overflow-scrolling: touch;">
        <table class="breakdown-table">
          <thead>
            <tr>
              <th>Participant</th>
              <th style="text-align: right;">Total Share</th>
            </tr>
          </thead>
          <tbody>
            ${dinersRows}
            <tr class="breakdown-total-row">
              <td>Grand Total</td>
              <td class="amount">${formatSen(grandTotalSen)}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    ${(snap.has_receipt_photo && (snap.is_organizer || snap.receipt_photo_shared)) ? `
      <div class="card" id="finalized-receipt-photo-card" style="margin-top: 1.5rem; border-color: rgba(99, 102, 241, 0.4); background: rgba(99, 102, 241, 0.05);">
        <div class="card-title" style="display: flex; justify-content: space-between; align-items: center; color: #818cf8;">
          <span>📷 Original Receipt Photo</span>
          <button type="button" class="btn btn-secondary btn-sm" id="view-finalized-photo-btn">🔍 View & Zoom</button>
        </div>
        <div style="display: flex; align-items: center; gap: 14px; margin-top: 8px;">
          <div class="receipt-thumbnail-wrapper" id="finalized-receipt-thumb-btn" role="button" tabindex="0" title="Click to view and zoom receipt photo" aria-label="View receipt photo fullscreen">
            <img src="/api/meals/${mealId}/receipt/photo" alt="Thumbnail of original receipt" class="receipt-thumbnail-img" />
          </div>
          <div style="font-size: 0.85rem; color: var(--text-muted);">
            <div>${snap.is_organizer ? 'Receipt photo saved with this meal.' : 'Receipt photo shared by organizer for transparency.'}</div>
            <small style="color: var(--text-dim);">${snap.receipt_photo ? `${(snap.receipt_photo.byte_size / 1024).toFixed(0)} KB • ${snap.receipt_photo.width}×${snap.receipt_photo.height}px` : 'Archived receipt photo'}</small>
          </div>
        </div>
        ${snap.is_organizer ? `
          <div style="margin-top: 12px; padding-top: 10px; border-top: 1px solid rgba(99, 102, 241, 0.2);">
            <label style="display: flex; align-items: flex-start; gap: 8px; cursor: pointer; font-size: 0.85rem; margin: 0;">
              <input type="checkbox" id="share-receipt-photo-checkbox" ${snap.receipt_photo_shared ? 'checked' : ''} style="margin-top: 2px;" />
              <div>
                <strong style="color: var(--text-main);">Allow authenticated diners to view receipt photo</strong>
                <div style="font-size: 0.78rem; color: var(--text-dim); margin-top: 2px;">
                  ⚠️ Make sure receipt does not show private cardholder numbers or personal notes before sharing.
                </div>
              </div>
            </label>
          </div>
        ` : ''}
      </div>
    ` : ''}

    ${snap.is_organizer ? `
      <div class="card" id="notion-export-card" style="margin-top: 1.5rem; border-color: rgba(99, 102, 241, 0.4); background: rgba(99, 102, 241, 0.05);">
        <div class="card-title" style="color: #818cf8;">📤 Export to Notion</div>
        <p class="card-desc">Export a structured summary to Notion.</p>

        ${isExported ? `
          ${exportResultHtml}
          <details style="margin-top: 0.75rem;">
            <summary style="font-size: 0.82rem; color: var(--text-muted); cursor: pointer; padding: 4px 0;">
              Re-export or change Notion destination ▾
            </summary>
            <div style="margin-top: 0.75rem; padding-top: 0.75rem; border-top: 1px dashed var(--border-subtle);">
              ${exportControlsHtml}
            </div>
          </details>
        ` : `
          ${exportControlsHtml}
          ${exportResultHtml}
        `}

        <div id="notion-export-spinner" style="display: none; text-align: center; padding: 1rem; color: var(--text-muted);">
          ⏳ Creating structured Notion page...
        </div>
      </div>
    ` : `
      ${(snap.notion_export_status === 'completed' || state.notionExport?.status === 'completed' || state.notionExport?.status === 'already_exported') ? `
        <div class="card" id="diner-notion-card" style="margin-top: 1.5rem; border-color: rgba(16, 185, 129, 0.3); background: rgba(16, 185, 129, 0.04);">
          <div class="card-title" style="color: #6ee7b7; display: flex; justify-content: space-between; align-items: center;">
            <span>📤 Notion Report</span>
            <span class="badge" style="background: rgba(16, 185, 129, 0.2); color: #6ee7b7; font-size: 0.72rem;">${snap.notion_public_url || state.notionExport?.public_url ? 'View-Only' : 'Archived'}</span>
          </div>
          ${(snap.notion_public_url || state.notionExport?.public_url) ? `
            <p class="card-desc" style="margin-bottom: 8px;">The organizer has shared a view-only Notion report for this meal:</p>
            <a href="${escapeHtml(snap.notion_public_url || state.notionExport?.public_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-sm" style="display: inline-block; color: #6ee7b7; font-weight: 700; text-decoration: none;">
              Open Published Report ↗
            </a>
          ` : `
            <p class="card-desc" style="margin-bottom: 0;">This finalized meal was archived to the organizer's private Notion workspace.</p>
            <small style="color: var(--text-dim); display: block; margin-top: 4px;">Private Archive. Contact the organizer if you need a shared web link.</small>
          `}
        </div>
      ` : (snap.notion_export_status === 'in_progress' || state.notionExport?.status === 'in_progress') ? `
        <div class="card" id="diner-notion-card" style="margin-top: 1.5rem; border-color: rgba(99, 102, 241, 0.2); background: rgba(99, 102, 241, 0.03);">
          <div class="card-title" style="color: #818cf8;">📤 Notion Archive</div>
          <p class="card-desc" style="margin-bottom: 0;">The organizer is currently archiving this meal to Notion...</p>
        </div>
      ` : ''}
    `}
  `;
}

// --- Is this the same payment? (SPEC no-double-count) ---
// Payments for the same people as the one about to be counted. Keys are participant_id for the
// restaurant bill, or sender_id and receiver_id between diners.
function samePayments(snap, keys) {
  const between = 'sender_id' in keys;
  const match = (p) => Object.keys(keys).every(k => p[k] === keys[k]);
  return {
    counted: ((between ? snap.transfers : snap.contributions) || []).filter(p => p.status === (between ? 'confirmed' : 'active') && match(p)),
    waiting: ((between ? snap.pending_transfers : snap.pending_contributions) || []).filter(p => p.status === 'pending' && match(p)),
  };
}

function amountList(payments) {
  return payments.map(p => formatSen(p.amount_sen)).join(' and ');
}

// Asks before recording a payment directly. Returns null to stop, or whether it is a separate payment.
function askBeforeRecording(snap, keys, amountSen, who) {
  const { counted, waiting } = samePayments(snap, keys);
  if (!counted.length && !waiting.length) return false;
  const lines = [
    counted.length ? `Already counted: ${amountList(counted)}.` : '',
    waiting.length ? `Reported and waiting for an answer: ${amountList(waiting)}.` : '',
  ].filter(Boolean).join('\n');
  return confirm(`Is this a separate payment?\n\n${who}\n${lines}\n\n`
    + `If ${formatSen(amountSen)} is the same money, press Cancel so it is not counted twice.`
    + `${waiting.length ? ' The waiting report can be confirmed instead.' : ''}\n\n`
    + 'Press OK only if it is another payment.') ? true : null;
}

// The most the server will still count for these people.
function leftToPay(snap, keys) {
  if (!('sender_id' in keys)) return snap.funding.unfunded_sen;
  const net = (id) => snap.settlement.outstanding_net_balances.find(b => b.participant_id === id)?.outstanding_net_balance_sen || 0;
  return Math.max(0, Math.min(-net(keys.sender_id), net(keys.receiver_id)));
}

// Asks before confirming a report. `question` is what to ask when nothing else was counted.
function askBeforeConfirming(snap, keys, amountSen, who, removeWith, question) {
  const { counted } = samePayments(snap, keys);
  const amount = formatSen(amountSen);
  const left = leftToPay(snap, keys);
  if (amountSen > left) {
    showAlert(`${amount} can't be confirmed: only ${formatSen(left)} is left to pay. If this money is already counted, use ${removeWith} to remove the report.`, 'error');
    return null;
  }
  if (!counted.length) return confirm(question) ? false : null;
  return confirm(`Is this a separate payment?\n\n${who}\nAlready counted: ${amountList(counted)}.\n\n`
    + `If ${amount} is the same money, press Cancel, then use ${removeWith} to remove this report. You can write "already counted" as the reason.\n\n`
    + `Press OK only if it is another payment${'sender_id' in keys ? ` and you have received it. ${SHOT_HINT}` : '.'}`) ? true : null;
}

function countedWarning(snap, keys, action, who = '') {
  const { counted } = samePayments(snap, keys);
  return counted.length ? `<div class="same-payment-hint">⚠️ ${who ? `${escapeHtml(who)}: ` : ''}${amountList(counted)} already counted. ${action} only if this is another payment.</div>` : '';
}

// One warning per payer, above the pending reports.
function pendingWarnings(snap, reports, keysOf, nameOf) {
  return [...new Set(reports.map(r => countedWarning(snap, keysOf(r), 'Confirm', nameOf(r))))].join('');
}

/** Another diner in this browser, or a report of this diner that was saved meanwhile (its answer can get lost): the
    open form is not kept, or the same money could be reported twice. */
function counterDraftKey(snap, participantId) {
  return `${participantId}:${(snap.pending_contributions || []).filter(p => p.participant_id === participantId).length}`;
}

function renderRestaurantFundingCard(snap) {
  const funding = snap.funding;
  if (!funding) return '';

  const contributions = snap.contributions || [];
  const currentUserId = state.currentUserId || snap.current_participant_id;
  const pendingContributions = (snap.pending_contributions || []).filter(p => p.status === 'pending');
  const resolvedContribs = (snap.pending_contributions || []).filter(p => p.status === 'declined' || p.status === 'cancelled');
  const status = funding.status;
  const totalContributed = funding.total_contributed_sen;
  const receiptTotal = funding.receipt_total_sen;
  const unfunded = funding.unfunded_sen;
  const pct = receiptTotal > 0 ? Math.min(100, Math.round((totalContributed / receiptTotal) * 100)) : 100;

  let badgeHtml = '';
  if (status === 'fully_funded') {
    badgeHtml = `<span class="badge" id="funding-status-badge" style="background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border: 1px solid #10b981; font-weight: 600;">✓ Fully Funded</span>`;
  } else if (status === 'partially_funded') {
    badgeHtml = `<span class="badge" id="funding-status-badge" style="background: rgba(59, 130, 246, 0.2); color: #93c5fd; border: 1px solid #60a5fa; font-weight: 600;">⚠️ Partially Funded (${formatSen(unfunded)} remaining)</span>`;
  } else {
    badgeHtml = `<span class="badge" id="funding-status-badge" style="background: rgba(245, 158, 11, 0.2); color: #f59e0b; border: 1px solid #f59e0b; font-weight: 600;">⚠️ Not Funded (${formatSen(receiptTotal)} bill)</span>`;
  }

  // Net balances rows
  const balanceRows = (funding.net_balances || []).map(b => {
    const isCreditor = b.net_sen > 0;
    const isDebtor = b.net_sen < 0;
    const netFormatted = isCreditor
      ? `+${formatSen(b.net_sen)}`
      : (isDebtor ? `-${formatSen(-b.net_sen)}` : `RM 0.00`);
    const netColor = isCreditor ? '#10b981' : (isDebtor ? '#f87171' : 'var(--text-muted)');
    const roleBadge = isCreditor
      ? `<span class="badge" style="background: rgba(16, 185, 129, 0.15); color: #6ee7b7; font-size: 0.72rem;">Creditor (recovers)</span>`
      : (isDebtor ? `<span class="badge" style="background: rgba(239, 68, 68, 0.15); color: #fca5a5; font-size: 0.72rem;">Debtor (owes)</span>`
                 : `<span class="badge" style="background: rgba(148, 163, 184, 0.15); color: #cbd5e1; font-size: 0.72rem;">Balanced</span>`);
    const inactiveNote = !b.is_active ? ` <small style="color: var(--text-rose);">(Inactive)</small>` : '';

    return `
      <tr>
        <td><strong>${escapeHtml(b.participant_name)}</strong>${inactiveNote}</td>
        <td class="amount">${formatSen(b.consumption_sen)}</td>
        <td class="amount" style="color: #93c5fd;">${formatSen(b.contributed_sen)}</td>
        <td class="amount" style="color: ${netColor}; font-weight: 700;">${netFormatted}</td>
        <td style="text-align: right;">${roleBadge}</td>
      </tr>
    `;
  }).join('');

  // Contribution history rows
  let historyHtml = '';
  if (contributions.length === 0) {
    historyHtml = `<p style="color: var(--text-dim); font-size: 0.85rem; font-style: italic; margin-top: 0.5rem;">No restaurant payments recorded yet.</p>`;
  } else {
    const historyRows = contributions.map(c => {
      const isReversed = c.status === 'reversed';
      const rowStyle = isReversed ? 'color: var(--text-muted); text-decoration: line-through;' : '';
      const methodLabels = {
        card: '💳 Card',
        cash: '💵 Cash',
        ewallet: '📱 E-Wallet',
        bank_transfer: '🏦 Online Banking',
        other: 'Other',
      };
      const methodLabel = methodLabels[c.payment_method] || (c.payment_method ? escapeHtml(c.payment_method) : '—');
      const timeStr = new Date(c.created_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

      let actionHtml = '';
      if (!isReversed && snap.is_organizer) {
        actionHtml = `
          <button type="button" class="btn btn-secondary btn-sm reverse-contrib-btn"
                  data-id="${escapeHtml(c.contribution_id)}"
                  data-name="${escapeHtml(c.participant_name)}"
                  data-amount="${formatSen(c.amount_sen)}"
                  style="color: var(--text-rose);">
            ↩ Reverse
          </button>
        `;
      } else if (isReversed) {
        actionHtml = `<small style="color: var(--text-rose);">Reversed${c.reversal_reason ? `: ${escapeHtml(c.reversal_reason)}` : ''}</small>`;
      }

      let attributionHtml = '';
      if (c.reported_by_name && c.confirmed_by_name) {
        attributionHtml = `<div style="font-size: 0.72rem; color: var(--text-dim); margin-top: 2px;">Reported by ${escapeHtml(c.reported_by_name)}, confirmed by ${escapeHtml(c.confirmed_by_name)}</div>`;
      } else {
        attributionHtml = `<div style="font-size: 0.72rem; color: var(--text-dim); margin-top: 2px;">Recorded directly by Organizer</div>`;
      }

      return `
        <tr style="${rowStyle}">
          <td>
            <strong>${escapeHtml(c.participant_name)}</strong>
            ${attributionHtml}
          </td>
          <td class="amount" style="font-weight: 600;">${formatSen(c.amount_sen)}</td>
          <td><span class="badge" style="font-size: 0.72rem;">${methodLabel}</span></td>
          <td style="font-size: 0.78rem; color: var(--text-dim);">${timeStr}</td>
          <td style="text-align: right; text-decoration: none;">${actionHtml}</td>
        </tr>
      `;
    }).join('');

    historyHtml = `
      <div style="overflow-x: auto; margin-top: 0.5rem;">
        <table class="breakdown-table" style="font-size: 0.85rem;">
          <thead>
            <tr>
              <th>Payer</th>
              <th style="text-align: right;">Amount</th>
              <th>Method</th>
              <th>Time</th>
              <th style="text-align: right;">Action</th>
            </tr>
          </thead>
          <tbody>
            ${historyRows}
          </tbody>
        </table>
      </div>
    `;
  }

  // Pending contributions HTML
  let pendingContribHtml = '';
  if (pendingContributions.length > 0) {
    const pendingRows = pendingContributions.map(p => {
      const methodLabels = {
        card: '💳 Card',
        cash: '💵 Cash',
        ewallet: '📱 E-Wallet',
        bank_transfer: '🏦 Online Banking',
        other: 'Other',
      };
      const methodLabel = methodLabels[p.payment_method] || (p.payment_method ? escapeHtml(p.payment_method) : '—');
      const timeStr = new Date(p.created_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

      let actionHtml = '';
      if (snap.is_organizer) {
        actionHtml = `
          <button type="button" class="btn btn-sm btn-answer-yes confirm-pending-contrib-btn"
                  data-id="${escapeHtml(p.report_id)}"
                  data-name="${escapeHtml(p.participant_name)}"
                  data-amount="${formatSen(p.amount_sen)}">
            ✓ Confirm
          </button>
          <button type="button" class="btn btn-sm btn-secondary btn-answer-no decline-pending-contrib-btn"
                  data-id="${escapeHtml(p.report_id)}"
                  data-name="${escapeHtml(p.participant_name)}">
            ✕ Decline
          </button>
        `;
      } else if (p.created_by === currentUserId || p.participant_id === currentUserId) {
        actionHtml = `
          <span class="badge pending-badge">Pending Organizer</span>
          <button type="button" class="btn btn-sm btn-secondary btn-answer-no cancel-pending-contrib-btn"
                  data-id="${escapeHtml(p.report_id)}">
            Cancel
          </button>
        `;
      } else {
        actionHtml = `<span class="badge pending-badge">Pending Organizer</span>`;
      }

      return `
        <li class="pending-report">
          <div class="pending-report-what">
            <strong>${escapeHtml(p.participant_name)}</strong>
            <span class="pending-report-amount">${formatSen(p.amount_sen)}</span>
            <div class="pending-report-meta">${methodLabel} · ${timeStr}</div>
          </div>
          <div class="pending-report-actions">${actionHtml}</div>
        </li>
      `;
    }).join('');

    pendingContribHtml = `
      <div style="margin-top: 1.25rem; padding: 0.85rem; background: rgba(245, 158, 11, 0.06); border: 1px solid rgba(245, 158, 11, 0.25); border-radius: 8px;">
        <div style="font-weight: 600; font-size: 0.92rem; color: #f59e0b; margin-bottom: 4px;">
          ⏳ Pending Restaurant Payments (${pendingContributions.length})
        </div>
        <div style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 0.5rem;">
          Reported by diners at the counter. Pending reports do not alter balances until confirmed by the organizer.
        </div>
        ${snap.is_organizer ? pendingWarnings(snap, pendingContributions, p => ({ participant_id: p.participant_id }), p => p.participant_name) : ''}
        <ul class="pending-reports">${pendingRows}</ul>
      </div>
    `;
  }

  // Resolved (declined or cancelled) contributions HTML
  let resolvedContribHtml = '';
  if (resolvedContribs.length > 0) {
    const rows = resolvedContribs.map(p => {
      const isDeclined = p.status === 'declined';
      const statusBadge = isDeclined
        ? `<span class="badge" style="background: rgba(239, 68, 68, 0.15); color: #fca5a5; font-size: 0.72rem;">Declined</span>`
        : `<span class="badge" style="background: rgba(148, 163, 184, 0.15); color: #cbd5e1; font-size: 0.72rem;">Cancelled</span>`;
      const reasonStr = p.rejection_reason ? ` (${escapeHtml(p.rejection_reason)})` : '';
      return `
        <li style="margin-bottom: 4px;">
          <strong>${escapeHtml(p.participant_name)}</strong> — ${formatSen(p.amount_sen)}: ${statusBadge}${reasonStr}
        </li>
      `;
    }).join('');
    resolvedContribHtml = `
      <details style="margin-top: 0.75rem; font-size: 0.8rem; color: var(--text-muted);">
        <summary style="cursor: pointer;">Declined or Cancelled Payment Reports (${resolvedContribs.length})</summary>
        <ul style="margin-top: 0.4rem; padding-left: 1.2rem;">
          ${rows}
        </ul>
      </details>
    `;
  }

  // Options for participant select
  const participantOptions = (funding.net_balances || []).map(b => {
    return `<option value="${escapeHtml(b.participant_id)}">${escapeHtml(b.participant_name)} (consumed ${formatSen(b.consumption_sen)})</option>`;
  }).join('');

  return `
    <div class="card" id="restaurant-funding-card" style="margin-top: 1.5rem; border-color: rgba(59, 130, 246, 0.4); background: rgba(15, 23, 42, 0.5);">
      <div class="card-title" style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
        <span style="color: #93c5fd;">💳 Restaurant Payers & Bill Funding</span>
        ${badgeHtml}
      </div>${renderSimulatedLine(snap)}
      <p class="card-desc">
        Record how much each person paid at the counter to reconcile who covered the bill.
      </p>

      <!-- Funding Progress Bar -->
      <div style="margin: 1rem 0;">
        <div style="display: flex; justify-content: space-between; font-size: 0.85rem; margin-bottom: 4px;">
          <span>Funding Progress: <strong>${formatSen(totalContributed)}</strong> of <strong>${formatSen(receiptTotal)}</strong></span>
          <span><strong>${pct}%</strong></span>
        </div>
        <div style="height: 10px; background: rgba(255, 255, 255, 0.1); border-radius: 5px; overflow: hidden;">
          <div id="funding-progress-bar-fill" style="height: 100%; width: ${pct}%; background: ${status === 'fully_funded' ? '#10b981' : (status === 'partially_funded' ? '#3b82f6' : '#f59e0b')}; transition: width 0.3s ease;"></div>
        </div>
      </div>

      <!-- Net Balance Reconciliation Table -->
      <div style="margin-top: 1.25rem;">
        <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: var(--text-main);">
          Net Balances (Paid − Consumed)
        </div>
        <div style="overflow-x: auto;">
          <table class="breakdown-table">
            <thead>
              <tr>
                <th>Participant</th>
                <th style="text-align: right;" title="Finalized meal consumption share">Amount Consumed</th>
                <th style="text-align: right;" title="Actual payment made to the restaurant at the counter">Paid to Restaurant</th>
                <th style="text-align: right;" title="Paid to restaurant minus amount consumed">Base Net (Paid − Consumed)</th>
                <th style="text-align: right;">Status</th>
              </tr>
            </thead>
            <tbody>
              ${balanceRows}
              <tr class="breakdown-total-row">
                <td>Grand Total</td>
                <td class="amount">${formatSen(receiptTotal)}</td>
                <td class="amount" style="color: #93c5fd;">${formatSen(totalContributed)}</td>
                <td class="amount" style="color: ${totalContributed >= receiptTotal ? '#10b981' : '#f87171'};">
                  ${totalContributed >= receiptTotal ? 'RM 0.00' : `-${formatSen(unfunded)}`}
                </td>
                <td></td>
              </tr>
            </tbody>
          </table>
        </div>
        ${status !== 'fully_funded' ? `
          <p style="font-size: 0.82rem; color: var(--text-muted); margin-top: 0.5rem; padding: 0.5rem 0.75rem; background: rgba(245, 158, 11, 0.1); border-left: 3px solid #f59e0b; border-radius: 4px;">
            ⚠️ <strong>${formatSen(unfunded)} remaining</strong> to cover the restaurant bill.
          </p>
        ` : `
          <p style="font-size: 0.82rem; color: #6ee7b7; margin-top: 0.5rem; padding: 0.5rem 0.75rem; background: rgba(16, 185, 129, 0.1); border-left: 3px solid #10b981; border-radius: 4px;">
            ✓ <strong>Bill fully funded at counter.</strong> Ready for peer settlement.
          </p>
        `}
      </div>

      <!-- Pending Contributions Section -->
      ${pendingContribHtml}${renderSimulationSection(snap)}

      <!-- Diner I Paid Counter Toggle & Form -->
      ${(!snap.is_organizer && status !== 'fully_funded' && currentUserId) ? `
        <div style="margin-top: 1rem;">
          <button type="button" id="toggle-diner-contrib-panel-btn" class="btn btn-secondary" style="width: 100%; border: 1px dashed #60a5fa; color: #93c5fd; padding: 8px 12px; font-size: 0.9rem;">
            💳 I Paid the Restaurant Counter
          </button>
          <div id="diner-contrib-panel" data-draft-key="${escapeHtml(counterDraftKey(snap, currentUserId))}" style="display: none; margin-top: 0.75rem; padding: 1rem; border-radius: 8px; background: rgba(59, 130, 246, 0.07); border: 1px solid rgba(59, 130, 246, 0.3);">
            <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: #93c5fd;">
              Report Restaurant Payment
            </div>
            <p style="font-size: 0.82rem; color: var(--text-muted); margin-bottom: 0.75rem;">
              Report payment made to the cashier. The organizer will confirm before balances update.
            </p>
            ${countedWarning(snap, { participant_id: currentUserId }, 'Report')}
            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px;">
              <div>
                <label for="diner-payer-method-select" style="display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px;">Payment Method:</label>
                <select id="diner-payer-method-select" class="form-input" style="width: 100%;">
                  <option value="card">💳 Credit / Debit Card</option>
                  <option value="cash">💵 Cash</option>
                  <option value="ewallet">📱 E-Wallet (TNG / GrabPay)</option>
                  <option value="bank_transfer">🏦 Online Banking / DuitNow</option>
                  <option value="other">Other</option>
                </select>
              </div>
              <div>
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                  <label for="diner-payer-amount-input" style="font-size: 0.8rem; color: var(--text-muted); margin: 0;">Amount (RM):</label>
                  <button type="button" id="diner-fill-remaining-btn" class="btn btn-secondary btn-sm" style="font-size: 0.72rem; padding: 1px 6px;">
                    Remaining (${formatSen(unfunded)})
                  </button>
                </div>
                <input type="text" id="diner-payer-amount-input" class="form-input" placeholder="e.g. 50.00" inputmode="decimal" autocomplete="off" style="width: 100%; font-size: 1rem; font-weight: 600;" />
              </div>
            </div>
            <div style="display: flex; gap: 8px;">
              <button type="button" id="submit-diner-contrib-btn" class="btn btn-primary" style="flex: 1;">
                Submit Payment for Confirmation
              </button>
              <button type="button" id="cancel-diner-contrib-panel-btn" class="btn btn-secondary">
                Cancel
              </button>
            </div>
          </div>
        </div>
      ` : ''}

      <!-- Organizer Record Payment Form -->
      ${(snap.is_organizer && status !== 'fully_funded') ? `
        <div style="margin-top: 1.5rem; padding: 1rem; border-radius: 8px; background: rgba(59, 130, 246, 0.07); border: 1px solid rgba(59, 130, 246, 0.25);">
          <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.75rem; color: #93c5fd;">
            ➕ Record Restaurant Payment
          </div>
          <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px;">
            <div>
              <label for="payer-participant-select" style="display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px;">Payer Participant:</label>
              <select id="payer-participant-select" class="form-input" style="width: 100%;">
                <option value="">Select participant...</option>
                ${participantOptions}
              </select>
            </div>
            <div>
              <label for="payer-method-select" style="display: block; font-size: 0.8rem; color: var(--text-muted); margin-bottom: 4px;">Payment Method:</label>
              <select id="payer-method-select" class="form-input" style="width: 100%;">
                <option value="card">💳 Credit / Debit Card</option>
                <option value="cash">💵 Cash</option>
                <option value="ewallet">📱 E-Wallet (TNG / GrabPay)</option>
                <option value="bank_transfer">🏦 Online Banking / DuitNow</option>
                <option value="other">Other</option>
              </select>
            </div>
          </div>
          <div style="margin-bottom: 12px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
              <label for="payer-amount-input" style="font-size: 0.8rem; color: var(--text-muted); margin: 0;">Amount (RM):</label>
              <button type="button" id="fill-remaining-btn" class="btn btn-secondary btn-sm" style="font-size: 0.75rem; padding: 2px 8px;">
                Fill Remaining (${formatSen(unfunded)})
              </button>
            </div>
            <input type="text" id="payer-amount-input" class="form-input" placeholder="e.g. 50.00" inputmode="decimal" autocomplete="off" style="width: 100%; font-size: 1rem; font-weight: 600;" />
          </div>
          <button type="button" id="record-contribution-btn" class="btn btn-primary" style="width: 100%;">
            Record Payment to Restaurant
          </button>
        </div>
      ` : ''}

      <!-- Contribution History Ledger -->
      <div style="margin-top: 1.5rem;">
        <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: var(--text-main);">
          Recorded Restaurant Payments
        </div>
        ${historyHtml}
        ${resolvedContribHtml}
      </div>
    </div>
  `;
}

// --- How to pay someone (SPEC payment-details) ---
const PAY_QR_MAX_BYTES = 512 * 1024;
const PAY_QR_MAX_SIDE = 1400;
const PAY_ERROR_COPY = {
  not_a_creditor: "You're no longer owed money, so there is nothing to collect.",
  payment_details_empty: 'Add a phone or account number, or a QR image.',
  bad_account: 'Use only ordinary letters, numbers and symbols in the phone or account number.',
  seat_changed: 'This browser is now using a different seat in this meal. Nothing was saved.',
  invalid_input: 'Use plain text without hidden or special formatting characters.',
  invalid_image: "That image can't be used. Try a screenshot of the QR code.",
  not_finalized: 'Payment details can be added after the bill is finalized.',
  busy: 'The server is busy. Try again in a moment.',
};

const PAY_STALE_MS = 10000;

function payRejoinText() {
  return `${state.isOrganizer ? 'Use your organizer recovery link' : 'Ask the organizer for a new invite'}, or sign in if you saved this meal to your account.`;
}

function payEndedText() {
  return `Payment details are hidden because your session ended. ${payRejoinText()}`;
}

function payErrorText(err) {
  if (err?.code === 'invalid_session') return `Your session ended. ${payRejoinText()}`;
  return PAY_ERROR_COPY[err?.code] || "That didn't work. Check your connection and try again.";
}

// Banking and chat apps add invisible marks and unusual spaces or dashes to copied numbers.
function cleanPayText(value) {
  return value.normalize('NFC').replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, '').replace(/\p{Zs}/gu, ' ').trim();
}

function cleanPayAccount(value) {
  return cleanPayText(value).normalize('NFKC').replace(/[\p{Pd}\u2212]/gu, '-').trim();
}

function payDetailsUrl(mealId, participantId) {
  return `/api/meals/${encodeURIComponent(mealId)}/payment-details/${encodeURIComponent(participantId)}`;
}

function payDetailsFor(snap, participantId) {
  return (snap?.payment_details || []).find(d => d.participant_id === participantId) || null;
}

function payQrUrl(mealId, details) {
  return `${payDetailsUrl(mealId, details.participant_id)}/qr?v=${encodeURIComponent(details.qr_version)}`;
}

function renderPayStale() {
  return `<p class="pay-to-stale" ${state.payNotice === 'offline' ? '' : 'hidden'}>These details may be out of date. Check your connection before you pay.</p>`;
}

// What the payer sees next to the amount.
function renderPayTo(snap, receiverId, receiverName) {
  if (state.payNotice === 'ended') {
    return `<p class="pay-to pay-to-empty">${payEndedText()}</p>`;
  }
  const details = payDetailsFor(snap, receiverId);
  if (!details) {
    return `<p class="pay-to pay-to-empty">${escapeHtml(receiverName)} hasn't added payment details yet.</p>`;
  }
  return `
    <div class="pay-to" data-pay-to="${escapeHtml(receiverId)}">
      ${details.account ? `<div class="pay-to-account"><bdi dir="ltr">${escapeHtml(details.account)}</bdi></div>` : ''}
      ${details.label ? `<div class="pay-to-label"><bdi>${escapeHtml(details.label)}</bdi></div>` : ''}
      <div class="pay-to-actions">
        ${details.account ? `<button type="button" class="btn btn-secondary pay-copy-btn" id="pay-copy-${escapeHtml(receiverId)}" data-owner="${escapeHtml(receiverId)}" aria-label="Copy the number for ${escapeHtml(receiverName)}">Copy number</button>` : ''}
        ${details.has_qr ? `<button type="button" class="btn btn-secondary pay-qr-btn" id="pay-qr-${escapeHtml(receiverId)}" data-owner="${escapeHtml(receiverId)}" aria-label="Show the QR code for ${escapeHtml(receiverName)}">Show QR code</button>` : ''}
      </div>
      ${renderPayStale()}
      <p class="pay-to-note">Check the name your banking app shows before you send.</p>
    </div>
  `;
}

// What the person owed money sees: their own details, and the form to change them.
function renderMyPaymentDetails(snap, owedSen) {
  const mine = payDetailsFor(snap, state.currentUserId);
  const owed = owedSen > 0;
  if (state.payNotice === 'ended' || (!owed && !mine)) return '';
  const form = state.payForm?.mealId === snap.meal_id && state.payForm.seat === state.currentUserId && owed ? state.payForm : null;
  let body;
  if (form) {
    const hasImage = form.qr === 'keep' ? Boolean(mine?.has_qr) : Boolean(form.qr);
    const previewSrc = form.qr === 'keep' ? (mine?.has_qr ? payQrUrl(snap.meal_id, mine) : '')
      : (form.qr ? `data:${form.qr.content_type};base64,${form.qr.data}` : '');
    const off = form.busy ? 'disabled' : '';
    body = `
      <form id="pay-form" class="pay-form" novalidate>
        <label for="pay-account-input">Phone or account number</label>
        <input type="text" id="pay-account-input" class="form-input" maxlength="60" autocomplete="off" spellcheck="false"
               value="${escapeHtml(form.account)}" aria-describedby="pay-account-help" ${off} />
        <p class="pay-help" id="pay-account-help">For example your DuitNow phone number. Please don't use your IC number.</p>
        <label for="pay-label-input">Bank and account name (optional)</label>
        <input type="text" id="pay-label-input" class="form-input" maxlength="80" autocomplete="off"
               value="${escapeHtml(form.label)}" placeholder="e.g. Maybank, Alice Tan" ${off} />
        <div class="pay-qr-field">
          ${hasImage ? `<img class="pay-qr-preview" src="${escapeHtml(previewSrc)}" alt="Your QR code" />` : ''}
          <div class="pay-to-actions">
            <button type="button" class="btn btn-secondary" id="pay-qr-choose-btn" ${off}>${hasImage ? 'Replace QR image' : 'Add QR image'}</button>
            ${hasImage ? `<button type="button" class="btn btn-secondary" id="pay-qr-remove-btn" ${off}>Remove QR image</button>` : ''}
          </div>
          <input type="file" id="pay-qr-input" accept="image/png,image/jpeg,image/webp" hidden aria-label="QR image" />
        </div>
        <p class="pay-form-error" id="pay-form-error" role="alert">${escapeHtml(form.error)}</p>
        <div class="pay-to-actions">
          <button type="submit" class="btn btn-primary" id="pay-save-btn" ${off}>${form.busy === 'image' ? 'Preparing image…' : form.busy ? 'Saving…' : 'Save'}</button>
          <button type="button" class="btn btn-secondary" id="pay-cancel-btn" ${off}>Cancel</button>
        </div>
      </form>
    `;
  } else if (mine) {
    body = `
      ${mine.account ? `<div class="pay-to-account"><bdi dir="ltr">${escapeHtml(mine.account)}</bdi></div>` : ''}
      ${mine.label ? `<div class="pay-to-label"><bdi>${escapeHtml(mine.label)}</bdi></div>` : ''}
      <div class="pay-to-actions">
        ${mine.has_qr ? `<button type="button" class="btn btn-secondary pay-qr-btn" id="pay-qr-mine" data-owner="${escapeHtml(mine.participant_id)}">Show QR code</button>` : ''}
        ${owed ? '<button type="button" class="btn btn-secondary" id="pay-edit-btn">Edit</button>' : ''}
        <button type="button" class="btn btn-secondary" id="pay-remove-btn">Remove</button>
      </div>
    `;
  } else {
    body = `
      <p class="pay-help">Add your DuitNow or bank details so people can pay you without asking.</p>
      <button type="button" class="btn btn-primary" id="pay-edit-btn">Add payment details</button>
    `;
  }
  return `
    <section class="pay-mine" id="my-payment-details" aria-labelledby="pay-mine-title">
      <h3 class="pay-mine-title" id="pay-mine-title" tabindex="-1">How people pay you</h3>
      ${body}
      <p class="pay-help">${owed ? 'Only you and the people told to pay you can see this.' : "You're not owed money now, so only you can see this."}</p>
    </section>
  `;
}

// Redrawing on a canvas shrinks the image and drops photo metadata such as location.
// Each size tries the encodings in order before the image is made smaller.
async function redrawImage(file, { maxBytes, fit, attempts, shrink, encodings }) {
  const invalid = () => Object.assign(new Error('invalid_image'), { code: 'invalid_image' });
  if (file.size > 20 * 1024 * 1024) throw invalid();
  let bitmap;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    throw invalid();
  }
  try {
    let scale = Math.min(1, fit(bitmap.width, bitmap.height));
    for (let attempt = 0; attempt < attempts; attempt++, scale *= shrink) {
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.imageSmoothingQuality = 'high';
      ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      for (const [type, quality] of encodings) {
        const blob = await new Promise(resolve => canvas.toBlob(resolve, type, quality));
        if (blob && blob.type === type && blob.size <= maxBytes) {
          const url = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result);
            reader.onerror = () => reject(invalid());
            reader.readAsDataURL(blob);
          });
          return { content_type: type, data: url.slice(url.indexOf(',') + 1) };
        }
      }
    }
    throw invalid();
  } finally {
    bitmap.close();
  }
}

function preparePayQr(file) {
  return redrawImage(file, {
    maxBytes: PAY_QR_MAX_BYTES, fit: (w, h) => PAY_QR_MAX_SIDE / Math.max(w, h),
    attempts: 4, shrink: 0.75, encodings: [['image/png'], ['image/jpeg', 0.9]],
  });
}

function closePayQr() {
  document.getElementById('pay-qr-dialog')?.close();
}

// What to type in the banking app: the code itself holds no amount.
function qrAmountText(snap, ownerId) {
  const left = myPayments(snap).find(l => l.receiver_id === ownerId)?.left_sen || 0;
  return left ? formatSen(left) : '';
}

// A dialog outside #app, so a snapshot redraw does not close it.
function openPayQr(snap, details, triggerId) {
  closePayQr();
  const mine = details.participant_id === state.currentUserId;
  const name = snap.participants?.find(p => p.id === details.participant_id)?.name || details.participant_id;
  const src = payQrUrl(snap.meal_id, details);
  const dialog = document.createElement('dialog');
  dialog.id = 'pay-qr-dialog';
  dialog.className = 'pay-qr-dialog';
  dialog.dataset.meal = snap.meal_id;
  dialog.dataset.owner = details.participant_id;
  dialog.dataset.seat = state.currentUserId;
  dialog.dataset.version = details.qr_version;
  dialog.setAttribute('aria-labelledby', 'pay-qr-title');
  dialog.innerHTML = `
    <h2 id="pay-qr-title">${mine ? 'Your QR code' : `Pay <bdi>${escapeHtml(name)}</bdi>`}</h2>
    ${mine ? '' : `<p class="pay-qr-amount" role="status">${qrAmountText(snap, details.participant_id)}</p>`}
    ${mine ? '' : refusedPayments(snap).filter(r => r.receiver_id === details.participant_id).map(r =>
      `<p class="refused-payment">${escapeHtml(refusedText(snap, r))} <strong>Don't send it again yet.</strong></p>`).join('')}
    <img class="pay-qr-full" src="${escapeHtml(src)}" alt="${mine ? 'Your payment QR code' : `Payment QR code from ${escapeHtml(name)}`}" />
    <p class="pay-form-error" role="alert"></p>
    ${mine ? '' : renderPayStale()}
    <p class="pay-help">${mine ? 'This is what people told to pay you see.' : 'Scan it from another phone, or save it and open it in your banking app. Check the name the app shows before you send.'}</p>
    <div class="pay-to-actions">
      <a class="btn btn-secondary" href="${escapeHtml(src)}" download="payment-qr">Save image</a>
      <button type="button" class="btn btn-primary" id="pay-qr-close-btn">Close</button>
    </div>
  `;
  dialog.querySelector('img').addEventListener('error', (e) => {
    e.currentTarget.hidden = true;
    dialog.querySelector('.pay-form-error').textContent = "The QR code couldn't be loaded. Close this and try again.";
  });
  dialog.querySelector('#pay-qr-close-btn').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', (e) => { if (e.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => {
    dialog.remove();
    document.getElementById(triggerId)?.focus();
  });
  document.body.appendChild(dialog);
  dialog.showModal();
  dialog.querySelector('#pay-qr-close-btn').focus();
}

// Never leave a replaced or withdrawn number or QR code with someone about to pay, and say why it went.
function noticePayChanges(prevSnap, snap) {
  const me = snap.current_participant_id;
  let interrupted = false;
  const dialog = document.getElementById('pay-qr-dialog');
  if (dialog) {
    const shown = dialog.dataset.meal === snap.meal_id && dialog.dataset.seat === me
      ? payDetailsFor(snap, dialog.dataset.owner) : null;
    if (!shown?.has_qr || shown.qr_version !== dialog.dataset.version) {
      dialog.close();
      interrupted = true;
    } else if (dialog.dataset.owner !== me) {
      const amount = dialog.querySelector('.pay-qr-amount');
      const now = qrAmountText(snap, dialog.dataset.owner);
      if (!now) {
        dialog.close();
        showAlert("You don't need to send this payment now.", 'info');
      } else if (amount.textContent !== now) {
        amount.textContent = now;
      }
    }
  }
  if (prevSnap?.meal_id !== snap.meal_id || prevSnap.current_participant_id !== me) return;
  for (const before of prevSnap.payment_details || []) {
    if (before.participant_id === me) continue;
    const now = payDetailsFor(snap, before.participant_id);
    if (now && ['account', 'label', 'qr_version'].every(key => now[key] === before[key])) continue;
    const name = snap.participants?.find(p => p.id === before.participant_id)?.name || before.participant_id;
    const stillOwed = (snap.settlement?.suggested_transfers || [])
      .some(t => t.sender_id === me && t.receiver_id === before.participant_id);
    if (now) showAlert(`${name} changed their payment details. Check the new ones before you pay.`, 'conflict');
    else if (stillOwed) showAlert(`${name}'s payment details were removed. Ask them before you pay.`, 'conflict');
    else if (interrupted) showAlert(`You don't need to pay ${name} any more.`, 'info');
  }
}

// These three change the page in place. A redraw would empty other half-filled forms.
function setPayNotice(notice) {
  if (state.payNotice === notice) return;
  state.payNotice = notice;
  document.querySelectorAll('.pay-to-stale').forEach(el => { el.hidden = notice !== 'offline'; });
}

function trustPayDetails() {
  state.payFreshAt = Date.now();
  setPayNotice('');
}

// Measured from the last good answer, because a hanging request never counts as a failure.
function markStalePayDetails() {
  if (state.snapshot && state.payNotice === '' && Date.now() - state.payFreshAt > PAY_STALE_MS) setPayNotice('offline');
}

function hidePayDetails() {
  setPayNotice('ended');
  closePayQr();
  hideTransferScreenshots();
  state.payForm = null;
  if (state.snapshot) state.snapshot.payment_details = [];
  document.getElementById('my-payment-details')?.remove();
  document.querySelectorAll('.pay-to').forEach(el => {
    const note = document.createElement('p');
    note.className = 'pay-to pay-to-empty';
    note.textContent = payEndedText();
    el.replaceWith(note);
  });
}

function bindPaymentDetailsEvents(snap) {
  const mealId = snap.meal_id;
  const seat = state.currentUserId;
  const mine = payDetailsFor(snap, seat);

  document.querySelectorAll('.pay-copy-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const account = payDetailsFor(snap, btn.dataset.owner)?.account;
      if (!account) return;
      try {
        await navigator.clipboard.writeText(account);
        showAlert('Number copied.', 'success');
      } catch {
        showAlert("Couldn't copy. Press and hold the number to copy it yourself.", 'error');
      }
    });
  });
  document.querySelectorAll('.pay-qr-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const details = payDetailsFor(snap, btn.dataset.owner);
      if (details?.has_qr) openPayQr(snap, details, btn.id);
    });
  });

  document.getElementById('pay-edit-btn')?.addEventListener('click', () => {
    state.payForm = { mealId, seat: state.currentUserId, account: mine?.account || '', label: mine?.label || '', qr: 'keep', error: '', busy: false };
    updateMealUI();
    document.getElementById('pay-account-input')?.focus();
  });
  document.getElementById('pay-remove-btn')?.addEventListener('click', async (e) => {
    if (!confirm('Remove your payment details from this meal?')) return;
    e.currentTarget.disabled = true;
    try {
      await apiCall(payDetailsUrl(mealId, seat), 'DELETE');
      showAlert('Payment details removed.', 'info');
    } catch (err) {
      showAlert(payErrorText(err), 'error');
    }
    if (state.mealId !== mealId) return;
    await fetchSnapshot(true);
    document.getElementById('pay-mine-title')?.focus();
  });

  const formEl = document.getElementById('pay-form');
  const form = state.payForm;
  if (!formEl || !form) return;
  const redraw = () => { if (state.payForm === form) updateMealUI(); };
  // Typed text lives in state, so a redraw from a poll does not lose it.
  for (const [id, key] of [['pay-account-input', 'account'], ['pay-label-input', 'label']]) {
    const input = document.getElementById(id);
    input.addEventListener('input', () => { form[key] = input.value; });
  }
  const fileInput = document.getElementById('pay-qr-input');
  document.getElementById('pay-qr-choose-btn').addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', async () => {
    const file = fileInput.files?.[0];
    if (!file) return;
    // Saving now would store the new text with the old image.
    form.busy = 'image';
    form.error = '';
    redraw();
    try {
      form.qr = await preparePayQr(file);
    } catch (err) {
      form.error = payErrorText(err);
    }
    form.busy = false;
    redraw();
    document.getElementById('pay-qr-choose-btn')?.focus();
  });
  document.getElementById('pay-qr-remove-btn')?.addEventListener('click', () => {
    form.qr = null;
    redraw();
    document.getElementById('pay-qr-choose-btn')?.focus();
  });
  document.getElementById('pay-cancel-btn').addEventListener('click', () => {
    state.payForm = null;
    updateMealUI();
    document.getElementById('pay-edit-btn')?.focus();
  });
  formEl.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (form.busy) return;
    const account = cleanPayAccount(form.account);
    const label = cleanPayText(form.label);
    const fail = (code) => {
      form.error = PAY_ERROR_COPY[code];
      redraw();
      document.getElementById('pay-account-input')?.focus();
    };
    const hasImage = form.qr === 'keep' ? Boolean(mine?.has_qr) : Boolean(form.qr);
    if (!account && !hasImage) {
      fail('payment_details_empty');
      return;
    }
    if (account && !(/^[ -~]+$/.test(account) && /[A-Za-z0-9]/.test(account))) {
      fail('bad_account');
      return;
    }
    form.account = account;
    form.label = label;
    form.busy = true;
    form.error = '';
    redraw();
    try {
      await apiCall(payDetailsUrl(mealId, form.seat), 'POST', { label: label || null, account: account || null, qr: form.qr });
    } catch (err) {
      form.busy = false;
      if (err.code === 'seat_changed') {
        if (state.payForm === form) state.payForm = null;
        showAlert(PAY_ERROR_COPY.seat_changed, 'error');
        fetchSnapshot(true);
        return;
      }
      form.error = payErrorText(err);
      redraw();
      document.getElementById('pay-save-btn')?.focus();
      return;
    }
    if (state.payForm === form) state.payForm = null;
    if (state.mealId !== mealId) return;
    showAlert('Payment details saved.', 'success');
    await fetchSnapshot(true);
    document.getElementById('pay-mine-title')?.focus();
  });
}

// --- Transfer screenshot on a reported reimbursement (SPEC transfer-screenshot) ---
const SHOT_MAX_BYTES = 512 * 1024;
const SHOT_HINT = 'Check your bank or e-wallet before confirming.';
const SHOT_ERROR_COPY = {
  invalid_image: "That file can't be used. Choose a screenshot image (PNG or JPEG), not a PDF.",
  resource_limit: 'This meal has too many screenshots on waiting payments. Remove one of yours, or try again after some payments are answered.',
  invalid_report_status: 'This payment has already been answered, so the screenshot was not added.',
  transfer_screenshot_not_found: 'This payment report is no longer yours to change.',
  busy: 'The server is busy. Try again in a moment.',
};

function shotErrorText(err) {
  return SHOT_ERROR_COPY[err?.code] || payErrorText(err);
}

function shotUrl(mealId, reportId) {
  return `/api/meals/${encodeURIComponent(mealId)}/transfer-screenshots/${encodeURIComponent(reportId)}`;
}

function shotFor(snap, reportId) {
  return (snap?.transfer_screenshots || []).find(s => s.report_id === reportId) || null;
}

function shotImageUrl(mealId, shot) {
  return `${shotUrl(mealId, shot.report_id)}?v=${encodeURIComponent(shot.version)}`;
}

function shotDataUrl(image) {
  return `data:${image.content_type};base64,${image.data}`;
}

function pendingReport(snap, reportId) {
  return (snap?.pending_transfers || []).find(t => t.report_id === reportId && t.status === 'pending') || null;
}

// Bank screenshots are tall with small text: keep the original size while lower JPEG quality
// still fits, and only then make it smaller.
function prepareShot(file) {
  return redrawImage(file, {
    maxBytes: SHOT_MAX_BYTES, fit: (w, h) => Math.min(4096 / Math.max(w, h), 1440 / Math.min(w, h)),
    attempts: 5, shrink: 0.8, encodings: [['image/png'], ['image/jpeg', 0.9], ['image/jpeg', 0.8], ['image/jpeg', 0.7]],
  });
}

// One file input outside #app, so a redraw while the picker is open cannot detach it.
function chooseShotFile(onFile) {
  let input = document.getElementById('shot-file-input');
  if (!input) {
    input = document.createElement('input');
    input.type = 'file';
    input.id = 'shot-file-input';
    input.accept = 'image/png,image/jpeg,image/webp';
    input.hidden = true;
    input.setAttribute('aria-label', 'Transfer screenshot');
    document.body.appendChild(input);
  }
  input.value = '';
  input.onchange = () => {
    input.onchange = null;
    const file = input.files?.[0];
    if (file) onFile(file);
  };
  input.click();
}

// Prepare a chosen file into ``draft.image``, redrawing around it. ``focusId`` gets focus after.
async function loadShotInto(draft, file, isCurrent, focusId) {
  draft.busy = 'image';
  draft.error = '';
  if (isCurrent()) updateMealUI();
  try {
    draft.image = await prepareShot(file);
  } catch (err) {
    draft.error = shotErrorText(err);
  }
  draft.busy = false;
  if (isCurrent()) {
    updateMealUI();
    document.getElementById(focusId)?.focus();
  }
}

function dropTransferDrafts() {
  closeShot();
  state.transferForm = null;
  state.shotEdit = null;
}

function transferFormFor(snap) {
  const form = state.transferForm;
  return form && form.mealId === snap.meal_id && form.seat === state.currentUserId ? form : null;
}

function renderShotField(form, receiverName) {
  const off = form.busy ? 'disabled' : '';
  const who = receiverName ? `<bdi>${escapeHtml(receiverName)}</bdi>` : 'the person you paid';
  return `
    <div class="shot-field">
      <div class="shot-field-label">Transfer screenshot (optional)</div>
      <p class="pay-help">It helps ${who} find your payment. Crop out your balance and anything else you don't want to share. Only ${who} and you can see it.</p>
      ${form.image ? `<img class="shot-preview" src="${escapeHtml(shotDataUrl(form.image))}" alt="Your transfer screenshot" />
        <p class="pay-help">Check that the time and reference number are easy to read.</p>` : ''}
      <div class="pay-to-actions">
        <button type="button" class="btn btn-secondary" id="xfer-shot-choose-btn" ${off}>${form.image ? 'Replace screenshot' : 'Add screenshot'}</button>
        ${form.image ? `<button type="button" class="btn btn-secondary" id="xfer-shot-remove-btn" ${off}>Remove screenshot</button>` : ''}
      </div>
    </div>
  `;
}

// The "Report Sent Reimbursement" form. Everything typed lives in state.transferForm.
function renderTransferForm(snap, creditors) {
  const form = transferFormFor(snap);
  const toggle = `
    <button type="button" id="toggle-custom-diner-transfer-btn" class="btn btn-secondary btn-sm" aria-expanded="${form ? 'true' : 'false'}" style="font-size: 0.75rem; padding: 3px 10px;">
      Paid another amount?
    </button>`;
  if (!form) return `<div style="margin-top: 8px;">${toggle}</div>`;
  // Someone chosen who is no longer owed money: ask again, and drop the picture meant for them.
  if (form.receiver && !creditors.some(c => c.participant_id === form.receiver) && !form.busy) {
    form.receiver = '';
    form.image = null;
    form.error = 'The person you chose is no longer owed money. Choose who you paid.';
  }
  const known = creditors.some(c => c.participant_id === form.receiver);
  // Never fall back to someone the sender did not choose.
  const options = (known ? '' : '<option value="" selected>Choose who you paid</option>') + creditors.map(c =>
    `<option value="${escapeHtml(c.participant_id)}" ${c.participant_id === form.receiver ? 'selected' : ''}>${escapeHtml(c.name)} (receives ${formatSen(c.outstanding_net_balance_sen)})</option>`
  ).join('');
  const receiverName = known ? creditors.find(c => c.participant_id === form.receiver).name : '';
  const off = form.busy ? 'disabled' : '';
  return `
    <div style="margin-top: 8px;">
      ${toggle}
      <div id="diner-report-transfer-form" class="xfer-form" style="margin-top: 8px; padding: 10px 12px; background: rgba(0, 0, 0, 0.25); border: 1px solid rgba(239, 68, 68, 0.3); border-radius: 6px;">
        <div style="font-weight: 600; font-size: 0.88rem; margin-bottom: 6px; color: #fca5a5;">
          Report Sent Reimbursement
        </div>
        <div style="font-size: 0.78rem; color: var(--text-dim); margin-bottom: 8px;">
          Report a reimbursement you've transferred. The recipient will be notified to confirm they received the funds before balances update.
        </div>
        <div style="margin-bottom: 8px;">
          <label for="diner-xfer-receiver-select" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 2px;">Recipient (Creditor):</label>
          <select id="diner-xfer-receiver-select" class="form-input" style="width: 100%;" ${off}>
            ${options}
          </select>
        </div>
        <div style="margin-bottom: 8px;">
          <label for="diner-xfer-amount-input" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 2px;">Amount (RM):</label>
          <input type="text" id="diner-xfer-amount-input" class="form-input" placeholder="e.g. 15.00" inputmode="decimal" autocomplete="off" value="${escapeHtml(form.amount)}" style="width: 100%; font-size: 0.95rem; font-weight: 600;" ${off} />
        </div>
        <div style="margin-bottom: 10px;">
          <label for="diner-xfer-note-input" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 2px;">Reference / Note (Optional):</label>
          <input type="text" id="diner-xfer-note-input" class="form-input" placeholder="e.g. DuitNow reference or cash handed" value="${escapeHtml(form.note)}" style="width: 100%; font-size: 0.85rem;" ${off} />
        </div>
        ${known ? countedWarning(snap, { sender_id: form.seat, receiver_id: form.receiver }, 'Report') : ''}
        ${renderShotField(form, receiverName)}
        <p class="pay-form-error" id="xfer-form-error" role="alert">${escapeHtml(form.error)}</p>
        <div style="display: flex; gap: 8px; margin-top: 10px;">
          <button type="button" id="submit-diner-transfer-btn" class="btn btn-primary btn-sm" style="flex: 1;" ${off}>
            ${form.busy === 'image' ? 'Preparing image…' : form.busy ? 'Submitting…' : 'Submit Sent Payment Report'}
          </button>
          <button type="button" id="cancel-diner-transfer-form-btn" class="btn btn-secondary btn-sm" ${off}>
            Cancel
          </button>
        </div>
      </div>
    </div>
  `;
}

// Under the pending list: the sender manages the image, the receiver can open it.
function renderShotPanels(snap, pendingTransfers) {
  const me = state.currentUserId;
  const panels = pendingTransfers.map(t => {
    const shot = shotFor(snap, t.report_id);
    const id = escapeHtml(t.report_id);
    if (t.receiver_id === me) {
      if (!shot) return '';
      return `
        <div class="shot-panel" data-report="${id}">
          <div class="shot-panel-title"><bdi>${escapeHtml(t.sender_name)}</bdi> attached a transfer screenshot for ${formatSen(t.amount_sen)}.</div>
          <div class="pay-to-actions">
            <button type="button" class="btn btn-secondary shot-view-btn" id="shot-view-${id}" data-report="${id}">View transfer screenshot</button>
          </div>
          <p class="pay-help">It is not proof of payment. ${SHOT_HINT}</p>
        </div>`;
    }
    if (t.sender_id !== me) return '';
    const edit = state.shotEdit?.mealId === snap.meal_id && state.shotEdit.seat === me && state.shotEdit.reportId === t.report_id
      ? state.shotEdit : null;
    const title = `<div class="shot-panel-title">Transfer screenshot for ${formatSen(t.amount_sen)} to <bdi>${escapeHtml(t.receiver_name)}</bdi></div>`;
    if (edit) {
      const off = edit.busy ? 'disabled' : '';
      return `
        <div class="shot-panel" data-report="${id}">
          ${title}
          ${edit.image ? `<img class="shot-preview" src="${escapeHtml(shotDataUrl(edit.image))}" alt="The screenshot you chose" />
            <p class="pay-help">Check that the time and reference number are easy to read, and that your balance is cropped out.</p>` : ''}
          <p class="pay-form-error" role="alert">${escapeHtml(edit.error)}</p>
          <div class="pay-to-actions">
            ${edit.image ? `<button type="button" class="btn btn-primary" id="shot-save-btn" data-report="${id}" ${off}>${edit.busy === 'saving' ? 'Attaching…' : 'Attach screenshot'}</button>` : ''}
            <button type="button" class="btn btn-secondary" id="shot-choose-btn" data-report="${id}" ${off}>${edit.busy === 'image' ? 'Preparing image…' : edit.image ? 'Choose another' : 'Choose screenshot'}</button>
            <button type="button" class="btn btn-secondary" id="shot-cancel-btn" ${off}>Cancel</button>
          </div>
        </div>`;
    }
    if (shot) {
      return `
        <div class="shot-panel" data-report="${id}">
          ${title}
          <p class="pay-help">Attached. Only you and <bdi>${escapeHtml(t.receiver_name)}</bdi> can see it. It is deleted when they answer.</p>
          <div class="pay-to-actions">
            <button type="button" class="btn btn-secondary shot-view-btn" id="shot-view-${id}" data-report="${id}">View</button>
            <button type="button" class="btn btn-secondary shot-replace-btn" data-report="${id}">Replace</button>
            <button type="button" class="btn btn-secondary shot-remove-btn" data-report="${id}">Remove</button>
          </div>
        </div>`;
    }
    return `
      <div class="shot-panel" data-report="${id}">
        ${title}
        <p class="pay-help">Optional. It helps <bdi>${escapeHtml(t.receiver_name)}</bdi> find your payment.</p>
        <div class="pay-to-actions">
          <button type="button" class="btn btn-secondary shot-replace-btn" data-report="${id}">Add screenshot</button>
        </div>
      </div>`;
  }).join('');
  return panels ? `<div class="shot-panels">${panels}</div>` : '';
}

function closeShot() {
  document.getElementById('shot-dialog')?.close();
}

// A dialog outside #app, so a snapshot redraw does not close it.
function openShot(snap, report, shot, triggerId) {
  closeShot();
  const mine = report.sender_id === state.currentUserId;
  const src = shotImageUrl(snap.meal_id, shot);
  const dialog = document.createElement('dialog');
  dialog.id = 'shot-dialog';
  dialog.className = 'pay-qr-dialog shot-dialog';
  dialog.dataset.meal = snap.meal_id;
  dialog.dataset.seat = state.currentUserId;
  dialog.dataset.report = report.report_id;
  dialog.dataset.version = shot.version;
  dialog.setAttribute('aria-labelledby', 'shot-title');
  dialog.innerHTML = `
    <h2 id="shot-title">${mine ? `Your screenshot for ${formatSen(report.amount_sen)} to <bdi>${escapeHtml(report.receiver_name)}</bdi>`
      : `Transfer screenshot from <bdi>${escapeHtml(report.sender_name)}</bdi>, ${formatSen(report.amount_sen)}`}</h2>
    <p class="pay-help">${mine ? `This is what ${escapeHtml(report.receiver_name)} sees.` : `It is not proof of payment. ${SHOT_HINT}`}</p>
    <img class="shot-full" src="${escapeHtml(src)}" alt="Transfer screenshot" />
    <p class="pay-form-error" role="alert"></p>
    <div class="pay-to-actions">
      <a class="btn btn-secondary" href="${escapeHtml(src)}" target="_blank" rel="noopener noreferrer">Open full size</a>
      <button type="button" class="btn btn-primary" id="shot-close-btn">Close</button>
    </div>
  `;
  dialog.querySelector('img').addEventListener('error', (e) => {
    e.currentTarget.hidden = true;
    dialog.querySelector('.pay-form-error').textContent = "The screenshot couldn't be loaded. It may have been removed. Close this and try again.";
  });
  dialog.querySelector('#shot-close-btn').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', (e) => { if (e.target === dialog) dialog.close(); });
  dialog.addEventListener('close', () => {
    dialog.remove();
    document.getElementById(triggerId)?.focus();
  });
  document.body.appendChild(dialog);
  dialog.showModal();
  dialog.querySelector('#shot-close-btn').focus();
}

// Never leave a replaced or withdrawn image on screen, and say why it went.
function noticeShotChanges(prevSnap, snap) {
  const me = snap.current_participant_id;
  const dialog = document.getElementById('shot-dialog');
  if (dialog) {
    const same = dialog.dataset.meal === snap.meal_id && dialog.dataset.seat === me;
    const now = same ? shotFor(snap, dialog.dataset.report) : null;
    if (now?.version !== dialog.dataset.version) {
      dialog.close();
      const report = same ? pendingReport(snap, dialog.dataset.report) : null;
      if (report && report.receiver_id === me) {
        showAlert(now ? `${report.sender_name} changed the transfer screenshot.`
          : `The transfer screenshot from ${report.sender_name} was removed.`, 'conflict');
      }
    }
  }
  const edit = state.shotEdit;
  if (edit && (edit.mealId !== snap.meal_id || edit.seat !== me || !pendingReport(snap, edit.reportId))) state.shotEdit = null;
  if (prevSnap?.meal_id !== snap.meal_id || prevSnap.current_participant_id !== me) return;
  for (const before of prevSnap.transfer_screenshots || []) {
    const report = pendingReport(snap, before.report_id);
    if (!report || report.sender_id !== me || shotFor(snap, before.report_id)) continue;
    if (state.shotRemoving.delete(before.report_id)) continue;
    // Usually because someone new holds one of the two seats. A picture prepared earlier may have
    // been meant for the person who left, so prepared ones go too.
    state.shotEdit = null;
    if (state.transferForm) {
      state.transferForm.image = null;
      // One still being prepared would be put into the old form when ready, so leave that form behind.
      if (state.transferForm.busy === 'image') state.transferForm = { ...state.transferForm, busy: false };
    }
    showAlert(`Your transfer screenshot for ${formatSen(report.amount_sen)} to ${report.receiver_name} is no longer attached, possibly because someone new took a seat in this meal. Add it again only if you are sure ${report.receiver_name} still has their seat.`, 'info');
  }
}

// After a 401: whoever holds the seat now, nothing prepared here is sent on.
function hideTransferScreenshots() {
  dropTransferDrafts();
  if (state.snapshot) state.snapshot.transfer_screenshots = [];
  document.querySelectorAll('.shot-panel, #diner-report-transfer-form').forEach(el => el.remove());
}

async function saveShot(mealId, reportId, image) {
  return apiCall(shotUrl(mealId, reportId), 'POST', image, {}, 60000); // a hung upload must end, so it can be tried again
}

function bindTransferScreenshotEvents(snap) {
  const mealId = snap.meal_id;
  const seat = state.currentUserId;
  const redraw = () => { if (state.mealId === mealId) updateMealUI(); };

  document.querySelectorAll('.shot-view-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const report = pendingReport(snap, btn.dataset.report);
      const shot = shotFor(snap, btn.dataset.report);
      if (report && shot) openShot(snap, report, shot, btn.id);
    });
  });
  document.querySelectorAll('.shot-replace-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const edit = { mealId, seat, reportId: btn.dataset.report, image: null, error: '', busy: false };
      chooseShotFile((file) => {
        state.shotEdit = edit;
        loadShotInto(edit, file, () => state.shotEdit === edit, 'shot-save-btn');
      });
    });
  });
  document.querySelectorAll('.shot-remove-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      if (!confirm('Remove this transfer screenshot?')) return;
      btn.disabled = true;
      state.shotRemoving.add(btn.dataset.report);
      try {
        await apiCall(shotUrl(mealId, btn.dataset.report), 'DELETE');
        showAlert('Transfer screenshot removed.', 'info');
      } catch (err) {
        state.shotRemoving.delete(btn.dataset.report);
        showAlert(shotErrorText(err), 'error');
      }
      await fetchSnapshot(true);
    });
  });

  const edit = state.shotEdit;
  if (edit && document.getElementById('shot-cancel-btn')) {
    const current = () => state.shotEdit === edit;
    document.getElementById('shot-cancel-btn').addEventListener('click', () => {
      state.shotEdit = null;
      redraw();
      document.querySelector(`.shot-panel[data-report="${CSS.escape(edit.reportId)}"] button`)?.focus();
    });
    document.getElementById('shot-choose-btn').addEventListener('click', () => {
      chooseShotFile((file) => loadShotInto(edit, file, current, 'shot-save-btn'));
    });
    document.getElementById('shot-save-btn')?.addEventListener('click', async () => {
      if (edit.busy || !edit.image) return;
      edit.busy = 'saving';
      edit.error = '';
      redraw();
      try {
        await saveShot(edit.mealId, edit.reportId, edit.image);
      } catch (err) {
        edit.busy = false;
        edit.error = shotErrorText(err);
        if (current()) {
          redraw();
          document.getElementById('shot-save-btn')?.focus();
        }
        return;
      }
      if (current()) state.shotEdit = null;
      if (state.mealId !== mealId) return;
      showAlert('Transfer screenshot attached.', 'success');
      await fetchSnapshot(true);
      document.getElementById(`shot-view-${edit.reportId}`)?.focus();
    });
  }
}

// "I've Sent Payment", the toggle, and the report form.
function bindTransferFormEvents(snap) {
  const mealId = snap.meal_id;
  const open = (receiver, amount, again = false) => {
    const now = transferFormFor(snap);
    // An image chosen for one person is never carried over to another, nor from one refused payment to the next.
    if (!now || now.receiver !== receiver || (again && !now.busy && now.again !== amount)) {
      state.transferForm = { mealId, seat: state.currentUserId, receiver, amount, again: again ? amount : null, note: '', image: null, error: '', busy: false };
    }
    updateMealUI();
    const formEl = document.getElementById('diner-report-transfer-form');
    formEl?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    document.getElementById(receiver ? 'diner-xfer-amount-input' : 'diner-xfer-receiver-select')?.focus({ preventScroll: true });
  };
  document.querySelectorAll('.diner-report-sent-btn, .report-again-btn').forEach(btn => {
    btn.addEventListener('click', () => open(btn.getAttribute('data-receiver') || '', btn.getAttribute('data-amount') || '',
      btn.classList.contains('report-again-btn')));
  });
  document.getElementById('toggle-custom-diner-transfer-btn')?.addEventListener('click', () => {
    if (transferFormFor(snap)) {
      state.transferForm = null;
      updateMealUI();
      document.getElementById('toggle-custom-diner-transfer-btn')?.focus();
    } else {
      open('', '');
    }
  });

  const form = transferFormFor(snap);
  if (!form || !document.getElementById('diner-report-transfer-form')) return;
  const current = () => state.transferForm === form;
  const redraw = () => { if (current()) updateMealUI(); };
  for (const [id, key] of [['diner-xfer-amount-input', 'amount'], ['diner-xfer-note-input', 'note']]) {
    const input = document.getElementById(id);
    input.addEventListener('input', () => { form[key] = input.value; });
  }
  const select = document.getElementById('diner-xfer-receiver-select');
  select.addEventListener('change', () => {
    // A screenshot chosen for one person is never sent to another.
    if (form.receiver && select.value !== form.receiver && form.image) {
      form.image = null;
      form.error = 'The screenshot was removed because you changed who you paid. Add the one for this payment.';
    } else {
      form.error = '';
    }
    form.receiver = select.value;
    redraw();
    document.getElementById('diner-xfer-receiver-select')?.focus();
  });
  document.getElementById('cancel-diner-transfer-form-btn').addEventListener('click', () => {
    state.transferForm = null;
    updateMealUI();
    document.getElementById('toggle-custom-diner-transfer-btn')?.focus();
  });
  document.getElementById('xfer-shot-choose-btn').addEventListener('click', () => {
    chooseShotFile((file) => loadShotInto(form, file, current, 'xfer-shot-choose-btn'));
  });
  document.getElementById('xfer-shot-remove-btn')?.addEventListener('click', () => {
    form.image = null;
    redraw();
    document.getElementById('xfer-shot-choose-btn')?.focus();
  });
  document.getElementById('submit-diner-transfer-btn').addEventListener('click', async () => {
    if (form.busy) return;
    const fail = (message, focusId) => {
      form.error = message;
      redraw();
      document.getElementById(focusId)?.focus();
    };
    if (!form.receiver) return fail('Choose who you paid.', 'diner-xfer-receiver-select');
    if (form.receiver === form.seat) return fail('You cannot send reimbursement to yourself.', 'diner-xfer-receiver-select');
    let amountSen;
    try {
      amountSen = parseSen(form.amount, false);
    } catch (err) {
      return fail(err.message || 'Invalid transfer amount.', 'diner-xfer-amount-input');
    }
    if (amountSen <= 0) return fail('Transfer amount must be greater than zero.', 'diner-xfer-amount-input');
    const note = form.note.trim();
    form.busy = true;
    form.error = '';
    redraw();
    let reportId;
    try {
      const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', {
        kind: 'ReportTransfer',
        command_id: `rxfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
        expected_revision: state.snapshot?.meal_id === mealId ? state.snapshot.revision : snap.revision,
        sender_id: form.seat,
        receiver_id: form.receiver,
        amount_sen: amountSen,
        note: note || null,
      });
      reportId = res.report_id;
    } catch (err) {
      form.busy = false;
      if (err.code === 'revision_conflict') fetchSnapshot(true);
      return fail(err.code === 'revision_conflict' ? 'Something in the meal just changed. Check the amount and submit again.'
        : `Could not report it: ${err.code || err.message}`, 'submit-diner-transfer-btn');
    }
    if (current()) state.transferForm = null;
    const image = form.image; // read only now: it is dropped if a seat changed hands meanwhile
    if (image && reportId) {
      try {
        await saveShot(mealId, reportId, image);
      } catch (err) {
        // The report stands; keep the image ready to try again.
        state.shotEdit = { mealId, seat: form.seat, reportId, image, busy: false,
          error: `Payment reported, but the screenshot was not attached. ${shotErrorText(err)}` };
      }
    }
    if (state.mealId !== mealId) return;
    showAlert(state.shotEdit?.reportId === reportId ? 'Reimbursement reported. The screenshot still needs attaching.'
      : 'Reimbursement reported! Recipient can now confirm receipt ✓', state.shotEdit?.reportId === reportId ? 'conflict' : 'success');
    await fetchSnapshot(true);
  });
}

/** What this person still has to pay, per receiver. Money already reported is taken off the debt, also when the
    suggestions meanwhile name somebody else: nobody may be asked to send it twice. */
function myPayments(snap) {
  const me = state.currentUserId || snap.current_participant_id;
  const lines = (snap.settlement?.suggested_transfers || []).filter(t => t.sender_id === me)
    .map(t => ({ receiver_id: t.receiver_id, amount_sen: t.amount_sen, waiting: [] }));
  for (const report of (snap.pending_transfers || []).filter(p => p.status === 'pending' && p.sender_id === me)) {
    let line = lines.find(l => l.receiver_id === report.receiver_id);
    if (!line) lines.push(line = { receiver_id: report.receiver_id, amount_sen: 0, waiting: [] });
    line.waiting.push(report);
  }
  const total = (list) => list.reduce((sum, p) => sum + p.amount_sen, 0);
  const balance = snap.settlement?.outstanding_net_balances.find(b => b.participant_id === me)?.outstanding_net_balance_sen || 0;
  let left = Math.max(0, -balance - total(lines.flatMap(l => l.waiting)));
  for (const line of lines) {
    line.left_sen = Math.min(left, Math.max(0, line.amount_sen - total(line.waiting)));
    left -= line.left_sen;
  }
  return lines;
}

/** Payments of this person that were refused or taken back and that nothing newer answers yet. A newer report or
    record answers the refusal of the same amount, else the smallest larger one (part of it is counted already),
    else the latest ones that it is enough for. A report counts from when it was made: one sent before the refusal is about other money. */
function refusedPayments(snap) {
  const me = state.currentUserId || snap.current_participant_id;
  const balance = snap.settlement?.outstanding_net_balances.find(b => b.participant_id === me);
  if (!balance || balance.outstanding_net_balance_sen >= 0) return [];
  const reports = (snap.pending_transfers || []).filter(p => p.sender_id === me);
  const transfers = (snap.transfers || []).filter(t => t.sender_id === me);
  const reported = new Set(reports.map(p => p.transfer_id).filter(Boolean));
  let open = [
    ...reports.filter(p => p.status === 'declined').map(p => ({ ...p, id: p.report_id, at: p.resolved_at, by: p.resolved_by, reason: p.rejection_reason })),
    ...transfers.filter(t => t.status === 'reversed').map(t => ({ ...t, id: t.transfer_id, at: t.reversed_at, by: t.reversed_by, reason: t.reversal_reason, reversed: true })),
  ].sort((a, b) => b.at - a.at);
  const claims = [...reports.filter(p => p.status !== 'cancelled'), ...transfers.filter(t => !reported.has(t.transfer_id))]
    .sort((a, b) => a.created_at - b.created_at);
  for (const claim of claims) {
    const about = open.filter(r => r.receiver_id === claim.receiver_id && r.at < claim.created_at);
    const closest = about.filter(r => r.amount_sen >= claim.amount_sen).sort((a, b) => a.amount_sen - b.amount_sen)[0];
    const answered = closest ? [closest] : [];
    let rest = closest ? 0 : claim.amount_sen;
    for (const r of about) {
      if (r.amount_sen > rest) continue;
      answered.push(r);
      rest -= r.amount_sen;
    }
    open = open.filter(r => !answered.includes(r));
  }
  return open;
}

function settlementName(snap, id) {
  return snap.settlement?.outstanding_net_balances.find(b => b.participant_id === id)?.name
    || snap.participants?.find(p => p.id === id)?.name || id;
}

/** Plain text, for the card, the alert and the QR viewer. It says what somebody marked, not that money is missing. */
function refusedText(snap, r) {
  const amount = formatSen(r.amount_sen);
  const to = settlementName(snap, r.receiver_id);
  const by = r.by === state.currentUserId ? 'You' : settlementName(snap, r.by);
  return r.reversed ? `Your ${amount} to ${to} no longer counts. ${by} reversed it.`
    : `${by} marked your ${amount}${r.by === r.receiver_id ? '' : ` to ${to}`} as not received.`;
}

// Whoever refused it knows why. Somebody who took back their own payment has to ask the receiver.
function refusedAsk(snap, r) {
  return settlementName(snap, r.by === state.currentUserId ? r.receiver_id : r.by);
}

function renderRefusedPayments(snap) {
  return refusedPayments(snap).map(r => {
    const keys = { sender_id: r.sender_id, receiver_id: r.receiver_id };
    const again = Math.min(r.amount_sen, leftToPay(snap, keys));
    return `
      <div class="refused-payment">
        <strong>✕ ${escapeHtml(refusedText(snap, r))}</strong>
        <p>${r.reason ? `Reason: <bdi>${escapeHtml(r.reason)}</bdi>` : 'No reason was given.'}</p>
        <p><strong>Don't send it again yet.</strong> Check your banking app and ask ${escapeHtml(refusedAsk(snap, r))} first.</p>
        ${countedWarning(snap, keys, 'Report it again')}
        ${again > 0 ? `<button type="button" class="btn btn-secondary btn-sm report-again-btn"
                data-receiver="${escapeHtml(r.receiver_id)}" data-amount="${(again / 100).toFixed(2)}">Report it again</button>` : ''}
      </div>`;
  }).join('');
}

/** A refusal that just arrived is said aloud, and a QR code opened before it is closed: its amount grew by money that may be on its way. */
function noticeRefusals(prevSnap, snap) {
  if (prevSnap?.meal_id !== snap.meal_id || prevSnap.current_participant_id !== snap.current_participant_id) return;
  const known = new Set(refusedPayments(prevSnap).map(r => r.id));
  const now = refusedPayments(snap).filter(r => !known.has(r.id));
  if (!now.length) return;
  closePayQr(); // whoever it is for: a refusal by one person can also raise what another one is still to get
  showAlert(`${now.map(r => refusedText(snap, r)).join(' ')} Don't send it again yet.`, 'conflict');
}

// "I've Sent Payment", or what is already waiting. Another payment can still be reported with "Paid another amount?".
function renderSentPayment(line, receiverName) {
  const { waiting } = line;
  if (waiting.length) {
    return `
      <div class="sent-payment-waiting">
        <strong>⏳ ${amountList(waiting)} reported. Waiting for ${escapeHtml(receiverName)}.</strong>
        <p>Don't send this money again. It counts only after ${escapeHtml(receiverName)} confirms.</p>
        <div class="pay-to-actions">${waiting.map(p => `
          <button type="button" class="btn btn-secondary btn-sm cancel-pending-transfer-btn" data-id="${escapeHtml(p.report_id)}">Cancel this report${waiting.length > 1 ? ` (${formatSen(p.amount_sen)})` : ''}</button>`).join('')}
        </div>
      </div>`;
  }
  return `
    <button type="button" class="btn btn-primary btn-sm diner-report-sent-btn"
            data-receiver="${escapeHtml(line.receiver_id)}"
            data-amount="${(line.left_sen / 100).toFixed(2)}"
            style="margin: 8px 0;">
      💸 I've Sent Payment
    </button>`;
}

// Why part of a share has nobody to pay back yet: the restaurant itself is not fully paid. Money already reported is not open.
function renderUnpaidBill(snap, participantId, oweSen) {
  const unpaid = snap.settlement.unfunded_blocker_sen;
  const total = (list) => list.reduce((sum, p) => sum + p.amount_sen, 0);
  const covered = myPayments(snap).reduce((sum, line) => sum + line.left_sen + total(line.waiting), 0);
  const open = oweSen - covered;
  if (!(unpaid > 0) || open <= 0) return '';
  const share = covered ? `Another ${formatSen(open)} of your share is still open.`
    : open === finalShares(snap).get(participantId) ? `Your share is ${formatSen(open)}.` : `${formatSen(open)} of your share is still open.`;
  const reports = (snap.pending_contributions || []).filter(p => p.status === 'pending');
  const own = total(reports.filter(p => p.participant_id === participantId));
  const next = own
    ? `Your ${formatSen(own)} payment to the restaurant is waiting for the organizer. Don't pay ${own < open ? 'that part' : 'it'} again.`
    : reports.length
      ? 'A payment to the restaurant is waiting for the organizer. If it covers your share too, this page then shows whom to pay back.'
      : `${snap.funding.total_contributed_sen > 0 ? `${formatSen(unpaid)} of the restaurant bill isn't paid yet.` : 'Nobody has paid the restaurant yet.'} When someone pays your share for you, this page shows whom to pay back.`;
  return `<p class="open-share-note" id="unpaid-bill-note">${share} ${next}</p>`;
}

// One receiver this person still pays or has a report waiting with. `named`: the row above already says who pays whom.
function renderMyPayment(snap, line, receiverName, named = false) {
  const waiting = line.waiting.length > 0;
  if (!waiting && !line.left_sen) return '';
  const refused = refusedPayments(snap).some(r => r.receiver_id === line.receiver_id);
  const label = refused ? (waiting ? 'You still owe' : 'You owe') : waiting ? 'Still to pay' : '👉 Pay';
  return `
    ${waiting ? renderSentPayment(line, receiverName) : ''}
    ${line.left_sen && (!named || line.left_sen !== line.amount_sen) ? `<div class="my-payment-left">${label} <strong>${escapeHtml(receiverName)}</strong>: <span class="my-payment-amount">${formatSen(line.left_sen)}</span></div>` : ''}
    ${line.left_sen ? renderPayTo(snap, line.receiver_id, receiverName) : ''}
    ${renderWatchedNotice(snap, line, !refused && line.left_sen === line.amount_sen)}
    ${waiting || refused ? '' : renderSentPayment(line, receiverName)}
  `;
}

function renderPeerSettlementCard(snap) {
  const settle = snap.settlement;
  if (!settle) return '';

  const currentUserId = state.currentUserId || snap.current_participant_id;
  const isSettled = settle.is_settled;
  const unfundedBlocker = settle.unfunded_blocker_sen;
  const suggestedTransfers = settle.suggested_transfers || [];
  const transfers = snap.transfers || [];
  const outstandingList = settle.outstanding_net_balances || [];
  const pendingTransfers = (snap.pending_transfers || []).filter(t => t.status === 'pending');
  const myLines = myPayments(snap);
  const refusedHtml = renderRefusedPayments(snap);
  const resolvedTransfers = (snap.pending_transfers || []).filter(t => t.status === 'declined' || t.status === 'cancelled');

  // Debtors and Creditors for reimbursement dropdowns
  const debtors = outstandingList.filter(b => b.outstanding_net_balance_sen < 0);
  const creditors = outstandingList.filter(b => b.outstanding_net_balance_sen > 0);

  // Status badge
  let statusBadgeHtml = '';
  if (isSettled) {
    statusBadgeHtml = `<span class="badge" id="settlement-status-badge" style="background: rgba(16, 185, 129, 0.2); color: #6ee7b7; border: 1px solid #10b981; font-weight: 600;">✓ All Debts Settled</span>`;
  } else {
    statusBadgeHtml = `<span class="badge" id="settlement-status-badge" style="background: rgba(245, 158, 11, 0.2); color: #f59e0b; border: 1px solid #f59e0b; font-weight: 600;">Reimbursements Pending</span>`;
  }

  // Outstanding net balances table rows
  const balanceRows = outstandingList.map(b => {
    const isCreditor = b.outstanding_net_balance_sen > 0;
    const isDebtor = b.outstanding_net_balance_sen < 0;

    const outFormatted = isCreditor
      ? `+${formatSen(b.outstanding_net_balance_sen)}`
      : (isDebtor ? `-${formatSen(-b.outstanding_net_balance_sen)}` : `RM 0.00`);
    const outColor = isCreditor ? '#10b981' : (isDebtor ? '#f87171' : 'var(--text-muted)');
    const statusBadge = isCreditor
      ? `<span class="badge" style="background: rgba(16, 185, 129, 0.15); color: #6ee7b7; font-size: 0.72rem;">To Recover</span>`
      : (isDebtor ? `<span class="badge" style="background: rgba(239, 68, 68, 0.15); color: #fca5a5; font-size: 0.72rem;">Still Owes</span>`
                 : `<span class="badge" style="background: rgba(148, 163, 184, 0.15); color: #cbd5e1; font-size: 0.72rem;">Settled ✓</span>`);
    const inactiveNote = !b.is_active ? ` <small style="color: var(--text-rose);">(Inactive)</small>` : '';

    return `
      <tr>
        <td><strong>${escapeHtml(b.name)}</strong>${inactiveNote}</td>
        <td class="amount">${formatSen(b.base_net_balance_sen)}</td>
        <td class="amount" style="color: #93c5fd;">${formatSen(b.confirmed_sent_sen)}</td>
        <td class="amount" style="color: #a78bfa;">${formatSen(b.confirmed_received_sen)}</td>
        <td class="amount" style="color: ${outColor}; font-weight: 700;">${outFormatted}</td>
        <td style="text-align: right;">${statusBadge}</td>
      </tr>
    `;
  }).join('');

  // Suggested Transfers HTML
  let suggestionsHtml = '';
  if (isSettled) {
    suggestionsHtml = `
      <div style="background: rgba(16, 185, 129, 0.1); border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 8px; padding: 12px; margin-top: 10px; color: #6ee7b7; text-align: center;">
        <strong>🎉 All Accounts Balanced!</strong><br/>
        <span style="font-size: 0.85rem;">Every participant has fully settled their share of the meal.</span>
      </div>
    `;
  } else if (suggestedTransfers.length === 0) {
    suggestionsHtml = `
      <p style="color: var(--text-dim); font-size: 0.85rem; font-style: italic; margin-top: 0.5rem;">
        No peer transfer suggestions available.
        ${unfundedBlocker > 0 ? `Outstanding ${formatSen(unfundedBlocker)} must be contributed directly to the restaurant bill.` : ''}
      </p>
    `;
  } else {
    const cards = suggestedTransfers.map(st => {
      const sender = outstandingList.find(b => b.participant_id === st.sender_id);
      const receiver = outstandingList.find(b => b.participant_id === st.receiver_id);
      const sName = sender ? sender.name : st.sender_id;
      const rName = receiver ? receiver.name : st.receiver_id;

      let actionBtns = '';
      if (snap.is_organizer) {
        actionBtns += `
          <button type="button" class="btn btn-secondary btn-sm prefill-transfer-btn"
                  data-sender="${escapeHtml(st.sender_id)}"
                  data-receiver="${escapeHtml(st.receiver_id)}"
                  data-amount="${(st.amount_sen / 100).toFixed(2)}"
                  style="font-size: 0.75rem; padding: 3px 10px; margin-left: auto;">
            Use Suggestion
          </button>
        `;
      }
      // Diners have this in their own card above.
      const mine = snap.is_organizer ? myLines.find(l => l.receiver_id === st.receiver_id && st.sender_id === currentUserId) : null;
      if (mine) {
        actionBtns += renderMyPayment(snap, mine, rName, true);
      }

      return `
        <div class="card" style="margin-bottom: 8px; padding: 10px 14px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; background: var(--surface-secondary);">
          <div style="display: flex; align-items: center; gap: 10px; font-size: 0.95rem;">
            <span style="font-weight: 700; color: #fca5a5;">${escapeHtml(sName)}</span>
            <span style="color: var(--text-muted); font-size: 0.85rem;">pays</span>
            <span style="font-weight: 700; color: #6ee7b7;">${escapeHtml(rName)}</span>
            <span style="font-size: 1.05rem; font-weight: 700; color: var(--text-main); margin-left: 6px;">${formatSen(st.amount_sen)}</span>
          </div>
          ${actionBtns}
        </div>
      `;
    }).join('');

    suggestionsHtml = `
      <div style="margin-top: 0.75rem;">
        ${cards}
      </div>
    `;
  }

  // Unfunded blocker warning
  let unfundedWarningHtml = '';
  if (unfundedBlocker > 0) {
    unfundedWarningHtml = `
      <div style="background: rgba(245, 158, 11, 0.1); border: 1px solid rgba(245, 158, 11, 0.3); border-radius: 8px; padding: 10px 14px; margin-bottom: 12px; font-size: 0.85rem; color: #f59e0b;">
        <strong>⚠️ Unfunded Restaurant Bill (${formatSen(unfundedBlocker)})</strong><br/>
        The restaurant bill is not fully funded. Suggested peer transfers only settle up to the fronted restaurant amounts. The remaining balance represents an outstanding restaurant obligation.
      </div>
    `;
  }

  // Pending reimbursements HTML
  let pendingTransfersHtml = '';
  if (pendingTransfers.length > 0) {
    const rows = pendingTransfers.map(t => {
      const timeStr = new Date(t.created_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
      const isRecipient = currentUserId === t.receiver_id;
      const isSender = currentUserId === t.sender_id;

      let actionHtml = '';
      if (isRecipient) {
        actionHtml = `
          <button type="button" class="btn btn-sm btn-answer-yes confirm-pending-transfer-btn"
                  data-id="${escapeHtml(t.report_id)}"
                  data-sender="${escapeHtml(t.sender_name)}"
                  data-amount="${formatSen(t.amount_sen)}">
            ✓ Confirm Received
          </button>
          <button type="button" class="btn btn-sm btn-secondary btn-answer-no decline-pending-transfer-btn"
                  data-id="${escapeHtml(t.report_id)}"
                  data-sender="${escapeHtml(t.sender_name)}">
            ✕ Not Received
          </button>
          <div class="shot-hint">${SHOT_HINT}</div>
        `;
      } else if (isSender) {
        actionHtml = `
          <span class="badge pending-badge">Awaiting ${escapeHtml(t.receiver_name)}</span>
          <button type="button" class="btn btn-sm btn-secondary btn-answer-no cancel-pending-transfer-btn"
                  data-id="${escapeHtml(t.report_id)}">
            Cancel
          </button>
        `;
      } else if (snap.is_organizer) {
        actionHtml = `
          <span class="badge pending-badge">Awaiting ${escapeHtml(t.receiver_name)}</span>
          <button type="button" class="btn btn-sm btn-secondary btn-answer-no decline-pending-transfer-btn"
                  data-id="${escapeHtml(t.report_id)}"
                  data-sender="${escapeHtml(t.sender_name)}">
            ✕ Decline
          </button>
        `;
      } else {
        actionHtml = `<span class="badge pending-badge">Awaiting ${escapeHtml(t.receiver_name)}</span>`;
      }

      return `
        <li class="pending-report">
          <div class="pending-report-what">
            <strong>${escapeHtml(t.sender_name)}</strong> → <strong>${escapeHtml(t.receiver_name)}</strong>
            <span class="pending-report-amount">${formatSen(t.amount_sen)}</span>
            <div class="pending-report-meta">${t.note ? `${escapeHtml(t.note)} · ` : ''}${timeStr}</div>
          </div>
          <div class="pending-report-actions">${actionHtml}</div>
        </li>
      `;
    }).join('');

    pendingTransfersHtml = `
      <div style="margin-bottom: 1.5rem; padding: 0.85rem; background: rgba(245, 158, 11, 0.06); border: 1px solid rgba(245, 158, 11, 0.25); border-radius: 8px;">
        <div style="font-weight: 600; font-size: 0.92rem; color: #f59e0b; margin-bottom: 4px;">
          ⏳ Pending Reimbursement Confirmations (${pendingTransfers.length})
        </div>
        <div style="font-size: 0.78rem; color: var(--text-muted); margin-bottom: 0.5rem;">
          Awaiting recipient confirmation. Balances update once confirmed.
        </div>
        ${pendingWarnings(snap, pendingTransfers.filter(t => t.receiver_id === currentUserId),
          t => ({ sender_id: t.sender_id, receiver_id: t.receiver_id }), t => t.sender_name)}
        <ul class="pending-reports">${rows}</ul>
        ${renderShotPanels(snap, pendingTransfers)}
      </div>
    `;
  }

  // Resolved (declined or cancelled) transfers HTML
  let resolvedTransfersHtml = '';
  if (resolvedTransfers.length > 0) {
    const rows = resolvedTransfers.map(t => {
      const isDeclined = t.status === 'declined';
      const statusBadge = isDeclined
        ? `<span class="badge" style="background: rgba(239, 68, 68, 0.15); color: #fca5a5; font-size: 0.72rem;">Declined / Not Received</span>`
        : `<span class="badge" style="background: rgba(148, 163, 184, 0.15); color: #cbd5e1; font-size: 0.72rem;">Cancelled</span>`;
      const reasonStr = t.rejection_reason ? ` (${escapeHtml(t.rejection_reason)})` : '';
      return `
        <li style="margin-bottom: 4px;">
          <strong>${escapeHtml(t.sender_name)}</strong> → <strong>${escapeHtml(t.receiver_name)}</strong> (${formatSen(t.amount_sen)}): ${statusBadge}${reasonStr}
        </li>
      `;
    }).join('');
    resolvedTransfersHtml = `
      <details style="margin-top: 0.75rem; font-size: 0.8rem; color: var(--text-muted);">
        <summary style="cursor: pointer;">Declined or Cancelled Reimbursement Reports (${resolvedTransfers.length})</summary>
        <ul style="margin-top: 0.4rem; padding-left: 1.2rem;">
          ${rows}
        </ul>
      </details>
    `;
  }

  // Transfer history ledger
  let ledgerHtml = '';
  if (transfers.length === 0) {
    ledgerHtml = `<p style="color: var(--text-dim); font-size: 0.85rem; font-style: italic; margin-top: 0.5rem;">No peer reimbursements recorded yet.</p>`;
  } else {
    const transferRows = transfers.map(t => {
      const isReversed = t.status === 'reversed';
      const rowStyle = isReversed ? 'color: var(--text-muted); text-decoration: line-through;' : '';
      const sObj = outstandingList.find(b => b.participant_id === t.sender_id);
      const rObj = outstandingList.find(b => b.participant_id === t.receiver_id);
      const sName = sObj ? sObj.name : t.sender_id;
      const rName = rObj ? rObj.name : t.receiver_id;
      const timeStr = new Date(t.created_at * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

      let actionHtml = '';
      if (!isReversed && snap.is_organizer) {
        actionHtml = `
          <button type="button" class="btn btn-secondary btn-sm reverse-transfer-btn"
                  data-id="${escapeHtml(t.transfer_id)}"
                  data-desc="${escapeHtml(sName)} → ${escapeHtml(rName)}"
                  data-amount="${formatSen(t.amount_sen)}"
                  style="color: var(--text-rose);">
            ↩ Reverse
          </button>
        `;
      } else if (isReversed) {
        actionHtml = `<small style="color: var(--text-rose);">Reversed${t.reversal_reason ? `: ${escapeHtml(t.reversal_reason)}` : ''}</small>`;
      }

      let attributionHtml = '';
      if (t.reported_by_name && t.confirmed_by_name) {
        attributionHtml = `<div style="font-size: 0.72rem; color: var(--text-dim); margin-top: 2px;">Reported by ${escapeHtml(t.reported_by_name)}, confirmed by ${escapeHtml(t.confirmed_by_name)}</div>`;
      } else {
        attributionHtml = `<div style="font-size: 0.72rem; color: var(--text-dim); margin-top: 2px;">Recorded directly by Organizer</div>`;
      }

      return `
        <tr style="${rowStyle}">
          <td>
            <strong>${escapeHtml(sName)}</strong> → <strong>${escapeHtml(rName)}</strong>
            ${attributionHtml}
          </td>
          <td class="amount" style="font-weight: 600;">${formatSen(t.amount_sen)}</td>
          <td style="font-size: 0.82rem; color: var(--text-muted);">${t.note ? escapeHtml(t.note) : '—'}</td>
          <td style="font-size: 0.78rem; color: var(--text-dim);">${timeStr}</td>
          <td style="text-align: right; text-decoration: none;">${actionHtml}</td>
        </tr>
      `;
    }).join('');

    ledgerHtml = `
      <div style="overflow-x: auto; margin-top: 0.5rem;">
        <table class="breakdown-table" style="font-size: 0.85rem;">
          <thead>
            <tr>
              <th>Transfer</th>
              <th style="text-align: right;">Amount</th>
              <th>Note</th>
              <th>Time</th>
              <th style="text-align: right;">Action</th>
            </tr>
          </thead>
          <tbody>
            ${transferRows}
          </tbody>
        </table>
      </div>
    `;
  }

  // Record transfer form (organizer only)
  let recordFormHtml = '';
  if (snap.is_organizer && !isSettled && debtors.length > 0 && creditors.length > 0) {
    const senderOptions = debtors.map(d =>
      `<option value="${escapeHtml(d.participant_id)}">${escapeHtml(d.name)} (owes ${formatSen(-d.outstanding_net_balance_sen)})</option>`
    ).join('');
    const receiverOptions = creditors.map(c =>
      `<option value="${escapeHtml(c.participant_id)}">${escapeHtml(c.name)} (receives ${formatSen(c.outstanding_net_balance_sen)})</option>`
    ).join('');

    recordFormHtml = `
      <div class="card" id="record-transfer-form" style="margin-top: 1.5rem; padding: 1rem; border-left: 3px solid var(--accent-indigo);">
        <div id="record-transfer-heading" class="card-title workflow-section-heading" tabindex="-1" style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.75rem; color: var(--text-main);">
          Record Confirmed Peer Reimbursement
        </div>
        <div id="prefill-transfer-banner" class="prefill-transfer-banner" role="status" aria-live="polite" style="display: none;"></div>
        <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px;">
          <div>
            <label for="transfer-sender-select" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 4px;">Payer (Debtor):</label>
            <select id="transfer-sender-select" class="form-input" style="width: 100%;">
              ${senderOptions}
            </select>
          </div>
          <div>
            <label for="transfer-receiver-select" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 4px;">Recipient (Creditor):</label>
            <select id="transfer-receiver-select" class="form-input" style="width: 100%;">
              ${receiverOptions}
            </select>
          </div>
        </div>
        <div style="margin-bottom: 10px;">
          <label for="transfer-amount-input" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 4px;">Amount (RM):</label>
          <input type="text" id="transfer-amount-input" class="form-input" placeholder="e.g. 15.00" inputmode="decimal" autocomplete="off" style="width: 100%; font-size: 1rem; font-weight: 600;" />
        </div>
        <div style="margin-bottom: 12px;">
          <label for="transfer-note-input" style="font-size: 0.8rem; color: var(--text-muted); display: block; margin-bottom: 4px;">Reference / Note (Optional):</label>
          <input type="text" id="transfer-note-input" class="form-input" placeholder="e.g. DuitNow reference or cash at table" style="width: 100%;" />
        </div>
        <button type="button" id="record-transfer-btn" class="btn btn-primary" style="width: 100%;">
          Record Confirmed Reimbursement
        </button>
        <div style="margin-top: 8px; font-size: 0.75rem; color: var(--text-dim); line-height: 1.4;">
          Manual recording without external bank transfer.
        </div>
      </div>
    `;
  }

  // An organizer who owes reports it like any diner, so the person paid still confirms. They have no
  // personal card, so the form goes under the suggested transfers, where "I've Sent Payment" is.
  let organizerReportFormHtml = '';
  if (snap.is_organizer && debtors.some(d => d.participant_id === currentUserId)
      && (creditors.length > 0 || transferFormFor(snap))) {
    // A report can wait for somebody the suggestions no longer name.
    organizerReportFormHtml = refusedHtml
      + myLines.filter(l => !l.amount_sen).map(l => renderMyPayment(snap, l, l.waiting[0].receiver_name)).join('')
      + renderTransferForm(snap, creditors);
  }

  // Diner personalized settlement summary card
  let dinerPersonalCardHtml = '';
  if (!snap.is_organizer) {
    const myRec = outstandingList.find(b => b.participant_id === currentUserId);
    if (myRec) {
      const myNet = myRec.outstanding_net_balance_sen;
      if (myNet < 0) {
        // Debtor
        const oweSen = -myNet;
        const transferLines = myLines.filter(l => l.waiting.length || l.left_sen).map(line => {
          const rName = outstandingList.find(b => b.participant_id === line.receiver_id)?.name || line.receiver_id;
          return `
            <div style="display: flex; justify-content: space-between; align-items: center; padding: 6px 0; border-bottom: 1px dashed rgba(255, 255, 255, 0.08); flex-wrap: wrap; gap: 6px;">
              ${renderMyPayment(snap, line, rName)}
            </div>
          `;
        }).join('');

        // Before anyone paid the restaurant there is nobody to pay back, so nothing to report either.
        const canReport = creditors.length > 0 || transferFormFor(snap);
        const dinerXferFormHtml = canReport ? renderTransferForm(snap, creditors) : '';
        const demoHtml = state.paymentSimulations.get(currentUserId)?.state === 'AUTHORIZED' && snap.payment_simulation_enabled
          ? '<p class="open-share-note" id="kaipay-demo-not-paid">The KaiPay demo didn\'t pay this. Your real share is still open.</p>' : '';

        dinerPersonalCardHtml = `
          <div class="card" id="diner-personal-settlement-card" style="margin-bottom: 12px; padding: 12px 14px; background: rgba(239, 68, 68, 0.07); border: 1px solid rgba(239, 68, 68, 0.3); border-radius: 8px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; flex-wrap: wrap; gap: 6px;">
              <span style="font-weight: 700; color: #fca5a5;">💰 Your Settlement Action</span>
              <span class="badge" style="background: rgba(239, 68, 68, 0.2); color: #fca5a5;">You Owe ${formatSen(oweSen)}</span>
            </div>
            ${demoHtml}
            ${refusedHtml}
            ${transferLines ? `<div style="margin: 6px 0;">${transferLines}</div>` : ''}
            ${renderUnpaidBill(snap, currentUserId, oweSen)}
            ${dinerXferFormHtml}
            ${transferLines.includes('diner-report-sent-btn') ? `<div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 8px; padding-top: 6px; border-top: 1px solid rgba(239, 68, 68, 0.15);">
              Send payment to the recipient, then tap <strong>I've Sent Payment</strong>.
            </div>` : ''}
          </div>
        `;
      } else if (myNet > 0) {
        // Creditor
        const recoverSen = myNet;
        const incomingTransfers = suggestedTransfers.filter(st => st.receiver_id === currentUserId);
        const incomingLines = incomingTransfers.map(st => {
          const sndObj = outstandingList.find(b => b.participant_id === st.sender_id);
          const sName = sndObj ? sndObj.name : st.sender_id;
          return `<div style="padding: 4px 0; font-weight: 600; color: var(--text-main);">👉 <strong>${escapeHtml(sName)}</strong> pays you: <span style="color: #6ee7b7; font-size: 1.05rem;">${formatSen(st.amount_sen)}</span></div>`;
        }).join('');

        dinerPersonalCardHtml = `
          <div class="card" id="diner-personal-settlement-card" style="margin-bottom: 12px; padding: 12px 14px; background: rgba(16, 185, 129, 0.07); border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 8px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; flex-wrap: wrap; gap: 6px;">
              <span style="font-weight: 700; color: #6ee7b7;">💰 Your Reimbursement Summary</span>
              <span class="badge" style="background: rgba(16, 185, 129, 0.2); color: #6ee7b7;">To Recover ${formatSen(recoverSen)}</span>
            </div>
            ${incomingLines ? `<div style="margin: 6px 0;">${incomingLines}</div>` : ''}
            <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 6px; padding-top: 6px; border-top: 1px solid rgba(16, 185, 129, 0.15);">
              Tap <strong>Confirm Received</strong> once payment arrives in your bank/wallet.
            </div>
          </div>
        `;
      } else {
        // Settled
        dinerPersonalCardHtml = `
          <div class="card" id="diner-personal-settlement-card" style="margin-bottom: 12px; padding: 12px 14px; background: rgba(16, 185, 129, 0.07); border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 8px; text-align: center;">
            <span style="font-weight: 700; color: #6ee7b7; font-size: 0.95rem;">🎉 You're All Settled!</span>
            <div style="font-size: 0.82rem; color: var(--text-muted); margin-top: 2px;">Your share of this meal is fully balanced. No further action needed.</div>
          </div>
        `;
      }
    }
  }

  return `
    <div class="card" id="peer-settlement-card" style="margin-top: 1.5rem;">
      <div style="display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 0.75rem; flex-wrap: wrap; gap: 8px;">
        <div>
          <div style="font-weight: 700; font-size: 1.15rem; color: var(--text-main);">
            Peer Settlements & Reimbursements
          </div>
          <div style="font-size: 0.85rem; color: var(--text-muted); margin-top: 2px;">
            Suggested transfers to balance everyone's fair share.
          </div>
        </div>
        ${statusBadgeHtml}
      </div>

      <!-- Collaborative Settlement Notice -->
      <div class="settlement-attestation-notice" style="background: rgba(99, 102, 241, 0.08); border: 1px solid rgba(99, 102, 241, 0.25); border-radius: var(--radius-md); padding: 8px 12px; margin-bottom: 12px; font-size: 0.8rem; color: var(--text-muted); line-height: 1.4;">
        ℹ️ <strong>Collaborative Settlement Tracking:</strong> Transfer money directly via your banking or e-wallet app, then confirm receipt here. SettleTable does not execute or independently verify bank, card, or e-wallet transactions.
      </div>

      ${dinerPersonalCardHtml}

      ${renderMyPaymentDetails(snap, outstandingList.find(b => b.participant_id === currentUserId)?.outstanding_net_balance_sen || 0)}

      <!-- Pending Reimbursements Section -->
      ${pendingTransfersHtml}

      ${renderPaymentWatch(snap)}

      ${unfundedWarningHtml}

      <!-- Suggested Transfers -->
      <div style="margin-bottom: 1.5rem;">
        <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: var(--text-main);">
          Suggested Peer Transfers
        </div>
        ${suggestionsHtml}
        ${organizerReportFormHtml}
      </div>

      <!-- Outstanding Balances Table -->
      <div style="margin-bottom: 1.5rem;">
        <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: var(--text-main);">
          Outstanding Balances Reconciliation
        </div>
        <div style="overflow-x: auto;">
          <table class="breakdown-table" style="font-size: 0.85rem;">
            <thead>
              <tr>
                <th>Participant</th>
                <th style="text-align: right;" title="Initial net balance from restaurant bill (Paid to restaurant − Amount consumed)">Base Net (Bill)</th>
                <th style="text-align: right;" title="Total reimbursement paid to other diners">Reimbursed Others</th>
                <th style="text-align: right;" title="Total reimbursement received from other diners">Received from Peers</th>
                <th style="text-align: right;" title="Net outstanding amount still owed or to recover">Still Owed / Recoverable</th>
                <th style="text-align: right;">Status</th>
              </tr>
            </thead>
            <tbody>
              ${balanceRows}
            </tbody>
          </table>
        </div>
      </div>

      ${recordFormHtml}

      <!-- Transfer Ledger -->
      <div style="margin-top: 1.5rem;">
        <div style="font-weight: 600; font-size: 0.95rem; margin-bottom: 0.5rem; color: var(--text-main);">
          Recorded Peer Reimbursements Ledger
        </div>
        ${ledgerHtml}
        ${resolvedTransfersHtml}
      </div>
    </div>
  `;
}

// --- Event Binding ---
function bindEvents(snap) {
  // Emergency Recovery Link Banner Actions
  document.getElementById('copy-emergency-claim-btn')?.addEventListener('click', async () => {
    const input = document.getElementById('emergency-claim-url-input');
    if (input) {
      input.select();
      try {
        await navigator.clipboard.writeText(input.value);
        showAlert('Emergency recovery link copied to clipboard!', 'success');
      } catch {
        showAlert('Please copy the recovery link manually.', 'info');
      }
    }
  });

  document.getElementById('dismiss-emergency-claim-btn')?.addEventListener('click', () => {
    state.emergencyRecoveryUrl = null;
    state.emergencyRecoveryMealId = null;
    document.getElementById('organizer-emergency-banner')?.remove();
  });

  bindPaymentDetailsEvents(snap);

  // --- Receipt Photo Modal & Lifecycle Actions ---
  initReceiptModalEvents();

  const mealId = state.mealId || snap.meal_id;
  const photoUrl = state.localPhotoUrl || (snap.has_receipt_photo ? `/api/meals/${mealId}/receipt/photo` : null);

  const thumbBtn = document.getElementById('receipt-thumb-btn');
  const viewModalBtn = document.getElementById('view-photo-modal-btn');
  if (thumbBtn && photoUrl) {
    thumbBtn.addEventListener('click', (e) => openReceiptModal(photoUrl, e.currentTarget));
    thumbBtn.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openReceiptModal(photoUrl, e.currentTarget);
      }
    });
  }
  if (viewModalBtn && photoUrl) {
    viewModalBtn.addEventListener('click', (e) => openReceiptModal(photoUrl, e.currentTarget));
  }

  const ocrThumbBtn = document.getElementById('ocr-source-thumb-btn');
  const ocrZoomBtn = document.getElementById('ocr-source-zoom-btn');
  if (ocrThumbBtn && photoUrl) {
    ocrThumbBtn.addEventListener('click', (e) => openReceiptModal(photoUrl, e.currentTarget));
    ocrThumbBtn.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openReceiptModal(photoUrl, e.currentTarget);
      }
    });
  }
  if (ocrZoomBtn && photoUrl) {
    ocrZoomBtn.addEventListener('click', (e) => openReceiptModal(photoUrl, e.currentTarget));
  }

  const finThumbBtn = document.getElementById('finalized-receipt-thumb-btn');
  const finViewBtn = document.getElementById('view-finalized-photo-btn');
  if (finThumbBtn) {
    const finUrl = `/api/meals/${mealId}/receipt/photo`;
    finThumbBtn.addEventListener('click', (e) => openReceiptModal(finUrl, e.currentTarget));
    finThumbBtn.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        openReceiptModal(finUrl, e.currentTarget);
      }
    });
  }
  if (finViewBtn) {
    const finUrl = `/api/meals/${mealId}/receipt/photo`;
    finViewBtn.addEventListener('click', (e) => openReceiptModal(finUrl, e.currentTarget));
  }

  const replaceBtn = document.getElementById('replace-photo-btn');
  const replaceInput = document.getElementById('replace-photo-input');
  if (replaceBtn && replaceInput) {
    replaceBtn.addEventListener('click', () => {
      replaceInput.click();
    });
    replaceInput.addEventListener('change', async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      if (file.size > 5 * 1024 * 1024) {
        showAlert('Receipt image exceeds 5MB limit. Please upload a smaller photo.', 'error');
        replaceInput.value = '';
        return;
      }
      const allowedMimes = ['image/jpeg', 'image/png', 'image/webp'];
      const mimeType = file.type || 'image/jpeg';
      if (!allowedMimes.includes(mimeType)) {
        showAlert('Unsupported image format. Please upload JPEG, PNG, or WebP.', 'error');
        replaceInput.value = '';
        return;
      }
      replaceBtn.disabled = true;
      try {
        const res = await fetch(`/api/meals/${mealId}/receipt/photo`, {
          method: 'POST',
          headers: {
            'Content-Type': mimeType,
            'X-SettleTable-Action': '1',
          },
          body: file,
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw { status: res.status, code: data?.error, message: data?.error };
        }
        if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
          URL.revokeObjectURL(state.localPhotoUrl);
        }
        state.localPhotoUrl = URL.createObjectURL(file);
        showAlert('Receipt photo replaced successfully.', 'success');
        await fetchSnapshot(true);
      } catch (err) {
        handleApiError(err);
      } finally {
        replaceBtn.disabled = false;
        replaceInput.value = '';
      }
    });
  }

  const deletePhotoBtn = document.getElementById('delete-photo-btn');
  if (deletePhotoBtn) {
    deletePhotoBtn.addEventListener('click', async () => {
      if (!confirm('Are you sure you want to remove the stored receipt photo? This action cannot be undone.')) {
        return;
      }
      deletePhotoBtn.disabled = true;
      try {
        await apiCall(`/api/meals/${mealId}/receipt/photo`, 'DELETE');
        if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
          URL.revokeObjectURL(state.localPhotoUrl);
        }
        state.localPhotoUrl = null;
        showAlert('Receipt photo removed.', 'info');
        await fetchSnapshot(true);
      } catch (err) {
        deletePhotoBtn.disabled = false;
        handleApiError(err);
      }
    });
  }

  document.querySelectorAll('[data-simulation-action]').forEach(button => {
    const { participantId, simulationAction } = button.dataset;
    button.addEventListener('click', () => (simulationAction === 'pay' ? openKaiPay(participantId)
      : requestSimulation(participantId, simulationAction === 'initiate')));
  });
  document.querySelectorAll('[data-checkout-demo-action]').forEach(button => {
    button.addEventListener('click', () => requestCheckoutDemo(button.dataset.checkoutDemoAction === 'request'
      ? {senderId: button.dataset.senderId, amountSen: Number(button.dataset.amountSen),
         ...(button.dataset.paySen !== undefined ? {paySen: Number(button.dataset.paySen)} : {})} : null));
  });
  // 1. Add Item Form
  document.querySelectorAll('[data-action="service-all-items"], [data-action="service-fixed-items"]').forEach(button => {
    button.addEventListener('click', async () => {
      const adjustment = button.getAttribute('data-adjustment');
      const receipt = snap.receipt;
      if (!receipt || !receipt.items.length) return;
      const mode = button.getAttribute('data-action') === 'service-all-items' ? 'all_items' : 'fixed_items';
      const submittedSelection = [...document.querySelectorAll('.service-scope-item')]
        .filter(el => el.dataset.adjustment === adjustment).map(el => [el.value, el.checked]);
      const selected = mode === 'all_items' ? receipt.items.map(i => i.id)
        : [...document.querySelectorAll('.service-scope-item')].filter(el => el.dataset.adjustment === adjustment && el.checked).map(el => el.value);
      if (!selected.length) {
        showAlert('Select at least one eligible item for the service charge.', 'error');
        return;
      }
      const adjustments = receipt.adjustments.map(a => a.id === adjustment
        ? { ...a, scope_mode: mode, eligible_item_ids: selected }
        : a);
      button.disabled = true;
      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${snap.meal_id}/apply`, 'POST', {
          kind: 'ReplaceReceipt', command_id: `scope-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          expected_revision: snap.revision, expected_financial_revision: snap.financial_revision,
          receipt: { ...receipt, adjustments },
        });
        state.mutationActive = false;
        const currentDetails = Array.from(document.querySelectorAll('details[data-service-scope]'))
          .find(el => el.dataset.serviceScope === adjustment);
        if (currentDetails) {
          const currentInputs = [...currentDetails.querySelectorAll('.service-scope-item')];
          if (currentInputs.length === submittedSelection.length && currentInputs.every((input, index) =>
            input.value === submittedSelection[index][0] && input.checked === submittedSelection[index][1])) {
            currentDetails.open = false;
            for (const input of currentInputs) {
              input.checked = selected.includes(input.value);
              input.defaultChecked = input.checked;
            }
          }
        }
        await fetchSnapshot(true);
        showAlert('Service charge scope updated. Review the receipt again before finalizing.', 'success');
      } catch (err) {
        handleApiError(err);
      } finally {
        state.mutationActive = false;
        button.disabled = false;
      }
    });
  });
  const addItemForm = document.getElementById('add-item-form');
  if (addItemForm) {
    const newItemQtyInput = document.getElementById('new-item-qty');
    const newItemQtyDec = document.getElementById('new-item-qty-dec');
    const newItemQtyInc = document.getElementById('new-item-qty-inc');
    if (newItemQtyInput && newItemQtyDec && newItemQtyInc) {
      const syncNewItemDecState = () => {
        const val = parseInt(newItemQtyInput.value, 10);
        const atMin = isNaN(val) || val <= 1;
        newItemQtyDec.disabled = atMin;
        newItemQtyDec.setAttribute('aria-disabled', atMin ? 'true' : 'false');
      };
      newItemQtyDec.addEventListener('click', () => {
        const current = parseInt(newItemQtyInput.value, 10) || 1;
        if (current > 1) {
          newItemQtyInput.value = current - 1;
          newItemQtyInput.dispatchEvent(new Event('input', { bubbles: true }));
          newItemQtyInput.dispatchEvent(new Event('change', { bubbles: true }));
        }
        syncNewItemDecState();
      });
      newItemQtyInc.addEventListener('click', () => {
        const current = parseInt(newItemQtyInput.value, 10) || 1;
        newItemQtyInput.value = current + 1;
        newItemQtyInput.dispatchEvent(new Event('input', { bubbles: true }));
        newItemQtyInput.dispatchEvent(new Event('change', { bubbles: true }));
        syncNewItemDecState();
      });
      newItemQtyInput.addEventListener('input', syncNewItemDecState);
      newItemQtyInput.addEventListener('change', syncNewItemDecState);
      addItemForm.addEventListener('reset', () => {
        setTimeout(syncNewItemDecState, 0);
      });
      syncNewItemDecState();
    }

    addItemForm.addEventListener('submit', async (e) => {
      e.preventDefault();
      const submittedDraft = ['new-item-label', 'new-item-qty', 'new-item-price']
        .map(id => document.getElementById(id).value);
      const label = submittedDraft[0].trim();
      const qty = parseInt(submittedDraft[1], 10);
      if (!label) {
        showAlert('Item name is required', 'error');
        return;
      }
      if (!qty || qty < 1) {
        showAlert('Quantity must be at least 1', 'error');
        return;
      }

      let priceSen;
      try {
        priceSen = parseSen(document.getElementById('new-item-price').value);
        if (priceSen < 0) {
          showAlert('Price must not be negative', 'error');
          return;
        }
      } catch (err) {
        showAlert(err.message, 'error');
        return;
      }

      const currentItems = snap.receipt?.items ? [...snap.receipt.items] : [];
      // Initial empty meals retain the familiar ID. Subsequent corrections use
      // fresh identities because deleted IDs are permanently retired by authority.
      const newItemId = snap.financial_revision === 0 && currentItems.length === 0
        ? 'item-1' : freshReceiptItemId(currentItems, snap.receipt?.adjustments || []);
      currentItems.push({
        id: newItemId,
        label,
        quantity: qty,
        line_sen: priceSen,
      });

      const subtotalSen = currentItems.reduce((acc, it) => acc + (it.line_sen || 0), 0);
      const adjTotal = (snap.receipt?.adjustments || []).reduce((acc, a) => acc + (a.amount_sen || 0), 0);
      const totalSen = subtotalSen + adjTotal;

      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'ReplaceReceipt',
          command_id: `rcpt-${Date.now()}`,
          expected_revision: snap.revision,
          expected_financial_revision: snap.financial_revision,
          receipt: {
            items: currentItems,
            subtotal_sen: subtotalSen,
            total_sen: totalSen,
            adjustments: (snap.receipt?.adjustments || []).map(adj => {
              if (adj.scope_mode === 'all_items') {
                return { ...adj, eligible_item_ids: currentItems.map(i => i.id) };
              }
              return adj;
            }),
            included_tax_sen: snap.receipt?.included_tax_sen || 0,
          }
        });
        state.mutationActive = false;
        const currentForm = document.getElementById('add-item-form');
        const currentDraft = ['new-item-label', 'new-item-qty', 'new-item-price']
          .map(id => document.getElementById(id)?.value);
        if (currentForm && currentDraft.every((value, index) => value === submittedDraft[index])) {
          currentForm.reset();
        }
        await fetchSnapshot(true);
        const addedMsg = priceSen === 0
          ? `Added "${label}" (Complimentary · RM 0.00) ✓`
          : `Added "${label}" (${formatSen(priceSen)}) ✓`;
        showAlert(addedMsg, 'success');
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err);
      } finally {
        state.mutationActive = false;
      }
    });
  }

  // 1a. Edit & Delete Receipt Items
  document.querySelectorAll('.edit-receipt-item-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      const itemId = btn.getAttribute('data-item-id');
      state.editingReceiptItemId = itemId;
      updateMealUI();
      const labelInput = document.getElementById(`edit-item-label-${itemId}`);
      if (labelInput) {
        labelInput.focus();
        labelInput.select();
      }
    });
  });

  document.querySelectorAll('.cancel-edit-item-btn').forEach(btn => {
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      state.editingReceiptItemId = null;
      updateMealUI();
    });
  });

  // Quantity steppers in receipt item edit forms
  document.querySelectorAll('.edit-item-qty-dec').forEach(btn => {
    btn.addEventListener('click', () => {
      const itemId = btn.getAttribute('data-item-id');
      const input = document.getElementById(`edit-item-qty-${itemId}`);
      if (!input) return;
      const cur = parseInt(input.value, 10) || 1;
      if (cur > 1) {
        input.value = cur - 1;
        input.dispatchEvent(new Event('input', { bubbles: true }));
        input.dispatchEvent(new Event('change', { bubbles: true }));
      }
      btn.disabled = (parseInt(input.value, 10) <= 1);
    });
  });

  document.querySelectorAll('.edit-item-qty-inc').forEach(btn => {
    btn.addEventListener('click', () => {
      const itemId = btn.getAttribute('data-item-id');
      const input = document.getElementById(`edit-item-qty-${itemId}`);
      if (!input) return;
      const cur = parseInt(input.value, 10) || 1;
      input.value = cur + 1;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
      const decBtn = document.querySelector(`.edit-item-qty-dec[data-item-id="${itemId}"]`);
      if (decBtn) decBtn.disabled = false;
    });
  });

  document.querySelectorAll('.edit-item-qty').forEach(input => {
    const syncDecState = () => {
      const itemId = input.id.replace('edit-item-qty-', '');
      const decBtn = document.querySelector(`.edit-item-qty-dec[data-item-id="${itemId}"]`);
      if (decBtn) {
        const val = parseInt(input.value, 10) || 1;
        decBtn.disabled = (val <= 1);
      }
    };
    input.addEventListener('input', syncDecState);
    input.addEventListener('change', syncDecState);
  });

  // Submit edit receipt item form
  document.querySelectorAll('.review-item-edit-form').forEach(form => {
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const itemId = form.getAttribute('data-item-id');
      const labelInput = document.getElementById(`edit-item-label-${itemId}`);
      const qtyInput = document.getElementById(`edit-item-qty-${itemId}`);
      const priceInput = document.getElementById(`edit-item-price-${itemId}`);
      if (!labelInput || !qtyInput || !priceInput) return;

      const label = labelInput.value.trim();
      const qty = parseInt(qtyInput.value, 10);
      if (!label) {
        showAlert('Item name is required', 'error');
        labelInput.focus();
        return;
      }
      if (!qty || qty < 1) {
        showAlert('Quantity must be at least 1', 'error');
        qtyInput.focus();
        return;
      }

      let priceSen;
      try {
        priceSen = parseSen(priceInput.value);
        if (priceSen < 0) {
          showAlert('Price must not be negative', 'error');
          priceInput.focus();
          return;
        }
      } catch (err) {
        showAlert(err.message, 'error');
        priceInput.focus();
        return;
      }

      const currentItems = snap.receipt?.items ? [...snap.receipt.items] : [];
      const targetItem = currentItems.find(i => i.id === itemId);
      if (!targetItem) {
        showAlert('Item not found', 'error');
        return;
      }

      const currentQtyNum = ratToNum(targetItem.quantity);
      if (targetItem.label === label && currentQtyNum === qty && targetItem.line_sen === priceSen) {
        state.editingReceiptItemId = null;
        updateMealUI();
        showAlert('No changes made.', 'info');
        return;
      }

      const updatedItems = currentItems.map(it => {
        if (it.id === itemId) {
          return {
            id: it.id,
            label,
            quantity: qty,
            line_sen: priceSen,
          };
        }
        return it;
      });

      const subtotalSen = updatedItems.reduce((acc, it) => acc + (it.line_sen || 0), 0);
      const adjTotal = (snap.receipt?.adjustments || []).reduce((acc, a) => acc + (a.amount_sen || 0), 0);
      const totalSen = subtotalSen + adjTotal;

      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'ReplaceReceipt',
          command_id: `rcpt-edit-${Date.now()}`,
          expected_revision: snap.revision,
          expected_financial_revision: snap.financial_revision,
          receipt: {
            items: updatedItems,
            subtotal_sen: subtotalSen,
            total_sen: totalSen,
            adjustments: (snap.receipt?.adjustments || []).map(adj => {
              if (adj.scope_mode === 'all_items') {
                return { ...adj, eligible_item_ids: updatedItems.map(i => i.id) };
              }
              return adj;
            }),
            included_tax_sen: snap.receipt?.included_tax_sen || 0,
          }
        });
        state.editingReceiptItemId = null;
        state.mutationActive = false;
        await fetchSnapshot(true);
        showAlert(`Updated "${label}" ✓`, 'success');
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err);
      } finally {
        state.mutationActive = false;
      }
    });
  });

  // Delete receipt item
  document.querySelectorAll('.delete-receipt-item-btn').forEach(btn => {
    btn.addEventListener('click', async (e) => {
      e.preventDefault();
      const itemId = btn.getAttribute('data-item-id');
      const currentItems = snap.receipt?.items ? [...snap.receipt.items] : [];
      const targetItem = currentItems.find(i => i.id === itemId);
      if (!targetItem) return;

      const existingClaims = (snap.claims || []).filter(c => c.item_id === itemId);
      if (existingClaims.length > 0) {
        const participantNames = existingClaims.map(c => {
          const p = snap.participants?.find(part => part.id === c.participant_id);
          return p ? p.name : c.participant_id;
        }).join(', ');
        const confirmClear = window.confirm(
          `"${targetItem.label}" is currently allocated to ${participantNames}.\n\nClear allocations and delete this item?`
        );
        if (!confirmClear) return;

        // Clear allocations first
        const stateItem = snap.items?.find(i => i.item_id === itemId);
        const itemRev = stateItem ? stateItem.item_revision : 0;
        state.mutationActive = true;
        try {
          await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
            command_id: `alloc-clear-${Date.now()}`,
            kind: 'SetItemAllocations',
            item_id: itemId,
            allocations: [],
            expected_item_revision: itemRev,
            expected_financial_revision: snap.financial_revision,
          });
          await fetchSnapshot(true);
        } catch (err) {
          state.mutationActive = false;
          handleApiError(err);
          return;
        }
      } else {
        const confirmDel = window.confirm(`Delete receipt item "${targetItem.label}"?`);
        if (!confirmDel) return;
      }

      // Proceed with deleting item using latest snapshot
      const latestSnap = state.snapshot;
      const remainingItems = (latestSnap.receipt?.items || []).filter(i => i.id !== itemId);
      const subtotalSen = remainingItems.reduce((acc, it) => acc + (it.line_sen || 0), 0);

      const remainingClaims = (latestSnap.claims || []).filter(c => c.item_id !== itemId);
      const itemsToRecommit = [];
      for (const it of remainingItems) {
        if (it.line_sen === 0) continue;
        const itClaims = remainingClaims.filter(c => c.item_id === it.id);
        if (itClaims.length > 0) {
          itemsToRecommit.push({
            itemId: it.id,
            allocations: itClaims.map(c => ({ participant_id: c.participant_id, quantity: c.quantity })),
          });
        }
      }

      let updatedAdjustments = [];
      if (remainingItems.length > 0) {
        updatedAdjustments = (latestSnap.receipt?.adjustments || []).map(adj => {
          if (adj.scope_mode === 'all_items') {
            return { ...adj, eligible_item_ids: remainingItems.map(i => i.id) };
          } else {
            return { ...adj, eligible_item_ids: (adj.eligible_item_ids || []).filter(id => id !== itemId) };
          }
        }).filter(adj => adj.eligible_item_ids.length > 0);
      }
      const adjTotal = updatedAdjustments.reduce((acc, a) => acc + (a.amount_sen || 0), 0);
      const totalSen = subtotalSen + adjTotal;

      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'ReplaceReceipt',
          command_id: `rcpt-del-${Date.now()}`,
          expected_revision: latestSnap.revision,
          expected_financial_revision: latestSnap.financial_revision,
          receipt: {
            items: remainingItems,
            subtotal_sen: subtotalSen,
            total_sen: totalSen,
            adjustments: updatedAdjustments,
            included_tax_sen: remainingItems.length > 0 ? (latestSnap.receipt?.included_tax_sen || 0) : 0,
          }
        });
        if (state.editingReceiptItemId === itemId) {
          state.editingReceiptItemId = null;
        }
        await fetchSnapshot(true);
        if (itemsToRecommit.length > 0) {
          await recommitAllocationsForItems(itemsToRecommit);
        }
        state.mutationActive = false;
        showAlert(`Deleted "${targetItem.label}" ✓`, 'success');
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err);
      } finally {
        state.mutationActive = false;
      }
    });
  });

  // 1b. OCR Receipt Scanner Upload
  const ocrBtn = document.getElementById('ocr-upload-btn');
  const ocrInput = document.getElementById('ocr-file-input');
  const ocrSpinner = document.getElementById('ocr-spinner');
  if (ocrBtn && ocrInput) {
    ocrBtn.addEventListener('click', () => ocrInput.click());
    ocrInput.addEventListener('change', async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;

      if (ocrSpinner) ocrSpinner.style.display = 'block';
      ocrBtn.disabled = true;

      let mimeType = file.type;
      if (!mimeType) {
        const lowerName = (file.name || '').toLowerCase();
        if (lowerName.endsWith('.png')) mimeType = 'image/png';
        else if (lowerName.endsWith('.webp')) mimeType = 'image/webp';
        else mimeType = 'image/jpeg';
      }

      if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
        URL.revokeObjectURL(state.localPhotoUrl);
      }
      state.localPhotoUrl = URL.createObjectURL(file);

      try {
        const res = await fetch(`/api/meals/${state.mealId}/ocr/extract`, {
          method: 'POST',
          headers: {
            'Content-Type': mimeType,
            'X-SettleTable-Action': '1',
          },
          body: file,
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw { status: res.status, code: data.error, message: data.error };
        }

        const candidate = data.candidate;
        if (!candidate.items || candidate.items.length === 0) {
          showAlert('No receipt items recognized from photo. Please enter items manually.', 'error');
          return;
        }

        // Stage candidate outside authoritative SQLite state until explicit organizer acceptance
        state.ocrCandidate = candidate;
        updateMealUI();

        if (candidate.route === 'manual_correction' || (candidate.issues && candidate.issues.length > 0)) {
          const detail = candidate.discrepancy_sen
            ? `Charges differ by ${formatSen(Math.abs(candidate.discrepancy_sen))}`
            : 'Review needed';
          showAlert(`⚠️ Scanned ${candidate.items.length} items (${formatSen(candidate.total_sen)}) — ${detail}`, 'conflict', true);
        } else {
          showAlert(`✓ Scanned ${candidate.items.length} items (${formatSen(candidate.total_sen)})`, 'success', true);
        }
      } catch (err) {
        if (state.localPhotoUrl && state.localPhotoUrl.startsWith('blob:')) {
          URL.revokeObjectURL(state.localPhotoUrl);
          state.localPhotoUrl = null;
        }
        state.mutationActive = false;
        if (err.status === 503 || err.code === 'ocr_unavailable') {
          showAlert('Local OCR engine unavailable. Please enter items manually.', 'error');
        } else if (err.status === 413 || err.code === 'payload_too_large') {
          showAlert('Receipt image exceeds 5MB limit. Please upload a smaller photo.', 'error');
        } else {
          handleApiError(err);
        }
      } finally {
        if (ocrSpinner) ocrSpinner.style.display = 'none';
        ocrBtn.disabled = false;
        ocrInput.value = '';
      }
    });
  }

  // 1c. Staged OCR Candidate Edit & Verification Actions
  const syncCandidateInputs = () => {
    if (!state.ocrCandidate) return;
    const cand = state.ocrCandidate;

    // Read items from candidate table
    const itemRows = document.querySelectorAll('.ocr-cand-item-row');
    const items = [];
    itemRows.forEach((row, i) => {
      const labelInput = row.querySelector('.ocr-edit-item-label');
      const qtyInput = row.querySelector('.ocr-edit-item-qty');
      const priceInput = row.querySelector('.ocr-edit-item-price');
      const label = labelInput ? (labelInput.value.trim() || `Item ${i + 1}`) : `Item ${i + 1}`;
      const qty = qtyInput ? Math.max(1, parseInt(qtyInput.value, 10) || 1) : 1;
      let lineSen = null;
      let parseError = false;
      if (priceInput) {
        const raw = priceInput.value.trim();
        if (raw === '') {
          parseError = true;
          lineSen = null;
        } else {
          try {
            lineSen = parseSen(raw);
          } catch {
            parseError = true;
            lineSen = NaN;
          }
        }
      }
      const existingId = (cand.items && cand.items[i]) ? cand.items[i].id : `item-${i + 1}`;
      items.push({ id: existingId, label, quantity: qty, line_sen: lineSen, parse_error: parseError });

      // Update unit price estimate as accessible tooltip on amount input
      const unitSen = (typeof lineSen === 'number' && !isNaN(lineSen) && qty > 0) ? Math.round(lineSen / qty) : null;
      if (priceInput) {
        if (unitSen !== null && qty > 1) {
          priceInput.title = `Estimated unit price: ~${formatSen(unitSen)} each`;
        } else if (unitSen === 0) {
          priceInput.title = 'Complimentary item (RM 0.00)';
        } else {
          priceInput.title = 'Line total';
        }
      }

      // Update minus stepper button state
      const decBtn = row.querySelector('.ocr-qty-dec');
      if (decBtn) {
        decBtn.disabled = qty <= 1;
        decBtn.setAttribute('aria-disabled', qty <= 1 ? 'true' : 'false');
      }
    });

    // Read adjustments from candidate list
    const adjRows = document.querySelectorAll('.ocr-cand-adj-row');
    const adjustments = [];
    adjRows.forEach((row, j) => {
      const labelInput = row.querySelector('.ocr-edit-adj-label');
      const kindSelect = row.querySelector('.ocr-edit-adj-kind');
      const amountInput = row.querySelector('.ocr-edit-adj-amount');
      const label = labelInput ? (labelInput.value.trim() || 'Adjustment') : 'Adjustment';
      const kind = kindSelect ? kindSelect.value : 'service';
      let rawSen = 0;
      if (amountInput) {
        try {
          rawSen = parseSen(amountInput.value, true);
        } catch {
          rawSen = 0;
        }
      }
      let amountSen = rawSen;
      if (kind === 'discount') {
        amountSen = -Math.abs(rawSen);
      } else if (kind === 'service' || kind === 'tax') {
        amountSen = Math.abs(rawSen);
      } else if (kind === 'rounding') {
        if (amountInput && amountInput.value.trim().startsWith('-')) {
          amountSen = -Math.abs(rawSen);
        } else {
          amountSen = Math.abs(rawSen);
        }
      }
      const existingId = (cand.adjustments && cand.adjustments[j]) ? cand.adjustments[j].id : `adj-${j + 1}`;
      const existingRationale = (cand.adjustments && cand.adjustments[j] && cand.adjustments[j].rationale)
        ? cand.adjustments[j].rationale
        : `${label} adjustment`;
      const mode = row.querySelector('.ocr-adj-scope')?.value === 'all_items' ? 'all_items' : 'fixed_items';
      const eligible = mode === 'all_items' ? items.map(it => it.id)
        : [...row.querySelectorAll('.ocr-scope-item:checked')].map(el => el.value);
      adjustments.push({
        id: existingId,
        label,
        kind,
        amount_sen: amountSen,
        eligible_item_ids: eligible,
        rationale: existingRationale,
        scope_mode: mode,
      });
    });

    // Read included tax
    const incTaxInput = document.getElementById('ocr-edit-included-tax');
    let incTaxSen = 0;
    if (incTaxInput) {
      try {
        incTaxSen = parseSen(incTaxInput.value);
      } catch {
        incTaxSen = 0;
      }
    }

    const subtotalSen = items.reduce((acc, it) => acc + (typeof it.line_sen === 'number' && !isNaN(it.line_sen) && it.line_sen >= 0 ? it.line_sen : 0), 0);
    const adjTotalSen = adjustments.reduce((acc, a) => acc + (a.amount_sen || 0), 0);
    const totalSen = subtotalSen + adjTotalSen;

    cand.items = items;
    cand.adjustments = adjustments;
    cand.included_tax_sen = incTaxSen;
    cand.subtotal_sen = subtotalSen;
    cand.total_sen = totalSen;

    const subtotalValEl = document.getElementById('ocr-cand-subtotal-val');
    const totalValEl = document.getElementById('ocr-cand-total-val');
    if (subtotalValEl) subtotalValEl.textContent = formatSen(subtotalSen);
    if (totalValEl) totalValEl.textContent = formatSen(totalSen);
  };

  if (state.ocrCandidate) {
    document.querySelectorAll('.ocr-adj-scope, .ocr-scope-item').forEach(el => {
      el.addEventListener('change', () => { syncCandidateInputs(); updateMealUI(); });
    });
    document.querySelectorAll('.ocr-edit-item-label, .ocr-edit-item-qty, .ocr-edit-item-price, .ocr-edit-adj-label, .ocr-edit-adj-kind, .ocr-edit-adj-amount, #ocr-edit-included-tax').forEach(el => {
      el.addEventListener('input', syncCandidateInputs);
      el.addEventListener('change', syncCandidateInputs);
    });

    // Stepper Decrement Button
    document.querySelectorAll('.ocr-qty-dec').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = btn.getAttribute('data-idx');
        const input = document.getElementById(`ocr-item-qty-${idx}`);
        if (input) {
          let val = parseInt(input.value, 10) || 1;
          if (val > 1) {
            val -= 1;
            input.value = val;
            btn.disabled = val <= 1;
            btn.setAttribute('aria-disabled', val <= 1 ? 'true' : 'false');
            syncCandidateInputs();
          }
        }
      });
    });

    // Stepper Increment Button
    document.querySelectorAll('.ocr-qty-inc').forEach(btn => {
      btn.addEventListener('click', () => {
        const idx = btn.getAttribute('data-idx');
        const input = document.getElementById(`ocr-item-qty-${idx}`);
        if (input) {
          let val = parseInt(input.value, 10) || 1;
          val += 1;
          input.value = val;
          const decBtn = document.querySelector(`.ocr-qty-dec[data-idx="${idx}"]`);
          if (decBtn) {
            decBtn.disabled = false;
            decBtn.setAttribute('aria-disabled', 'false');
          }
          syncCandidateInputs();
        }
      });
    });

    // Stepper Numeric Input Blur Sanitization
    document.querySelectorAll('.ocr-edit-item-qty').forEach(input => {
      input.addEventListener('blur', () => {
        let val = parseInt(input.value, 10);
        if (isNaN(val) || val < 1) {
          val = 1;
          input.value = 1;
        }
        const idx = input.getAttribute('data-idx');
        const decBtn = document.querySelector(`.ocr-qty-dec[data-idx="${idx}"]`);
        if (decBtn) {
          decBtn.disabled = val <= 1;
          decBtn.setAttribute('aria-disabled', val <= 1 ? 'true' : 'false');
        }
        syncCandidateInputs();
      });
    });

    // Category Selector change: auto-suggest default label if untouched
    document.querySelectorAll('.ocr-edit-adj-kind').forEach(select => {
      select.addEventListener('change', () => {
        const idx = select.getAttribute('data-adj-idx');
        const labelInput = document.getElementById(`ocr-adj-label-${idx}`);
        if (labelInput) {
          const currentLabel = labelInput.value.trim();
          const defaultLabels = ['Service Charge', 'SST Tax', 'SST / Tax', 'Discount', 'Rounding Adjustment', 'Adjustment'];
          if (defaultLabels.includes(currentLabel) || currentLabel === '') {
            const kindDefaults = {
              service: 'Service Charge',
              tax: 'SST Tax',
              discount: 'Discount',
              rounding: 'Rounding Adjustment',
            };
            labelInput.value = kindDefaults[select.value] || 'Adjustment';
          }
        }
        syncCandidateInputs();
      });
    });

    document.getElementById('ocr-add-item-btn')?.addEventListener('click', () => {
      syncCandidateInputs();
      const items = state.ocrCandidate.items || [];
      items.push({
        id: freshReceiptItemId(items, state.ocrCandidate.adjustments || []),
        label: `Item ${items.length + 1}`,
        quantity: 1,
        line_sen: 1000,
      });
      state.ocrCandidate.items = items;
      state.ocrCandidate.subtotal_sen = items.reduce((s, i) => s + (i.line_sen || 0), 0);
      state.ocrCandidate.total_sen = state.ocrCandidate.subtotal_sen + (state.ocrCandidate.adjustments || []).reduce((s, a) => s + (a.amount_sen || 0), 0);
      updateMealUI();
    });

    document.querySelectorAll('.ocr-del-item-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        syncCandidateInputs();
        const idx = parseInt(btn.getAttribute('data-idx'), 10);
        if (state.ocrCandidate.items && state.ocrCandidate.items.length > 1) {
          state.ocrCandidate.items.splice(idx, 1);
          state.ocrCandidate.subtotal_sen = state.ocrCandidate.items.reduce((s, i) => s + (i.line_sen || 0), 0);
          state.ocrCandidate.total_sen = state.ocrCandidate.subtotal_sen + (state.ocrCandidate.adjustments || []).reduce((s, a) => s + (a.amount_sen || 0), 0);
          updateMealUI();
        } else {
          showAlert('Candidate must have at least one receipt item.', 'conflict');
        }
      });
    });

    document.getElementById('ocr-add-adj-btn')?.addEventListener('click', () => {
      syncCandidateInputs();
      const adjs = state.ocrCandidate.adjustments || [];
      const allItemIds = (state.ocrCandidate.items || []).map(it => it.id);
      adjs.push({
        id: `adj-${adjs.length + 1}`,
        label: 'Service Charge',
        kind: 'service',
        amount_sen: 100,
        eligible_item_ids: allItemIds,
      });
      state.ocrCandidate.adjustments = adjs;
      state.ocrCandidate.total_sen = (state.ocrCandidate.subtotal_sen || 0) + adjs.reduce((s, a) => s + (a.amount_sen || 0), 0);
      updateMealUI();
    });

    document.querySelectorAll('.ocr-del-adj-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        syncCandidateInputs();
        const idx = parseInt(btn.getAttribute('data-adj-idx'), 10);
        if (state.ocrCandidate.adjustments) {
          state.ocrCandidate.adjustments.splice(idx, 1);
          state.ocrCandidate.total_sen = (state.ocrCandidate.subtotal_sen || 0) + state.ocrCandidate.adjustments.reduce((s, a) => s + (a.amount_sen || 0), 0);
          updateMealUI();
        }
      });
    });
  }

  const ocrAcceptBtn = document.getElementById('ocr-accept-btn');
  const ocrDiscardBtn = document.getElementById('ocr-discard-btn');
  if (ocrAcceptBtn && state.ocrCandidate) {
    ocrAcceptBtn.addEventListener('click', async () => {
      syncCandidateInputs();
      const candidate = state.ocrCandidate;
      if (!candidate) return;

      if (!candidate.items || candidate.items.length === 0) {
        showAlert('Candidate must have at least one receipt item.', 'error');
        return;
      }

      for (const it of candidate.items) {
        if (!it.label || it.line_sen === null || isNaN(it.line_sen) || it.line_sen < 0) {
          showAlert(`Item "${it.label || 'Unnamed'}" must have a valid name and non-negative price (RM 0.00 or greater)`, 'error');
          return;
        }
      }

      const allItemIds = candidate.items.map(i => i.id);
      const itemIdSet = new Set(allItemIds);
      const cleanAdjustments = (candidate.adjustments || []).map((adj, idx) => {
        const filteredEligible = (adj.eligible_item_ids || []).filter(id => itemIdSet.has(id));
        const finalEligible = adj.scope_mode === 'all_items' ? allItemIds : filteredEligible;
        const fallbackRationale = `${adj.label || adj.kind || 'Receipt'} adjustment`;
        return {
          id: adj.id || `adj-${idx + 1}`,
          label: adj.label || adj.kind || 'Adjustment',
          kind: adj.kind || 'rounding',
          amount_sen: adj.amount_sen,
          eligible_item_ids: finalEligible,
          rationale: (adj.rationale && adj.rationale.trim()) ? adj.rationale.trim() : fallbackRationale,
          scope_mode: adj.scope_mode || null,
        };
      });
      if (cleanAdjustments.some(adj => adj.eligible_item_ids.length === 0)) {
        showAlert('An adjustment has no eligible items. Remove or correct the adjustment before applying the receipt.', 'error');
        return;
      }

      ocrAcceptBtn.disabled = true;
      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'ReplaceReceipt',
          command_id: `ocr-rcpt-${Date.now()}`,
          expected_revision: snap.revision,
          expected_financial_revision: snap.financial_revision,
          receipt: {
            items: candidate.items,
            subtotal_sen: candidate.subtotal_sen,
            total_sen: candidate.total_sen,
            adjustments: cleanAdjustments,
            included_tax_sen: candidate.included_tax_sen || 0,
          }
        });
        state.ocrCandidate = null;
        state.mutationActive = false;
        await fetchSnapshot(true);
        showAlert('Scanned receipt accepted and applied to draft. Mandatory human receipt review is still required before finalization.', 'success');
        navigateToWorkflowSection('review-section', 'review-confirm-check');
      } catch (err) {
        state.mutationActive = false;
        ocrAcceptBtn.disabled = false;
        handleApiError(err);
      }
    });
  }
  if (ocrDiscardBtn) {
    ocrDiscardBtn.addEventListener('click', () => {
      state.ocrCandidate = null;
      updateMealUI();
      showAlert('Scanned receipt candidate discarded. Existing receipt unchanged.', 'info');
    });
  }

  // 2. Review Confirmation Checkbox & Button
  const reviewCheck = document.getElementById('review-confirm-check');
  const reviewBtn = document.getElementById('review-submit-btn');
  const reviewWrapper = document.getElementById('review-submit-wrapper');

  if (reviewWrapper) {
    reviewWrapper.addEventListener('click', () => {
      if (state.ocrCandidate) {
        showAlert('Accept or discard the scanned candidate before approving.', 'error');
        navigateToWorkflowSection('ocr-candidate-card', 'ocr-candidate-card');
      } else if (reviewCheck && !reviewCheck.checked) {
        showAlert('Please check "I confirm totals match the physical bill" before approving.', 'error');
        reviewCheck.focus();
      }
    });
  }

  if (reviewCheck && reviewBtn) {
    reviewCheck.addEventListener('change', () => {
      reviewBtn.disabled = !reviewCheck.checked;
      if (reviewWrapper) {
        if (!reviewCheck.checked) {
          reviewWrapper.classList.add('is-disabled');
        } else {
          reviewWrapper.classList.remove('is-disabled');
        }
      }
    });

    reviewBtn.addEventListener('click', async (e) => {
      if (state.ocrCandidate) {
        if (e && e.stopPropagation) e.stopPropagation();
        showAlert('Accept or discard the scanned candidate before approving.', 'error');
        navigateToWorkflowSection('ocr-candidate-card', 'ocr-candidate-card');
        return;
      }
      if (reviewCheck && !reviewCheck.checked) {
        if (e && e.stopPropagation) e.stopPropagation();
        showAlert('Please check "I confirm totals match the physical bill" before approving.', 'error');
        reviewCheck.focus();
        return;
      }
      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'ReviewReceipt',
          command_id: `rev-${Date.now()}`,
          expected_revision: snap.revision,
          expected_financial_revision: snap.financial_revision,
          receipt_digest: snap.receipt_digest,
        });
        state.mutationActive = false;
        await fetchSnapshot(true);
        showAlert('Receipt verified and sealed ✓', 'success');
        navigateAfterReceiptReview();
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err);
      } finally {
        state.mutationActive = false;
      }
    });
  }

  // 3. Issue Invite Buttons
  document.querySelectorAll('.issue-invite-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const partId = btn.getAttribute('data-id');
      try {
        btn.disabled = true;
        btn.textContent = 'Creating...';
        const invRes = await apiCall(`/api/meals/${state.mealId}/invitations`, 'POST', {
          participant_id: partId,
          invite_ttl: 86400,
        });
        if (invRes?.token) {
          const inviteUrl = invRes.invite_url || `${window.location.origin}/#/invite/${invRes.token}`;
          state.issuedTokens[partId] = inviteUrl;
          navigator.clipboard.writeText(inviteUrl).catch(() => {});
          showAlert(`Invite link created & copied for ${partId}!`, 'success');
          await fetchSnapshot(true);
        }
      } catch (err) {
        handleApiError(err);
      }
    });
  });

  // 4. Copy Active Invite Link
  document.querySelectorAll('.copy-invite-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const partId = btn.getAttribute('data-part');
      const cachedUrl = state.issuedTokens[partId];
      if (cachedUrl) {
        navigator.clipboard.writeText(cachedUrl).then(() => {
          showAlert(`Invite link copied to clipboard for ${partId}!`, 'success');
        }).catch(() => {
          showAlert(`Link: ${cachedUrl}`, 'info');
        });
      } else {
        showAlert(`Invite is already active for ${partId}. Raw tokens are not stored across page reloads. If the link was lost, click "Revoke & Reissue".`, 'info');
      }
    });
  });

  // 4-rev. Revoke Active Invite Link
  document.querySelectorAll('.revoke-invite-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const partId = btn.getAttribute('data-part');
      const snap = state.snapshot;
      if (!snap || !snap.meal_id || !partId) return;
      if (!confirm(`Revoke active invitation link for ${partId}? Any unused link will stop working.`)) return;
      btn.disabled = true;
      btn.textContent = 'Revoking...';
      try {
        const cmd = {
          command_id: `rev-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          kind: 'RevokeInvitation',
          participant_id: partId,
          expected_revision: snap.revision,
        };
        await apiCall(`/api/meals/${snap.meal_id}/apply`, 'POST', cmd);
        delete state.issuedTokens[partId];
        showAlert(`Invitation revoked for ${partId}.`, 'info');
        await fetchSnapshot(true);
      } catch (err) {
        btn.disabled = false;
        btn.textContent = 'Revoke';
        handleApiError(err);
      }
    });
  });

  // 4-reis. Revoke & Reissue Lost Invite Link
  document.querySelectorAll('.reissue-invite-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const partId = btn.getAttribute('data-part');
      const snap = state.snapshot;
      if (!snap || !snap.meal_id || !partId) return;
      btn.disabled = true;
      btn.textContent = 'Reissuing...';
      try {
        // Step 1: Revoke existing active invitation
        const cmd = {
          command_id: `rev-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`,
          kind: 'RevokeInvitation',
          participant_id: partId,
          expected_revision: snap.revision,
        };
        await apiCall(`/api/meals/${snap.meal_id}/apply`, 'POST', cmd);

        // Step 2: Issue fresh invitation
        const invRes = await apiCall(`/api/meals/${snap.meal_id}/invitations`, 'POST', {
          participant_id: partId,
          invite_ttl: 86400,
        });

        if (invRes?.token) {
          const inviteUrl = invRes.invite_url || `${window.location.origin}/#/invite/${invRes.token}`;
          state.issuedTokens[partId] = inviteUrl;
          navigator.clipboard.writeText(inviteUrl).then(() => {
            showAlert(`Previous link revoked. New invite link created & copied for ${partId}!`, 'success');
          }).catch(() => {
            showAlert(`New invite link created for ${partId}!`, 'success');
          });
          await fetchSnapshot(true);
        }
      } catch (err) {
        btn.disabled = false;
        btn.textContent = '🔄 Revoke & Reissue';
        handleApiError(err);
      }
    });
  });

  // 4a. Copy General Table Join Link
  const copyGenBtn = document.getElementById('copy-general-join-btn');
  if (copyGenBtn) {
    copyGenBtn.addEventListener('click', () => {
      const mealId = copyGenBtn.getAttribute('data-meal');
      const joinUrl = `${window.location.origin}/join/${mealId}`;
      navigator.clipboard.writeText(joinUrl).then(() => {
        showAlert('General table join link copied to clipboard!', 'success');
        copyGenBtn.textContent = 'Copied! ✓';
        setTimeout(() => { copyGenBtn.textContent = '📋 Copy Join Link'; }, 2000);
      }).catch(() => {
        prompt('Copy this table join link:', joinUrl);
      });
    });
  }

  // 4a-rec. Generate / Copy Emergency Organizer Recovery Link
  const genRecBtn = document.getElementById('gen-recovery-link-btn');
  if (genRecBtn) {
    genRecBtn.addEventListener('click', async () => {
      if (state.recoveryLink) {
        navigator.clipboard.writeText(state.recoveryLink).then(() => {
          showAlert('Organizer emergency recovery link copied to clipboard! Keep it safe.', 'success');
          genRecBtn.textContent = 'Copied! ✓';
          setTimeout(() => { genRecBtn.textContent = '📋 Copy Recovery Link'; }, 2000);
        }).catch(() => {
          prompt('Copy this emergency recovery link:', state.recoveryLink);
        });
        return;
      }

      genRecBtn.disabled = true;
      genRecBtn.textContent = 'Generating...';
      try {
        const res = await apiCall(`/api/meals/${state.mealId}/organizer-claims`, 'POST', {});
        if (res?.ok && res.claim_url) {
          state.recoveryLink = res.claim_url;
          saveRecentMeal({
            meal_id: state.mealId,
            title: state.snapshot?.meal_id || state.mealId,
            role: 'organizer',
            created_at: Date.now(),
          });
          genRecBtn.disabled = false;
          genRecBtn.textContent = 'Copied! ✓';
          navigator.clipboard.writeText(res.claim_url).then(() => {
            showAlert('Emergency recovery link created and copied to clipboard! Bookmark or store it safely.', 'success');
          }).catch(() => {
            prompt('Copy this emergency recovery link:', res.claim_url);
          });
          setTimeout(() => { genRecBtn.textContent = '📋 Copy Recovery Link'; }, 2000);
        }
      } catch (err) {
        genRecBtn.disabled = false;
        genRecBtn.textContent = '🔑 Create Recovery Link';
        showAlert(`Failed to generate recovery link: ${err.message}`, 'error');
      }
    });
  }

  // 4a2. Approve Join Request Buttons
  document.querySelectorAll('.approve-join-req-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reqId = btn.getAttribute('data-req');
      btn.disabled = true;
      btn.textContent = 'Approving...';
      try {
        await apiCall(`/api/meals/${state.mealId}/join-requests/${reqId}/review`, 'POST', { action: 'approve' });
        showAlert('Diner join request approved!', 'success');
        await fetchSnapshot(true);
      } catch (err) {
        handleApiError(err);
      }
    });
  });

  // 4a3. Reject Join Request Buttons
  document.querySelectorAll('.reject-join-req-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reqId = btn.getAttribute('data-req');
      btn.disabled = true;
      btn.textContent = 'Declining...';
      try {
        await apiCall(`/api/meals/${state.mealId}/join-requests/${reqId}/review`, 'POST', { action: 'reject' });
        showAlert('Join request declined.', 'info');
        await fetchSnapshot(true);
      } catch (err) {
        handleApiError(err);
      }
    });
  });

  const activeParts = snap.participants?.filter(p => !snap.inactive_participant_ids?.includes(p.id)) || [];

  // 4b. CONCEPT C: Organizer Item-First Allocation Event Handlers
  if (snap.is_organizer) {
    // 1. Quick Assign (+ Diner)
    document.querySelectorAll('[data-action="hybrid-quick-assign"]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const itemId = btn.getAttribute('data-item');
        const targetPid = btn.getAttribute('data-target');
        const rev = parseInt(btn.getAttribute('data-rev'), 10);
        const item = snap.receipt?.items?.find(i => i.id === itemId);
        if (!item) return;
        if (item.line_sen === 0) {
          showAlert('Complimentary items do not require allocation.', 'info');
          return;
        }

        const claims = snap.claims?.filter(c => c.item_id === itemId) || [];
        const claimedRat = claims.reduce((acc, c) => addFractions(acc, c.quantity), 0);
        const unassignedRat = subtractFractions(item.quantity, claimedRat);
        const unassignedNum = ratToNum(unassignedRat);

        if (unassignedNum <= 0) {
          openItemEditor(itemId);
          showAlert('Item is already fully allocated. Adjust existing portions in Details / Split.', 'info');
          return;
        }

        if (unassignedNum < 1) {
          openItemEditor(itemId);
          showAlert('Item has a fractional remaining portion. Use Details / Split to allocate exact fractions.', 'info');
          return;
        }

        const assignQty = 1;
        const otherClaims = claims
          .filter(c => c.participant_id !== targetPid)
          .map(c => ({ participant_id: c.participant_id, quantity: c.quantity }));
        const newAllocs = [...otherClaims, { participant_id: targetPid, quantity: assignQty }];
        await executeSetItemAllocations(itemId, newAllocs, rev);
      });
    });

    // 2. Open / Toggle Details (Pills & Buttons)
    document.querySelectorAll('[data-action="hybrid-open-details"]').forEach(btn => {
      btn.addEventListener('click', () => {
        const itemId = btn.getAttribute('data-item');
        openItemEditor(itemId, btn);
      });
    });

    document.querySelectorAll('[data-action="hybrid-toggle-details"]').forEach(btn => {
      btn.addEventListener('click', () => {
        const itemId = btn.getAttribute('data-item');
        toggleItemEditor(itemId, btn);
      });
    });

    // 3. Selective Equal Split: Toggle Diner Checkbox
    document.querySelectorAll('[data-action="toggle-split-diner"]').forEach(input => {
      input.addEventListener('change', () => {
        const itemId = input.getAttribute('data-item');
        const targetPid = input.getAttribute('data-target');
        if (!state.selectedSplitDiners.has(itemId)) {
          state.selectedSplitDiners.set(itemId, new Set(activeParts.map(p => p.id)));
        }
        const set = state.selectedSplitDiners.get(itemId);
        if (input.checked) {
          set.add(targetPid);
        } else {
          set.delete(targetPid);
        }
        updateMealUI();
      });
    });

    // 4. Selective Equal Split: Select All & Clear Helpers
    document.querySelectorAll('[data-action="split-select-all"]').forEach(btn => {
      btn.addEventListener('click', () => {
        const itemId = btn.getAttribute('data-item');
        state.selectedSplitDiners.set(itemId, new Set(activeParts.map(p => p.id)));
        updateMealUI();
      });
    });

    document.querySelectorAll('[data-action="split-clear-all"]').forEach(btn => {
      btn.addEventListener('click', () => {
        const itemId = btn.getAttribute('data-item');
        state.selectedSplitDiners.set(itemId, new Set());
        updateMealUI();
      });
    });

    // 5. Apply Selective Equal Split
    document.querySelectorAll('[data-action="apply-equal-split"]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const itemId = btn.getAttribute('data-item');
        const rev = parseInt(btn.getAttribute('data-rev'), 10);
        const item = snap.receipt?.items?.find(i => i.id === itemId);
        if (!item) return;
        if (item.line_sen === 0) {
          showAlert('Complimentary items do not require allocation.', 'info');
          return;
        }

        const set = state.selectedSplitDiners.get(itemId);
        const selectedIds = Array.from(set || []);
        if (selectedIds.length === 0) return;

        const existingClaims = (snap.claims || []).filter(c => c.item_id === itemId);
        if (existingClaims.length > 0) {
          const existingSummary = existingClaims.map(c => {
            const p = activeParts.find(part => part.id === c.participant_id);
            return `${p ? p.name : c.participant_id} (${formatRat(c.quantity)})`;
          }).join(', ');
          const ok = window.confirm(`Replace current allocations on "${item.label}" (${existingSummary}) with equal split among ${selectedIds.length} diners?`);
          if (!ok) return;
        }

        const itemTotalQty = ratToNum(item.quantity);
        const shareRat = makeReducedFraction(itemTotalQty, selectedIds.length);
        const allocations = selectedIds.map(pid => ({ participant_id: pid, quantity: shareRat }));
        await executeSetItemAllocations(itemId, allocations, rev);
      });
    });

    // 6. Stepper (+ / -) in Expanded Editor
    document.querySelectorAll('[data-action="hybrid-step"]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const itemId = btn.getAttribute('data-item');
        const targetPid = btn.getAttribute('data-target');
        const rev = parseInt(btn.getAttribute('data-rev'), 10);
        const step = parseInt(btn.getAttribute('data-step'), 10);

        const claim = (snap.claims || []).find(c => c.item_id === itemId && c.participant_id === targetPid);
        const currentRat = claim ? claim.quantity : 0;
        let newQty;
        if (step > 0) {
          const num = ratToNum(currentRat);
          newQty = Math.floor(num) + 1;
        } else {
          const num = ratToNum(currentRat);
          if (Array.isArray(currentRat)) {
            newQty = Math.floor(num);
          } else {
            newQty = Math.max(0, num - 1);
          }
        }

        const otherClaims = (snap.claims || [])
          .filter(c => c.item_id === itemId && c.participant_id !== targetPid)
          .map(c => ({ participant_id: c.participant_id, quantity: c.quantity }));
        const allocations = [...otherClaims];
        if (newQty > 0) {
          allocations.push({ participant_id: targetPid, quantity: newQty });
        }
        await executeSetItemAllocations(itemId, allocations, rev);
      });
    });

    // 7. Fraction Buttons in Expanded Editor (1/3, 1/2, All, 0)
    document.querySelectorAll('[data-action="hybrid-fraction"]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const itemId = btn.getAttribute('data-item');
        const targetPid = btn.getAttribute('data-target');
        const rev = parseInt(btn.getAttribute('data-rev'), 10);
        const frac = btn.getAttribute('data-frac');
        const item = snap.receipt?.items?.find(i => i.id === itemId);
        if (!item) return;
        if (item.line_sen === 0) {
          showAlert('Complimentary items do not require allocation.', 'info');
          return;
        }

        const otherClaims = (snap.claims || [])
          .filter(c => c.item_id === itemId && c.participant_id !== targetPid)
          .map(c => ({ participant_id: c.participant_id, quantity: c.quantity }));
        const allocations = [...otherClaims];

        if (frac === '1/3') {
          allocations.push({ participant_id: targetPid, quantity: [1, 3] });
        } else if (frac === '1/2') {
          allocations.push({ participant_id: targetPid, quantity: [1, 2] });
        } else if (frac === 'all') {
          const otherSumRat = otherClaims.reduce((acc, c) => addFractions(acc, c.quantity), 0);
          const remRat = subtractFractions(item.quantity, otherSumRat);
          if (ratToNum(remRat) <= 0) {
            showAlert('No unassigned portion remains for this item.', 'info');
            return;
          }
          allocations.push({ participant_id: targetPid, quantity: remRat });
        } else if (frac === '0') {
          // Omitting targetPid unassigns them
        }
        await executeSetItemAllocations(itemId, allocations, rev);
      });
    });

    // 8. Clear All Claims on Item
    document.querySelectorAll('[data-action="hybrid-clear-item"]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const itemId = btn.getAttribute('data-item');
        const rev = parseInt(btn.getAttribute('data-rev'), 10);
        const item = snap.receipt?.items?.find(i => i.id === itemId);
        const label = item ? item.label : 'item';

        const existingClaims = (snap.claims || []).filter(c => c.item_id === itemId);
        if (existingClaims.length === 0) return;

        const ok = window.confirm(`Clear all allocations for "${label}"?`);
        if (!ok) return;

        await executeSetItemAllocations(itemId, [], rev);
      });
    });

    // 9. Close Sheet / Close Details
    document.querySelectorAll('[data-action="close-sheet"]').forEach(el => {
      el.addEventListener('click', () => {
        closeMobileSheet();
      });
    });

    document.querySelectorAll('[data-action="hybrid-close-details"]').forEach(el => {
      el.addEventListener('click', () => {
        const itemId = el.getAttribute('data-item');
        if (itemId) state.expandedHybridItemIds.delete(itemId);
        updateMealUI();
      });
    });

    // 10. Re-confirm Allocations (Individual & All)
    document.querySelectorAll('.reconfirm-item-btn').forEach(btn => {
      btn.addEventListener('click', async (e) => {
        e.preventDefault();
        const itemId = btn.getAttribute('data-item');
        if (itemId) await reconfirmItemAllocations(itemId);
      });
    });

    const reconfirmAllBtn = document.getElementById('reconfirm-all-btn');
    if (reconfirmAllBtn) {
      reconfirmAllBtn.addEventListener('click', async (e) => {
        e.preventDefault();
        await reconfirmAllPendingAllocations();
      });
    }
  }

  // 5. Diner Self-Claiming Adjustments (+ / - / Claim All)
  document.querySelectorAll('.claim-inc-btn, .claim-dec-btn, .claim-all-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const itemId = btn.getAttribute('data-id');
      const item = snap.receipt?.items?.find(i => i.id === itemId);
      if (item && item.line_sen === 0) {
        showAlert('Complimentary items do not require allocation.', 'info');
        return;
      }
      const currentVal = parseFloat(btn.getAttribute('data-current') || '0');
      const targetUserId = btn.getAttribute('data-target') || state.currentUserId;
      const rev = parseInt(btn.getAttribute('data-rev'), 10);
      let targetVal = currentVal;

      if (btn.classList.contains('claim-inc-btn')) {
        targetVal = currentVal + 1;
      } else if (btn.classList.contains('claim-dec-btn')) {
        targetVal = Math.max(0, currentVal - 1);
      } else if (btn.classList.contains('claim-all-btn')) {
        const total = parseFloat(btn.getAttribute('data-total') || '1');
        const unassigned = parseFloat(btn.getAttribute('data-unassigned') || '0');
        if (currentVal === total) {
          targetVal = 0;
        } else if (unassigned > 0) {
          targetVal = currentVal + unassigned;
        } else {
          targetVal = total;
        }
      }

      state.mutationActive = true;
      try {
        const payload = {
          kind: 'SetOwnQuantity',
          command_id: `own-${crypto.randomUUID()}`,
          item_id: itemId,
          quantity: targetVal === 0 ? null : targetVal,
          expected_item_revision: rev,
          expected_financial_revision: snap.financial_revision,
        };

        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', payload);
        state.mutationActive = false;
        await fetchSnapshot(true);
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err, itemId);
      } finally {
        state.mutationActive = false;
      }
    });
  });

  // 6. Finalize Meal
  const finalizeBtn = document.getElementById('finalize-btn');
  const finalizeWrapper = document.getElementById('finalize-btn-wrapper');

  if (finalizeWrapper) {
    finalizeWrapper.addEventListener('click', () => {
      const btn = document.getElementById('finalize-btn');
      if (!btn || !btn.disabled) return;
      showFinalizeBlockedReason(state.snapshot);
    });
  }

  if (finalizeBtn) {
    finalizeBtn.addEventListener('click', async () => {
      const snap = state.snapshot;
      const issues = snap?.issues || [];
      const hasItems = Boolean(snap?.receipt?.items?.length > 0);
      const reviewConfirmed = Boolean(snap?.review);
      const canFinalize = hasItems && reviewConfirmed && issues.length === 0;

      if (!canFinalize) {
        showFinalizeBlockedReason(snap);
        return;
      }

      if (!confirm('Are you sure you want to finalize the meal? Claims will be locked.')) return;
      state.mutationActive = true;
      try {
        await apiCall(`/api/meals/${state.mealId}/apply`, 'POST', {
          kind: 'Finalize',
          command_id: `fin-${Date.now()}`,
          expected_revision: snap.revision,
          expected_financial_revision: snap.financial_revision,
        });
        state.mutationActive = false;
        await fetchSnapshot(true);
        showAlert('Meal finalized successfully!', 'success');
        navigateToWorkflowSection('apportionment-section', 'apportionment-heading');
      } catch (err) {
        state.mutationActive = false;
        handleApiError(err);
      } finally {
        state.mutationActive = false;
      }
    });
  }

  // 7. Notion Export
  const parentInputElem = document.getElementById('notion-parent-id');
  if (parentInputElem) {
    parentInputElem.addEventListener('input', () => {
      const parsed = extractNotionUuid(parentInputElem.value);
      if (parsed && (parentInputElem.value.includes('http') || parentInputElem.value.length === 32)) {
        parentInputElem.value = parsed;
      }
      state.notionParentId = parentInputElem.value;
    });
  }

  const tokenInputElem = document.getElementById('notion-token');
  if (tokenInputElem) {
    tokenInputElem.addEventListener('input', () => {
      state.notionToken = tokenInputElem.value;
    });
  }

  const notionBtn = document.getElementById('notion-export-btn');
  if (notionBtn) {
    notionBtn.addEventListener('click', async () => {
      const parentInput = document.getElementById('notion-parent-id');
      const tokenInput = document.getElementById('notion-token');
      const spinner = document.getElementById('notion-export-spinner');
      const resultDiv = document.getElementById('notion-export-result');

      const rawParent = (parentInput?.value || '').trim();
      const parentId = extractNotionUuid(rawParent);
      const token = (tokenInput?.value || '').trim();

      if (!parentId) {
        showAlert('Please enter a valid Notion Parent Page UUID or paste your Notion page URL.', 'error');
        return;
      }
      if (parentInput) parentInput.value = parentId;

      notionBtn.disabled = true;
      if (spinner) spinner.style.display = 'block';
      if (resultDiv) resultDiv.style.display = 'none';

      try {
        const includePhoto = Boolean(document.getElementById('notion-include-photo')?.checked);
        const payload = {
          parent_id: parentId,
          parent_type: 'page_id',
          mode: 'compact',
          include_receipt_photo: includePhoto,
        };
        if (token) payload.token = token;

        const res = await fetch(`/api/meals/${state.mealId}/export/notion`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-SettleTable-Action': '1',
          },
          body: JSON.stringify(payload),
        });
        const data = await res.json();
        if (!res.ok || !data.ok) {
          throw { status: res.status, code: data.error, message: data.error };
        }

        const exp = data.export || {};
        if (exp.status === 'in_progress') {
          if (resultDiv) {
            resultDiv.style.display = 'block';
            resultDiv.style.backgroundColor = 'rgba(99, 102, 241, 0.1)';
            resultDiv.style.border = '1px solid rgba(99, 102, 241, 0.3)';
            resultDiv.style.color = 'var(--accent-indigo)';
            resultDiv.innerHTML = '<strong>⏳ Archiving to Notion...</strong><br/><span style="font-size:0.8rem;">Export running asynchronously in background. Live dining updates continue uninterrupted.</span>';
          }
          pollNotionExportStatus((success) => {
            notionBtn.disabled = false;
            if (spinner) spinner.style.display = 'none';
          });
          return;
        }

        state.notionExport = exp;
        updateMealUI();
        showAlert('Report exported to Notion successfully!', 'success');
      } catch (err) {
        if (resultDiv) {
          resultDiv.style.display = 'block';
          resultDiv.style.backgroundColor = 'rgba(239, 68, 68, 0.1)';
          resultDiv.style.border = '1px solid rgba(239, 68, 68, 0.3)';
          resultDiv.style.color = 'var(--accent-rose)';
          resultDiv.textContent = `Export failed: ${err.code || err.message || 'unknown error'}`;
        }
        showAlert(`Notion export rejected: ${err.code || err.message}`, 'error');
      } finally {
        notionBtn.disabled = false;
        if (spinner) spinner.style.display = 'none';
      }
    });
  }

  // 1. Incognito / Private Window Test Buttons
  const handleTestIncognito = (btn) => {
    const url = btn.getAttribute('data-url');
    if (!url) return;
    navigator.clipboard.writeText(url).then(() => {
      showAlert('Report link copied to clipboard! Open a Private / Incognito window to verify view-only access without logging in.', 'info');
    }).catch(() => {
      prompt('Copy this report URL to test in a private/incognito window:', url);
    });
  };

  const testIncogBtn = document.getElementById('test-notion-incognito-btn');
  if (testIncogBtn) testIncogBtn.addEventListener('click', () => handleTestIncognito(testIncogBtn));

  const testSharedIncogBtn = document.getElementById('test-shared-incognito-btn');
  if (testSharedIncogBtn) testSharedIncogBtn.addEventListener('click', () => handleTestIncognito(testSharedIncogBtn));

  // 2. Share Candidate Notion URL (Exported Page Link)
  const shareCandidateBtn = document.getElementById('share-candidate-notion-url-btn');
  const candidateConfirmBox = document.getElementById('notion-candidate-share-confirm');
  if (shareCandidateBtn && candidateConfirmBox) {
    shareCandidateBtn.addEventListener('click', () => {
      candidateConfirmBox.style.display = candidateConfirmBox.style.display === 'none' ? 'block' : 'none';
      if (candidateConfirmBox.style.display === 'block') {
        candidateConfirmBox.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    });
  }

  const cancelCandidateBtn = document.getElementById('cancel-share-candidate-btn');
  if (cancelCandidateBtn && candidateConfirmBox) {
    cancelCandidateBtn.addEventListener('click', () => {
      candidateConfirmBox.style.display = 'none';
    });
  }

  const confirmCandidateBtn = document.getElementById('confirm-share-candidate-btn');
  if (confirmCandidateBtn) {
    confirmCandidateBtn.addEventListener('click', async () => {
      const candidateUrl = confirmCandidateBtn.getAttribute('data-url');
      if (!candidateUrl) return;

      const validation = validateNotionSharingUrl(candidateUrl);
      if (!validation.valid) {
        showAlert(validation.error, 'error');
        return;
      }

      confirmCandidateBtn.disabled = true;
      confirmCandidateBtn.textContent = 'Sharing...';
      try {
        const res = await apiCall(`/api/meals/${state.mealId}/export/notion/public-url`, 'POST', { public_url: validation.url });
        if (res?.ok) {
          if (state.notionExport) state.notionExport.public_url = res.public_url;
          if (state.snapshot) state.snapshot.notion_public_url = res.public_url;
          showAlert('Exported Notion report shared with diners! Verify view-only access in a private tab.', 'success');
          updateMealUI();
        }
      } catch (err) {
        confirmCandidateBtn.disabled = false;
        confirmCandidateBtn.textContent = 'Confirm & Share with Diners';
        handleApiError(err);
      }
    });
  }

  // 3. Save Custom Notion Public Web Link (with sensitive credential interception)
  const saveNotionPubBtn = document.getElementById('save-notion-public-url-btn');
  if (saveNotionPubBtn) {
    saveNotionPubBtn.addEventListener('click', async () => {
      const input = document.getElementById('notion-public-url-input');
      const val = (input?.value || '').trim();
      const alertBox = document.getElementById('notion-url-validation-alert');

      const validation = validateNotionSharingUrl(val);
      if (!validation.valid) {
        if (alertBox) {
          alertBox.style.display = 'block';
          alertBox.style.padding = '8px';
          alertBox.style.borderRadius = '4px';
          alertBox.style.background = validation.isSensitive ? 'rgba(239, 68, 68, 0.15)' : 'rgba(245, 158, 11, 0.15)';
          alertBox.style.border = validation.isSensitive ? '1px solid rgba(239, 68, 68, 0.4)' : '1px solid rgba(245, 158, 11, 0.4)';
          alertBox.style.color = validation.isSensitive ? 'var(--accent-rose)' : '#fde68a';
          alertBox.textContent = validation.error;
        }
        showAlert(validation.error, 'error');
        return;
      }

      if (alertBox) alertBox.style.display = 'none';
      saveNotionPubBtn.disabled = true;
      saveNotionPubBtn.textContent = 'Saving...';
      try {
        const res = await apiCall(`/api/meals/${state.mealId}/export/notion/public-url`, 'POST', { public_url: validation.url });
        if (res?.ok) {
          if (state.notionExport) state.notionExport.public_url = res.public_url;
          if (state.snapshot) state.snapshot.notion_public_url = res.public_url;
          showAlert('View-only Notion report link shared with diners!', 'success');
          updateMealUI();
        }
      } catch (err) {
        showAlert(`Failed to save Notion public link: ${err.message || 'invalid_input'}`, 'error');
      } finally {
        saveNotionPubBtn.disabled = false;
        saveNotionPubBtn.textContent = 'Save Custom Link';
      }
    });
  }

  // 4. Remove Notion Public Web Link
  const clearNotionPubBtn = document.getElementById('clear-notion-public-url-btn');
  if (clearNotionPubBtn) {
    clearNotionPubBtn.addEventListener('click', async () => {
      if (!confirm('Remove shared Notion link from SettleTable?\n\nDiners viewing this room will no longer see this link. Note: This does not unpublish or revoke access in Notion itself.')) {
        return;
      }
      clearNotionPubBtn.disabled = true;
      clearNotionPubBtn.textContent = 'Removing...';
      try {
        const res = await apiCall(`/api/meals/${state.mealId}/export/notion/public-url`, 'POST', { public_url: '' });
        if (res?.ok) {
          if (state.notionExport) state.notionExport.public_url = null;
          if (state.snapshot) state.snapshot.notion_public_url = null;
          showAlert('Shared Notion link removed from SettleTable. (External Notion access is unchanged.)', 'success');
          updateMealUI();
        }
      } catch (err) {
        showAlert('Failed to remove Notion shared link.', 'error');
      } finally {
        clearNotionPubBtn.disabled = false;
        clearNotionPubBtn.textContent = 'Remove Shared Link';
      }
    });
  }

  // 5. Navigation helper buttons
  const jumpToNotionExpBtn = document.getElementById('jump-to-notion-export-btn');
  if (jumpToNotionExpBtn) {
    jumpToNotionExpBtn.addEventListener('click', () => {
      navigateToWorkflowSection('notion-export-card');
    });
  }

  const jumpToNotionCardBtn = document.getElementById('jump-to-notion-card-btn');
  if (jumpToNotionCardBtn) {
    jumpToNotionCardBtn.addEventListener('click', () => {
      navigateToWorkflowSection('notion-export-card');
    });
  }

  const quickNavSharingBtn = document.getElementById('quick-nav-sharing-btn');
  if (quickNavSharingBtn) {
    quickNavSharingBtn.addEventListener('click', () => {
      navigateToWorkflowSection('sharing-access-section', 'sharing-access-heading');
    });
  }

  // Toggle Receipt Photo Sharing (Organizer only)
  const sharePhotoCheckbox = document.getElementById('share-receipt-photo-checkbox');
  if (sharePhotoCheckbox) {
    sharePhotoCheckbox.addEventListener('change', async (e) => {
      const shareVal = e.target.checked;
      sharePhotoCheckbox.disabled = true;
      try {
        const res = await apiCall(`/api/meals/${state.mealId}/receipt/photo/share`, 'POST', { share: shareVal });
        if (res?.ok) {
          if (state.snapshot) state.snapshot.receipt_photo_shared = shareVal;
          showAlert(shareVal ? 'Receipt photo sharing enabled for diners.' : 'Receipt photo sharing disabled.', 'success');
        }
      } catch (err) {
        sharePhotoCheckbox.checked = !shareVal;
        showAlert('Failed to update receipt photo sharing setting.', 'error');
      } finally {
        sharePhotoCheckbox.disabled = false;
      }
    });
  }

  // --- Restaurant Funding & Contributions Event Handlers ---
  const fillRemainingBtn = document.getElementById('fill-remaining-btn');
  if (fillRemainingBtn && snap.funding) {
    fillRemainingBtn.addEventListener('click', () => {
      const amountInput = document.getElementById('payer-amount-input');
      if (amountInput) {
        amountInput.value = (snap.funding.unfunded_sen / 100).toFixed(2);
      }
    });
  }

  const recordContributionBtn = document.getElementById('record-contribution-btn');
  if (recordContributionBtn && snap.funding) {
    recordContributionBtn.addEventListener('click', async () => {
      const partSelect = document.getElementById('payer-participant-select');
      const amountInput = document.getElementById('payer-amount-input');
      const methodSelect = document.getElementById('payer-method-select');
      if (!partSelect || !amountInput) return;

      const partId = partSelect.value;
      if (!partId) {
        showAlert('Please select a participant who paid.', 'error');
        return;
      }

      let amountSen;
      try {
        amountSen = parseSen(amountInput.value, false);
      } catch (err) {
        showAlert(err.message || 'Invalid payment amount.', 'error');
        return;
      }

      if (amountSen <= 0) {
        showAlert('Payment amount must be greater than zero.', 'error');
        return;
      }

      if (amountSen > snap.funding.unfunded_sen) {
        showAlert(`Contribution (${formatSen(amountSen)}) exceeds remaining unfunded bill (${formatSen(snap.funding.unfunded_sen)}).`, 'error');
        return;
      }

      const payer = snap.funding.net_balances.find(b => b.participant_id === partId)?.participant_name || partId;
      const separate = askBeforeRecording(snap, { participant_id: partId }, amountSen, `Restaurant payment by ${payer}`);
      if (separate === null) return;

      recordContributionBtn.disabled = true;
      recordContributionBtn.textContent = 'Recording...';
      try {
        const cmdId = `pay-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'RecordContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          separate_payment: separate,
          participant_id: partId,
          amount_sen: amountSen,
          payment_method: methodSelect ? methodSelect.value : null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert(`Recorded ${formatSen(amountSen)} contribution ✓`, 'success');
          clearMoneyDraft('restaurant');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not record payment'}`, 'error');
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Payment recording failed'}`, 'error');
      } finally {
        recordContributionBtn.disabled = false;
        recordContributionBtn.textContent = 'Record Payment to Restaurant';
      }
    });
  }

  document.querySelectorAll('.reverse-contrib-btn').forEach(btn => {
    btn.addEventListener('click', async (e) => {
      const contribId = e.currentTarget.dataset.id;
      const payerName = e.currentTarget.dataset.name;
      const amountStr = e.currentTarget.dataset.amount;
      if (!contribId) return;

      const reason = window.prompt(`Reverse contribution of ${amountStr} by ${payerName}?\nEnter reason (optional):`);
      if (reason === null) return; // User cancelled

      try {
        const cmdId = `rev-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'ReverseContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          contribution_id: contribId,
          reason: reason.trim() || null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Contribution reversed ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not reverse contribution'}`, 'error');
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Reversal failed'}`, 'error');
      }
    });
  });

  // Toggle Diner Restaurant Contribution Panel
  const toggleDinerContribBtn = document.getElementById('toggle-diner-contrib-panel-btn');
  const dinerContribPanel = document.getElementById('diner-contrib-panel');
  if (toggleDinerContribBtn && dinerContribPanel) {
    toggleDinerContribBtn.addEventListener('click', () => {
      const isHidden = dinerContribPanel.style.display === 'none';
      dinerContribPanel.style.display = isHidden ? 'block' : 'none';
    });
  }

  const cancelDinerContribPanelBtn = document.getElementById('cancel-diner-contrib-panel-btn');
  if (cancelDinerContribPanelBtn && dinerContribPanel) {
    cancelDinerContribPanelBtn.addEventListener('click', () => {
      dinerContribPanel.style.display = 'none';
    });
  }

  const dinerFillRemainingBtn = document.getElementById('diner-fill-remaining-btn');
  if (dinerFillRemainingBtn && snap.funding) {
    dinerFillRemainingBtn.addEventListener('click', () => {
      const input = document.getElementById('diner-payer-amount-input');
      if (input) input.value = (snap.funding.unfunded_sen / 100).toFixed(2);
    });
  }

  const submitDinerContribBtn = document.getElementById('submit-diner-contrib-btn');
  if (submitDinerContribBtn && snap.funding) {
    submitDinerContribBtn.addEventListener('click', async () => {
      const amountInput = document.getElementById('diner-payer-amount-input');
      const methodSelect = document.getElementById('diner-payer-method-select');
      const currentUserId = state.currentUserId || snap.current_participant_id;
      if (!amountInput || !currentUserId) return;

      let amountSen;
      try {
        amountSen = parseSen(amountInput.value, false);
      } catch (err) {
        showAlert(err.message || 'Invalid payment amount.', 'error');
        return;
      }
      if (amountSen <= 0) {
        showAlert('Payment amount must be greater than zero.', 'error');
        return;
      }
      if (amountSen > snap.funding.unfunded_sen) {
        showAlert(`Reported amount (${formatSen(amountSen)}) exceeds remaining unfunded bill (${formatSen(snap.funding.unfunded_sen)}).`, 'error');
        return;
      }

      submitDinerContribBtn.disabled = true;
      submitDinerContribBtn.textContent = 'Submitting...';
      try {
        const cmdId = `rpay-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'ReportContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          participant_id: currentUserId,
          amount_sen: amountSen,
          payment_method: methodSelect ? methodSelect.value : null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert(`Payment report submitted for organizer confirmation ✓`, 'success');
          clearMoneyDraft('counter');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not report payment'}`, 'error');
          submitDinerContribBtn.disabled = false;
          submitDinerContribBtn.textContent = 'Submit Payment for Confirmation';
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Payment report failed'}`, 'error');
        submitDinerContribBtn.disabled = false;
        submitDinerContribBtn.textContent = 'Submit Payment for Confirmation';
      }
    });
  }

  // Confirm Pending Contribution (Organizer)
  document.querySelectorAll('.confirm-pending-contrib-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      const name = btn.getAttribute('data-name');
      const amount = btn.getAttribute('data-amount');
      if (!reportId) return;
      const report = snap.pending_contributions.find(p => p.report_id === reportId);
      const separate = askBeforeConfirming(snap, { participant_id: report.participant_id }, report.amount_sen, `Restaurant payment by ${name}`, 'Decline',
        `Confirm that ${name} paid ${amount} to the restaurant? This will record the payment on the official ledger.`);
      if (separate === null) return;

      btn.disabled = true;
      try {
        const cmdId = `cpay-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'ConfirmContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          separate_payment: separate,
          report_id: reportId,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert(`Payment confirmed and recorded on ledger ✓`, 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not confirm payment'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Confirmation failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });

  // Decline Pending Contribution (Organizer)
  document.querySelectorAll('.decline-pending-contrib-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      const name = btn.getAttribute('data-name');
      if (!reportId) return;
      const reason = window.prompt(`Decline reported payment by ${name}?\nEnter reason (optional):`);
      if (reason === null) return;

      btn.disabled = true;
      try {
        const cmdId = `dpay-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'DeclineContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          report_id: reportId,
          reason: reason.trim() || null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Reported payment declined ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not decline payment'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Decline failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });

  // Cancel Pending Contribution (Reporter Diner)
  document.querySelectorAll('.cancel-pending-contrib-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      if (!reportId) return;
      if (!confirm('Cancel your reported payment?')) return;

      btn.disabled = true;
      try {
        const cmdId = `xpay-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'CancelContribution',
          command_id: cmdId,
          expected_revision: snap.revision,
          report_id: reportId,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Payment report cancelled ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not cancel report'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Cancellation failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });

  // --- Peer Settlement Event Handlers ---
  bindPaymentWatch(snap);
  document.querySelectorAll('.prefill-transfer-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      const sender = btn.getAttribute('data-sender');
      const receiver = btn.getAttribute('data-receiver');
      const amount = btn.getAttribute('data-amount');

      const sSelect = document.getElementById('transfer-sender-select');
      const rSelect = document.getElementById('transfer-receiver-select');
      const aInput = document.getElementById('transfer-amount-input');
      const banner = document.getElementById('prefill-transfer-banner');

      if (sSelect && sender) sSelect.value = sender;
      if (rSelect && receiver) rSelect.value = receiver;
      if (aInput && amount) aInput.value = amount;

      if (banner) {
        banner.textContent = 'ℹ️ Details pre-filled. Review and confirm the reimbursement below.';
        banner.style.display = 'block';
      }

      navigateToWorkflowSection('record-transfer-form', 'record-transfer-heading');
    });
  });

  const recordTransferBtn = document.getElementById('record-transfer-btn');
  if (recordTransferBtn && snap.settlement) {
    recordTransferBtn.addEventListener('click', async () => {
      const sSelect = document.getElementById('transfer-sender-select');
      const rSelect = document.getElementById('transfer-receiver-select');
      const aInput = document.getElementById('transfer-amount-input');
      const nInput = document.getElementById('transfer-note-input');
      const banner = document.getElementById('prefill-transfer-banner');
      if (!sSelect || !rSelect || !aInput) return;

      const senderId = sSelect.value;
      const receiverId = rSelect.value;
      if (!senderId || !receiverId) {
        showAlert('Please select both sender and receiver.', 'error');
        return;
      }
      if (senderId === receiverId) {
        showAlert('Sender and receiver cannot be the same diner.', 'error');
        return;
      }

      let amountSen;
      try {
        amountSen = parseSen(aInput.value, false);
      } catch (err) {
        showAlert(err.message || 'Invalid transfer amount.', 'error');
        return;
      }

      if (amountSen <= 0) {
        showAlert('Transfer amount must be greater than zero.', 'error');
        return;
      }

      const nameOf = (id) => snap.settlement.outstanding_net_balances.find(b => b.participant_id === id)?.name || id;
      const separate = askBeforeRecording(snap, { sender_id: senderId, receiver_id: receiverId }, amountSen,
        `${nameOf(senderId)} to ${nameOf(receiverId)}`);
      if (separate === null) return;

      recordTransferBtn.disabled = true;
      recordTransferBtn.textContent = 'Recording...';
      try {
        const cmdId = `xfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'RecordTransfer',
          command_id: cmdId,
          expected_revision: snap.revision,
          separate_payment: separate,
          sender_id: senderId,
          receiver_id: receiverId,
          amount_sen: amountSen,
          note: nInput && nInput.value.trim() ? nInput.value.trim() : null,
        };
        if (banner) banner.style.display = 'none';
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert(`Recorded ${formatSen(amountSen)} reimbursement ✓`, 'success');
          clearMoneyDraft('transfer');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not record reimbursement'}`, 'error');
          recordTransferBtn.disabled = false;
          recordTransferBtn.textContent = 'Record Confirmed Reimbursement';
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Reimbursement failed'}`, 'error');
        recordTransferBtn.disabled = false;
        recordTransferBtn.textContent = 'Record Confirmed Reimbursement';
      }
    });
  }

  document.querySelectorAll('.reverse-transfer-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const transferId = btn.getAttribute('data-id');
      const desc = btn.getAttribute('data-desc');
      const amountStr = btn.getAttribute('data-amount');
      if (!transferId) return;

      const reason = window.prompt(`Reverse reimbursement of ${amountStr} (${desc})?\nEnter reason (optional):`);
      if (reason === null) return; // User cancelled

      try {
        const cmdId = `revx-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'ReverseTransfer',
          command_id: cmdId,
          expected_revision: snap.revision,
          transfer_id: transferId,
          reason: reason.trim() || null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Reimbursement reversed ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not reverse reimbursement'}`, 'error');
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Reversal failed'}`, 'error');
      }
    });
  });

  bindTransferFormEvents(snap);
  bindTransferScreenshotEvents(snap);

  // Confirm Pending Transfer (Recipient Creditor)
  document.querySelectorAll('.confirm-pending-transfer-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      const sender = btn.getAttribute('data-sender');
      const amount = btn.getAttribute('data-amount');
      if (!reportId) return;
      const report = snap.pending_transfers.find(t => t.report_id === reportId);
      const separate = askBeforeConfirming(snap, { sender_id: report.sender_id, receiver_id: report.receiver_id }, report.amount_sen, `${sender} to you`, 'Not Received',
        `Confirm you received ${amount} from ${sender}? ${SHOT_HINT} This will record the reimbursement on the official ledger.`);
      if (separate === null) return;

      btn.disabled = true;
      try {
        const cmdId = `cxfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'ConfirmTransfer',
          command_id: cmdId,
          expected_revision: snap.revision,
          separate_payment: separate,
          report_id: reportId,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert(`Reimbursement confirmed and recorded on ledger ✓`, 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not confirm reimbursement'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Confirmation failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });

  // Decline Pending Transfer (Recipient or Organizer)
  document.querySelectorAll('.decline-pending-transfer-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      const sender = btn.getAttribute('data-sender');
      if (!reportId) return;
      const reason = window.prompt(`Mark reimbursement from ${sender} as Not Received?\nEnter reason (optional):`);
      if (reason === null) return;

      btn.disabled = true;
      try {
        const cmdId = `dxfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'DeclineTransfer',
          command_id: cmdId,
          expected_revision: snap.revision,
          report_id: reportId,
          reason: reason.trim() || null,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Reimbursement marked not received ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not decline reimbursement'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Decline failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });

  // Cancel Pending Transfer (Sender)
  document.querySelectorAll('.cancel-pending-transfer-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const reportId = btn.getAttribute('data-id');
      if (!reportId) return;
      if (!confirm('Cancel this reported reimbursement?')) return;

      btn.disabled = true;
      try {
        const cmdId = `xxfer-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
        const payload = {
          kind: 'CancelTransfer',
          command_id: cmdId,
          expected_revision: snap.revision,
          report_id: reportId,
        };
        const res = await apiCall(`/api/meals/${mealId}/apply`, 'POST', payload);
        if (res && res.ok) {
          showAlert('Reimbursement report cancelled ✓', 'success');
          await fetchSnapshot(true);
        } else {
          showAlert(`Failed: ${res?.error || 'Could not cancel report'}`, 'error');
          btn.disabled = false;
        }
      } catch (err) {
        showAlert(`Error: ${err.message || 'Cancellation failed'}`, 'error');
        btn.disabled = false;
      }
    });
  });
}

// --- Error & Conflict Handling ---
function handleApiError(err, itemId = null) {
  state.mutationActive = false;
  if (err.code === 'conflicting_credentials' && state.mealId) {
    renderCredentialConflict(state.mealId);
    return;
  }
  if (err.status === 409 || err.code === 'item_revision_conflict' || err.code === 'financial_revision_conflict' || err.code === 'revision_conflict') {
    showAlert('⚠️ Stale Claim Conflict: Another diner updated quantities. Refreshing latest data...', 'conflict');
    if (itemId) {
      const card = document.getElementById(`item-card-${itemId}`);
      if (card) card.classList.add('contested');
    }
    fetchSnapshot(true);
  } else if (err.status === 401) {
    showAlert('Session expired or unauthorized. Please re-open from invitation.', 'error');
  } else {
    showAlert(`Action rejected: ${err.code || err.message}`, 'error');
  }
}
