/* Crew Desk — пожелания сотрудников по графику смен (window.NeftWishes).
 *
 * Поддерживает множественный выбор времени смены (`shift_kinds`) и точек
 * (`point_codes`) в трёх режимах:
 *   1. Личная страница (`#schedule-wishes-panel`): системные пожелания Пн–Вс,
 *      флаги «утро после вечера / пересмена», слайдер максимума смен подряд.
 *   2. Режим «Пожелания» на странице графика: классический полномесячный
 *      календарь ПН–ВС (`#wishes-month-cal`), комбинируемая кисть мультивыбора
 *      (время + точки одновременно), drag-and-drop чипов и диалог дня.
 *   3. Режим «Расписание»: отображение пожеланий под сменой, шкала часовой
 *      нагрузки с понедельной экстраполяцией, красная рамка несоответствий и
 *      зелёная/красная подсветка совместимости при выборе шаблона и переносе.
 */
(() => {
  'use strict';

  const WEEKDAY_LABELS = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье'];
  const WEEKDAY_SHORT = ['ПН', 'ВТ', 'СР', 'ЧТ', 'ПТ', 'СБ', 'ВС'];
  const WORK_KINDS = ['morning', 'overlap', 'evening'];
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
  const DEFAULT_WORKLOAD = { min_hours: 80, opt_hours: 130, max_hours: 170 };

  let bridge = null;
  let initialized = false;

  let profileWishes = { rules: { ...EMPTY_RULES }, weekdays: emptyWeekdays() };

  let wishesMode = false;
  let localWishesData = null; // { year, month, rules, weekdays, local }
  const wishesDraft = new Map(); // dateStr -> { mode: 'set'|'reset', shift_kinds: [], point_codes: [] }
  // Комбинируемая кисть: 'idle' | 'compose' | 'clear' | 'system'
  let brush = { mode: 'idle', shift_kinds: [], point_codes: [] };
  let draggedChip = null; // { type: 'kind'|'point'|'clear'|'system', value?: string }

  let editingWishDate = null;
  let dialogDraft = { shift_kinds: [], point_codes: [] };

  const teamWishesCache = new Map(); // "YYYY-M" -> { year, month, users, prev_tail_shifts }
  let pendingWarningConfirm = null;

  function emptyWish() {
    return { shift_kinds: [], point_codes: [] };
  }

  function emptyWeekdays() {
    const out = {};
    for (let i = 0; i < 7; i += 1) out[String(i)] = emptyWish();
    return out;
  }

  function normalizeWishObj(raw) {
    if (!raw || typeof raw !== 'object') return emptyWish();
    let kinds = [];
    if (Array.isArray(raw.shift_kinds)) {
      kinds = raw.shift_kinds.map((k) => String(k || '').trim().toLowerCase()).filter(Boolean);
    } else if (raw.shift_kind) {
      kinds = [String(raw.shift_kind).trim().toLowerCase()];
    }
    if (kinds.includes('dayoff')) return { shift_kinds: ['dayoff'], point_codes: [] };
    const orderedKinds = WORK_KINDS.filter((k) => kinds.includes(k));

    let points = [];
    if (Array.isArray(raw.point_codes)) {
      points = raw.point_codes.map((p) => pointCodeOf(p)).filter(Boolean);
    } else if (raw.point_code) {
      const code = pointCodeOf(raw.point_code);
      if (code) points = [code];
    }
    const uniquePoints = [...new Set(points)];
    return { shift_kinds: orderedKinds, point_codes: uniquePoints };
  }

  function hasWishContent(wish) {
    if (!wish) return false;
    return (wish.shift_kinds?.length || 0) > 0 || (wish.point_codes?.length || 0) > 0;
  }

  function wishesEqual(a, b) {
    const na = normalizeWishObj(a);
    const nb = normalizeWishObj(b);
    if (na.shift_kinds.length !== nb.shift_kinds.length) return false;
    if (na.point_codes.length !== nb.point_codes.length) return false;
    for (let i = 0; i < na.shift_kinds.length; i += 1) {
      if (na.shift_kinds[i] !== nb.shift_kinds[i]) return false;
    }
    const setB = new Set(nb.point_codes);
    return na.point_codes.every((p) => setB.has(p));
  }

  function toggleKindInList(list, kind) {
    const current = Array.isArray(list) ? list : [];
    if (kind === 'dayoff') {
      return current.includes('dayoff') ? [] : ['dayoff'];
    }
    const withoutDayoff = current.filter((k) => k !== 'dayoff');
    const next = withoutDayoff.includes(kind)
      ? withoutDayoff.filter((k) => k !== kind)
      : [...withoutDayoff, kind];
    return WORK_KINDS.filter((k) => next.includes(k));
  }

  function togglePointInList(list, code) {
    const normalized = pointCodeOf(code);
    if (!normalized) return Array.isArray(list) ? [...list] : [];
    const current = Array.isArray(list) ? list : [];
    return current.includes(normalized)
      ? current.filter((p) => p !== normalized)
      : [...current, normalized];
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

  function shiftDurationHours(start, end) {
    const sp = String(start || '').split(':').map(Number);
    const ep = String(end || '').split(':').map(Number);
    if (sp.length < 2 || ep.length < 2 || sp.some(Number.isNaN) || ep.some(Number.isNaN)) return 0;
    const sMin = sp[0] * 60 + sp[1];
    let eMin = ep[0] * 60 + ep[1];
    if (eMin <= sMin) eMin += 24 * 60;
    return (eMin - sMin) / 60;
  }

  function formatConsecutiveLabel(sliderVal) {
    const n = Number(sliderVal);
    if (!Number.isFinite(n) || n >= 8) return '∞ (без ограничений)';
    if (n === 1) return '1 смена';
    if (n >= 2 && n <= 4) return `${n} смены`;
    return `${n} смен`;
  }

  function wishText(rawWish, compact = false) {
    const wish = normalizeWishObj(rawWish);
    if (!hasWishContent(wish)) return 'Без разницы';
    if (wish.shift_kinds.includes('dayoff')) return compact ? 'Вых' : 'Выходной';
    const labels = compact ? SHIFT_KIND_SHORT : SHIFT_KIND_LABELS;
    const parts = [];
    if (wish.shift_kinds.length) {
      parts.push(wish.shift_kinds.map((k) => labels[k] || k).join(compact ? '/' : ', '));
    }
    if (wish.point_codes.length) {
      parts.push(wish.point_codes.map(pointLabelOf).join(compact ? '/' : ', '));
    }
    return parts.join(' · ') || 'Без разницы';
  }

  function renderMultiChipGroupHtml(wish, { attrPrefix, idxAttr = '' }) {
    const w = normalizeWishObj(wish);
    const isDayOff = w.shift_kinds.includes('dayoff');
    const kindBtns = [...WORK_KINDS, 'dayoff'].map((kind) => {
      const selected = w.shift_kinds.includes(kind) ? ' is-selected' : '';
      const cls = kind === 'dayoff' ? ' is-dayoff' : '';
      return `<button type="button" class="wish-toggle-chip${cls}${selected}" ${idxAttr} ${attrPrefix}-kind="${kind}" aria-pressed="${selected ? 'true' : 'false'}">${SHIFT_KIND_LABELS[kind]}</button>`;
    }).join('');
    const pointBtns = pointsList().map((pt) => {
      const code = String(pt.code || '');
      const selected = !isDayOff && w.point_codes.includes(code) ? ' is-selected' : '';
      return `<button type="button" class="wish-toggle-chip is-point${selected}" ${idxAttr} ${attrPrefix}-point="${esc(code)}"${pointStyleOf(code)} aria-pressed="${selected ? 'true' : 'false'}">${pointSwatchOf(code)}${esc(pt.title_alias || pt.title || code)}</button>`;
    }).join('');
    return { kindBtns, pointBtns };
  }

  /* --- 1. Системные пожелания в личной странице ------------------------- */

  function renderProfileWeekdays() {
    const container = document.querySelector('#wishes-weekdays-list');
    if (!container) return;
    const wdMap = profileWishes.weekdays || emptyWeekdays();
    container.innerHTML = WEEKDAY_LABELS.map((label, idx) => {
      const item = normalizeWishObj(wdMap[String(idx)]);
      const { kindBtns, pointBtns } = renderMultiChipGroupHtml(item, {
        attrPrefix: 'data-wd',
        idxAttr: `data-wd-idx="${idx}"`,
      });
      const summary = hasWishContent(item) ? wishText(item, false) : 'Без разницы';
      return `
        <div class="wishes-weekday-row" data-wish-weekday="${idx}">
          <div class="wishes-weekday-head">
            <span class="wishes-weekday-name">${label}</span>
            <span class="wishes-weekday-summary">${esc(summary)}</span>
          </div>
          <div class="wishes-weekday-groups">
            <div class="wish-multi-chips">${kindBtns}</div>
            <div class="wish-multi-chips">${pointBtns}</div>
          </div>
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

  async function loadProfileWishes() {
    const form = document.querySelector('#schedule-wishes-form');
    if (!form || !bridge) return;
    try {
      const data = await bridge.api('/api/schedule-wishes/me');
      const wd = emptyWeekdays();
      Object.entries(data.weekdays || {}).forEach(([k, v]) => {
        wd[String(k)] = normalizeWishObj(v);
      });
      profileWishes = {
        rules: { ...EMPTY_RULES, ...(data.rules || {}) },
        weekdays: wd,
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
    document.querySelector('#wishes-weekdays-list')?.addEventListener('click', (event) => {
      const kindBtn = event.target.closest('[data-wd-kind]');
      const pointBtn = event.target.closest('[data-wd-point]');
      if (!kindBtn && !pointBtn) return;
      const idx = String((kindBtn || pointBtn).dataset.wdIdx);
      const cur = normalizeWishObj(profileWishes.weekdays[idx]);
      if (kindBtn) {
        const nextKinds = toggleKindInList(cur.shift_kinds, kindBtn.dataset.wdKind);
        profileWishes.weekdays[idx] = {
          shift_kinds: nextKinds,
          point_codes: nextKinds.includes('dayoff') ? [] : cur.point_codes,
        };
      } else if (pointBtn) {
        const nextKinds = cur.shift_kinds.filter((k) => k !== 'dayoff');
        const nextPoints = togglePointInList(cur.point_codes, pointBtn.dataset.wdPoint);
        profileWishes.weekdays[idx] = {
          shift_kinds: nextKinds,
          point_codes: nextPoints,
        };
      }
      renderProfileWeekdays();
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
        const wd = emptyWeekdays();
        Object.entries(saved.weekdays || {}).forEach(([k, v]) => {
          wd[String(k)] = normalizeWishObj(v);
        });
        profileWishes = {
          rules: { ...EMPTY_RULES, ...(saved.rules || {}) },
          weekdays: wd,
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

  /* --- 2. Локальные пожелания: полномесячный календарь и мульти-кисть --- */

  function isWishesMode() {
    return wishesMode;
  }

  function effectiveLocalWish(dateStr) {
    const sys = normalizeWishObj(localWishesData?.weekdays?.[String(weekdayMon0(dateStr))]);
    const savedLocalRaw = localWishesData?.local?.[dateStr];
    const hasSavedLocal = savedLocalRaw !== undefined;
    const savedLocal = hasSavedLocal ? normalizeWishObj(savedLocalRaw) : null;
    const draft = wishesDraft.get(dateStr);
    if (draft) {
      if (draft.mode === 'reset') {
        const hasSys = hasWishContent(sys);
        return { ...sys, source: hasSys ? 'system' : 'default', pending: true };
      }
      return {
        shift_kinds: [...draft.shift_kinds],
        point_codes: [...draft.point_codes],
        source: 'local',
        pending: true,
      };
    }
    if (hasSavedLocal) {
      return { ...savedLocal, source: 'local', pending: false };
    }
    const hasSys = hasWishContent(sys);
    return { ...sys, source: hasSys ? 'system' : 'default', pending: false };
  }

  function updateWishesToolbar() {
    const tools = document.querySelector('#matrix-wishes-tools');
    if (tools) tools.hidden = !wishesMode;
    const saveBtn = document.querySelector('#wishes-save');
    if (saveBtn) saveBtn.disabled = !wishesMode || wishesDraft.size === 0;
  }

  function updateBrushStatus() {
    const status = document.querySelector('#matrix-status');
    if (!status || !wishesMode) return;
    if (brush.mode === 'clear') {
      status.textContent = 'Кисть: Без разницы — нажимайте на нужные дни месяца';
    } else if (brush.mode === 'system') {
      status.textContent = 'Кисть: Как в профиле — нажимайте на нужные дни месяца';
    } else if (brush.mode === 'compose') {
      status.textContent = `Кисть: ${wishText(brush, false)} — нажимайте на дни (можно сочетать время и точки)`;
    } else {
      status.textContent = 'Выберите время/точки для кисти, перетащите чип на день или нажмите день для настройки';
    }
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
    const chipBtn = (type, value, label, active, extraHtml = '', title = '') => {
      const valAttr = value ? ` data-brush-value="${esc(value)}"` : '';
      const styleAttr = type === 'point' && value && value !== 'any' ? pointStyleOf(value) : '';
      const classPoint = type === 'point' && value && value !== 'any' ? ' is-point-chip' : '';
      const activeCls = active ? ' is-active' : '';
      return `<button type="button" class="matrix-template wishes-chip${classPoint}${activeCls}" draggable="true" data-brush-type="${esc(type)}"${valAttr}${styleAttr} aria-pressed="${active ? 'true' : 'false'}" title="${esc(title || label)}">${extraHtml}${esc(label)}</button>`;
    };

    const isCompose = brush.mode === 'compose';
    const timeChips = [
      chipBtn('kind', 'morning', 'Утро', isCompose && brush.shift_kinds.includes('morning'), '', 'Переключить «Утро»'),
      chipBtn('kind', 'overlap', 'Пересмен', isCompose && brush.shift_kinds.includes('overlap'), '', 'Переключить «Пересмен»'),
      chipBtn('kind', 'evening', 'Вечер', isCompose && brush.shift_kinds.includes('evening'), '', 'Переключить «Вечер»'),
      chipBtn('kind', 'dayoff', 'Выходной', isCompose && brush.shift_kinds.includes('dayoff'), '', 'Пожелание: выходной'),
      chipBtn('kind', 'any', 'Любое время', isCompose && brush.shift_kinds.length === 0 && brush.point_codes.length > 0, '', 'Сбросить выбор времени'),
    ].join('');

    const pointChips = [
      ...pointsList().map((pt) => chipBtn(
        'point',
        pt.code,
        pt.title_alias || pt.title || pt.code,
        isCompose && brush.point_codes.includes(pointCodeOf(pt.code)),
        pointSwatchOf(pt.code),
        `Переключить точку: ${pt.title || pt.title_alias}`,
      )),
      chipBtn('point', 'any', 'Любая точка', isCompose && brush.point_codes.length === 0 && brush.shift_kinds.length > 0 && !brush.shift_kinds.includes('dayoff'), '', 'Сбросить выбор точек'),
    ].join('');

    const resetChips = [
      chipBtn('clear', '', 'Без разницы', brush.mode === 'clear', '', 'Локально поставить «без разницы»'),
      chipBtn('system', '', 'Как в профиле', brush.mode === 'system', '', 'Сбросить к системному пожеланию'),
    ].join('');

    bar.innerHTML = `
      <div class="wishes-bar-group"><span class="matrix-templates-label">ВРЕМЯ</span>${timeChips}</div>
      <div class="wishes-bar-group"><span class="matrix-templates-label">ТОЧКА</span>${pointChips}</div>
      <div class="wishes-bar-group"><span class="matrix-templates-label">СБРОС</span>${resetChips}</div>
    `;
  }

  function applyChipToggleToBrush(type, value) {
    if (type === 'clear') {
      brush = brush.mode === 'clear'
        ? { mode: 'idle', shift_kinds: [], point_codes: [] }
        : { mode: 'clear', shift_kinds: [], point_codes: [] };
    } else if (type === 'system') {
      brush = brush.mode === 'system'
        ? { mode: 'idle', shift_kinds: [], point_codes: [] }
        : { mode: 'system', shift_kinds: [], point_codes: [] };
    } else if (type === 'kind') {
      if (value === 'any') {
        const nextPoints = brush.mode === 'compose' ? [...brush.point_codes] : [];
        brush = nextPoints.length
          ? { mode: 'compose', shift_kinds: [], point_codes: nextPoints }
          : { mode: 'idle', shift_kinds: [], point_codes: [] };
      } else {
        const baseKinds = brush.mode === 'compose' ? brush.shift_kinds : [];
        const basePoints = brush.mode === 'compose' ? brush.point_codes : [];
        const nextKinds = toggleKindInList(baseKinds, value);
        const nextPoints = nextKinds.includes('dayoff') ? [] : [...basePoints];
        brush = (nextKinds.length || nextPoints.length)
          ? { mode: 'compose', shift_kinds: nextKinds, point_codes: nextPoints }
          : { mode: 'idle', shift_kinds: [], point_codes: [] };
      }
    } else if (type === 'point') {
      if (value === 'any') {
        const nextKinds = brush.mode === 'compose' ? [...brush.shift_kinds] : [];
        brush = nextKinds.length
          ? { mode: 'compose', shift_kinds: nextKinds, point_codes: [] }
          : { mode: 'idle', shift_kinds: [], point_codes: [] };
      } else {
        const baseKinds = brush.mode === 'compose' ? brush.shift_kinds.filter((k) => k !== 'dayoff') : [];
        const basePoints = brush.mode === 'compose' ? brush.point_codes : [];
        const nextPoints = togglePointInList(basePoints, value);
        brush = (baseKinds.length || nextPoints.length)
          ? { mode: 'compose', shift_kinds: baseKinds, point_codes: nextPoints }
          : { mode: 'idle', shift_kinds: [], point_codes: [] };
      }
    }
    renderWishesBar();
    updateBrushStatus();
  }

  function applyDroppedChipToDate(dateStr, action) {
    if (!dateStr || !action) return;
    if (action.type === 'clear') {
      setDraftWish(dateStr, { mode: 'set', shift_kinds: [], point_codes: [] });
      return;
    }
    if (action.type === 'system') {
      setDraftWish(dateStr, { mode: 'reset', shift_kinds: [], point_codes: [] });
      return;
    }
    const cur = effectiveLocalWish(dateStr);
    if (action.type === 'kind') {
      if (action.value === 'any') {
        setDraftWish(dateStr, { mode: 'set', shift_kinds: [], point_codes: [...cur.point_codes] });
        return;
      }
      const nextKinds = toggleKindInList(cur.shift_kinds, action.value);
      const nextPoints = nextKinds.includes('dayoff') ? [] : [...cur.point_codes];
      setDraftWish(dateStr, { mode: 'set', shift_kinds: nextKinds, point_codes: nextPoints });
      return;
    }
    if (action.type === 'point') {
      if (action.value === 'any') {
        setDraftWish(dateStr, { mode: 'set', shift_kinds: [...cur.shift_kinds], point_codes: [] });
        return;
      }
      const nextKinds = cur.shift_kinds.filter((k) => k !== 'dayoff');
      const nextPoints = togglePointInList(cur.point_codes, action.value);
      setDraftWish(dateStr, { mode: 'set', shift_kinds: nextKinds, point_codes: nextPoints });
    }
  }

  function setDraftWish(dateStr, entry) {
    const savedLocalRaw = localWishesData?.local?.[dateStr];
    if (entry.mode === 'reset' && savedLocalRaw === undefined) {
      wishesDraft.delete(dateStr);
    } else if (entry.mode === 'set' && savedLocalRaw !== undefined && wishesEqual(savedLocalRaw, entry)) {
      wishesDraft.delete(dateStr);
    } else {
      wishesDraft.set(dateStr, {
        mode: entry.mode,
        shift_kinds: [...(entry.shift_kinds || [])],
        point_codes: [...(entry.point_codes || [])],
      });
    }
    updateWishesToolbar();
    bridge?.renderCalendar();
  }

  async function loadLocalWishes(year, month) {
    if (!bridge) return;
    try {
      const data = await bridge.api(`/api/schedule-wishes/local?year=${year}&month=${month}`);
      const wd = emptyWeekdays();
      Object.entries(data.weekdays || {}).forEach(([k, v]) => {
        wd[String(k)] = normalizeWishObj(v);
      });
      const local = {};
      Object.entries(data.local || {}).forEach(([k, v]) => {
        local[k] = normalizeWishObj(v);
      });
      localWishesData = { year, month, rules: { ...EMPTY_RULES, ...(data.rules || {}) }, weekdays: wd, local };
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
    brush = { mode: 'idle', shift_kinds: [], point_codes: [] };
    document.body.classList.add('calendar-wishes-mode');
    bridge.updateEditControls();
    updateWishesToolbar();
    renderWishesBar();
    updateBrushStatus();
    bridge.renderCalendar();
    await loadLocalWishes(cal.year, cal.month);
  }

  function exitWishesMode() {
    wishesMode = false;
    wishesDraft.clear();
    brush = { mode: 'idle', shift_kinds: [], point_codes: [] };
    draggedChip = null;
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
      shift_kinds: entry.mode === 'reset' ? [] : entry.shift_kinds,
      point_codes: entry.mode === 'reset' ? [] : entry.point_codes,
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

  function renderWishesMonthCalendar(data) {
    const host = document.querySelector('#wishes-month-cal');
    if (!host || !data) return;
    const monthTitle = document.querySelector('#calendar-month-title');
    if (monthTitle) monthTitle.textContent = `${bridge.monthNames[data.month - 1]} ${data.year}`;

    const today = bridge.localDateString(new Date());
    const nonWorkingSet = new Set(data.non_working_dates || []);
    const holidayMap = new Map((data.holidays || []).map((h) => [h.date, h]));
    const headHtml = WEEKDAY_SHORT.map((wd, idx) => (
      `<div class="wishes-month-head-cell${idx >= 5 ? ' is-weekend' : ''}">${wd}</div>`
    )).join('');

    const blanks = Array.from({ length: data.first_weekday }, () => (
      '<div class="wishes-day-blank" aria-hidden="true"></div>'
    )).join('');

    const dayTiles = Array.from({ length: data.days_in_month }, (_, index) => {
      const day = index + 1;
      const dateStr = `${data.year}-${String(data.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
      const wish = effectiveLocalWish(dateStr);
      const isDayOff = wish.shift_kinds.includes('dayoff');
      const hasValue = hasWishContent(wish);
      const wdIdx = (data.first_weekday + index) % 7;
      const holiday = holidayMap.get(dateStr) || null;
      const isNonWorking = wdIdx >= 5 || nonWorkingSet.has(dateStr);
      const classes = [
        'wishes-day-tile',
        isNonWorking ? 'is-weekend' : '',
        holiday ? 'is-holiday' : '',
        dateStr === today ? 'is-today' : '',
        wish.source === 'local' ? 'is-local-wish' : (wish.source === 'system' ? 'is-system-wish' : 'is-default-wish'),
        isDayOff ? 'is-dayoff-wish' : '',
        wish.pending ? 'is-pending' : '',
      ].filter(Boolean).join(' ');

      const holidayHtml = holiday
        ? `<span class="wishes-day-holiday" title="${esc(holiday.name)}">${esc(holiday.name)}</span>`
        : '';

      let pillsHtml = '';
      if (!hasValue) {
        pillsHtml = '<span class="wishes-day-empty">Без разницы</span>';
      } else if (isDayOff) {
        pillsHtml = '<span class="wishes-day-pill is-dayoff">Выходной</span>';
      } else {
        const kPills = wish.shift_kinds.map((k) => (
          `<span class="wishes-day-pill is-kind">${esc(SHIFT_KIND_SHORT[k] || k)}</span>`
        )).join('');
        const pPills = wish.point_codes.map((code) => (
          `<span class="wishes-day-pill is-point"${pointStyleOf(code)}>${esc(pointLabelOf(code))}</span>`
        )).join('');
        pillsHtml = `<div class="wishes-day-pills">${kPills}${pPills}</div>`;
      }

      const originBadge = wish.source === 'system'
        ? '<span class="wishes-day-origin">проф</span>'
        : (wish.source === 'local' ? '<span class="wishes-day-origin is-local" aria-label="Локальное пожелание"></span>' : '');
      const sourceLabel = wish.source === 'local' ? 'Локальное пожелание' : (wish.source === 'system' ? 'Из профиля' : 'Без разницы');
      const titleText = holiday
        ? `${holiday.name} · ${sourceLabel}: ${wishText(wish, false)}`
        : `${sourceLabel}: ${wishText(wish, false)}`;

      return `<button type="button" class="${classes}" data-wish-cell data-wish-date="${dateStr}" title="${esc(titleText)}" aria-label="${day} ${esc(bridge.monthNames[data.month - 1])}: ${esc(titleText)}">
        <span class="wishes-day-top"><strong>${day}</strong>${originBadge}</span>
        ${holidayHtml}
        ${pillsHtml}
      </button>`;
    }).join('');

    host.innerHTML = `<div class="wishes-month-head">${headHtml}</div><div class="wishes-month-grid">${blanks}${dayTiles}</div>`;

    const summaryNode = document.querySelector('#matrix-summary');
    if (summaryNode) summaryNode.textContent = `Режим пожеланий · ${bridge.monthNames[data.month - 1]}`;
  }

  /* --- Диалог точной настройки дня (мультивыбор чипов) ------------------ */

  function renderWishDialogChips() {
    const kindsHost = document.querySelector('#wish-cell-kinds');
    const pointsHost = document.querySelector('#wish-cell-points');
    if (!kindsHost || !pointsHost) return;
    const { kindBtns, pointBtns } = renderMultiChipGroupHtml(dialogDraft, { attrPrefix: 'data-dlg' });
    kindsHost.innerHTML = kindBtns;
    pointsHost.innerHTML = pointBtns;
  }

  function openWishCellDialog(dateStr) {
    const dialog = document.querySelector('#wish-cell-dialog');
    if (!dialog) return;
    editingWishDate = dateStr;
    const wish = effectiveLocalWish(dateStr);
    dialogDraft = {
      shift_kinds: [...wish.shift_kinds],
      point_codes: [...wish.point_codes],
    };
    const title = document.querySelector('#wish-cell-title');
    if (title) title.textContent = bridge.displayDate ? bridge.displayDate(dateStr, true) : dateStr;
    const sourceNode = document.querySelector('#wish-cell-source');
    if (sourceNode) {
      sourceNode.textContent = wish.source === 'local'
        ? 'Локальное пожелание на эту дату. Если ничего не выбрать — «Без разницы».'
        : (wish.source === 'system'
          ? 'Сейчас действует системное пожелание из личного кабинета.'
          : 'Сейчас указано «Без разницы».');
    }
    renderWishDialogChips();
    dialog.showModal();
  }

  function setupWishCellDialog() {
    const dialog = document.querySelector('#wish-cell-dialog');
    const form = document.querySelector('#wish-cell-form');
    if (!dialog || !form) return;
    form.addEventListener('click', (event) => {
      const kindBtn = event.target.closest('[data-dlg-kind]');
      const pointBtn = event.target.closest('[data-dlg-point]');
      if (!kindBtn && !pointBtn) return;
      if (kindBtn) {
        const nextKinds = toggleKindInList(dialogDraft.shift_kinds, kindBtn.dataset.dlgKind);
        dialogDraft = {
          shift_kinds: nextKinds,
          point_codes: nextKinds.includes('dayoff') ? [] : [...dialogDraft.point_codes],
        };
      } else if (pointBtn) {
        dialogDraft = {
          shift_kinds: dialogDraft.shift_kinds.filter((k) => k !== 'dayoff'),
          point_codes: togglePointInList(dialogDraft.point_codes, pointBtn.dataset.dlgPoint),
        };
      }
      renderWishDialogChips();
    });
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (!editingWishDate) return;
      setDraftWish(editingWishDate, {
        mode: 'set',
        shift_kinds: [...dialogDraft.shift_kinds],
        point_codes: [...dialogDraft.point_codes],
      });
      dialog.close();
    });
    document.querySelector('#wish-cell-reset')?.addEventListener('click', () => {
      if (!editingWishDate) return;
      setDraftWish(editingWishDate, { mode: 'reset', shift_kinds: [], point_codes: [] });
      dialog.close();
    });
  }

  function setupWishesBarAndCalendar() {
    document.querySelector('#edit-wishes-toggle')?.addEventListener('click', enterWishesMode);
    document.querySelector('#wishes-save')?.addEventListener('click', saveLocalWishes);
    document.querySelector('#wishes-discard')?.addEventListener('click', exitWishesMode);
    document.querySelector('#wishes-open-system')?.addEventListener('click', () => {
      if (wishesDraft.size > 0 && !window.confirm('Есть несохранённые локальные пожелания. Перейти к системным без сохранения?')) {
        return;
      }
      exitWishesMode();
      bridge?.openSystemWishes?.();
    });

    const bar = document.querySelector('#matrix-wishes-bar');
    bar?.addEventListener('click', (event) => {
      const btn = event.target.closest('[data-brush-type]');
      if (!btn || !wishesMode) return;
      applyChipToggleToBrush(btn.dataset.brushType, btn.dataset.brushValue || '');
    });
    bar?.addEventListener('dragstart', (event) => {
      const btn = event.target.closest('[data-brush-type]');
      if (!btn || !wishesMode) return;
      draggedChip = { type: btn.dataset.brushType, value: btn.dataset.brushValue || '' };
      try {
        event.dataTransfer.effectAllowed = 'copy';
        event.dataTransfer.setData('text/plain', JSON.stringify(draggedChip));
      } catch { /* Safari */ }
    });
    bar?.addEventListener('dragend', () => {
      draggedChip = null;
      document.querySelectorAll('.is-wish-drop-target').forEach((el) => el.classList.remove('is-wish-drop-target'));
    });

    const host = document.querySelector('#wishes-month-cal');
    host?.addEventListener('click', (event) => {
      if (!wishesMode) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      const dateStr = cell.dataset.wishDate;
      if (brush.mode === 'compose') {
        setDraftWish(dateStr, {
          mode: 'set',
          shift_kinds: [...brush.shift_kinds],
          point_codes: [...brush.point_codes],
        });
      } else if (brush.mode === 'clear') {
        setDraftWish(dateStr, { mode: 'set', shift_kinds: [], point_codes: [] });
      } else if (brush.mode === 'system') {
        setDraftWish(dateStr, { mode: 'reset', shift_kinds: [], point_codes: [] });
      } else {
        openWishCellDialog(dateStr);
      }
    });
    host?.addEventListener('dragover', (event) => {
      if (!wishesMode || !draggedChip) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
      if (!cell.classList.contains('is-wish-drop-target')) {
        host.querySelectorAll('.is-wish-drop-target').forEach((el) => el.classList.remove('is-wish-drop-target'));
        cell.classList.add('is-wish-drop-target');
      }
    });
    host?.addEventListener('dragleave', (event) => {
      const cell = event.target.closest('[data-wish-cell]');
      if (cell) cell.classList.remove('is-wish-drop-target');
    });
    host?.addEventListener('drop', (event) => {
      if (!wishesMode) return;
      const cell = event.target.closest('[data-wish-cell]');
      if (!cell) return;
      event.preventDefault();
      cell.classList.remove('is-wish-drop-target');
      let action = draggedChip;
      if (!action && event.dataTransfer) {
        try { action = JSON.parse(event.dataTransfer.getData('text/plain')); } catch { action = null; }
      }
      if (action) applyDroppedChipToDate(cell.dataset.wishDate, action);
      draggedChip = null;
    });

    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && wishesMode && brush.mode !== 'idle') {
        brush = { mode: 'idle', shift_kinds: [], point_codes: [] };
        renderWishesBar();
        updateBrushStatus();
      }
    });
  }

  /* --- 3. Проверка, совместимость и нагрузка в режиме «Расписание» ------ */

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
    if (!entry) return emptyWish();
    if (entry.local && Object.prototype.hasOwnProperty.call(entry.local, dateStr)) {
      return normalizeWishObj(entry.local[dateStr]);
    }
    return normalizeWishObj(entry.weekdays?.[String(weekdayMon0(dateStr))]);
  }

  function checkShiftAgainstWish(shift, wish) {
    const reasons = [];
    const w = normalizeWishObj(wish);
    if (!shift) return reasons;
    const kinds = classifyShift(shift);
    if (w.shift_kinds.includes('dayoff')) {
      reasons.push('Пожелание: выходной');
    } else if (w.shift_kinds.length > 0 && !w.shift_kinds.some((k) => kinds.has(k))) {
      reasons.push(`Пожелание: ${w.shift_kinds.map((k) => SHIFT_KIND_LABELS[k] || k).join(', ')}`);
    }
    if (w.point_codes.length > 0 && !w.point_codes.includes(pointCodeOf(shift.point))) {
      reasons.push(`Пожелание: точка ${w.point_codes.map(pointLabelOf).join(', ')}`);
    }
    return reasons;
  }

  function buildTailMap(teamData) {
    const tailMap = new Map();
    (teamData?.prev_tail_shifts || []).forEach((s) => {
      tailMap.set(`${s.employee_id}|${s.date}`, s);
    });
    return tailMap;
  }

  function evaluateMonthViolations(calendarData, getEffectiveShift) {
    const violations = new Map();
    if (!calendarData) return violations;
    const teamData = getCachedTeamWishes(calendarData.year, calendarData.month);
    if (!teamData || !teamData.users) return violations;

    const tailMap = buildTailMap(teamData);
    const firstDayStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-01`;
    const getShiftAnyDay = (empId, dateStr) => (
      dateStr < firstDayStr ? (tailMap.get(`${empId}|${dateStr}`) || null) : (getEffectiveShift(empId, dateStr) || null)
    );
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

        const wish = getEffectiveWishForUser(emp.id, dateStr, teamData);
        const reasons = checkShiftAgainstWish(shift, wish);
        const kinds = classifyShift(shift);

        if ((!rules.allow_morning_after_evening || !rules.allow_morning_after_overlap) && kinds.has('morning')) {
          const prevShift = getShiftAnyDay(emp.id, shiftDateByDays(dateStr, -1));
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

        if (rules.max_consecutive_shifts !== null && rules.max_consecutive_shifts !== undefined) {
          const maxN = Number(rules.max_consecutive_shifts);
          let streak = 1;
          for (let back = 1; back <= 31; back += 1) {
            if (!getShiftAnyDay(emp.id, shiftDateByDays(dateStr, -back))) break;
            streak += 1;
          }
          if (streak > maxN) reasons.push(`Смен подряд: ${streak} (макс. ${maxN})`);
        }

        if (reasons.length) violations.set(`${emp.id}|${dateStr}`, reasons);
      }
    });

    return violations;
  }

  function evaluateCandidateCompatibility(calendarData, getEffectiveShift, candidate, dragSource = null) {
    const result = new Map();
    if (!calendarData || !candidate) return result;
    const teamData = getCachedTeamWishes(calendarData.year, calendarData.month);
    if (!teamData || !teamData.users) return result;

    const tailMap = buildTailMap(teamData);
    const firstDayStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-01`;
    const lastDayStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(calendarData.days_in_month).padStart(2, '0')}`;
    const employees = (calendarData.employees || []).filter(
      (person) => person.iiko_id !== null && person.iiko_id !== undefined,
    );

    // Шаблон «Выходной»: подсвечиваем зелёным дни, где сотрудник просит выходной.
    if (candidate.builtin) {
      employees.forEach((emp) => {
        for (let day = 1; day <= calendarData.days_in_month; day += 1) {
          const dateStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
          const wish = getEffectiveWishForUser(emp.id, dateStr, teamData);
          if (wish.shift_kinds.includes('dayoff')) {
            result.set(`${emp.id}|${dateStr}`, 'good');
          }
        }
      });
      return result;
    }

    const candKinds = classifyShift(candidate);
    const candPoint = pointCodeOf(candidate.point);
    const candNormalized = {
      start: candidate.start,
      end: candidate.end,
      point: candPoint,
      shift_type: candidate.shift_type,
    };

    employees.forEach((emp) => {
      const entry = teamData.users[String(emp.id)];
      if (!entry) return;
      const rules = { ...EMPTY_RULES, ...(entry.rules || {}) };

      for (let day = 1; day <= calendarData.days_in_month; day += 1) {
        const dateStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
        const cellKey = `${emp.id}|${dateStr}`;
        if (dragSource && Number(dragSource.employeeId) === Number(emp.id) && dragSource.date === dateStr) {
          continue;
        }
        const targetExisting = getEffectiveShift(emp.id, dateStr) || null;
        const simShiftAt = (simEmpId, simDate) => {
          if (Number(simEmpId) === Number(emp.id) && simDate === dateStr) return candNormalized;
          if (dragSource && Number(simEmpId) === Number(dragSource.employeeId) && simDate === dragSource.date) {
            return targetExisting;
          }
          if (simDate < firstDayStr) return tailMap.get(`${simEmpId}|${simDate}`) || null;
          if (simDate > lastDayStr) return null;
          return getEffectiveShift(simEmpId, simDate) || null;
        };

        const wish = getEffectiveWishForUser(emp.id, dateStr, teamData);
        const reasons = checkShiftAgainstWish(candNormalized, wish);

        if (!reasons.length && (!rules.allow_morning_after_evening || !rules.allow_morning_after_overlap)) {
          if (candKinds.has('morning')) {
            const prevShift = simShiftAt(emp.id, shiftDateByDays(dateStr, -1));
            if (prevShift) {
              const pk = classifyShift(prevShift);
              if (!rules.allow_morning_after_evening && pk.has('evening')) reasons.push('after_evening');
              if (!rules.allow_morning_after_overlap && pk.has('overlap')) reasons.push('after_overlap');
            }
          }
          if (!reasons.length && (candKinds.has('evening') || candKinds.has('overlap'))) {
            const nextShift = simShiftAt(emp.id, shiftDateByDays(dateStr, 1));
            if (nextShift && classifyShift(nextShift).has('morning')) {
              if (!rules.allow_morning_after_evening && candKinds.has('evening')) reasons.push('before_morning');
              if (!rules.allow_morning_after_overlap && candKinds.has('overlap')) reasons.push('before_morning');
            }
          }
        }

        if (!reasons.length && rules.max_consecutive_shifts !== null && rules.max_consecutive_shifts !== undefined) {
          const maxN = Number(rules.max_consecutive_shifts);
          let streak = 1;
          for (let back = 1; back <= 31; back += 1) {
            if (!simShiftAt(emp.id, shiftDateByDays(dateStr, -back))) break;
            streak += 1;
          }
          for (let fwd = 1; fwd <= 31; fwd += 1) {
            if (!simShiftAt(emp.id, shiftDateByDays(dateStr, fwd))) break;
            streak += 1;
          }
          if (streak > maxN) reasons.push('consecutive');
        }

        if (reasons.length) {
          result.set(cellKey, 'bad');
        } else if (hasWishContent(wish) && !wish.shift_kinds.includes('dayoff')) {
          result.set(cellKey, 'good');
        }
      }
    });

    return result;
  }

  function computeEmployeeWorkloads(calendarData, getEffectiveShift) {
    const map = new Map();
    if (!calendarData) return map;
    const teamData = getCachedTeamWishes(calendarData.year, calendarData.month);
    const daysInMonth = calendarData.days_in_month;
    const employees = (calendarData.employees || []).filter(
      (person) => person.iiko_id !== null && person.iiko_id !== undefined,
    );

    let maxFilledDay = 0;
    for (let day = 1; day <= daysInMonth; day += 1) {
      const dateStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
      if (employees.some((emp) => Boolean(getEffectiveShift(emp.id, dateStr)))) {
        maxFilledDay = day;
      }
    }
    const coveredDays = maxFilledDay > 0 ? Math.min(daysInMonth, Math.ceil(maxFilledDay / 7) * 7) : 0;

    employees.forEach((emp) => {
      const wl = teamData?.users?.[String(emp.id)]?.workload || DEFAULT_WORKLOAD;
      const minH = Number(wl.min_hours ?? DEFAULT_WORKLOAD.min_hours);
      const optH = Number(wl.opt_hours ?? DEFAULT_WORKLOAD.opt_hours);
      const maxH = Number(wl.max_hours ?? DEFAULT_WORKLOAD.max_hours);
      let actual = 0;
      if (coveredDays > 0) {
        for (let day = 1; day <= coveredDays; day += 1) {
          const dateStr = `${calendarData.year}-${String(calendarData.month).padStart(2, '0')}-${String(day).padStart(2, '0')}`;
          const shift = getEffectiveShift(emp.id, dateStr);
          if (shift) actual += shiftDurationHours(shift.start, shift.end);
        }
      }
      const projected = coveredDays > 0 ? actual * (daysInMonth / coveredDays) : 0;
      let state = 'empty';
      if (projected > 0) {
        if (projected < minH) state = 'deficit';
        else if (projected > maxH) state = 'overload';
        else state = 'ok';
      }
      map.set(emp.id, {
        actual: Math.round(actual),
        projected: Math.round(projected),
        coveredDays,
        daysInMonth,
        min: minH,
        opt: optH,
        max: maxH,
        state,
      });
    });

    return map;
  }

  function workloadBarMarkup(info) {
    if (!info) return '';
    const isProjected = info.coveredDays > 0 && info.coveredDays < info.daysInMonth;
    const prefix = isProjected ? '~' : '';
    const scale = Math.max(info.max * 1.15, info.projected, info.opt, 1);
    const fillPct = Math.max(0, Math.min(100, (info.projected / scale) * 100));
    const minPct = Math.max(0, Math.min(100, (info.min / scale) * 100));
    const optPct = Math.max(0, Math.min(100, (info.opt / scale) * 100));
    const title = isProjected
      ? `Прогноз за месяц по ${info.coveredDays} дн. (факт ${info.actual}ч): ${info.projected}ч. Норма ${info.min}–${info.max}ч (опт. ${info.opt}ч)`
      : `За месяц: ${info.actual}ч. Норма ${info.min}–${info.max}ч (опт. ${info.opt}ч)`;
    return `<div class="matrix-emp-workload is-${info.state}" title="${esc(title)}">
      <div class="matrix-emp-workload-track">
        <i class="matrix-emp-workload-fill" style="width:${fillPct.toFixed(1)}%"></i>
        <u class="matrix-emp-workload-mark is-min" style="left:${minPct.toFixed(1)}%"></u>
        <u class="matrix-emp-workload-mark is-opt" style="left:${optPct.toFixed(1)}%"></u>
      </div>
      <span class="matrix-emp-workload-text">${prefix}${info.projected}ч / ${info.opt}ч</span>
    </div>`;
  }

  function cellWishMarkup(wish, hasShift) {
    const w = normalizeWishObj(wish);
    if (!hasWishContent(w)) return '';
    const text = wishText(w, true);
    const cls = hasShift ? 'matrix-cell-wish is-on-shift' : 'matrix-cell-wish is-on-empty';
    return `<span class="${cls}" title="Пожелание: ${esc(wishText(w, false))}">${esc(text)}</span>`;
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
    if (document.querySelector('#wish-cell-dialog')?.open) renderWishDialogChips();
  }

  function configure(config) {
    bridge = config;
    if (initialized) return;
    initialized = true;
    setupProfileForm();
    setupWishCellDialog();
    setupWishesBarAndCalendar();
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
    renderWishesMonthCalendar,
    renderWishesMatrix: renderWishesMonthCalendar,
    loadTeamWishes,
    getEffectiveWishForUser,
    evaluateMonthViolations,
    evaluateCandidateCompatibility,
    computeEmployeeWorkloads,
    workloadBarMarkup,
    cellWishMarkup,
    confirmSaveWithViolations,
    refreshPoints,
    wishText,
    hasWishContent,
  };
})();
