// Keeps the laser page working in the garage with no internet.
// Page: network first (gets updates when online), falls back to the saved copy.
// Font and icons: saved copy first.
const CACHE = "laser-v13";
const FILES = ["/", "/manifest.json", "/static/lexend.ttf", "/icon-192.png", "/icon-512.png"];
self.addEventListener("install", (e) => { e.waitUntil(caches.open(CACHE).then((c) => c.addAll(FILES))); self.skipWaiting(); });
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((ks) => Promise.all(ks.filter((k) => k !== CACHE).map((k) => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.startsWith("/api/")) return;  // live answers from the Pi: never from the cache
  const isPage = e.request.mode === "navigate" || url.pathname === "/" || url.pathname === "/index.html";
  if (isPage) {
    e.respondWith(
      fetch(e.request, { signal: AbortSignal.timeout(4000) })
        .then((r) => { const copy = r.clone(); caches.open(CACHE).then((c) => c.put("/", copy)); return r; })
        .catch(() => caches.match("/"))
    );
  } else {
    e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request)));
  }
});
