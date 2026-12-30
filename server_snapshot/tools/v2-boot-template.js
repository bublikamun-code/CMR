/* site-v2: загрузчик. Авторизация → чтение коллекций → сборка KBData в
   формах прототипа → подключение интерфейсных модулей. ?demo=1 или
   недоступный API — работа на демо-данных с честной пометкой.
   Этап 0 плана замены: только чтение; мутации живут до перезагрузки. */
(function () {
    'use strict';
    const DEMO = /[?&]demo=1/.test(location.search);
    // Элемент ищется на каждый вызов: boot стартует в <head>, до готовности DOM.
    const setText = function (t) {
        const el = document.getElementById('shell-source');
        if (el) el.textContent = t;
    };
    // Реестр уже вставленных модулей. «Повторить» на экране ошибки снова зовёт
    // bootApi(), а повторное исполнение модуля удваивает его document/window-
    // слушатели и оставляет второй экземпляр доски на своём массиве
    // KBData.cards (правки первого «отскакивают»). Ключ — исходный путь:
    // s.src дополняется кэш-штампом '?v=…'.
    const injected = {};
    function inject(src) {
        if (injected[src] || document.querySelector('script[data-v2-src="' + src + '"]')) {
            injected[src] = true;
            return Promise.resolve();
        }
        injected[src] = true;
        return new Promise(function (resolve, reject) {
            const s = document.createElement('script');
            // data-v2-src — исходный путь без штампа: по нему в DevTools видны
            // дубли, и он же подстраховывает реестр (скрипт мог быть в разметке).
            s.dataset.v2Src = src;
            // Кэш-штамп сборки: после деплоя браузер не держит старый модуль
            s.src = src + (window.V2_ASSET_VER ? '?v=' + window.V2_ASSET_VER : '');
            // async=false: скачиваются все параллельно, исполняются строго
            // в порядке вставки (последовательная закачка по одному RTT
            // тормозила первый вход на мобильных — жалоба 21.09).
            s.async = false;
            s.onload = resolve;
            s.onerror = function () {
                // Сбой не засчитывается как вставка: «Повторить» обязан
                // скачать модуль снова, иначе bootApi() отклонится и на нём.
                delete injected[src];
                s.remove();
                reject(new Error('не загрузился ' + src));
            };
            document.head.appendChild(s);
        });
    }
    async function injectAll(list) { await Promise.all(list.map(inject)); }
    // FIX 2026-09-30 (аудит, Фаза 4): подсказки загрузки перенесены из HTML в
    // загрузчик и теперь срабатывают ПОСЛЕ входа, а не при разборе index.html.
    //
    // Раньше пять preload/prefetch висели в разметке, то есть начинали качать
    // ~106 КБ gzip кода приложения ещё на экране входа — человеку, который
    // может вообще не войти, особенно на мобильном интернете. Приоритеты,
    // ради которых хинты и заводились, при этом терялись: подсказка
    // first-wave модулей оказывалась полезнее самой загрузки, но платил за неё
    // посетитель логина.
    //
    // Теперь та же расстановка приоритетов, но по счёту вошедшего: перед
    // injectAll первой волны ставим preload, перед второй — prefetch (низкий
    // приоритет, чтобы не отнимать канал у доски). Смысл не изменился, изменился
    // момент списания. Браузер, не поддерживающий rel=preload, просто не
    // получит подсказку и скачает модуль обычным inject() — как раньше.
    function hintAssets(assets) {
        var version = (window.V2_ASSET_VER ? '?v=' + window.V2_ASSET_VER : '');
        assets.forEach(function (a) {
            try {
                var link = document.createElement('link');
                link.rel = a.rel;
                link.as = 'script';
                link.href = a.path + version;
                document.head.appendChild(link);
            } catch (err) {
                // Подсказка — необязательная вещь: любой сбой не должен
                // помешать загрузке самих модулей.
            }
        });
    }
    // Уступить кадр до того, как браузер нарисует текущее состояние.
    // Один requestAnimationFrame ждёт СЛЕДУЮЩЕГО кадра, то есть уже после
    // paint; в фоне (вкладка не видна) rAF не срабатывает вовсе, поэтому
    // страхуемся таймером — иначе скрытая вкладка ждала бы их вечно.
    function nextFrame() {
        return new Promise(function (resolve) {
            let done = false;
            const finish = function () { if (!done) { done = true; resolve(); } };
            if (typeof requestAnimationFrame === 'function') {
                requestAnimationFrame(function () { setTimeout(finish, 0); });
            }
            setTimeout(finish, 200);
        });
    }

    // Канон статусов сделки (schemas.CARD_STATUSES) → идентификаторы/цвета v2.
    const STATUS_MAP = [
        ['Новый запрос', 'new', 'faint', 'board'],
        ['В работе', 'work', 'accent', 'board'],
        ['Ждет оплаты', 'pay', 'warn', 'board'],
        ['Сборка', 'assembly', 'ok', 'board'],
        ['На списание', 'writeoff', 'danger', 'writeoff']
    ];
    function slug(name) {
        return 'st-' + String(name).toLowerCase().replace(/[^a-zа-я0-9]+/gi, '-').replace(/^-|-$/g, '');
    }
    // Единая конвертация рублей в копейки — через KBApi.cents (B8).
    // Локальный алиас для краткости в buildKbData/buildFinSource.
    var kopecks = (window.KBApi && window.KBApi.cents) || function (v) { return Math.round((Number(v) || 0) * 100); };
    // 'cl-22' → 22: клиентские id в v2 хранятся с префиксом, API ждёт число
    function numericId(id) {
        const n = parseInt(String(id == null ? '' : id).replace(/[^0-9]/g, ''), 10);
        return isNaN(n) ? null : n;
    }
    function isoToRu(value) {
        const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(value || ''));
        return m ? m[3] + '.' + m[2] + '.' + m[1] : '';
    }
    function initials(name) {
        const clean = String(name || '').replace(/[^A-Za-zА-Яа-яЁё ]/g, ' ').trim();
        const words = clean.split(/\s+/).filter(Boolean);
        return (words.length > 1 ? words[0][0] + words[1][0] : clean.slice(0, 2)).toUpperCase() || '··';
    }

    // Обновление коллекций «на месте»: модули v2 держат ссылки на window.KBData,
    // его массивы и window.KB_FIN_SOURCE (board.js: `var cards = KBData.cards`,
    // insights.js: `var D = window.KBData`, fin: `const finSource = ...`), поэтому
    // подмена объекта оставила бы их на устаревших данных до F5.
    // Массивы чистятся и наполняются заново (идентичность сохраняется),
    // вложенные plain-объекты сливаются рекурсивно, остальное присваивается.
    // Date и функции не plain-объекты по Object.prototype.toString — не рекурсим.
    function applyInPlace(target, fresh) {
        if (!target || !fresh) return target;
        const isPlain = function (v) { return Object.prototype.toString.call(v) === '[object Object]'; };
        Object.keys(fresh).forEach(function (key) {
            const next = fresh[key];
            const prev = target[key];
            if (Array.isArray(prev) && Array.isArray(next)) {
                prev.length = 0;
                next.forEach(function (item) { prev.push(item); });
                return;
            }
            if (isPlain(prev) && isPlain(next)) {
                applyInPlace(prev, next);
                // Устаревших ключей (снятый с сервера справочник, удалённая
                // транзакция) в свежей картине быть не должно.
                Object.keys(prev).forEach(function (k) {
                    if (!Object.prototype.hasOwnProperty.call(next, k)) delete prev[k];
                });
                return;
            }
            target[key] = next;
        });
        return target;
    }

    // Состояние двухфазной загрузки карточек (пункт 16). cardCtx —
    // справочники для сборки батчей, его заполняет buildKbData; dataGen —
    // поколение данных (каждый _loadAndApplyData инвалидирует предыдущее);
    // cardsLoadingGen — поколение, для которого фаза 2 идёт прямо сейчас
    // (0 — не идёт; цикл прошлого поколения не блокирует новый).
    let cardCtx = null;
    let dataGen = 0;
    let cardsLoadingGen = 0;
    // Сырые ответы финансовой тройки фазы 1 (/payments/transactions,
    // /payments/documents, /nakladnye): они грузятся целиком и не делятся на
    // страницы, а пересборка KB_FIN_SOURCE после дозагрузки карточек идёт по
    // ним же — хранить отдельным запросом не нужно.
    let phaseResults = { transactions: null, documents: null, nakladnye: null };
    // Сырые ответы текущего поколения (этап 2). Заполняется на критическом
    // наборе, дополняется страницами карточек в фазе 2 и разделами второй
    // волны — пересборка картины всегда идёт отсюда, а не от KBData.
    let lastRaw = null;

    function buildKbData(payload) {
        const cardsRaw = payload.cards, clientsRaw = payload.clients, usersRaw = payload.users,
              suppliersRaw = payload.suppliers, tasksRaw = payload.tasks;

        const statusesRaw = payload.statuses || [];
        // 'Закрыто' — id 'closed': 'done' остаётся только псевдо-этапом полной
        // выписки (Р2 пункта 12), иначе закрытые сделки дублировали бы его.
        const CANON_ID = {
            'Новый запрос': 'new', 'В работе': 'work', 'Ждет оплаты': 'pay',
            'Сборка': 'assembly', 'На списание': 'writeoff', 'Закрыто': 'closed'
        };
        let statuses, stageOf;
        if (statusesRaw.length) {
            statuses = statusesRaw
                .filter(function (row) { return row.is_active !== false; })
                .sort(function (a, b) { return (a.position || 0) - (b.position || 0) || a.id - b.id; })
                .map(function (row) {
                    return {
                        id: CANON_ID[row.name] || slug(row.name),
                        name: row.name,
                        color: row.color || 'faint',
                        position: row.position || 0,
                        // Роль выводится из имени (серверной колонки role нет):
                        // «Закрыто» — не колонка доски, а архив (Р1, пункт 13).
                        role: row.name === 'На списание' ? 'writeoff' : row.name === 'Закрыто' ? 'archive' : 'board',
                        serverId: row.id,
                        // Бекенд принимает в карточках только канонические статусы
                        // (schemas.CARD_STATUSES); новые статусы колонкой будут,
                        // но назначать их сделкам нельзя до унификации модели.
                        canAssign: Boolean(CANON_ID[row.name])
                    };
                });
            stageOf = {};
            statuses.forEach(function (s) { stageOf[s.name] = s.id; });
            // Строку храним и когда статус «Закрыто» активен и уже попал выше:
            // она держит маппинг для ВЫКЛЮЧЕННОГО статуса (is_active=false),
            // иначе архив и очередь «Списано» потеряли бы карточки. Колонкой
            // «Закрыто» при этом не становится — ветка достроения ниже её
            // исключает именем.
            stageOf['Закрыто'] = 'closed';
        } else {
            statuses = STATUS_MAP.map(function (row, i) {
                return { id: row[1], name: row[0], color: row[2], position: i, role: row[3] };
            });
            stageOf = {
                'Новый запрос': 'new', 'В работе': 'work', 'Ждет оплаты': 'pay',
                'Сборка': 'assembly', 'На списание': 'writeoff', 'Закрыто': 'closed'
            };
        }

        const users = usersRaw.map(function (u) {
            // is_active (пункт 15) переносится прямо здесь: доска, фильтры и
            // «Клиент 360» читают этот же справочник и без поля не отличили бы
            // отключённого ответственного — для этого пришлось бы вторым
            // запросом идти в /auth/users.
            return { id: 'us-' + u.id, username: u.username, full_name: u.full_name || u.username, initials: initials(u.full_name || u.username), role: u.role, is_active: u.is_active !== false };
        });
        const unassigned = { id: 'us-none', username: '—', full_name: 'Не назначен', initials: '··', role: 'manager' };

        const clients = clientsRaw.map(function (c) {
            return {
                id: 'cl-' + c.id, name: c.name, unp: c.unp || '',
                contact_person: c.contact_person || '', phone: c.phone || '',
                address: c.address || '',
                // A11: серверные поля баланса (пакет B).
                // Если сервер ещё не отдаёт — undefined.
                cash_balance: c.cash_balance !== undefined ? c.cash_balance : undefined,
                overdue_deals: c.overdue_deals !== undefined ? c.overdue_deals : undefined
            };
        });
        const suppliers = suppliersRaw.map(function (s) {
            return { id: 'sup-' + s.id, name: s.name, unp: s.unp || '', contact_person: s.contact_person || '', phone: s.phone || '', email: s.email || '', address: s.address || '' };
        });

        // Магазины: справочник /dictionaries/stores плюс неявные магазины из
        // карточек. В БД store_locations пока пуст, cards.store_location хранит
        // имя строкой — сводим имя к id справочника, а неизвестные имена
        // становятся магазинами сами (заодно при наполнении справочника
        // связка не сломается).
        const storesRaw = payload.stores || [];
        const stores = storesRaw.filter(function (s) { return s.is_active !== false; })
            .map(function (s) { return { id: 'store-' + s.id, name: s.name, address: s.address || '', phone: s.phone || '' }; });
        const storeIdByName = {};
        stores.forEach(function (s) { storeIdByName[s.name] = s.id; });
        // Неявные магазины из карточек (discovery) перенесены в buildCardBatch:
        // фаза 2 обязана находить их и в батчах, а не только на первой странице.

        const userById = {};
        users.forEach(function (u) { userById['us-' + u.id.replace('us-', '')] = u; });
        const clientById = {};
        clients.forEach(function (c) { clientById[c.id] = c; });

        const docsByCard = {};
        (payload.documents || []).forEach(function (d) {
            if (d.card_id == null) return;
            (docsByCard[d.card_id] = docsByCard[d.card_id] || []).push(d);
        });

        // «К выписке» — ровно как считает прод (writeoff-status): из
        // не-документных транзакций карточки выписанными частями являются
        // только складские списания и записи с номером накладной. Оплаты
        // и неоформленные остатки в выписанное не входят. Карта считается
        // один раз и живёт в контексте: батчи фазы 2 (пункт 16) пересчитывают
        // по ней же деньги дописанных карточек — реестр оплат загружен
        // целиком уже в фазе 1.
        const issuedByCard = buildIssuedByCard(payload.transactions);
        // Контекст сборки карточек: нужен здесь и дозагрузчику фазы 2 — батчи
        // маппятся на тех же справочниках, что и первая страница. Ссылок
        // достаточно: reload пересобирает контекст целиком вместе с KBData.
        cardCtx = {
            clientById: clientById, userById: userById, unassigned: unassigned,
            stageOf: stageOf, statuses: statuses, stores: stores,
            storeIdByName: storeIdByName, docsByCard: docsByCard, issuedByCard: issuedByCard
        };
        const cards = buildCardBatch(cardsRaw, cardCtx);

        const tasks = tasksRaw.map(function (t) {
            return {
                id: 'task-' + t.id,
                title: t.title,
                clientId: t.client_id ? 'cl-' + t.client_id : null,
                assignee: t.assignee_id ? 'us-' + t.assignee_id : null,
                due: isoToRu(t.due_date),
                done: t.status === 'done',
                closed: t.completed_at ? 'закрыто ' + isoToRu(t.completed_at) : undefined
            };
        });

        // Группы списания — с сервера (GET /writeoffs/groups/). Раньше здесь
        // всегда лежал пустой массив: групповая ТН существовала только до
        // перезагрузки, а вкладка «Накладные» у карточки из группы ничего не
        // находила, и отмена группы была недостижима.
        const docByGroup = {};
        (payload.documents || []).forEach(function (d) {
            if (d.writeoff_group_id == null || d.card_id != null) return;
            if (!docByGroup[d.writeoff_group_id]) docByGroup[d.writeoff_group_id] = d;
        });
        // Суммы выписки по карточкам группы (поле parts в ответе группы:
        // POST /writeoffs/groups/{id}/issue-invoice и GET /writeoffs/groups/).
        // КОНТРАКТ: parts[].amount — РУБЛИ (float, два знака), по одной
        // записи на карточку; покрытие во фронте хранится в КОПЕЙКАХ — так
        // же, как остаток карточки и сумма группы. Если сервер parts не
        // прислал (поле отсутствует или список пуст) — покрытие неизвестно
        // (null), в дровере показывается «—», как раньше.
        const groupPartsByCard = function (g) {
            const out = {};
            const parts = Array.isArray(g.parts) ? g.parts : [];
            if (!parts.length) return out;
            parts.forEach(function (p) {
                if (p.card_id == null) return;
                out[String(p.card_id)] = Math.round((Number(p.amount) || 0) * 100);
            });
            return out;
        };
        const groups = (payload.groups || []).map(function (g) {
            const groupClient = g.client_id ? clientById['cl-' + g.client_id] : null;
            const groupDoc = docByGroup[g.id] || null;
            const coverByCard = groupPartsByCard(g);
            return {
                id: 'gr-' + g.id,
                serverId: g.id,
                serverTxId: groupDoc ? groupDoc.id : null,
                name: g.name || ('Группа ' + g.id),
                client: groupClient ? groupClient.name : '',
                // Имя клиента не уникально (в прод-базе есть однофамильцы), а
                // сервер при прикреплении сверяет client_id
                // (writeoff_groups_router.py:117) — доске нужен тот же ключ,
                // иначе в списке кандидатов оказывается чужая группа.
                clientId: g.client_id ? 'cl-' + g.client_id : null,
                store: g.store_location || '',
                // Серия отдельно не хранится: номер накладной записан целиком.
                series: '',
                number: String((groupDoc && groupDoc.invoice_number) || g.invoice_number || ''),
                date: isoToRu(g.invoice_date || (groupDoc && groupDoc.invoice_date) || ''),
                amount: kopecks(g.total_amount),
                writtenOff: Boolean(g.written_off),
                // «ТН у нас» / «Счёт у нас» группы — флаги её записи-документа
                // (is_invoice_doc / is_bill_doc), как у одиночных сделок в
                // buildFinSource (docTxId/tnHere/billHere там). Без docTxId
                // переключатель оригиналов в «Документах» не знал, какую
                // запись править, и галочка группы не сохранялась.
                docTxId: groupDoc ? groupDoc.id : null,
                tnHere: Boolean(groupDoc && groupDoc.is_invoice_doc),
                billHere: Boolean(groupDoc && groupDoc.is_bill_doc),
                // Покрытие по карточкам: суммы выписки по каждой карточке
                // (parts, рубли → копейки). Если сервер их не прислал (поле
                // отсутствует или список пуст) — покрытие неизвестно (null),
                // в дровере показывается «—». Отмена группы идёт через сервер,
                // а не локальным пересчётом остатков.
                covers: (g.cards || []).map(function (c) {
                    const kop = coverByCard[String(c.id)];
                    return { cardId: String(c.id), amount: kop === undefined ? null : kop };
                })
            };
        });

        const next = {
            // Единый источник «сегодня» — UTC-дата (не зависит от пояса клиента).
            today: (function () {
                const iso = window.KBApi && window.KBApi.todayUTC ? window.KBApi.todayUTC() : '';
                const p = String(iso).split('-');
                return p.length === 3 ? new Date(Date.UTC(+p[0], +p[1] - 1, +p[2])) : new Date();
            })(),
            statuses: statuses,
            stores: stores,
            users: users.concat([unassigned]),
            clients: clients,
            suppliers: suppliers,
            tasks: tasks,
            cards: cards,
            groups: groups,
            nextGroupId: 1
        };
        // При перезагрузке без F5 объект не подменяем: модули держат ссылку
        // на window.KBData и на его массивы (см. applyInPlace). Методы ниже
        // не входят в next и пересоздаются каждым вызовом — их не затираем.
        if (window.KBData) applyInPlace(window.KBData, next);
        else window.KBData = next;
        window.KBData.statusColor = function (status) {
            const value = String(status.color || '').replace(/^#/, '');
            return /^[0-9a-f]{6}$/i.test(value) ? '#' + value : 'var(--' + (value || 'faint') + ')';
        };
        window.KBData.boardStatuses = function () {
            return window.KBData.statuses.filter(function (s) { return s.role === 'board'; })
                .slice().sort(function (a, b) { return a.position - b.position; });
        };
        window.KBData.writeoffStatus = function () {
            return window.KBData.statuses.filter(function (s) { return s.role === 'writeoff'; })
                .slice().sort(function (a, b) { return a.position - b.position; })[0] || null;
        };
        window.KBData.storeName = function (id) {
            const s = stores.filter(function (x) { return x.id === id; })[0];
            return s ? s.name : String(id || '');
        };
        window.KBData.clientById = function (id) {
            return window.KBData.clients.filter(function (c) { return c.id === id; })[0] || null;
        };
    }

    // «К выписке» по карточкам из реестра оплат. Вынесено из buildKbData,
    // чтобы батчи фазы 2 (пункт 16) считали деньги тем же кодом. Считается
    // ровно как прод (writeoff-status): из не-документных транзакций
    // карточки выписанными частями являются только складские списания и
    // записи с номером накладной; оплаты и неоформленные остатки — нет.
    function buildIssuedByCard(transactions) {
        const issuedByCard = {};
        (transactions || []).forEach(function (t) {
            if (t.is_document || t.card_id == null) return;
            // Фидбек 18.09 («Рацио Домус»): сгруппированная строка реестра
            // агрегирует номер первой накладной и несёт ВСЮ сумму сделки —
            // брать её amount нельзя, выписано считалось полной суммой
            // (57 046,38 вместо 38 824,52). Честная сумма — invoiced_amount
            // из бэкенда; старый разбор частей оставлен как запасной путь.
            if (t.invoiced_amount !== undefined && t.invoiced_amount !== null) {
                issuedByCard[t.card_id] = kopecks(t.invoiced_amount);
                return;
            }
            if (!t.is_warehouse_writeoff && !(t.invoice_number || '').trim()) return;
            issuedByCard[t.card_id] = (issuedByCard[t.card_id] || 0) + kopecks(t.amount);
        });
        return issuedByCard;
    }

    // Сборка батча сырых карточек в формы v2 — вынесено из buildKbData
    // (пункт 16): фаза 2 собирает дописываемые страницы тем же кодом и на
    // тех же справочниках, что и первую страницу, иначе дописанные карточки
    // отличались бы магазином, клиентом, остатками и «к выписке». Контекст
    // собирает buildKbData; discovery батча (неявные магазины и неизвестные
    // статусы) дописывает в его массивы — на копии прода справочник stores
    // пуст, магазины известны только из карточек.
    function buildCardBatch(cardsRaw, ctx) {
        // Неявные магазины батча (как для первой страницы в buildKbData).
        cardsRaw.forEach(function (c) {
            const name = String(c.store_location || '').trim();
            if (name && !ctx.storeIdByName[name]) {
                ctx.storeIdByName[name] = name;
                ctx.stores.push({ id: name, name: name });
            }
        });
        // Неизвестные статусы батча (если появятся) — дополнительные колонки.
        cardsRaw.forEach(function (c) {
            const status = String(c.status || '');
            if (status && !ctx.stageOf[status] && status !== 'Закрыто') {
                const id = slug(status);
                ctx.stageOf[status] = id;
                ctx.statuses.push({ id: id, name: status, color: 'faint', position: 100 + ctx.statuses.length, role: 'board' });
            }
        });
        const cards = cardsRaw.map(function (c) {
            const clientObj = c.client ? ctx.clientById['cl-' + c.client.id] : null;
            const manager = (c.owner_id && ctx.userById['us-' + c.owner_id]) || ctx.unassigned;
            const stName = String(c.status || '');
            return {
                id: String(c.id),
                title: c.title || 'Сделка',
                clientId: clientObj ? clientObj.id : null,
                // Клиента нет — значит нет. Раньше сюда подставлялось название
                // сделки, и сохранение карточки привязывало/создавало клиента
                // с именем сделки (на проде 994 карточки без клиента).
                client: clientObj ? clientObj.name : '',
                // Магазин — только фактический. Подстановка stores[0] при пустом
                // или неизвестном значении показывала чужой магазин, а сохранение
                // записывала его как настоящий (на проде справочник store_locations
                // пуст, при этом 674 карточки идут без магазина).
                store: ctx.storeIdByName[String(c.store_location || '').trim()] || '',
                // Сырое значение магазина — для фильтра «Тип оплаты» (пункт 13):
                // «Безнал (БН)» в прежнем фронте — псевдо-магазин,
                // отдельного поля оплаты у карточки нет; store выше — id
                // справочника и для «БН» даёт '' (справочник такого магазина
                // не содержит).
                storeRaw: String(c.store_location || '').trim(),
                manager: manager,
                amount: kopecks(c.total_amount),
                paidAmount: kopecks(c.paid_amount),
                issued: 0, // пересчитывается ниже по issuedByCard
                // Р6: неизвестный не-пустой статус ведёт карточку в СВОЮ
                // достроенную колонку (тот же slug, что строит ветка выше),
                // пустой — в «Новый запрос». Прежний фолбэк на 'new' молча
                // переезжал карточки отключённого/переименованного статуса
                // в первую колонку.
                stage: (stName && (ctx.stageOf[stName] || slug(stName))) || 'new',
                priority: Number(c.priority) || 0,
                deadline: isoToRu(c.due_date),
                // Возраст сделки нужен вкладке «Контроль» (фин-скрипт): без
                // created_at «Дней» считался по сроку и пустел на карточках
                // без due_date — на копии прод-БД их 1023 из 1064.
                createdAt: isoToRu(c.created_at),
                note: c.description || '',
                // Почта отправителя (пункт 5): её показывает и правит дровер,
                // по ней же блок «Письма отправителя» подбирает переписку.
                // null → '' осознанно: «адрес известен и он пуст» — так доска
                // не шлёт заведомо пустой запрос писем (loadRelatedEmails).
                sender_email: c.sender_email || '',
                paymentTerms: c.payment_terms || '',
                paymentDueDate: String(c.payment_due_date || '').slice(0, 10),
                payment_status: c.payment_status || '',
                paymentDetails: null,
                groupId: c.writeoff_group_id ? 'gr-' + c.writeoff_group_id : null,
                // A12: серверные поля остатка и статуса списания (пакет B).
                // Если сервер ещё не отдаёт — undefined (доска покажет «—»).
                // Никакого fallback на клиентский расчёт.
                remaining: c.remaining !== undefined ? c.remaining : undefined,
                remaining_kop: c.remaining_kop !== undefined ? c.remaining_kop : undefined,
                writeoff_status: c.writeoff_status !== undefined ? c.writeoff_status : undefined,
                issued_total: c.issued_total !== undefined ? c.issued_total : undefined,
                checklist: (c.checklists || []).map(function (item) {
                    return {
                        id: 'ck-' + item.id,
                        label: (item.supplier && item.supplier.name) || item.company_name || 'Позиция',
                        supplier_id: item.supplier_id ? 'sup-' + item.supplier_id : null,
                        note: item.note || '',
                        invFile: item.invoice_file_name || null,
                        // Флаги закупки и сумма пункта — с сервера (миграция 0009,
                        // ChecklistResponse.ordered/received/amount). Здесь был
                        // хардкод false и отсутствие amount: галочки «Заказано» /
                        // «Получено» и сумма слетали после перезагрузки страницы.
                        amount: item.amount === null || item.amount === undefined ? '' : Number(item.amount),
                        ordered: Boolean(item.ordered),
                        received: Boolean(item.received)
                    };
                }),
                attachments: (c.attachments || []).map(function (a) {
                    return { id: a.id, name: a.file_name, path: a.file_path };
                }),
                docs: (ctx.docsByCard[c.id] || []).map(function (d) {
                    // invoice_number в БД хранится целиком («ТН 0002351», «ТН ТТН4881042»,
                    // встречаются ТТН) — показываем как записано, без склейки серии.
                    return { txId: d.id, series: '', number: String(d.invoice_number || ''), date: isoToRu(d.invoice_date || d.date), amount: kopecks(d.amount), originalsReturned: Boolean(d.is_invoice_doc) };
                })
            };
        });
        // Деньги батча: «к выписке» с кэпом суммой сделки (фолбэк — документы)
        // и снимок условий оплаты. Тот же пересчёт, что и для первой страницы:
        // без него очередь «На списание» у дописанных карточек показывала «—».
        cards.forEach(function (c) {
            const issued = ctx.issuedByCard[Number(c.id)];
            c.issued = issued !== undefined ? Math.min(issued, c.amount)
                : c.docs.reduce(function (a, d) { return a + d.amount; }, 0);
            // Условия оплаты, сохранённые в CRM (payment_terms), восстанавливаются
            // как снимок: датой оплаты из payment_due_date, предоплата — пустая.
            if (c.paymentTerms) {
                c.paymentDetails = {
                    terms: c.paymentTerms,
                    mode: c.paymentDueDate ? 'date' : '',
                    due: c.paymentDueDate || '',
                    start: '',
                    days: null,
                    prepay: null
                };
            }
        });
        return cards;
    }

    // Порядок = порядок исполнения (s.async = false в inject), а не загрузки.
    // Модули разбиты на две волны: сначала то, без чего не рисуется первый
    // экран, затем то, что нужно только после клика по рельсу.
    //
    // Доска идёт третьей в первой волне, а не последней: она — самый крупный
    // модуль (75 КБ gzip) и именно она рисует LCP-элемент, поэтому не должна
    // стоять в очереди за fin (24 КБ) и management (39 КБ).
    // Первой её поставить нельзя: board.js на верхнем уровне пишет
    // window.KBPayment.escape (shell-v2-board.js:1629) и зовёт
    // window.KBSelect.enhance() (:719) без проверки на null — без select.js и
    // payment.js он упал бы, не успев определить window.KBBoard, и на доске
    // не было бы ничего. Поэтому два маленьких поставщика идут перед ней.
    // fin.js после board.js — штатный сценарий, а не новый риск: он буферизует
    // kb:documents/kb:groups именно «до первого открытия финансов».
    const APP_SCRIPTS = [
        'js/shell-v2-select.js', 'js/shell-v2-payment.js', 'js/shell-v2-board.js',
        'js/shell-v2-fin.js', 'js/shell-v2-navigation.js', 'js/shell-v2-search.js'
    ];
    // Первая волна — preload (тот же приоритет, что у обычного <script>).
    // Вторая — prefetch: management и insights рисуют только ленивые секции,
    // и поднимать их до приоритета первой волны значит отнять канал у доски
    // именно тогда, когда он ей нужен.
    const APP_SCRIPTS_HINTS = [
        { rel: 'preload', path: 'js/shell-v2-select.js' },
        { rel: 'preload', path: 'js/shell-v2-payment.js' },
        { rel: 'preload', path: 'js/shell-v2-board.js' },
        { rel: 'preload', path: 'js/shell-v2-fin.js' },
        { rel: 'preload', path: 'js/shell-v2-navigation.js' },
        { rel: 'preload', path: 'js/shell-v2-search.js' },
        { rel: 'prefetch', path: 'js/shell-v2-management.js' },
        { rel: 'prefetch', path: 'js/shell-v2-insights.js' }
    ];
    // Вторая волна. injectAll — это Promise.all, поэтому await в bootApi()
    // ждал ВСЕ модули, а management.js (39 КБ gzip) и insights.js (21 КБ)
    // рисуют только свои ленивые секции: справочники админки и «Пульт дня»,
    // которые до первого клика по рельсу и не видны. Раньше доска первой
    // отрисовки ждала их загрузки и разбора, и на мобильном троттлинге это
    // была самая длинная часть до LCP.
    //
    // Порядок внутри волны тот же, что был в общем списке: management до
    // insights. Взаимной зависимости между ними нет — оба рисуют свой раздел
    // на верхнем уровне, не по событию, и наружу ничего не выставляют, кроме
    // KBInsightsBalance, который читает только сам insights.
    //
    // Граница волн выбрана по одному признаку: модуль второй волны не нужен
    // для отрисовки доски. fin.js остался в первой — реестр оплат нужен
    // колонке «К выписке» с первого кадра (решение владельца), а navigation
    // держит переключение видов, к которому обращается тулбар.
    const APP_SCRIPTS_LAZY = [
        'js/shell-v2-management.js', 'js/shell-v2-insights.js'
    ];
    const DEMO_SCRIPTS = ['js/shell-v2-data.js'].concat(APP_SCRIPTS, APP_SCRIPTS_LAZY);

    // Пункт 16, фаза 2: дозагрузка остальных страниц карточек. Кик двойной —
    // автозапуск после первой отрисовки и скролл доски (медленная сеть);
    // кики идемпотентны. Порядок карточек сохраняется сам: страницы сервера
    // последовательны (position, id desc) и дописываются в конец KBData.cards.
    async function loadRemainingCards() {
        const kb = window.KBData;
        // Плоский ответ фазы 1 (старый сервер) и маленькая БД дают
        // cardsComplete=true — ни одного запроса и ни одного kb:reloaded.
        if (!kb || !window.V2Api || kb.cardsComplete) return;
        const gen = kb.dataGen;
        if (!gen || cardsLoadingGen === gen) return;
        const total = Number(kb.cardsTotal) || 0;
        let loaded = Number(kb.cardsLoaded) || 0;
        if (!(loaded < total) || !cardCtx) return;
        // applyInPlace при reload пересобрал массивы KBData: discovery батчей
        // (неявные магазины, неизвестные статусы) обязан идти в живые массивы,
        // а не в локальные списки последней сборки.
        cardCtx.stores = kb.stores;
        cardCtx.statuses = kb.statuses;
        cardsLoadingGen = gen;
        const appendedCards = [];
        try {
            while (loaded < total) {
                const batchRaw = await window.V2Api.api('/kanban/cards?limit=80&offset=' + loaded);
                // Пагинация исчезла посреди цикла (откат сервера) — дописывать
                // нельзя: плоский ответ игнорирует offset, получились бы дубли.
                if (!batchRaw || Array.isArray(batchRaw) || !Array.isArray(batchRaw.items)) {
                    console.warn('Дозагрузка карточек: ответ без страниц, цикл остановлен');
                    break;
                }
                // Reload пересобрал KBData — батч прошлого поколения не дописывается:
                // свежий _loadAndApplyData сам запустит свой цикл.
                if (kb.dataGen !== gen) return;
                const items = batchRaw.items;
                // Пустая страница при тотале-остатке (рассинхрон после удалений)
                // иначе зациклила бы дозагрузку: loaded не растёт.
                if (!items.length) {
                    console.warn('Дозагрузка карточек: пустая страница, цикл остановлен');
                    break;
                }
                const batch = buildCardBatch(items, cardCtx);
                // Сырые страницы копим рядом с собранными карточками: когда
                // придёт вторая волна, applyRaw пересоберёт картину из
                // lastRaw, и без накопленного здесь доска откатилась бы к
                // одной первой странице (applyInPlace перезаписывает массив).
                if (lastRaw) lastRaw.cards = lastRaw.cards.concat(items);
                kb.cards.push.apply(kb.cards, batch);
                appendedCards.push.apply(appendedCards, batch);
                loaded += items.length;
                kb.cardsLoaded = loaded;
                kb.cardsComplete = loaded >= total;
            }
        } catch (err) {
            // Сбой фазы 2 не роняет интерфейс: остаёмся на загруженном, повтор —
            // следующим киком скролла или reload. Ошибку не глотаем (warn).
            console.warn('Дозагрузка карточек не удалась:', err);
        } finally {
            // Сбрасываем только свой флаг: цикл нового поколения не трогаем.
            if (cardsLoadingGen === gen) cardsLoadingGen = 0;
        }
        if (!appendedCards.length || kb.dataGen !== gen) return;
        try {
            // Фин-реестр собран в фазе 1 на первых 80 карточках — строки сделок
            // за её пределами держат фолбэк-лейбл по транзакции. Пересобираем
            // источник на месте по полным карточкам (transactions/documents/
            // nakladnye загружены целиком в фазе 1 и на страницы не делятся).
            // Дописки после смены поколения не бывает (return в try), значит
            // phaseResults здесь своего поколения.
            const fin = buildFinSource(window.KBData.cards, phaseResults.transactions, phaseResults.documents, phaseResults.nakladnye);
            if (window.KB_FIN_SOURCE) applyInPlace(window.KB_FIN_SOURCE, fin);
            document.dispatchEvent(new CustomEvent('kb:cards-appended', { detail: {
                cards: kb.cards,
                appended: appendedCards,
                count: appendedCards.length,
                loaded: kb.cardsLoaded,
                total: kb.cardsTotal,
                complete: kb.cardsComplete,
                dataGen: gen
            }}));
        } catch (err) {
            console.warn('Не удалось завершить дозагрузку карточек:', err);
        }
    }

    async function bootDemo() {
        setText('Демо-данные');
        await injectAll(DEMO_SCRIPTS);
    }
    async function bootApi() {
        setText('Подключение к CRM…');
        if (!window.V2Api.token()) { const e = new Error('unauthorized'); e.unauthorized = true; throw e; }
        const meUser = await window.V2Api.me();
        // B6: сохраняем verified-роль и id из /auth/me, а не из ответа логина.
        // Роль всегда подтверждена сервером при каждом старте; id нужен
        // интерфейсу, чтобы отличать «это я» без повторного /auth/me
        // (V2Api.userId(), пункт 15).
        if (meUser) window.V2Api.save(window.V2Api.token(), meUser.role, meUser.id);
        await _loadAndApplyData();
        enableMutations();
        renderUser(meUser);
        setText('CRM');
        hintAssets(APP_SCRIPTS_HINTS);
        await injectAll(APP_SCRIPTS);
        // Этап 3.2. Вторая волна — строго после того, как браузер показал
        // доску. await на промиссе сам по себе кадра не даёт: парсер отдаёт
        // управление движку только между задачами, а микрозадача resolve
        // выполняется раньше следующего paint. Поэтому уступаем кадр явно —
        // без этого ленивые модули всё равно успевали бы загрузиться
        // до первой отрисовки, то есть выигрыш был бы на бумаге.
        await nextFrame();
        // Дальше не ждём: management и insights не нужны первому экрану.
        // Ошибка не теряется — её видно в консоли, и повторная попытка
        // перезагрузит модуль заново, потому что inject() на отказе чистит
        // свой реестр.
        injectAll(APP_SCRIPTS_LAZY).catch(function (err) {
            console.error('Ленивые модули не загрузились:', err);
        });
        announceRole();
        connectEvents();
    }

    // ── Живые обновления (SSE, routers/events_router.py) ────────────────
    // Жалоба 04.11: «изменения появляются только после обновления страницы
    // у других пользователей». Сервер держит открытый поток /events и шлёт
    // событие change, когда в tenant-БД кто угодно что-то записал. Клиенту
    // остаётся перечитать данные: вся механика обновления без F5 уже есть
    // (KBData.reload → kb:reloaded), причём она не ломает открытый дровер.
    var eventsSource = null;
    var eventsDebounce = null;
    function connectEvents() {
        if (eventsSource || typeof EventSource === 'undefined') return;
        try { eventsSource = new EventSource('/events'); } catch (e) { return; }
        // Шквал правок схлопываем в одну перезагрузку: первое событие
        // планирует перечит через 1.5с, события в ожидании ничего не делают.
        eventsSource.addEventListener('change', function () { scheduleReload(1500); });
        // onerror без действий: EventSource сам пере-подключается.
    }
    function scheduleReload(delay) {
        if (eventsDebounce) return;
        eventsDebounce = setTimeout(function () {
            eventsDebounce = null;
            // Пока открыт диалог карточки, перечитывать нельзя: kb:reloaded
            // перерисовывает дровер и затирает несохранённый ввод. Отложенный
            // цикл догонит сразу после закрытия диалога.
            if (document.getElementById('kb-dialog').open) { scheduleReload(2000); return; }
            if (window.KBData && window.KBData.reload) window.KBData.reload();
        }, delay);
    }

    // Загрузка и применение всех коллекций (вынесено для переиспользования
    // в KBApi.all()). Возвращает { KBData, KB_FIN_SOURCE } или бросает
    // ошибку (B2: ошибка пробрасывается, не кешируется пустотой).
    async function _loadAndApplyData() {
        // Поколение данных (пункт 16): каждый прогон инвалидирует идущую
        // дозагрузку карточек прошлого поколения — её батчи не дописываются
        // в пересобранный applyInPlace массив.
        dataGen++;
        // Загружаем всё разом, но через allSettled: при сбое нужно назвать,
        // какой именно раздел не ответил. Данные при этом НЕ применяем частично —
        // неполная картина молча выглядит как настоящая (так работала старая
        // ветка с переходом на демо). Ошибка пробрасывается наверх, в showFatal.
        const sources = [
            // Пункт 16, фаза 1: только первая страница карточек (~88 КБ вместо
            // 496 КБ на копии прода); остальное добирает фаза 2 после отрисовки.
            ['сделки', function () { return window.V2Api.api('/kanban/cards?limit=80&offset=0'); }],
            ['клиенты', function () { return window.V2Api.api('/clients'); }],
            ['пользователи', function () { return window.V2Api.users(); }],
            ['поставщики', function () { return window.V2Api.api('/suppliers'); }],
            // Реестр оплат остался в критическом наборе (решение владельца):
            // «К выписке» на карточке считается по invoiced_amount отсюда, и эти
            // суммы должны быть верны с первой отрисовки. Документы для этой
            // цифры не нужны — сервер проставляет invoiced_amount всегда
            // (payments_router.py:391); из документов берётся только номер ТН.
            ['реестр оплат', function () { return window.V2Api.api('/payments/transactions'); }],
            ['магазины', function () { return window.V2Api.api('/dictionaries/stores'); }],
            ['статусы', function () { return window.V2Api.api('/dictionaries/statuses'); }],
            ['группы списания', function () { return window.V2Api.api('/writeoffs/groups/'); }]
        ];
        const settled = await Promise.allSettled(sources.map(function (s) { return s[1](); }));
        const unauthorized = settled.filter(function (s) {
            return s.status === 'rejected' && s.reason && s.reason.unauthorized;
        })[0];
        if (unauthorized) throw unauthorized.reason;
        const failed = [];
        settled.forEach(function (s, i) {
            if (s.status === 'rejected') {
                const code = s.reason && s.reason.status ? ' (код ' + s.reason.status + ')' : '';
                failed.push(sources[i][0] + code);
            }
        });
        if (failed.length) {
            const err = new Error('не загрузили разделы: ' + failed.join(', '));
            err.failed = failed;
            throw err;
        }
        const results = settled.map(function (s) { return s.value; });
        // Пункт 16: нормализация ответа сделок. Сервер с пагинацией отдаёт
        // {items,total,limit,offset}; старый — плоский массив (карточки
        // полные: cardsComplete=true, дозагрузчик молчит).
        let cardsRaw = results[0], cardsTotal;
        if (cardsRaw && !Array.isArray(cardsRaw) && Array.isArray(cardsRaw.items)) {
            cardsTotal = Number(cardsRaw.total);
            if (!isFinite(cardsTotal)) cardsTotal = cardsRaw.items.length;
            cardsRaw = cardsRaw.items;
        } else {
            cardsTotal = cardsRaw.length;
        }
        // Сырые ответы текущего поколения. Нужны второй волне: когда приедут
        // документы, картина пересобирается целиком (applyRaw), и брать её
        // надо из накопленного lastRaw.cards — к тому моменту карточек уже не
        // 80, а все, и пересборка по одной первой странице схлопнула бы
        // applyInPlace-массив обратно, откатив дозагрузку фазы 2.
        lastRaw = {
            cards: cardsRaw, cardsTotal: cardsTotal,
            clients: results[1], users: results[2], suppliers: results[3],
            transactions: results[4], stores: results[5], statuses: results[6],
            groups: results[7],
            // Вторая волна ещё не приехала. Разделы — пустые массивы, а не
            // undefined: buildKbData сразу зовёт tasksRaw.map без проверки.
            tasks: [], documents: [], nakladnye: []
        };
        applyRaw();
        // Фидбек 18.09: журнал сделки в v2 — из CRM (GET /activity?card_id),
        // включая «Импорт почты» с текстом письма. В демо-режиме загрузчика
        // нет — вкладка остаётся на локальных событиях.
        window.KBData.loadCardActivity = async function (cardId) {
            return await window.V2Api.api('/activity?card_id=' + encodeURIComponent(cardId) + '&limit=100');
        };
        // Перезагрузка данных без F5: KBApi.all() заново читает разделы и
        // обновляет коллекции на месте, подписчики (доска) перерисовываются
        // по событию kb:reloaded. Ошибка пробрасывается вызывающему коду.
        window.KBData.reload = async function () {
            if (!window.KBApi || !window.KBApi.all) return null;
            const data = await window.KBApi.all();
            // null — загрузчик не зарегистрирован (демо): данных нет, события нет.
            if (!data) return null;
            document.dispatchEvent(new CustomEvent('kb:reloaded'));
            return data;
        };
        // B9: регистрируем загрузчик для KBApi.all() (коалесинг перезагрузок).
        if (window.KBApi && window.KBApi._setFetcher) {
            window.KBApi._setFetcher(_loadAndApplyData);
        }
        // Пункт 16: кик дозагрузки для скролла доски. В демо и на предпросмотре
        // мокапа загрузчика нет — board.js зовёт его, только если он есть.
        window.KBData.ensureCardsLoaded = loadRemainingCards;
        // Фаза 2: дозагрузка остальных страниц после первой отрисовки.
        // KBData.reload выше не трогаем — он идёт через _loadAndApplyData,
        // фаза 2 перезапускается сама и поколением же гасит прошлый цикл.
        setTimeout(loadRemainingCards, 0);
        // Вторая волна данных (этап 2): документы, входящие накладные и задачи.
        // Запускается НЕ из await — доска к этому моменту уже нарисована, и
        // ждать эти три раздела ради них нельзя: /payments/documents весит
        // 137 КБ и на мобиле держал первый экран.
        loadSecondary();
        return window.KBData;
    }

    // Сборка картины из lastRaw. Отдельная функция, потому что вызывается
    // дважды: на критическом наборе и повторно, когда приехала вторая волна.
    // Оба раза идёт ОДИН И ТОТ ЖЕ buildKbData — поэтому документы не могут
    // «разъехаться» между первичной и догруженной картиной: карточки, группы
    // и реестры считаются одним кодом в обоих случаях.
    function applyRaw() {
        const raw = lastRaw;
        phaseResults = { transactions: raw.transactions, documents: raw.documents, nakladnye: raw.nakladnye };
        buildKbData({
            cards: raw.cards, clients: raw.clients, users: raw.users, suppliers: raw.suppliers,
            tasks: raw.tasks, stores: raw.stores, statuses: raw.statuses,
            documents: raw.documents, nakladnye: raw.nakladnye,
            transactions: raw.transactions, groups: raw.groups
        });
        // Счётчики пагинации для фазы 2 (пункт 16) и поколение данных:
        // дозагрузчик сверяет поколение перед каждой допиской страницы.
        window.KBData.cardsTotal = raw.cardsTotal;
        window.KBData.cardsLoaded = raw.cards.length;
        window.KBData.cardsComplete = raw.cards.length >= raw.cardsTotal;
        window.KBData.dataGen = dataGen;
        // Фин-модуль захватывает и объект, и его массивы (`const finSource =
        // window.KB_FIN_SOURCE`, `const outgoing = finSource.outgoing`) —
        // поэтому реестры тоже обновляются на месте, а не подменой.
        const finSource = buildFinSource(window.KBData.cards, raw.transactions, raw.documents, raw.nakladnye);
        if (window.KB_FIN_SOURCE) applyInPlace(window.KB_FIN_SOURCE, finSource);
        else window.KB_FIN_SOURCE = finSource;
    }

    // Вторая волна: разделы, без которых доска уже жива, но часть экранов
    // ещё пуста (номера ТН в карточках и реестре, входящие накладные, задачи).
    // Ключевое отличие от критического набора — отказ здесь НЕ блокирует
    // интерфейс, но и НЕ молчит: плашка с причиной и кнопкой «Повторить» плюс
    // console.warn. Молчаливая неполная картина опаснее явной ошибки: пустые
    // «Накладные» читаются как «накладных нет».
    // [ключ в lastRaw, название раздела, чем это видно снаружи, загрузчик]
    // Четвёртое поле — не украшение: плашка обязана называть последствие
    // СВОЕГО отказа. Общий текст «номера накладных, накладные и задачи пустые»
    // соврал бы, если упал только /tasks.
    const SECONDARY_SOURCES = [
        ['documents', 'документы', 'номера накладных в карточках и реестре',
            function () { return window.V2Api.api('/payments/documents'); }],
        ['nakladnye', 'входящие накладные', 'входящие накладные',
            function () { return window.V2Api.api('/nakladnye'); }],
        ['tasks', 'задачи', 'задачи',
            function () { return window.V2Api.api('/tasks'); }]
    ];
    let secondaryFailed = [];

    async function loadSecondary() {
        const gen = dataGen;
        secondaryFailed = [];
        const settled = await Promise.allSettled(SECONDARY_SOURCES.map(function (s) { return s[3](); }));
        // Пока грузили, случился reload — результат прошлого поколения
        // применять нельзя, его уже заменил свежий (см. dataGen).
        if (gen !== dataGen || !lastRaw) return;
        const failed = [];
        settled.forEach(function (s, i) {
            if (s.status === 'rejected') {
                const code = s.reason && s.reason.status ? ' (код ' + s.reason.status + ')' : '';
                failed.push({ label: SECONDARY_SOURCES[i][1] + code, effect: SECONDARY_SOURCES[i][2] });
            } else {
                lastRaw[SECONDARY_SOURCES[i][0]] = s.value || [];
            }
        });
        // Успешные разделы применяем ЛИБО ТОЖЕ, что и неуспешные оставляем
        // пустыми. Ранний return здесь означал бы, что отказ одного раздела
        // выбрасывает и те, что приехали: плашка писала бы «пусто только
        // задачи», а на деле пустыми остались бы и документы, и накладные.
        if (failed.length) {
            secondaryFailed = failed;
            console.warn('Вторая волна данных не загрузилась: ' + failed.map(function (f) { return f.label; }).join(', '));
        } else {
            secondaryFailed = [];
        }
        applyRaw();
        renderSecondaryNotice();
        // Подписчики (доска, финансы, инсайты) уже слушают kb:reloaded и
        // перерисовываются сами. Порядок обязателен: fin.js ждёт микрозадачу,
        // чтобы источник успел обновиться, — событие после applyInPlace.
        document.dispatchEvent(new CustomEvent('kb:reloaded'));
    }

    // Плашка второй волны. Фиксированная снизу и вне потока документа
    // нарочно: вставка в поток сдвинула бы содержимое и добавила CLS ровно в
    // том сценарии, когда пользователю и так не повезло. Убирается сама, как
    // только разделы догрузятся.
    function renderSecondaryNotice() {
        let el = document.getElementById('v2-secondary-notice');
        if (!secondaryFailed.length) { if (el) el.remove(); return; }
        if (!el) {
            el = document.createElement('div');
            el.id = 'v2-secondary-notice';
            el.className = 'v2-notice';
            el.setAttribute('role', 'alert');
            document.body.appendChild(el);
        }
        el.innerHTML = '<span>Не загрузились: ' +
            esc(secondaryFailed.map(function (f) { return f.label; }).join(', ')) +
            '. Доска работает, но пока пусто: ' +
            esc(secondaryFailed.map(function (f) { return f.effect; }).join('; ')) + '.</span>' +
            '<button type="button" class="btn btn-sm" id="v2-secondary-retry">Повторить</button>';
        document.getElementById('v2-secondary-retry').addEventListener('click', function () {
            el.querySelector('span').textContent = 'Повторяем загрузку…';
            loadSecondary();
        });
    }

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    // ── Тост: один владелец на весь интерфейс ──────────────────────────
    // #kb-toast — один элемент на страницу, а писали в него четыре модуля
    // (board.notify, management.MGMT_TOAST, insights.toast и этот файл), и
    // таймеры были независимы: два из них вообще не гасили предыдущий. Сценарий
    // «тост от доски, через секунду тост от инсайтов» гасил второй на 4-й
    // секунде вместо его собственных 6. Ещё хуже — показ тоста в разделах,
    // где его не ждут, оставлял предыдущий текст висеть на чужом таймере.
    // Теперь таймер один и всегда перезапускается, а hide() обязателен.
    let toastTimer = 0;
    function hideToast() {
        clearTimeout(toastTimer);
        toastTimer = 0;
        const el = document.getElementById('kb-toast');
        if (!el) return;
        el.hidden = true;
        el.classList.remove('toast-error');
        // A5: возвращаем вежливый режим — контейнер один на страницу, и
        // следующий обычный тост не должен остаться настойчивым.
        el.setAttribute('role', 'status');
        el.setAttribute('aria-live', 'polite');
        el.textContent = '';
    }
    // action — подпись кнопки рядом с текстом (доска зовёт с «Списано»),
    // onAction — обработчик. Без действия кнопка не строится вовсе.
    function toast(text, isError, action, onAction, ms) {
        const el = document.getElementById('kb-toast');
        if (!el) return;
        clearTimeout(toastTimer);
        el.hidden = false;
        el.classList.toggle('toast-error', Boolean(isError));
        // A5: ошибка объявляется настойчиво (role="alert" — assertive),
        // обычное сообщение — вежливо (role="status" — polite). Меняем
        // атрибуты на том же узле: контейнер создаётся в разметке прототипа,
        // а текст дописывается после смены роли, поэтому скринридер
        // объявляет именно новое сообщение.
        el.setAttribute('role', isError ? 'alert' : 'status');
        el.setAttribute('aria-live', isError ? 'assertive' : 'polite');
        if (action) {
            el.innerHTML = '<span>' + esc(text) + '</span>' +
                '<button type="button" class="btn-quiet" id="kb-toast-action">' + esc(action) + '</button>' +
                '<button type="button" class="btn-quiet" id="kb-dismiss" aria-label="Закрыть уведомление">×</button>';
            el.querySelector('#kb-toast-action').addEventListener('click', function () {
                hideToast();
                if (onAction) onAction();
            });
            el.querySelector('#kb-dismiss').addEventListener('click', hideToast);
        } else {
            el.textContent = text;
        }
        // Ошибку не даём убрать молча: она держится вдвое дольше обычного.
        toastTimer = setTimeout(hideToast, ms || (isError ? 8000 : 4000));
    }
    window.KBToast = { show: toast, hide: hideToast };

    function renderUser(me) {
        const box = document.getElementById('v2-user');
        if (!box) return;
        // Роль — отдельным элементом .v2-role: на узком экране она скрывается
        // стилями (shell-v2-navigation.css), иначе панель переносится на вторую
        // строку и выдавливает доску вниз (CLS 0.21). Разделитель « · » внутри
        // элемента, а не в gap: у .pill свой gap 5px, иначе на десктопе он
        // добавил бы лишний зазор. title — полное имя для усечённого ника.
        // Класс .pill-top — свой: плашка в шапке 32px (строка контролов
        // шапки), а .pill — 24px (счётчики, статусы). Один класс — один вид.
        box.innerHTML = '<span class="pill pill-top accent" title="' + esc(me.full_name || me.username) + '">' +
            esc(me.username) + '<span class="v2-role"> · ' + esc(me.role || '') + '</span></span>' +
            '<button type="button" class="btn btn-ghost btn-sm" id="v2-logout">Выйти</button>';
        document.getElementById('v2-logout').addEventListener('click', async function () {
            try { await window.V2Api.api('/auth/logout', { method: 'POST' }); } catch (e) { /* сессия уже чиста */ }
            window.V2Api.clear();
            location.reload();
        });
    }

    // ── Ролевая видимость (пункт 9 плана) ──────────────────────────────
    // Одна реализация на весь интерфейс: элемент помечается атрибутом
    // data-admin-only, скрывает и возвращает его только эта функция. Вызов
    // идемпотентен — модули зовут его после каждой перерисовки своих узлов,
    // повторный проход по тем же элементам ничего не ломает.
    function applyRoleVisibility(root) {
        const admin = window.V2Api.isAdmin();
        const scope = root || document;
        const nodes = [].slice.call(scope.querySelectorAll('[data-admin-only]'));
        if (scope.matches && scope.matches('[data-admin-only]')) nodes.push(scope);
        nodes.forEach(function (el) {
            if (!admin) {
                if (el.dataset.v2RoleHidden) return;      // уже скрыто нами
                // Элемент мог прийти уже скрытым — своей разметкой или кодом
                // модуля; запоминаем, чтобы возврат админ-режима не снял
                // чужое скрытие.
                el.dataset.v2RoleHidden = el.hasAttribute('hidden') ? 'kept' : 'us';
                el.setAttribute('hidden', '');
                return;
            }
            if (el.dataset.v2RoleHidden === 'us') el.removeAttribute('hidden');
            delete el.dataset.v2RoleHidden;
        });
        return admin;
    }
    // Роль подтверждена /auth/me — пересчитываем скрытое. Без этого повторный
    // вход другим пользователем (без F5) оставлял бы раздел в состоянии
    // прошлого сеанса: реестр inject не исполняет модули повторно.
    function announceRole() {
        const admin = window.V2Api.isAdmin();
        // Сначала слушатели перестраивают свои узлы (dispatchEvent синхронен),
        // затем общий проход прячет всё, что они поставили с меткой.
        document.dispatchEvent(new CustomEvent('v2:role', {
            detail: { role: window.V2Api.currentRole(), admin: admin }
        }));
        applyRoleVisibility(document);
    }
    window.V2Role = { apply: applyRoleVisibility };

    // Реестр оплат v2: по каждой сделке — сумма, оплачено (итог минус остаток)
    // и последняя выписанная ТН. Остатки приходят записями is_document=false.
    // Реестр и документы v2 — по данным CRM. «К выписке» считается так же,
    // как продовый writeoff-status: из не-документных транзакций карточки
    // выписанными частями являются только складские списания и записи
    // с номером накладной; оплаты и неоформленные остатки — нет.
    // Реестр оплат v2 = сгруппированный реестр из рабочей версии: ОДНА
    // строка на сделку за КАЖДОЙ группой записей. Карточка попадает в
    // реестр сразу при переносе в «Сборку» (запись-остаток создаёт бэкенд)
    // — фильтра «финансового следа» больше нет, из-за него строки
    // пропадали (фидбек 18.09: «в реестре не все карточки»).
    // «Просчет»/«Списание» — те же поля сгруппированной строки, что и в
    // рабочем реестре (is_calculated / is_written_off, агрегат по частям),
    // поэтому галочки в старом и новом реестре всегда совпадают.
    function buildFinSource(cards, transactions, documents, nakladnye) {
        const cardById = {};
        (cards || []).forEach(function (c) { cardById[c.id] = c; });
        const docsByCard = {};
        // FIX 2026-11-24 (прод-баг «накладная пропала из Документов»).
        //
        // Копия накладной привязана к карточке, а накладная — физический
        // документ, доли которого лежат на НЕСКОЛЬКИХ сделках («2 сделки —
        // 1 накладная»). Привязка только по card_id теряла такую накладную:
        // копия висела на сделке, убранной в корзину (её строка исключена из
        // реестра), и накладная исчезала из «Документов» целиком.
        //
        // Поэтому документ ищем и по НОМЕРУ накладной — так же, как это
        // делает сервер (services/invoices.py: find_invoice_document).
        const docsByNumber = {};
        function normInvoiceNumber(v) { return String(v || '').replace(/\D/g, ''); }
        (documents || []).forEach(function (d) {
            if (d.card_id != null) {
                (docsByCard[d.card_id] = docsByCard[d.card_id] || []).push(d);
            }
            const num = normInvoiceNumber(d.invoice_number);
            if (num) (docsByNumber[num] = docsByNumber[num] || []).push(d);
        });
        function docsByDate(a, b) {
            return new Date(b.invoice_date || b.date || 0) - new Date(a.invoice_date || a.date || 0);
        }
        const outgoing = (transactions || []).filter(function (t) { return !t.is_document; }).map(function (t) {
            const card = t.card_id != null ? cardById[String(t.card_id)] : null;
            const docs = (docsByCard[t.card_id] || []).slice().sort(docsByDate);
            let latest = docs[0] || null;
            if (!latest) {
                // Копии на этой сделке нет — ищем ту же накладную по номеру.
                const sameNumber = (docsByNumber[normInvoiceNumber(t.invoice_number)] || []).slice().sort(docsByDate);
                latest = sameNumber[0] || null;
            }
            // См. комментарий в buildKbData: у сгруппированной строки amount —
            // вся сумма сделки; честная сумма выписки — invoiced_amount.
            const issued = (t.invoiced_amount !== undefined && t.invoiced_amount !== null)
                ? kopecks(t.invoiced_amount)
                : docs.reduce(function (a, d) { return a + kopecks(d.amount); }, 0);
            // ТН строки реестра, когда копии накладной в «Документах» нет
            // (накладная выписана до появления копий). Без этого номер
            // накладной из реестра не попадал в «Документы» вообще, и
            // старую выписанную накладную нельзя было отметить как
            // «ТН у нас».
            const tnNumber = (latest && latest.invoice_number) || t.invoice_number || '';
            const tnDate = latest
                ? isoToRu(latest.invoice_date || latest.date)
                : isoToRu(t.invoice_date || t.date);
            return {
                id: 't' + t.id,
                txId: t.id,
                txDate: t.date,
                cardId: card ? String(card.id) : (t.card_id != null ? String(t.card_id) : null),
                card: card ? (card.id + ' · ' + card.title) : (t.company_name || 'Сделка'),
                date: isoToRu(t.date) || (latest ? isoToRu(latest.invoice_date || latest.date) : (card ? card.deadline : '')),
                client: card ? card.client : (t.company_name || ''),
                amount: card ? card.amount : kopecks(t.amount),
                paid: card ? Math.min(card.amount, card.paidAmount) : Math.min(kopecks(t.amount), kopecks(t.paid_amount || 0)),
                store: t.store_location || (card ? window.KBData.storeName(card.store) : ''),
                estimate: '',
                tn: tnNumber ? { number: tnNumber, date: tnDate, bill: '' } : null,
                calculated: Boolean(t.is_calculated),
                posted: Boolean(t.is_written_off),
                partIds: (Array.isArray(t.part_ids) && t.part_ids.length) ? t.part_ids : [t.id],
                docTxId: latest ? latest.id : null,
                // Фидбек 14.10: в «Документы»/«Журнал» идёт сумма последней ТН, а не всей
                // сделки — при частичной выписке строка документов показывала сумму
                // карточки. В «Платежах» остаётся amount (сумма сделки), его не трогать.
                tnAmount: latest ? kopecks(latest.amount) : null,
                tnHere: Boolean(latest && latest.is_invoice_doc),
                billHere: Boolean(latest && latest.is_bill_doc),
                print: (latest && latest.print_status) || '',
                authority: '',
                note: t.note || ''
            };
        });
        // Рабочий реестр показывает свежие записи сверху — так же здесь.
        outgoing.sort(function (a, b) {
            const pa = a.date.split('.').reverse().join('-');
            const pb = b.date.split('.').reverse().join('-');
            return pb.localeCompare(pa);
        });
        // Входящие накладные от поставщиков (GET /nakladnye). Аргумент и раньше
        // передавался, но сигнатура была на три параметра — данные молча
        // выбрасывались, и вкладка «Входящие» на реальной базе была пуста.
        const incoming = (nakladnye || []).map(function (n) {
            return {
                id: 'n' + n.id,
                // Поставщик: снимок supplier_name пуст у накладных, распознанных
                // ботом, — тогда берём имя из связанной записи справочника
                // (n.supplier приходит объектом). Раньше объект попадал в
                // строку как есть, и в столбце «Поставщик» вкладки «Входящие»
                // показывалось «[object Object]» вместо названия
                // (перепись v2, 27.12.2026).
                supplier: n.supplier_name
                    || (n.supplier && typeof n.supplier === 'object' ? n.supplier.name : n.supplier)
                    || '',
                // Номер — как в БД: без склейки серии и префикса «ТН» (решение 18.09).
                number: String(n.doc_number || ''),
                date: isoToRu(n.doc_date),
                store: n.store || '',
                amount: kopecks(n.amount),
                vat: kopecks(n.vat_amount),
                checked: Boolean(n.is_verified),
                arrived: Boolean(n.is_arrived),
                paid: Boolean(n.is_paid),
                file: n.excel_path || (Array.isArray(n.photo_paths) && n.photo_paths[0]) || '',
                photoPaths: Array.isArray(n.photo_paths) ? n.photo_paths : [],
                excelPath: n.excel_path || null
            };
        });
        incoming.sort(function (a, b) {
            const pa = a.date.split('.').reverse().join('-');
            const pb = b.date.split('.').reverse().join('-');
            return pb.localeCompare(pa);
        });
        return { outgoing: outgoing, incoming: incoming };
    }
    // Запись (Этап 2.1/2.2): статус/поля карточки и задачи уходят в CRM API.
    // Отказ сервера ПРОМИС-РЕДЖЕКТИТСЯ с понятным текстом (аудит 27.12.2026):
    // раньше mutate резолвился false, и вызывающий код (доска) считал это
    // успехом — в модель попадала фантомная накладная, а тост обещал
    // «частичную выписку». Откат оптимистичных правок — на стороне вызывающего.
    function enableMutations() {
        // Ошибка записи → Error с текстом причины (err.detail — строка).
        function mutationError(err) {
            const text = (window.V2Api && typeof window.V2Api.errorText === 'function')
                ? window.V2Api.errorText(err, 'ошибка')
                : String((err && (err.detail || err.message)) || 'ошибка');
            const e = new Error(text);
            e.detail = text;
            if (err && err.status) e.status = err.status;
            if (err && err.unauthorized) e.unauthorized = true;
            return e;
        }
        async function mutate(kind, payload) {
            try {
                if (kind === 'card') {
                    // A6: не слать пустой note/description (сервер создаёт пустой комментарий).
                    // A7: не слать client_id: null (затирает клиента карточки).
                    var fields = Object.assign({}, payload.fields);
                    // A7: не слать client_id: null в полном сохранении (затирает
                    // клиента карточки). Но сервер снимает клиента, когда
                    // client_id — ЕДИНСТВЕННОЕ поле правки, либо когда пришёл
                    // явный флаг clear_client (card_details_router.py:743-757,
                    // schemas.py:648-652). Раньше флаг срезался вместе с
                    // client_id, и действие «снять клиента» в интерфейсе молча
                    // ничего не делало: карточка показывала «без клиента» при
                    // клиенте в базе.
                    if (fields.client_id === null || fields.client_id === undefined) {
                        var fieldKeys = Object.keys(fields).filter(function (k) { return k !== 'clear_client'; });
                        var onlyClient = fieldKeys.length === 1 && fieldKeys[0] === 'client_id';
                        if (!onlyClient && !fields.clear_client) delete fields.client_id;
                    }
                    if (fields.note === '') delete fields.note;
                    if (fields.description === '') delete fields.description;
                    // Ответ сервера возвращаем вызывающему: правка суммы
                    // сделки меняет остаток и «выписано», и без них доска
                    // оставляла бы прежние цифры до перезагрузки страницы
                    // (жалоба владельца 28.12.2026).
                    return await window.V2Api.api('/cards/' + payload.id, { method: 'PATCH', body: fields });
                } else if (kind === 'card-create') {
                    // Создание сделки с доски. Возвращаем объект карточки из
                    // ответа сервера — доске нужен id новой сделки. Отказ
                    // пробрасывается наружу (общий catch → тост с текстом
                    // ошибки и reject): раньше он возвращался значением
                    // {error}, и вызывающий код путал его с успехом.
                    return await window.V2Api._guardCreate(
                        'card-create:' + payload.title,
                        function () {
                            return window.V2Api.api('/kanban/cards', {
                                method: 'POST',
                                // owner_id не шлём: сервер подставит текущего пользователя
                                body: {
                                    title: payload.title,
                                    status: payload.status,
                                    total_amount: payload.total_amount,
                                    priority: payload.priority,
                                    client_id: payload.client_id,
                                    store_location: payload.store_location,
                                    due_date: payload.due_date
                                }
                            });
                        }
                    );
                } else if (kind === 'status') {
                    // A6: не слать пустую заметку при смене статуса.
                    var sp = { status: payload.status };
                    if (payload.note) sp.note = payload.note;
                    await window.V2Api.api('/kanban/cards/' + payload.id + '/status', { method: 'PATCH', body: sp });
                } else if (kind === 'task-status') {
                    await window.V2Api.api('/tasks/' + payload.id, { method: 'PATCH', body: { status: payload.status } });
                } else if (kind === 'task-create') {
                    // B5: защита от двойного сабмита
                    return await window.V2Api._guardCreate(
                        'task-create:' + payload.title,
                        function () { return window.V2Api.api('/tasks', { method: 'POST', body: { title: payload.title, status: 'todo', due_date: payload.due || null, assignee_id: payload.assignee || null, client_id: payload.client || null } }); }
                    );
                } else if (kind === 'store-save') {
                    return await (payload.id
                        ? window.V2Api.api('/dictionaries/stores/' + payload.id, { method: 'PATCH', body: payload.fields })
                        : window.V2Api._guardCreate('store-save:' + JSON.stringify(payload.fields),
                            function () { return window.V2Api.api('/dictionaries/stores', { method: 'POST', body: payload.fields }); }));
                } else if (kind === 'status-save') {
                    return await (payload.id
                        ? window.V2Api.api('/dictionaries/statuses/' + payload.id, { method: 'PATCH', body: payload.fields })
                        : window.V2Api._guardCreate('status-save:' + JSON.stringify(payload.fields),
                            function () { return window.V2Api.api('/dictionaries/statuses', { method: 'POST', body: payload.fields }); }));
                } else if (kind === 'user-create') {
                    // B5: защита от двойного сабмита
                    return await window.V2Api._guardCreate(
                        'user-create:' + (payload.fields && payload.fields.username || ''),
                        function () { return window.V2Api.api('/auth/users', { method: 'POST', body: payload.fields }); }
                    );
                } else if (kind === 'user-save') {
                    // P0-2 (аудит 19.09): админка шлёт kind 'user-save' и для
                    // создания, и для правки — обработчика не было, запрос
                    // вообще не уходил. Пароль ≥8 обязателен только при
                    // создании (POST /auth/users); при правке (PATCH) шлём
                    // роль и опционально новый пароль. full_name на сервере
                    // нет (ни в модели, ни в схемах) — не отправляем.
                    var uf = payload.fields || {};
                    var ubody = { role: uf.role || 'manager' };
                    if (uf.password) ubody.password = uf.password;
                    if (payload.id != null) {
                        return await window.V2Api.api('/auth/users/' + payload.id, { method: 'PATCH', body: ubody });
                    }
                    if (!uf.password || uf.password.length < 8) {
                        return Promise.reject({ detail: 'Пароль обязателен при создании (минимум 8 символов)' });
                    }
                    return await window.V2Api._guardCreate(
                        'user-save:' + (uf.username || ''),
                        function () { return window.V2Api.api('/auth/users', { method: 'POST', body: { username: uf.username, password: uf.password, role: ubody.role } }); }
                    );
                } else if (kind === 'supplier-save') {
                    return await (payload.id
                        ? window.V2Api.api('/suppliers/' + payload.id, { method: 'PATCH', body: payload.fields })
                        : window.V2Api._guardCreate('supplier-save:' + JSON.stringify(payload.fields),
                            function () { return window.V2Api.api('/suppliers', { method: 'POST', body: payload.fields }); }));
                } else if (kind === 'client-save') {
                    return await (payload.id
                        ? window.V2Api.api('/clients/' + payload.id, { method: 'PATCH', body: payload.fields })
                        : window.V2Api._guardCreate('client-save:' + JSON.stringify(payload.fields),
                            function () { return window.V2Api.api('/clients', { method: 'POST', body: payload.fields }); }));
                } else if (kind === 'payment-terms') {
                    // payment_terms есть в CardUpdate (общий PATCH карточки),
                    // а в CardPaymentUpdate его нет.
                    return await window.V2Api.api('/cards/' + payload.id, { method: 'PATCH', body: { payment_terms: payload.terms || null, payment_due_date: payload.due || null } });
                } else if (kind === 'register-payment') {
                    // Волна C (24.10): статус вычисляется сервером, ручного
                    // выбора нет. Сюда попадают «Отсрочка» и «Сбросить» из
                    // диалога оплаты: paid_amount + payment_due_date полями
                    // PATCH /cards/{id}/payment. «Внести оплату» идёт мимо —
                    // атомарным POST /cards/{id}/pay.
                    return await window.V2Api.api('/cards/' + payload.id + '/payment', { method: 'PATCH', body: payload.fields });
                } else if (kind === 'issue-invoice') {
                    // B5: защита от двойного сабмита выписки
                    return await window.V2Api._guardCreate(
                        'issue-invoice:' + payload.id + ':' + payload.number,
                        function () { return window.V2Api.api('/payments/cards/' + payload.id + '/issue-invoice', { method: 'POST', body: { invoice_number: payload.number, invoice_date: payload.date, amount: payload.amount, store_location: payload.store || null } }); }
                    );
                } else if (kind === 'invoice-edit') {
                    // Правка накладной: дата (ISO), номер и сумма — как на проде
                    // (PATCH /payments/transactions/{id}).
                    return await window.V2Api.api('/payments/transactions/' + payload.txId, { method: 'PATCH', body: { invoice_date: payload.isoDate, invoice_number: payload.number, amount: payload.amountByn } });
                } else if (kind === 'annul-tx') {
                    return await window.V2Api.api('/payments/transactions/' + payload.txId, { method: 'DELETE' });
                } else if (kind === 'group-issue') {
                    // B5: защита от двойного сабмита групповой выписки
                    return await window.V2Api._guardCreate(
                        'group-issue:' + (payload.cards || []).join(',') + ':' + payload.number,
                        async function () {
                            // Сервер живёт по префиксу /writeoffs/groups (не /writeoff-groups).
                            const g = await window.V2Api.api('/writeoffs/groups/', { method: 'POST', body: { card_ids: payload.cards, name: payload.name } });
                            // Сумма — по каждой карточке (parts); старый общий
                            // amount остаётся рабочим, когда частей нет.
                            const body = { invoice_number: payload.number, invoice_date: payload.date };
                            if (Array.isArray(payload.parts) && payload.parts.length) body.parts = payload.parts;
                            else body.amount = payload.amount;
                            await window.V2Api.api('/writeoffs/groups/' + g.id + '/issue-invoice', { method: 'POST', body: body });
                            let txId = null;
                            try {
                                const docs = await window.V2Api.api('/payments/documents');
                                const found = (docs || []).find(d => d.writeoff_group_id === g.id && (d.invoice_number || '') === payload.number);
                                if (found) txId = found.id;
                            } catch (e) { /* отмена группы будет локальной */ }
                            return { id: g.id, txId: txId };
                        }
                    );
                } else if (kind === 'card-delete') {
                    // Удаление карточки — мягкое: карточка уходит в корзину
                    // (is_deleted), восстановление — PATCH /cards/{id}/restore.
                    return await window.V2Api.api('/kanban/cards/' + payload.id, { method: 'DELETE' });
                } else if (kind === 'fin-flag') {
                    // Фидбек 18.09: «Просчет»/«Списание» реестра v2 — те же
                    // ручные поля, что в основном реестре: is_calculated /
                    // is_written_off по КАЖДОЙ части сделки (part_ids), как
                    // это делает основной реестр при сгруппированной строке.
                    const field = payload.field === 'calculated' ? 'is_calculated' : 'is_written_off';
                    const ids = (Array.isArray(payload.partIds) && payload.partIds.length) ? payload.partIds : [];
                    if (!ids.length) return false;
                    await Promise.all(ids.map(function (id) {
                        return window.V2Api.api('/payments/transactions/' + id, { method: 'PATCH', body: { [field]: payload.checked } });
                    }));
                    return true;
                } else if (kind === 'doc-flag') {
                    // «ТН у нас»/«Счёт у нас» в документах v2 — поля
                    // is_invoice_doc / is_bill_doc записи-документа, как в
                    // основных «Документах».
                    const field = payload.field === 'tnHere' ? 'is_invoice_doc' : 'is_bill_doc';
                    return await window.V2Api.api('/payments/transactions/' + payload.txId, { method: 'PATCH', body: { [field]: payload.checked } });
                } else {
                    return false;
                }
                return true;
            } catch (err) {
                console.error('Изменение не сохранено в CRM:', err);
                const e = mutationError(err);
                // Тост остаётся здесь: вызывающие, которые результат не ждут
                // (инсайты, прототип), всё равно показывают пользователю причину.
                toast('Не сохранено в CRM: ' + e.detail, true);
                throw e;
            }
        }
        // mutate отдаёт промис, который ОТКАЗЫВАЕТСЯ при отказе сервера.
        // Страховка от «unhandledrejection» у вызывающих, которые результат
        // игнорируют: отказ всё равно показан тостом выше.
        window.KBData.mutate = function (kind, payload) {
            const p = mutate(kind, payload);
            p.catch(function () { /* отказ обработает вызывающий */ });
            return p;
        };
    }
    // showLogin() вызывается и на старте, и по «Повторить» после сбоя загрузки:
    // без флага слушатель сабмита накладывался бы снова и одно нажатие «Войти»
    // отправляло несколько POST /auth/login (и несколько bootApi()).
    var loginBound = false;
    // A4: оверлей входа — обычный <div>, а не <dialog>: приложение под ним
    // оставалось в порядке табуляции, и Tab из формы входа уходил в
    // невидимый за ней интерфейс. Пока оверлей показан, всё, кроме него
    // самого, помечено inert — корень приложения .app и его соседи по body
    // (ссылка «К содержимому», контейнер печатного листа). Оверлей лежит
    // ВНЕ .app (его вставляет сборщик перед </body>), поэтому гасить его не
    // нужно. При скрытии оверлея inert снимается, иначе интерфейс остался бы
    // мёртвым.
    function setAppInert(on) {
        const overlay = document.getElementById('login-overlay');
        const kids = document.body ? Array.prototype.slice.call(document.body.children) : [];
        kids.forEach(function (node) {
            if (node === overlay || node.tagName === 'SCRIPT') return;
            if (on) node.setAttribute('inert', '');
            else node.removeAttribute('inert');
        });
    }
    // Заход 21 (аудит поведения верхнего слоя): пока открыто модальное окно,
    // фон под ним не прокручивается. Иначе страница уезжает из-под окна —
    // на «Клиентах» (2305 строк) это был километр страницы, который человек
    // прокручивал, читая окно, и терял место после закрытия.
    //
    // Полосу прокрутки при этом надо заменить, а не убрать: при overflow:hidden
    // она исчезает, содержимое страницы становится шире на ширину полосы и
    // «прыгает» под затемнением. Поэтому заранее меряем полосу и на время
    // блокировки резервируем место под неё (scrollbar-gutter: stable в
    // shell-v2-navigation.css). Если полосы не было (короткая страница) —
    // резервировать нечего, и страница не меняется.
    function setBackgroundScrollLock(on) {
        const root = document.documentElement;
        if (!on) {
            root.classList.remove('v2-scroll-locked');
            root.classList.remove('v2-scroll-gutter');
            return;
        }
        const sbw = window.innerWidth - root.clientWidth;
        root.classList.add('v2-scroll-locked');
        root.classList.toggle('v2-scroll-gutter', sbw > 0);
    }
    // Модальное окно — <dialog>, открытый через showModal(): только он
    // блокирует фон. Обычный show() (не модальный) фон не гасит, и
    // прокрутка под ним остаётся — поэтому проверяем :modal, а не [open].
    function syncBackgroundScrollLock() {
        const dialogs = document.querySelectorAll('dialog[open]');
        let modal = false;
        for (let i = 0; i < dialogs.length; i++) {
            if (dialogs[i].matches(':modal')) { modal = true; break; }
        }
        const overlay = document.getElementById('login-overlay');
        const login = Boolean(overlay) && !overlay.hidden;
        setBackgroundScrollLock(modal || login);
    }
    // Атрибут open меняется без события — ловим наблюдателем. Событие close
    // не всплывает, но ловится на документе в фазе захвата.
    new MutationObserver(syncBackgroundScrollLock).observe(document.documentElement, {
        attributes: true, attributeFilter: ['open'], subtree: true
    });
    document.addEventListener('close', syncBackgroundScrollLock, true);
    function showLogin(message) {
        setText('Требуется вход');
        const overlay = document.getElementById('login-overlay');
        if (!overlay) return;
        overlay.hidden = false;
        setAppInert(true);
        syncBackgroundScrollLock();
        const errorEl = document.getElementById('login-error');
        if (message) errorEl.textContent = message;
        if (!loginBound) {
            loginBound = true;
            document.getElementById('login-form').addEventListener('submit', async function (e) {
                e.preventDefault();
                errorEl.textContent = '';
                const button = document.getElementById('login-submit');
                button.disabled = true;
                try {
                    const result = await window.V2Api.login(
                        document.getElementById('login-username').value.trim(),
                        document.getElementById('login-password').value,
                        document.getElementById('login-remember').checked
                    );
                    // Токен сохраняем сразу; роль будет уточнена из /auth/me в bootApi() (B6).
                    window.V2Api.save(result.access_token, result.role);
                } catch (err) {
                    errorEl.textContent = err.unauthorized || err.status === 401 ? 'Неверное имя пользователя или пароль.' :
                        err.status === 429 ? 'Слишком много попыток входа. Подождите минуту.' :
                        'Сервер недоступен. Проверьте подключение и адрес API.';
                    button.disabled = false;
                    return;
                }
                // Вход успешен — дальше ошибки не входа, а загрузки данных.
                // Раньше bootApi() сидел в этом же catch, и сбой раздела после
                // логина показывался «Сервер недоступен» в уже скрытой форме:
                // пользователь оставался с пустой оболочкой без showFatal.
                overlay.hidden = true;
                // A4: вход удался — интерфейс снова доступен с клавиатуры.
                // Снимаем inert ДО загрузки данных: если bootApi() упадёт с
                // 401, showLogin() поставит inert обратно.
                setAppInert(false);
                syncBackgroundScrollLock();
                try {
                    // bootApi() вызовет /auth/me и перезапишет роль подтверждённой.
                    await bootApi();
                } catch (err) {
                    if (err && err.unauthorized) { showLogin(''); return; }
                    console.error('Загрузка данных CRM не удалась:', err);
                    showFatal(err);
                }
            });
        }
        document.getElementById('login-username').focus();
    }

    // boot.js подключён в <head> — стартуем после разбора DOM,
    // иначе оверлей входа и контейнеры интерфейса ещё не существуют.
    // Сбой загрузки показываем как сбой. Раньше здесь был переход на демо-данные:
    // достаточно было одному из десяти запросов ответить 403/500, и менеджер
    // работал с выдуманными сделками «К-101…», принимая их за боевые.
    function showFatal(err) {
        const status = err && err.status ? ' (код ' + err.status + ')' : '';
        const detail = (err && (typeof err.detail === 'string' ? err.detail : err.message)) || 'неизвестная ошибка';
        setText('CRM недоступен');
        const host = document.getElementById('shell-content');
        if (!host) return;
        host.innerHTML = '<section class="card" role="alert">' +
            // Состояние сбоя — компонент .error-state (канон 29.12): иконка
            // сбоя, заголовок, причина и действие. Раньше здесь был голый
            // <h2> без класса и <p> рядом — весь интерфейс при отказе
            // выглядел как одна строка из учебника, а отказ ничем не
            // отличался от обычного текста.
            '<div class="error-state">' +
            '<span class="t">Не удалось загрузить данные CRM' + esc(status) + '</span>' +
            '<span class="d">' + esc(detail) + '</span>' +
            '<span class="d">Демо-данные вместо боевых не показываются намеренно: ' +
            'работа с ними выглядела бы как настоящие сделки и суммы.</span>' +
            '<button type="button" class="btn btn-primary" id="v2-retry">Повторить</button>' +
            '</div>' +
            '</section>';
        const retry = document.getElementById('v2-retry');
        if (retry) retry.addEventListener('click', function () { start(); });
    }

    async function start() {
        try {
            if (DEMO) { await bootDemo(); return; }
            try {
                await bootApi();
            } catch (err) {
                if (err && err.unauthorized) { showLogin(''); return; }
                console.error('Загрузка данных CRM не удалась:', err);
                showFatal(err);
            }
        } catch (err) {
            console.error(err);
            setText('Ошибка загрузки: ' + (err && err.message || 'неизвестная'));
        }
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
