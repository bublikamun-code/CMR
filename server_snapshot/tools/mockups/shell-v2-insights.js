/* ============================================================
   Пульт дня и «Клиент 360»: считаются из тех же коллекций KBData,
   что и доска (на собранном сайте — из CRM, в предпросмотре мокапов —
   из shell-v2-data.js), и обновляются вместе с ней.
   Кнопки «Открыть» переключаются на доску и открывают карточку.
   Превью: задачи, печати и создание сделок остаются образцами.
   ============================================================ */
(function () {
    'use strict';
    var D = window.KBData;

    // «Только мои» (id пользователя или null), активная вкладка «Клиента 360»,
    // показываемый месяц календаря — он открывается на текущем.
    var myUser = null;
    var clTab = 'deals';
    var calStart = todayUTC();
    var cal = { y: calStart.getUTCFullYear(), m: calStart.getUTCMonth() };
    // Фильтр списка задач: 'all' | 'overdue' (паритет с прежним фронтом:
    // просрочена невыполненная задача с истёкшим сроком).
    var taskFilter = 'all';

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }
    // ── Ролевая видимость (пункт 9 плана) ───────────────────────────────
    // Разрушающие действия, закрытые на сервере ролью admin, помечаются
    // data-admin-only, а скрывает их одна функция загрузчика — V2Role.apply
    // (v2-boot-template.js). Тот же приём, что на доске (shell-v2-board.js,
    // applyRoleMarks): вызов идемпотентен, поэтому повторяется после каждой
    // перерисовки своих узлов. В предпросмотре мокапа (file://, ?demo=1)
    // загрузчика нет — молчим, там интерфейс показывают целиком намеренно.
    function applyRoleMarks(root) {
        if (window.V2Role && window.V2Role.apply) window.V2Role.apply(root);
    }
    // ── Текст ошибки сервера ────────────────────────────────────────────
    // Тот же текст, что на доске (shell-v2-board.js, reasonText): общий слой
    // API нормализует detail в строку — KBApi.errorText (v2-api-template.js),
    // поэтому 422 печатает «Сумма должна быть больше нуля», а не
    // «[object Object]» (аудит 27.12.2026). Локальный фолбэк нужен там, где
    // KBApi нет (предпросмотр мокапа) и для ошибок, собранных на клиенте:
    // он умеет и строку, и массив detail (422), и объект с detail.
    var ERROR_MSGS = {
        'Field required': 'обязательное поле',
        'Input should be a valid string': 'ожидалась строка',
        'Input should be a valid integer': 'ожидалось целое число',
        'Input should be a valid number': 'ожидалось число',
        'Input should be a valid boolean': 'ожидалось да или нет',
        'Input should be a valid list': 'ожидался список',
        'Input should be a valid date': 'ожидалась дата',
        'Input should be greater than 0': 'значение должно быть больше нуля'
    };
    // Имя поля из loc: ['body', 'items', 0, 'amount'] → 'items[0].amount'.
    function errorFieldName(loc) {
        if (!Array.isArray(loc)) return '';
        var parts = loc.map(function (p) { return String(p); });
        if (parts.length && ['body', 'query', 'path', 'header', 'cookie'].indexOf(parts[0]) !== -1) parts.shift();
        var name = '';
        parts.forEach(function (p) {
            if (/^\d+$/.test(p)) { name += '[' + p + ']'; return; }
            if (name) name += '.';
            name += p;
        });
        return name;
    }
    // Одна ошибка валидации — строкой для показа.
    function errorItemText(item) {
        if (item === null || item === undefined) return '';
        if (typeof item === 'string') return item.trim();
        if (typeof item !== 'object') return String(item);
        var msg = String(item.msg || item.message || item.error || '').trim();
        // Наши валидаторы говорят по-русски, pydantic оборачивает их в
        // «Value error, …» — обёртку снимаем, текст оставляем как есть.
        var valueError = /^value error,\s*/i.exec(msg);
        if (valueError) return msg.slice(valueError[0].length).trim();
        if (ERROR_MSGS[msg]) msg = ERROR_MSGS[msg];
        else if (/^Input should be /.test(msg)) msg = 'неверное значение';
        if (!msg && item.type === 'missing') msg = 'обязательное поле';
        var name = errorFieldName(item.loc);
        if (name && msg) return 'Поле ' + name + ': ' + msg;
        if (name) return 'Поле ' + name;
        return msg;
    }
    // Текст ошибки для показа: строка, массив detail (422) или объект с detail.
    function humanErrorText(err, fallback) {
        var spare = fallback || 'ошибка';
        // Корневой слой (KBApi.errorText) — тот же приём, что на доске: он
        // знает и про истёкший сеанс (401), и про «HTTP 500», и про 422-массив.
        // Если detail уже строкой (его так нормализует api()) — отдаём как есть.
        if (window.KBApi && typeof window.KBApi.errorText === 'function') return window.KBApi.errorText(err, spare);
        if (err === null || err === undefined) return spare;
        if (typeof err === 'string') return err || spare;
        var detail = err.detail;
        if (detail === null || detail === undefined) {
            // Тела ответа нет — показываем код ответа, а не «HTTP 422».
            if (err.status) return 'ошибка сервера (код ' + err.status + ')';
            return err.message || spare;
        }
        if (typeof detail === 'string') return detail || spare;
        if (Array.isArray(detail)) {
            var parts = detail.map(errorItemText).filter(Boolean);
            return parts.length ? parts.join('; ') : spare;
        }
        if (typeof detail === 'object') return errorItemText(detail) || spare;
        return String(detail);
    }
    // Второй IIFE этого файла (клиенты) берёт хелпер отсюда — так же, как он
    // берёт KBInsightsBalance: копия в двух половинах файла разъехалась бы
    // при правке словаря.
    window.KBInsightsError = { humanErrorText: humanErrorText };
    function money(cents) {
        var sign = cents < 0 ? '−' : '';
        var abs = Math.abs(cents);
        var rub = Math.floor(abs / 100);
        var kop = ('0' + (abs % 100)).slice(-2);
        return sign + String(rub).replace(/\B(?=(\d{3})+(?!\d))/g, ' ') + ',' + kop;
    }
    function parseDeadline(value) {
        var m = /^(\d{1,2})\.(\d{1,2})\.(\d{4})$/.exec(String(value || ''));
        return m ? new Date(+m[3], +m[2] - 1, +m[1]) : null;
    }
    // B3 fix: серверные даты хранятся в UTC (миграция 0003), поэтому «сегодня»
    // для сравнений с дедлайнами/задачами берём по UTC, а не по локальному
    // часовому поясу. Иначе вечером UTC+3 фильтр «сегодня» уже показывает
    // завтрашний день. Источник истины — общий KBApi.todayUTC() из адаптера;
    // здесь только разбор строки в Date для арифметики dayDiff.
    // Адаптера нет в предпросмотре мокапов (file://, KBApi живёт в api.js
    // собранного сайта): без фолбэка renderDay() падал на первом же вызове,
    // и все последующие рендеры — задачи, клиенты, календарь — не выполнялись.
    function todayUTC() {
        var iso = (window.KBApi && window.KBApi.todayUTC) ? window.KBApi.todayUTC() : '';
        var parts = String(iso).split('-');
        if (parts.length !== 3 || !+parts[0] || !+parts[1] || !+parts[2]) {
            var now = new Date();
            return new Date(Date.UTC(now.getFullYear(), now.getMonth(), now.getDate()));
        }
        return new Date(Date.UTC(+parts[0], +parts[1] - 1, +parts[2]));
    }
    function dayDiff(a, b) {
        return Math.round((b - a) / 86400000);
    }
    function overdueDays(card) {
        var deadline = parseDeadline(card.deadline);
        // Сравниваем с UTC-датой, чтобы серверные дедлайны (UTC) не разъезжались
        // относительно локального пояса браузера.
        return deadline ? dayDiff(deadline, todayUTC()) : 0;
    }
    // Срок сделки бывает не задан: на проде у большинства карточек due_date
    // пуст. parseDeadline() для такого срока даёт null, а overdueDays() — 0,
    // то есть «срок сегодня». Без отдельной проверки карточка без срока
    // попадала в очередь «близкие сроки» и в «дедлайны недели», вытесняя
    // настоящие сроки, а в тексте печаталось пустое «Срок ».
    function hasDeadline(card) { return !!parseDeadline(card.deadline); }
    // Текст срока для показа: пустое место в строке читается как «сбитый
    // счётчик», поэтому срок без даты называем словами (доска в том же
    // случае печатает тире — shell-v2-board.js, список сделок).
    function deadlineText(card) { return card.deadline ? esc(card.deadline) : 'не задан'; }
    function daysToDeadline(card) {
        // Дней до срока: null, когда срока нет (не «сегодня»).
        return hasDeadline(card) ? -overdueDays(card) : null;
    }
    // 1 сделка / 2 сделки / 5 сделок — тот же подсчёт, что на доске
    // (shell-v2-board.js, pluralRu): здесь нужна форма родительного падежа
    // («у 1 сделки», «у 2 сделок»).
    function pluralRu(n, forms) {
        var d = n % 10, h = n % 100;
        return forms[d === 1 && h !== 11 ? 0 : (d >= 2 && d <= 4 && (h < 10 || h >= 20) ? 1 : 2)];
    }
    function statusName(id) {
        var s = D.statuses.filter(function (x) { return x.id === id; })[0];
        return s ? s.name : id;
    }
    function activeCards() {
        // Активная = не закрытая по статусу ('closed') и не выписанная
        // полностью (псевдо-этап 'done'); раньше 'done' покрывал и то, и другое.
        return D.cards.filter(function (c) { return c.stage !== 'done' && c.stage !== 'closed'; });
    }
    function debtCards(cards) {
        return cards.filter(function (c) { return c.paidAmount < c.amount; });
    }
    // ── Отключённый пользователь (is_active=false, пункт 15 плана) ──────
    // Исторические сделки и задачи никуда не деваются, поэтому отключённого
    // из списков не убираем — только приглушаем и подписываем по-русски, чтобы
    // админ видел, почему ответственный не отвечает. Флаг в справочник кладёт
    // загрузчик (v2-boot-template.js); в предпросмотре мокапов, в демо-наборе и
    // у служебного «Не назначен» поля нет — значит «активен», не выдумываем.
    function isOffUser(u) { return !!u && u.is_active === false; }
    function userName(u) { return u ? String(u.full_name || u.username || '') : ''; }
    // Для текстовых подстрочников (задача, событие календаря, чип выбора):
    // разметку туда нести нельзя, она экранируется целиком.
    function userNameOff(u) {
        return userName(u) + (isOffUser(u) ? ' (отключён)' : '');
    }
    // Для сборных строк статистики: приглушение цветом токена и подсказка.
    // Класс добавить нечем — стили .stat-line живут в shell-v2-prototype.html.
    function offRowAttrs(u) {
        return isOffUser(u)
            ? ' class="user-off-faint" title="Пользователь отключён: в CRM не входит, ответить не сможет; сделки и задачи на нём остались"'
            : '';
    }
    function offNote(u) {
        return isOffUser(u) ? ' <span class="user-off-note">отключён</span>' : '';
    }

    var ICON_ALERT = '<svg class="i" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/></svg>';
    var ICON_CLOCK = '<svg class="i" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
    var ICON_CHECK = '<svg class="i" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6L9 17l-5-5"/></svg>';

    function qrow(kind, icon, title, meta, cardId, extraAction) {
        var buttons = '<button class="btn btn-primary btn-sm" data-open-card="' + esc(cardId) + '">Открыть</button>';
        if (extraAction) buttons = '<button class="btn btn-ghost btn-sm" data-open-card="' + esc(cardId) + '">' + esc(extraAction) + '</button>' + buttons;
        return '<div class="qrow ' + kind + '"><span class="lead">' + icon + '</span>' +
            '<div class="q-main"><div class="q-title" title="' + esc(title) + '">' + esc(title) + '</div><div class="q-meta">' + meta + '</div></div>' +
            '<div class="q-actions">' + buttons + '</div></div>';
    }

    // ---------- Пульт дня ----------
    function renderDay() {
        var active = activeCards();
        var funnel = active.reduce(function (a, c) { return a + c.amount; }, 0);
        var paid = active.reduce(function (a, c) { return a + c.paidAmount; }, 0);
        var debts = debtCards(active);
        var overdue = debts.filter(function (c) { return overdueDays(c) > 0; });
        function put(id, value) { var el = document.getElementById(id); if (el) el.innerHTML = value; }
        put('day-kpi-deals', String(active.length));
        put('day-kpi-funnel', money(funnel) + ' <small>BYN</small>');
        put('day-kpi-paid', money(paid) + ' <small>BYN</small>');
        put('day-kpi-overdue', overdue.length + ' <small>из ' + debts.length + '</small>');

        // Очередь: с фильтром «Только мои» — сделки выбранного ответственного
        function inScope(list) {
            return myUser ? list.filter(function (c) { return c.manager && c.manager.id === myUser; }) : list;
        }
        var rows = [];
        inScope(overdue).slice().sort(function (a, b) { return overdueDays(b) - overdueDays(a); }).slice(0, 3).forEach(function (c) {
            rows.push(qrow('hot', ICON_ALERT,
                c.client + ' — оплата просрочена на ' + overdueDays(c) + ' дн.',
                '<span>Оплата ' + money(c.amount - c.paidAmount) + ' BYN</span><span>' + esc(D.storeName(c.store)) + '</span>',
                c.id, 'Оплата'));
        });
        inScope(active.filter(function (c) {
            // Срок не задан — карточка не «близкая»: в 0..3 попадали все
            // сделки без срока (diff = 0) и вытесняли настоящие сроки.
            var diff = daysToDeadline(c);
            return diff !== null && diff >= 0 && diff <= 3 && c.stage !== 'assembly';
        })).sort(function (a, b) { return overdueDays(b) - overdueDays(a); }).slice(0, 4).forEach(function (c) {
            rows.push(qrow('wait', ICON_CLOCK,
                c.title,
                '<span>Срок ' + deadlineText(c) + '</span><span>' + esc(D.storeName(c.store)) + '</span>',
                c.id));
        });
        inScope(active.filter(function (c) { return c.stage === 'assembly'; })).slice(0, 3).forEach(function (c) {
            rows.push(qrow('ok', ICON_CHECK,
                c.title + ' — комплект собран',
                '<span>Сборка · ' + esc(D.storeName(c.store)) + '</span><span>' + deadlineText(c) + '</span>',
                c.id, 'Отгрузить'));
        });
        rows = rows.slice(0, 6);
        // Активные сделки без срока в очередь не попадают (срока нет), но если
        // очередь пуста, «всё под контролем» было бы правдой, которой нет —
        // говорим, у скольких сделок срок не задан.
        var noDeadline = active.filter(function (c) { return !hasDeadline(c); }).length;
        var queue = document.getElementById('day-queue');
        if (queue) queue.innerHTML = rows.length ? rows.join('') :
            '<div class="qrow ok"><span class="lead">' + ICON_CHECK + '</span><div class="q-main"><div class="q-title">Всё под контролем</div><div class="q-meta">Просроченных оплат и близких сроков нет.' +
            (noDeadline ? ' У ' + noDeadline + ' ' + pluralRu(noDeadline, ['сделки', 'сделок', 'сделок']) + ' срок не задан — задайте его на карточке.' : '') +
            '</div></div></div>';
        var qOverdueCount = inScope(overdue).length;
        var count = document.getElementById('day-queue-count');
        if (count) count.textContent = String(qOverdueCount ? qOverdueCount : rows.length);
        var mineBtn = document.getElementById('day-only-mine');
        if (mineBtn) {
            var me = D.users.filter(function (u) { return u.id === myUser; })[0];
            mineBtn.textContent = me ? 'Мои · ' + userNameOff(me) : 'Только мои';
            mineBtn.setAttribute('aria-pressed', String(!!me));
        }

        // Топ клиентов по сумме активных сделок
        var byClient = new Map();
        active.forEach(function (c) {
            byClient.set(c.clientId, (byClient.get(c.clientId) || 0) + c.amount);
        });
        var top = Array.from(byClient.entries()).sort(function (a, b) { return b[1] - a[1]; }).slice(0, 4);
        var topEl = document.getElementById('day-top-clients');
        if (topEl) topEl.innerHTML = top.map(function (pair) {
            var client = D.clientById(pair[0]);
            return '<div class="stat-line"><span class="trunc" title="' + esc(client ? client.name : pair[0]) + '">' + esc(client ? client.name : pair[0]) + '</span><b class="num">' + money(pair[1]) + '</b></div>';
        }).join('') || '<p class="empty-state">Активных сделок нет.</p>';

        // Дедлайны недели по ответственным
        var perUser = new Map();
        active.forEach(function (c) {
            // Без срока недели нет: раньше такие карточки (diff = 0) попадали
            // в «дедлайны недели» и портили счёт по ответственным.
            var diff = daysToDeadline(c);
            if (diff !== null && diff >= 0 && diff <= 7) perUser.set(c.manager, (perUser.get(c.manager) || 0) + 1);
        });
        var deadlinesEl = document.getElementById('day-deadlines');
        if (deadlinesEl) deadlinesEl.innerHTML = D.users.filter(function (u) { return perUser.get(u); }).map(function (u) {
            return '<div class="stat-line"' + offRowAttrs(u) + '><span class="row"><span class="avatar sm neutral">' + esc(u.initials || '··') + '</span> ' + esc(userName(u)) + offNote(u) + '</span><b class="num">' + perUser.get(u) + '</b></div>';
        }).join('') || '<p class="empty-state">Сделок с дедлайном на этой неделе нет.</p>';

        // Ближайшие отгрузки: готовые сборки по сроку
        var shipmentsEl = document.getElementById('day-shipments');
        if (shipmentsEl) {
            var shipments = active.filter(function (c) { return c.stage === 'assembly'; })
                // Ближайший срок — первым; сделки без срока уходят в конец.
                .sort(function (a, b) {
                    var da = daysToDeadline(a), db = daysToDeadline(b);
                    if (da === null && db === null) return 0;
                    if (da === null) return 1;
                    if (db === null) return -1;
                    return da - db;
                })
                .slice(0, 5);
            shipmentsEl.innerHTML = shipments.map(function (c) {
                return '<div class="trow"><span class="grow"><span class="t">' + esc(c.title) + '</span>' +
                    '<div class="sub">' + esc(D.storeName(c.store)) + ' · срок ' + deadlineText(c) + '</div></span>' +
                    '<span class="pill">Сборка</span>' +
                    '<span class="num num-strong">' + money(c.amount) + '</span></div>';
            }).join('') || '<p class="empty-state">Карточек в сборке сейчас нет.</p>';
        }

        // Воронка по магазинам (тёмная карточка): активные сделки и их суммы
        var funnelSub = document.getElementById('day-funnel-sub');
        if (funnelSub) funnelSub.textContent = active.length + ' из ' + D.cards.length;
        var funnelStats = document.getElementById('day-funnel-stats');
        if (funnelStats) funnelStats.innerHTML = D.stores.map(function (s) {
            var inStore = active.filter(function (c) { return c.store === s.id; });
            return '<div class="stat-line"><span>' + esc(s.name) + '</span><b class="num">' +
                inStore.length + ' · ' + money(inStore.reduce(function (a, c) { return a + c.amount; }, 0)) + '</b></div>';
        }).join('');

        // Списано и очередь: живое состояние выписки (включая группы)
        var writeoffId = (D.writeoffStatus() || {}).id;
        var inQueue = D.cards.filter(function (c) { return c.stage === writeoffId; });
        // «Списано»: и псевдо-этап полной выписки, и статус «Закрыто» — как
        // раньше, когда оба смысла жили в одном 'done' (Р2 пункта 12).
        var doneCards = D.cards.filter(function (c) { return c.stage === 'done' || c.stage === 'closed'; });
        var wStats = document.getElementById('day-writeoff-stats');
        if (wStats) wStats.innerHTML =
            statLine('К выписке', inQueue.length + ' · ' + money(inQueue.reduce(function (a, c) { return a + c.amount - c.issued; }, 0))) +
            statLine('Списано (за сессию)', doneCards.length + ' · ' + money(doneCards.reduce(function (a, c) { return a + c.issued; }, 0))) +
            statLine('Групповых накладных', D.groups.length) +
            statLine('Обычных ТН (за сессию)', doneCards.reduce(function (a, c) { return a + c.docs.length; }, 0));
    }

    // ---------- Задачи и сводка ----------
    function dueDiff(task) {
        var due = parseDeadline(task.due);
        // B3: сравниваем с UTC-датой (серверные сроки — в UTC).
        return due ? dayDiff(due, todayUTC()) : 0; // >0 — просрочена (today − due)
    }
    function taskRow(t, pillClass) {
        var client = D.clientById(t.clientId);
        var user = D.users.filter(function (u) { return u.id === t.assignee; })[0];
        var sub = (client ? client.name : '') + ' · ' + userNameOff(user);
        if (t.done) sub = (t.closed ? t.closed + ' · ' : '') + userNameOff(user);
        return '<div class="trow' + (t.done ? ' done' : '') + '">' +
            '<button type="button" class="box" data-task-toggle="' + esc(t.id) + '" aria-pressed="' + !!t.done + '" aria-label="' + (t.done ? 'Вернуть задачу' : 'Отметить выполненной') + ': ' + esc(t.title) + '">' + (t.done ? '✓' : '') + '</button>' +
            '<span class="grow"><span class="t">' + esc(t.title) + '</span>' +
            '<div class="sub">' + esc(sub) + '</div></span>' +
            (t.done ? '' : '<span class="pill ' + pillClass + '">' + esc(String(t.due).slice(0, 5)) + '</span>') +
            '</div>';
    }
    function taskGroup(label, pillClass, items) {
        if (!items.length) return '';
        return '<div class="group-hd">' + label + ' <span class="cnt">' + items.length + '</span></div>' +
            items.map(function (t) { return taskRow(t, pillClass); }).join('');
    }
    function statLine(label, value, tone) {
        var color = tone === 'danger' && value > 0 ? ' stat-danger' : '';
        return '<div class="stat-line"><span>' + esc(label) + '</span><b class="num' + color + '">' + value + '</b></div>';
    }
    function renderTasks() {
        var list = document.getElementById('tasks-list');
        if (!list) return;
        var tasks = D.tasks;
        var open = tasks.filter(function (t) { return !t.done; });
        var done = tasks.filter(function (t) { return t.done; });
        var overdue = open.filter(function (t) { return dueDiff(t) > 0; });
        var soon = open.filter(function (t) { var d = dueDiff(t); return d <= 0 && d >= -1; });
        var week = open.filter(function (t) { var d = dueDiff(t); return d < -1 && d >= -7; });
        var later = open.filter(function (t) { var d = dueDiff(t); return d < -7; });
        // «Просроченные» оставляет в списке только свою группу: цифры сводки
        // справа при этом остаются по всем открытым задачам — сводка отвечает
        // на вопрос «сколько всего», фильтр — на «что делать сегодня».
        var groups = [
            ['Просрочено', 'danger', overdue],
            ['Сегодня и завтра', 'warn', soon],
            ['На неделе', '', week],
            ['Позже', '', later],
            ['Выполнено', '', done]
        ];
        if (taskFilter === 'overdue') groups = [groups[0]];
        list.innerHTML = groups.map(function (g) { return taskGroup(g[0], g[1], g[2]); }).join('') ||
            (taskFilter === 'overdue'
                ? '<p class="empty-state">Просроченных задач нет. Включите «Все», чтобы увидеть остальные.</p>'
                : '<p class="empty-state">Задач нет.</p>');
        var progress = document.getElementById('tasks-progress');
        if (progress) progress.textContent = 'выполнено ' + done.length + ' из ' + tasks.length;

        var perUser = new Map();
        open.forEach(function (t) { perUser.set(t.assignee, (perUser.get(t.assignee) || 0) + 1); });
        var byAssignee = D.users.filter(function (u) { return perUser.get(u.id); }).map(function (u) {
            return '<div class="stat-line"' + offRowAttrs(u) + '><span class="row"><span class="avatar sm neutral">' + esc(u.initials || '··') + '</span> ' +
                esc(userName(u)) + offNote(u) + '</span><b class="num">' + perUser.get(u.id) + '</b></div>';
        }).join('') || '<p class="empty-state">Открытых задач нет.</p>';
        var summary = document.getElementById('tasks-summary');
        if (summary) summary.innerHTML =
            '<div class="group-hd group-hd-tight">По исполнителям</div>' + byAssignee +
            '<div class="group-hd">Сроки</div>' +
            statLine('Просрочено', overdue.length, 'danger') +
            statLine('Сегодня и завтра', soon.length) +
            statLine('На неделе', week.length) +
            statLine('Выполнено', done.length);
    }

    // ---------- Клиенты и «Клиент 360» ----------
    var selectedClient = null;
    // Общий кеш и in-flight для баланса: оба UI-блока используют один запрос.
    // При смене клиента завершённый кеш очищается, а незавершённый запрос
    // старого клиента не может записать результат в кеш нового клиента.
    // invalidate() сохраняет дедупликацию запросов одного поколения, но отделяет
    // их результаты от кеша нового — в том числе при перечитывании данных без F5.
    window.KBInsightsBalance = (function () {
        var currentClientId = null;
        var generation = 0;
        var cache = {};
        var inFlight = {};

        function numeric(id) {
            var n = parseInt(String(id == null ? '' : id).replace(/[^0-9]/g, ''), 10);
            return isNaN(n) ? null : n;
        }
        function invalidate() {
            generation += 1;
            cache = {};
        }
        function get(clientId) {
            clientId = numeric(clientId);
            if (clientId !== currentClientId) {
                currentClientId = clientId;
                generation += 1;
                cache = {};
            }
            if (!clientId) return Promise.reject(new Error('Некорректный идентификатор клиента'));
            if (Object.prototype.hasOwnProperty.call(cache, clientId)) {
                return Promise.resolve(cache[clientId]);
            }
            var pending = inFlight[clientId];
            if (pending && pending.generation === generation) return pending.promise;
            var requestGeneration = generation;
            var request = window.V2Api.api('/clients/' + clientId + '/balance').then(function (bal) {
                if (inFlight[clientId] && inFlight[clientId].promise === request) delete inFlight[clientId];
                if (requestGeneration === generation) cache[clientId] = bal;
                return bal;
            }, function (err) {
                if (inFlight[clientId] && inFlight[clientId].promise === request) delete inFlight[clientId];
                throw err;
            });
            inFlight[clientId] = { generation: requestGeneration, promise: request };
            return request;
        }
        return { numeric: numeric, get: get, invalidate: invalidate };
    }());
    function clientDeals(clientId) {
        return D.cards.filter(function (c) { return c.clientId === clientId; });
    }
    function initialsOf(name) {
        var words = String(name || '').replace(/«|»/g, '').split(/\s+/).filter(Boolean);
        return (words.length > 1 ? words[0][0] + words[1][0] : String(name || '').slice(0, 2)).toUpperCase();
    }
    // Фидбек 18.09: contact_person у клиентов из импорта писем хранит JSON
    // [{name, role, phone, email}] — показываем человекочитаемо, а не сыром.
    function formatContacts(raw) {
        var s = String(raw || '').trim();
        if (!s) return '';
        try {
            var arr = JSON.parse(s);
            if (Array.isArray(arr)) {
                return arr.map(function (c) {
                    var bits = [];
                    if (c.name) bits.push(c.name);
                    if (c.role) bits.push(c.role);
                    if (c.phone) bits.push(c.phone);
                    if (c.email) bits.push(c.email);
                    return bits.join(' · ');
                }).join(';  ');
            }
        } catch (e) { /* не JSON — покажем как есть */ }
        return s;
    }
    function renderClients() {
        var query = (document.getElementById('cl-search').value || '').trim().toLocaleLowerCase('ru');
        var rows = D.clients.filter(function (c) {
            return [c.name, c.unp, c.contact_person, c.phone].join(' ').toLocaleLowerCase('ru').includes(query);
        });
        var tbody = document.getElementById('cl-rows');
        tbody.innerHTML = rows.map(function (c) {
            // A7: у строки больше нет aria-label — он подменял содержимое строки
            // (УНП, контакты, адрес) одной фразой «Открыть карточку клиента…».
            // Имя строки остаётся в её ячейках, а действие названо на самом
            // элементе действия (A1). Роль row у <tr> неявная, tabindex="0"
            // и обработчик Enter/Space на строке — на месте.
            return '<tr tabindex="0" data-cl-id="' + esc(c.id) + '">' +
                // Название клиента — с подсказкой: на узком экране длинное имя
                // обрезается по краю ячейки, и без подсказки его не узнать.
                '<td title="' + esc(c.name) + '"><div class="who"><span class="avatar sm neutral">' + esc(initialsOf(c.name)) + '</span><b>' + esc(c.name) + '</b></div></td>' +
                '<td class="unp">' + esc(c.unp || '—') + '</td>' +
                '<td class="trunc" title="' + esc(formatContacts(c.contact_person) || '') + '">' + esc(formatContacts(c.contact_person) || '—') + '</td>' +
                '<td class="trunc" title="' + esc(c.address || '') + '">' + esc(c.address || '—') + '</td>' +
                '<td><div class="row row-tight">' +
                // A1: кнопки вернулись в порядок табуляции (tabindex="-1" убирали
                // их из клавиатуры) и получили доступное имя с названием клиента.
                // Это <button type="button">, поэтому Enter/Space дают click.
                '<button type="button" class="icon-action" data-cl-edit="' + esc(c.id) + '" title="Редактировать клиента" aria-label="Редактировать клиента — ' + esc(c.name) + '"><svg class="i-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 20h4l10-10-4-4L4 16z"/></svg></button>' +
                '<button type="button" class="icon-action danger" data-cl-delete="' + esc(c.id) + '" data-admin-only title="Удалить клиента" aria-label="Удалить клиента — ' + esc(c.name) + '"><svg class="i-sm" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 6h16M9 6V4h6v2M6 6l1 14h10l1-14"/></svg></button>' +
                '</div></td></tr>';
        }).join('');
        // Удаление клиента закрыто на сервере ролью admin
        // (clients_router.py:205, require_role("admin","superadmin")): кнопку
        // прячет загрузчик по метке data-admin-only, как разрушающие действия
        // на доске. Список перерисовывается целиком — метки надо расставить
        // заново после каждой перерисовки.
        applyRoleMarks(tbody);
        var count = document.getElementById('cl-count');
        if (count) count.textContent = String(rows.length);
        // Пустое состояние — компонент .empty-state, как в «Финансах» и
        // «Поставщиках». Подсказка «клик по строке» к пустой таблице
        // отношения не имеет, поэтому в пустом реестре она скрыта.
        var clEmpty = document.getElementById('cl-empty');
        var clHint = document.getElementById('cl-hint');
        if (clEmpty) clEmpty.hidden = rows.length > 0;
        if (clHint) clHint.hidden = rows.length === 0;
        if (!rows.some(function (c) { return c.id === selectedClient; })) {
            selectedClient = rows.length ? rows[0].id : null;
        }
        renderDrawer();
    }
    function renderDrawer() {
        var drawer = document.getElementById('cl-drawer');
        if (!drawer) return;
        // Введённая сумма оплаты не должна теряться при перестроении дровера.
        // Перерисовка приходит по kb:reloaded (SSE) — человек мог набрать
        // сумму и не успеть нажать «Принять», а поле очищалось (U-06).
        var amountInput = document.getElementById('cl-cash-amount');
        var keptAmount = amountInput ? amountInput.value : '';
        var prevClientId = drawer.dataset.clientId;
        // Тело карточки теперь прокручивается само (карточка липнет под
        // шапкой и едет вместе со списком клиентов). Перестроение дровера
        // по SSE не должно сбрасывать прокрутку: человек читал список
        // сделок, а карточка прыгала наверх. Сохраняем и возвращаем.
        var prevBody = drawer.querySelector('.drawer-body');
        var keptScroll = prevBody ? prevBody.scrollTop : 0;
        drawer.dataset.clientId = selectedClient || '';
        var client = selectedClient ? D.clientById(selectedClient) : null;
        // renderDrawer только выбирает клиента; баланс загружает onDrawerChange ниже.
        if (!client) {
            drawer.innerHTML = '<div class="drawer-body"><p class="empty-state">Клиент не выбран.</p></div>';
            return;
        }
        var deals = clientDeals(client.id);
        var active = deals.filter(function (c) { return c.stage !== 'done' && c.stage !== 'closed'; });
        var paid = deals.reduce(function (a, c) { return a + c.paidAmount; }, 0);
        var overdue = debtCards(active).filter(function (c) { return overdueDays(c) > 0; });
        var dealsHtml = deals.slice(0, 5).map(function (c) {
            var cl = c.checklist.filter(function (i) { return i.ordered; }).length;
            return '<div class="trow"><span class="grow"><span class="t">' + esc(c.title) + '</span>' +
                '<div class="sub">заказано ' + cl + '/' + c.checklist.length + ' · срок ' + deadlineText(c) + '</div></span>' +
                '<span class="pill' + (c.stage === 'writeoff' ? ' warn' : '') + '">' + esc(statusName(c.stage)) + '</span>' +
                '<span class="num num-strong">' + money(c.amount) + '</span>' +
                '<button class="btn btn-ghost btn-sm" data-open-card="' + esc(c.id) + '">Открыть</button></div>';
        }).join('') || '<p class="empty-state">Сделок по клиенту пока нет.</p>';
        var overdueHtml = overdue.map(function (c) {
            return '<div class="trow"><span class="grow"><span class="t">Оплата · просрочена с ' + esc(c.deadline) + '</span>' +
                '<div class="sub">' + esc(D.storeName(c.store)) + ' · ' + esc(c.id) + '</div></span>' +
                '<span class="pill danger">Просрочено</span>' +
                '<span class="num num-strong">' + money(c.amount - c.paidAmount) + '</span></div>';
        }).join('');
        var cashHtml = '';
        if (window.V2Api && window.V2Api.token()) {
            cashHtml = '<div class="trow" data-cl-cash><span class="grow"><span class="t">Баланс кассы клиента</span><div class="sub" id="cl-cash-line" aria-live="polite">загружается…</div></span>' +
                '<span class="row cl-cash-controls"><input id="cl-cash-amount" class="cl-cash-amount" inputmode="decimal" placeholder="Оплата, BYN" aria-label="Сумма внесения наличных в кассу клиента">' +
                '<button type="button" class="btn btn-primary btn-sm" id="cl-cash-add">Принять</button></span></div>';
        }
        // Волна C (24.10): журнал денег клиента (касса/возвраты/привязки)
        // заполняется асинхронно из /balance в onDrawerChange — сюда только
        // каркас, чтобы вкладка не прыгала при загрузке.
        var ledgerHtml = window.V2Api && window.V2Api.token()
            ? '<div id="cl-ledger" class="fin-note">Деньги клиента: загружается…</div>' : '';
        var paymentsHtml = (cashHtml || '') + ledgerHtml + debtCards(deals).concat(deals.filter(function (c) { return c.paidAmount >= c.amount; })).slice(0, 6).map(function (c) {
            var rest = c.amount - c.paidAmount;
            var pill = rest <= 0 ? '<span class="pill ok">Оплачено</span>' :
                c.paidAmount > 0 ? '<span class="pill accent">Частично</span>' : '<span class="pill danger">Долг</span>';
            return '<div class="trow"><span class="grow"><span class="t">' + esc(c.id) + ' · ' + esc(c.title) + '</span>' +
                '<div class="sub">оплачено ' + money(c.paidAmount) + ' · долг ' + money(rest) + ' BYN</div></span>' + pill +
                '<span class="num num-strong">' + money(c.amount) + '</span></div>';
        }).join('') || '<p class="empty-state">Оплат по сделкам клиента пока нет.</p>';
        var invoicesHtml = '';
        deals.forEach(function (c) {
            c.docs.forEach(function (d) {
                invoicesHtml += '<div class="trow"><span class="grow"><span class="t">ТН ' + esc(d.series + ' ' + d.number) + '</span>' +
                    '<div class="sub">' + esc(c.id) + ' · ' + esc(d.date) + '</div></span>' +
                    '<span class="num num-strong">' + money(d.amount) + '</span></div>';
            });
            if (c.groupId) {
                var g = D.groups.filter(function (x) { return x.id === c.groupId; })[0];
                if (g) invoicesHtml += '<div class="trow"><span class="grow"><span class="t">Групповая ТН ' + esc(g.series + ' ' + g.number) + '</span>' +
                    '<div class="sub">' + esc(c.id) + ' · ' + esc(g.date) + ' · группа «' + esc(g.name) + '»</div></span>' +
                    '<span class="num num-strong">' + money(g.amount) + '</span></div>';
            }
        });
        if (!invoicesHtml) invoicesHtml = '<p class="empty-state">Выписанных накладных нет.</p>';
        var tasksHtml = D.tasks.filter(function (t) { return t.clientId === client.id; }).map(function (t) {
            return '<div class="trow' + (t.done ? ' done' : '') + '"><span class="box">' + (t.done ? '✓' : '') + '</span>' +
                '<span class="grow"><span class="t">' + esc(t.title) + '</span><div class="sub">срок ' + (t.due ? esc(t.due) : 'не задан') + '</div></span>' +
                (t.done ? '' : '<span class="pill' + (dueDiff(t) > 0 ? ' danger' : '') + '">' + (t.due ? esc(String(t.due).slice(0, 5)) : '—') + '</span>') + '</div>';
        }).join('') || '<p class="empty-state">Задач по клиенту нет.</p>';
        var clTabs = [['deals', 'Сделки'], ['payments', 'Оплаты'], ['invoices', 'Накладные'], ['tasks', 'Задачи']];
        var panels = { deals: overdueHtml + dealsHtml, payments: paymentsHtml, invoices: invoicesHtml, tasks: tasksHtml };
        drawer.innerHTML =
            '<div class="drawer-head"><div class="crumbs drawer-overline">Клиент · карточка клиента</div>' +
            '<div class="row drawer-title-row"><b class="drawer-client-title">' + esc(client.name) + '</b>' +
            '<button class="btn-quiet drawer-reset" title="Вернуть первого клиента списка" data-cl-reset>✕</button></div>' +
            '<div class="row wrap mt2 drawer-meta">' +
            '<span class="unp">УНП ' + esc(client.unp || '—') + '</span><span>' + esc(formatContacts(client.contact_person) || '—') + '</span>' +
            (client.phone ? '<span class="unp">' + esc(client.phone) + '</span>' : '') + '</div></div>' +
            '<div class="drawer-body"><div class="kpi">' +
            '<div class="kpi-item kpi-item-compact"><div><div class="kpi-label">Сделок</div><div class="kpi-value num kpi-value-large">' + deals.length + '</div></div></div>' +
            '<div class="kpi-item kpi-item-compact"><div><div class="kpi-label">Оплачено</div><div class="kpi-value num kpi-value-large">' + money(paid) + '</div></div></div>' +
            '<div class="kpi-item kpi-item-compact"><div><div class="kpi-label">Просрочено</div><div class="kpi-value num kpi-value-large' + (overdue.length ? ' stat-danger' : '') + '">' + overdue.length + '</div></div></div>' +
            '</div>' +
            // A6: вкладки дровера — полноценный tablist/tab/tabpanel, как
            // вкладки карточки сделки (shell-v2-board.js). Идентификаторы
            // стабильные: дровер в DOM один, поэтому конфликтов нет.
            '<div class="tabs-line" role="tablist" aria-label="Разделы карточки клиента">' + clTabs.map(function (t) {
                var selected = clTab === t[0];
                return '<button type="button" role="tab" id="cl-tab-' + t[0] + '" class="tab' + (selected ? ' active' : '') + '" data-cl-tab="' + t[0] + '" aria-controls="cl-panel-' + t[0] + '" aria-selected="' + (selected ? 'true' : 'false') + '" tabindex="' + (selected ? '0' : '-1') + '">' + t[1] + '</button>';
            }).join('') + '</div>' +
            clTabs.map(function (t) {
                var selected = clTab === t[0];
                return '<div role="tabpanel" id="cl-panel-' + t[0] + '" data-cl-panel="' + t[0] + '" aria-labelledby="cl-tab-' + t[0] + '"' + (selected ? '' : ' hidden') + '>' + (panels[t[0]] || '') + '</div>';
            }).join('') +
            '</div>' +
            '<div class="drawer-foot">' +
            '<button type="button" class="btn btn-primary btn-sm" data-cl-new-deal="' + esc(selectedClient) + '">Новая сделка</button>' +
            '<button type="button" class="btn btn-ghost btn-sm" data-cl-call="' + esc(selectedClient) + '"' + (client && client.phone ? '' : ' disabled title="Телефон не указан"') + '>Позвонить</button>' +
            '<button type="button" class="btn btn-ghost btn-sm drawer-print" data-cl-print>Печать</button></div>';
        // Возвращаем введённую сумму в новое поле: дровер перестроен, но
        // клиент тот же — значит, человек не менял карточку и сумма ещё нужна.
        var newInput = document.getElementById('cl-cash-amount');
        if (newInput && keptAmount && drawer.dataset.clientId === prevClientId) {
            newInput.value = keptAmount;
        }
        // Прокрутка тела — та же логика: тот же клиент → возвращаем позицию,
        // другой клиент → карточка открывается с начала.
        var newBody = drawer.querySelector('.drawer-body');
        if (newBody && keptScroll && drawer.dataset.clientId === prevClientId) {
            newBody.scrollTop = keptScroll;
        }
    }
    function setClientTab(name) {
        var drawer = document.getElementById('cl-drawer');
        if (!drawer || !drawer.querySelector('[data-cl-tab="' + name + '"]')) return;
        clTab = name;
        drawer.querySelectorAll('[data-cl-tab]').forEach(function (button) {
            var selected = button.dataset.clTab === name;
            button.classList.toggle('active', selected);
            // A6: синхронизируем ARIA-состояние вкладки и roving tabindex —
            // в фокусе только активная вкладка.
            button.setAttribute('aria-selected', String(selected));
            button.tabIndex = selected ? 0 : -1;
        });
        drawer.querySelectorAll('[data-cl-panel]').forEach(function (panel) {
            panel.hidden = panel.dataset.clPanel !== name;
        });
        // Тело карточки прокручивается: на другой вкладке содержимое
        // другое, поэтому прокрутка возвращается к началу — иначе новая
        // вкладка открылась бы с середины и казалась пустой.
        var body = drawer.querySelector('.drawer-body');
        if (body) body.scrollTop = 0;
    }

    document.getElementById('view-day').addEventListener('click', function (e) {
        var button = e.target.closest('[data-open-card]');
        if (button) window.KBBoard.open(button.dataset.openCard);
    });
    // Debounce: rebuild таблицы клиентов и дровера не должен бежать на
    // каждый символ — ждём паузу в вводе 150 мс.
    var clSearchTimer = 0;
    document.getElementById('cl-search').addEventListener('input', function () {
        clearTimeout(clSearchTimer);
        clSearchTimer = setTimeout(renderClients, 150);
    });
    var rows = document.getElementById('cl-rows');
    rows.addEventListener('click', function (e) {
        if (e.target.closest('.icon-action')) return;
        var tr = e.target.closest('[data-cl-id]');
        if (tr) { selectedClient = tr.dataset.clId; renderDrawer(); }
    });
    rows.addEventListener('keydown', function (e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        // A1: Enter/Space на кнопке-действии («редактировать», «удалить»)
        // должен сработать как нажатие кнопки. Раньше кнопки были вне
        // табуляции (tabindex="-1"), и перехват не мешал; теперь нельзя
        // отменять действие клавиши (preventDefault) — иначе кнопка не
        // сработает. Строка кликабельна сама по себе, так что перехват
        // нужен только когда фокус на самой строке.
        if (e.target.closest('button, a, input, select, textarea')) return;
        var tr = e.target.closest('[data-cl-id]');
        if (tr) { e.preventDefault(); selectedClient = tr.dataset.clId; renderDrawer(); }
    });
    // Волна F-2: переход из глобального поиска — открыть дровер клиента.
    // Хэш '#clients' ставит shell-v2-search.js, здесь только выбор строки.
    document.addEventListener('kb:open-client', function (e) {
        var id = e.detail && e.detail.id;
        if (!id) return;
        selectedClient = String(id);
        renderDrawer();
    });
    document.getElementById('cl-drawer').addEventListener('click', function (e) {
        var open = e.target.closest('[data-open-card]');
        if (open) { window.KBBoard.open(open.dataset.openCard); return; }
        var tab = e.target.closest('[data-cl-tab]');
        if (tab) { setClientTab(tab.dataset.clTab); return; }
        if (e.target.closest('[data-cl-print]')) { printClientSheet(); return; }
        if (e.target.closest('[data-cl-reset]')) {
            selectedClient = D.clients.length ? D.clients[0].id : null;
            renderClients();
        }
    });
    // A6: стрелки по вкладкам дровера (Left/Right/Home/End) — как в карточке
    // сделки (shell-v2-board.js). Слушатель висит на #cl-drawer, а не на
    // кнопке: содержимое дровера перестраивается целиком при перерисовке.
    document.getElementById('cl-drawer').addEventListener('keydown', function (e) {
        var tab = e.target.closest('[data-cl-tab]');
        if (!tab) return;
        if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].indexOf(e.key) === -1) return;
        e.preventDefault();
        var drawer = document.getElementById('cl-drawer');
        var tabs = Array.prototype.slice.call(drawer.querySelectorAll('[data-cl-tab]'));
        var index = tabs.indexOf(tab);
        if (index < 0) return;
        var next = e.key === 'Home' ? 0 : e.key === 'End' ? tabs.length - 1 :
            (index + (e.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
        setClientTab(tabs[next].dataset.clTab);
        var target = drawer.querySelector('[data-cl-tab="' + tabs[next].dataset.clTab + '"]');
        if (target) target.focus();
    });

    // ── Печать: финансовая сводка клиента (волна E) ─────────────────────
    // Аудит 05.10 «Печатные формы»: печать в v2 уехала в legacy, и кнопка
    // drawer печатала через window.print() всю страницу CRM. Теперь лист
    // собирается из тех же данных, что рендерит drawer, кладётся в
    // #v2-print-area, а @media print (management.css) показывает только его.
    // Функция живёт в этом IIFE сознательно: selectedClient, clientDeals,
    // money/esc/statusName — отсюда, во второй IIFE они не видны (см. его
    // комментарий «Свои esc»). Класс pr-printing на body — страховка Ctrl+P
    // мимо кнопки: без собранного листа приложение печатается как раньше.
    function printDateStamp() {
        var t = todayUTC();
        return ('0' + t.getUTCDate()).slice(-2) + '.' + ('0' + (t.getUTCMonth() + 1)).slice(-2) + '.' + t.getUTCFullYear();
    }
    function printClientSheet() {
        var area = document.getElementById('v2-print-area');
        if (!area) return;
        var client = selectedClient ? D.clientById(selectedClient) : null;
        if (!client) {
            // Кнопка существует только при выбранном клиенте; ветка страхует
            // прямой вызов. Тост общий — свой в этом IIFE не заводим.
            if (window.KBToast) window.KBToast.show('Клиент не выбран — печатать нечего.', true);
            return;
        }
        var deals = clientDeals(client.id);
        var today = printDateStamp();
        var sumAmount = 0, sumPaid = 0;
        var dealRows = deals.map(function (c) {
            sumAmount += c.amount; sumPaid += c.paidAmount;
            return '<tr><td>' + esc(c.title) + '</td><td>' + esc(statusName(c.stage)) + '</td>' +
                '<td>' + esc(c.deadline || '—') + '</td>' +
                '<td class="pr-num">' + money(c.amount) + '</td>' +
                '<td class="pr-num">' + money(c.paidAmount) + '</td>' +
                '<td class="pr-num">' + money(Math.max(c.amount - c.paidAmount, 0)) + '</td></tr>';
        }).join('') || '<tr><td colspan="6" class="pr-empty">Сделок по клиенту нет.</td></tr>';
        var docRows = '';
        deals.forEach(function (c) {
            c.docs.forEach(function (d) {
                docRows += '<tr><td>ТН ' + esc(d.series + ' ' + d.number) + '</td><td>' + esc(c.title) + '</td>' +
                    '<td>' + esc(d.date || '—') + '</td><td class="pr-num">' + money(d.amount) + '</td></tr>';
            });
            if (c.groupId) {
                var g = D.groups.filter(function (x) { return x.id === c.groupId; })[0];
                if (g) docRows += '<tr><td>Групповая ТН ' + esc(g.series + ' ' + g.number) + '</td><td>' + esc(c.title) + '</td>' +
                    '<td>' + esc(g.date || '—') + '</td><td class="pr-num">' + money(g.amount) + '</td></tr>';
            }
        });
        if (!docRows) docRows = '<tr><td colspan="4" class="pr-empty">Выписанных накладных нет.</td></tr>';
        var contacts = formatContacts(client.contact_person);
        area.innerHTML =
            '<div class="pr-sheet">' +
            '<h1>Финансовая сводка</h1>' +
            '<p class="pr-client">' + esc(client.name) + (client.unp ? ' · УНП ' + esc(client.unp) : '') + '</p>' +
            '<p class="pr-meta">' + (contacts ? 'Контакты: ' + esc(contacts) + '<br>' : '') +
            (client.phone ? 'Телефон: ' + esc(client.phone) + '<br>' : '') +
            'По состоянию на ' + today + '</p>' +
            '<h2 class="pr-title">Сделки</h2>' +
            '<table class="pr-table"><thead><tr><th>Сделка</th><th>Этап</th><th>Срок</th>' +
            '<th class="pr-num">Сумма, BYN</th><th class="pr-num">Оплачено, BYN</th><th class="pr-num">Долг, BYN</th></tr></thead>' +
            '<tbody>' + dealRows + '</tbody>' +
            (deals.length ? '<tfoot><tr><td colspan="3">Итого</td><td class="pr-num">' + money(sumAmount) + '</td>' +
                '<td class="pr-num">' + money(sumPaid) + '</td>' +
                '<td class="pr-num">' + money(Math.max(sumAmount - sumPaid, 0)) + '</td></tr></tfoot>' : '') +
            '</table>' +
            '<h2 class="pr-title">Накладные и счета</h2>' +
            '<table class="pr-table"><thead><tr><th>Документ</th><th>Сделка</th><th>Дата</th>' +
            '<th class="pr-num">Сумма, BYN</th></tr></thead>' +
            '<tbody>' + docRows + '</tbody></table>' +
            '<p class="pr-foot">Сформировано в CRM «Свет в доме», ' + today + '</p>' +
            '</div>';
        document.body.classList.add('pr-printing');
        window.print();
    }
    // afterprint срабатывает и после отмены печати — снимаем класс и чистим
    // лист в любом исходе; на Ctrl+P мимо кнопки класс уже снят, чистка пустая.
    window.addEventListener('afterprint', function () {
        document.body.classList.remove('pr-printing');
        var area = document.getElementById('v2-print-area');
        if (area) area.innerHTML = '';
    });

    // ---------- «Только мои»: выбор ответственного ----------
    var meDialog = null;
    function ensureMeDialog() {
        if (meDialog) return meDialog;
        meDialog = document.createElement('dialog');
        meDialog.className = 'v2-form-dialog';
        meDialog.setAttribute('aria-label', 'Чья очередь в списке внимания');
        meDialog.addEventListener('click', function (e) {
            var b = e.target.closest('[data-me]');
            if (!b) return;
            myUser = b.dataset.me || null;
            meDialog.close();
            renderDay();
        });
        document.body.append(meDialog);
        return meDialog;
    }
    function openMeDialog() {
        var dlg = ensureMeDialog();
        dlg.innerHTML = '<h2 class="dialog-title">Чья очередь в списке внимания</h2>' +
            '<div class="kit dialog-kit">' +
            '<button type="button" class="btn ' + (myUser === null ? 'btn-primary' : 'btn-ghost') + '" data-me="">Все</button>' +
            D.users.map(function (u) {
                // Отключённого оставляем в выборе (его очередь — история), но
                // подписываем: цвет первичной кнопки перебивать нельзя.
                return '<button type="button" class="btn ' + (myUser === u.id ? 'btn-primary' : 'btn-ghost') + '" data-me="' + esc(u.id) + '">' + esc(userNameOff(u)) + '</button>';
            }).join('') + '</div>';
        dlg.showModal();
    }

    // ---------- Создание задачи ----------
    var taskDialog = null;
    function openTaskDialog() {
        if (taskDialog) { taskDialog.showModal(); return; }
        taskDialog = document.createElement('dialog');
        taskDialog.className = 'v2-form-dialog';
        taskDialog.setAttribute('aria-labelledby', 'task-dialog-title');
        taskDialog.addEventListener('close', function () { if (window.KBSelect) window.KBSelect.close(); });
        taskDialog.innerHTML = '<form id="task-form" class="kb-form task-form">' +
            '<h2 id="task-dialog-title" class="task-form-title">Новая задача</h2>' +
            '<div class="kb-field wide"><label for="task-title">Что сделать</label><input id="task-title" maxlength="200" required></div>' +
            '<div class="kb-field"><label for="task-due">Срок</label><input id="task-due" type="date" required></div>' +
            '<div class="kb-field"><label for="task-assignee">Исполнитель</label><select id="task-assignee">' +
            D.users.map(function (u, i) { return '<option value="' + i + '">' + esc(userNameOff(u)) + '</option>'; }).join('') + '</select></div>' +
            '<div class="kb-field wide"><label for="task-client">Клиент</label><select id="task-client"><option value="">— без клиента —</option>' +
            D.clients.map(function (c) { return '<option value="' + esc(c.id) + '">' + esc(c.name) + '</option>'; }).join('') + '</select></div>' +
            '<p class="kb-form-error" id="task-error" role="alert"></p>' +
            '<button class="btn btn-primary" type="submit">Создать</button>' +
            '<button class="btn btn-ghost" type="button" data-task-cancel>Отмена</button></form>';
        taskDialog.querySelector('[data-task-cancel]').addEventListener('click', function () { taskDialog.close(); });
        taskDialog.querySelector('#task-form').addEventListener('submit', function (e) {
            e.preventDefault();
            var title = taskDialog.querySelector('#task-title').value.trim();
            var due = taskDialog.querySelector('#task-due').value;
            if (!title || !due) { taskDialog.querySelector('#task-error').textContent = 'Заполните название и срок.'; return; }
            var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(due);
            var assignee = D.users[Number(taskDialog.querySelector('#task-assignee').value)] || D.users[0];
            var clientId = taskDialog.querySelector('#task-client').value || null;
            var seq = D.tasks.reduce(function (max, t) { var n = Number(String(t.id).replace('task-', '')); return n > max ? n : max; }, 0) + 1;
            // FIX 2026-12-27 (аудит логики): задача добавлялась в модель ДО
            // ответа сервера — при отказе (400/403) она оставалась в списке,
            // то есть интерфейс показывал задачу, которой нет в базе. Теперь
            // модель меняется только после успешной записи, а при отказе
            // показывается причина.
            var draft = { id: 'task-' + seq, title: title, clientId: clientId, assignee: assignee.id, due: m ? m[3] + '.' + m[2] + '.' + m[1] : due, done: false };
            var request = apiMutate('task-create', {
                title: title,
                due: due,
                assignee: Number(String(assignee.id).replace('us-', '')) || null,
                client: clientId ? Number(String(clientId).replace('cl-', '')) || null : null
            });
            var finish = function () {
                D.tasks.push(draft);
                taskDialog.close();
                renderTasks();
                renderCalendar();
            };
            if (request && typeof request.then === 'function') {
                request.then(finish).catch(function (err) {
                    toast('Задача не создана: ' + humanErrorText(err, 'ошибка сервера'), true);
                });
            } else {
                // Предпросмотр мокапа (file://, ?demo=1) — сервера нет.
                finish();
            }
        });
        document.body.append(taskDialog);
        taskDialog.showModal();
        if (window.KBSelect) window.KBSelect.enhance(taskDialog);
        taskDialog.querySelector('#task-title').focus();
    }

    // Промис возвращается: mutate при отказе сервера ОТКАЗЫВАЕТСЯ (аудит
    // 27.12.2026), и вызывающий должен уметь откатить локальную правку и
    // показать причину. Раньше промис терялся, и отказ был виден только
    // тостом в общем слое.
    function apiMutate(kind, payload) {
        if (!D.mutate) return Promise.resolve(null);
        return D.mutate(kind, payload);
    }

    // Отметка «выполнено / вернуть» делегированием по списку задач.
    // Сервер — источник истины: раньше галочка ставилась сразу, а ответ не
    // проверялся — при отказе (403/404/422) интерфейс показывал «выполнено»,
    // а в базе задача оставалась прежней. Теперь сначала спрашиваем сервер и
    // только потом меняем локальное состояние; при ошибке — текст от сервера.
    // Запрос шлём напрямую (не через KBData.mutate): mutate проглатывает
    // отказ и отдаёт false, а нужен сам текст ошибки.
    document.getElementById('tasks-list').addEventListener('click', function (e) {
        var box = e.target.closest('[data-task-toggle]');
        if (!box) return;
        var task = D.tasks.filter(function (t) { return t.id === box.dataset.taskToggle; })[0];
        if (!task) return;
        var done = !task.done;
        var id = Number(String(task.id).replace('task-', ''));
        // Предпросмотр мокапа (file://, ?demo=1) — сервера нет: меняем
        // локально, как раньше.
        if (!window.V2Api || !window.V2Api.token()) {
            applyTaskDone(task, done);
            renderTasks();
            renderCalendar();
            return;
        }
        // Пока ответ не пришёл — галочка не нажимается: иначе второй клик
        // отправил бы повторный PATCH с тем же статусом.
        box.disabled = true;
        window.V2Api.api('/tasks/' + id, { method: 'PATCH', body: { status: done ? 'done' : 'todo' } })
            .then(function () {
                applyTaskDone(task, done);
                renderTasks();
                renderCalendar();
            })
            .catch(function (err) {
                box.disabled = false;
                if (window.KBToast) window.KBToast.show('Задача не сохранена: ' + humanErrorText(err), true);
            });
    });
    // Локальное состояние задачи: отметка «выполнено» и дата закрытия.
    function applyTaskDone(task, done) {
        task.done = done;
        if (done) {
            // B3: дата закрытия задачи — по UTC, чтобы совпадать с серверной датой.
            var todayUtc = todayUTC();
            var dd = String(todayUtc.getUTCDate()).padStart(2, '0');
            var mm = String(todayUtc.getUTCMonth() + 1).padStart(2, '0');
            task.closed = 'закрыто ' + dd + '.' + mm;
        } else delete task.closed;
    }

    // Фильтры «Все / Просроченные» над списком задач. Нажатое состояние —
    // aria-pressed, как в фильтрах финансов; список перерисовывается целиком.
    var taskFilters = document.querySelectorAll('#view-tasks [data-task-filter]');
    function setTaskFilter(value) {
        taskFilter = value;
        taskFilters.forEach(function (other) {
            other.setAttribute('aria-pressed', String(other.dataset.taskFilter === value));
        });
        renderTasks();
    }
    taskFilters.forEach(function (button) {
        button.addEventListener('click', function () { setTaskFilter(button.dataset.taskFilter); });
    });

    // ---------- Календарь из данных ----------
    var MONTHS = ['январь', 'февраль', 'март', 'апрель', 'май', 'июнь', 'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'];
    var CAL_TYPES = { a: 'Сделка', b: 'Оплата', c: 'Задача' };
    var CAL_PILLS = { a: 'accent', b: 'ok', c: 'warn' };
    // События показываемого месяца — только из уже загруженных коллекций
    // KBData (их наполняет boot.js при старте страницы): срок активной сделки,
    // плановая дата оплаты из условий отсрочки и срок открытой задачи.
    // Своих сетевых запросов календарь не делает. Демо-месяца больше нет:
    // сетка рисуется для любого месяца, а пустой месяц честно остаётся пустым.
    function dealLabel(c) {
        // Карточка без клиента (на проде их большинство) иначе давала бы
        // пустой чип — берём заголовок сделки.
        return String(c.client || c.title || ('Сделка ' + c.id));
    }
    function calendarEvents() {
        var events = {};
        function push(day, ev) { (events[day] = events[day] || []).push(ev); }
        function inMonth(d) { return !!d && d.getFullYear() === cal.y && d.getMonth() === cal.m; }
        D.cards.forEach(function (c) {
            // Закрытые по статусу и полностью выписанные в календарь не
            // попадают — как раньше, под общим 'done'.
            if (c.stage === 'done' || c.stage === 'closed') return;
            var store = D.storeName ? D.storeName(c.store) : '';
            var d = parseDeadline(c.deadline);
            if (inMonth(d)) {
                push(d.getDate(), {
                    cls: 'a', kind: 'card', id: c.id, text: dealLabel(c),
                    note: [c.id, statusName(c.stage), store].filter(Boolean).join(' · ')
                });
            }
            // Дата оплаты: сохранённые условия отсрочки (payment_due_date с
            // сервера) или снимок «Деталей оплаты», заданный в текущей сессии.
            // Пока сделка оплачена полностью, план не показываем — это уже
            // история, а не то, что календарь должен напоминать.
            var iso = (c.amount - c.paidAmount > 0)
                ? String(c.paymentDueDate || (c.paymentDetails && c.paymentDetails.due) || '').slice(0, 10) : '';
            var pm = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
            if (pm) {
                var pd = new Date(+pm[1], +pm[2] - 1, +pm[3]);
                if (inMonth(pd)) {
                    push(pd.getDate(), {
                        cls: 'b', kind: 'card', id: c.id, text: 'Оплата · ' + dealLabel(c),
                        note: [c.id, 'к оплате ' + money(Math.max(0, c.amount - c.paidAmount)) + ' BYN'].join(' · ')
                    });
                }
            }
        });
        D.tasks.forEach(function (t) {
            if (t.done) return;
            var d = parseDeadline(t.due);
            if (!inMonth(d)) return;
            var user = D.users.filter(function (u) { return u.id === t.assignee; })[0];
            push(d.getDate(), {
                cls: 'c', kind: 'task', id: t.id, text: t.title,
                note: 'Задача' + (user ? ' · ' + userNameOff(user) : '')
            });
        });
        return events;
    }
    // Снимок событий показываемого месяца — по нему же открывается список дня.
    var calMonthEvents = {};
    // Короткое имя дня недели. На узком экране сетка превращается в повестку
    // (см. .cal в @media max-width: 600px), где одного числа мало: подпись
    // подставляется через content: attr(data-wd), в сетке она не нужна.
    var CAL_WD = ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'];
    // Подпись дня для aria-атрибутов и заголовка диалога — числовой формат
    // «05.09.2026»: склонение месяца («5 сентября») в сборном виде ломается.
    function calDayLabel(day) {
        return String(day).padStart(2, '0') + '.' + String(cal.m + 1).padStart(2, '0') + '.' + cal.y;
    }
    function renderCalendar() {
        var grid = document.getElementById('shell-cal-grid');
        if (!grid) return;
        var offset = (new Date(cal.y, cal.m, 1).getDay() + 6) % 7; // Пн = 0
        var days = new Date(cal.y, cal.m + 1, 0).getDate();
        var cells = Math.ceil((offset + days) / 7) * 7;
        calMonthEvents = calendarEvents();
        var total = 0;
        var html = '<div class="wname">Пн</div><div class="wname">Вт</div><div class="wname">Ср</div><div class="wname">Чт</div><div class="wname">Пт</div><div class="wname we">Сб</div><div class="wname we">Вс</div>';
        for (var i = 0; i < cells; i++) {
            var day = i - offset + 1;
            if (day < 1 || day > days) { html += '<div class="day cal-day-empty"></div>'; continue; }
            // B3: подсветка «сегодня» — по UTC, в соответствии с серверными датами.
            var todayUtc = todayUTC();
            var isToday = todayUtc.getUTCFullYear() === cal.y && todayUtc.getUTCMonth() === cal.m && todayUtc.getUTCDate() === day;
            var dayEvents = calMonthEvents[day] || [];
            total += dayEvents.length;
            var shown = dayEvents.slice(0, 2);
            var hidden = dayEvents.length - shown.length;
            var caption = esc(calDayLabel(day));
            // День недели нужен и самой кнопке/подписи номера: на телефоне
            // календарь становится повесткой, и `attr(data-wd)` читает
            // атрибут СВОЕГО элемента — у номера его не было, и подпись
            // дня не показывалась вовсе.
            var wd = CAL_WD[(offset + i) % 7];
            html += '<div class="day' + (isToday ? ' today' : '') + '" data-wd="' + wd + '"' + (dayEvents.length ? ' data-cal-day="' + day + '"' : '') + '>' +
                // День с событиями — кнопка: так список дня доступен и с клавиатуры.
                (dayEvents.length
                    ? '<button type="button" class="n" data-wd="' + wd + '" aria-label="События дня ' + caption + ': ' + dayEvents.length + '">' + day + '</button>'
                    : '<span class="n" data-wd="' + wd + '">' + day + '</span>') +
                shown.map(function (ev) {
                    return '<button type="button" class="ev ' + ev.cls + '" title="' + esc(ev.text) + '"' +
                        ' data-cal-kind="' + ev.kind + '" data-cal-id="' + esc(ev.id) + '">' + esc(ev.text) + '</button>';
                }).join('') +
                (hidden > 0 ? '<button type="button" class="more" aria-label="Показать все события дня ' + caption + ', ещё ' + hidden + '">+' + hidden + ' ещё</button>' : '') +
                '</div>';
        }
        grid.innerHTML = html;
        var label = document.getElementById('cal-month');
        if (label) label.textContent = MONTHS[cal.m] + ' ' + cal.y;
        var note = document.getElementById('cal-note');
        if (note) note.hidden = total !== 0;
    }
    // Переход к объекту — существующими путями v2, своего роутера не заводим:
    // сделка открывается мостом KBBoard.open (он же у уведомлений, «Пульта
    // дня» и «Клиента 360»), задача — переходом в раздел «Задачи» с фокусом
    // на её строке: отдельной карточки задачи в v2 нет, как нет её и в legacy.
    function taskRowOf(id) {
        var selector = '#tasks-list [data-task-toggle="' + id + '"]';
        var row = document.querySelector(selector);
        // Задача могла быть скрыта фильтром «Просроченные» — снимаем его,
        // иначе клик по её событию никуда не ведёт.
        if (!row && taskFilter !== 'all') { setTaskFilter('all'); row = document.querySelector(selector); }
        return row;
    }
    function openCalEvent(kind, id) {
        if (!id) return;
        if (kind === 'card') {
            if (window.KBBoard && window.KBBoard.open) window.KBBoard.open(String(id));
            return;
        }
        var link = document.querySelector('.rail [data-view="tasks"]');
        // Раздел — штатным кликом по рейке: navigation.js отрабатывает
        // синхронно, поэтому его rAF (скролл окна в ноль) уже поставлен в
        // очередь раньше нашего и фокус строки не перебьёт.
        if (link) link.click();
        var row = taskRowOf(id);
        if (!row) return;
        requestAnimationFrame(function () {
            row.scrollIntoView({ block: 'center' });
            row.focus({ preventScroll: true });
        });
    }
    var calDialog = null;
    var calOpener = null;
    function ensureCalDialog() {
        if (calDialog) return calDialog;
        calDialog = document.createElement('dialog');
        calDialog.className = 'cal-day-dialog';
        calDialog.setAttribute('aria-labelledby', 'cal-day-title');
        calDialog.addEventListener('click', function (e) {
            if (e.target === calDialog || e.target.closest('[data-cal-close]')) { calDialog.close(); return; }
            var item = e.target.closest('[data-cal-kind]');
            if (!item) return;
            // Возвращать фокус в ячейку не нужно — он уйдёт к открытому объекту.
            calOpener = null;
            calDialog.close();
            openCalEvent(item.dataset.calKind, item.dataset.calId);
        });
        calDialog.addEventListener('close', function () {
            if (calOpener && calOpener.isConnected) calOpener.focus();
            calOpener = null;
        });
        document.body.append(calDialog);
        return calDialog;
    }
    function openDayDialog(day) {
        var dayEvents = calMonthEvents[day] || [];
        if (!dayEvents.length) return;
        var dlg = ensureCalDialog();
        calOpener = document.activeElement;
        dlg.innerHTML = '<h2 id="cal-day-title">События ' + esc(calDayLabel(day)) + '</h2>' +
            '<div class="cal-day-list">' + dayEvents.map(function (ev) {
                return '<button type="button" class="trow" data-cal-kind="' + ev.kind + '" data-cal-id="' + esc(ev.id) + '"' +
                    ' aria-label="' + esc(CAL_TYPES[ev.cls] + ': ' + ev.text + (ev.note ? '. ' + ev.note : '')) + '">' +
                    '<span class="grow"><span class="t">' + esc(ev.text) + '</span>' +
                    (ev.note ? '<span class="sub">' + esc(ev.note) + '</span>' : '') + '</span>' +
                    '<span class="pill ' + CAL_PILLS[ev.cls] + '">' + CAL_TYPES[ev.cls] + '</span></button>';
            }).join('') + '</div>' +
            '<p class="fin-note">Сделка открывается карточкой на доске, задача — переходом к её строке в списке.</p>' +
            '<button type="button" class="btn btn-ghost btn-sm" data-cal-close>Закрыть</button>';
        dlg.showModal();
    }
    // Клик по дню (мимо чипа) или по «+N ещё» — список событий дня, клик по
    // чипу — переход к объекту. Один делегированный обработчик: сетка
    // перерисовывается целиком при каждом изменении данных.
    var calGrid = document.getElementById('shell-cal-grid');
    if (calGrid) calGrid.addEventListener('click', function (e) {
        var chip = e.target.closest('.ev');
        if (chip) { openCalEvent(chip.dataset.calKind, chip.dataset.calId); return; }
        var cell = e.target.closest('.day[data-cal-day]');
        if (cell) openDayDialog(Number(cell.dataset.calDay));
    });
    document.getElementById('day-only-mine').addEventListener('click', openMeDialog);
    document.getElementById('task-new').addEventListener('click', openTaskDialog);
    document.getElementById('cal-prev').addEventListener('click', function () { cal.m--; if (cal.m < 0) { cal.m = 11; cal.y--; } renderCalendar(); });
    document.getElementById('cal-next').addEventListener('click', function () { cal.m++; if (cal.m > 11) { cal.m = 0; cal.y++; } renderCalendar(); });
    document.getElementById('cal-today').addEventListener('click', function () { var t = todayUTC(); cal = { y: t.getUTCFullYear(), m: t.getUTCMonth() }; renderCalendar(); });

    // ---------- Обновление инсайтов после загрузки и reload ----------
    // KBData.reload() (boot: KBApi.all() обновляет коллекции на месте) — путь,
    // после которого разделы инсайтов остаются на старом снимке. Доску
    // перерисовывает свой подписчик в board.js, а «Пульт дня» и календарь
    // догоняют через kb:documents. Здесь — только задачи и клиенты: то, чем
    // kb:documents не закрывается (двойной перерисовки того же узла на одно
    // событие специально избегаем).
    // Ленивость пункта 3 плана не ломается: скрытый раздел вхолостую не
    // рисуется, а помечается «устаревшим» и догоняет в момент, когда его
    // показывают. navigation.js ничего не рассылает (переход — pushState +
    // синхронная смена hidden/class), поэтому следим за атрибутами тем же
    // приёмом, что и отложенная сборка #view-fin в прототипе.
    function viewShown(id) {
        var view = document.getElementById(id);
        if (!view) return false;
        // `.view.active { display: flex }` из авторских стилей перебивает
        // дефолтное [hidden] { display: none }, так что показан раздел, если
        // снят hidden ИЛИ навешан .active.
        return !view.hidden || view.classList.contains('active');
    }
    var staleSections = {};
    function renderSection(name) {
        delete staleSections[name];
        if (name === 'clients') renderClients();
        else if (name === 'tasks') renderTasks();
        else if (name === 'day') {
            renderDay();
            renderCalendar();
        }
    }
    function refreshSection(name) {
        if (viewShown('view-' + name)) renderSection(name);
        else staleSections[name] = true;   // перерисуем при показе
    }
    ['tasks', 'clients', 'day'].forEach(function (name) {
        var view = document.getElementById('view-' + name);
        if (!view || typeof MutationObserver !== 'function') return;
        new MutationObserver(function () {
            if (staleSections[name] && viewShown('view-' + name)) renderSection(name);
        }).observe(view, { attributes: true, attributeFilter: ['hidden', 'class'] });
    });
    document.addEventListener('kb:reloaded', function () {
        window.KBInsightsBalance.invalidate();
        refreshSection('tasks');
        refreshSection('clients');
    });

    document.addEventListener('kb:documents', function () { refreshSection('day'); });
    // А-1 (аудит 2026-10-05): доска грузится страницами по 80 и после каждой
    // шлёт kb:cards-appended. Без подписки «Пульт дня» навсегда оставался на
    // первых 80 сделках — на 367 активных это пятая часть реальной картины.
    // Здесь только 'day': клиенты и задачи от страниц доски не зависят, а
    // kb:reloaded/kb:documents их уже закрывают (двойной перерисовки того же
    // узла на одно событие избегаем).
    document.addEventListener('kb:cards-appended', function () { refreshSection('day'); });
    document.addEventListener('kb:payment-saved', function () { renderCalendar(); });
    document.addEventListener('kb:dictionaries-changed', function () { renderDay(); renderClients(); renderTasks(); renderCalendar(); });
    renderDay();
    renderClients();
    renderTasks();
    renderCalendar();
})();

/* ============================================================
   Клиенты — живой CRM-функционал v2 (фидбек 18.09):
   создание, редактирование, удаление, баланс кассы, приём оплаты.
   ============================================================ */
(function () {
    'use strict';
    var insightsBalance = window.KBInsightsBalance;
    var numeric = insightsBalance.numeric;
    // Текст ошибки сервера — общий хелпер файла (первый IIFE): у FastAPI 422
    // detail — массив объектов {loc, msg, type}, и в тост он попадал как
    // «[object Object]».
    var humanErrorText = window.KBInsightsError.humanErrorText;
    // Терминальная ошибка хранится в closure, а не только в dataset: renderClients
    // пересоздаёт body и может затереть DOM-метку раньше, чем observer успеет
    // увидеть mutation. Ключ одновременно защищает от ретрая старого клиента.
    var balanceErrorClientId = null;
    function fmtKop(v) {
        return (Math.round(v) / 100).toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    function updateCashLine(drawer, balanceClientId, bal, errorMessage) {
        if (numeric(drawer.dataset.clientId) !== balanceClientId) return;
        var line = document.getElementById('cl-cash-line');
        if (!line) return;
        if (errorMessage) {
            line.textContent = errorMessage;
            return;
        }
        // Позиция — по ПРЕДЪЯВЛЕННЫМ сделкам (выписанные накладной или
        // «Сборка»): невыписанные сделки в работе клиенту ещё не предъявлены
        // и в долг не входят (решение владельца 28.12.2026). Fallback на
        // balance — для сервера без новых полей.
        var position = bal.presented_balance != null ? bal.presented_balance : bal.balance;
        var cents = Math.round(position * 100);
        line.textContent = cents > 0 ? fmtKop(cents) + ' BYN — переплата клиента'
            : cents < 0 ? fmtKop(cents) + ' BYN — долг клиента'
            : '0,00 BYN';
    }
    // Свои esc: esc из первого IIFE сюда не виден, а значения клиента
    // (например contact_person из импорта писем) подставляются в value-атрибут.
    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }
    // contactPhone нужен только здесь (кнопка «Позвонить»), поэтому функция
    // живёт в этом IIFE, а не в первом: вызов из чужей области видимости
    // падал с ReferenceError, как только у клиента пустой phone.
    function contactPhone(raw) {
        var m = String(raw == null ? '' : raw).match(/"phone"\s*:\s*"([^"]+)"/);
        return m ? m[1] : '';
    }
    // Перечитываем данные, а не перезагружаем страницу: location.reload()
    // сбрасывал позицию прокрутки, фильтры доски и открытые разделы — и
    // человек терял контекст после каждой оплаты (U-05). KBData.reload
    // пересобирает данные на месте и шлёт kb:reloaded — разделы
    // перерисовываются сами.
    function refreshAll() {
        if (window.KBData && typeof window.KBData.reload === 'function') {
            window.KBData.reload().catch(function (err) {
                toast('Не удалось обновить данные: ' + humanErrorText(err, 'ошибка'), true);
            });
            return;
        }
        location.reload();
    }

    // Тост — общий на весь интерфейс (KBToast в boot.js), как и в доске и
    // админке: элемент #kb-toast один на страницу, и локальный таймер
    // гасил бы чужое сообщение. alert блокирует страницу, тост — нет.
    function toast(text, isError) {
        if (window.KBToast) { window.KBToast.show(text, isError); return; }
        // Предпросмотр мокапа (file://, ?demo=1) — загрузчика нет.
        var t = document.getElementById('kb-toast');
        if (!t) return;
        t.hidden = false;
        t.textContent = text;
        t.classList.toggle('toast-error', Boolean(isError));
    }

    // Фидбек 20.09: создание/редактирование клиента было цепочкой нативных
    // window.prompt («каждое поле отдельно по очереди») — заменено одной
    // формой-диалогом в стиле mgmt-dialog админки (класс .v2-form-dialog
    // из management.css). Поля те же пять, что были в prompt-цепочке.
    var CL_FIELDS = [
        ['name', 'Имя клиента*', true, 'text'],
        ['phone', 'Телефон', false, 'tel'],
        ['unp', 'УНП', false, 'text'],
        ['contact_person', 'Контактное лицо', false, 'text'],
        ['address', 'Адрес', false, 'text']
    ];
    var clDialog = null;
    var clResolve = null;
    var clOpener = null;
    function ensureClientDialog() {
        if (clDialog) return clDialog;
        clDialog = document.createElement('dialog');
        clDialog.id = 'cl-dialog';
        clDialog.className = 'v2-form-dialog';
        clDialog.setAttribute('aria-labelledby', 'cl-dialog-title');
        // Любое закрытие без сабмита («Отмена», Escape/cancel, клик мимо
        // невозможен у showModal) — отмена: отдаём null и возвращаем фокус.
        clDialog.addEventListener('close', function () {
            var resolve = clResolve;
            clResolve = null;
            if (resolve) resolve(null);
            if (clOpener && clOpener.isConnected) clOpener.focus();
            clOpener = null;
            // B4-паттерн mgmt-dialog: чистим форму, чтобы скрытые required-поля
            // не блокировали следующий сабмит.
            clDialog.innerHTML = '';
        });
        document.body.append(clDialog);
        return clDialog;
    }
    function openClientForm(client, opener) {
        if (!window.V2Api || !window.V2Api.token()) {
            toast('Доступно только при подключении к CRM.', true);
            return Promise.resolve(null);
        }
        var dlg = ensureClientDialog();
        clOpener = opener || null;
        dlg.innerHTML = '<form id="cl-form"><h2 id="cl-dialog-title">' + (client ? 'Редактирование клиента' : 'Новый клиент') + '</h2>' +
            '<div class="mgmt-fields">' + CL_FIELDS.map(function (f) {
                var value = client ? (client[f[0]] || '') : '';
                return '<label for="cl-f-' + f[0] + '"><span>' + f[1] + '</span>' +
                    '<input id="cl-f-' + f[0] + '" name="' + f[0] + '" type="' + f[3] + '"' +
                    (f[2] ? ' required' : '') + ' value="' + esc(value) + '"></label>';
            }).join('') + '</div>' +
            '<p id="cl-form-error" role="alert"></p>' +
            '<div class="mgmt-actions"><button class="btn btn-ghost" type="button" data-cl-cancel>Отмена</button>' +
            '<button class="btn btn-ghost" type="submit">Сохранить</button></div></form>';
        dlg.querySelector('[data-cl-cancel]').addEventListener('click', function () { dlg.close(); });
        dlg.querySelector('#cl-form').addEventListener('submit', function (event) {
            event.preventDefault();
            var raw = Object.fromEntries(new FormData(event.target));
            var values = {};
            Object.keys(raw).forEach(function (k) { values[k] = String(raw[k]).trim(); });
            // Валидация имени — как в прежней prompt-цепочке.
            if (!values.name) { dlg.querySelector('#cl-form-error').textContent = 'Имя обязательно.'; return; }
            var resolve = clResolve;
            clResolve = null;
            dlg.close();
            if (resolve) resolve(values);
        });
        var promise = new Promise(function (resolve) { clResolve = resolve; });
        dlg.showModal();
        dlg.querySelector('#cl-f-name').focus();
        return promise;
    }

    // Одно поле ввода — тот же диалог-форма, что и карточка клиента, но без
    // лишних полей. Раньше название сделки спрашивал нативный window.prompt:
    // он выглядит чужеродно и блокирует страницу (U-07).
    var textDialog = null;
    var textResolve = null;
    var textOpener = null;
    function ensureTextDialog() {
        if (textDialog) return textDialog;
        textDialog = document.createElement('dialog');
        textDialog.id = 'cl-text-dialog';
        textDialog.className = 'v2-form-dialog';
        textDialog.setAttribute('aria-labelledby', 'cl-text-dialog-title');
        textDialog.addEventListener('close', function () {
            var resolve = textResolve;
            textResolve = null;
            if (resolve) resolve(null);
            if (textOpener && textOpener.isConnected) textOpener.focus();
            textOpener = null;
            textDialog.innerHTML = '';
        });
        document.body.append(textDialog);
        return textDialog;
    }
    // opts: { title, label, value, submitText, opener }
    function openTextForm(opts) {
        opts = opts || {};
        if (!window.V2Api || !window.V2Api.token()) {
            toast('Доступно только при подключении к CRM.', true);
            return Promise.resolve(null);
        }
        var dlg = ensureTextDialog();
        textOpener = opts.opener || null;
        dlg.innerHTML = '<form id="cl-text-form"><h2 id="cl-text-dialog-title">' + esc(opts.title || '') + '</h2>' +
            '<div class="mgmt-fields"><label for="cl-text-value"><span>' + esc(opts.label || '') + '</span>' +
            '<input id="cl-text-value" name="value" type="text" required value="' + esc(opts.value || '') + '"></label></div>' +
            '<p id="cl-text-error" role="alert"></p>' +
            '<div class="mgmt-actions"><button class="btn btn-ghost" type="button" data-cl-text-cancel>Отмена</button>' +
            '<button class="btn btn-ghost" type="submit">' + esc(opts.submitText || 'Сохранить') + '</button></div></form>';
        dlg.querySelector('[data-cl-text-cancel]').addEventListener('click', function () { dlg.close(); });
        dlg.querySelector('#cl-text-form').addEventListener('submit', function (event) {
            event.preventDefault();
            var value = String(event.target.querySelector('#cl-text-value').value || '').trim();
            if (!value) { dlg.querySelector('#cl-text-error').textContent = 'Заполните поле.'; return; }
            var resolve = textResolve;
            textResolve = null;
            dlg.close();
            if (resolve) resolve(value);
        });
        var promise = new Promise(function (resolve) { textResolve = resolve; });
        dlg.showModal();
        dlg.querySelector('#cl-text-value').focus();
        return promise;
    }

    function openNewDealFor(clientId, opener) {
        var cl = (window.KBData.clients || []).filter(function (c) { return numeric(c.id) === numeric(clientId); })[0];
        openTextForm({
            title: 'Новая сделка',
            label: 'Название сделки',
            value: cl ? (cl.name || '') : '',
            submitText: 'Создать',
            opener: opener
        }).then(function (title) {
            if (!title) return;
            window.V2Api.api('/kanban/cards', { method: 'POST', body: { title: title, status: 'Новый запрос', total_amount: 0, client_id: numeric(clientId) } })
                .then(function () { toast('Сделка создана в «Новый запрос».'); refreshAll(); })
                .catch(function (e) { toast('Не создано: ' + humanErrorText(e, 'ошибка'), true); });
        });
    }

    // Приём оплаты в кассу клиента — одна реализация на оба места входа
    // (кнопка в дровере и обработчик клика). Без нативного alert (он
    // блокирует страницу), с защитой от двойного клика и без перезагрузки
    // страницы (U-05, U-07).
    function payToClientCash(clientId, amount, button) {
        if (!isFinite(amount) || amount <= 0) { toast('Укажите сумму оплаты.', true); return; }
        var num = numeric(clientId);
        if (!num) return;
        if (button) button.disabled = true;
        var request = function () {
            return window.V2Api.api('/clients/' + num + '/payments', { method: 'POST', body: { amount: amount, note: 'Оплата в кассу (v2)' } });
        };
        // _guardCreate не даёт провести два одинаковых POST: второй клик
        // по «Принять» уходил в две оплаты.
        var guarded = window.V2Api._guardCreate
            ? window.V2Api._guardCreate('client-payment:' + num + ':' + amount, request)
            : request();
        guarded
            .then(function () {
                // Баланс перечитывается: без сброса кеша дровер продолжил бы
                // показывать прежнюю сумму кассы.
                insightsBalance.invalidate();
                toast('Оплата ' + amount + ' BYN принята в кассу клиента.');
                refreshAll();
            })
            .catch(function (e2) { toast('Не принято: ' + humanErrorText(e2, 'ошибка'), true); })
            .finally(function () { if (button) button.disabled = false; });
    }

    document.addEventListener('click', function (event) {
        var deal = event.target.closest('[data-cl-new-deal]');
        if (deal && window.V2Api && window.V2Api.token()) { openNewDealFor(deal.dataset.clNewDeal, deal); return; }
        // Приём оплаты в кассу клиента прямо из карточки клиента (фидбек 18.09)
        var cashBtn = event.target.closest('#cl-cash-add');
        if (cashBtn) {
            var drawerEl = document.getElementById('cl-drawer');
            var input = document.getElementById('cl-cash-amount');
            var amount = parseFloat(String(input && input.value || '').replace(/\s|\u00a0/g, '').replace(',', '.'));
            payToClientCash(drawerEl && drawerEl.dataset.clientId || '', amount, cashBtn);
            return;
        }
        var call = event.target.closest('[data-cl-call]');
        if (call) {
            var cl = (window.KBData.clients || []).filter(function (c) { return numeric(c.id) === numeric(call.dataset.clCall); })[0];
            var phone = cl ? String(cl.phone || contactPhone(cl.contact_person) || '').trim() : '';
            // Кнопка без телефона отрисована disabled — ветка страхует любой
            // случай, где телефон всё-таки пустой (null, «», клиент пришёл без
            // contact_person): раньше это был молчаливый no-op.
            if (!phone) { toast(cl ? 'Телефон клиента не указан.' : 'Клиент не найден в загруженных данных.', true); return; }
            window.open('tel:' + phone.replace(/[^+0-9]/g, ''), '_self');
            return;
        }
    });

    var newBtn = document.getElementById('cl-new');
    if (newBtn) newBtn.addEventListener('click', function (event) {
        openClientForm(null, event.currentTarget).then(function (fields) {
            if (!fields) return;
            window.V2Api.api('/clients', { method: 'POST', body: fields })
                .then(function () {
                    // Тост должен успеть показаться до перезагрузки — раньше
                    // эту паузу держал модальный alert.
                    toast('Клиент создан.');
                    setTimeout(refreshAll, 600);
                })
                .catch(function (e) { toast('Не создано: ' + humanErrorText(e, 'ошибка'), true); });
        });
    });

    document.addEventListener('click', function (event) {
        var editBtn = event.target.closest('[data-cl-edit]');
        if (editBtn) {
            var num = numeric(editBtn.dataset.clEdit);
            var client = (window.KBData.clients || []).filter(function (c) { return numeric(c.id) === num; })[0];
            if (!client) return;
            openClientForm(client, editBtn).then(function (fields) {
                if (!fields) return;
                window.V2Api.api('/clients/' + num, { method: 'PATCH', body: fields })
                    .then(function () { toast('Клиент сохранён.'); setTimeout(refreshAll, 600); })
                    .catch(function (e) { toast('Не сохранено: ' + humanErrorText(e, 'ошибка'), true); });
            });
            return;
        }
        var delBtn = event.target.closest('[data-cl-delete]');
        if (delBtn) {
            // Удалять клиента может только администратор (clients_router.py:205,
            // require_role("admin","superadmin")): не-админу кнопка спрятана
            // меткой data-admin-only, но и по прямому обращению (список или
            // карточка клиента) запрос не уходит — сервер ответил бы 403.
            if (window.V2Api && !window.V2Api.isAdmin()) {
                toast('Удалить клиента может только администратор.', true);
                return;
            }
            var num2 = numeric(delBtn.dataset.clDelete);
            var cl = (window.KBData.clients || []).filter(function (c) { return numeric(c.id) === num2; })[0];
            if (!cl) return;
            // Подтверждение — тем же диалогом, что и на доске (KBConfirm),
            // а не нативным window.confirm (U-07).
            if (!window.KBConfirm) {
                toast('Подтверждение недоступно — удаление не выполнено.', true);
                return;
            }
            window.KBConfirm.ask({
                title: 'Удалить клиента?',
                message: 'Клиент «' + (cl.name || '') + '» будет удалён. Сделки останутся, но отвяжутся от клиента. Если у клиента есть движения по кассе, сервер откажет в удалении — сначала обнулите или закройте кассу.',
                confirmText: 'Удалить'
            }).then(function (ok) {
                if (!ok) return;
                window.V2Api.api('/clients/' + num2, { method: 'DELETE' })
                    .then(function () { toast('Клиент удалён.'); refreshAll(); })
                    .catch(function (e) { toast('Не удалено: ' + humanErrorText(e, 'недостаточно прав'), true); });
            });
        }
    });

    // Волна C (24.10): журнал денег клиента — приходы, возвраты и привязки
    // к сделкам одной лентой. «Сколько внесено по карточке» — здесь же, у
    // строки привязки указана сделка.
    function renderClientLedger(drawer, bal) {
        var host = drawer.querySelector('#cl-ledger');
        if (!host) return;
        var rows = [];
        // Приходы клиента можно править (решение владельца 28.12.2026): сумма,
        // дата, способ оплаты, примечание и привязка к сделке. Возвраты не
        // правятся — их оформляют отдельной операцией.
        ledgerPayments = {};
        (bal.payments || []).forEach(function (p) {
            var d = (p.paid_at || p.created_at || '').slice(0, 10);
            if (p.kind === 'refund') {
                rows.push({ d: d, t: 'Возврат ' + p.amount + ' BYN' + (p.method ? ' (' + p.method + ')' : ''), sub: (p.note || ''), sign: -1, ts: p.created_at || '' });
            } else {
                ledgerPayments[p.id] = p;
                rows.push({ d: d, t: 'Взнос +' + p.amount + ' BYN' + (p.method ? ' (' + p.method + ')' : '') + (p.card_id ? ' · по сделке #' + p.card_id : ''), sub: (p.note || ''), sign: 1, ts: p.created_at || '', pid: p.id });
            }
        });
        (bal.allocations || []).forEach(function (a) {
            var d = (a.created_at || '').slice(0, 10);
            var src = a.source === 'balance' ? 'из свободного баланса' : a.source === 'migration' ? 'перенос истории' : a.source === 'amount' ? 'подогнано под сумму сделки' : 'оплатой деньгами';
            rows.push({
                d: d,
                t: (a.status === 'annulled' ? 'Отмена привязки ' : 'Привязка к сделке #' + a.card_id + ': ') +
                    (a.status === 'annulled' ? a.amount + ' BYN со сделки #' + a.card_id : a.amount + ' BYN (' + src + ')'),
                sub: (a.note || ''),
                sign: 0,
                dim: a.status === 'annulled',
                ts: a.created_at || ''
            });
        });
        rows.sort(function (x, y) { return (x.ts < y.ts ? 1 : x.ts > y.ts ? -1 : 0); });
        if (!rows.length) {
            host.innerHTML = '<span class="t">Движений денег пока нет</span>';
            return;
        }
        host.className = 'cl-ledger';
        host.innerHTML = '<div class="trow"><span class="grow"><span class="t">Деньги клиента</span>' +
            '<div class="sub">касса ' + (bal.payments_total || 0) + ' BYN · свободно ' + (bal.available || 0) + ' BYN · привязано ' + (bal.paid_on_cards || 0) + ' BYN</div></span></div>' +
            rows.slice(0, 15).map(function (r) {
                return '<div class="trow' + (r.dim ? ' done' : '') + '"><span class="grow"><span class="t">' + esc(r.t) + '</span>' +
                    '<div class="sub">' + esc(r.d) + (r.sub ? ' · ' + esc(r.sub) : '') + '</div></span>' +
                    (r.pid ? '<button type="button" class="btn btn-ghost btn-sm" data-cl-pay-edit="' + esc(r.pid) + '" data-admin-only>Изменить</button>' : '') +
                    '</div>';
            }).join('') +
            (rows.length > 15 ? '<p class="fin-note">Показаны последние 15 из ' + rows.length + '</p>' : '');
        // Правка прихода — только администратору (clients_router.py: PATCH
        // /clients/{id}/payments/{payment_id}, require_role("admin","superadmin")).
        // Метка data-admin-only прячет кнопку у менеджера (загрузчик V2Role.apply),
        // как это сделано с удалением клиента; по прямому обращению сервер
        // всё равно ответил бы 403.
        if (window.V2Role && window.V2Role.apply) window.V2Role.apply(host);
    }

    // Правка прихода денег клиента (решение владельца 28.12.2026): сумма,
    // дата платежа, способ оплаты, примечание и привязка к сделке.
    // Сервер сам откажет, если приход уже зачтён в сделку (сумму уменьшить
    // или перепривязать нельзя) — тогда показываем его сообщение.
    var ledgerPayments = {};
    var payDialog = null;
    var payResolve = null;
    var payOpener = null;
    function ensurePaymentDialog() {
        if (payDialog) return payDialog;
        payDialog = document.createElement('dialog');
        payDialog.id = 'cl-pay-dialog';
        payDialog.className = 'v2-form-dialog';
        payDialog.setAttribute('aria-labelledby', 'cl-pay-dialog-title');
        payDialog.addEventListener('close', function () {
            var resolve = payResolve;
            payResolve = null;
            if (resolve) resolve(null);
            if (payOpener && payOpener.isConnected) payOpener.focus();
            payOpener = null;
            payDialog.innerHTML = '';
        });
        document.body.append(payDialog);
        return payDialog;
    }
    // clientKey — ключ клиента во фронте («cl-16»), clientId — его номер в БД
    // (нужен для запросов к API). Сделки берём из общих данных CRM: во втором
    // IIFE своего clientDeals нет (он живёт в первом).
    function openPaymentForm(payment, clientId, clientKey, opener) {
        if (!window.V2Api || !window.V2Api.token()) {
            toast('Доступно только при подключении к CRM.', true);
            return Promise.resolve(null);
        }
        var dlg = ensurePaymentDialog();
        payOpener = opener || null;
        var deals = ((window.KBData && window.KBData.cards) || []).filter(function (c) {
            return String(c.clientId) === String(clientKey);
        });
        var method = payment.method || '';
        var paidDate = String(payment.paid_at || '').slice(0, 10);
        dlg.innerHTML = '<form id="cl-pay-form"><h2 id="cl-pay-dialog-title">Изменение прихода #' + esc(payment.id) + '</h2>' +
            '<div class="mgmt-fields">' +
            '<label for="cl-pay-amount"><span>Сумма, BYN*</span><input id="cl-pay-amount" name="amount" type="number" step="0.01" min="0.01" required value="' + esc(payment.amount) + '"></label>' +
            '<label for="cl-pay-date"><span>Дата платежа</span><input id="cl-pay-date" name="paid_at" type="date" value="' + esc(paidDate) + '"></label>' +
            '<label for="cl-pay-method"><span>Способ оплаты</span><select id="cl-pay-method" name="method">' +
            ['', 'наличные', 'карта', 'рс'].map(function (m) {
                return '<option value="' + esc(m) + '"' + (m === method ? ' selected' : '') + '>' + (m || '— не указан —') + '</option>';
            }).join('') + '</select></label>' +
            '<label for="cl-pay-card"><span>Сделка</span><select id="cl-pay-card" name="card_id">' +
            '<option value="">— без сделки —</option>' +
            deals.map(function (c) {
                var v = String(c.id);
                return '<option value="' + esc(v) + '"' + (String(payment.card_id || '') === v ? ' selected' : '') + '>' + esc(c.id) + ' · ' + esc(c.title) + '</option>';
            }).join('') + '</select></label>' +
            '<label for="cl-pay-note"><span>Примечание</span><input id="cl-pay-note" name="note" type="text" value="' + esc(payment.note || '') + '"></label>' +
            '</div>' +
            '<p id="cl-pay-error" role="alert"></p>' +
            '<div class="mgmt-actions"><button class="btn btn-ghost" type="button" data-cl-pay-cancel>Отмена</button>' +
            '<button class="btn btn-ghost" type="submit">Сохранить</button></div></form>';
        dlg.querySelector('[data-cl-pay-cancel]').addEventListener('click', function () { dlg.close(); });
        dlg.querySelector('#cl-pay-form').addEventListener('submit', function (event) {
            event.preventDefault();
            var amountRaw = String(event.target.querySelector('#cl-pay-amount').value || '').replace(/\s|\u00a0/g, '').replace(',', '.');
            var amount = parseFloat(amountRaw);
            if (!isFinite(amount) || amount <= 0) {
                dlg.querySelector('#cl-pay-error').textContent = 'Укажите сумму больше нуля.';
                return;
            }
            var date = String(event.target.querySelector('#cl-pay-date').value || '').trim();
            var cardRaw = String(event.target.querySelector('#cl-pay-card').value || '').trim();
            var body = {
                amount: amount,
                method: String(event.target.querySelector('#cl-pay-method').value || '').trim() || null,
                note: String(event.target.querySelector('#cl-pay-note').value || '').trim(),
                card_id: cardRaw ? Number(cardRaw) : null
            };
            // Пустая дата — оставляем прежнюю: сервер не даёт очистить дату
            // платежа (по ней считается касса дня).
            if (date) body.paid_at = date;
            var resolve = payResolve;
            payResolve = null;
            dlg.close();
            if (resolve) resolve(body);
        });
        var promise = new Promise(function (resolve) { payResolve = resolve; });
        dlg.showModal();
        dlg.querySelector('#cl-pay-amount').focus();
        return promise;
    }

    // Правка прихода из ленты денег клиента.
    document.addEventListener('click', function (event) {
        var btn = event.target.closest('[data-cl-pay-edit]');
        if (!btn) return;
        // Правка прихода — только администратору: у менеджера кнопка спрятана
        // меткой data-admin-only, но и по прямому обращению (старая вкладка в
        // браузере) сервер ответил бы 403 — говорим об этом прямо.
        if (window.V2Api && !window.V2Api.isAdmin()) {
            toast('Изменить приход может только администратор.', true);
            return;
        }
        var drawer = document.getElementById('cl-drawer');
        if (!drawer) return;
        var clientKey = String(drawer.dataset.clientId || '');
        var clientId = numeric(clientKey);
        var payment = ledgerPayments[Number(btn.dataset.clPayEdit)];
        if (!payment || !clientId) return;
        openPaymentForm(payment, clientId, clientKey, btn).then(function (body) {
            if (!body) return;
            window.V2Api.api('/clients/' + clientId + '/payments/' + payment.id, {
                method: 'PATCH',
                body: body
            }).then(function () {
                toast('Приход #' + payment.id + ' изменён.');
                insightsBalance.invalidate();
                refreshAll();
            }).catch(function (e2) {
                toast('Не изменено: ' + humanErrorText(e2, 'ошибка'), true);
            });
        });
    });

    // Drawer: баланс кассы + приём оплаты. Перерисовывается при смене клиента.
    function onDrawerChange() {
        var drawer = document.getElementById('cl-drawer');
        if (!drawer) return;
        var clientId = numeric(drawer.dataset.clientId);
        var body = drawer.querySelector('.drawer-body');
        if (!body) return;
        // Этот колбэк висит на MutationObserver того же поддерева, которое сам
        // и меняет (old.remove() + вставка блока). Без метки «в работе» каждый
        // виток заново запускает наблюдателя, очередь микротасков не иссякает —
        // страница перестаёт отвечать и сыплет запросами баланса до перезагрузки.
        // Ошибка терминальна на drawer, который переживает замену body: renderClients
        // не теряет состояние и не ретраит 404 через observer; несовпадение clientId
        // разрешает повтор после смены клиента.
        if (balanceErrorClientId !== null && balanceErrorClientId !== clientId) {
            balanceErrorClientId = null;
        }
        if (body.dataset.balanceDone === clientId + '' || body.dataset.balanceLoading === clientId + '' || body.dataset.balanceError === clientId + '' || drawer.dataset.balanceError === clientId + '' || balanceErrorClientId === clientId) return;
        var old = body.querySelector('[data-cl-balance-block]');
        if (old) old.remove();
        if (!clientId) return;
        body.dataset.balanceLoading = clientId + '';
        var block = document.createElement('div');
        block.setAttribute('data-cl-balance-block', '1');
        // Полоса баланса — только цифры. Формы оплаты здесь не было бы
        // вторым «Оплата, BYN» + «Принять» рядом с такой же формой в блоке
        // «Баланс кассы клиента» (вкладка «Оплаты»): на экране телефона
        // два одинаковых действия подряд — непонятно, куда нажимать.
        // Действие остаётся в одном месте — в блоке кассы, рядом с журналом
        // денег; а баланс виден с любой вкладки.
        block.innerHTML = '<p class="fin-note" data-cl-balance>Баланс кассы: загружается…</p>';
        body.insertAdjacentElement('afterbegin', block);
        if (!window.V2Api || !window.V2Api.token()) {
            drawer.dataset.balanceError = clientId + '';
            body.dataset.balanceError = clientId + '';
            delete body.dataset.balanceLoading;
            block.querySelector('[data-cl-balance]').textContent = '';
            return;
        }
        // B2 fix: не помечаем загрузку как завершённую до успешного ответа —
        // иначе при сетевом сбое «баланс: » кешируется как пустота и не ретраится.
        insightsBalance.get(clientId).then(function (bal) {
            if (numeric(drawer.dataset.clientId) === clientId) balanceErrorClientId = null;
            delete drawer.dataset.balanceError;
            delete body.dataset.balanceError;
            body.dataset.balanceDone = clientId + '';
            delete body.dataset.balanceLoading;
            updateCashLine(drawer, clientId, bal);
            var el = block.querySelector('[data-cl-balance]');
            // Долг и позиция — по предъявленным сделкам (как в отчёте
            // «Контроль»), деньги — по кассе клиента целиком.
            var position = bal.presented_balance != null ? bal.presented_balance : bal.balance;
            var clientDebt = bal.presented_debt != null ? bal.presented_debt : bal.debt;
            el.textContent = 'Касса клиента: ' + fmtKop(Math.round(bal.payments_total * 100)) + ' BYN' +
                ' · свободно ' + fmtKop(Math.round(bal.available * 100)) + ' BYN' +
                ' · привязано к сделкам ' + fmtKop(Math.round(bal.paid_on_cards * 100)) + ' BYN' +
                (clientDebt ? ' · долг по сделкам ' + fmtKop(Math.round(clientDebt * 100)) + ' BYN' : '') +
                (position > 0 ? ' — переплата клиента' : position < 0 ? ' — долг клиента' : '');
            renderClientLedger(drawer, bal);
        }).catch(function (err) {
            // B1 fix: не глотаем ошибку — показываем состояние и даём повторить.
            if (numeric(drawer.dataset.clientId) === clientId) balanceErrorClientId = clientId;
            drawer.dataset.balanceError = clientId + '';
            body.dataset.balanceError = clientId + '';
            delete body.dataset.balanceLoading;
            var errorMessage = 'Не удалось загрузить баланс' + (err && err.message ? ': ' + err.message : '');
            updateCashLine(drawer, clientId, null, errorMessage);
            var el = block.querySelector('[data-cl-balance]');
            // Отказ в строке — строка получает класс .fin-note-error: раньше
            // сообщение об отказе было такой же приглушённой подписью, как и
            // обычный баланс, и отличалось от него только словами (канон
            // 29.12 — «состояние сбоя»).
            if (el) {
                el.textContent = errorMessage;
                el.classList.add('fin-note-error');
            }
        });
    }
    var drawerEl = document.getElementById('cl-drawer');
    if (drawerEl) {
        new MutationObserver(onDrawerChange).observe(drawerEl, { childList: true, subtree: true });
        onDrawerChange();
        document.addEventListener('click', function (e) {
            if (e.target.closest('[data-cl-id]')) setTimeout(onDrawerChange, 50);
        });
    }
})();
