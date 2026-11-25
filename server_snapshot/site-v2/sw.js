// site-v2: офлайн-оболочка CRM (по образцу CRM Call).
//
// Правила кэша:
// - API и всё вне области действия worker'а НИКОГДА не кэшируются: данные
//   живые, кэш данных — источник ошибок.
// - HTML — network-first: он держит актуальные штампы ?v= после деплоя, и
//   старый HTML из кэша отдал бы пользователю прежнюю версию.
// - Штампованная статика (css/js с ?v=) и шрифты — cache-first: URL меняется
//   при каждой сборке, содержимое неизменяемо.
// - Офлайн: навигация отдаёт кэшированный index.html, остальное — честный
//   503 (не HTML: браузер не должен разбирать страницу как модуль).
//
// Список оболочки и имя кэша подставляет сборщик (tools/build_site_v2.py) по
// фактическим файлам сборки; tools/check_sw_shell.py проверяет, что список не
// разошёлся с деревом.
const CACHE = 'crm-v2-shell-7e4c9ac1c8';
const SHELL = [
    "./",
    "./css/shell-v2-base.css?v=7e4c9ac1c8",
    "./css/shell-v2-board.css?v=7e4c9ac1c8",
    "./css/shell-v2-card.css?v=7e4c9ac1c8",
    "./css/shell-v2-controls.css?v=7e4c9ac1c8",
    "./css/shell-v2-management.css?v=7e4c9ac1c8",
    "./css/shell-v2-navigation.css?v=7e4c9ac1c8",
    "./css/shell-v2-payment.css?v=7e4c9ac1c8",
    "./css/shell-v2-procurement.css?v=7e4c9ac1c8",
    "./css/shell-v2-search.css?v=7e4c9ac1c8",
    "./css/shell-v2-select.css?v=7e4c9ac1c8",
    "./js/shell-v2-board.js?v=7e4c9ac1c8",
    "./js/shell-v2-data.js?v=7e4c9ac1c8",
    "./js/shell-v2-fin.js?v=7e4c9ac1c8",
    "./js/shell-v2-insights.js?v=7e4c9ac1c8",
    "./js/shell-v2-management.js?v=7e4c9ac1c8",
    "./js/shell-v2-navigation.js?v=7e4c9ac1c8",
    "./js/shell-v2-payment.js?v=7e4c9ac1c8",
    "./js/shell-v2-search.js?v=7e4c9ac1c8",
    "./js/shell-v2-select.js?v=7e4c9ac1c8",
    "./js/v2/api.js?v=7e4c9ac1c8",
    "./js/v2/boot.js?v=7e4c9ac1c8",
    "./js/v2/head.js?v=7e4c9ac1c8",
    "./fonts/IBMPlexMono-400-cyrillic-ext.woff2",
    "./fonts/IBMPlexMono-400-cyrillic.woff2",
    "./fonts/IBMPlexMono-400-latin-ext.woff2",
    "./fonts/IBMPlexMono-400-latin.woff2",
    "./fonts/IBMPlexMono-600-cyrillic-ext.woff2",
    "./fonts/IBMPlexMono-600-cyrillic.woff2",
    "./fonts/IBMPlexMono-600-latin-ext.woff2",
    "./fonts/IBMPlexMono-600-latin.woff2",
    "./fonts/manrope-var-cyrillic-ext.woff2",
    "./fonts/manrope-var-cyrillic.woff2",
    "./fonts/manrope-var-latin-ext.woff2",
    "./fonts/manrope-var-latin.woff2"
];

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE)
            .then((cache) => cache.addAll(SHELL))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
            .then(() => self.clients.claim())
    );
});

// Штамп ?v= — признак неизменяемого файла: содержимое по этому URL больше
// не меняется, можно отдавать из кэша сразу.
const isStamped = (url) => url.searchParams.has('v');

// Вне области worker'а — API и служебные пути: мимо кэша полностью.
// scope — полный URL, а путь сравниваем с его pathname.
const SCOPE_PATH = new URL(self.registration.scope).pathname;

self.addEventListener('fetch', (event) => {
    const request = event.request;
    if (request.method !== 'GET') return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;
    if (!url.pathname.startsWith(SCOPE_PATH)) return;
    event.respondWith(isStamped(url) ? cacheFirst(request) : networkFirst(request));
});

// Неизменяемое: отдаём из кэша, в сеть идём только если кэша нет.
async function cacheFirst(request) {
    const cached = await caches.match(request);
    if (cached) return cached;
    const response = await fetch(request);
    if (response && response.ok) {
        const cache = await caches.open(CACHE);
        cache.put(request, response.clone());
    }
    return response;
}

// HTML и всё без штампа: сеть вперёд, кэш — страховка на офлайн.
async function networkFirst(request) {
    try {
        const response = await fetch(request);
        if (response && response.ok) {
            const cache = await caches.open(CACHE);
            cache.put(request, response.clone());
        }
        return response;
    } catch (error) {
        const cached = await caches.match(request);
        if (cached) return cached;
        if (request.mode === 'navigate') {
            const page = await caches.match(new URL('./index.html', SCOPE_PATH).href);
            if (page) return page;
        }
        return offline();
    }
}

// Офлайн-ответ для некешированного ресурса: пустой ответ нужного типа,
// чтобы браузер не пытался разобрать HTML как модуль.
function offline() {
    return new Response('', {
        status: 503,
        statusText: 'Offline',
        headers: {'Content-Type': 'text/plain; charset=utf-8'},
    });
}
