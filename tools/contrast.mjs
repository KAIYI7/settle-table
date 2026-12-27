/**
 * In-page check for the browser scripts: is every text in the two money cards readable?
 *
 * Measures the colour of each text, placeholders and disclosed texts included, against what is really behind it,
 * with every see-through layer mixed in. WCAG AA asks for at least 4.5 to 1. Only disabled controls are left out:
 * WCAG does the same.
 */
const CARDS = ['restaurant-funding-card', 'peer-settlement-card'];

const MEASURE = `(() => {
  const rgba = (c) => { const v = c.match(/[\\d.]+/g).map(Number); return [...v.slice(0, 3), v[3] ?? 1]; };
  const light = (c) => c.map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; })
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
  const over = (top, under) => under.map((v, i) => top[i] * top[3] + v * (1 - top[3]));
  const cards = ${JSON.stringify(CARDS)}.map((id) => document.getElementById(id)).filter(Boolean);
  const closed = cards.flatMap((card) => [...card.querySelectorAll('details:not([open])')]);
  closed.forEach((d) => { d.open = true; });
  const seen = [];
  const measure = (e, text, pseudo) => {
    const style = getComputedStyle(e, pseudo);
    const tints = [];
    for (let p = e; p; p = p.parentElement) { const c = rgba(getComputedStyle(p).backgroundColor); tints.unshift(c); if (c[3] === 1) break; }
    const back = tints.reduce((under, c) => over(c, under), [255, 255, 255]);
    const ink = rgba(style.color);
    if (pseudo) ink[3] *= Number(style.opacity);
    for (let p = e; p; p = p.parentElement) ink[3] *= Number(getComputedStyle(p).opacity);
    const [x, y] = [light(over(ink, back)), light(back)];
    seen.push([Math.round((Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05) * 100) / 100, text.trim().replace(/\\s+/g, ' ').slice(0, 60)]);
  };
  for (const card of cards) for (const e of card.querySelectorAll('*')) {
    if (!e.checkVisibility() || e.disabled || e.tagName === 'OPTION') continue;
    if (e.placeholder) measure(e, 'placeholder ' + e.placeholder, '::placeholder');
    const own = [...e.childNodes].filter((n) => n.nodeType === 3 && /[\\p{L}\\p{N}]/u.test(n.data));
    if (own.length || e.tagName === 'SELECT') measure(e, e.textContent);
  }
  closed.forEach((d) => { d.open = false; });
  return JSON.stringify(seen);
})()`;

/** Throws when a text is too faint, or when `expected` (what this state of the page is about) was not measured. */
export async function assertReadable(ev, what, ...expected) {
  const seen = JSON.parse(await ev(MEASURE));
  const faint = seen.filter(([ratio]) => ratio < 4.5);
  if (faint.length) throw new Error(`too faint (${what}): ${JSON.stringify(faint)}`);
  for (const words of expected) {
    if (!seen.some(([, text]) => text.includes(words))) throw new Error(`not measured (${what}): ${words}`);
  }
}
