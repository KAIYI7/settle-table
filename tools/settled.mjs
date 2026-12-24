/**
 * In-page helper for the browser scripts: `await __settled()` waits until a snapshot read that started
 * after the call is on the page.
 *
 * `fetchSnapshot(true)` alone does not promise that. It drops its own answer (and returns false) when the
 * page's 3-second refresh overtakes it; then the refresh brings the new snapshot, a moment later.
 *
 * The refresh redraws the page only when something changed. A check about a redraw must therefore ask for
 * one itself: `__settled().then(updateMealUI)`.
 */
const SETTLED = `{
const wait = window.setTimeout.bind(window); // kept from the start: a script may put a fake clock on the page
window.__settled = async () => {
  const before = state.snapshot;
  for (let i = 0; i < 300; i++) {
    if (i % 60 === 0) fetchSnapshot(true);
    await new Promise((r) => wait(r, 50));
    if (state.snapshot !== before) return true;
  }
  throw new Error('no snapshot read was applied within 15 seconds');
};
}`;

/** Adds the helper to every document that this page (a DevTools client with `send`) opens from now on. */
export const installSettled = (page) => page.send('Page.addScriptToEvaluateOnNewDocument', { source: SETTLED });
