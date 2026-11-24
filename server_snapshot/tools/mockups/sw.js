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
const CACHE = '__CACHE_NAME__';
const SHELL = __SHELL__;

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
