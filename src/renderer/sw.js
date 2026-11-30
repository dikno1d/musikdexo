/* Synapse Music — app shell service worker.
 * Keeps the player installable and lets the UI load offline. Audio streams
 * are never cached (they are resolved client-side to external URLs), and
 * personalised API responses are never cached here.
 */
'use strict';

var CACHE = 'synapse-shell-v4';
var SHELL = [
  '/m/',
  '/m/player.js',
  '/m/manifest.webmanifest',
  '/m/logo-mark.png',
  '/favicon.ico'
];

self.addEventListener('install', function (e) {
  e.waitUntil(
    caches.open(CACHE).then(function (c) {
      return Promise.all(SHELL.map(function (u) {
        return c.add(u).catch(function () { return null; });
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (e) {
  e.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (k) {
        return k === CACHE ? null : caches.delete(k);
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;

  var url;
  try { url = new URL(req.url); } catch (err) { return; }
  if (url.origin !== self.location.origin) return;

  var path = url.pathname || '/';

  // Never touch session/auth or personalised data.
  if (path.indexOf('/api/') === 0 ||
      path.indexOf('/log-in') === 0 ||
      path.indexOf('/login') === 0 ||
      path.indexOf('/register') === 0 ||
      path.indexOf('/logout') === 0) return;

  // Navigations: network first, cached shell as offline fallback.
  if (req.mode === 'navigate') {
    e.respondWith(
      fetch(req).then(function (res) {
        try {
          var copy = res.clone();
          caches.open(CACHE).then(function (c) { c.put('/m/', copy); });
        } catch (err) {}
        return res;
      }).catch(function () {
        return caches.match('/m/').then(function (r) {
          return r || caches.match(SHELL[0]);
        });
      })
    );
    return;
  }

  // Player logic must never be served stale after a deploy — a cached old
  // player.js is indistinguishable from "music doesn't play".
  if (path === "/m/player.js") {
    e.respondWith(
      fetch(req).then(function (res) {
        if (res && res.ok) {
          try {
            var copy = res.clone();
            caches.open(CACHE).then(function (c) { c.put(req, copy); });
          } catch (err) {}
        }
        return res;
      }).catch(function () { return caches.match(req); })
    );
    return;
  }

  // Same-origin static assets: cache first, refresh in the background.
  e.respondWith(
    caches.match(req).then(function (hit) {
      var net = fetch(req).then(function (res) {
        if (res && res.ok) {
          try {
            var copy = res.clone();
            caches.open(CACHE).then(function (c) { c.put(req, copy); });
          } catch (err) {}
        }
        return res;
      }).catch(function () { return hit; });
      return hit || net;
    })
  );
});
