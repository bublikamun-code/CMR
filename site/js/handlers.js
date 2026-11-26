// === handlers.js — единая точка навешивания обработчиков ===
// CSP без 'unsafe-inline' (аудит 06.09, С5): все onclick/onchange в HTML и в
// JS-шаблонах заменены на декларативные атрибуты data-handler/data-tab/data-arg.
// Этот файл грузится ПОСЛЕДНИМ (defer) на всех страницах: делегирование на
// document покрывает и контент, отрисованный динамически после загрузки.
(function() {
    'use strict';

    // === SIDEBAR TOGGLE (общий сайдбар всех страниц) ===
    // admin_page.js определяет свою (упрощённую) версию — не перекрываем её.
    if (!window.toggleSidebar) {
        window.toggleSidebar = function() {
            const sidebar = document.getElementById('app-sidebar');
            if (!sidebar) return;
            const toggle = sidebar.querySelector('.sidebar-toggle');
            sidebar.classList.toggle('collapsed');
            const isCollapsed = sidebar.classList.contains('collapsed');
            if (toggle) {
                toggle.innerHTML = isCollapsed
                    ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>'
                    : '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>';
                toggle.setAttribute('aria-label', isCollapsed ? 'Развернуть меню' : 'Свернуть меню');
            }
            try { localStorage.setItem('crm_sidebar_collapsed', isCollapsed ? '1' : '0'); }
            catch (e) {}
        };
    }

    (function restoreSidebar() {
        let saved = null;
        try { saved = localStorage.getItem('crm_sidebar_collapsed'); } catch (e) {}
        // FIX 2026-09-03 (аудит): на узких экранах без явного выбора
        // пользователя сайдбар свёрнут — больше места таблицам.
        if (saved === '1' || saved === 'true' || (saved === null && window.innerWidth <= 1100)) {
            const sidebar = document.getElementById('app-sidebar');
            if (sidebar) {
                sidebar.classList.add('collapsed');
                const toggle = sidebar.querySelector('.sidebar-toggle');
                if (toggle) {
                    toggle.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>';
                    toggle.setAttribute('aria-label', 'Развернуть меню');
                }
            }
        }
    })();

    // === ДЕЛЕГИРОВАНИЕ data-handler ===
    // <button data-handler="SettingsUI.createObj"> — без аргумента
    // <button data-handler="SettingsUI.openObj" data-arg="5"> — один аргумент
    // (числовые значения приводятся к Number). Случаи с несколькими
    // аргументами или составные действия биндятся программно в своих модулях.

    function coerceArg(raw) {
        if (raw === undefined || raw === '') return undefined;
        return /^-?\d+(\.\d+)?$/.test(raw) ? Number(raw) : raw;
    }

    document.addEventListener('click', function(e) {
        const el = e.target.closest('[data-handler]');
        if (!el) return;
        const path = el.dataset.handler;
        // Фикс аудита 10.09: метод зовётся на своём объекте-владельце.
        // Раньше был голый fn(), и внутри SettingsUI.* терялся this —
        // после успешного запроса падало this.loadX(), списки не
        // обновлялись, у «Открыть» воркфлоу всегда пустые панели.
        let owner = window;
        let key = path;
        const dot = path.lastIndexOf('.');
        if (dot > -1) {
            for (const part of path.slice(0, dot).split('.')) {
                if (owner == null) break;
                owner = owner[part];
            }
            key = path.slice(dot + 1);
        }
        const fn = owner == null ? null : owner[key];
        if (typeof fn !== 'function') {
            console.warn('handlers: обработчик не найден:', path);
            return;
        }
        // Ссылки-«кнопки» (<a href="#") не должны вести по href.
        if (el.tagName === 'A') e.preventDefault();
        const call = (...args) => fn.apply(owner, args);
        if (el.dataset.arg !== undefined) {
            call(coerceArg(el.dataset.arg));
            return;
        }
        // Несколько аргументов: data-args="2026,8,14" (только простые значения
        // без запятых внутри — числа/короткие токены).
        if (el.dataset.args) {
            call(...el.dataset.args.split(',').map(coerceArg));
            return;
        }
        call();
    });

    // === КЛАВИАТУРНЫЙ ЭКВИВАЛЕНТ data-handler (аудит доступности 26.11, C3) ===
    // Конвенция data-handler работала только по клику: элемент с data-handler
    // не попадал в табуляцию, а Enter/Space на нём ничего не делали.
    // Ниже — единый обработчик keydown на документ (работает и для статической
    // разметки, и для отрисованной скриптами) и «улучшатель» для динамики.

    // Нативно активируемые элементы: браузер сам шлёт click по Enter/Space,
    // перехват дал бы двойной вызов обработчика.
    function isNativeActivatable(el) {
        if (!el || el.nodeType !== 1) return false;
        if (el.tagName === 'A') return el.hasAttribute('href');
        return el.matches('BUTTON, INPUT, SELECT, TEXTAREA, SUMMARY, OPTION');
    }

    document.addEventListener('keydown', function(e) {
        if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return;
        const t = e.target;
        if (!t || !t.closest) return;
        // Фокус внутри поля ввода/выбора — клавиши принадлежат полю,
        // а не действию, которое висит на родителе.
        if (t.closest('input, textarea, select')) return;
        if (t.isContentEditable) return;
        const el = t.closest('[data-handler]');
        if (!el) return;
        // Нативные элементы активируются браузером сами — не перехватываем.
        if (isNativeActivatable(el)) return;
        e.preventDefault();
        el.click();
    });

    // === «УЛУЧШАТЕЛЬ» ДОСТУПНОСТИ ДЛЯ ДИНАМИЧЕСКИХ [data-handler] ===
    // Элементы, отрисованные скриптами после загрузки страницы, тоже должны
    // стать клавиатурными. Помечаем обработанные, чтобы не навешивать дубли.
    const KB_FLAG = 'data-kb-enhanced';

    function enhanceHandlerElement(el) {
        if (!el || el.nodeType !== 1) return;
        if (el.hasAttribute(KB_FLAG)) return;
        el.setAttribute(KB_FLAG, '1');
        if (isNativeActivatable(el)) return;
        // У элемента уже есть роль или табуляция — свои не навязываем.
        if (el.hasAttribute('role') || el.hasAttribute('tabindex')) return;
        const tag = el.tagName;
        if (tag === 'TR' || tag === 'TD' || tag === 'TH') {
            // Строка/ячейка: роль НЕ меняем — семантика таблиц должна остаться.
            el.setAttribute('tabindex', '0');
        } else {
            el.setAttribute('role', 'button');
            el.setAttribute('tabindex', '0');
        }
    }

    function enhanceHandlerTree(root) {
        if (!root || root.nodeType !== 1) return;
        if (root.matches && root.matches('[data-handler]')) enhanceHandlerElement(root);
        if (!root.querySelectorAll) return;
        root.querySelectorAll('[data-handler]').forEach(enhanceHandlerElement);
    }

    function startKeyboardEnhancer() {
        if (!document.body) return;
        // Один проход по статическому HTML.
        enhanceHandlerTree(document.body);
        if (typeof MutationObserver !== 'function') return;
        // И наблюдатель за добавлением узлов — для динамической разметки.
        const observer = new MutationObserver(function(mutations) {
            mutations.forEach(function(m) {
                m.addedNodes.forEach(function(node) {
                    if (node.nodeType === 1) enhanceHandlerTree(node);
                });
            });
        });
        observer.observe(document.body, { childList: true, subtree: true });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', startKeyboardEnhancer);
    } else {
        startKeyboardEnhancer();
    }

    // === ДЕЛЕГИРОВАНИЕ data-change (onchange у инпутов/селектов) ===
    // data-change="TasksUI.toggleDone" data-arg="5" — один аргумент;
    // data-change-checked — добавить el.checked; data-change-value — el.value.
    document.addEventListener('change', function(e) {
        const el = e.target.closest('[data-change]');
        if (!el) return;
        const path = el.dataset.change;
        // Фикс аудита 10.09: как и в click выше — вызов на владельце.
        let owner = window;
        let key = path;
        const dot = path.lastIndexOf('.');
        if (dot > -1) {
            for (const part of path.slice(0, dot).split('.')) {
                if (owner == null) break;
                owner = owner[part];
            }
            key = path.slice(dot + 1);
        }
        const fn = owner == null ? null : owner[key];
        if (typeof fn !== 'function') {
            console.warn('handlers: обработчик не найден:', path);
            return;
        }
        const call = (...args) => fn.apply(owner, args);
        const args = [coerceArg(el.dataset.arg)];
        if (el.hasAttribute('data-change-checked')) args.push(el.checked);
        if (el.hasAttribute('data-change-value')) args.push(el.value);
        call(...args);
    });

    // === ВКЛАДКИ НАСТРОЕК ===
    // index.html (SPA): SettingsUI.switchTab(tab); settings.html: локальный
    // switchTab(tab, btn) из settings_page.js.
    document.querySelectorAll('[data-tab]').forEach(function(btn) {
        btn.addEventListener('click', function() {
            const tab = btn.dataset.tab;
            if (window.SettingsUI && typeof SettingsUI.switchTab === 'function') {
                SettingsUI.switchTab(tab);
            } else if (typeof window.switchTab === 'function') {
                switchTab(tab, btn);
            }
        });
    });

    // === КАНБАН: переключение вида и фильтры ===
    // Бывшие onclick="switchKanbanView('board'|'list')" и onchange="applyKanbanFilters()".
    const viewBoard = document.getElementById('view-board');
    const viewList = document.getElementById('view-list');
    if (typeof window.switchKanbanView === 'function') {
        if (viewBoard) viewBoard.addEventListener('click', function() { switchKanbanView('board'); });
        if (viewList) viewList.addEventListener('click', function() { switchKanbanView('list'); });
    }
    if (typeof window.applyKanbanFilters === 'function') {
        ['filter-store', 'filter-amount-min', 'filter-amount-max', 'filter-client', 'filter-priority']
            .forEach(function(id) {
                const el = document.getElementById(id);
                if (el) el.addEventListener('change', applyKanbanFilters);
            });
    }

    // === БРАУЗЕРНЫЕ УВЕДОМЛЕНИЯ (только index: crmOn из crm_store.js) ===
    // Бывший инлайн-блок конца index.html, без изменений по поведению.
    if (window.crmOn) {
        function requestNotificationPermission() {
            if ('Notification' in window && Notification.permission === 'default') {
                Notification.requestPermission();
            }
        }
        function sendBrowserNotification(title, body, icon) {
            if ('Notification' in window && Notification.permission === 'granted') {
                new Notification(title, { body: body, icon: icon || '/favicon.ico' });
            }
        }
        document.addEventListener('DOMContentLoaded', function() {
            setTimeout(requestNotificationPermission, 3000);
        });
        // Уведомления о новых сделках. Источник данных — периодический опрос
        // в js/realtime.js (WebSocket не используется), событие приходит после
        // каждой успешной загрузки доски.
        crmOn('kanban:loaded', function(data) {
            const prev = parseInt(sessionStorage.getItem('kanban_card_count') || '0');
            if (prev > 0 && data.count > prev) {
                sendBrowserNotification('Новая сделка', 'Добавлена новая сделка на Kanban-доске');
            }
            sessionStorage.setItem('kanban_card_count', data.count);
        });
    }
})();
