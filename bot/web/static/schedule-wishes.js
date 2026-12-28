/* Crew Desk — пожелания сотрудников по графику смен (window.NeftWishes).
 *
 * Три режима работы:
 *   1. Личная страница (`#schedule-wishes-panel`): системные пожелания по дням
 *      недели (Пн–Вс), флаги «утро после вечера / пересмена» и слайдер
 *      максимума смен подряд (1..7, ∞).
 *   2. Режим «Пожелания» на странице графика: пользователь видит только свою
 *      строку, на ней отображаются системные пожелания (и «Без разницы» по
 *      умолчанию). На ячейки дня перетаскиваются или кликом наносятся
 *      абстракции времени и точек, либо редактируются через `#wish-cell-dialog`.
 *   3. Режим «Расписание»: отображение пожеланий всех сотрудников в ячейках,
 *      подсветка несоответствий красной рамкой и диалог предупреждения перед
 *      сохранением/публикацией.
 */
(() => {
  'use strict';

  const WEEKDAY_LABELS = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье'];
  const SHIFT_KIND_LABELS = {
    morning: 'Утро',
    overlap: 'Пересмен',
    evening: 'Вечер',
    dayoff: 'Выходной',
  };
  const SHIFT_KIND_SHORT = {
    morning: 'Утро',
    overlap: 'Пересм.',
    evening: 'Вечер',
    dayoff: 'Вых',
  };
  const EMPTY_RULES = {
    allow_morning_after_evening: true,
    allow_morning_after_overlap: true,
    max_consecutive_shifts: null,
  };

  let bridge = null;
  let initialized = false;

  let profileWishes = { rules: { ...EMPTY_RULES }, weekdays: emptyWeekdays() };

  let wishesMode = false;
  let localWishesData = null; // { year, month, rules, weekdays, local }
  const wishesDraft = new Map(); // dateStr -> { mode: 'set'|'reset', shift_kind, point_code }
  let activeBrush = null; // { type: 'kind'|'point'|'clear'|'system', value?: string }
  let draggedBrush = null;
  let editingWishDate = null;

  const teamWishesCache = new Map(); // "YYYY-M" -> { year, month, users, prev_tail_shifts }
  let pendingWarningConfirm = null;

  function emptyWeekdays() {
    const out = {};
    for (let i = 0; i < 7; i += 1) out[String(i)] = { shift_kind: null, point_code: null };
    return out;
  }

  function esc(value) {
    return bridge ? bridge.escapeHtml(value) : String(value ?? '');
  }

  function pointsList() {
    return bridge?.getPointsList?.() || [];
  }

  function pointLabelOf(code) {
    if (!code) return '';
    return bridge?.pointLabel ? bridge.pointLabel(code) : code;
  }

  function pointCodeOf(value) {
    if (!value) return '';
    return bridge?.pointCode ? bridge.pointCode(value) : String(value).trim().toLowerCase();
  }

  function pointStyleOf(code) {
    if (!code || !bridge?.pointColorStyle) return '';
    return bridge.pointColorStyle(code);
  }

  function pointSwatchOf(code) {
    if (!code || !bridge?.pointSwatch) return '';
    return bridge.pointSwatch(code);
  }

  function weekdayMon0(dateStr) {
    const parts = String(dateStr || '').split('-').map(Number);
    if (parts.length !== 3 || parts.some(Number.isNaN)) return 0;
    const d = new Date(parts[0], parts[1] - 1, parts[2]);
    return (d.getDay() + 6) % 7;
  }

  function shiftDateByDays(dateStr, delta) {
    const parts = String(dateStr || '').split('-').map(Number);
    const d = new Date(parts[0], parts[1] - 1, parts[2] + delta);
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }

  function formatConsecutiveLabel(sliderVal) {
    const n = Number(sliderVal);
    if (!Number.isFinite(n) || n >= 8) return '∞ (без ограничений)';
    if (n === 1) return '1 смена';
    if (n >= 2 && n <= 4) return `${n} смены`;
    return `${n} смен`;
  }

  function wishText(wish, compact = false) {
    if (!wish || (!wish.shift_kind && !wish.point_code)) return 'Без разницы';
    if (wish.shift_kind === 'dayoff') return compact ? 'Вых' : 'Выходной';
    const labels = compact ? SHIFT_KIND_SHORT : SHIFT_KIND_LABELS;
    const parts = [];
    if (wish.shift_kind) parts.push(labels[wish.shift_kind] || wish.shift_kind);
    if (wish.point_code) parts.push(pointLabelOf(wish.point_code));
    return parts.join(' · ') || 'Без разницы';
  }

  function buildPointOptionsHtml(selectedCode, includeAnyLabel = 'Любая точка') {
    const options = [`<option value="">${esc(includeAnyLabel)}</option>`];
    const current = selectedCode ? pointCodeOf(selectedCode) : '';
    pointsList().forEach((pt) => {
      const code = String(pt.code || '');
      const selected = code === current ? ' selected' : '';
      options.push(`<option value="${esc(code)}"${selected}>${esc(pt.title_alias || pt.title || code)}</option>`);
    });
    return options.join('');
  }

  /* --- 1. Системные пожелания в личной странице ------------------------- */

  function renderProfileWeekdays() {
    const container = document.querySelector('#wishes-weekdays-list');
    if (!container) return;
    const wdMap = profileWishes.weekdays || emptyWeekdays();
    container.innerHTML = WEEKDAY_LABELS.map((label, idx) => {
      const item = wdMap[String(idx)] || { shift_kind: null, point_code: null };
      const kind = item.shift_kind || '';
      const isDayOff = kind === 'dayoff';
      const pointCode = isDayOff ? '' : (item.point_code || '');
      return `
        <div class="wishes-weekday-row" data-wish-weekday="${idx}">
          <span class="wishes-weekday-name">${label}</span>
          <select name="weekday_kind_${idx}" data-weekday-kind="${idx}" aria-label="${label}: время смены">
            <option value=""${kind === '' ? ' selected' : ''}>Без разницы</option>
            <option value="morning"${kind === 'morning' ? ' selected' : ''}>Утро</option>
            <option value="overlap"${kind === 'overlap' ? ' selected' : ''}>Пересмен</option>
            <option value="evening"${kind === 'evening' ? ' selected' : ''}>Вечер</option>
            <option value="dayoff"${kind === 'dayoff' ? ' selected' : ''}>Выходной</option>
          </select>
          <select name="weekday_point_${idx}" data-weekday-point="${idx}" aria-label="${label}: точка"${isDayOff ? ' disabled' : ''}>
            ${buildPointOptionsHtml(pointCode, 'Любая точка')}
          </select>
        </div>`;
    }).join('');
  }

  function applyProfileRules(rules) {
    const form = document.querySelector('#schedule-wishes-form');
    if (!form) return;
    const r = { ...EMPTY_RULES, ...(rules || {}) };
    if (form.elements.allow_morning_after_evening) {
      form.elements.allow_morning_after_evening.checked = Boolean(r.allow_morning_after_evening);
    }
    if (form.elements.allow_morning_after_overlap) {
      form.elements.allow_morning_after_overlap.checked = Boolean(r.allow_morning_after_overlap);
    }
    const slider = document.querySelector('#wishes-consecutive-slider');
    const out = document.querySelector('#wishes-consecutive-value');
    const val = r.max_consecutive_shifts === null || r.max_consecutive_shifts === undefined
      ? 8
      : Math.max(1, Math.min(7, Number(r.max_consecutive_shifts)));
    if (slider) slider.value = String(val);
    if (out) out.textContent = formatConsecutiveLabel(val);
  }

  function captureProfileWeekdaysFromDom() {
    const container = document.querySelector('#wishes-weekdays-list');
    if (!container) return;
    const next = emptyWeekdays();
    for (let i = 0; i < 7; i += 1) {
      const kindEl = container.querySelector(`[data-weekday-kind="${i}"]`);
      const pointEl = container.querySelector(`[data-weekday-point="${i}"]`);
      const kind = kindEl?.value || null;
      const point = kind === 'dayoff' ? null : (pointEl?.value || null);
      next[String(i)] = { shift_kind: kind, point_code: point };
    }
    profileWishes.weekdays = next;
  }

  async function loadProfileWishes() {
    const form = document.querySelector('#schedule-wishes-form');
    if (!form || !bridge) return;
    try {
      const data = await bridge.api('/api/schedule-wishes/me');
      profileWishes = {
        rules: { ...EMPTY_RULES, ...(data.rules || {}) },
        weekdays: { ...emptyWeekdays(), ...(data.weekdays || {}) },
      };
    } catch {
      profileWishes = { rules: { ...EMPTY_RULES }, weekdays: emptyWeekdays() };
    }
    renderProfileWeekdays();
    applyProfileRules(profileWishes.rules);
  }

  function setupProfileForm() {
    const form = document.querySelector('#schedule-wishes-form');
    if (!form) return;
    const slider = document.querySelector('#wishes-consecutive-slider');
    const out = document.querySelector('#wishes-consecutive-value');
    slider?.addEventListener('input', () => {
      if (out) out.textContent = formatConsecutiveLabel(slider.value);
    });
    document.querySelector('#wishes-weekdays-list')?.addEventListener('change', (event) => {
      const kindSel = event.target.closest('[data-weekday-kind]');
      if (!kindSel) return;
      const idx = kindSel.dataset.weekdayKind;
      const pointSel = form.querySelector(`[data-weekday-point="${idx}"]`);
      if (!pointSel) return;
      if (kindSel.value === 'dayoff') {
        pointSel.value = '';
        pointSel.disabled = true;
      } else {
        pointSel.disabled = false;
      }
    });
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const errorNode = document.querySelector('#wishes-form-error');
      const note = document.querySelector('#wishes-note');
      const submit = document.querySelector('#wishes-submit');
      const showError = (msg) => {
        if (errorNode) { errorNode.textContent = msg; errorNode.hidden = !msg; }
      };
      showError('');
      if (note) note.textContent = '';

      captureProfileWeekdaysFromDom();
      const rawSlider = Number(slider?.value ?? 8);
      const payload = {
        rules: {
          allow_morning_after_evening: Boolean(form.elements.allow_morning_after_evening?.checked),
          allow_morning_after_overlap: Boolean(form.elements.allow_morning_after_overlap?.checked),
          max_consecutive_shifts: rawSlider >= 8 ? null : rawSlider,
        },
        weekdays: profileWishes.weekdays,
      };
      if (submit) submit.disabled = true;
      try {
        const saved = await bridge.api('/api/schedule-wishes/me', {
          method: 'PATCH',
          body: JSON.stringify(payload),
        });
        profileWishes = {
          rules: { ...EMPTY_RULES, ...(saved.rules || {}) },
          weekdays: { ...emptyWeekdays(), ...(saved.weekdays || {}) },
        };
        renderProfileWeekdays();
        applyProfileRules(profileWishes.rules);
        teamWishesCache.clear();
        if (wishesMode && localWishesData) {
          localWishesData.rules = profileWishes.rules;
          localWishesData.weekdays = profileWishes.weekdays;
          bridge.renderCalendar();
        }
        if (note) note.textContent = 'Пожелания сохранены';
        bridge.showToast('Пожелания сохранены');
      } catch (err) {
        showError(err.message || 'Не удалось сохранить пожелания');
      } finally {
        if (submit) submit.disabled = false;
      }
    });
  }

  /* --- 2. Локальные пожелания на странице графика ----------------------- */

  function isWishesMode() {
    return wishesMode;
  }

  function effectiveLocalWish(dateStr) {
    const sys = localWishesData?.weekdays?.[String(weekdayMon0(dateStr))] || { shift_kind: null, point_code: null };
    const savedLocal = localWishesData?.local?.[dateStr];
    const draft = wishesDraft.get(dateStr);
    if (draft) {
      if (draft.mode === 'reset') {
        const hasSys = Boolean(sys.shift_kind || sys.point_code);
        return {
          shift_kind: sys.shift_kind || null,
          point_code: sys.point_code || null,
          source: hasSys ? 'system' : 'default',
          pending: true,
        };
      }
      return {
        shift_kind: draft.shift_kind || null,
        point_code: draft.point_code || null,
        source: 'local',
        pending: true,
      };
    }
    if (savedLocal !== undefined) {
      return {
        shift_kind: savedLocal.shift_kind || null,
        point_code: savedLocal.point_code || null,
        source: 'local',
        pending: false,
      };
    }
    const hasSys = Boolean(sys.shift_kind || sys.point_code);
    return {
      shift_kind: sys.shift_kind || null,
      point_code: sys.point_code || null,
      source: hasSys ? 'system' : 'default',
      pending: false,
    };
  }

  function updateWishesToolbar() {
    const tools = document.querySelector('#matrix-wishes-tools');
    if (tools) tools.hidden = !wishesMode;
    const saveBtn = document.querySelector('#wishes-save');
    if (saveBtn) saveBtn.disabled = !wishesMode || wishesDraft.size === 0;
  }

  function isBrushActive(action) {
    if (!activeBrush || !action) return false;
    return activeBrush.type === action.type && (activeBrush.value || '') === (action.value || '');
  }

  function renderWishesBar() {
    const bar = document.querySelector('#matrix-wishes-bar');
    if (!bar) return;
    if (!wishesMode) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    const chipBtn = (action, label, extraHtml = '', title = '') => {
      const active = isBrushActive(action) ? ' is-active' : '';
      const valAttr = action.value ? ` data-brush-value="${esc(action.value)}"` : '';
      const styleAttr = action.type === 'point' && action.value ? pointStyleOf(action.value) : '';
      const classPoint = action.type === 'point' && action.value ? ' is-point-chip' : '';
      return `<button type="button" class="matrix-template wishes-chip${classPoint}${active}" draggable="true" data-brush-type="${esc(action.type)}"${valAttr}${styleAttr} title="${esc(title || label)}">${extraHtml}${esc(label)}</button>`;
    };

    const timeChips = [
      chipBtn({ type: 'kind', value: 'morning' }, 'Утро', '', 'Перетащите или нажмите на день'),
      chipBtn({ type: 'kind', value: 'overlap' }, 'Пересмен', '', 'Перетащите или нажмите на день'),
      chipBtn({ type: 'kind', value: 'evening' }, 'Вечер', '', 'Перетащите или нажмите на день'),
      chipBtn({ type: 'kind', value: 'dayoff' }, 'Выходной', '', 'Пожелание: выходной'),
      chipBtn({ type: 'kind', value: 'any' }, 'Любое время', '', 'Сбросить только время'),
    ].join('');

    const pointChips = [
      ...pointsList().map((pt) => chipBtn(
        { type: 'point', value: pt.code },
        pt.title_alias || pt.title || pt.code,
        pointSwatchOf(pt.code),
        `Точка: ${pt.title || pt.title_alias}`,
      )),
      chipBtn({ type: 'point', value: 'any' }, 'Любая точка', '', 'Сбросить только точку'),
    ].join('');

    const resetChips = [
      chipBtn({ type: 'clear' }, 'Без разницы', '', 'Локально поставить «без разницы»'),
      chipBtn({ type: 'system' }, 'Как в профиле', '', 'Убрать локальное переопределение'),
    ].join('');

    bar.innerHTML = `
      <div class="wishes-bar-group"><span class="matrix-templates-label">ВРЕМЯ</span>${timeChips}</div>
      <div class="wishes-bar-group"><span class="matrix-templates-label">ТОЧКА</span>${pointChips}</div>
      <div class="wishes-bar-group"><span class="matrix-templates-label">СБРОС</span>${resetChips}</div>
    `;
  }

  function applyAbstractionToDate(dateStr, action) {
    if (!dateStr || !action) return;
    const cur = effectiveLocalWish(dateStr);
    let next = null;
    if (action.type === 'kind') {
      if (action.value === 'dayoff') {
        next = { mode: 'set', shift_kind: 'dayoff', point_code: null };
      } else if (action.value === 'any') {
        next = { mode: 'set', shift_kind: null, point_code: cur.point_code || null };
      } else {
        next = { mode: 'set', shift_kind: action.value, point_code: cur.point_code || null };
      }
    } else if (action.type === 'point') {
      if (action.value === 'any') {
        next = { mode: 'set', shift_kind: cur.shift_kind || null, point_code: null };
      } else {
        const nextKind = cur.shift_kind === 'dayoff' ? null : (cur.shift_kind || null);
        next = { mode: 'set', shift_kind: nextKind, point_code: action.value };
      }
    } else if (action.type === 'clear') {
      next = { mode: 'set', shift_kind: null, point_code: null };
    } else if (action.type === 'system') {
      next = { mode: 'reset', shift_kind: null, point_code: null };
    }
    if (!next) return;
    setDraftWish(dateStr, next);
  }

  function setDraftWish(dateStr, entry) {
    const savedLocal = localWishesData?.local?.[dateStr];
    if (entry.mode === 'reset' && savedLocal === undefined) {
      wishesDraft.delete(dateStr);
    } else if (
      entry.mode === 'set'
      && savedLocal !== undefined
      && (savedLocal.shift_kind || null) === (entry.shift_kind || null)
      && (savedLocal.point_code || null) === (entry.point_code || null)
    ) {
      wishesDraft.delete(dateStr);
    } else {
      wishesDraft.set(dateStr, entry);
    }
    updateWishesToolbar();
    bridge?.renderCalendar();
  }

  async function loadLocalWishes(year, month) {
    if (!bridge) return;
    try {
      const data = await bridge.api(`/api/schedule-wishes/local?year=${year}&month=${month}`);
      localWishesData = data;
    } catch (err) {
      localWishesData = { year, month, rules: { ...EMPTY_RULES }, weekdays: emptyWeekdays(), local: {} };
      bridge.showToast(err.message || 'Не удалось загрузить пожелания');
    }
    if (wishesMode) {
      renderWishesBar();
      bridge.renderCalendar();
      updateWishesToolbar();
    }
  }

  async function enterWishesMode() {
    if (!bridge || wishesMode) return;
    if (window.NeftCalendarView?.getViewMode?.() === 'calendar') {
      window.NeftCalendarView.setViewMode('matrix');
    }
    const cal = bridge.getCalendarState();
    if (!cal) return;
    wishesMode = true;
    wishesDraft.clear();
    activeBrush = null;
    document.body.classList.add('calendar-wishes-mode');
    bridge.updateEditControls();
    updateWishesToolbar();
    renderWishesBar();
    const status = document.querySelector('#matrix-status');
    if (status) status.textContent = 'Пожелания: перетащите время или точку на день, либо нажмите ячейку';
    await loadLocalWishes(cal.year, cal.month);
  }

  function exitWishesMode() {
    wishesMode = false;
    wishesDraft.clear();
    activeBrush = null;
    draggedBrush = null;
    document.body.classList.remove('calendar-wishes-mode');
    renderWishesBar();
    updateWishesToolbar();
    bridge?.updateEditControls();
    bridge?.renderCalendar();
  }

  async function saveLocalWishes() {
    if (!bridge || !wishesMode) return;
    if (!wishesDraft.size) {
      exitWishesMode();
      return;
    }
    const updates = [...wishesDraft.entries()].map(([dateStr, entry]) => ({
      date: dateStr,
      mode: entry.mode,
      shift_kind: entry.mode === 'reset' ? null : entry.shift_kind,
      point_code: entry.mode === 'reset' ? null : entry.point_code,
    }));
    const saveBtn = document.querySelector('#wishes-save');
    if (saveBtn) saveBtn.disabled = true;
    try {
      await bridge.api('/api/schedule-wishes/local', {
        method: 'PATCH',
        body: JSON.stringify({ updates }),
      });
      teamWishesCache.clear();
      exitWishesMode();
      bridge.showToast('Пожелания сохранены');
    } catch (err) {
      bridge.showToast(err.message || 'Не удалось сохранить пожелания');
      if (saveBtn) saveBtn.disabled = wishesDraft.size === 0;
    }
  }

  function renderWishesMatrix(data) {
    const grid = document.querySelector('#calendar-grid');
    if (!grid || !data) return;
    const scrollNode = document.querySelector('.matrix-scroll');
    const prevScroll = scrollNode ? scrollNode.scrollLeft : 0;
    const monthTitle = document.querySelector('#calendar-month-title');
    if (monthTitle) monthTitle.textContent = `${bridge.monthNames[data.month - 1]} ${data.year}`;

    const today = bridge.localDateString(new Date());
    const currentId = Number(data.current_user_id);
    const selfEmployee = (data.employees || []).find((emp) => Number(emp.id) === currentId) || {
      id: currentId,
      name: document.querySelector('#cabinet-hero-name')?.textContent?.trim() || 'Мои пожелания',
      avatar_rev: 0,
    };

    const dayHeaders = Array.from({ length: data.days_in_month }, (_, index) => {
      const day = index + 1;
      const dateObj = new Date(data.year, data.month - 1, day);
      const wd = bridge.weekdayNames[(data.first_weekday + index) % 7];
      return `<th class="matrix-day-header ${wd === 'СБ' || wd === 'ВС' ? 'is-weekend' : ''} ${bridge.localDateString(dateObj) === today ? 'is-today' : ''}"><span>${wd}</span><strong>${day}</strong></th>`;
    }).join('');

    const cells = Array.from({ length: data.days_in_month }, (_, index) => {
      const day = index + 1;
      const dateStr = `${data.year}-${String(data.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
      const wish = effectiveLocalWish(dateStr);
      const hasValue = Boolean(wish.shift_kind || wish.point_code);
      const isDayOff = wish.shift_kind === 'dayoff';
      const pointClass = wish.point_code && !isDayOff ? 'point-cell' : '';
      const sourceClass = wish.source === 'local' ? 'is-local-wish' : (wish.source === 'system' ? 'is-system-wish' : 'is-default-wish');
      const dayoffClass = isDayOff ? 'is-dayoff-wish' : '';
      const pendingClass = wish.pending ? 'is-pending' : '';
      const label = wishText(wish, false);
      const compactLabel = wishText(wish, true);
      const sourceHint = wish.source === 'local' ? 'Локальное пожелание' : (wish.source === 'system' ? 'Системное из профиля' : 'Без разницы');
      return `<td class="matrix-cell-wrap ${dateStr === today ? 'is-today' : ''}">
        <button type="button" class="matrix-cell is-wish-cell ${hasValue ? 'has-shift' : 'is-empty'} ${pointClass} ${sourceClass} ${dayoffClass} ${pendingClass}"${wish.point_code && !isDayOff ? pointStyleOf(wish.point_code) : ''} data-wish-cell data-wish-date="${dateStr}" title="${esc(sourceHint)}: ${esc(label)}" aria-label="${day} ${esc(bridge.monthNames[data.month - 1])}: ${esc(label)}">
          <span class="matrix-shift-time">${esc(label)}</span>
          <span class="matrix-shift-compact">${esc(compactLabel)}</span>
          ${wish.source === 'system' ? '<span class="matrix-wish-origin">проф</span>' : ''}
        </button>
      </td>`;
    }).join('');

    grid.innerHTML = `<thead><tr><th class="matrix-name-header sticky-column">МОИ ПОЖЕЛАНИЯ</th>${dayHeaders}</tr></thead><tbody><tr><th class="matrix-employee sticky-column"><div class="matrix-employee-btn"><span class="matrix-avatar">${bridge.avatarMarkup(selfEmployee.id, selfEmployee.avatar_rev, selfEmployee.name)}</span><span class="matrix-employee-name" title="${esc(selfEmployee.name)}">${esc(selfEmployee.name)}</span></div></th>${cells}</tr></tbody>`;

    const summaryNode = document.querySelector('#matrix-summary');
    if (summaryNode) summaryNode.textContent = `Режим пожеланий · ${data.days_in_month} дней`;

    bridge.applyMatrixZoom();
    if (scrollNode) scrollNode.scrollLeft = prevScroll;
  }

  function openWishCellDialog(dateStr) {
    const dialog = document.querySelector('#wish-cell-dialog');
    const form = document.querySelector('#wish-cell-form');
    if (!dialog || !form) return;
    editingWishDate = dateStr;
    const wish = effectiveLocalWish(dateStr);
    const title = document.querySelector('#wish-cell-title');
    if (title) title.textContent = bridge.displayDate ? bridge.displayDate(dateStr, true) : dateStr;
    const sourceNode = document.querySelector('#wish-cell-source');
    if (sourceNode) {
      sourceNode.textContent = wish.source === 'local'
        ? 'Сейчас задано локальное пожелание на эту дату.'
        : (wish.source === 'system'
          ? 'Сейчас действует системное пожелание из личного кабинета.'
          : 'Сейчас указано «Без разницы».');
    }
    const kindSel = form.elements.shift_kind;
    const pointSel = form.elements.point_code;
    if (kindSel) kindSel.value = wish.shift_kind || '';
    if (pointSel) {
      pointSel.innerHTML = buildPointOptionsHtml(wish.shift_kind === 'dayoff' ? '' : wish.point_code, 'Любая точка');
      pointSel.disabled = wish.shift_kind === 'dayoff';
    }
    dialog.showModal();
  }

  function setupWishCellDialog() {
    const dialog = document.querySelector('#wish-cell-dialog');
    const form = document.querySelector('#wish-cell-form');
    if (!dialog || !form) return;
    form.elements.shift_kind?.addEventListener('change', () => {
      const pointSel = form.elements.point_code;
      if (!pointSel) return;
      if (form.elements.shift_kind.value === 'dayoff') {
        pointSel.value = '';
        pointSel.disabled = true;
      } else {
        pointSel.disabled = false;
      }
    });
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!editingWishDate) return;
      const kind = form.elements.shift_kind?.value || null;
      const point = kind === 'dayoff' ? null : (form.elements.point_code?.value || null);
      setDraftWish(editingWishDate, { mode: 'set', shift_kind: kind, point_code: point });
      dialog.close();
    });
    document.querySelector('#wish-cell-reset')?.addEventListener('click', () => {
      if (!editingWishDate) return;
      setDraftWish(editingWishDate, { mode: 'reset', shift_kind: null, point_code: null });
      dialog.close();
    });
  }

  function setupWishesBarAndMatrix() {
    document.querySelector('#edit-wishes-toggle')?.addEventListener('click', enterWishesMode);
    document.querySelector('#wishes-save')?.addEventListener('click', saveLocalWishes);
    document.querySelector('#wishes-discard')?.addEventListener('click', exitWishesMode);

    const bar = document.querySelector('#matrix-wishes-bar');
    bar?.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-brush-type]');
      if (!btn || !wishesMode) return;
      const action = { type: btn.dataset.brushType, value: btn.dataset.brushValue || '' };
      const status = document.querySelector('#matrix-status');
      if (isBrushActive(action)) {
        activeBrush = null;
        if (status) status.textContent = 'Кисть снята · нажмите ячейку для настройки или выберите пожелание';
      } else {
        activeBrush = action;
        if (status) status.textContent = `Выбрано «${btn.textContent.trim()}»: нажмите на нужные дни или перетащите`;
      }
      renderWishesBar();
    });
    bar?.addEventListener('dragstart', (event) => {
      const btn = event.target.closest('[data-brush-type]');
      if (!btn || !wishesMode) return;
      draggedBrush = { type: btn.dataset.brushType, value: btn.dataset.brushValue || '' };
      try {
        event.dataTransfer.effectAllowed = 'copy';
        event.dataTransfer.setData('text/plain', JSON.stringify(draggedBrush));
      } catch { /* Safari */ }
    });
    bar?.addEventListener('dragend', () => {
      draggedBrush = null;
      document.querySelectorAll('.is-wish-drop-target').forEach((el) => el.classList.remove('is-wish-drop-target'));
    });

    const matrix = document.querySelector('#calendar-grid');
    matrix?.addEventListener('click', (event) => {
      if (!wishesMode) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      event.stopPropagation();
      const dateStr = cell.dataset.wishDate;
      if (activeBrush) {
        applyAbstractionToDate(dateStr, activeBrush);
      } else {
        openWishCellDialog(dateStr);
      }
    });
    matrix?.addEventListener('dragover', (event) => {
      if (!wishesMode || !draggedBrush) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
      if (!cell.classList.contains('is-wish-drop-target')) {
        matrix.querySelectorAll('.is-wish-drop-target').forEach((el) => el.classList.remove('is-wish-drop-target'));
        cell.classList.add('is-wish-drop-target');
      }
    });
    matrix?.addEventListener('dragleave', (event) => {
      const cell = event.target.closest('[data-wish-cell]');
      if (cell) cell.classList.remove('is-wish-drop-target');
    });
    matrix?.addEventListener('drop', (event) => {
      if (!wishesMode) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      event.preventDefault();
      cell.classList.remove('is-wish-drop-target');
      let action = draggedBrush;
      if (!action && event.dataTransfer) {
        try { action = JSON.parse(event.dataTransfer.getData('text/plain')); } catch { action = null; }
      }
      if (action) applyAbstractionToDate(cell.dataset.wishDate, action);
      draggedBrush = null;
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && wishesMode && activeBrush) {
        activeBrush = null;
        renderWishesBar();
        const status = document.querySelector('#matrix-status');
        if (status) status.textContent = 'Кисть снята';
      }
    });
  }

  /* --- 3. Проверка и отображение пожеланий в режиме «Расписание» -------- */

  function cacheKey(year, month) {
    return `${year}-${month}`;
  }

  async function loadTeamWishes(year, month, force = false) {
    if (!bridge || !bridge.can('schedule_publish')) return null;
    const key = cacheKey(year, month);
    if (!force && teamWishesCache.has(key)) return teamWishesCache.get(key);
    try {
      const data = await bridge.api(`/api/schedule-wishes/team?year=${year}&month=${month}`);
      teamWishesCache.set(key, data);
      return data;
    } catch {
      return null;
    }
  }

  function getCachedTeamWishes(year, month) {
    return teamWishesCache.get(cacheKey(year, month)) || null;
  }

  function classifyShift(shift) {
    const kinds = new Set();
    if (!shift) return kinds;
    const templates = bridge?.getShiftTemplates?.() || [];
    const shiftPoint = pointCodeOf(shift.point);
    const exact = templates.find((t) => (
      t.start === shift.start && t.end === shift.end && pointCodeOf(t.point) === shiftPoint
    )) || templates.find((t) => t.start === shift.start && t.end === shift.end);
    if (exact && (exact.is_morning || exact.is_overlap || exact.is_evening)) {
      if (exact.is_morning) kinds.add('morning');
      if (exact.is_overlap) kinds.add('overlap');
      if (exact.is_evening) kinds.add('evening');
      return kinds;
    }
    const rawType = String(shift.shift_type || '').toLowerCase();
    if (rawType === 'morning') { kinds.add('morning'); return kinds; }
    if (rawType === 'hybrid' || rawType === 'overlap') { kinds.add('overlap'); return kinds; }
    if (rawType === 'evening') { kinds.add('evening'); return kinds; }
    const startHour = parseInt(String(shift.start || '').slice(0, 2), 10);
    if (Number.isFinite(startHour)) {
      if (startHour < 10) kinds.add('morning');
      else if (startHour >= 14) kinds.add('evening');
      else kinds.add('overlap');
    }
    return kinds;
  }

  function getEffectiveWishForUser(userId, dateStr, teamData = null) {
    const data = teamData || (() => {
      const cal = bridge?.getCalendarState?.();
      return cal ? getCachedTeamWishes(cal.year, cal.month) : null;
    })();
    const entry = data?.users?.[String(userId)];
    if (!entry) return { shift_kind: null, point_code: null };
    if (entry.local && Object.prototype.hasOwnProperty.call(entry.local, dateStr)) {
      const loc = entry.local[dateStr];
      return { shift_kind: loc?.shift_kind || null, point_code: loc?.point_code || null };
    }
    const wd = entry.weekdays?.[String(weekdayMon0(dateStr))];
    return { shift_kind: wd?.shift_kind || null, point_code: wd?.point_code || null };
  }

  function evaluateMonthViolations(calendarData, getEffectiveShift) {
    const violations = new Map();
    if (!calendarData) return violations;
    const teamData = getCachedTeamWishes(calendarData.year, calendarData.month);
    if (!teamData || !teamData.users) return violations;

    const tailMap = new Map(); // "empId|dateStr" -> shift
    (teamData.prev_tail_shifts || []).forEach((s) => {
      tailMap.set(`${s.employee_id}|${s.date}`, s);
    });

    const getShiftAnyDay = (empId, dateStr, firstDayStr) => {
      if (dateStr < firstDayStr) return tailMap.get(`${empId}|${dateStr}`) || null;
      return getEffectiveShift(empId, dateStr) || null;
    };

    const firstDayStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-01`;
    const employees = (calendarData.employees || []).filter(
      (person) => person.iiko_id !== null && person.iiko_id !== undefined,
    );

    employees.forEach((emp) => {
      const entry = teamData.users[String(emp.id)];
      if (!entry) return;
      const rules = { ...EMPTY_RULES, ...(entry.rules || {}) };

      for (let day = 1; day <= calendarData.days_in_month; day += 1) {
        const dateStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
        const shift = getEffectiveShift(emp.id, dateStr);
        if (!shift) continue;

        const reasons = [];
        const wish = getEffectiveWishForUser(emp.id, dateStr, teamData);
        const kinds = classifyShift(shift);

        if (wish.shift_kind === 'dayoff') {
          reasons.push('Пожелание: выходной');
        } else if (wish.shift_kind && !kinds.has(wish.shift_kind)) {
          reasons.push(`Пожелание: только ${SHIFT_KIND_LABELS[wish.shift_kind] || wish.shift_kind}`);
        }
        if (wish.point_code && pointCodeOf(shift.point) !== wish.point_code) {
          reasons.push(`Пожелание: точка ${pointLabelOf(wish.point_code)}`);
        }

        if (!rules.allow_morning_after_evening || !rules.allow_morning_after_overlap) {
          if (kinds.has('morning')) {
            const prevShift = getShiftAnyDay(emp.id, shiftDateByDays(dateStr, -1), firstDayStr);
            if (prevShift) {
              const prevKinds = classifyShift(prevShift);
              if (!rules.allow_morning_after_evening && prevKinds.has('evening')) {
                reasons.push('Не ставить утро после вечера');
              }
              if (!rules.allow_morning_after_overlap && prevKinds.has('overlap')) {
                reasons.push('Не ставить утро после пересмена');
              }
            }
          }
        }

        if (rules.max_consecutive_shifts !== null && rules.max_consecutive_shifts !== undefined) {
          const maxN = Number(rules.max_consecutive_shifts);
          let streak = 1;
          for (let back = 1; back <= 31; back += 1) {
            const prev = getShiftAnyDay(emp.id, shiftDateByDays(dateStr, -back), firstDayStr);
            if (!prev) break;
            streak += 1;
          }
          if (streak > maxN) {
            reasons.push(`Смен подряд: ${streak} (макс. ${maxN})`);
          }
        }

        if (reasons.length) {
          violations.set(`${emp.id}|${dateStr}`, reasons);
        }
      }
    });

    return violations;
  }

  function cellWishMarkup(wish, hasShift) {
    if (!wish || (!wish.shift_kind && !wish.point_code)) return '';
    const text = wishText(wish, true);
    const cls = hasShift ? 'matrix-cell-wish is-on-shift' : 'matrix-cell-wish is-on-empty';
    return `<span class="${cls}" title="Пожелание: ${esc(wishText(wish, false))}">${esc(text)}</span>`;
  }

  function setupWarningDialog() {
    const dialog = document.querySelector('#wish-warning-dialog');
    const confirmBtn = document.querySelector('#wish-warning-confirm');
    if (!dialog || !confirmBtn) return;
    confirmBtn.addEventListener('click', () => {
      const fn = pendingWarningConfirm;
      pendingWarningConfirm = null;
      dialog.close();
      if (typeof fn === 'function') fn();
    });
    dialog.addEventListener('close', () => {
      pendingWarningConfirm = null;
    });
  }

  function confirmSaveWithViolations(violationsMap, calendarData, onConfirm) {
    const dialog = document.querySelector('#wish-warning-dialog');
    const summary = document.querySelector('#wish-warning-summary');
    const list = document.querySelector('#wish-warning-list');
    if (!dialog || !list) {
      if (window.confirm('Одна или несколько смен не соответствуют пожеланиям. Продолжить?')) {
        onConfirm();
      }
      return;
    }
    const entries = [...violationsMap.entries()];
    if (summary) {
      summary.textContent = `Найдено несоответствий: ${entries.length}. Проверьте выделенные красной рамкой ячейки или продолжите сохранение.`;
    }
    const nameMap = new Map((calendarData?.employees || []).map((e) => [String(e.id), e.name]));
    const shown = entries.slice(0, 12);
    const rest = entries.length - shown.length;
    list.innerHTML = shown.map(([key, reasons]) => {
      const [empId, dateStr] = key.split('|');
      const empName = nameMap.get(empId) || 'Сотрудник';
      const dateLabel = bridge?.displayDate ? bridge.displayDate(dateStr, false) : dateStr;
      return `<div class="wish-warning-item"><strong>${esc(empName)} · ${esc(dateLabel)}</strong><span>${esc(reasons.join('; '))}</span></div>`;
    }).join('') + (rest > 0 ? `<div class="wish-warning-more">И ещё ${rest} несоответствий…</div>` : '');
    pendingWarningConfirm = onConfirm;
    dialog.showModal();
  }

  function refreshPoints() {
    renderProfileWeekdays();
    if (wishesMode) renderWishesBar();
  }

  function configure(config) {
    bridge = config;
    if (initialized) return;
    initialized = true;
    setupProfileForm();
    setupWishCellDialog();
    setupWishesBarAndMatrix();
    setupWarningDialog();
    loadProfileWishes();
  }

  window.NeftWishes = {
    configure,
    loadProfileWishes,
    isWishesMode,
    enterWishesMode,
    exitWishesMode,
    loadLocalWishes,
    renderWishesMatrix,
    loadTeamWishes,
    getEffectiveWishForUser,
    evaluateMonthViolations,
    cellWishMarkup,
    confirmSaveWithViolations,
    refreshPoints,
    wishText,
  };
})();
