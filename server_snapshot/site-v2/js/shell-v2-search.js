/* Волна F-2: глобальный поиск в шапке.
   Подключённый режим — GET /search (сервер, casefold по кириллице);
   предпросмотр мокапа — локальный фильтр KBData с той же формой ответа.
   Переходы по результату: клиент — раздел «Клиенты» + событие kb:open-client
   (insights открывает дровер), сделка — KBBoard.open (id строго строкой),
   поставщик — раздел «Поставщики». Никаких inline-обработчиков: CSP v2. */
(function () {
    'use strict';

    var input = document.getElementById('v2-search');
    if (!input) return;
    var wrap = input.closest('.v2-search');
    var panel = document.createElement('div');
    panel.className = 'v2-search-panel';
    panel.id = 'v2-search-panel';
    panel.hidden = true;
    panel.setAttribute('role', 'listbox');
    panel.setAttribute('aria-label', 'Результаты поиска');
    wrap.appendChild(panel);
    // A3: пустое состояние («ничего не найдено») живёт ВНЕ списка: внутри
    // role="listbox" такой текст читается как ещё один option. Отдельная
    // коробка выглядит так же (тот же класс), но не является списком.
    var emptyBox = document.createElement('div');
    emptyBox.className = 'v2-search-panel';
    emptyBox.id = 'v2-search-empty';
    emptyBox.hidden = true;
    emptyBox.setAttribute('role', 'status');
    emptyBox.setAttribute('aria-live', 'polite');
    wrap.appendChild(emptyBox);

    var timer = 0;
    var results = [];   // плоский список строк панели — для стрелок и Enter
    var activeIndex = -1;
    var seq = 0;        // номер запроса: ответы приходят не по порядку —
                        // рисует панель только самый свежий (аудит 31.10)

    // Свой крестик сброса: WebKit рисует свой синим, а в палитре v2 такого
    // цвета нет (см. shell-v2-search.css). Показывается, когда в поле есть текст.
    var clearBtn = document.createElement('button');
    clearBtn.type = 'button';
    clearBtn.className = 'v2-search-clear';
    clearBtn.setAttribute('aria-label', 'Очистить поиск');
    clearBtn.textContent = '×';
    wrap.appendChild(clearBtn);

    function syncClear() {
        wrap.classList.toggle('has-value', Boolean(input.value));
    }
    clearBtn.addEventListener('click', function () {
        input.value = '';
        closePanel();
        syncClear();
        input.focus();
    });
    syncClear();

    function connected() {
        return Boolean(window.V2Api && window.V2Api.token());
    }

    function esc(s) {
        return String(s == null ? '' : s)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;')
            .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    // --- демо-режим прототипа: та же форма ответа, что у GET /search ---
    function localSearch(q) {
        var needle = q.trim().toLowerCase();
        var empty = { clients: [], cards: [], suppliers: [] };
        if (!needle || !window.KBData) return Promise.resolve(empty);
        var match = function (t) { return t && String(t).toLowerCase().indexOf(needle) >= 0; };
        var cap = function (arr) { return arr.slice(0, 5); };
        var clients = cap((window.KBData.clients || []).filter(function (c) {
            return match(c.name) || match(c.phone) || match(c.unp);
        }).map(function (c) {
            return { id: c.id, name: c.name, phone: c.phone, unp: c.unp };
        }));
        var cards = cap((window.KBData.cards || []).filter(function (c) {
            var cl = window.KBData.clientById ? window.KBData.clientById(c.clientId) : null;
            return match(c.title) || match(cl && cl.name) || q.trim() === String(c.id);
        }).map(function (c) {
            var cl = window.KBData.clientById ? window.KBData.clientById(c.clientId) : null;
            return { id: c.id, title: c.title, status: c.status, client_name: cl ? cl.name : null };
        }));
        var suppliers = cap((window.KBData.suppliers || []).filter(function (s) {
            return match(s.name) || match(s.phone) || match(s.unp);
        }).map(function (s) {
            return { id: s.id, name: s.name, phone: s.phone, unp: s.unp };
        }));
        return Promise.resolve({ clients: clients, cards: cards, suppliers: suppliers });
    }

    function runSearch(q) {
        var promise = connected()
            ? window.V2Api.api('/search?q=' + encodeURIComponent(q))
            : localSearch(q);
        // Аудит 31.10: без гварды медленный ответ на ранний запрос
        // перезаписывал панель для уже исправленного текста (debounce
        // сужает окно, но не закрывает). Рисует только последний запрос.
        var my = ++seq;
        return promise.then(function (data) {
            if (my !== seq) return;
            render(q, data || {});
        }).catch(function () {
            if (my !== seq) return;
            render(q, null);
        });
    }

    function render(q, data) {
        results = [];
        activeIndex = -1;
        // A3: список перестроен — активного элемента больше нет, ссылку
        // на него снимаем, иначе aria-activedescendant указывал бы на
        // удалённый узел.
        input.removeAttribute('aria-activedescendant');
        // list — data или пустой объект: render() зовётся и с data=null
        // (ошибка запроса), и без него чтение data.clients роняло функцию
        // до показа пустого состояния.
        var list = data || {};
        var groups = [
            { key: 'clients', title: 'Клиенты', rows: list.clients || [] },
            { key: 'cards', title: 'Сделки', rows: list.cards || [] },
            { key: 'suppliers', title: 'Поставщики', rows: list.suppliers || [] }
        ];
        var html = '';
        var hasResults = false;
        groups.forEach(function (g) {
            if (!g.rows.length) return;
            hasResults = true;
            var rowsHtml = '';
            g.rows.forEach(function (row) {
                var idx = results.length;
                results.push({ kind: g.key, id: row.id });
                var main, sub;
                if (g.key === 'clients') {
                    main = row.name;
                    sub = [row.phone, row.unp].filter(Boolean).join(' · ');
                } else if (g.key === 'cards') {
                    main = '#' + row.id + ' · ' + (row.title || '');
                    sub = [row.status, row.client_name].filter(Boolean).join(' · ');
                } else {
                    main = row.name;
                    sub = [row.unp, row.phone].filter(Boolean).join(' · ');
                }
                // A3: у каждого option свой id — на него ссылается
                // aria-activedescendant у поля ввода.
                rowsHtml += '<button type="button" class="v2-search-row" role="option" id="v2-sr-opt-' + idx + '" aria-selected="false" data-idx="' + idx + '">' +
                    '<span class="main">' + esc(main) + '</span>' +
                    (sub ? '<span class="sub">' + esc(sub) + '</span>' : '') +
                    '</button>';
            });
            // A3: группа — role="group" с подписью. Заголовок внутри группы
            // скрыт от скринридера (подпись группы его заменяет), иначе он
            // читается дважды.
            html += '<div role="group" aria-label="' + esc(g.title) + '">' +
                '<div class="v2-search-group" aria-hidden="true">' + esc(g.title) + '</div>' +
                rowsHtml + '</div>';
        });
        if (hasResults) {
            emptyBox.hidden = true;
            emptyBox.innerHTML = '';
            panel.innerHTML = html;
            panel.hidden = false;
            input.setAttribute('aria-expanded', 'true');
        } else {
            // Пустое состояние — вне role="listbox".
            panel.innerHTML = '';
            panel.hidden = true;
            emptyBox.hidden = false;
            // Пустое состояние — компонент .empty-state, как на всех других
            // экранах (канон от 29.12): иконка + текст. Неудачный запрос —
            // тоже состояние экрана, и оформляется он компонентом .error-state
            // (иконка сбоя, красный акцент). Раньше отказ был отдельным
            // классом .v2-search-empty и отличался от «ничего не найдено»
            // только словами.
            emptyBox.innerHTML = data === null
                ? '<p class="error-state">Не удалось выполнить поиск</p>'
                : '<p class="empty-state">Ничего не найдено</p>';
            // Списка (aria-controls) нет — комбобокс свернут, сообщение
            // объявляет сама живая область emptyBox.
            input.setAttribute('aria-expanded', 'false');
        }
    }

    function setActive(index) {
        var rows = panel.querySelectorAll('.v2-search-row');
        if (!rows.length) {
            activeIndex = -1;
            input.removeAttribute('aria-activedescendant');
            return;
        }
        activeIndex = (index + rows.length) % rows.length;
        rows.forEach(function (row, i) {
            var active = i === activeIndex;
            row.classList.toggle('active', active);
            row.setAttribute('aria-selected', String(active));
        });
        var activeRow = rows[activeIndex];
        // A3: фокус остаётся в поле ввода, поэтому активный результат
        // объявляется через aria-activedescendant — без него скринридер
        // молчал при переборе стрелками.
        if (activeRow && activeRow.id) input.setAttribute('aria-activedescendant', activeRow.id);
        else input.removeAttribute('aria-activedescendant');
        activeRow.scrollIntoView({ block: 'nearest' });
    }

    function closePanel() {
        panel.hidden = true;
        panel.innerHTML = '';
        emptyBox.hidden = true;
        emptyBox.innerHTML = '';
        results = [];
        activeIndex = -1;
        // A3: список закрыт — ссылка на активный option больше не нужна.
        input.removeAttribute('aria-activedescendant');
        input.setAttribute('aria-expanded', 'false');
    }

    // KBData хранит клиентские id с префиксом ('cl-N', как 'sup-N' у
    // поставщиков), а /search отдаёт серверные числа — сводим по числовому
    // суффиксу, как это делает диалог закупок (волна D-3).
    function clientIdFor(serverId) {
        var s = String(serverId);
        var clients = (window.KBData && window.KBData.clients) || [];
        for (var i = 0; i < clients.length; i++) {
            var id = String(clients[i].id);
            if (id === s || id.replace(/^\D+/, '') === s) return id;
        }
        return s;
    }

    function openResult(r) {
        closePanel();
        // kind — ключ группы ('clients'/'cards'/'suppliers'), как в render().
        if (r.kind === 'clients') {
            location.hash = '#clients';
            document.dispatchEvent(new CustomEvent('kb:open-client', { detail: { id: clientIdFor(r.id) } }));
        } else if (r.kind === 'cards') {
            window.KBBoard.open(String(r.id));
        } else {
            location.hash = '#suppliers';
        }
        input.blur();
    }

    panel.addEventListener('click', function (e) {
        var row = e.target.closest('.v2-search-row');
        if (row) openResult(results[Number(row.dataset.idx)]);
    });

    input.addEventListener('input', function () {
        syncClear();
        clearTimeout(timer);
        if (!input.value.trim()) { closePanel(); return; }
        timer = setTimeout(function () { runSearch(input.value); }, 300);
    });

    input.addEventListener('keydown', function (e) {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            if (!results.length) return;
            e.preventDefault();
            setActive(activeIndex + (e.key === 'ArrowDown' ? 1 : -1));
        } else if (e.key === 'Enter') {
            e.preventDefault();
            var r = results[activeIndex >= 0 ? activeIndex : 0];
            if (r) openResult(r);
        } else if (e.key === 'Escape') {
            closePanel();
        }
    });

    // Клик мимо панели закрывает её; фокус в поле — панель живёт.
    document.addEventListener('click', function (e) {
        if ((!panel.hidden || !emptyBox.hidden) && !wrap.contains(e.target)) closePanel();
    });
    input.addEventListener('focus', function () {
        if (!input.value.trim()) return;
        if (panel.innerHTML) panel.hidden = false;
        else if (emptyBox.innerHTML) emptyBox.hidden = false;
    });

    // Ctrl+K / Cmd+K — стандартный хоткей поиска.
    document.addEventListener('keydown', function (e) {
        if (!(e.ctrlKey || e.metaKey) || e.key !== 'k' && e.key !== 'K' && e.code !== 'KeyK') return;
        e.preventDefault();
        input.focus();
        input.select();
    });
})();
