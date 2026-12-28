/* АЛЬТЕРНАТИВНОЕ КАЛЕНДАРНОЕ ПРЕДСТАВЛЕНИЕ ГРАФИКА («Календарь»).
 *
 * Показывает смены относительно дней (а не бариста) с масштабированием
 * между режимами: Месяц ↔ Неделя ↔ День (кнопки +/-, вкладки, Ctrl+wheel,
 * pinch-to-zoom на тач-экранах, клавиатура +/- и клик по дню).
 *
 * В ячейке дня:
 *   • анонсы из модуля «Анонсы» (кроме системных `swap` и `schedule`) —
 *     берут цвет своей категории;
 *   • сотрудники, сгруппированные по точкам и отсортированные по времени
 *     начала смены — берут цвет точки.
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
  const MOBILE_QUERY = '(max-width: 760px)';
  const MONTH_CELL_MAX_ITEMS = 4;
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
    lastZoomAt: 0,
    wheelDelta: 0,
    pinchStartDist: 0,
    pinchAnchorDate: null,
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

  function compactTime(value) {
    return String(value || '').replace(/^0/, '').slice(0, 5);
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

  function formatShortEmployee(name) {
    const text = String(name || '').trim();
    if (!text) return '—';
    const parts = text.split(/\s+/);
    if (parts.length < 2) return text;
    return `${parts[0]} ${parts[1].slice(0, 1)}.`;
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
    // Повторный клик по активной точке сбрасывает фильтр на «Все точки».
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

    // Попробуем мгновенно прочитать из общего офлайн-кэша.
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

    // Базовые смены дня.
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

    // Накладываем несохранённые черновики из режима правок (если есть).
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

    // Фильтр по точке.
    const shifts = [];
    byEmployee.forEach((shift) => {
      const code = safePointCode(shift.point);
      if (state.pointFilter !== 'all' && code !== state.pointFilter) return;
      shifts.push({ ...shift, pointCode: code });
    });

    // Группировка по точкам в порядке справочника `work_points`.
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

    // Анонсы дня (без системных `swap` и `schedule`).
    const announcements = (monthData?.announcements || [])
      .filter((ann) => ann && ann.date === isoDate && !EXCLUDED_CATEGORIES.has(ann.category));

    return {
      announcements,
      pointGroups,
      totalShifts: shifts.length,
    };
  }

  /* --- Рендер элементов ------------------------------------------------- */

  function announcementIcon(ann) {
    return `<svg class="icon daycal-item-icon" aria-hidden="true"><use href="#${ann.pinned ? 'i-pin' : 'i-bell'}"></use></svg>`;
  }

  function styleVar(color) {
    return color ? ` style="--item-color:${escapeHtml(color)}"` : '';
  }

  function renderCompactAnnouncement(ann) {
    const titleText = `${ann.category_label || ann.category}${ann.time ? ` · ${ann.time}` : ''}: ${ann.title}`;
    return `<button type="button" class="daycal-item is-announcement"${styleVar(ann.color)} data-open-announcement="${ann.id}" title="${escapeHtml(titleText)}">${announcementIcon(ann)}${ann.time ? `<span class="daycal-item-time">${escapeHtml(compactTime(ann.time))}</span>` : ''}<span class="daycal-item-text">${escapeHtml(ann.title)}</span></button>`;
  }

  function renderCompactShift(shift, color) {
    const fullTip = `${shift.employee} · ${shift.start}–${shift.end} · ${safePointLabel(shift.pointCode)}`;
    const ownClass = shift.own ? ' is-own' : '';
    const pendingClass = shift.isPending ? ' is-pending' : '';
    return `<button type="button" class="daycal-item is-shift${ownClass}${pendingClass}"${styleVar(color)} data-open-employee="${shift.employee_id || ''}" data-cal-shift-date="${shift.date}" title="${escapeHtml(fullTip)}"><span class="daycal-item-time">${escapeHtml(compactTime(shift.start))}</span><span class="daycal-item-text">${escapeHtml(formatShortEmployee(shift.employee))}</span></button>`;
  }

  /* --- Режим «Месяц» ---------------------------------------------------- */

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

    const dates = [];
    for (let i = 0; i < totalCells; i += 1) dates.push(addDays(gridStart, i));
    ensureMonthsForDates(dates);

    const weekdays = SHORT_WEEKDAYS.map((label, idx) =>
      `<div class="daycal-weekday${idx >= 5 ? ' is-weekend' : ''}">${label}</div>`
    ).join('');

    let totalMonthShifts = 0;
    let totalMonthAnns = 0;

    const cellsHtml = dates.map((d) => {
      const iso = toIsoDate(d);
      const isOutside = d.getMonth() !== month;
      const isToday = iso === todayIso;
      const isFocused = iso === focusedIso && !isOutside;
      const isWeekend = weekdayIndex(d) >= 5;
      const { announcements, pointGroups, totalShifts } = dayItems(iso);

      if (!isOutside) {
        totalMonthShifts += totalShifts;
        totalMonthAnns += announcements.length;
      }

      const dayClasses = [
        'daycal-cell',
        isOutside ? 'is-outside' : '',
        isToday ? 'is-today' : '',
        isFocused ? 'is-focused' : '',
        isWeekend ? 'is-weekend' : '',
      ].filter(Boolean).join(' ');

      const countBadge = totalShifts > 0
        ? `<span class="daycal-cell-count" title="Смен: ${totalShifts}">${totalShifts}</span>`
        : '';

      let bodyHtml = '';
      if (compactMobile) {
        // Компактная сетка на телефоне: максимум 4 пилюли + индикатор «+N».
        const flat = [];
        announcements.forEach((ann) => flat.push({ kind: 'ann', html: renderCompactAnnouncement(ann) }));
        pointGroups.forEach((group) => {
          group.shifts.forEach((shift) => flat.push({ kind: 'shift', html: renderCompactShift(shift, group.color) }));
        });
        const shown = flat.slice(0, MONTH_CELL_MAX_ITEMS).map((item) => item.html).join('');
        const extra = flat.length > MONTH_CELL_MAX_ITEMS
          ? `<span class="daycal-more">+${flat.length - MONTH_CELL_MAX_ITEMS}</span>`
          : '';
        bodyHtml = shown + extra;
      } else {
        const annHtml = announcements.map(renderCompactAnnouncement).join('');
        const showGroupLabels = pointGroups.length > 1;
        const groupsHtml = pointGroups.map((group) => {
          const label = showGroupLabels
            ? `<div class="daycal-cluster-label"${group.color ? ` style="--point-color:${escapeHtml(group.color)}"` : ''}><i class="point-swatch"${group.color ? ` style="--point-color:${escapeHtml(group.color)}"` : ''} aria-hidden="true"></i><span>${escapeHtml(group.label)}</span></div>`
            : '';
          return `<div class="daycal-point-cluster">${label}${group.shifts.map((s) => renderCompactShift(s, group.color)).join('')}</div>`;
        }).join('');
        bodyHtml = annHtml + groupsHtml;
      }

      const ariaLabel = `${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}, смен: ${totalShifts}${announcements.length ? `, анонсов: ${announcements.length}` : ''}`;
      return `<article class="${dayClasses}" data-cal-date="${iso}" aria-label="${escapeHtml(ariaLabel)}">
        <button type="button" class="daycal-cell-head" data-zoom-day="${iso}" aria-label="Открыть день ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}">
          <span class="daycal-cell-num">${d.getDate()}</span>
          ${countBadge}
        </button>
        <div class="daycal-cell-body">${bodyHtml}</div>
      </article>`;
    }).join('');

    shell.innerHTML = `<div class="daycal-month-grid" role="grid" aria-label="Календарь на ${escapeHtml(monthName(month))} ${year}">
      ${weekdays}
      ${cellsHtml}
    </div>`;

    const summary = document.querySelector('#matrix-summary');
    if (summary) {
      const pointSuffix = state.pointFilter !== 'all' ? ` · ${safePointLabel(state.pointFilter)}` : '';
      const annPart = totalMonthAnns ? ` · ${totalMonthAnns} ${plural(totalMonthAnns, 'анонс', 'анонса', 'анонсов')}` : '';
      summary.textContent = `${totalMonthShifts} ${plural(totalMonthShifts, 'смена', 'смены', 'смен')}${annPart}${pointSuffix}`;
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
      const { announcements, pointGroups, totalShifts } = dayItems(iso);
      totalWeekShifts += totalShifts;
      totalWeekAnns += announcements.length;

      const annHtml = announcements.length
        ? `<div class="daycal-week-section daycal-week-anns">${announcements.map((ann) => `
          <button type="button" class="daycal-week-ann"${styleVar(ann.color)} data-open-announcement="${ann.id}">
            <div class="daycal-week-ann-meta">
              ${announcementIcon(ann)}
              <span>${escapeHtml(ann.category_label || ann.category)}</span>
              ${ann.time ? `<span class="daycal-week-time">${escapeHtml(ann.time)}</span>` : ''}
            </div>
            <strong class="daycal-week-ann-title">${escapeHtml(ann.title)}</strong>
          </button>`).join('')}</div>`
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

      const emptyHtml = (!announcements.length && !pointGroups.length)
        ? '<p class="daycal-empty">Смен и анонсов нет</p>'
        : '';

      return `<article class="daycal-week-col${isToday ? ' is-today' : ''}${isWeekend ? ' is-weekend' : ''}" data-cal-date="${iso}">
        <button type="button" class="daycal-week-head" data-zoom-day="${iso}" aria-label="Открыть ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]}">
          <span class="daycal-week-dow">${SHORT_WEEKDAYS[idx]}</span>
          <strong class="daycal-week-date">${d.getDate()} ${SHORT_MONTHS[d.getMonth()]}</strong>
          ${totalShifts > 0 ? `<span class="daycal-cell-count">${totalShifts}</span>` : ''}
        </button>
        <div class="daycal-week-body">${annHtml}${groupsHtml}${emptyHtml}</div>
      </article>`;
    }).join('');

    shell.innerHTML = `<div class="daycal-week-grid">${colsHtml}</div>`;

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
    const { announcements, pointGroups, totalShifts } = dayItems(iso);

    const stripHtml = weekDates.map((wd, idx) => {
      const wIso = toIsoDate(wd);
      const info = dayItems(wIso);
      const active = wIso === iso;
      const isToday = wIso === todayIso;
      const dots = `${info.totalShifts > 0 ? '<i class="daycal-strip-dot is-shift"></i>' : ''}${info.announcements.length > 0 ? '<i class="daycal-strip-dot is-ann"></i>' : ''}`;
      return `<button type="button" class="daycal-strip-day${active ? ' is-selected' : ''}${isToday ? ' is-today' : ''}" data-select-day="${wIso}" aria-pressed="${active}">
        <span class="daycal-strip-dow">${SHORT_WEEKDAYS[idx]}</span>
        <strong class="daycal-strip-num">${wd.getDate()}</strong>
        <span class="daycal-strip-dots" aria-hidden="true">${dots}</span>
      </button>`;
    }).join('');

    const fullDow = FULL_WEEKDAYS[weekdayIndex(d)];
    const annPart = announcements.length ? `${announcements.length} ${plural(announcements.length, 'анонс', 'анонса', 'анонсов')}` : '';
    const shiftPart = `${totalShifts} ${plural(totalShifts, 'смена', 'смены', 'смен')}`;
    const metaParts = [shiftPart, annPart, state.pointFilter !== 'all' ? safePointLabel(state.pointFilter) : ''].filter(Boolean);

    const annSection = announcements.length
      ? `<section class="daycal-day-section">
          <p class="eyebrow">АНОНСЫ И СОБЫТИЯ</p>
          <div class="daycal-day-announcements">
            ${announcements.map((ann) => `
              <button type="button" class="daycal-day-ann"${styleVar(ann.color)} data-open-announcement="${ann.id}">
                <div class="daycal-day-ann-top">
                  <span class="daycal-cat-badge"${styleVar(ann.color)}>${escapeHtml(ann.category_label || ann.category)}</span>
                  ${ann.pinned ? `<span class="daycal-day-ann-flag"><svg class="icon" aria-hidden="true"><use href="#i-pin"></use></svg>Закреплён</span>` : ''}
                  ${ann.time ? `<span class="daycal-day-ann-time">${escapeHtml(ann.time)}</span>` : ''}
                </div>
                <strong class="daycal-day-ann-title">${escapeHtml(ann.title)}</strong>
              </button>`).join('')}
          </div>
        </section>`
      : '';

    const pointsSection = pointGroups.length
      ? `<section class="daycal-day-section">
          <p class="eyebrow">СМЕНЫ ПО ТОЧКАМ</p>
          <div class="daycal-day-points">
            ${pointGroups.map((group) => {
              const ptStyle = group.color ? ` style="--point-color:${escapeHtml(group.color)}"` : '';
              const rowsHtml = group.shifts.map((shift) => {
                const avatar = bridge?.avatarMarkup ? bridge.avatarMarkup(shift.employee_id, shift.avatar_rev, shift.employee) : escapeHtml((shift.employee || '?').slice(0, 1).toUpperCase());
                const dur = shiftDurationLabel(shift.start, shift.end);
                const ownClass = shift.own ? ' is-own' : '';
                const pendingClass = shift.isPending ? ' is-pending' : '';
                return `<button type="button" class="daycal-shift-row${ownClass}${pendingClass}" data-open-employee="${shift.employee_id || ''}" data-cal-shift-date="${shift.date}">
                  <span class="daycal-shift-avatar">${avatar}</span>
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

    const emptyHtml = (!announcements.length && !pointGroups.length)
      ? `<p class="empty-state">На ${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]} смен и анонсов нет</p>`
      : '';

    shell.innerHTML = `<div class="daycal-day-layout" data-cal-date="${iso}">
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
    </div>`;

    const title = document.querySelector('#calendar-month-title');
    if (title) title.textContent = `${d.getDate()} ${GENITIVE_MONTHS[d.getMonth()]} ${d.getFullYear()}`;
    const summary = document.querySelector('#matrix-summary');
    if (summary) summary.textContent = metaParts.join(' · ');
  }

  /* --- Управление масштабом и переключением режимов --------------------- */

  function syncZoomControls() {
    const idx = ZOOM_LEVELS.indexOf(state.zoom);
    const outBtn = document.querySelector('#daycal-zoom-out');
    const inBtn = document.querySelector('#daycal-zoom-in');
    if (outBtn) outBtn.disabled = idx <= 0;
    if (inBtn) inBtn.disabled = idx >= ZOOM_LEVELS.length - 1;
    document.querySelectorAll('[data-daycal-zoom]').forEach((btn) => {
      const selected = btn.dataset.daycalZoom === state.zoom;
      btn.classList.toggle('is-selected', selected);
      btn.setAttribute('aria-selected', String(selected));
    });
  }

  function setZoom(level, anchorIso = null, persist = true) {
    if (!ZOOM_LEVELS.includes(level)) return;
    if (anchorIso) {
      state.focusedDate = parseIsoDate(anchorIso);
      syncCursorToFocused();
    }
    state.zoom = level;
    if (persist) safeStorageSet(ZOOM_STORAGE, level);
    syncZoomControls();
    if (state.viewMode === 'calendar') {
      ensureMonthsForDates([state.focusedDate]);
      render();
    }
  }

  function stepZoom(delta, anchorIso = null) {
    const idx = ZOOM_LEVELS.indexOf(state.zoom);
    const nextIdx = Math.max(0, Math.min(ZOOM_LEVELS.length - 1, idx + delta));
    if (nextIdx === idx) return false;
    setZoom(ZOOM_LEVELS[nextIdx], anchorIso);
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
    const isCal = state.viewMode === 'calendar';
    document.querySelectorAll('#calendar-view-switch [data-cal-view]').forEach((btn) => {
      const selected = btn.dataset.calView === state.viewMode;
      btn.classList.toggle('is-selected', selected);
      btn.setAttribute('aria-selected', String(selected));
    });
    const matrixScroll = document.querySelector('.matrix-scroll');
    const matrixZoom = document.querySelector('#matrix-zoom');
    const daycalShell = document.querySelector('#daycal-shell');
    const daycalZoom = document.querySelector('#daycal-zoom');
    if (matrixScroll) matrixScroll.hidden = isCal;
    if (matrixZoom) matrixZoom.hidden = isCal;
    if (daycalShell) daycalShell.hidden = !isCal;
    if (daycalZoom) daycalZoom.hidden = !isCal;
    const status = document.querySelector('#matrix-status');
    if (status && !bridge?.isEditMode?.()) {
      status.textContent = isCal ? 'Зум: месяц / неделя / день' : 'Режим просмотра';
    }
    syncZoomControls();
  }

  function setViewMode(mode, persist = true) {
    const next = mode === 'calendar' ? 'calendar' : 'matrix';
    state.viewMode = next;
    if (persist) safeStorageSet(VIEW_STORAGE, next);
    syncViewChrome();
    if (next === 'calendar') {
      const calState = bridge?.getCalendarState?.();
      if (calState && calState.year && calState.month) {
        state.monthCache.set(monthKey(calState.year, calState.month), calState);
        // Если focusedDate вне отображаемого месяца — сфокусируемся на «сегодня» (если текущий) или 1-м числе.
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
    if (state.zoom === 'month') {
      const next = new Date(d.getFullYear(), d.getMonth() + delta, 1);
      const now = new Date();
      state.focusedDate = (next.getFullYear() === now.getFullYear() && next.getMonth() === now.getMonth())
        ? now
        : next;
      bridge?.setCalendarCursor?.(new Date(next.getFullYear(), next.getMonth(), 1));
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
    // Режим «День».
    const next = addDays(d, delta);
    state.focusedDate = next;
    syncCursorToFocused();
    ensureMonthsForDates([next]);
    render();
  }

  function goToday() {
    const now = new Date();
    state.focusedDate = now;
    const cursor = bridge?.getCalendarCursor?.();
    const sameMonth = cursor && cursor.getFullYear() === now.getFullYear() && cursor.getMonth() === now.getMonth();
    if (state.viewMode === 'calendar') {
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
    syncZoomControls();
    if (state.zoom === 'day') renderDayView(shell);
    else if (state.zoom === 'week') renderWeekView(shell);
    else renderMonthView(shell);
  }

  /* --- Обработчики DOM и жестов зума ------------------------------------ */

  function bindEvents() {
    document.querySelector('#calendar-view-switch')?.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-cal-view]');
      if (!btn) return;
      setViewMode(btn.dataset.calView);
    });

    document.querySelector('#calendar-point-filters')?.addEventListener('click', (event) => {
      const chip = event.target.closest('[data-cal-point]');
      if (!chip) return;
      setPointFilter(chip.dataset.calPoint);
    });

    document.querySelector('#calendar-today-btn')?.addEventListener('click', goToday);

    document.querySelector('#daycal-zoom-out')?.addEventListener('click', () => stepZoom(-1));
    document.querySelector('#daycal-zoom-in')?.addEventListener('click', () => stepZoom(1));
    document.querySelector('#daycal-zoom')?.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-daycal-zoom]');
      if (!btn) return;
      setZoom(btn.dataset.daycalZoom);
    });

    const shell = document.querySelector('#daycal-shell');
    if (shell) {
      shell.addEventListener('click', (event) => {
        // Клик по анонсу.
        const annBtn = event.target.closest('[data-open-announcement]');
        if (annBtn && !isMobile()) {
          event.stopPropagation();
          bridge?.openAnnouncement?.(Number(annBtn.dataset.openAnnouncement));
          return;
        }
        if (annBtn && state.zoom !== 'month') {
          event.stopPropagation();
          bridge?.openAnnouncement?.(Number(annBtn.dataset.openAnnouncement));
          return;
        }

        // Клик по дню в мини-полосе недели (режим «День»).
        const stripBtn = event.target.closest('[data-select-day]');
        if (stripBtn) {
          state.focusedDate = parseIsoDate(stripBtn.dataset.selectDay);
          syncCursorToFocused();
          ensureMonthsForDates([state.focusedDate]);
          render();
          return;
        }

        // Клик по сотруднику (в режиме «Неделя» / «День», либо на десктопе в «Месяце»).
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

        // Клик по заголовку дня (в «Месяце» и «Неделе») — приближаем в режим «День».
        const zoomDayBtn = event.target.closest('[data-zoom-day]');
        if (zoomDayBtn) {
          setZoom('day', zoomDayBtn.dataset.zoomDay);
          return;
        }

        // Клик по пустому пространству ячейки в режиме «Месяц» (и вся ячейка на мобильном).
        if (state.zoom === 'month') {
          const cell = event.target.closest('[data-cal-date]');
          if (cell) setZoom('day', cell.dataset.calDate);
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
        const anchor = direction > 0 ? event.target.closest('[data-cal-date]')?.dataset?.calDate || null : null;
        if (stepZoom(direction, anchor)) state.lastZoomAt = now;
      }, { passive: false });

      // Pinch-to-zoom на тач-экранах.
      shell.addEventListener('touchstart', (event) => {
        if (event.touches.length !== 2) return;
        state.pinchStartDist = touchDistance(event.touches);
        const midX = (event.touches[0].clientX + event.touches[1].clientX) / 2;
        const midY = (event.touches[0].clientY + event.touches[1].clientY) / 2;
        state.pinchAnchorDate = document.elementFromPoint(midX, midY)?.closest?.('[data-cal-date]')?.dataset?.calDate || null;
      }, { passive: true });

      shell.addEventListener('touchmove', (event) => {
        if (event.touches.length !== 2 || !state.pinchStartDist) return;
        event.preventDefault();
        const dist = touchDistance(event.touches);
        const ratio = dist / state.pinchStartDist;
        const now = Date.now();
        if (now - state.lastZoomAt < ZOOM_COOLDOWN_MS) return;
        if (ratio >= PINCH_IN_RATIO) {
          if (stepZoom(1, state.pinchAnchorDate)) {
            state.pinchStartDist = dist;
            state.lastZoomAt = now;
          }
        } else if (ratio <= PINCH_OUT_RATIO) {
          if (stepZoom(-1, null)) {
            state.pinchStartDist = dist;
            state.lastZoomAt = now;
          }
        }
      }, { passive: false });

      shell.addEventListener('touchend', (event) => {
        if (event.touches.length < 2) {
          state.pinchStartDist = 0;
          state.pinchAnchorDate = null;
        }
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

    // Перерисовка при смене брейкпоинта mobile/desktop (разный лимит пилюль в «Месяце»).
    const mq = window.matchMedia(MOBILE_QUERY);
    const onMqChange = () => { if (state.viewMode === 'calendar' && state.zoom === 'month') render(); };
    if (mq.addEventListener) mq.addEventListener('change', onMqChange);
  }

  function configure(options) {
    bridge = options || {};
    if (!configured) {
      configured = true;
      const savedView = safeStorageGet(VIEW_STORAGE);
      if (savedView === 'matrix' || savedView === 'calendar') state.viewMode = savedView;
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
