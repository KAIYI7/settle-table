// Opens the app without signal (.scratch/offline-support/SPEC.md). Stores public files only, never
// meal data. The server fills in the shell version and each asset's ?v= hash, so every deploy that
// changes a file changes this script, and the browser then stores the new set.
const CACHE = 'settletable-__SHELL_VERSION__';
const ASSETS = ['/static/style.css', '/static/app.js', '/static/logo.png'];
const SHELL_PATH = /^\/(?:(?:invite|join|claim|claim-organizer)\/[A-Za-z0-9_-]+\/?)?$/;
const NETWORK_WAIT_MS = 4000;

self.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    const fresh = { cache: 'no-store', credentials: 'omit' };
    const responses = await Promise.all(['/', ...ASSETS].map(url => fetch(new Request(url, fresh))));
    if (responses.some(r => !r.ok || r.redirected)) throw new Error('incomplete');
    // A shell from another deploy would ask for files that are not stored here.
    const html = await responses[0].clone().text();
    if (!ASSETS.every(url => html.includes(`"${url}"`))) throw new Error('mixed versions');
    const cache = await caches.open(CACHE);
    await Promise.all(['/', ...ASSETS].map((url, i) => cache.put(url, responses[i])));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter(n => n.startsWith('settletable-') && n !== CACHE).map(n => caches.delete(n)));
  })());
});

async function stored(url) {
  return (await caches.open(CACHE)).match(url, { ignoreVary: true });
}

async function openShell(request) {
  const shell = await stored('/');
  if (!shell) return fetch(request);
  // Cancelled, not just abandoned: the browser would hold later loads of this page behind a hung one.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), NETWORK_WAIT_MS);
  try {
    const response = await fetch(request, { signal: controller.signal });
    return response.status < 500 ? response : shell;
  } catch {
    return shell;
  } finally {
    clearTimeout(timer);
  }
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);
  if (request.method !== 'GET' || url.origin !== self.location.origin) return;
  if (request.mode === 'navigate') {
    if (SHELL_PATH.test(url.pathname)) event.respondWith(openShell(request));
  } else if (ASSETS.includes(url.pathname + url.search)) {
    event.respondWith(stored(url.pathname + url.search).then(hit => hit || fetch(request)));
  }
});
