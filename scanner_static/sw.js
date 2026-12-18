// Service worker for the installed China Sky Order Scanner app.
// Keeps the page and icons so the app opens quickly; scans always go to the
// server (nothing under /api is cached).
const CACHE = "scanner-v2";
// The QR decoder (pinned version, never changes) is kept after the first load
const DECODER = "https://cdn.jsdelivr.net/npm/zxing-wasm@3.1.9/";
const SHELL = ["/", "/static/icon-192.png", "/static/icon-512.png", "/static/apple-touch-icon.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method === "GET" && event.request.url.startsWith(DECODER)) {
    event.respondWith(caches.open(CACHE).then((c) => c.match(event.request).then((hit) =>
      hit || fetch(event.request).then((r) => { if (r.ok) c.put(event.request, r.clone()); return r; }))));
    return;
  }
  if (event.request.method !== "GET" || url.origin !== location.origin || url.pathname.startsWith("/api/")) {
    return; // let the browser handle it
  }
  if (event.request.mode === "navigate") {
    // Newest page when the Mac is reachable, the saved one when it isn't
    event.respondWith(
      fetch(event.request)
        .then((r) => {
          const copy = r.clone();
          caches.open(CACHE).then((c) => c.put("/", copy));
          return r;
        })
        .catch(() => caches.match("/"))
    );
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(caches.match(event.request).then((hit) => hit || fetch(event.request)));
  }
});
