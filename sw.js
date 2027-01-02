const CACHE_NAME = 'hk-moto-parking-v10';
const ASSETS = [
  './',
  './index.html',
  './spots.json',
  './status.json',
  './changelog.json',
  './manifest.json',
  './icon-192.png',
  './icon-512.png',
  './apple-touch-icon.png'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const url = event.request.url;
  if (event.request.method !== 'GET') return;
  // Don't cache live address lookup or map tiles aggressively in SW
  if (url.includes('als.gov.hk') || url.includes('map.gov.hk') || url.includes('nominatim.openstreetmap.org') || url.includes('basemaps.cartocdn.com') || url.includes('tile.openstreetmap.org') || url.includes('hkmapservice.gov.hk') || url.includes('arcgisonline.com')) return;
  event.respondWith(
    fetch(event.request)
      .then((resp) => {
        if (resp && resp.status === 200) {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone));
        }
        return resp;
      })
      .catch(() => caches.match(event.request).then((cached) => cached || caches.match('./index.html')))
  );
});
