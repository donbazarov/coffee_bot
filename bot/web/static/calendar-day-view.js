/* АЛЬТЕРНАТИВНОЕ КАЛЕНДАРНОЕ ПРЕДСТАВЛЕНИЕ ГРАФИКА («Календарь»).
 *
 * Показывает смены относительно дней (а не бариста) с масштабированием
 * между режимами: Месяц ↔ Неделя ↔ День (плавающая кнопка режимов над доком,
 * Ctrl+wheel, pinch-to-zoom на тач-экранах, клавиатура +/- и клик по дню).
 *
 * В ячейке дня:
 *   • анонсы из модуля «Анонсы» (кроме системных `swap` и `schedule`) —
 *     берут цвет своей категории;
 *   • сотрудники, сгруппированные по точкам и отсортированные по времени
 *     начала смены — берут цвет точки. В режиме «Месяц» показываются аватарки.
 *
 * Навигация по дням/неделям/месяцам поддерживает горизонтальный свайп
 * с плавными CSS-анимациями перехода и зума.
 *
 * Фильтр по точкам (`#calendar-point-filters`) общий для обоих представлений
 * («По бариста» и «Календарь»).
 */
(function () {
  'use strict';

  const VIEW_STORAGE = 'calendar-view-mode';
  const ZOOM_STORAGE = 'calendar-day-zoom';
  const ZOOM_LEVELS = ['month', 'week', 'day'];
  const EXCLUDED_CATEGORIES = new Set(['swap', 'schedule']);
  const ZOOM_COOLDOWN_MS = 320;
  const WHEEL_THRESHOLD = 35;
  const PINCH_IN_RATIO = 1.25;
  const PINCH_OUT_RATIO = 0.78;
  const SWIPE_EDGE_GUARD = 30;
  const SWIPE_LOCK_PX = 12;
  const SWIPE_DISTANCE_PX = 56;
  const SWIPE_FLICK_PX = 32;
  const SWIPE_FLICK_VELOCITY = 0.35;
  const SWIPE_RESISTANCE = 0.42;
  const MOBILE_QUERY = '(max-width: 760px)';
  const MONTH_MAX_AVATARS_MOBILE = 5;
  const MONTH_MAX_AVATARS_DESKTOP = 12;
  const SHORT_MONTHS = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
  const GENITIVE_MONTHS = [
    'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
    'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря',
  ];
  const FULL_WEEKDAYS = [
    'Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье',
  ];
  const SHORT_WEEKDAYS = ['ПН', 'ВТ', 'СР', 'ЧТ', 'ПТ', 'СБ', 'ВС'];

  let bridge = null;
  let configured = false;

  const state = {
    viewMode: 'matrix',
    zoom: 'month',
    pointFilter: 'all',
    focusedDate: new Date(),
    monthCache: new Map(),
    inFlight: new Map(),
    fabOpen: false,
    screenActive: false,
    pendingAnim: null,
    animOrigin: '50% 50%',
    lastZoomAt: 0,
    wheelDelta: 0,
    pinchStartDist: 0,
    pinchAnchorDate: null,
    pinchOrigin: '50% 50%',
    suppressClickUntil: 0,
  };

  function safeStorageGet(key) {
    try { return localStorage.getItem(key); } catch (error) { return null; }
  }

  function safeStorageSet(key, value) {
    try { localStorage.setItem(key, value); } catch (error) { /* приватный режим */ }
  }

  function isMobile() {
    return window.matchMedia(MOBILE_QUERY).matches;
  }

  function escapeHtml(value) {
    if (bridge?.escapeHtml) return bridge.escapeHtml(value);
    return String(value ?? '').replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[ch]);
  }

  function pad2(value) {
    return String(value).padStart(2, '0');
  }

  function toIsoDate(date) {
    if (bridge?.localDateString) return bridge.localDateString(date);
    return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  }

  function parseIsoDate(iso) {
    const parts = String(iso || '').slice(0, 10).split('-').map(Number);
    if (parts.length !== 3 || parts.some((n) => !Number.isFinite(n))) return new Date();
    return new Date(parts[0], parts[1] - 1, parts[2]);
  }

  function monthKey(year, month) {
    return `${year}-${pad2(month)}`;
  }

  function isoMonthKey(iso) {
    return String(iso || '').slice(0, 7);
  }

  function weekdayIndex(date) {
    return (date.getDay() + 6) % 7;
  }

  function addDays(date, days) {
    return new Date(date.getFullYear(), date.getMonth(), date.getDate() + days);
  }

  function startOfWeek(date) {
    return addDays(date, -weekdayIndex(date));
  }

  function shiftDurationLabel(startStr, endStr) {
    const s = String(startStr || '').split(':').map(Number);
    const e = String(endStr || '').split(':').map(Number);
    if (s.length < 2 || e.length < 2 || !Number.isFinite(s[0]) || !Number.isFinite(e[0])) return '';
    let mins = (e[0] * 60 + e[1]) - (s[0] * 60 + s[1]);
    if (mins <= 0) mins += 24 * 60;
    const hours = mins / 60;
    return Number.isInteger(hours) ? `${hours} ч` : `${hours.toFixed(1).replace('.', ',')} ч`;
  }

  function plural(n, one, few, many) {
    const abs = Math.abs(n) % 100;
    const last = abs % 10;
    if (abs > 10 && abs < 20) return many;
    if (last > 1 && last < 5) return few;
    if (last === 1) return one;
    return many;
  }

  function monthName(index) {
    return bridge?.monthNames?.[index] || [
      'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
      'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
    ][index] || '';
  }

  function touchDistance(touches) {
    const dx = touches[0].clientX - touches[1].clientX;
    const dy = touches[0].clientY - touches[1].clientY;
    return Math.hypot(dx, dy) || 1;
  }

  function computeOrigin(el, shell) {
    if (!el || !shell) return '50% 50%';
    const sr = shell.getBoundingClientRect();
    const er = el.getBoundingClientRect();
    if (!sr.width || !sr.height) return '50% 50%';
    const x = Math.max(0, Math.min(100, ((er.left + er.width / 2 - sr.left) / sr.width) * 100));
    const y = Math.max(0, Math.min(100, ((er.top + er.height / 2 - sr.top) / sr.height) * 100));
    return `${x.toFixed(1)}% ${y.toFixed(1)}%`;
  }

  function pointOrderMap() {
    const list = bridge?.getPointsList?.() || [];
    const map = new Map();
    list.forEach((pt, idx) => {
      if (pt && pt.code) map.set(bridge.pointCode(pt.code), idx);
    });
    return map;
  }

  function safePointCode(raw) {
    return bridge?.pointCode ? bridge.pointCode(raw) : String(raw || '').trim();
  }

  function safePointLabel(raw) {
    return bridge?.pointLabel ? bridge.pointLabel(raw) : String(raw || '').trim();
  }

  function safePointColor(raw) {
    return bridge?.pointColor ? bridge.pointColor(raw) : '';
  }

  function safePointTitle(raw) {
    const pt = bridge?.pointOf?.(raw);
    return pt ? (pt.title || pt.title_alias || pt.code) : safePointLabel(raw);
  }

  /* --- Фильтр по точкам (общий для матрицы и календаря) ---------------- */

  function renderPointFilters() {
    const container = document.querySelector('#calendar-point-filters');
    if (!container || !bridge) return;
    const points = bridge.getPointsList?.() || [];
    if (!points.length) {
      // До загрузки справочника точек не затираем чипы, уже отрендеренные Jinja.
      const existing = container.querySelectorAll('[data-cal-point]');
      if (existing.length) {
        existing.forEach((btn) => {
          const selected = btn.dataset.calPoint === state.pointFilter;
          btn.classList.toggle('is-selected', selected);
          btn.setAttribute('aria-pressed', String(selected));
        });
        return;
      }
    }
    if (state.pointFilter !== 'all' && !points.some((pt) => safePointCode(pt.code) === state.pointFilter)) {
      state.pointFilter = 'all';
    }
    const allBtn = `<button class="chip${state.pointFilter === 'all' ? ' is-selected' : ''}" type="button" data-cal-point="all" aria-pressed="${state.pointFilter === 'all'}">Все точки</button>`;
    const pointBtns = points.map((pt) => {
      const code = safePointCode(pt.code);
      const selected = state.pointFilter === code;
      const color = pt.color || '';
      const style = color ? ` style="--point-color:${escapeHtml(color)}"` : '';
      return `<button class="chip calendar-point-chip${selected ? ' is-selected' : ''}" type="button" data-cal-point="${escapeHtml(code)}"${style} aria-pressed="${selected}"><i class="point-swatch"${style} aria-hidden="true"></i>${escapeHtml(pt.title_alias || pt.code)}</button>`;
    }).join('');
    container.innerHTML = allBtn + pointBtns;
    window.NeftChipFade?.refresh?.();
  }

  function refreshPoints() {
    renderPointFilters();
    if (state.viewMode === 'calendar') render();
  }

  function setPointFilter(code) {
    const next = !code || code === 'all' ? 'all' : safePointCode(code);
    state.pointFilter = (next !== 'all' && state.pointFilter === next) ? 'all' : next;
    renderPointFilters();
    if (state.viewMode === 'calendar') {
      render();
    } else {
      bridge?.renderMatrix?.();
    }
  }

  function getPointFilter() {
    return state.pointFilter;
  }

  /* --- Кэш и догрузка соседних месяцев (для недели на стыке месяцев) ---- */

  function fetchMonth(year, month) {
    const key = monthKey(year, month);
    if (state.monthCache.has(key)) return Promise.resolve(state.monthCache.get(key));
    if (state.inFlight.has(key)) return state.inFlight.get(key);

    if (bridge?.readCache && bridge?.CACHE_KEY_CALENDAR) {
      try {
        const cached = bridge.readCache(`${bridge.CACHE_KEY_CALENDAR}:${year}-${month}`);
        if (cached && cached.year === year && cached.month === month) {
          state.monthCache.set(key, cached);
        }
      } catch (error) { /* повреждённый кэш игнорируем */ }
    }

    const request = bridge.api(`/api/calendar?year=${year}&month=${month}`)
      .then((data) => {
        if (data && data.year && data.month) {
          state.monthCache.set(monthKey(data.year, data.month), data);
          if (bridge?.syncCache && bridge?.CACHE_KEY_CALENDAR) {
            bridge.syncCache(`${bridge.CACHE_KEY_CALENDAR}:${data.year}-${data.month}`, data);
          }
        }
        return data;
      })
      .catch(() => state.monthCache.get(key) || null)
      .finally(() => {
        state.inFlight.delete(key);
      });

    state.inFlight.set(key, request);
    return request;
  }

  function ensureMonthsForDates(dates) {
    const needed = new Map();
    dates.forEach((d) => {
      const y = d.getFullYear();
      const m = d.getMonth() + 1;
      const key = monthKey(y, m);
      if (!state.monthCache.has(key)) needed.set(key, { y, m });
    });
    if (!needed.size) return;
    Promise.all(Array.from(needed.values()).map(({ y, m }) => fetchMonth(y, m)))
      .then(() => {
        if (state.viewMode === 'calendar') render();
      });
  }

  function invalidateCache() {
    state.monthCache.clear();
  }

  /* --- Сборка данных на один день --------------------------------------- */

  function dayItems(isoDate) {
    const mKey = isoMonthKey(isoDate);
    const monthData = state.monthCache.get(mKey);
    const pendingChanges = bridge?.getPendingChanges?.();
    const currentUserId = Number(monthData?.current_user_id || bridge?.getCalendarState?.()?.current_user_id || 0);
    const employeeById = new Map();
    (monthData?.employees || []).forEach((emp) => employeeById.set(Number(emp.id), emp));

    const byEmployee = new Map();
    (monthData?.shifts || []).forEach((shift) => {
      if (shift.date !== isoDate) return;
      const empId = Number(shift.employee_id || 0);
      if (empId) {
        const emp = employeeById.get(empId);
        byEmployee.set(empId, {
          ...shift,
          avatar_rev: emp?.avatar_rev || 0,
          isPending: false,
        });
      } else {
        byEmployee.set(`iiko:${shift.iiko_id}:${shift.start}`, { ...shift, avatar_rev: 0, isPending: false });
      }
    });

    if (pendingChanges && pendingChanges.size > 0) {
      pendingChanges.forEach((value, key) => {
        const sep = key.indexOf('|');
        if (sep < 0) return;
        const datePart = key.slice(sep + 1);
        if (datePart !== isoDate) return;
        const empId = Number(key.slice(0, sep));
        if (value === null) {
          byEmployee.delete(empId);
          return;
        }
        const existing = byEmployee.get(empId);
        const emp = employeeById.get(empId);
        byEmployee.set(empId, {
          id: existing?.id || '',
          date: isoDate,
          employee_id: empId,
          employee: existing?.employee || emp?.name || '—',
          avatar_rev: emp?.avatar_rev || existing?.avatar_rev || 0,
          start: value.start_time,
          end: value.end_time,
          point: value.point,
          own: empId === currentUserId,
          isPending: true,
        });
      });
    }

    const shifts = [];
    byEmployee.forEach((shift) => {
      const code = safePointCode(shift.point);
      if (state.pointFilter !== 'all' && code !== state.pointFilter) return;
      shifts.push({ ...shift, pointCode: code });
    });

    const orderMap = pointOrderMap();
    const groupsMap = new Map();
    shifts.forEach((shift) => {
      if (!groupsMap.has(shift.pointCode)) groupsMap.set(shift.pointCode, []);
      groupsMap.get(shift.pointCode).push(shift);
    });

    const pointGroups = Array.from(groupsMap.entries())
      .map(([code, items]) => {
        items.sort((a, b) => {
          const byStart = String(a.start || '').localeCompare(String(b.start || ''));
          if (byStart !== 0) return byStart;
          const byEnd = String(a.end || '').localeCompare(String(b.end || ''));
          if (byEnd !== 0) return byEnd;
          return String(a.employee || '').localeCompare(String(b.employee || ''), 'ru');
        });
        return {
          code,
          label: safePointLabel(code),
          title: safePointTitle(code),
          color: safePointColor(code),
          shifts: items,
        };
      })
      .sort((a, b) => {
        const oa = orderMap.has(a.code) ? orderMap.get(a.code) : 9999;
        const ob = orderMap.has(b.code) ? orderMap.get(b.code) : 9999;
        if (oa !== ob) return oa - ob;
        return a.label.localeCompare(b.label, 'ru');
      });

    const announcements = (monthData?.announcements || [])
      .filter((ann) => ann && ann.date === isoDate && !EXCLUDED_CATEGORIES.has(ann.category));
    const holidays = (monthData?.holidays || [])
      .filter((item) => item && item.date === isoDate);
    const isNonWorking = (monthData?.non_working_dates || []).includes(isoDate);
    const birthdays = (monthData?.birthdays || [])
      .filter((item) => item && item.date === isoDate);

    return {
      announcements,
      holidays,
      isNonWorking,
      birthdays,
      pointGroups,
      totalShifts: shifts.length,
    };
  }

  /* --- Рендер элементов и обёртки анимации ------------------------------ */

  function announcementIcon(ann) {
    return `<svg class="icon daycal-item-icon" aria-hidden="true"><use href="#${ann.pinned ? 'i-pin' : 'i-bell'}"></use></svg>`;
  }

  function styleVar(color) {
    return color ? ` style="--item-color:${escapeHtml(color)}"` : '';
  }

  function avatarInner(shift) {
    return bridge?.avatarMarkup
      ? bridge.avatarMarkup(shift.employee_id, shift.avatar_rev, shift.employee)
      : escapeHtml((shift.employee || '?').slice(0, 1).toUpperCase());
  }

  function wrapStage(html) {
    const anim = state.pendingAnim;
    const origin = state.animOrigin || '50% 50%';
    state.pendingAnim = null;
    state.animOrigin = '50% 50%';
    const animClass = anim ? ` is-anim-${anim}` : '';
    const originStyle = (anim === 'zoom-in' || anim === 'zoom-out')
      ? ` style="transform-origin:${escapeHtml(origin)}"`
      : '';
    return `<div class="daycal-stage${animClass}"${originStyle}>${html}</div>`;
  }

  /* --- Режим «Месяц» (аватарки по точкам + метки анонсов) --------------- */

  function renderMonthAvatar(shift, color) {
    const tip = `${shift.employee} · ${shift.start}–${shift.end} · ${safePointLabel(shift.pointCode)}`;
    const ownClass = shift.own ? ' is-own' : '';
    const pendingClass = shift.isPending ? ' is-pending' : '';
    return `<button type="button" class="daycal-month-avatar${ownClass}${pendingClass}"${styleVar(color)} data-open-employee="${shift.employee_id || ''}" data-cal-shift-date="${shift.date}" title="${escapeHtml(tip)}" aria-label="${escapeHtml(tip)}">${avatarInner(shift)}</button>`;
  }

  function renderMonthView(shell) {
    const year = state.focusedDate.getFullYear();
    const month = state.focusedDate.getMonth();
    const first = new Date(year, month, 1);
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const lead = weekdayIndex(first);
    const totalCells = Math.ceil((lead + daysInMonth) / 7) * 7;
    const gridStart = addDays(first, -lead);
    const todayIso = toIsoDate(new Date());
    const focusedIso = toIsoDate(state.focusedDate);
    const compactMobile = isMobile();
    const maxAvatars = compactMobile ? MONTH_MAX_AVATARS_MOBILE : MONTH_MAX_AVATARS_DESKTOP;

    const dates = [];
    for (let i = 0; i < totalCells; i += 1) dates.push(addDays(gridStart, i));
    ensureMonthsForDates(dates);

    const weekdays = SHORT_WEEKDAYS.map((label, idx) =>
      `<div class="daycal-weekday${idx >= 5 ? ' is-weekend' : ''}">${label}</div>`
    ).join('');

    let totalMonthHolidays = 0;
    let totalMonthBirthdays = 0;
    let totalMonthAnns = 0;

    const cellsHtml = dates.map((d) => {
      const iso = toIsoDate(d);
      const isOutside = d.getMonth() !== month;
      const isToday = iso === todayIso;
      const isFocused = iso === focusedIso && !isOutside;
      const isWeekend = weekdayIndex(d) >= 5;
      const { announcements, holidays, isNonWorking, birthdays } = dayItems(iso);
      const hasHoliday = holidays.length > 0;

      if (!isOutside) {
        totalMonthHolidays += holidays.filter((h) => h.is_holiday).length;
        totalMonthBirthdays += birthdays.length;
        totalMonthAnns += announcements.length;
      }

      const dayClasses = [
        'daycal-cell',
        isOutside ? 'is-outside' : '',
        isToday ? 'is-today' : '',
        isFocused ? 'is-focused' : '',
        isWeekend || isNonWorking ? 'is-weekend' : '',
        hasHoliday ? 'is-holiday' : '',
      ].filter(Boolean).join(' ');

      const items = [];
      holidays.forEach((h) => {
        items.push(`<span class="daycal-month-holiday" title="${escapeHtml(h.name)}">${escapeHtml(h.name)}</span>`);
      });
      birthdays.forEach((b) => {
        const bTitle = `День рождения: ${b.name}`;
        items.push(`<button type="button" class="daycal-month-birthday" data-open-employee="${b.employee_id}" title="${escapeHtml(bTitle)}"><svg class="icon daycal-item-icon" aria-hidden="true"><use href="#i-spark"></use></svg><span>ДР: ${escapeHtml(b.name)}</span></button>`);
      });
      announcements.forEach((ann) => {
        const titleText = `${ann.category_label || ann.category}${ann.time ? ` · ${ann.time}` : ''}: ${ann.title}`;
        items.push(`<button type="button" class="daycal-month-ann"${styleVar(ann.color)} data-open-announcement="${ann.id}" title="${escapeHtml(titleText)}">${announcementIcon(ann)}<span>${escapeHtml(ann.title)}</span></button>`);
      });

      const maxVisible = compactMobile ? 2 : 3;
      const visibleItems = items.slice(0, maxVisible);
      const hiddenCount = items.length - visibleItems.length;
      const moreHtml = hiddenCount > 0 ? `<span class="daycal-month-ann-more">+${hiddenCount}</span>` : '';
      const bodyHtml = visibleItems.length
        ? `<div class="daycal-month-anns">${visibleItems.join('')}${moreHtml}</div>`
        : '';

      const ariaParts = [`${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}`];
      if (hasHoliday) ariaParts.push(holidays.map((h) => h.name).join(', '));
      if (birthdays.length) ariaParts.push(`дней рождения: ${birthdays.length}`);
      if (announcements.length) ariaParts.push(`анонсов: ${announcements.length}`);
      return `<article class="${dayClasses}" data-cal-date="${iso}" aria-label="${escapeHtml(ariaParts.join(', '))}">
        <button type="button" class="daycal-cell-head" data-zoom-day="${iso}" aria-label="Открыть день ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}">
          <span class="daycal-cell-num">${d.getDate()}</span>
        </button>
        <div class="daycal-cell-body">${bodyHtml}</div>
      </article>`;
    }).join('');

    shell.innerHTML = wrapStage(`<div class="daycal-month-grid" role="grid" aria-label="Календарь на ${escapeHtml(monthName(month))} ${year}">
      ${weekdays}
      ${cellsHtml}
    </div>`);

    const summary = document.querySelector('#matrix-summary');
    if (summary) {
      const parts = [];
      if (totalMonthAnns) parts.push(`${totalMonthAnns} ${plural(totalMonthAnns, 'анонс', 'анонса', 'анонсов')}`);
      if (totalMonthHolidays) parts.push(`${totalMonthHolidays} ${plural(totalMonthHolidays, 'праздник', 'праздника', 'праздников')}`);
      if (totalMonthBirthdays) parts.push(`${totalMonthBirthdays} ${plural(totalMonthBirthdays, 'день рождения', 'дня рождения', 'дней рождения')}`);
      summary.textContent = parts.length ? parts.join(' · ') : 'Событий в месяце нет';
    }
    const title = document.querySelector('#calendar-month-title');
    if (title) title.textContent = `${monthName(month)} ${year}`;
  }

  /* --- Режим «Неделя» --------------------------------------------------- */

  function renderWeekView(shell) {
    const start = startOfWeek(state.focusedDate);
    const dates = [];
    for (let i = 0; i < 7; i += 1) dates.push(addDays(start, i));
    ensureMonthsForDates(dates);

    const todayIso = toIsoDate(new Date());
    let totalWeekShifts = 0;
    let totalWeekAnns = 0;

    const colsHtml = dates.map((d, idx) => {
      const iso = toIsoDate(d);
      const isToday = iso === todayIso;
      const isWeekend = idx >= 5;
      const { announcements, holidays, isNonWorking, birthdays, pointGroups, totalShifts } = dayItems(iso);
      const hasHoliday = holidays.length > 0;
      totalWeekShifts += totalShifts;
      totalWeekAnns += announcements.length;

      const weekEventItems = [
        ...holidays.map((h) => `
          <div class="daycal-week-holiday">
            <div class="daycal-week-ann-meta"><span>${h.is_holiday ? 'Праздник' : 'Выходной'}</span></div>
            <strong class="daycal-week-ann-title">${escapeHtml(h.name)}</strong>
          </div>`),
        ...birthdays.map((b) => `
          <button type="button" class="daycal-week-birthday" data-open-employee="${b.employee_id}">
            <div class="daycal-week-ann-meta">
              <svg class="icon daycal-item-icon" aria-hidden="true"><use href="#i-spark"></use></svg>
              <span>День рождения</span>
            </div>
            <strong class="daycal-week-ann-title">${escapeHtml(b.name)}</strong>
          </button>`),
        ...announcements.map((ann) => `
          <button type="button" class="daycal-week-ann"${styleVar(ann.color)} data-open-announcement="${ann.id}">
            <div class="daycal-week-ann-meta">
              ${announcementIcon(ann)}
              <span>${escapeHtml(ann.category_label || ann.category)}</span>
              ${ann.time ? `<span class="daycal-week-time">${escapeHtml(ann.time)}</span>` : ''}
            </div>
            <strong class="daycal-week-ann-title">${escapeHtml(ann.title)}</strong>
          </button>`),
      ];
      const annHtml = weekEventItems.length
        ? `<div class="daycal-week-section daycal-week-anns">${weekEventItems.join('')}</div>`
        : '';

      const groupsHtml = pointGroups.map((group) => {
        const ptStyle = group.color ? ` style="--point-color:${escapeHtml(group.color)}"` : '';
        const itemsHtml = group.shifts.map((shift) => {
          const ownClass = shift.own ? ' is-own' : '';
          const pendingClass = shift.isPending ? ' is-pending' : '';
          return `<button type="button" class="daycal-week-shift${ownClass}${pendingClass}"${styleVar(group.color)} data-open-employee="${shift.employee_id || ''}" data-cal-shift-date="${shift.date}">
            <span class="daycal-week-shift-time">${escapeHtml(shift.start)}–${escapeHtml(shift.end)}</span>
            <span class="daycal-week-shift-name">${escapeHtml(shift.employee)}</span>
          </button>`;
        }).join('');
        return `<div class="daycal-week-group">
          <div class="daycal-group-head"${ptStyle}>
            <i class="point-swatch"${ptStyle} aria-hidden="true"></i>
            <span>${escapeHtml(group.label)}</span>
            <small>${group.shifts.length}</small>
          </div>
          <div class="daycal-week-group-list">${itemsHtml}</div>
        </div>`;
      }).join('');

      const emptyHtml = (!announcements.length && !holidays.length && !birthdays.length && !pointGroups.length)
        ? '<p class="daycal-empty">Смен и событий нет</p>'
        : '';

      return `<article class="daycal-week-col${isToday ? ' is-today' : ''}${isWeekend || isNonWorking ? ' is-weekend' : ''}${hasHoliday ? ' is-holiday' : ''}" data-cal-date="${iso}">
        <button type="button" class="daycal-week-head" data-zoom-day="${iso}" aria-label="Открыть ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}">
          <span class="daycal-week-dow">${SHORT_WEEKDAYS[idx]}</span>
          <strong class="daycal-week-date">${d.getDate()} ${SHORT_MONTHS[d.getMonth()]}</strong>
          ${totalShifts > 0 ? `<span class="daycal-cell-count">${totalShifts}</span>` : ''}
        </button>
        <div class="daycal-week-body">${annHtml}${groupsHtml}${emptyHtml}</div>
      </article>`;
    }).join('');

    shell.innerHTML = wrapStage(`<div class="daycal-week-grid">${colsHtml}</div>`);

    const first = dates[0];
    const last = dates[6];
    const title = document.querySelector('#calendar-month-title');
    if (title) {
      if (first.getMonth() === last.getMonth()) {
        title.textContent = `${first.getDate()}–${last.getDate()} ${GENITIVE_MONTHS[first.getMonth()]} ${first.getFullYear()}`;
      } else if (first.getFullYear() === last.getFullYear()) {
        title.textContent = `${first.getDate()} ${SHORT_MONTHS[first.getMonth()]} – ${last.getDate()} ${SHORT_MONTHS[last.getMonth()]} ${last.getFullYear()}`;
      } else {
        title.textContent = `${first.getDate()} ${SHORT_MONTHS[first.getMonth()]} ${first.getFullYear()} – ${last.getDate()} ${SHORT_MONTHS[last.getMonth()]} ${last.getFullYear()}`;
      }
    }
    const summary = document.querySelector('#matrix-summary');
    if (summary) {
      const pointSuffix = state.pointFilter !== 'all' ? ` · ${safePointLabel(state.pointFilter)}` : '';
      const annPart = totalWeekAnns ? ` · ${totalWeekAnns} ${plural(totalWeekAnns, 'анонс', 'анонса', 'анонсов')}` : '';
      summary.textContent = `${totalWeekShifts} ${plural(totalWeekShifts, 'смена', 'смены', 'смен')}${annPart}${pointSuffix}`;
    }
  }

  /* --- Режим «День» ----------------------------------------------------- */

  function renderDayView(shell) {
    const d = state.focusedDate;
    const iso = toIsoDate(d);
    const weekStart = startOfWeek(d);
    const weekDates = [];
    for (let i = 0; i < 7; i += 1) weekDates.push(addDays(weekStart, i));
    ensureMonthsForDates(weekDates);

    const todayIso = toIsoDate(new Date());
    const { announcements, holidays, isNonWorking, birthdays, pointGroups, totalShifts } = dayItems(iso);

    const stripHtml = weekDates.map((wd, idx) => {
      const wIso = toIsoDate(wd);
      const info = dayItems(wIso);
      const active = wIso === iso;
      const isToday = wIso === todayIso;
      const hasEv = info.announcements.length > 0 || info.holidays.length > 0 || info.birthdays.length > 0;
      const hasHol = info.holidays.length > 0;
      const dots = `${info.totalShifts > 0 ? '<i class="daycal-strip-dot is-shift"></i>' : ''}${hasEv ? '<i class="daycal-strip-dot is-ann"></i>' : ''}`;
      return `<button type="button" class="daycal-strip-day${active ? ' is-selected' : ''}${isToday ? ' is-today' : ''}${idx >= 5 || info.isNonWorking ? ' is-weekend' : ''}${hasHol ? ' is-holiday' : ''}" data-select-day="${wIso}" aria-pressed="${active}">
        <span class="daycal-strip-dow">${SHORT_WEEKDAYS[idx]}</span>
        <strong class="daycal-strip-num">${wd.getDate()}</strong>
        <span class="daycal-strip-dots" aria-hidden="true">${dots}</span>
      </button>`;
    }).join('');

    const fullDow = FULL_WEEKDAYS[weekdayIndex(d)];
    const annPart = announcements.length ? `${announcements.length} ${plural(announcements.length, 'анонс', 'анонса', 'анонсов')}` : '';
    const bdayPart = birthdays.length ? `${birthdays.length} ${plural(birthdays.length, 'день рождения', 'дня рождения', 'дней рождения')}` : '';
    const holPart = holidays.length ? holidays.map((h) => h.name).join(', ') : '';
    const shiftPart = `${totalShifts} ${plural(totalShifts, 'смена', 'смены', 'смен')}`;
    const metaParts = [shiftPart, holPart, bdayPart, annPart, state.pointFilter !== 'all' ? safePointLabel(state.pointFilter) : ''].filter(Boolean);

    const dayEventCards = [
      ...holidays.map((h) => `
        <div class="daycal-day-holiday">
          <div class="daycal-day-ann-top">
            <span class="daycal-cat-badge is-holiday">${h.is_holiday ? 'Праздник' : 'Выходной'}</span>
          </div>
          <strong class="daycal-day-ann-title">${escapeHtml(h.name)}</strong>
        </div>`),
      ...birthdays.map((b) => `
        <button type="button" class="daycal-day-birthday" data-open-employee="${b.employee_id}">
          <div class="daycal-day-ann-top">
            <span class="daycal-cat-badge is-bday"><svg class="icon" aria-hidden="true"><use href="#i-spark"></use></svg>День рождения</span>
          </div>
          <strong class="daycal-day-ann-title">${escapeHtml(b.name)}</strong>
        </button>`),
      ...announcements.map((ann) => `
        <button type="button" class="daycal-day-ann"${styleVar(ann.color)} data-open-announcement="${ann.id}">
          <div class="daycal-day-ann-top">
            <span class="daycal-cat-badge"${styleVar(ann.color)}>${escapeHtml(ann.category_label || ann.category)}</span>
            ${ann.pinned ? `<span class="daycal-day-ann-flag"><svg class="icon" aria-hidden="true"><use href="#i-pin"></use></svg>Закреплён</span>` : ''}
            ${ann.time ? `<span class="daycal-day-ann-time">${escapeHtml(ann.time)}</span>` : ''}
          </div>
          <strong class="daycal-day-ann-title">${escapeHtml(ann.title)}</strong>
        </button>`),
    ];

    const annSection = dayEventCards.length
      ? `<section class="daycal-day-section">
          <p class="eyebrow">АНОНСЫ И СОБЫТИЯ</p>
          <div class="daycal-day-announcements">${dayEventCards.join('')}</div>
        </section>`
      : '';

    const pointsSection = pointGroups.length
      ? `<section class="daycal-day-section">
          <p class="eyebrow">СМЕНЫ ПО ТОЧКАМ</p>
          <div class="daycal-day-points">
            ${pointGroups.map((group) => {
              const ptStyle = group.color ? ` style="--point-color:${escapeHtml(group.color)}"` : '';
              const rowsHtml = group.shifts.map((shift) => {
                const dur = shiftDurationLabel(shift.start, shift.end);
                const ownClass = shift.own ? ' is-own' : '';
                const pendingClass = shift.isPending ? ' is-pending' : '';
                return `<button type="button" class="daycal-shift-row${ownClass}${pendingClass}" data-open-employee="${shift.employee_id || ''}" data-cal-shift-date="${shift.date}">
                  <span class="daycal-shift-avatar">${avatarInner(shift)}</span>
                  <span class="daycal-shift-main">
                    <strong>${escapeHtml(shift.employee)}${shift.own ? '<span class="daycal-own-badge">Вы</span>' : ''}</strong>
                    <small>${shift.isPending ? 'Черновик · ' : ''}${escapeHtml(group.label)}</small>
                  </span>
                  <span class="daycal-shift-times">
                    <strong>${escapeHtml(shift.start)}–${escapeHtml(shift.end)}</strong>
                    ${dur ? `<small>${escapeHtml(dur)}</small>` : ''}
                  </span>
                </button>`;
              }).join('');
              return `<article class="daycal-point-card"${ptStyle}>
                <header class="daycal-point-card-head">
                  <div>
                    <i class="point-swatch"${ptStyle} aria-hidden="true"></i>
                    <h3>${escapeHtml(group.title || group.label)}</h3>
                  </div>
                  <span class="daycal-point-count">${group.shifts.length}</span>
                </header>
                <div class="daycal-shift-list">${rowsHtml}</div>
              </article>`;
            }).join('')}
          </div>
        </section>`
      : '';

    const emptyHtml = (!announcements.length && !holidays.length && !birthdays.length && !pointGroups.length)
      ? `<p class="empty-state">На ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]} смен и событий нет</p>`
      : '';

    shell.innerHTML = wrapStage(`<div class="daycal-day-layout" data-cal-date="${iso}">
      <div class="daycal-week-strip" role="group" aria-label="Дни недели">${stripHtml}</div>
      <div class="daycal-day-head">
        <div>
          <p class="eyebrow">${iso === todayIso ? 'СЕГОДНЯ' : 'ВЫБРАННЫЙ ДЕНЬ'}</p>
          <h3>${escapeHtml(fullDow)}, ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}</h3>
        </div>
        <span class="daycal-day-meta">${escapeHtml(metaParts.join(' · '))}</span>
      </div>
      ${annSection}
      ${pointsSection}
      ${emptyHtml}
    </div>`);

    const title = document.querySelector('#calendar-month-title');
    if (title) title.textContent = `${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]} ${d.getFullYear()}`;
    const summary = document.querySelector('#matrix-summary');
    if (summary) summary.textContent = metaParts.join(' · ');
  }

  /* --- Плавающая кнопка режимов (FAB с раскрытием вбок) ----------------- */

  function activeModeKey() {
    return state.viewMode === 'matrix' ? 'matrix' : state.zoom;
  }

  function syncFab() {
    const fab = document.querySelector('#cal-mode-fab');
    const toggle = document.querySelector('#cal-fab-toggle');
    const tray = document.querySelector('#cal-fab-tray');
    const iconUse = document.querySelector('#cal-fab-active-icon');
    if (!fab) return;

    fab.classList.toggle('is-visible', state.screenActive);
    fab.classList.toggle('is-open', state.fabOpen && state.screenActive);
    if (toggle) toggle.setAttribute('aria-expanded', String(state.fabOpen && state.screenActive));
    if (tray) tray.setAttribute('aria-hidden', String(!(state.fabOpen && state.screenActive)));

    const modeKey = activeModeKey();
    if (iconUse) iconUse.setAttribute('href', `#i-cal-${modeKey}`);
    fab.querySelectorAll('[data-cal-fab-mode]').forEach((btn) => {
      const selected = btn.dataset.calFabMode === modeKey;
      btn.classList.toggle('is-selected', selected);
      btn.setAttribute('aria-selected', String(selected));
    });
  }

  function setFabOpen(open) {
    state.fabOpen = Boolean(open);
    syncFab();
  }

  function setScreenActive(active) {
    state.screenActive = Boolean(active);
    if (!state.screenActive) state.fabOpen = false;
    syncFab();
  }

  /* --- Управление масштабом и переключением режимов --------------------- */

  function setZoom(level, anchorIso = null, persist = true, origin = '50% 50%') {
    if (!ZOOM_LEVELS.includes(level)) return;
    const prevIdx = ZOOM_LEVELS.indexOf(state.zoom);
    const nextIdx = ZOOM_LEVELS.indexOf(level);
    if (nextIdx !== prevIdx) {
      state.pendingAnim = nextIdx > prevIdx ? 'zoom-in' : 'zoom-out';
      state.animOrigin = origin || '50% 50%';
    }
    if (anchorIso) {
      state.focusedDate = parseIsoDate(anchorIso);
      syncCursorToFocused();
    }
    state.zoom = level;
    if (persist) safeStorageSet(ZOOM_STORAGE, level);
    syncFab();
    if (state.viewMode === 'calendar') {
      syncViewChrome();
      ensureMonthsForDates([state.focusedDate]);
      render();
    }
  }

  function stepZoom(delta, anchorIso = null, origin = '50% 50%') {
    const idx = ZOOM_LEVELS.indexOf(state.zoom);
    const nextIdx = Math.max(0, Math.min(ZOOM_LEVELS.length - 1, idx + delta));
    if (nextIdx === idx) return false;
    setZoom(ZOOM_LEVELS[nextIdx], anchorIso, true, origin);
    return true;
  }

  function syncCursorToFocused() {
    if (!bridge?.setCalendarCursor || !bridge?.getCalendarCursor) return;
    const cursor = bridge.getCalendarCursor();
    if (!cursor || cursor.getFullYear() !== state.focusedDate.getFullYear() || cursor.getMonth() !== state.focusedDate.getMonth()) {
      bridge.setCalendarCursor(new Date(state.focusedDate.getFullYear(), state.focusedDate.getMonth(), 1));
    }
  }

  function syncViewChrome() {
    const isWishes = Boolean(window.NeftWishes?.isWishesMode?.());
    const isCal = !isWishes && state.viewMode === 'calendar';
    const matrixScroll = document.querySelector('.matrix-scroll');
    const matrixZoom = document.querySelector('#matrix-zoom');
    const daycalShell = document.querySelector('#daycal-shell');
    if (matrixScroll) matrixScroll.hidden = isCal || isWishes;
    if (matrixZoom) matrixZoom.hidden = isCal || isWishes;
    if (daycalShell) daycalShell.hidden = !isCal;
    const status = document.querySelector('#matrix-status');
    if (status && !bridge?.isEditMode?.() && !isWishes) {
      status.textContent = isCal ? 'Свайп — смена периода · щипок — масштаб' : 'Режим просмотра';
    }
    syncFab();
  }

  function setViewMode(mode, persist = true) {
    const next = mode === 'calendar' ? 'calendar' : 'matrix';
    const changed = state.viewMode !== next;
    state.viewMode = next;
    if (persist) safeStorageSet(VIEW_STORAGE, next);
    syncViewChrome();
    if (next === 'calendar') {
      if (changed) state.pendingAnim = 'zoom-in';
      const calState = bridge?.getCalendarState?.();
      if (calState && calState.year && calState.month) {
        state.monthCache.set(monthKey(calState.year, calState.month), calState);
        if (state.focusedDate.getFullYear() !== calState.year || state.focusedDate.getMonth() + 1 !== calState.month) {
          const now = new Date();
          state.focusedDate = (now.getFullYear() === calState.year && now.getMonth() + 1 === calState.month)
            ? now
            : new Date(calState.year, calState.month - 1, 1);
        }
      }
      render();
    } else {
      bridge?.renderMatrix?.();
    }
  }

  function getViewMode() {
    return state.viewMode;
  }

  function stepPeriod(delta) {
    const d = state.focusedDate;
    state.pendingAnim = delta > 0 ? 'slide-next' : 'slide-prev';
    if (state.zoom === 'month') {
      const next = new Date(d.getFullYear(), d.getMonth() + delta, 1);
      const now = new Date();
      state.focusedDate = (next.getFullYear() === now.getFullYear() && next.getMonth() === now.getMonth())
        ? now
        : next;
      bridge?.setCalendarCursor?.(new Date(next.getFullYear(), next.getMonth(), 1));
      const key = monthKey(next.getFullYear(), next.getMonth() + 1);
      if (state.monthCache.has(key)) render();
      bridge?.loadCalendar?.();
      return;
    }
    if (state.zoom === 'week') {
      const next = addDays(d, delta * 7);
      state.focusedDate = next;
      syncCursorToFocused();
      ensureMonthsForDates([startOfWeek(next), addDays(startOfWeek(next), 6)]);
      render();
      return;
    }
    const next = addDays(d, delta);
    state.focusedDate = next;
    syncCursorToFocused();
    ensureMonthsForDates([next]);
    render();
  }

  function goToday() {
    const now = new Date();
    const prevIso = toIsoDate(state.focusedDate);
    const nowIso = toIsoDate(now);
    state.focusedDate = now;
    const cursor = bridge?.getCalendarCursor?.();
    const sameMonth = cursor && cursor.getFullYear() === now.getFullYear() && cursor.getMonth() === now.getMonth();
    if (state.viewMode === 'calendar') {
      if (prevIso !== nowIso) state.pendingAnim = nowIso > prevIso ? 'slide-next' : 'slide-prev';
      if (!sameMonth) {
        bridge?.setCalendarCursor?.(new Date(now.getFullYear(), now.getMonth(), 1));
        bridge?.loadCalendar?.();
      } else {
        render();
      }
      return;
    }
    if (!sameMonth) {
      bridge?.setCalendarCursor?.(new Date(now.getFullYear(), now.getMonth(), 1));
      bridge?.loadCalendar?.();
    } else {
      bridge?.scrollMatrixToToday?.();
    }
  }

  function onMonthData(data) {
    if (!data || !data.year || !data.month) return;
    state.monthCache.set(monthKey(data.year, data.month), data);
    if (state.viewMode !== 'calendar') return;
    if (state.zoom === 'month') {
      if (state.focusedDate.getFullYear() !== data.year || state.focusedDate.getMonth() + 1 !== data.month) {
        const now = new Date();
        state.focusedDate = (now.getFullYear() === data.year && now.getMonth() + 1 === data.month)
          ? now
          : new Date(data.year, data.month - 1, 1);
      }
    }
    render();
  }

  function render() {
    const shell = document.querySelector('#daycal-shell');
    if (!shell || state.viewMode !== 'calendar') return;
    syncFab();
    if (state.zoom === 'day') renderDayView(shell);
    else if (state.zoom === 'week') renderWeekView(shell);
    else renderMonthView(shell);
  }

  /* --- Обработчики DOM, FAB и жестов (свайп + щипок + wheel) ------------ */

  function bindEvents() {
    document.querySelector('#calendar-point-filters')?.addEventListener('click', (event) => {
      const chip = event.target.closest('[data-cal-point]');
      if (!chip) return;
      setPointFilter(chip.dataset.calPoint);
    });

    document.querySelector('#calendar-today-btn')?.addEventListener('click', goToday);

    // Плавающая кнопка режимов с раскрытием вбок.
    const fab = document.querySelector('#cal-mode-fab');
    document.querySelector('#cal-fab-toggle')?.addEventListener('click', (event) => {
      event.stopPropagation();
      setFabOpen(!state.fabOpen);
    });
    fab?.addEventListener('click', (event) => {
      const opt = event.target.closest('[data-cal-fab-mode]');
      if (!opt) return;
      const target = opt.dataset.calFabMode;
      setFabOpen(false);
      if (target === 'matrix') {
        setViewMode('matrix');
        return;
      }
      if (state.viewMode !== 'calendar') {
        state.zoom = target;
        safeStorageSet(ZOOM_STORAGE, target);
        setViewMode('calendar');
        return;
      }
      setZoom(target);
    });
    document.addEventListener('click', (event) => {
      if (!state.fabOpen) return;
      if (fab && !fab.contains(event.target)) setFabOpen(false);
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && state.fabOpen) setFabOpen(false);
    });

    const shell = document.querySelector('#daycal-shell');
    if (shell) {
      shell.addEventListener('click', (event) => {
        if (Date.now() < state.suppressClickUntil) {
          event.preventDefault();
          event.stopPropagation();
          return;
        }

        // Клик по анонсу.
        const annBtn = event.target.closest('[data-open-announcement]');
        if (annBtn && (!isMobile() || state.zoom !== 'month')) {
          event.stopPropagation();
          bridge?.openAnnouncement?.(Number(annBtn.dataset.openAnnouncement));
          return;
        }

        // Клик по дню в мини-полосе недели (режим «День»).
        const stripBtn = event.target.closest('[data-select-day]');
        if (stripBtn) {
          const targetIso = stripBtn.dataset.selectDay;
          const currentIso = toIsoDate(state.focusedDate);
          if (targetIso !== currentIso) {
            state.pendingAnim = targetIso > currentIso ? 'slide-next' : 'slide-prev';
          }
          state.focusedDate = parseIsoDate(targetIso);
          syncCursorToFocused();
          ensureMonthsForDates([state.focusedDate]);
          render();
          return;
        }

        // Клик по сотруднику (в «Неделе» и «Дне», либо на десктопе в «Месяце»).
        const empBtn = event.target.closest('[data-open-employee]');
        if (empBtn && (!isMobile() || state.zoom !== 'month')) {
          event.stopPropagation();
          const empId = Number(empBtn.dataset.openEmployee);
          const shiftDate = empBtn.dataset.calShiftDate;
          if (bridge?.isEditMode?.() && empId && shiftDate) {
            const calData = state.monthCache.get(isoMonthKey(shiftDate));
            const found = (calData?.shifts || []).find((s) => Number(s.employee_id) === empId && s.date === shiftDate) || null;
            bridge?.openShiftDialog?.(shiftDate, found, empId);
            return;
          }
          if (empId) {
            bridge?.openEmployeeProfile?.(empId, {
              from: 'calendar',
              year: shiftDate ? Number(shiftDate.slice(0, 4)) : state.focusedDate.getFullYear(),
              month: shiftDate ? Number(shiftDate.slice(5, 7)) : state.focusedDate.getMonth() + 1,
            });
          }
          return;
        }

        // Клик по заголовку дня (в «Месяце» и «Неделе») — приближаем в «День» от ячейки.
        const zoomDayBtn = event.target.closest('[data-zoom-day]');
        if (zoomDayBtn) {
          const cell = zoomDayBtn.closest('[data-cal-date]') || zoomDayBtn;
          setZoom('day', zoomDayBtn.dataset.zoomDay, true, computeOrigin(cell, shell));
          return;
        }

        // Клик по свободному месту ячейки (или любой области на телефоне) в «Месяце».
        if (state.zoom === 'month') {
          const cell = event.target.closest('[data-cal-date]');
          if (cell) setZoom('day', cell.dataset.calDate, true, computeOrigin(cell, shell));
        }
      });

      // Ctrl/Meta + колесо мыши / pinch на тачпаде.
      shell.addEventListener('wheel', (event) => {
        if (!event.ctrlKey && !event.metaKey) return;
        event.preventDefault();
        state.wheelDelta += event.deltaY;
        const now = Date.now();
        if (Math.abs(state.wheelDelta) < WHEEL_THRESHOLD || now - state.lastZoomAt < ZOOM_COOLDOWN_MS) return;
        const direction = state.wheelDelta < 0 ? 1 : -1;
        state.wheelDelta = 0;
        const cell = direction > 0 ? event.target.closest('[data-cal-date]') : null;
        const anchor = cell?.dataset?.calDate || null;
        const origin = cell ? computeOrigin(cell, shell) : '50% 50%';
        if (stepZoom(direction, anchor, origin)) state.lastZoomAt = now;
      }, { passive: false });

      // Тач-жесты: горизонтальный свайп (1 палец) + pinch-to-zoom (2 пальца).
      let swipe = null;

      const resetStageTransform = () => {
        const stage = shell.querySelector('.daycal-stage');
        if (!stage) return;
        stage.style.transition = 'transform .24s cubic-bezier(.22,1,.36,1), opacity .2s ease';
        stage.style.transform = '';
        stage.style.opacity = '';
      };

      const clearStageInline = () => {
        const stage = shell.querySelector('.daycal-stage');
        if (!stage) return;
        stage.style.transition = '';
        stage.style.transform = '';
        stage.style.opacity = '';
      };

      shell.addEventListener('touchstart', (event) => {
        if (event.touches.length === 2) {
          if (swipe) {
            swipe = null;
            clearStageInline();
          }
          state.pinchStartDist = touchDistance(event.touches);
          const midX = (event.touches[0].clientX + event.touches[1].clientX) / 2;
          const midY = (event.touches[0].clientY + event.touches[1].clientY) / 2;
          const cell = document.elementFromPoint(midX, midY)?.closest?.('[data-cal-date]') || null;
          state.pinchAnchorDate = cell?.dataset?.calDate || null;
          state.pinchOrigin = cell ? computeOrigin(cell, shell) : '50% 50%';
          return;
        }
        if (event.touches.length !== 1) return;
        if (document.querySelector('dialog[open]')) { swipe = null; return; }
        const touch = event.touches[0];
        // Левая кромка зарезервирована под свайп открытия меню в touch.js.
        if (touch.clientX < SWIPE_EDGE_GUARD) { swipe = null; return; }
        swipe = {
          startX: touch.clientX,
          startY: touch.clientY,
          lastX: touch.clientX,
          startedAt: Date.now(),
          axis: null,
        };
      }, { passive: true });

      shell.addEventListener('touchmove', (event) => {
        if (event.touches.length === 2 && state.pinchStartDist) {
          event.preventDefault();
          const dist = touchDistance(event.touches);
          const ratio = dist / state.pinchStartDist;
          const stage = shell.querySelector('.daycal-stage');
          if (stage) {
            const preview = Math.max(0.9, Math.min(1.1, ratio));
            stage.style.transition = 'none';
            stage.style.transformOrigin = state.pinchOrigin || '50% 50%';
            stage.style.transform = `scale(${preview.toFixed(3)})`;
          }
          const now = Date.now();
          if (now - state.lastZoomAt < ZOOM_COOLDOWN_MS) return;
          if (ratio >= PINCH_IN_RATIO) {
            if (stepZoom(1, state.pinchAnchorDate, state.pinchOrigin)) {
              state.pinchStartDist = dist;
              state.lastZoomAt = now;
            }
          } else if (ratio <= PINCH_OUT_RATIO) {
            if (stepZoom(-1, null, state.pinchOrigin)) {
              state.pinchStartDist = dist;
              state.lastZoomAt = now;
            }
          }
          return;
        }

        if (!swipe || event.touches.length !== 1) return;
        const touch = event.touches[0];
        const dx = touch.clientX - swipe.startX;
        const dy = touch.clientY - swipe.startY;
        swipe.lastX = touch.clientX;

        if (!swipe.axis) {
          if (Math.max(Math.abs(dx), Math.abs(dy)) < SWIPE_LOCK_PX) return;
          swipe.axis = Math.abs(dx) > Math.abs(dy) * 1.1 ? 'x' : 'y';
        }
        if (swipe.axis !== 'x') return;

        event.preventDefault();
        const stage = shell.querySelector('.daycal-stage');
        if (stage) {
          stage.style.transition = 'none';
          stage.style.transform = `translateX(${(dx * SWIPE_RESISTANCE).toFixed(1)}px)`;
          stage.style.opacity = String(Math.max(0.65, 1 - Math.abs(dx) / 420).toFixed(3));
        }
      }, { passive: false });

      shell.addEventListener('touchend', (event) => {
        if (state.pinchStartDist && event.touches.length < 2) {
          state.pinchStartDist = 0;
          state.pinchAnchorDate = null;
          state.pinchOrigin = '50% 50%';
          resetStageTransform();
        }
        if (!swipe || event.touches.length > 0) return;
        const activeSwipe = swipe;
        swipe = null;
        if (activeSwipe.axis !== 'x') return;

        const dx = activeSwipe.lastX - activeSwipe.startX;
        const elapsed = Math.max(1, Date.now() - activeSwipe.startedAt);
        const velocity = Math.abs(dx) / elapsed;
        const shouldStep = Math.abs(dx) >= SWIPE_DISTANCE_PX
          || (Math.abs(dx) >= SWIPE_FLICK_PX && velocity >= SWIPE_FLICK_VELOCITY);

        if (shouldStep) {
          state.suppressClickUntil = Date.now() + 280;
          stepPeriod(dx < 0 ? 1 : -1);
        } else {
          resetStageTransform();
        }
      }, { passive: true });

      shell.addEventListener('touchcancel', () => {
        if (state.pinchStartDist) {
          state.pinchStartDist = 0;
          state.pinchAnchorDate = null;
          state.pinchOrigin = '50% 50%';
        }
        swipe = null;
        resetStageTransform();
      }, { passive: true });
    }

    // Клавиатура +/- для зума при открытом календарном представлении.
    document.addEventListener('keydown', (event) => {
      if (state.viewMode !== 'calendar') return;
      const view = document.querySelector('#calendar-view');
      if (!view || view.hidden) return;
      if (document.querySelector('dialog[open]')) return;
      if (event.target.closest('input, textarea, select, [contenteditable="true"]')) return;
      if (event.key === '+' || event.key === '=') {
        event.preventDefault();
        stepZoom(1);
      } else if (event.key === '-' || event.key === '_') {
        event.preventDefault();
        stepZoom(-1);
      }
    });

    const mq = window.matchMedia(MOBILE_QUERY);
    const onMqChange = () => { if (state.viewMode === 'calendar' && state.zoom === 'month') render(); };
    if (mq.addEventListener) mq.addEventListener('change', onMqChange);
  }

  function configure(options) {
    bridge = options || {};
    if (!configured) {
      configured = true;
      // По умолчанию всегда открываем режим «График» (матрица).
      state.viewMode = 'matrix';
      const savedZoom = safeStorageGet(ZOOM_STORAGE);
      if (ZOOM_LEVELS.includes(savedZoom)) state.zoom = savedZoom;
      bindEvents();
    }
    renderPointFilters();
    syncViewChrome();
  }

  window.NeftCalendarView = {
    configure,
    getViewMode,
    setViewMode,
    setScreenActive,
    getPointFilter,
    setPointFilter,
    refreshPoints,
    onMonthData,
    invalidateCache,
    stepPeriod,
    goToday,
    setZoom,
    render,
  };
})();
