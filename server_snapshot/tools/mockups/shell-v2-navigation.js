/* Prototype-only hash routing. No production routes, storage or API calls. */
(() => {
    'use strict';
    const routes = {
        board: { view: 'board', title: 'Доска сделок' },
        day: { view: 'day', title: 'Пульт дня' },
        tasks: { view: 'tasks', title: 'Задачи' },
        fin: { view: 'fin', title: 'Финансы' },
        clients: { view: 'clients', title: 'Клиенты' },
        suppliers: { view: 'suppliers', title: 'Поставщики' },
        admin: { view: 'admin', title: 'Админ-панель' }
    };
    // Календарь — часть экрана «Задачи»; старый адрес ведёт туда же.
    const legacy = { calendar: 'tasks' };
    const links = [...document.querySelectorAll('.rail [data-view]')];
    const title = document.getElementById('shell-title');
    const content = document.getElementById('shell-content');
    let frame;

    // Тема помнится между сессиями; на file:// localStorage может быть
    // недоступен — молча работаем без сохранения.
    const THEME_KEY = 'kb-theme';
    try {
        const savedTheme = localStorage.getItem(THEME_KEY);
        if (savedTheme === 'dark' || savedTheme === 'light') {
            document.documentElement.dataset.theme = savedTheme;
            document.getElementById('theme-btn').setAttribute('aria-pressed', String(savedTheme === 'dark'));
        }
    } catch (e) { /* нет хранилища — тема сессионная */ }

    function render(focus = false) {
        // V9: дровер сделки — <dialog> вне скрытых видов, при смене раздела
        // закрываем его, иначе он висит поверх «Финансов» и других разделов.
        const openDialog = document.getElementById('kb-dialog');
        if (openDialog && openDialog.open) openDialog.close();
        let key = location.hash.slice(1);
        // Состояние доски (q/store/mode) живёт после «?» и разбирается board.js.
        const queryAt = key.indexOf('?');
        if (queryAt >= 0) key = key.slice(0, queryAt);
        if (Object.hasOwn(legacy, key)) {
            key = legacy[key];
            history.replaceState(null, '', '#' + key);
        }
        if (!Object.hasOwn(routes, key)) {
            key = 'board';
            history.replaceState(null, '', '#board');
        }
        const route = routes[key];
        // Prepaint CSS выбирает первый кадр по этому же атрибуту; после
        // навигации его нужно обновить, иначе !important оставит старый view.
        document.documentElement.dataset.v2Route = key;
        document.querySelectorAll('.view').forEach(view => {
            const active = view.id === 'view-' + route.view;
            view.hidden = !active;
            view.classList.toggle('active', active);
        });
        links.forEach(link => {
            const active = link.dataset.view === key;
            link.classList.toggle('active', active);
            if (active) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        });
        title.textContent = route.title;
        document.title = route.title + ' — Свет в доме';
        cancelAnimationFrame(frame);
        frame = requestAnimationFrame(() => {
            if (focus) content.focus({ preventScroll: true });
            window.scrollTo(0, 0);
            // Keep the active destination in the one mobile navigation strip.
            const current = links.find(link => link.dataset.view === key);
            if (matchMedia('(max-width: 720px)').matches) {
                const rail = document.querySelector('.rail');
                rail.scrollLeft += current.getBoundingClientRect().left - rail.getBoundingClientRect().left - 8;
            }
        });
    }
    links.forEach(link => link.addEventListener('click', event => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (location.hash !== link.hash) history.pushState(null, '', link.hash);
        render(true);
    }));
    // hashchange also covers back/forward through same-document history.
    window.addEventListener('hashchange', () => render(true));
    document.querySelector('.shell-skip').addEventListener('click', event => {
        event.preventDefault();
        content.focus({ preventScroll: true });
        if (!document.getElementById('view-board').classList.contains('active')) content.scrollIntoView();
    });
    const theme = document.getElementById('theme-btn');
    theme.addEventListener('click', () => {
        const root = document.documentElement;
        const dark = root.dataset.theme !== 'dark';
        // Смена темы без кроссфейда: на 2 кадра глушим переходы
        // (одного rAF мало — он срабатывает до repaint).
        root.classList.add('theme-switching');
        root.dataset.theme = dark ? 'dark' : 'light';
        theme.setAttribute('aria-pressed', String(dark));
        requestAnimationFrame(() => requestAnimationFrame(() => root.classList.remove('theme-switching')));
        try { localStorage.setItem(THEME_KEY, dark ? 'dark' : 'light'); } catch (e) { /* сессионная тема */ }
    });
    // Высота шапки — якорь для «липких» блоков: карточка клиента в
    // «Клиентах» едет вместе со списком и должна встать ровно под
    // шапкой, а не уехать под неё. Меряем на месте — шапка меняет
    // высоту (перенос строки на узком экране, длинный ник в плашке).
    const topbar = document.querySelector('.topbar');
    function syncStickyTop() {
        if (!topbar) return;
        const h = Math.round(topbar.getBoundingClientRect().height);
        document.documentElement.style.setProperty('--v2-sticky-top', h + 'px');
    }
    if (topbar) {
        syncStickyTop();
        window.addEventListener('resize', syncStickyTop);
        // Шапка липкая и переезжает при смене раздела — ResizeObserver
        // ловит её рост сам (смена темы, длинный ник, перенос строки).
        if (window.ResizeObserver) new ResizeObserver(syncStickyTop).observe(topbar);
    }
    render();
})();
