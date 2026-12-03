/* Crew Desk — раздел «Аналитика» (дашборд наставника).
 *
 * Вынесен из app.js по образцу iiko.js: экран открывается отдельным модулем,
 * внешних зависимостей нет — используется глобальный `api()` из app.js (там же
 * CSRF-заголовок), `escapeHtml()`, `showToast()`, `can()`, хелперы кэша
 * (`cacheKeyFor`/`readCache`/`syncCache`/`dropCorruptCache`), точки
 * (`pointLabel`/`pointColorStyle`) и `monthNames`.
 *
 * Две вкладки:
 *   1. «Команда и качество» — три сводки бэкенда (/api/reports/*): тепловая
 *      карта навыков, зоны риска по напиткам и чистоте, выработка часов по точкам.
 *   2. «Расчёт недостачи» — доли смен сотрудников по точкам за месяц
 *      (/api/analytics/shortage-distribution): недостача точки распределяется
 *      пропорционально сменам; суммы вводятся руками, экспорт — в CSV.
 *
 * Без сторонних графических библиотек — только таблицы, чипы и CSS-прогресс-бары.
 */
(function () {
  'use strict';

  const CACHE_KEY_ANALYTICS_TEAM = cacheKeyFor('analytics-team');
  const CACHE_KEY_ANALYTICS_DRINKS = cacheKeyFor('analytics-drinks');
  const CACHE_KEY_ANALYTICS_SHIFTS = cacheKeyFor('analytics-shifts');
  const CACHE_KEY_ANALYTICS_SHORTAGE = cacheKeyFor('analytics-shortage');

  /* «Расчёт недостачи» стартует с прошлого месяца: недостача закрывается по
     факту закрытого месяца, поэтому текущий по умолчанию обычно пуст. */
  function previousMonthDate() {
    const now = new Date();
    return new Date(now.getFullYear(), now.getMonth() - 1, 1);
  }

  const analyticsState = {
    days: 30,
    year: new Date().getFullYear(),
    month: new Date().getMonth() + 1,
    team: null,
    drinks: null,
    shifts: null,
    // Вкладка «Расчёт недостачи» живёт своим курсором месяца: суммы недостач
    // вводятся руками, поэтому смена месяца не сбрасывает введённые значения.
    tab: 'team',
    shortageYear: previousMonthDate().getFullYear(),
    shortageMonth: previousMonthDate().getMonth() + 1,
    shortage: null,
    shortageInputs: {},
  };

  const ANALYTICS_RISK_LABEL = { high: 'Высокий риск', medium: 'Средний риск', low: 'Норма', unknown: 'Нет данных' };
  const ANALYTICS_ATTENTION_LABEL = { deficit: 'Недосмотр', normal: 'Норма', overload: 'Перебор', unknown: 'Нет данных' };

  /* Цветовой класс по среднему баллу: <4.0 — красный, <4.5 — жёлтый, 4.5+ — зелёный. */
  function analyticsScoreClass(value) {
    if (value == null) return 'is-empty';
    if (value < 4) return 'is-low';
    if (value < 4.5) return 'is-mid';
    return 'is-high';
  }

  function analyticsScore(value) {
    return value == null ? '—' : Number(value).toFixed(2);
  }

  /* Класс прогресс-бара по уровню риска: высокий риск — красный, низкий — зелёный.
     Не путать с analyticsScoreClass: там «is-high» = хороший балл (зелёный). */
  function analyticsRiskBarClass(risk) {
    if (risk === 'high') return 'is-low';
    if (risk === 'medium') return 'is-mid';
    if (risk === 'low') return 'is-high';
    return 'is-unknown';
  }

  function analyticsDaysLabel(days) {
    return `${Number(days) || 30} ДНЕЙ`;
  }

  async function loadAnalytics() {
    if (!can('analytics')) return;
    await Promise.allSettled([loadTeamOverview(), loadDrinksQuality(), loadShiftsReport()]);
  }

  async function loadTeamOverview() {
    const container = document.querySelector('#analytics-team');
    if (!container) return;
    const cacheKey = `${CACHE_KEY_ANALYTICS_TEAM}:${analyticsState.days}`;
    try {
      const cached = readCache(cacheKey);
      if (cached) {
        analyticsState.team = cached;
        renderTeamOverview();
      }
    } catch (error) {
      dropCorruptCache(cacheKey, error);
      analyticsState.team = null;
    }
    try {
      const data = await api(`/api/reports/team-overview?days=${analyticsState.days}`);
      analyticsState.team = data;
      renderTeamOverview();
      // Кэш пишем после успешного рендера: битые данные в него не попадут.
      syncCache(cacheKey, data);
    } catch (error) {
      if (!analyticsState.team) container.innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`;
      if (!error.isOffline) showToast(error.message);
    }
  }

  async function loadDrinksQuality() {
    const container = document.querySelector('#analytics-drinks');
    if (!container) return;
    const cacheKey = `${CACHE_KEY_ANALYTICS_DRINKS}:${analyticsState.days}`;
    try {
      const cached = readCache(cacheKey);
      if (cached) {
        analyticsState.drinks = cached;
        renderDrinksQuality();
      }
    } catch (error) {
      dropCorruptCache(cacheKey, error);
      analyticsState.drinks = null;
    }
    try {
      const data = await api(`/api/reports/drinks-quality?days=${analyticsState.days}`);
      analyticsState.drinks = data;
      renderDrinksQuality();
      syncCache(cacheKey, data);
    } catch (error) {
      if (!analyticsState.drinks) container.innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`;
      if (!error.isOffline) showToast(error.message);
    }
  }

  async function loadShiftsReport() {
    const container = document.querySelector('#analytics-shifts');
    if (!container) return;
    const cacheKey = `${CACHE_KEY_ANALYTICS_SHIFTS}:${analyticsState.year}-${analyticsState.month}`;
    try {
      const cached = readCache(cacheKey);
      if (cached) {
        analyticsState.shifts = cached;
        renderShiftsReport();
      }
    } catch (error) {
      dropCorruptCache(cacheKey, error);
      analyticsState.shifts = null;
    }
    try {
      const data = await api(`/api/reports/shifts-report?year=${analyticsState.year}&month=${analyticsState.month}`);
      analyticsState.shifts = data;
      renderShiftsReport();
      syncCache(cacheKey, data);
    } catch (error) {
      if (!analyticsState.shifts) container.innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`;
      if (!error.isOffline) showToast(error.message);
    }
  }

  function renderTeamOverview() {
    const container = document.querySelector('#analytics-team');
    if (!container) return;
    const windowNode = document.querySelector('#analytics-team-window');
    if (windowNode) windowNode.textContent = analyticsDaysLabel(analyticsState.days);
    const data = analyticsState.team;
    if (!data) {
      container.innerHTML = '<p class="empty-state">Нет данных за период</p>';
      return;
    }
    const team = data.team || {};
    const attention = team.attention || {};
    const branches = data.branches || [];
    const employees = data.employees || [];
    const coverage = Math.round((Number(team.coverage) || 0) * 100);

    const summary = `
      <div class="analytics-summary">
        <div class="analytics-metric"><span>СОТРУДНИКОВ</span><strong>${Number(team.total) || 0}</strong><small>активных</small></div>
        <div class="analytics-metric"><span>ОЦЕНЕНО</span><strong>${Number(team.evaluated) || 0}</strong><small>из ${Number(team.total) || 0}</small></div>
        <div class="analytics-metric"><span>ОЦЕНОК</span><strong>${Number(team.evaluations) || 0}</strong><small>за период</small></div>
        <div class="analytics-metric"><span>ОХВАТ</span><strong>${coverage}%</strong><small>сотрудников</small></div>
        <div class="analytics-metric analytics-attention is-${escapeHtml(attention.level || 'unknown')}">
          <span>ВНИМАНИЕ</span><strong>${Number(attention.index || 0).toFixed(2)}</strong>
          <small>${escapeHtml(ANALYTICS_ATTENTION_LABEL[attention.level] || '—')} · цель ${Number(attention.target) || 0}</small>
        </div>
      </div>`;

    const head = `<tr><th class="heat-name">Сотрудник</th>${branches.map((branch) => `<th>${escapeHtml(branch.name)}</th>`).join('')}<th>Средний</th><th>Оценок</th><th>Последняя</th></tr>`;
    const rows = employees.length
      ? employees.map((employee) => {
          const cells = branches.map((branch) => {
            const value = employee.averages ? employee.averages[branch.code] : null;
            return `<td class="heat-cell ${analyticsScoreClass(value)}">${analyticsScore(value)}</td>`;
          }).join('');
          const last = employee.last_evaluated_at ? String(employee.last_evaluated_at).slice(0, 10) : '—';
          return `<tr>
            <td class="heat-name"><strong>${escapeHtml(employee.name)}</strong><small>${escapeHtml(employee.role_name || employee.role || '')}</small></td>
            ${cells}
            <td class="heat-cell ${analyticsScoreClass(employee.overall)}">${analyticsScore(employee.overall)}</td>
            <td class="heat-count">${Number(employee.evaluations) || 0}</td>
            <td class="heat-last">${escapeHtml(last)}</td>
          </tr>`;
        }).join('')
      : `<tr><td class="heat-empty" colspan="${branches.length + 4}">Оценок за период пока нет</td></tr>`;

    container.innerHTML = `${summary}
      <div class="heatmap-wrap">
        <table class="heatmap">
          <thead>${head}</thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
      <p class="analytics-legend"><span class="heat-cell is-low">ниже 4.0</span><span class="heat-cell is-mid">4.0–4.5</span><span class="heat-cell is-high">4.5+</span><span class="heat-cell is-empty">нет оценок</span></p>`;
  }

  function renderDrinksQuality() {
    const container = document.querySelector('#analytics-drinks');
    if (!container) return;
    const windowNode = document.querySelector('#analytics-drinks-window');
    if (windowNode) windowNode.textContent = analyticsDaysLabel(analyticsState.days);
    const data = analyticsState.drinks;
    if (!data) {
      container.innerHTML = '<p class="empty-state">Нет данных за период</p>';
      return;
    }
    const drinks = data.drinks || [];
    const params = data.problem_params || [];
    const cleanliness = data.cleanliness_by_point || [];

    const drinksHtml = drinks.length
      ? `<div class="analytics-rank">${drinks.map((drink) => {
          const percent = drink.average == null ? 0 : Math.max(2, Math.min(100, (Number(drink.average) / 5) * 100));
          return `<div class="analytics-rank-row">
            <div class="analytics-rank-head"><strong>${escapeHtml(drink.title)}</strong><span class="analytics-risk is-${escapeHtml(drink.risk)}">${escapeHtml(ANALYTICS_RISK_LABEL[drink.risk] || '')}</span></div>
            <div class="analytics-bar"><i class="${analyticsRiskBarClass(drink.risk)}" style="width:${percent}%"></i></div>
            <div class="analytics-rank-meta"><span>${escapeHtml(drink.category || '—')}</span><span>${analyticsScore(drink.average)} · ${Number(drink.evaluations) || 0} оц.</span></div>
          </div>`;
        }).join('')}</div>`
      : '<p class="empty-state">Напитки за период не оценивались</p>';

    const paramsHtml = params.length
      ? `<div class="analytics-params">${params.map((param) => {
          const percent = Math.max(2, Math.min(100, (Number(param.average) / 5) * 100));
          return `<div class="analytics-param">
            <span class="analytics-param-label">${escapeHtml(param.label)}</span>
            <div class="analytics-bar"><i class="${analyticsScoreClass(param.average)}" style="width:${percent}%"></i></div>
            <b>${analyticsScore(param.average)}</b>
          </div>`;
        }).join('')}</div>`
      : '<p class="empty-state">Параметры не оценивались</p>';

    const cleanHtml = cleanliness.length
      ? `<div class="analytics-clean">${cleanliness.map((row) => {
          const percent = Math.max(2, Math.min(100, (Number(row.average) / 5) * 100));
          return `<div class="analytics-clean-row">
            <span class="analytics-point-tag"${pointColorStyle(row.point)}>${escapeHtml(pointLabel(row.point))}</span>
            <div class="analytics-bar"><i class="${analyticsScoreClass(row.average)}" style="width:${percent}%"></i></div>
            <b>${analyticsScore(row.average)}</b>
            <small>${Number(row.evaluations) || 0} оц.</small>
          </div>`;
        }).join('')}</div>`
      : '<p class="empty-state">Оценок чистоты пока нет</p>';

    container.innerHTML = `
      <div class="analytics-grid">
        <div class="analytics-col">
          <h4 class="analytics-subtitle">Напитки-аутсайдеры</h4>
          ${drinksHtml}
        </div>
        <div class="analytics-col">
          <h4 class="analytics-subtitle">Проседающие параметры (топ-10)</h4>
          ${paramsHtml}
          <h4 class="analytics-subtitle">Чистота и порядок по точкам</h4>
          ${cleanHtml}
        </div>
      </div>`;
  }

  function renderShiftsReport() {
    const container = document.querySelector('#analytics-shifts');
    if (!container) return;
    const periodNode = document.querySelector('#analytics-shifts-period');
    if (periodNode) periodNode.textContent = `${monthNames[analyticsState.month - 1] || ''} ${analyticsState.year}`.toUpperCase();
    const data = analyticsState.shifts;
    if (!data) {
      container.innerHTML = '<p class="empty-state">Нет данных за месяц</p>';
      return;
    }
    const points = data.points || [];
    const team = data.team || {};
    const cards = points.map((point) => {
      const fact = Number(point.fact_hours) || 0;
      const plan = Number(point.plan_hours) || 0;
      const percent = plan > 0 ? Math.max(2, Math.min(100, (fact / plan) * 100)) : 0;
      const delta = Number(point.delta_hours) || 0;
      const quality = point.quality || {};
      return `<article class="analytics-point"${pointColorStyle(point.point)}>
        <div class="analytics-point-head"><span class="analytics-point-tag"${pointColorStyle(point.point)}>${escapeHtml(pointLabel(point.point))}</span><span class="analytics-point-shifts">${Number(point.shift_count) || 0} смен</span></div>
        <div class="analytics-point-hours"><strong>${fact.toFixed(1)}</strong><span>/ ${plan.toFixed(1)} ч</span></div>
        <div class="analytics-bar"><i class="${delta < 0 ? 'is-low' : 'is-high'}" style="width:${percent}%"></i></div>
        <div class="analytics-point-meta"><span>Δ ${delta > 0 ? '+' : ''}${delta.toFixed(1)} ч</span><span>ср. смена ${point.avg_shift_hours == null ? '—' : Number(point.avg_shift_hours).toFixed(1)} ч</span></div>
        <div class="analytics-point-quality">
          <div><span>Качество</span><b class="${analyticsScoreClass(quality.average)}">${analyticsScore(quality.average)}</b></div>
          <div><span>Напитки</span><b class="${analyticsScoreClass(quality.drinks_average)}">${analyticsScore(quality.drinks_average)}</b></div>
          <div><span>Чистота</span><b class="${analyticsScoreClass(quality.cleanliness_average)}">${analyticsScore(quality.cleanliness_average)}</b></div>
          <div><span>Оценок</span><b>${Number(quality.evaluations) || 0}</b></div>
        </div>
      </article>`;
    }).join('');

    const teamLine = `<div class="analytics-summary">
      <div class="analytics-metric"><span>ФАКТ</span><strong>${team.fact == null ? '—' : Number(team.fact).toFixed(1)}</strong><small>часов</small></div>
      <div class="analytics-metric"><span>Σ ОПТ</span><strong>${team.opt == null ? '—' : Number(team.opt).toFixed(1)}</strong><small>планка</small></div>
      <div class="analytics-metric"><span>Σ МИН</span><strong>${team.min == null ? '—' : Number(team.min).toFixed(1)}</strong><small>потребность</small></div>
      <div class="analytics-metric"><span>Σ МАКС</span><strong>${team.max == null ? '—' : Number(team.max).toFixed(1)}</strong><small>лимит</small></div>
    </div>`;

    container.innerHTML = `${teamLine}
      <div class="analytics-points">${cards || '<p class="empty-state">Смен за месяц нет</p>'}</div>
      ${data.note ? `<p class="analytics-note">${escapeHtml(data.note)}</p>` : ''}`;
  }

  function renderAnalyticsSelectors() {
    const monthSelect = document.querySelector('#analytics-month');
    const yearSelect = document.querySelector('#analytics-year');
    if (!monthSelect || !yearSelect) return;
    monthSelect.innerHTML = monthNames
      .map((name, index) => `<option value="${index + 1}"${analyticsState.month === index + 1 ? ' selected' : ''}>${name}</option>`)
      .join('');
    const now = new Date();
    const years = [];
    for (let year = now.getFullYear() - 1; year <= now.getFullYear() + 2; year += 1) {
      years.push(`<option value="${year}"${analyticsState.year === year ? ' selected' : ''}>${year}</option>`);
    }
    yearSelect.innerHTML = years.join('');
  }

  function setupAnalytics() {
    const view = document.querySelector('#analytics-view');
    if (!view) return;
    renderAnalyticsSelectors();
    view.querySelectorAll('[data-analytics-days]').forEach((button) => {
      button.addEventListener('click', () => {
        const days = Number(button.dataset.analyticsDays) || 30;
        if (days === analyticsState.days) return;
        analyticsState.days = days;
        view.querySelectorAll('[data-analytics-days]').forEach((item) => item.classList.toggle('is-selected', item === button));
        loadTeamOverview();
        loadDrinksQuality();
      });
    });
    // Переключатель вкладок: «Аналитика команды» ↔ «Расчёт недостачи».
    view.querySelectorAll('[data-analytics-tab]').forEach((button) => {
      button.addEventListener('click', () => setAnalyticsTab(button.dataset.analyticsTab));
    });
    const monthSelect = document.querySelector('#analytics-month');
    const yearSelect = document.querySelector('#analytics-year');
    const applyPeriod = () => {
      const month = Number(monthSelect?.value);
      const year = Number(yearSelect?.value);
      if (!month || !year) return;
      analyticsState.month = month;
      analyticsState.year = year;
      loadShiftsReport();
    };
    monthSelect?.addEventListener('change', applyPeriod);
    yearSelect?.addEventListener('change', applyPeriod);

    // Вкладка «Расчёт недостачи»: навигация по месяцам и живой пересчёт.
    document.querySelector('#shortage-month-previous')?.addEventListener('click', () => shiftShortageMonth(-1));
    document.querySelector('#shortage-month-next')?.addEventListener('click', () => shiftShortageMonth(1));
    document.querySelector('#shortage-export')?.addEventListener('click', exportShortageCsv);
    // Делегированный `input`: пересчитываем суммы, но поля не перерисовываем —
    // иначе ввод терял бы фокус и каретку.
    document.querySelector('#analytics-shortage')?.addEventListener('input', (event) => {
      const field = event.target.closest('[data-shortage-point]');
      if (!field) return;
      analyticsState.shortageInputs[field.dataset.shortagePoint] = field.value;
      recalcShortage();
    });
  }

  function setAnalyticsTab(tab) {
    const view = document.querySelector('#analytics-view');
    if (!view) return;
    analyticsState.tab = tab;
    view.querySelectorAll('[data-analytics-tab]').forEach((button) => {
      button.classList.toggle('is-selected', button.dataset.analyticsTab === tab);
    });
    const teamPanel = document.querySelector('#analytics-tab-team');
    const shortagePanel = document.querySelector('#analytics-tab-shortage');
    if (teamPanel) teamPanel.hidden = tab !== 'team';
    if (shortagePanel) shortagePanel.hidden = tab !== 'shortage';
    if (tab === 'shortage') loadShortageDistribution();
  }

  function shiftShortageMonth(step) {
    let month = analyticsState.shortageMonth + step;
    let year = analyticsState.shortageYear;
    if (month < 1) { month = 12; year -= 1; }
    if (month > 12) { month = 1; year += 1; }
    analyticsState.shortageMonth = month;
    analyticsState.shortageYear = year;
    loadShortageDistribution();
  }

  async function loadShortageDistribution() {
    const container = document.querySelector('#analytics-shortage');
    if (!container) return;
    const label = `${monthNames[analyticsState.shortageMonth - 1] || ''} ${analyticsState.shortageYear}`;
    const periodNode = document.querySelector('#analytics-shortage-period');
    if (periodNode) periodNode.textContent = label.toUpperCase();
    const monthNode = document.querySelector('#shortage-month-label');
    if (monthNode) monthNode.textContent = label;
    const cacheKey = `${CACHE_KEY_ANALYTICS_SHORTAGE}:${analyticsState.shortageYear}-${analyticsState.shortageMonth}`;
    try {
      const cached = readCache(cacheKey);
      if (cached) {
        analyticsState.shortage = cached;
        renderShortageDistribution();
      }
    } catch (error) {
      dropCorruptCache(cacheKey, error);
      analyticsState.shortage = null;
    }
    try {
      const data = await api(`/api/analytics/shortage-distribution?year=${analyticsState.shortageYear}&month=${analyticsState.shortageMonth}`);
      analyticsState.shortage = data;
      renderShortageDistribution();
      syncCache(cacheKey, data);
    } catch (error) {
      if (!analyticsState.shortage) container.innerHTML = `<p class="empty-state">${escapeHtml(error.message)}</p>`;
      if (!error.isOffline) showToast(error.message);
    }
  }

  /* Число из поля недостачи: принимает и точку, и запятую (10702.50 / 10702,50). */
  function parseShortageValue(value) {
    const number = Number(String(value ?? '').replace(',', '.').replace(/\s/g, ''));
    return Number.isFinite(number) ? number : 0;
  }

  function formatShortage(value) {
    return (Number(value) || 0).toFixed(2);
  }

  function shortageInput(code) {
    return analyticsState.shortageInputs[code] || '';
  }

  function renderShortageDistribution() {
    const container = document.querySelector('#analytics-shortage');
    if (!container) return;
    const data = analyticsState.shortage;
    if (!data) {
      container.innerHTML = '<p class="empty-state">Нет данных за месяц</p>';
      return;
    }
    const points = data.points || [];
    const employees = data.employees || [];

    // Поля ввода недостач по точкам. Значение хранится строкой в состоянии,
    // поэтому месяц можно листать, не теряя введённые суммы.
    const inputsHtml = points.length
      ? `<div class="shortage-inputs">${points.map((point) => `<label class="shortage-input-field"><span${pointColorStyle(point.code)}>${escapeHtml(point.title_alias)}</span>
          <input class="shortage-input" type="text" inputmode="decimal" autocomplete="off"
            data-shortage-point="${escapeHtml(point.code)}" value="${escapeHtml(shortageInput(point.code))}"
            placeholder="0" aria-label="Недостача на точке ${escapeHtml(point.title_alias)}"></label>`).join('')}</div>`
      : '<p class="empty-state">Активных точек нет</p>';

    const controlHtml = `<div class="shortage-control">
      <span>Введено по точкам: <b data-shortage-entered>0.00</b></span>
      <span>Распределено по сотрудникам: <b data-shortage-distributed>0.00</b></span>
    </div>`;

    const head = `<tr>
        <th class="shortage-name" rowspan="2">Сотрудник</th>
        ${points.map((point) => `<th class="shortage-point-head" colspan="3"${pointColorStyle(point.code)}>${escapeHtml(point.title_alias)}</th>`).join('')}
        <th class="shortage-total-head" rowspan="2">Итого</th>
      </tr>
      <tr>${points.map(() => '<th>Смен</th><th>Доля</th><th>Сумма</th>').join('')}</tr>`;

    const rows = employees.length
      ? employees.map((employee) => {
          const cells = points.map((point) => {
            const count = Number(employee.shifts_by_point?.[point.code]) || 0;
            const share = Number(employee.shares_on_point?.[point.code]) || 0;
            return `<td class="shortage-shifts">${count}</td>
              <td class="shortage-share">${Math.round(share * 1000) / 10}%</td>
              <td class="shortage-amount" data-shortage-cell="${employee.id}:${escapeHtml(point.code)}">0.00</td>`;
          }).join('');
          return `<tr>
            <td class="shortage-name"><strong>${escapeHtml(employee.name)}</strong><small>${escapeHtml(employee.role_name || employee.role || '')} · ${Number(employee.total_shifts) || 0} смен</small></td>
            ${cells}
            <td class="shortage-total" data-shortage-total="${employee.id}">0.00</td>
          </tr>`;
        }).join('')
      : `<tr><td class="heat-empty" colspan="${points.length * 3 + 2}">Смен за месяц нет</td></tr>`;

    container.innerHTML = `${inputsHtml}${controlHtml}
      <div class="shortage-table-wrap">
        <table class="shortage-table">
          <thead>${head}</thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`;

    recalcShortage();
  }

  /* Пересчёт сумм по всем точкам: читает текущие значения полей и обновляет
     только вычислимые ячейки и контрольные суммы — сами поля не перерисовывает. */
  function recalcShortage() {
    const data = analyticsState.shortage;
    if (!data) return;
    const points = data.points || [];
    const amounts = {};
    let entered = 0;
    points.forEach((point) => {
      const input = document.querySelector(`[data-shortage-point="${CSS.escape(point.code)}"]`);
      const value = parseShortageValue(input ? input.value : shortageInput(point.code));
      amounts[point.code] = value;
      entered += value;
    });
    let distributed = 0;
    (data.employees || []).forEach((employee) => {
      let total = 0;
      points.forEach((point) => {
        const share = Number(employee.shares_on_point?.[point.code]) || 0;
        const sum = share * (amounts[point.code] || 0);
        total += sum;
        const cell = document.querySelector(`[data-shortage-cell="${employee.id}:${CSS.escape(point.code)}"]`);
        if (cell) cell.textContent = formatShortage(sum);
      });
      distributed += total;
      const totalCell = document.querySelector(`[data-shortage-total="${employee.id}"]`);
      if (totalCell) totalCell.textContent = formatShortage(total);
    });
    const enteredNode = document.querySelector('[data-shortage-entered]');
    if (enteredNode) enteredNode.textContent = formatShortage(entered);
    const distributedNode = document.querySelector('[data-shortage-distributed]');
    if (distributedNode) distributedNode.textContent = formatShortage(distributed);
  }

  /* CSV строго по шаблону: «Сотрудник;недостача на <точка>;...». UTF-8 с BOM,
     разделитель `;`, десятичная запятая — файл открывается в Excel (RU) с кириллицей. */
  function exportShortageCsv() {
    const data = analyticsState.shortage;
    const points = (data && data.points) || [];
    if (!points.length) {
      showToast('Нет данных для экспорта');
      return;
    }
    const escapeCell = (value) => `"${String(value).replace(/"/g, '""')}"`;
    const header = ['Сотрудник', ...points.map((point) => `недостача на ${point.title_alias}`)];
    const lines = [header.map(escapeCell).join(';')];
    (data.employees || []).forEach((employee) => {
      const row = [employee.name];
      points.forEach((point) => {
        const input = document.querySelector(`[data-shortage-point="${CSS.escape(point.code)}"]`);
        const amount = parseShortageValue(input ? input.value : shortageInput(point.code));
        const share = Number(employee.shares_on_point?.[point.code]) || 0;
        row.push(formatShortage(share * amount).replace('.', ','));
      });
      lines.push(row.map(escapeCell).join(';'));
    });
    const csv = `\uFEFF${lines.join('\r\n')}\r\n`;
    const url = URL.createObjectURL(new Blob([csv], { type: 'text/csv;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `недостача-${analyticsState.shortageYear}-${String(analyticsState.shortageMonth).padStart(2, '0')}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  }

  /* Обработчики навешиваем один раз — при первом открытии экрана. */
  let bound = false;

  /* Точка входа: app.js зовёт её при открытии экрана «Аналитика». */
  function open() {
    if (!document.querySelector('#analytics-view')) return;
    if (!bound) {
      setupAnalytics();
      bound = true;
    }
    loadAnalytics();
  }

  /* Перерисовка мест, зависящих от справочника точек (app.js::refreshPointUi):
     подписи и цвета точек в сводках могли устареть после его обновления. */
  function refreshPoints() {
    if (analyticsState.drinks) renderDrinksQuality();
    if (analyticsState.shifts) renderShiftsReport();
  }

  window.NeftAnalytics = { open: open, load: loadAnalytics, refreshPoints: refreshPoints };
})();

