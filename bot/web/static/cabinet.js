/* Crew Desk — «Личный кабинет» (#profile-view).
 *
 * Вынесен из app.js по образцу analytics.js и iiko.js:
 *   1. Вкладка «Сводка» — шапка сотрудника, переключатель месяца/года,
 *      основной виджет «История часов» (KPI месяца, сверка с нормо-часами,
 *      разбивка по точкам, столбчатый график + таблица месяцев, смены)
 *      и сетка «Модули кабинета» (плацдарм с реестром виджетов).
 *   2. Вкладка «Настройки профиля» — прежние настройки аккаунта, нормо-часов,
 *      календаря, кода доступа, оформления и уведомлений (логику ведёт app.js).
 *
 * Подключение кастомного фронтенд-рендерера для нового модуля:
 *   window.NeftCabinet.registerWidget('quality', (container, widget, ctx) => { ... });
 * Без кастомного рендерера любой бэкенд-виджет со status='ready' и полями
 * { metrics, items, note } отрисуется универсальным шаблоном автоматически.
 */
(function () {
  'use strict';

  const CACHE_KEY_CABINET = cacheKeyFor('cabinet-overview');
  const MAX_HISTORY_ROWS = 6;
  const MAX_SHIFT_ROWS = 6;

  const nowDate = new Date();
  const cabinetState = {
    tab: 'summary',
    year: nowDate.getFullYear(),
    month: nowDate.getMonth() + 1,
    data: null,
    historyFilter: '6m',
    showAllHistory: false,
    showAllShifts: false,
    dirty: false,
    bound: false,
    requestSeq: 0,
  };

  const widgetRenderers = new Map();

  const MONTH_STATUS_LABEL = {
    current: 'Текущий месяц',
    past: 'Закрытый месяц',
    future: 'Будущий месяц',
  };

  const NORM_STATE_LABEL = {
    ok: 'В норме',
    deficit: 'Ниже минимума',
    overload: 'Переработка',
    empty: 'Нет смен',
  };

  const SHIFT_STATUS_LABEL = {
    completed: 'Прошла',
    active: 'Сейчас',
    upcoming: 'Предстоит',
  };

  const WIDGET_STATUS_META = {
    ready: { label: 'Подключено', cls: 'is-ready' },
    planned: { label: 'Плацдарм', cls: 'is-planned' },
    module_disabled: { label: 'Модуль выключен', cls: 'is-disabled' },
    error: { label: 'Ошибка', cls: 'is-error' },
  };

  function registerWidget(code, renderer) {
    if (!code || typeof renderer !== 'function') return;
    widgetRenderers.set(String(code), renderer);
  }

  function formatHours(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return '0';
    return Number.isInteger(num) ? String(num) : num.toFixed(1);
  }

  function formatSignedHours(value) {
    const num = Number(value);
    if (!Number.isFinite(num) || num === 0) return '0';
    const abs = formatHours(Math.abs(num));
    return num > 0 ? `+${abs}` : `−${abs}`;
  }

  function shiftPlural(count) {
    const n = Math.abs(Number(count) || 0);
    const mod100 = n % 100;
    const mod10 = n % 10;
    if (mod100 >= 11 && mod100 <= 14) return 'смен';
    if (mod10 === 1) return 'смена';
    if (mod10 >= 2 && mod10 <= 4) return 'смены';
    return 'смен';
  }

  function dateWeekdayLabel(isoDate) {
    const parts = String(isoDate || '').split('-').map(Number);
    if (parts.length !== 3 || parts.some((v) => !Number.isFinite(v))) return '';
    const d = new Date(parts[0], parts[1] - 1, parts[2]);
    return weekdayNames[(d.getDay() + 6) % 7] || '';
  }

  function currentPeriodCtx() {
    const today = new Date();
    return {
      year: cabinetState.year,
      month: cabinetState.month,
      currentYear: today.getFullYear(),
      currentMonth: today.getMonth() + 1,
    };
  }

  function setPeriod(year, month) {
    const y = Number(year);
    const m = Number(month);
    if (!Number.isFinite(y) || !Number.isFinite(m) || m < 1 || m > 12) return;
    if (y === cabinetState.year && m === cabinetState.month) return;
    cabinetState.year = y;
    cabinetState.month = m;
    cabinetState.showAllShifts = false;
    loadOverview();
  }

  function shiftPeriod(delta) {
    const next = new Date(cabinetState.year, cabinetState.month - 1 + delta, 1);
    setPeriod(next.getFullYear(), next.getMonth() + 1);
  }

  function setTab(tab, scrollTargetSelector = '') {
    const nextTab = tab === 'settings' ? 'settings' : 'summary';
    cabinetState.tab = nextTab;

    document.querySelectorAll('[data-cabinet-tab]').forEach((button) => {
      const selected = button.dataset.cabinetTab === nextTab;
      button.classList.toggle('is-selected', selected);
      button.setAttribute('aria-selected', selected ? 'true' : 'false');
    });

    const summaryPanel = document.querySelector('#cabinet-tab-summary');
    const settingsPanel = document.querySelector('#cabinet-tab-settings');
    if (summaryPanel) summaryPanel.hidden = nextTab !== 'summary';
    if (settingsPanel) settingsPanel.hidden = nextTab !== 'settings';

    if (nextTab === 'summary' && (!cabinetState.data || cabinetState.dirty)) {
      loadOverview();
    }

    if (scrollTargetSelector) {
      const target = document.querySelector(scrollTargetSelector);
      if (target) {
        requestAnimationFrame(() => {
          target.scrollIntoView({
            behavior: prefersReducedMotion() ? 'auto' : 'smooth',
            block: 'start',
          });
        });
      }
    }
  }

  function renderPeriodControls(data) {
    const monthSelect = document.querySelector('#cabinet-month-select');
    const yearSelect = document.querySelector('#cabinet-year-select');
    const todayButton = document.querySelector('#cabinet-month-today');

    if (monthSelect) {
      if (!monthSelect.options.length) {
        monthSelect.innerHTML = monthNames.map((label, index) => (
          `<option value="${index + 1}">${escapeHtml(label)}</option>`
        )).join('');
      }
      monthSelect.value = String(cabinetState.month);
    }

    const hoursWidget = (data?.widgets || []).find((w) => w.code === 'hours' && w.status === 'ready');
    const yearsSet = new Set(hoursWidget?.data?.available_years || []);
    const nowYear = data?.period?.current_year || new Date().getFullYear();
    yearsSet.add(nowYear);
    yearsSet.add(cabinetState.year);
    const years = Array.from(yearsSet).sort((a, b) => b - a);

    if (yearSelect) {
      yearSelect.innerHTML = years.map((y) => `<option value="${y}">${y}</option>`).join('');
      yearSelect.value = String(cabinetState.year);
    }

    if (todayButton) {
      const curY = data?.period?.current_year || new Date().getFullYear();
      const curM = data?.period?.current_month || (new Date().getMonth() + 1);
      todayButton.hidden = (cabinetState.year === curY && cabinetState.month === curM);
    }
  }

  function renderHero(data) {
    const user = data?.user;
    if (user) {
      const nameNode = document.querySelector('#cabinet-hero-name');
      if (nameNode) nameNode.textContent = user.name || document.body.dataset.userName || '';

      const roleNode = document.querySelector('#cabinet-hero-role');
      if (roleNode) {
        const rolesList = Array.isArray(user.roles) && user.roles.length
          ? user.roles.map((r) => r.title || r.key).join(' · ')
          : (user.role_title || user.role || '');
        roleNode.textContent = rolesList;
      }

      const metaNode = document.querySelector('#cabinet-hero-meta');
      if (metaNode) {
        const wl = user.workload;
        const chips = [];
        if (wl) {
          chips.push(`<span class="cabinet-hero-chip">Норма: ${Number(wl.min_hours)}–${Number(wl.max_hours)} ч (опт. ${Number(wl.opt_hours)} ч)</span>`);
        }
        chips.push('<button type="button" class="text-button cabinet-hero-settings-btn" data-cabinet-goto="settings:#workload-panel">Настроить норму</button>');
        metaNode.innerHTML = chips.join('');
      }
    }
    renderPeriodControls(data);
  }

  function filterHistoryRows(history) {
    const list = Array.isArray(history) ? history : [];
    const filter = cabinetState.historyFilter;
    if (filter.startsWith('year:')) {
      const targetYear = Number(filter.slice(5));
      return list.filter((row) => row.year === targetYear);
    }
    if (filter === '12m') {
      return list.slice(0, 12);
    }
    return list.slice(0, 6);
  }

  function renderHoursWidget(container, widget) {
    if (widget.status === 'module_disabled') {
      container.innerHTML = `
        <section class="panel cabinet-hours-panel">
          <div class="panel-heading">
            <div><p class="eyebrow">МОЙ ГРАФИК</p><h3>История часов недоступна</h3></div>
            <span class="cabinet-status-pill is-disabled">Модуль выключен</span>
          </div>
          <p class="empty-state">Модуль «График смен» сейчас отключён в панели управления.</p>
        </section>`;
      return;
    }

    if (widget.status === 'error' || !widget.data) {
      container.innerHTML = `
        <section class="panel cabinet-hours-panel">
          <div class="panel-heading">
            <div><p class="eyebrow">МОЙ ГРАФИК</p><h3>История часов</h3></div>
            <span class="cabinet-status-pill is-error">Ошибка</span>
          </div>
          <p class="empty-state">${escapeHtml(widget.error || 'Не удалось загрузить историю часов')}</p>
          <div class="cabinet-widget-actions">
            <button type="button" class="button button-quiet" data-cabinet-reload>Повторить</button>
          </div>
        </section>`;
      return;
    }

    const d = widget.data;
    const sel = d.selected || {};
    const wl = d.workload || { min_hours: 80, opt_hours: 130, max_hours: 170 };
    const monthStatusLabel = MONTH_STATUS_LABEL[sel.status] || '';
    const workedCaption = sel.status === 'past' ? 'ОТРАБОТАНО' : 'ПРОШЛО ПО ГРАФИКУ';

    if (!d.has_iiko_id) {
      container.innerHTML = `
        <section class="panel cabinet-hours-panel">
          <div class="panel-heading">
            <div><p class="eyebrow">МОЙ ГРАФИК · ИСТОРИЯ ЧАСОВ</p><h3>${escapeHtml(sel.label || '—')}</h3></div>
            <button class="button button-quiet" type="button" data-view="calendar">Открыть календарь <svg class="icon" aria-hidden="true"><use href="#i-external"></use></svg></button>
          </div>
          <p class="empty-state">У вашего профиля пока не указан Iiko ID — личные смены и история часов появятся после привязки аккаунта наставником.</p>
        </section>`;
      return;
    }

    // Шкала сверки с нормо-часами
    const maxScale = Math.max(Number(wl.max_hours) || 0, Number(sel.total_hours) || 0, 1);
    const fillPct = Math.max(0, Math.min(100, ((Number(sel.total_hours) || 0) / maxScale) * 100));
    const minPct = Math.max(0, Math.min(100, ((Number(wl.min_hours) || 0) / maxScale) * 100));
    const optPct = Math.max(0, Math.min(100, ((Number(wl.opt_hours) || 0) / maxScale) * 100));
    const normLabel = NORM_STATE_LABEL[sel.norm_state] || 'Нет смен';
    const normClass = sel.norm_state === 'ok' ? 'is-ok' : sel.norm_state === 'deficit' ? 'is-deficit' : sel.norm_state === 'overload' ? 'is-overload' : 'is-empty';

    // Точки месяца
    const byPoint = Array.isArray(sel.by_point) ? sel.by_point : [];
    const pointsHtml = byPoint.length
      ? `<div class="cabinet-points">${byPoint.map((p) => `
          <div class="cabinet-point-card"${pointColorStyle(p.point)}>
            <div class="cabinet-point-head">
              <span class="cabinet-point-title">${pointSwatch(p.point)}<strong>${escapeHtml(pointLabel(p.point) || 'Точка')}</strong></span>
              <span class="cabinet-point-share">${formatHours(p.share)}%</span>
            </div>
            <div class="cabinet-point-metrics">
              <b>${formatHours(p.hours)} ч</b>
              <span>${Number(p.shifts) || 0} ${shiftPlural(p.shifts)}</span>
            </div>
          </div>`).join('')}</div>`
      : '';

    // Фильтры истории и данные
    const availableYears = Array.isArray(d.available_years) ? d.available_years : [cabinetState.year];
    const validFilter = cabinetState.historyFilter === '6m'
      || cabinetState.historyFilter === '12m'
      || (cabinetState.historyFilter.startsWith('year:') && availableYears.includes(Number(cabinetState.historyFilter.slice(5))));
    if (!validFilter) cabinetState.historyFilter = '6m';

    const historyAll = Array.isArray(d.history) ? d.history : [];
    const filteredHistory = filterHistoryRows(historyAll);
    const chartRows = [...filteredHistory].reverse(); // хронологический порядок слева направо

    const maxChartHours = Math.max(
      Number(wl.opt_hours) || 0,
      ...chartRows.map((r) => Number(r.total_hours) || 0),
      1,
    );
    const optRatio = Math.max(0, Math.min(1, (Number(wl.opt_hours) || 0) / maxChartHours));

    const filterChips = [
      `<button type="button" class="chip ${cabinetState.historyFilter === '6m' ? 'is-selected' : ''}" data-cabinet-history-filter="6m">6 мес</button>`,
      `<button type="button" class="chip ${cabinetState.historyFilter === '12m' ? 'is-selected' : ''}" data-cabinet-history-filter="12m">12 мес</button>`,
      ...availableYears.map((y) => {
        const key = `year:${y}`;
        return `<button type="button" class="chip ${cabinetState.historyFilter === key ? 'is-selected' : ''}" data-cabinet-history-filter="${key}">${y}</button>`;
      }),
    ].join('');

    const barsHtml = chartRows.length
      ? `<div class="cabinet-chart-wrap">
          <div class="cabinet-bars" role="group" aria-label="Часы по месяцам">
            ${wl.opt_hours > 0 ? `<div class="cabinet-opt-line" style="--opt-ratio:${optRatio.toFixed(4)}" title="Оптимум: ${Number(wl.opt_hours)} ч"><span>опт ${Number(wl.opt_hours)}</span></div>` : ''}
            ${chartRows.map((row) => {
              const h = Number(row.total_hours) || 0;
              const pct = h > 0 ? Math.max(6, Math.round((h / maxChartHours) * 100)) : 2;
              const isSelected = row.year === cabinetState.year && row.month === cabinetState.month;
              const barTone = row.norm_state === 'ok' ? 'is-ok' : row.norm_state === 'deficit' ? 'is-deficit' : row.norm_state === 'overload' ? 'is-overload' : 'is-empty';
              return `<button type="button" class="cabinet-bar-col ${isSelected ? 'is-selected' : ''}" data-cabinet-period="${row.year}-${row.month}" aria-pressed="${isSelected ? 'true' : 'false'}" title="${escapeHtml(row.label)}: ${formatHours(h)} ч (${row.shift_count} ${shiftPlural(row.shift_count)})">
                <span class="cabinet-bar-val">${h > 0 ? formatHours(h) : '0'}</span>
                <span class="cabinet-bar-track"><i class="${barTone}" style="height:${pct}%"></i></span>
                <span class="cabinet-bar-lbl">${escapeHtml(row.short_label)}</span>
              </button>`;
            }).join('')}
          </div>
        </div>`
      : '';

    const visibleHistory = cabinetState.showAllHistory ? filteredHistory : filteredHistory.slice(0, MAX_HISTORY_ROWS);
    const historyRowsHtml = visibleHistory.map((row) => {
      const isSelected = row.year === cabinetState.year && row.month === cabinetState.month;
      const rowNormLabel = NORM_STATE_LABEL[row.norm_state] || '—';
      const rowNormCls = row.norm_state === 'ok' ? 'is-ok' : row.norm_state === 'deficit' ? 'is-deficit' : row.norm_state === 'overload' ? 'is-overload' : 'is-empty';
      const rowPoints = (row.by_point || []).map((p) => (
        `<span class="cabinet-mini-point"${pointColorStyle(p.point)}>${pointSwatch(p.point)}${escapeHtml(pointLabel(p.point))} ${formatHours(p.hours)}</span>`
      )).join('');
      return `<button type="button" class="cabinet-history-row ${isSelected ? 'is-selected' : ''}" data-cabinet-period="${row.year}-${row.month}">
        <span class="cabinet-history-month"><strong>${escapeHtml(row.label)}</strong><small>${row.shift_count} ${shiftPlural(row.shift_count)}</small></span>
        <span class="cabinet-history-points">${rowPoints || '<span class="cabinet-muted-dash">—</span>'}</span>
        <span class="cabinet-history-hours"><strong>${formatHours(row.total_hours)} ч</strong><small class="cabinet-norm-tag ${rowNormCls}">${rowNormLabel}</small></span>
      </button>`;
    }).join('');

    const historyMoreHtml = filteredHistory.length > MAX_HISTORY_ROWS
      ? `<button type="button" class="button button-quiet cabinet-toggle-more" data-cabinet-toggle-history>${cabinetState.showAllHistory ? 'Свернуть месяцы' : `Показать все месяцы (${filteredHistory.length})`}</button>`
      : '';

    const yt = d.year_totals || {};
    const at = d.all_time || {};

    // Смены выбранного месяца
    const shifts = Array.isArray(sel.shifts) ? sel.shifts : [];
    const visibleShifts = cabinetState.showAllShifts ? shifts : shifts.slice(0, MAX_SHIFT_ROWS);
    const shiftsHtml = shifts.length
      ? `<div class="cabinet-shifts-list">${visibleShifts.map((s) => `
          <div class="cabinet-shift-row">
            <span class="cabinet-shift-date"><strong>${escapeHtml(displayDate(s.date))}</strong><small>${escapeHtml(dateWeekdayLabel(s.date))}</small></span>
            <span class="cabinet-shift-time">${escapeHtml(s.start)}–${escapeHtml(s.end)}</span>
            <span class="cabinet-shift-point"${pointColorStyle(s.point)}>${pointSwatch(s.point)}${escapeHtml(pointLabel(s.point))}</span>
            <span class="cabinet-shift-hours"><strong>${formatHours(s.hours)} ч</strong><small class="cabinet-shift-status is-${escapeHtml(s.status)}">${escapeHtml(SHIFT_STATUS_LABEL[s.status] || '')}</small></span>
          </div>`).join('')}</div>
        ${shifts.length > MAX_SHIFT_ROWS ? `<button type="button" class="button button-quiet cabinet-toggle-more" data-cabinet-toggle-shifts>${cabinetState.showAllShifts ? 'Свернуть смены' : `Показать все смены (${shifts.length})`}</button>` : ''}`
      : `<p class="empty-state">За ${escapeHtml((sel.label || '').toLowerCase())} смен в графике нет.</p>`;

    container.innerHTML = `
      <section class="panel cabinet-hours-panel">
        <div class="panel-heading cabinet-hours-head">
          <div>
            <p class="eyebrow">МОЙ ГРАФИК · ИСТОРИЯ ЧАСОВ</p>
            <h3>${escapeHtml(sel.label || '—')}</h3>
          </div>
          <div class="cabinet-hours-head-actions">
            ${monthStatusLabel ? `<span class="cabinet-status-pill is-${escapeHtml(sel.status || 'current')}">${escapeHtml(monthStatusLabel)}</span>` : ''}
            <button class="button button-quiet" type="button" data-view="calendar">Открыть календарь <svg class="icon" aria-hidden="true"><use href="#i-external"></use></svg></button>
          </div>
        </div>

        <div class="hours-grid cabinet-hours-grid">
          <article class="hour-stat">
            <span>ЗАПЛАНИРОВАНО</span>
            <strong>${formatHours(sel.total_hours)}</strong>
            <small>ч · ${Number(sel.shift_count) || 0} ${shiftPlural(sel.shift_count)}</small>
          </article>
          <article class="hour-stat">
            <span>${workedCaption}</span>
            <strong>${formatHours(sel.worked_hours)}</strong>
            <small>${sel.shift_count ? `ср. ${formatHours(sel.avg_shift_hours)} ч` : 'часов'}</small>
          </article>
          <article class="hour-stat">
            <span>ОСТАЛОСЬ</span>
            <strong>${formatHours(sel.remaining_hours)}</strong>
            <small>Δ опт. ${formatSignedHours(sel.delta_opt)} ч</small>
          </article>
        </div>

        <div class="cabinet-norm">
          <div class="cabinet-norm-head">
            <div class="cabinet-norm-copy">
              <strong>Норма: ${Number(wl.min_hours)}–${Number(wl.max_hours)} ч (оптимум ${Number(wl.opt_hours)} ч)</strong>
              <span class="cabinet-norm-tag ${normClass}">${normLabel}${sel.total_hours > 0 ? ` · ${formatHours(sel.pct_of_opt)}% от опт.` : ''}</span>
            </div>
            <button type="button" class="text-button" data-cabinet-goto="settings:#workload-panel">Изменить норму</button>
          </div>
          <div class="cabinet-norm-track" aria-hidden="true">
            <i class="${normClass}" style="width:${fillPct}%"></i>
            <u class="cabinet-norm-mark is-min" style="left:${minPct}%" title="Минимум ${Number(wl.min_hours)} ч"></u>
            <u class="cabinet-norm-mark is-opt" style="left:${optPct}%" title="Оптимум ${Number(wl.opt_hours)} ч"></u>
          </div>
        </div>

        ${pointsHtml}

        <div class="cabinet-subsection cabinet-history">
          <div class="cabinet-subhead">
            <div>
              <h4>История по месяцам</h4>
              <p class="cabinet-subnote">За ${Number(yt.year || cabinetState.year)}: <b>${formatHours(yt.total_hours)} ч</b> (${Number(yt.shift_count) || 0} ${shiftPlural(yt.shift_count)} · ср. ${formatHours(yt.avg_monthly_hours)} ч/мес) · Всего в базе: <b>${formatHours(at.total_hours)} ч</b></p>
            </div>
            <div class="chip-row cabinet-history-filters" role="group" aria-label="Окно истории">${filterChips}</div>
          </div>
          ${barsHtml}
          <div class="cabinet-history-list">${historyRowsHtml}</div>
          ${historyMoreHtml}
        </div>

        <div class="cabinet-subsection cabinet-shifts">
          <div class="cabinet-subhead">
            <h4>Смены за ${escapeHtml(sel.label || '')}</h4>
            <span class="panel-index">${Number(sel.shift_count) || 0} ${shiftPlural(sel.shift_count)}</span>
          </div>
          ${shiftsHtml}
        </div>
      </section>`;
  }

  function renderGenericReadyBody(widget) {
    const data = widget.data || {};
    const parts = [];
    if (Array.isArray(data.metrics) && data.metrics.length) {
      parts.push(`<div class="cabinet-generic-metrics">${data.metrics.map((m) => `
        <div class="cabinet-module-metric ${m.tone ? `is-${escapeHtml(m.tone)}` : ''}">
          <span>${escapeHtml(m.label || '')}</span>
          <strong>${escapeHtml(m.value ?? '—')}</strong>
          ${m.unit ? `<small>${escapeHtml(m.unit)}</small>` : ''}
        </div>`).join('')}</div>`);
    }
    if (Array.isArray(data.items) && data.items.length) {
      parts.push(`<div class="cabinet-generic-items">${data.items.map((item) => `
        <div class="cabinet-generic-item">
          <div class="cabinet-generic-item-copy">
            <strong>${escapeHtml(item.title || '')}</strong>
            ${item.meta ? `<small>${escapeHtml(item.meta)}</small>` : ''}
          </div>
          <div class="cabinet-generic-item-side">
            ${item.value != null ? `<b>${escapeHtml(item.value)}</b>` : ''}
            ${item.badge ? `<span class="cabinet-status-pill ${item.badge_tone ? `is-${escapeHtml(item.badge_tone)}` : ''}">${escapeHtml(item.badge)}</span>` : ''}
          </div>
        </div>`).join('')}</div>`);
    }
    if (data.note) {
      parts.push(`<p class="cabinet-module-note">${escapeHtml(data.note)}</p>`);
    }
    if (!parts.length) {
      parts.push(`<p class="cabinet-module-desc">${escapeHtml(widget.description || 'Данные готовы')}</p>`);
    }
    return parts.join('');
  }

  function renderDefaultModuleCard(card, widget) {
    const statusMeta = WIDGET_STATUS_META[widget.status] || WIDGET_STATUS_META.planned;
    let bodyHtml = '';
    if (widget.status === 'ready') {
      bodyHtml = renderGenericReadyBody(widget);
    } else if (widget.status === 'error') {
      bodyHtml = `<p class="cabinet-module-desc is-error">${escapeHtml(widget.error || 'Не удалось загрузить данные модуля')}</p>`;
    } else if (widget.status === 'module_disabled') {
      bodyHtml = `<p class="cabinet-module-desc">${escapeHtml(widget.description || '')}</p><p class="cabinet-module-hint">Подключается при включении модуля в панели управления.</p>`;
    } else {
      bodyHtml = `<p class="cabinet-module-desc">${escapeHtml(widget.description || '')}</p><p class="cabinet-module-hint">Слот подготовлен: статистика модуля появится здесь после подключения провайдера.</p>`;
    }

    const actions = [];
    if (widget.view && widget.module_enabled) {
      actions.push(`<button type="button" class="button button-quiet" data-view="${escapeHtml(widget.view)}">Открыть раздел <svg class="icon" aria-hidden="true"><use href="#i-external"></use></svg></button>`);
    }
    if (widget.status === 'error') {
      actions.push('<button type="button" class="button button-quiet" data-cabinet-reload>Повторить</button>');
    }

    card.innerHTML = `
      <div class="panel-heading cabinet-module-head">
        <div class="cabinet-module-title">
          <span class="cabinet-module-icon" aria-hidden="true"><svg class="icon"><use href="#${escapeHtml(widget.icon || 'i-spark')}"></use></svg></span>
          <div>
            ${widget.eyebrow ? `<p class="eyebrow">${escapeHtml(widget.eyebrow)}</p>` : ''}
            <h3>${escapeHtml(widget.title || widget.code)}</h3>
          </div>
        </div>
        <span class="cabinet-status-pill ${statusMeta.cls}">${escapeHtml(statusMeta.label)}</span>
      </div>
      <div class="cabinet-module-body">${bodyHtml}</div>
      ${actions.length ? `<div class="cabinet-widget-actions">${actions.join('')}</div>` : ''}`;
  }

  function renderWidgets(data) {
    const widgets = Array.isArray(data?.widgets) ? data.widgets : [];
    const primarySlot = document.querySelector('#cabinet-primary-slot');
    const modulesSection = document.querySelector('#cabinet-modules-section');
    const modulesGrid = document.querySelector('#cabinet-modules-grid');
    const modulesCount = document.querySelector('#cabinet-modules-count');

    const ctx = {
      period: data?.period || currentPeriodCtx(),
      user: data?.user || null,
      openSettings: (selector = '') => setTab('settings', selector),
      selectPeriod: (year, month) => setPeriod(year, month),
      refresh: () => loadOverview(),
    };

    const primaryWidgets = widgets.filter((w) => w.slot === 'primary');
    const moduleWidgets = widgets.filter((w) => w.slot !== 'primary');

    if (primarySlot) {
      if (!primaryWidgets.length) {
        primarySlot.innerHTML = '';
      } else {
        primarySlot.innerHTML = '';
        primaryWidgets.forEach((widget) => {
          const holder = document.createElement('div');
          holder.dataset.cabinetWidget = widget.code;
          primarySlot.appendChild(holder);
          const custom = widgetRenderers.get(widget.code);
          if (custom) custom(holder, widget, ctx);
          else renderDefaultModuleCard(holder, widget);
        });
      }
    }

    if (modulesSection && modulesGrid) {
      modulesSection.hidden = moduleWidgets.length === 0;
      if (modulesCount) {
        const readyCount = moduleWidgets.filter((w) => w.status === 'ready').length;
        modulesCount.textContent = readyCount
          ? `${readyCount} / ${moduleWidgets.length} АКТИВНО`
          : `${moduleWidgets.length} СЛОТОВ`;
      }
      modulesGrid.innerHTML = '';
      moduleWidgets.forEach((widget) => {
        const card = document.createElement('article');
        card.className = `panel cabinet-module-card is-${widget.status}`;
        card.dataset.cabinetWidget = widget.code;
        modulesGrid.appendChild(card);
        const custom = widgetRenderers.get(widget.code);
        if (custom && widget.status === 'ready') {
          custom(card, widget, ctx);
        } else {
          renderDefaultModuleCard(card, widget);
        }
      });
    }
  }

  function renderAll() {
    if (!cabinetState.data) return;
    renderHero(cabinetState.data);
    renderWidgets(cabinetState.data);
  }

  async function loadOverview() {
    const year = cabinetState.year;
    const month = cabinetState.month;
    const seq = ++cabinetState.requestSeq;
    const cacheKey = `${CACHE_KEY_CABINET}:${year}-${month}`;

    try {
      const cached = readCache(cacheKey);
      if (cached && cached.period && cached.period.year === year && cached.period.month === month) {
        cabinetState.data = cached;
        renderAll();
      }
    } catch (error) {
      dropCorruptCache(cacheKey, error);
      cabinetState.data = null;
    }

    try {
      const data = await api(`/api/cabinet/overview?year=${year}&month=${month}`);
      if (seq !== cabinetState.requestSeq) return;
      cabinetState.data = data;
      cabinetState.dirty = false;
      renderAll();
      syncCache(cacheKey, data);
    } catch (error) {
      if (seq !== cabinetState.requestSeq) return;
      if (error.isOffline) {
        setNetworkStatus(false, lastSyncTimestamp());
        if (!cabinetState.data) {
          const primarySlot = document.querySelector('#cabinet-primary-slot');
          if (primarySlot) {
            primarySlot.innerHTML = '<section class="panel cabinet-hours-panel"><p class="empty-state">Нет связи с сервером и сохранённой копии за этот месяц.</p></section>';
          }
        }
        return;
      }
      if (!cabinetState.data) {
        const primarySlot = document.querySelector('#cabinet-primary-slot');
        if (primarySlot) {
          primarySlot.innerHTML = `<section class="panel cabinet-hours-panel"><p class="empty-state">${escapeHtml(error.message)}</p></section>`;
        }
      }
      showToast(error.message);
    }
  }

  function setupCabinet() {
    const view = document.querySelector('#profile-view');
    if (!view) return;

    document.querySelector('#cabinet-month-prev')?.addEventListener('click', () => shiftPeriod(-1));
    document.querySelector('#cabinet-month-next')?.addEventListener('click', () => shiftPeriod(1));
    document.querySelector('#cabinet-month-today')?.addEventListener('click', () => {
      const today = new Date();
      setPeriod(today.getFullYear(), today.getMonth() + 1);
    });
    document.querySelector('#cabinet-month-select')?.addEventListener('change', (event) => {
      setPeriod(cabinetState.year, Number(event.currentTarget.value));
    });
    document.querySelector('#cabinet-year-select')?.addEventListener('change', (event) => {
      setPeriod(Number(event.currentTarget.value), cabinetState.month);
    });

    view.addEventListener('click', (event) => {
      const tabBtn = event.target.closest('[data-cabinet-tab]');
      if (tabBtn) {
        setTab(tabBtn.dataset.cabinetTab);
        return;
      }

      const gotoBtn = event.target.closest('[data-cabinet-goto]');
      if (gotoBtn) {
        const raw = String(gotoBtn.dataset.cabinetGoto || '');
        const sep = raw.indexOf(':');
        if (sep === -1) setTab(raw);
        else setTab(raw.slice(0, sep), raw.slice(sep + 1));
        return;
      }

      const periodBtn = event.target.closest('[data-cabinet-period]');
      if (periodBtn) {
        const [y, m] = String(periodBtn.dataset.cabinetPeriod || '').split('-').map(Number);
        if (y && m) setPeriod(y, m);
        return;
      }

      const filterBtn = event.target.closest('[data-cabinet-history-filter]');
      if (filterBtn) {
        cabinetState.historyFilter = filterBtn.dataset.cabinetHistoryFilter || '6m';
        cabinetState.showAllHistory = false;
        renderWidgets(cabinetState.data);
        return;
      }

      if (event.target.closest('[data-cabinet-toggle-history]')) {
        cabinetState.showAllHistory = !cabinetState.showAllHistory;
        renderWidgets(cabinetState.data);
        return;
      }

      if (event.target.closest('[data-cabinet-toggle-shifts]')) {
        cabinetState.showAllShifts = !cabinetState.showAllShifts;
        renderWidgets(cabinetState.data);
        return;
      }

      if (event.target.closest('[data-cabinet-reload]')) {
        loadOverview();
        return;
      }

      // Динамически отрендеренные кнопки перехода к другим разделам внутри слотов.
      const navBtn = event.target.closest('[data-view]');
      if (navBtn && navBtn.dataset.view) {
        setView(navBtn.dataset.view);
      }
    });
  }

  function open(tab) {
    if (!document.querySelector('#profile-view')) return;
    if (!cabinetState.bound) {
      setupCabinet();
      cabinetState.bound = true;
    }
    if (tab === 'summary' || tab === 'settings') {
      setTab(tab);
    } else {
      setTab(cabinetState.tab || 'summary');
    }
    if (cabinetState.tab === 'summary') {
      loadOverview();
    }
  }

  function invalidate() {
    cabinetState.dirty = true;
    if (document.querySelector('#profile-view')?.classList.contains('is-visible') && cabinetState.tab === 'summary') {
      loadOverview();
    }
  }

  function refreshPoints() {
    if (cabinetState.data) renderWidgets(cabinetState.data);
  }

  function refreshModules() {
    cabinetState.dirty = true;
    if (document.querySelector('#profile-view')?.classList.contains('is-visible') && cabinetState.tab === 'summary') {
      loadOverview();
    }
  }

  function setDisplayName(name) {
    const shown = String(name || '');
    const heroName = document.querySelector('#cabinet-hero-name');
    if (heroName) heroName.textContent = shown;
    if (cabinetState.data?.user) {
      cabinetState.data.user.name = shown;
    }
  }

  registerWidget('hours', renderHoursWidget);

  window.NeftCabinet = {
    open,
    setTab,
    load: loadOverview,
    invalidate,
    refreshPoints,
    refreshModules,
    setDisplayName,
    registerWidget,
  };

  // Если при запуске (deep link /?view=profile) раздел уже активен до загрузки cabinet.js.
  if (document.querySelector('#profile-view')?.classList.contains('is-visible')) {
    open(window.Neft?.deepLink?.tab || 'summary');
  }
})();
