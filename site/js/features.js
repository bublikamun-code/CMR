// Общие утилиты: тосты, подтверждения, поиск, экспорт CSV, кастомный дропдаун.
//
// Focus trap, Escape и возврат фокуса для модалок живут в ui-polish.js.
// Здесь их не дублируем: две реализации на одном keydown конкурировали —
// features.js прятал модалку через classList и возвращал фокус сам, а
// ui-polish.js в это же время искал .close-btn и возвращал фокус по своей
// цепочке, из-за чего фокус уезжал не туда.
// Диалоги подтверждения (.confirm-overlay) — исключение из общего Esc:
// у них свой обработчик (здесь и в card_modal.js), иначе закрывались бы
// дважды. Ловушка фокуса и возврат фокуса на инициатора — в ui-polish.js.

const SAFE_COLOR_RE = /^#[0-9a-fA-F]{6}$/;
function sanitizeColor(c) { return (c && SAFE_COLOR_RE.test(c)) ? c : '#4f46e5'; }

function getSkeletonHTML(cols, rowsCount = 5) {
    let html = '';
    for (let i = 0; i < rowsCount; i++) {
        html += '<tr class="skeleton-row">';
        for (let j = 0; j < cols; j++) {
            const widthClass = j === 0 ? 'medium' : (j === cols - 1 ? 'short' : '');
            html += `<td><div class="skeleton-line ${widthClass}"></div></td>`;
        }
        html += '</tr>';
    }
    return html;
}

/**
 * Озвучивание сообщения для скринридера.
 *
 * Держим два постоянных live-региона вместо одного: «вежливый» дожидается
 * паузы в речи, «настойчивый» перебивает — ошибку сохранения пользователь
 * должен услышать сразу, а не после того, как дочитает текущий абзац.
 * Регионы создаются один раз и живут в DOM: если создавать их вместе с
 * сообщением, скринридер не успевает заметить появление узла и молчит.
 *
 * @param {string} message
 * @param {'success'|'error'|'info'} type
 */
function announceToScreenReader(message, type = 'info') {
    const assertive = type === 'error';
    const id = assertive ? 'a11y-live-assertive' : 'a11y-live-polite';
    let region = document.getElementById(id);
    if (!region) {
        region = document.createElement('div');
        region.id = id;
        region.className = 'sr-only';
        region.setAttribute('aria-live', assertive ? 'assertive' : 'polite');
        region.setAttribute('aria-atomic', 'true');
        document.body.appendChild(region);
    }
    // Два одинаковых сообщения подряд не читаются: текст не меняется, и
    // мутации нет. Чистим регион и пишем в следующем кадре.
    region.textContent = '';
    requestAnimationFrame(() => { region.textContent = message; });
}

/**
 * Всплывающее уведомление (тост) вместо alert().
 * @param {string} message
 * @param {'success'|'error'|'info'} type
 */
function showToast(message, type = 'info', timeout = 3200) {
    let container = document.getElementById('toast-container');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toast-container';
        container.className = 'toast-container';
        // Контейнер тостов НЕ помечаем aria-hidden (аудит 26.11, C7):
        // внутри есть фокусируемая кнопка «Закрыть уведомление», а под
        // aria-hidden скринридер её не видел и axe ругался. Озвучивание
        // идёт через отдельные live-регионы ниже — сам контейнер живой
        // областью не объявляем, иначе часть скринридеров читает дважды.
        document.body.appendChild(container);
    }
    announceToScreenReader(message, type);
    const icon = type === 'success' ? ICON_CHECK : (type === 'error' ? ICON_ALERT : ICON_INFO);
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    toast.innerHTML = `<span class="toast-icon">${icon}</span><span class="toast-msg">${escapeHtml(message)}</span><button type="button" class="toast-close" aria-label="Закрыть уведомление">${ICON_CROSS}</button>`;
    container.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add('show'));

    // UI Audit (2026-08-09): ручное закрытие через ✕.
    // Тост раньше исчезал только по таймеру (3.2 с), но для важных уведомлений
    // это долго, а для спама — нельзя убрать стек. Добавлена кнопка-крестик.
    let dismissed = false;
    const dismiss = () => {
        if (dismissed) return;
        dismissed = true;
        toast.classList.remove('show');
        setTimeout(() => toast.remove(), 300);
    };
    toast.querySelector('.toast-close').addEventListener('click', dismiss);
    setTimeout(dismiss, timeout);
}

/**
 * Стилизованное подтверждение вместо confirm(). Возвращает Promise<boolean>.
 *
 * Доступность (аудит 26.11, C6/I4):
 *  — Enter больше НЕ перехватывается глобальным keydown: он активирует ту
 *    кнопку, на которой фокус (нативное поведение <button>);
 *  — фокус по умолчанию на безопасной кнопке «Отмена», а не на «Удалить»;
 *  — контейнер объявлен диалогом: role="dialog", aria-modal, aria-labelledby;
 *  — ловушка фокуса, Esc и возврат фокуса на инициатора — в ui-polish.js
 *    (общая реализация для всех оверлеев), здесь их не дублируем.
 */
let _confirmSeq = 0;
function confirmDialog(message, { okText = 'Удалить', cancelText = 'Отмена', danger = true } = {}) {
    return new Promise(resolve => {
        const overlay = document.createElement('div');
        overlay.className = 'confirm-overlay';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        const msgId = 'confirm-message-' + (++_confirmSeq);
        overlay.innerHTML = `
            <div class="confirm-box">
                <p class="confirm-message" id="${msgId}">${escapeHtml(message)}</p>
                <div class="confirm-actions">
                    <button type="button" class="confirm-cancel">${escapeHtml(cancelText)}</button>
                    <button type="button" class="confirm-ok ${danger ? 'danger' : ''}">${escapeHtml(okText)}</button>
                </div>
            </div>`;
        overlay.setAttribute('aria-labelledby', msgId);
        // Инициатор (кто открыл диалог) — на него вернётся фокус после
        // закрытия (ui-polish.js читает _focusInitiator).
        const prev = document.activeElement;
        overlay._focusInitiator = (prev && prev !== document.body) ? prev : null;
        document.body.appendChild(overlay);
        requestAnimationFrame(() => overlay.classList.add('show'));

        const close = (val) => {
            overlay.classList.remove('show');
            setTimeout(() => overlay.remove(), 200);
            document.removeEventListener('keydown', onKey);
            resolve(val);
        };
        function onKey(e) {
            // Enter намеренно НЕ перехватываем: он должен активировать
            // кнопку в фокусе (иначе Enter всегда означал «Удалить»).
            if (e.key === 'Escape') close(false);
        }
        overlay.querySelector('.confirm-cancel').onclick = () => close(false);
        overlay.querySelector('.confirm-ok').onclick = () => close(true);
        overlay.addEventListener('click', (e) => { if (e.target === overlay) close(false); });
        document.addEventListener('keydown', onKey);
        // Фокус — на безопасной кнопке: Enter не должен удалять данные одной клавишей.
        overlay.querySelector('.confirm-cancel').focus();
    });
}

// Закрываем все открытые дропдауны при клике вне их / прокрутке / ресайзе
function closeAllDropdowns() {
    document.querySelectorAll('.dropdown.open').forEach(d => {
        d.classList.remove('open');
        // Кнопка-переключатель должна сообщать состояние меню (aria-expanded).
        const t = d.querySelector('.dropdown-toggle');
        if (t) t.setAttribute('aria-expanded', 'false');
    });
    // меню, перенесённые в <body> на время открытия, возвращаем на место
    document.querySelectorAll('.dropdown-menu-portal').forEach(menu => {
        const home = menu._home;
        if (home && home.isConnected) home.appendChild(menu);
        else menu.remove();
        menu.classList.remove('dropdown-menu-portal');
        menu.removeAttribute('style');
    });
}

// Esc закрывает открытое меню и возвращает фокус на кнопку-переключатель
// (аудит 26.11, I5). Обработчик в фазе capture и с stopPropagation: Esc
// должен гасить меню, а не закрывать модалку под ним.
document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' && e.key !== 'Esc') return;
    const open = document.querySelector('.dropdown.open');
    if (!open) return;
    // Меню на время открытия перенесено в <body> — ищем его и там.
    const menu = open._menu || open.querySelector('.dropdown-menu');
    const active = document.activeElement;
    const inside = (menu && menu.contains(active)) || open.contains(active);
    if (!inside) return;               // фокус вне меню — Esc не наш
    e.preventDefault();
    e.stopPropagation();
    const toggle = open.querySelector('.dropdown-toggle');
    closeAllDropdowns();
    if (toggle) toggle.focus();
}, true);

// Клик ВНУТРИ меню (включая полосу прокрутки) закрывать не должен.
// Клик по скроллбару приходит на элемент меню, но по координатам лежит
// за его клиентской областью — обычная проверка contains() его пропускала.
document.addEventListener('click', (e) => {
    const menu = e.target.closest && e.target.closest('.dropdown-menu, .dropdown-toggle');
    if (menu) return;
    closeAllDropdowns();
});

// Прокрутка ВНУТРИ самого меню — это листание списка, а не уход со страницы.
window.addEventListener('scroll', (e) => {
    const t = e.target;
    if (t && t.classList && t.classList.contains('dropdown-menu')) return;
    if (t && t.closest && t.closest('.dropdown-menu')) return;
    closeAllDropdowns();
}, true);

window.addEventListener('resize', closeAllDropdowns);

// Позиционируем меню как fixed относительно кнопки, чтобы его не обрезали
// контейнеры с overflow (например, горизонтально прокручиваемые таблицы).
function positionDropdownMenu(root) {
    const toggle = root.querySelector('.dropdown-toggle');
    const menu = root.querySelector('.dropdown-menu');
    const r = toggle.getBoundingClientRect();
    const menuH = menu.scrollHeight || 160;

    // FIX (фидбек 08.09): «Liquid Glass» вешает backdrop-filter на содержимое
    // модалок, а backdrop-filter/transform делают элемент containing block
    // для position:fixed — viewport-координаты меню истолковывались
    // относительно модалки: в карточке меню уезжало вниз, в «Новой сделке»
    // (overflow: hidden) не было видно вовсе. Пока меню открыто, переносим
    // его в <body> — там содержащего блока у fixed нет.
    if (menu.parentElement !== document.body) {
        menu._home = menu.parentElement;
        document.body.appendChild(menu);
        menu.classList.add('dropdown-menu-portal');
    }
    menu.style.position = 'fixed';
    // Выше модалки (z-index 1000): меню живёт вне её DOM
    menu.style.zIndex = '1200';
    menu.style.right = 'auto';
    // Меню повторяет ширину поля, а не растягивается на минимум 250px.
    menu.style.minWidth = r.width + 'px';
    menu.style.width = r.width + 'px';
    menu.style.maxWidth = 'none';
    // Сдвигаем влево, только если меню реально не помещается по правому краю.
    const overflowRight = r.left + r.width - (window.innerWidth - 8);
    menu.style.left = (overflowRight > 0 ? Math.max(8, r.left - overflowRight) : r.left) + 'px';

    const spaceBelow = window.innerHeight - r.bottom;
    if (spaceBelow < menuH + 16 && r.top > menuH) {
        // Не помещается снизу — открываем вверх
        menu.style.top = 'auto';
        menu.style.bottom = (window.innerHeight - r.top + 6) + 'px';
    } else {
        menu.style.bottom = 'auto';
        menu.style.top = (r.bottom + 6) + 'px';
    }
}

/**
 * Создаёт кастомный выпадающий список (вместо нативного <select>,
 * который на macOS выглядит «системно»).
 *
 * Доступность (аудит 26.11, I5/N5): кнопка-переключатель объявлена как
 * aria-haspopup="listbox" с aria-expanded/aria-controls, пункты меню —
 * role="option" с aria-selected и уникальным id, у поля поиска есть
 * aria-label. Esc закрывает меню и возвращает фокус на переключатель.
 *
 * @param {Object} cfg
 * @param {Array<{value:string,label:string}>} cfg.options
 * @param {string} cfg.value - текущее значение
 * @param {(value:string)=>void} cfg.onChange - колбэк при выборе
 * @returns {HTMLElement} корневой элемент (значение читается через root.dataset.value)
 */
let _dropdownSeq = 0;
function createDropdown({ options, value, onChange, searchable = false }) {
    const root = document.createElement('div');
    root.className = 'dropdown' + (searchable ? ' dropdown-searchable' : '');
    root.dataset.value = value ?? '';

    const current = options.find(o => o.value === value);
    const caret = `<svg class="dropdown-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>`;
    const renderCurrent = (opt) => opt?.html ? opt.html : escapeHtml(opt ? opt.label : '— выбрать —');
    // Уникальные id для aria-controls/aria-activedescendant (аудит 26.11, I5).
    const uid = 'dd-' + (++_dropdownSeq);
    const menuId = uid + '-menu';
    const toggleId = uid + '-toggle';

    root.innerHTML = `
        <button type="button" class="dropdown-toggle" id="${toggleId}"
                aria-haspopup="listbox" aria-expanded="false" aria-controls="${menuId}">
            <span class="dropdown-value">${renderCurrent(current)}</span>
            ${caret}
        </button>
        <div class="dropdown-menu" id="${menuId}" role="listbox" aria-label="Список вариантов">
            ${searchable ? '<input type="text" class="dropdown-search" placeholder="Поиск..." aria-label="Поиск по списку">' : ''}
        </div>
    `;

    const menu = root.querySelector('.dropdown-menu');
    const valueLabel = root.querySelector('.dropdown-value');
    const searchInput = root.querySelector('.dropdown-search');
    // Пока меню открыто, оно перенесено в <body> — root.querySelector его
    // уже не найдёт, держим ссылку (нужна для Esc и для aria-контроля).
    root._menu = menu;

    options.forEach((opt, idx) => {
        const item = document.createElement('button');
        item.type = 'button';
        item.className = 'dropdown-item' + (opt.value === value ? ' selected' : '');
        item.id = menuId + '-opt-' + idx;
        item.setAttribute('role', 'option');
        item.setAttribute('aria-selected', opt.value === value ? 'true' : 'false');
        if (opt.html) item.innerHTML = opt.html;
        else item.textContent = opt.label;
        item.dataset.value = opt.value;
        item.addEventListener('click', (e) => {
            e.stopPropagation();
            root.dataset.value = opt.value;
            valueLabel.innerHTML = opt.html ? opt.html : escapeHtml(opt.label);
            menu.querySelectorAll('.dropdown-item').forEach(el => {
                el.classList.toggle('selected', el === item);
                el.setAttribute('aria-selected', el === item ? 'true' : 'false');
            });
            // closeAllDropdowns, а не просто classList.remove('open'):
            // меню могло быть перенесено в <body> — его надо вернуть на место
            closeAllDropdowns();
            if (onChange) onChange(opt.value);
        });
        menu.appendChild(item);
    });

    // Поиск по пунктам
    if (searchInput) {
        searchInput.addEventListener('input', (e) => {
            const q = e.target.value.toLowerCase();
            menu.querySelectorAll('.dropdown-item').forEach(item => {
                item.style.display = item.textContent.toLowerCase().includes(q) ? '' : 'none';
            });
        });
        searchInput.addEventListener('click', (e) => e.stopPropagation());
        searchInput.addEventListener('keydown', (e) => {
            const items = [...menu.querySelectorAll('.dropdown-item')].filter(i => i.style.display !== 'none');
            const active = menu.querySelector('.dropdown-item:focus');
            const idx = items.indexOf(active);
            if (e.key === 'ArrowDown') { e.preventDefault(); items[Math.min(idx + 1, items.length - 1)]?.focus(); }
            else if (e.key === 'ArrowUp') { e.preventDefault(); items[Math.max(idx - 1, 0)]?.focus(); }
            else if (e.key === 'Enter' && active) { e.preventDefault(); active.click(); }
        });
    }

    root.querySelector('.dropdown-toggle').addEventListener('click', (e) => {
        e.stopPropagation();
        const isOpen = root.classList.contains('open');
        closeAllDropdowns();
        if (!isOpen) {
            root.classList.add('open');
            root.querySelector('.dropdown-toggle').setAttribute('aria-expanded', 'true');
            positionDropdownMenu(root);
            if (searchInput) {
                searchInput.value = '';
                searchInput.dispatchEvent(new Event('input'));
                setTimeout(() => searchInput.focus(), 50);
            }
        }
    });

    // Клик внутри меню не должен закрывать его до выбора
    menu.addEventListener('click', (e) => e.stopPropagation());
    // Тачпад/колесо внутри списка листают список, а не страницу под ним
    menu.addEventListener('wheel', (e) => e.stopPropagation(), { passive: true });
    // Нажатие на полосу прокрутки не должно доходить до document
    menu.addEventListener('mousedown', (e) => e.stopPropagation());

    return root;
}

/* Заменяет нативный <select> на кастомный dropdown (без системного меню).
   Нативный селект остаётся в DOM скрытым как хранитель значения — вся
   существующая логика (onchange, чтение .value, программный reset)
   продолжает работать через событие change. */
const _enhancedSelects = new Map();

function enhanceSelectToDropdown(select) {
    if (!select || select.dataset.enhanced === '1') return;
    select.dataset.enhanced = '1';

    const wrap = document.createElement('span');
    wrap.className = 'select-dd-wrap';
    select.insertAdjacentElement('afterend', wrap);
    select.classList.add('native-select-hidden');

    const key = select.id || select.name;
    const build = () => {
        const options = Array.from(select.options).map(o => ({ value: o.value, label: o.textContent }));
        if (options.length === 0) return;
        wrap.innerHTML = '';
        wrap.appendChild(createDropdown({
            options,
            value: select.value,
            onChange: (v) => {
                select.value = v;
                select.dispatchEvent(new Event('change', { bubbles: true }));
            }
        }));
    };
    build();
    if (key) _enhancedSelects.set(key, build);
}

/* Синхронизирует метку кастомного dropdown с текущим .value нативного
   селекта (например, после программного reset фильтров). */
function syncEnhancedSelect(selectOrId) {
    const select = typeof selectOrId === 'string' ? document.getElementById(selectOrId) : selectOrId;
    if (!select) return;
    const build = _enhancedSelects.get(select.id || select.name);
    if (build) build();
}

// Минималистичные монохромные SVG-иконки (вместо эмодзи)
const ICON_CLIP = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>';
const ICON_FILE = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
const ICON_WALLET = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12V7H5a2 2 0 0 1 0-4h14v4"/><path d="M3 5v14a2 2 0 0 0 2 2h16v-5"/><path d="M18 12a2 2 0 0 0 0 4h4v-4h-4z"/></svg>';
const ICON_CALENDAR = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="18" rx="2" ry="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/></svg>';
const ICON_COMMENT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>';
const ICON_BOX = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/></svg>';
const ICON_TRUCK = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="1" y="3" width="15" height="13"/><polygon points="16 8 20 8 23 11 23 16 16 16 16 8"/><circle cx="5.5" cy="18.5" r="2.5"/><circle cx="18.5" cy="18.5" r="2.5"/></svg>';
const ICON_CHECK = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>';
const ICON_CLOCK = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>';
const ICON_CROSS = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>';
const ICON_INFO = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>';
const ICON_ALERT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>';
const ICON_DOWNLOAD = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>';
const ICON_TRASH = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>';
const ICON_SUN = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/></svg>';
const ICON_MOON = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';
const ICON_PLUS = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>';
const ICON_ARROW_LEFT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>';
const ICON_FILTER = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/></svg>';
const ICON_CHEVRON_DOWN = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>';
const ICON_CHEVRON_UP = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 15 12 9 18 15"/></svg>';
const ICON_CHEVRON_LEFT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="15 18 9 12 15 6"/></svg>';
const ICON_CHEVRON_RIGHT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>';
const ICON_BOARD = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="18" rx="1"/><rect x="14" y="3" width="7" height="11" rx="1"/></svg>';
const ICON_LIST = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="9" y1="6" x2="21" y2="6"/><line x1="9" y1="12" x2="21" y2="12"/><line x1="9" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1"/><circle cx="4" cy="12" r="1"/><circle cx="4" cy="18" r="1"/></svg>';
const ICON_DENSITY_DETAILED = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="8" rx="1"/><rect x="3" y="15" width="18" height="6" rx="1"/></svg>';
const ICON_DENSITY_COMPACT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>';
const ICON_CARD = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><line x1="3" y1="10" x2="21" y2="10"/></svg>';
const ICON_CLIENT = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>';
const ICON_ELLIPSIS = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="5" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="12" cy="19" r="1.5"/></svg>';
const ICON_PENCIL = '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.12 2.12 0 1 1 3 3L12 15l-4 1 1-4z"/></svg>';

// === СОРТИРОВКА ТАБЛИЦ ===
function sortRows(rows, key, dir) {
    return [...rows].sort((a, b) => {
        let av = a[key], bv = b[key];
        if (key === 'amount') {
            return ((parseFloat(av) || 0) - (parseFloat(bv) || 0)) * dir;
        }
        if (key === 'date') {
            const at = av ? new Date(av).getTime() : 0;
            const bt = bv ? new Date(bv).getTime() : 0;
            return (at - bt) * dir;
        }
        av = (av ?? '').toString().toLowerCase();
        bv = (bv ?? '').toString().toLowerCase();
        return av.localeCompare(bv, 'ru') * dir;
    });
}

// Навешивает сортировку на заголовки таблицы. onChange(key, dir) вызывается при клике.
//
// Доступность (аудит 26.11, I1): заголовок получает tabindex="0",
// role="columnheader" и aria-sort; Enter/Space сортируют так же, как клик,
// а aria-sort обновляется у всех сортируемых заголовков (активный —
// ascending/descending, остальные — none).
function setupSorting(tableId, onChange) {
    const ths = document.querySelectorAll(`#${tableId} thead th.sortable`);
    const sortState = (th) => th.classList.contains('sort-desc') ? 'descending'
                          : th.classList.contains('sort-asc') ? 'ascending' : 'none';
    ths.forEach(th => {
        th.setAttribute('tabindex', '0');
        th.setAttribute('role', 'columnheader');
        th.setAttribute('aria-sort', sortState(th));
    });
    const applySort = (th) => {
        const dir = th.classList.contains('sort-asc') ? -1 : 1;
        ths.forEach(t => {
            t.classList.remove('sort-asc', 'sort-desc');
            t.setAttribute('aria-sort', 'none');
        });
        th.classList.add(dir === 1 ? 'sort-asc' : 'sort-desc');
        th.setAttribute('aria-sort', dir === 1 ? 'ascending' : 'descending');
        onChange(th.dataset.sort, dir);
    };
    ths.forEach(th => {
        th.addEventListener('click', () => applySort(th));
        th.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ' || e.key === 'Spacebar') {
                e.preventDefault();
                applySort(th);
            }
        });
    });
}

// Варианты для статуса печати — используются в нескольких местах
const PRINT_OPTIONS = [
    { value: 'Печать', label: 'Печать' },
    { value: 'Доверенность', label: 'Доверенность' },
    { value: 'БН', label: 'Безнал (БН)' }
];

const MONTH_NAMES = ['Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
                     'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'];

// Ключ месяца ('YYYY-MM') из ISO-даты или 'YYYY-MM-DD'. Пусто → 'none'.
function monthKeyOf(dateStr) {
    if (!dateStr) return 'none';
    const m = String(dateStr).match(/^(\d{4})-(\d{2})/);
    return m ? `${m[1]}-${m[2]}` : 'none';
}

function monthLabelOf(key) {
    if (key === 'none') return 'Без даты';
    const [y, mo] = key.split('-');
    return `${MONTH_NAMES[parseInt(mo, 10) - 1]} ${y}`;
}

/**
 * Строит дропдаун-фильтр по месяцам и монтирует его в контейнер mountId.
 * dateGetter(row) возвращает дату, по которой группируем.
 */
function buildMonthFilter(mountId, rows, dateGetter, selected, onChange) {
    const mount = document.getElementById(mountId);
    if (!mount) return;

    const keys = [...new Set(rows.map(r => monthKeyOf(dateGetter(r))))];
    // По убыванию (свежие сверху), 'none' — в конец
    keys.sort((a, b) => (a === 'none') - (b === 'none') || (a < b ? 1 : -1));

    const options = [{ value: 'all', label: 'Все месяцы' },
                     ...keys.map(k => ({ value: k, label: monthLabelOf(k) }))];

    mount.innerHTML = '';
    mount.appendChild(createDropdown({ options, value: selected || 'all', onChange }));
}

/**
 * Простой клиентский поиск: показывает только строки таблицы,
 * текст которых содержит введённую подстроку (без учёта регистра).
 */
function filterTableRows(tableId, query) {
    const q = (query || '').trim().toLowerCase();
    const rows = document.querySelectorAll(`#${tableId} tbody tr`);
    rows.forEach(row => {
        // Берём текст + значения инпутов внутри строки
        let text = row.textContent.toLowerCase();
        row.querySelectorAll('input[type="text"], input[type="search"]').forEach(inp => {
            text += ' ' + inp.value.toLowerCase();
        });
        row.style.display = (!q || text.includes(q)) ? '' : 'none';
    });
}

/**
 * Подписка поля поиска на таблицу с задержкой.
 *
 * Раньше каждая из четырёх таблиц вешала обработчик самостоятельно и без
 * задержки: filterTableRows обходит все строки и читает textContent, то есть
 * на каждое нажатие клавиши браузер делает полный проход по таблице с
 * принудительным пересчётом раскладки. На нескольких сотнях строк ввод
 * начинал заметно отставать от клавиатуры.
 *
 * @param {string} inputId   id поля поиска
 * @param {string} tableId   id таблицы
 * @param {number} delay     задержка в мс
 * @param {function|null} onSearch  опциональный колбэк вместо filterTableRows
 */
function bindTableSearch(inputId, tableId, delay = 200, onSearch = null) {
    const input = document.getElementById(inputId);
    if (!input) return;
    let timer = null;
    input.addEventListener('input', (e) => {
        const value = e.target.value;
        clearTimeout(timer);
        timer = setTimeout(() => {
            if (typeof onSearch === 'function') {
                onSearch(value);
            } else {
                filterTableRows(tableId, value);
            }
        }, delay);
    });
}

/**
 * Обновить счётчик «Найдено: N» рядом с полем поиска.
 *
 * @param {string} inputId  id поля поиска (ожидается span с id "{inputId}-count")
 * @param {number} count    количество найденных записей
 * @param {number} total    общее количество записей (для скрытия при полном отсутствии)
 */
function updateSearchCount(inputId, count, total) {
    const countEl = document.getElementById(inputId + '-count');
    if (!countEl) return;
    if (total === 0) {
        countEl.textContent = '';
        countEl.classList.add('hidden');
    } else {
        countEl.textContent = `Найдено: ${count}`;
        countEl.classList.remove('hidden');
    }
}

/**
 * Отрисовать пагинацию для таблицы.
 *
 * @param {string} containerId  id контейнера пагинации
 * @param {number} currentPage  текущая страница (1-based)
 * @param {number} totalPages   общее число страниц
 * @param {function} onChange   callback(page)
 */
function renderTablePagination(containerId, currentPage, totalPages, onChange) {
    const container = document.getElementById(containerId);
    if (!container) return;
    container.innerHTML = '';

    if (totalPages <= 1) return;

    const frag = document.createDocumentFragment();

    const info = document.createElement('span');
    info.className = 'pagination-info';
    info.textContent = `Показано ${currentPage} из ${totalPages}`;
    frag.appendChild(info);

    if (currentPage > 1) {
        const prev = document.createElement('button');
        prev.type = 'button';
        prev.className = 'pagination-btn';
        prev.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="19" y1="12" x2="5" y2="12"/><polyline points="12 19 5 12 12 5"/></svg>';
        prev.setAttribute('aria-label', 'Назад');
        prev.title = 'Назад';
        prev.onclick = () => onChange(currentPage - 1);
        frag.appendChild(prev);
    }

    for (let p = 1; p <= totalPages; p++) {
        if (totalPages > 7 && Math.abs(p - currentPage) > 2 && p !== 1 && p !== totalPages) {
            if (p === currentPage - 3 || p === currentPage + 3) {
                const dots = document.createElement('span');
                dots.className = 'pagination-dots';
                dots.textContent = '…';
                frag.appendChild(dots);
            }
            continue;
        }
        const pg = document.createElement('button');
        pg.type = 'button';
        pg.className = 'pagination-btn' + (p === currentPage ? ' pagination-active' : '');
        pg.textContent = p;
        pg.setAttribute('aria-label', `Страница ${p}`);
        pg.title = `Перейти на страницу ${p}`;
        pg.onclick = () => onChange(p);
        frag.appendChild(pg);
    }

    if (currentPage < totalPages) {
        const next = document.createElement('button');
        next.type = 'button';
        next.className = 'pagination-btn';
        next.innerHTML = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/></svg>';
        next.setAttribute('aria-label', 'Вперёд');
        next.title = 'Вперёд';
        next.onclick = () => onChange(currentPage + 1);
        frag.appendChild(next);
    }

    container.appendChild(frag);
}

/**
 * Индикатор тени справа у горизонтально прокручиваемой таблицы.
 */
function setupTableScrollShadow(pageId) {
    const page = document.getElementById(pageId);
    if (!page) return;
    const container = page.querySelector('.table-container');
    if (!container) return;
    const update = () => container.classList.toggle('is-scrolled', container.scrollLeft + container.clientWidth < container.scrollWidth - 1);
    container.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    update();
}

/**
 * Фильтр карточек на канбан-доске по всем полям.
 */
function filterKanbanCards(query) {
    const q = (query || '').trim().toLowerCase();
    document.querySelectorAll('#kanban-board .kanban-card').forEach(card => {
        const title = (card.querySelector('.card-title')?.textContent || '').toLowerCase();
        const tags = Array.from(card.querySelectorAll('.card-tag')).map(t => t.textContent.toLowerCase()).join(' ');
        const manager = (card.querySelector('.card-manager')?.textContent || '').toLowerCase();
        const store = (card.querySelector('.store-badge')?.textContent || '').toLowerCase();
        const amount = (card.querySelector('.card-amount')?.textContent || '').toLowerCase();
        const allText = card.textContent.toLowerCase();
        card.style.display = (!q || title.includes(q) || tags.includes(q) || manager.includes(q)
            || store.includes(q) || amount.includes(q) || allText.includes(q)) ? '' : 'none';
    });
}

/**
 * Превращает массив транзакций в CSV и инициирует скачивание.
 */
function exportTransactionsToCsv(rows, fileName) {
    if (!rows || !rows.length) {
        showToast('Нечего экспортировать — список пуст.', 'info');
        return;
    }

    const headers = ['Дата', 'Название', 'Сумма (BYN)', 'Магазин', '№ накладной',
                     'Дата накладной', 'Печать/доверенность', 'Примечание'];

    const escapeCsv = (val) => {
        const s = (val === null || val === undefined) ? '' : String(val);
        // Экранируем кавычки и оборачиваем поле, если есть спецсимволы
        if (/[";\n]/.test(s)) return '"' + s.replace(/"/g, '""') + '"';
        return s;
    };

    const lines = [headers.join(';')];
    rows.forEach(t => {
        const dateStr = t.date ? new Date(t.date).toLocaleDateString('ru-RU') : '';
        lines.push([
            dateStr, t.company_name, t.amount || 0, t.store_location || '',
            t.invoice_number || '', t.invoice_date || '', t.print_status || '', t.note || ''
        ].map(escapeCsv).join(';'));
    });

    // BOM, чтобы Excel корректно открыл кириллицу в UTF-8
    const blob = new Blob(['﻿' + lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = fileName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
}

// Подсчёт суммы для футера таблицы
function sumAmount(rows) {
    return (rows || []).reduce((acc, t) => acc + (parseFloat(t.amount) || 0), 0);
}

function formatMoney(value) {
    return (value || 0).toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function formatMoneyBYN(value) {
    return `${formatMoney(value)} BYN`;
}

/**
 * Единый компонент Alert для ошибок и предупреждений.
 * Возвращает DOM-элемент.
 */
function renderAlert({ type = 'error', title, message, onRetry }) {
    const el = document.createElement('div');
    el.className = `alert alert-${type}`;
    const ICONS = {
        error: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>',
        warning: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
        success: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg>',
        info: '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/></svg>'
    };
    const iconSvg = ICONS[type] || ICONS.error;
    el.innerHTML = `
        <div class="alert-icon">${iconSvg}</div>
        <div class="alert-content">
            ${title ? `<div class="alert-title">${escapeHtml(title)}</div>` : ''}
            <div class="alert-message">${escapeHtml(message || '')}</div>
        </div>
    `;
    if (typeof onRetry === 'function') {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'alert-retry btn-secondary btn-sm';
        btn.textContent = 'Повторить';
        btn.onclick = onRetry;
        el.appendChild(btn);
    }
    return el;
}

/**
 * Единый компонент EmptyState.
 * Возвращает DOM-элемент.
 */
function renderEmptyState({ icon, title, description, action }) {
    const el = document.createElement('div');
    el.className = 'empty-state';
    el.innerHTML = `
        ${icon ? `<div class="empty-state-icon">${icon}</div>` : ''}
        <div class="empty-state-title">${escapeHtml(title)}</div>
        ${description ? `<div class="empty-state-desc">${escapeHtml(description)}</div>` : ''}
    `;
    if (action && typeof action.onClick === 'function') {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn-primary btn-sm';
        btn.textContent = action.text || 'Добавить';
        btn.onclick = action.onClick;
        el.appendChild(btn);
    }
    return el;
}

/**
 * Разобрать сумму, введённую человеком.
 * Принимает «1 744,49», «1744.49», «1 744,49 BYN» — возвращает число
 * или null, если распознать не удалось.
 */
// Фикс аудита 10.09: YYYY-MM-DD по ЛОКАЛЬНЫМ часам. toISOString() давал
// вчерашнюю дату в первую полночь (UTC+3) — предзаполненная дата выписки
// накладной оказывалась вчерашней.
function localDateISO(d) {
    const pad = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function parseMoney(value) {
    if (value === null || value === undefined) return null;
    const raw = String(value)
        .replace(/\u00a0/g, '')      // неразрывный пробел из toLocaleString
        .replace(/\s/g, '')
        .replace(/[^\d.,-]/g, '')    // отбрасываем BYN и прочие буквы
        .replace(',', '.');
    if (raw === '' || raw === '.' || raw === '-') return null;
    const num = parseFloat(raw);
    if (!isFinite(num)) return null;
    return Math.round(num * 100) / 100;
}

// === THEME TOGGLE ===
(function initTheme() {
    const toggle = document.getElementById('theme-toggle');
    if (!toggle) return;
    function setThemeIcon() {
        const isDark = document.documentElement.getAttribute('data-theme') === 'dark';
        toggle.innerHTML = isDark ? ICON_MOON : ICON_SUN;
        toggle.title = isDark ? 'Светлая тема' : 'Тёмная тема';
    }
    setThemeIcon();
    toggle.addEventListener('click', () => {
        const dark = document.documentElement.getAttribute('data-theme') === 'dark';
        if (dark) {
            document.documentElement.removeAttribute('data-theme');
            try { localStorage.setItem('crm_theme', 'light'); } catch(e) {}
        } else {
            document.documentElement.setAttribute('data-theme', 'dark');
            try { localStorage.setItem('crm_theme', 'dark'); } catch(e) {}
        }
        setThemeIcon();
        // UI Audit (2026-08-09, C.3): после смены темы перерендерим Chart.js
        // с новыми цветами из CSS-переменных. Событие themeChanged
        // ловится в dashboard.js.
        document.dispatchEvent(new CustomEvent('crm:theme-changed', { detail: { dark: !dark } }));
    });
})();

// === LIQUID GLASS MODE ===
// Стеклянный интерфейс включён по умолчанию (ранняя инициализация в <head>).
// Переключатель — чекбокс «Liquid Glass» в Настройках → Профиль (SPA).
// Выключение сохраняется в localStorage и уважается при загрузке.
(function initGlass() {
    const toggle = document.getElementById('glass-mode-toggle');
    if (!toggle) return;
    function syncGlass() {
        const on = document.documentElement.getAttribute('data-glass') === 'on';
        toggle.checked = on;
    }
    syncGlass();
    toggle.addEventListener('change', () => {
        if (toggle.checked) {
            document.documentElement.setAttribute('data-glass', 'on');
            try { localStorage.setItem('crm_glass', 'on'); } catch(e) {}
        } else {
            document.documentElement.removeAttribute('data-glass');
            try { localStorage.setItem('crm_glass', 'off'); } catch(e) {}
        }
    });
})();

// === COMPACT MODE ===
(function initCompact() {
    const toggle = document.getElementById('compact-toggle');
    if (!toggle) return;
    const isCompact = document.body.classList.contains('compact-mode');
    toggle.classList.toggle('active', isCompact);
    toggle.addEventListener('click', () => {
        document.body.classList.toggle('compact-mode');
        const active = document.body.classList.contains('compact-mode');
        try { localStorage.setItem('crm_compact', active); } catch(e) {}
        toggle.classList.toggle('active', active);
    });
})();

// === FINANCE SECTION TABS (Оплаты / Списание / Документы) ===
(function initFinanceTabs() {
    const tabsWrap = document.getElementById('finance-tabs');
    if (!tabsWrap) return;
    const tabs = tabsWrap.querySelectorAll('.settings-tab');
    const panels = document.querySelectorAll('.finance-panel');
    const FINANCE_TABS = ['payments', 'writeoffs', 'documents', 'control'];

    function loaderFor(key) {
        if (key === 'payments') return typeof loadPaymentsTable === 'function' ? loadPaymentsTable : null;
        if (key === 'writeoffs') return typeof loadWriteoffsBoard === 'function' ? loadWriteoffsBoard : null;
        if (key === 'documents') return typeof loadDocumentsTable === 'function' ? loadDocumentsTable : null;
        if (key === 'control') return typeof loadControlBoard === 'function' ? loadControlBoard : null;
        return null;
    }

    function activateTab(key, loadData) {
        tabs.forEach(t => {
            const on = t.getAttribute('data-finance-tab') === key;
            t.classList.toggle('active', on);
            t.setAttribute('aria-selected', on ? 'true' : 'false');
            // Roving tabindex (аудит доступности 26.11, I8): в табуляции
            // только активная вкладка, остальные достигаются стрелками.
            t.setAttribute('tabindex', on ? '0' : '-1');
        });
        panels.forEach(p => p.classList.toggle('active', p.id === 'page-' + key));
        // Тулбары переехали в .finance-header (одна строка с табами) —
        // показываем только инструменты активной вкладки.
        document.querySelectorAll('.finance-toolbar').forEach(tb => {
            tb.classList.toggle('active', tb.getAttribute('data-panel') === key);
        });
        try { localStorage.setItem('crm_finance_tab', key); } catch (e) {}
        const fn = loadData && loaderFor(key);
        if (fn) fn();
    }

    tabs.forEach(t => {
        t.addEventListener('click', () => activateTab(t.getAttribute('data-finance-tab'), true));
    });

    // Стрелки по вкладкам (аудит доступности 26.11, I8). Enter/Space
    // активируют кнопку нативно, поэтому перехватываем только стрелки
    // и Home/End.
    tabsWrap.addEventListener('keydown', (e) => {
        const list = [...tabs];
        const idx = list.indexOf(document.activeElement);
        if (idx < 0) return;
        let next = null;
        if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = (idx + 1) % list.length;
        else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = (idx - 1 + list.length) % list.length;
        else if (e.key === 'Home') next = 0;
        else if (e.key === 'End') next = list.length - 1;
        if (next === null) return;
        e.preventDefault();
        const target = list[next];
        target.focus();
        activateTab(target.getAttribute('data-finance-tab'), true);
    });

    // Клик по «Финансы» в меню — загрузить данные активной вкладки
    const financeBtn = document.querySelector('[data-target="page-finance"]');
    if (financeBtn) financeBtn.addEventListener('click', () => {
        let key = null;
        try { key = localStorage.getItem('crm_finance_tab'); } catch (e) {}
        activateTab(FINANCE_TABS.includes(key) ? key : 'payments', true);
    });

    let savedTab = null;
    try { savedTab = localStorage.getItem('crm_finance_tab'); } catch (e) {}
    if (FINANCE_TABS.includes(savedTab)) activateTab(savedTab, false);
})();

// === COMMAND PALETTE ===
//
// Доступность (аудит 26.11, I6/N1/N10): палитра — комбобокс со списком
// результатов (role="combobox" + role="listbox"), пункты — role="option"
// с уникальным id и aria-selected, активный пункт указан в
// aria-activedescendant. Стрелки переключают активный пункт, Enter открывает
// ИМЕННО его (а не первый). Фокус после закрытия возвращается на элемент,
// который был в фокусе до открытия. Ловушка фокуса и Esc — в ui-polish.js.
(function initCommandPalette() {
    const overlay = document.getElementById('cmd-palette-overlay');
    const input = document.getElementById('cmd-palette-input');
    const results = document.getElementById('cmd-palette-results');
    if (!overlay || !input || !results) return;

    // Семантика комбобокса со списком
    results.setAttribute('role', 'listbox');
    results.setAttribute('aria-label', 'Результаты поиска');
    input.setAttribute('role', 'combobox');
    input.setAttribute('aria-expanded', 'false');
    input.setAttribute('aria-controls', results.id);
    input.setAttribute('aria-autocomplete', 'list');

    let allCards = [];
    let allClients = [];
    let loaded = false;
    let itemSeq = 0;
    let activeIndex = -1;

    const PAGES = [
        { id: 'page-kanban', label: 'Канбан-доска', icon: ICON_BOARD },
        { id: 'page-tasks', label: 'Задачи', icon: ICON_BOX },
        { id: 'page-finance', label: 'Финансы (оплаты, списание, документы)', icon: ICON_LIST },
        // Фикс аудита 10.09: было page-counterparties — такой страницы в
        // разметке нет, пункт палитры и выбор клиента ничего не делали.
        { id: 'page-clients', label: 'Контрагенты', icon: ICON_CLIENT },
        { id: 'page-dashboard', label: 'Дашборд', icon: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 20V10"/><path d="M12 20V4"/><path d="M6 20v-6"/></svg>' },
    ];

    async function ensureData() {
        if (loaded) return;
        try {
            [allCards, allClients] = await Promise.all([
                apiFetch('/kanban/cards').catch(() => []),
                apiFetch('/clients').catch(() => [])
            ]);
        } catch(e) {}
        loaded = true;
    }

    function open() {
        // Инициатор — вернём на него фокус после закрытия (N1).
        const prev = document.activeElement;
        overlay._focusInitiator = (prev && prev !== document.body) ? prev : null;
        overlay.classList.remove('hidden');
        input.setAttribute('aria-expanded', 'true');
        requestAnimationFrame(() => {
            overlay.classList.add('show');
            input.value = '';
            input.focus();
            renderResults('');
        });
    }

    function close() {
        overlay.classList.remove('show');
        input.setAttribute('aria-expanded', 'false');
        setTimeout(() => overlay.classList.add('hidden'), 150);
    }
    // Закрытие по Esc вызывает ui-polish.js (общая реализация для оверлеев).
    window.crmCmdPaletteClose = close;

    // Активный пункт списка (для aria-activedescendant и Enter)
    function paletteItems() {
        return [].slice.call(results.querySelectorAll('.cmd-palette-item'));
    }

    function setActive(idx) {
        const list = paletteItems();
        if (!list.length) {
            activeIndex = -1;
            input.removeAttribute('aria-activedescendant');
            return;
        }
        activeIndex = Math.max(0, Math.min(idx, list.length - 1));
        list.forEach((el, i) => el.setAttribute('aria-selected', i === activeIndex ? 'true' : 'false'));
        const act = list[activeIndex];
        input.setAttribute('aria-activedescendant', act.id);
        if (act.scrollIntoView) act.scrollIntoView({ block: 'nearest' });
    }

    function renderResults(query) {
        const q = query.toLowerCase().trim();
        let html = '';

        const itemHtml = (type, id, icon, label, hint) => {
            const itemId = 'cmd-item-' + (++itemSeq);
            return `<div class="cmd-palette-item" role="option" id="${itemId}" aria-selected="false" data-type="${type}" data-id="${id}">
                    <span class="cmd-palette-item-icon">${icon}</span>
                    <span class="cmd-palette-item-label">${escapeHtml(label)}</span>
                    ${hint ? `<span class="cmd-palette-item-hint">${escapeHtml(hint)}</span>` : ''}
                </div>`;
        };
        // Группы результатов — role="group": так список остаётся валидным
        // listbox (внутри только group и option), а подпись видна и на экране.
        const groupOpen = (label) => `<div role="group" aria-label="${label}"><div class="cmd-palette-group-label" aria-hidden="true">${label}</div>`;
        const groupClose = '</div>';

        const matchedPages = PAGES.filter(p => !q || p.label.toLowerCase().includes(q));
        if (matchedPages.length) {
            html += groupOpen('Страницы');
            matchedPages.forEach(p => {
                html += itemHtml('page', p.id, p.icon, p.label);
            });
            html += groupClose;
        }

        if (q.length >= 1) {
            const matchedCards = allCards.filter(c => c.title.toLowerCase().includes(q)).slice(0, 8);
            if (matchedCards.length) {
                html += groupOpen('Сделки');
                matchedCards.forEach(c => {
                    html += itemHtml('card', c.id, ICON_CARD, c.title, (c.total_amount || 0) + ' BYN');
                });
                html += groupClose;
            }

            const matchedClients = allClients.filter(c => c.name.toLowerCase().includes(q) || (c.unp && c.unp.includes(q))).slice(0, 5);
            if (matchedClients.length) {
                html += groupOpen('Клиенты');
                matchedClients.forEach(c => {
                    html += itemHtml('client', c.id, ICON_CLIENT, c.name, c.unp || '');
                });
                html += groupClose;
            }
        }

        if (!html) {
            html = '<div class="cmd-palette-empty">Ничего не найдено</div>';
        }

        results.innerHTML = html;

        results.querySelectorAll('.cmd-palette-item').forEach(item => {
            item.addEventListener('click', () => {
                const type = item.dataset.type;
                const id = item.dataset.id;
                close();
                if (type === 'page') {
                    const navBtn = document.querySelector(`[data-target="${id}"]`);
                    if (navBtn) navBtn.click();
                } else if (type === 'card') {
                    openCardModal(parseInt(id));
                } else if (type === 'client') {
                    const navBtn = document.querySelector('[data-target="page-clients"]');
                    if (navBtn) navBtn.click();
                }
            });
        });

        // Активным по умолчанию становится первый результат
        setActive(0);
    }

    document.addEventListener('keydown', (e) => {
        if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
            e.preventDefault();
            if (overlay.classList.contains('hidden')) {
                ensureData().then(open);
            } else {
                close();
            }
        }
    });

    overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
    input.addEventListener('input', (e) => renderResults(e.target.value));
    input.addEventListener('keydown', (e) => {
        const list = paletteItems();
        if (e.key === 'ArrowDown') {
            e.preventDefault();
            setActive(activeIndex < 0 ? 0 : activeIndex + 1);
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            setActive(activeIndex <= 0 ? 0 : activeIndex - 1);
        } else if (e.key === 'Enter') {
            e.preventDefault();
            // Открываем АКТИВНЫЙ пункт, а не всегда первый (N10).
            const target = (activeIndex >= 0 ? list[activeIndex] : null) || list[0];
            if (target) target.click();
        }
        // Esc закрывает палитру — общий обработчик в ui-polish.js.
    });
})();
