// App shell offline + push notifications. API and media always go to the network.
const SHELL = "backyard-v6";
const FILES = ["./", "app.css", "app.js", "manifest.webmanifest", "icon.svg", "icon-192.png"];

self.addEventListener("install", e => e.waitUntil(caches.open(SHELL).then(c => c.addAll(FILES)).then(() => self.skipWaiting())));
self.addEventListener("activate", e => e.waitUntil(
  caches.keys().then(ks => Promise.all(ks.filter(k => k !== SHELL).map(k => caches.delete(k)))).then(() => self.clients.claim())));

self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin || u.pathname.includes("/api/") || u.pathname.includes("/media/")) return;
  // network first so updates land immediately; cache when the PC is unreachable
  e.respondWith(fetch(e.request).then(r => {
    const copy = r.clone();
    caches.open(SHELL).then(c => c.put(e.request, copy));
    return r;
  }).catch(() => caches.match(e.request).then(r => r || caches.match("./"))));
});

self.addEventListener("push", e => {
  const d = e.data ? e.data.json() : { title: "Backyard", body: "" };
  e.waitUntil(self.registration.showNotification(d.title, {
    body: d.body, image: d.image || undefined, icon: "/icon-192.png", badge: "/icon-192.png",
    data: { url: d.url || "/" }, tag: "backyard", renotify: true,
  }));
});

self.addEventListener("notificationclick", e => {
  e.notification.close();
  const url = e.notification.data?.url || "/";
  e.waitUntil(self.clients.matchAll({ type: "window" }).then(cs => {
    const c = cs.find(x => new URL(x.url).origin === location.origin);
    return c ? c.navigate(url).then(x => x.focus()) : self.clients.openWindow(url);
  }));
});
