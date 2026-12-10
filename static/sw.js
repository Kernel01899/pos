// Service worker de Kaja: guarda la app para que abra sin conexión.
// Las ventas hechas sin conexión las maneja app.js (se guardan en el navegador).
const CACHE = "kaja-v2";
const SHELL = ["/", "/static/style.css", "/static/app.js", "/static/icon.svg", "/manifest.webmanifest"];
// GET que se guardan para usarlos sin conexión (siempre se intenta la red primero).
const CACHEABLE = new Set([...SHELL, "/api/products", "/api/config"]);

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== self.location.origin || !CACHEABLE.has(url.pathname)) {
    return; // todo lo demás va directo a la red
  }
  event.respondWith(
    fetch(event.request)
      .then((resp) => {
        if (resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE).then((c) => c.put(url.pathname, copy));
        }
        return resp;
      })
      .catch(() => caches.match(url.pathname).then((hit) => hit || Promise.reject(new Error("sin conexión"))))
  );
});
