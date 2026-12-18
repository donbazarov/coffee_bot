/* Crew Desk — модуль «Тех. обслуживание».
 *
 * Вынесен из app.js по образцу analytics.js и cabinet.js:
 *   - экран #maintenance-view: обслуживание по точкам, остатки, журнал замен;
 *   - панель управления #control-view: оборудование, ответственные и категории ТО.
 *
 * Внешние зависимости — глобальные хелперы из app.js:
 * `api()`, `can()`, `escapeHtml()`, `showToast()`, `pointColorStyle()`,
 * `kbPageHref()` и `kbState`.
 */
(function () {
  'use strict';

  /* Точки — глобальный справочник «Основное» (колонки остатков и фильтры
     строятся из `/api/maintenance/points`), в коде нет ни одной захардкоженной
     точки. Оборудование точки и его расходники — `/api/maintenance/equipment`,
     ответственные — `/api/maintenance/responsibles`. Авто-задачи (заявка/замена)
     ставит сервер ответственному — здесь только отображение. */

  const maintenanceState = {
    tab: 'overview',
    canManage: can('maintenance'),
    points: [],
    parts: [],
    partsLoaded: false,
    categories: [],
    equipment: [],
    responsibles: {},
    users: [],
    kinds: [],
    overview: null,
    stock: null,
    logs: [],
    stats: null,
    filter: 'all',
    overviewFilter: { status: 'all', point: 'all', category: 'all', equipment: 'all', query: '' },
    stockFilter: { lowOnly: false, category: 'all', query: '' },
    loading: false,
  };

  const MAINTENANCE_STATUS = {
    overdue: 'Просрочено',
    soon: 'Скоро',
    ok: 'В порядке',
    new: 'Не обслуживалось',
    none: 'По мере износа',
  };

  function maintenanceStatusLabel(status) {
    return MAINTENANCE_STATUS[status] || status;
  }

  function maintenanceDate(value) {
    if (!value) return '—';
    const parts = String(value).slice(0, 10).split('-');
    return parts.length === 3 ? `${parts[2]}.${parts[1]}.${parts[0]}` : String(value);
  }

  function maintenanceToday() {
    const now = new Date();
    return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  }

  function maintenanceSetStatus(message) {
    const node = document.querySelector('#maintenance-status');
    if (node) node.textContent = message || '';
  }

  function maintenanceSetTab(tab) {
    maintenanceState.tab = tab;
    document.querySelectorAll('#maintenance-tabs [data-maintenance-tab]').forEach((button) => {
      button.classList.toggle('is-selected', button.dataset.maintenanceTab === tab);
    });
    document.querySelectorAll('[data-maintenance-panel]').forEach((panel) => {
      panel.hidden = panel.dataset.maintenancePanel !== tab;
    });
    loadMaintenance();
  }

  function openMaintenance() {
    setupMaintenance();
    maintenanceSetTab(maintenanceState.tab || 'overview');
  }

  async function maintenanceEnsurePoints(force = false) {
    if (maintenanceState.points.length && !force) return maintenanceState.points;
    const data = await api('/api/maintenance/points');
    maintenanceState.points = data.points || [];
    return maintenanceState.points;
  }

  async function maintenanceEnsureEquipment(force = false) {
    if (maintenanceState.equipment.length && !force) return maintenanceState.equipment;
    const data = await api('/api/maintenance/equipment');
    maintenanceState.equipment = data.equipment || [];
    return maintenanceState.equipment;
  }

  async function maintenanceEnsureParts(force = false) {
    if (maintenanceState.parts.length && !force) return maintenanceState.parts;
    const data = await api('/api/maintenance/parts');
    maintenanceState.parts = data.parts || [];
    return maintenanceState.parts;
  }

  async function loadMaintenance() {
    if (maintenanceState.loading) return;
    maintenanceState.loading = true;
    maintenanceSetStatus('Загрузка…');
    try {
      await maintenanceEnsurePoints();
      if (maintenanceState.tab === 'overview') {
        maintenanceState.overview = await api('/api/maintenance/overview');
        renderMaintenanceOverview();
      } else if (maintenanceState.tab === 'stock') {
        maintenanceState.stock = await api('/api/maintenance/stock');
        renderMaintenanceStock();
      } else {
        const data = await api('/api/maintenance/logs');
        maintenanceState.logs = data.items || [];
        maintenanceState.stats = data.stats || null;
        renderMaintenanceLogs();
      }
      maintenanceSetStatus('');
    } catch (error) {
      maintenanceSetStatus(error.message);
    } finally {
      maintenanceState.loading = false;
    }
  }

  /* Имя запчасти в ТО: карточкой запчасти владеет страница базы знаний
     (`equipment_parts.page_id`), поэтому название ведёт на неё — тот же декоратор,
     что у `kbLinkify` (иконка статьи, акцентный цвет). Клик ловит общий
     делегированный обработчик `[data-kb-page]`, свой не нужен. Без привязанной
     страницы (запись без БЗ или страница удалена) остаётся обычный текст. */
  function maintenancePartNameMarkup(name, pageId) {
    const label = escapeHtml(name);
    const id = Number(pageId || 0);
    if (!id) return label;
    return `<a class="neft-page-link" href="${kbPageHref(id)}" data-kb-page="${id}"><svg class="icon" aria-hidden="true"><use href="#i-book"></use></svg>${label}</a>`;
  }

  function maintenanceCategoryKey(label) {
    return label ? String(label) : '__none__';
  }

  function maintenanceCategoryColorStyle(color) {
    return color ? ` style="--announcement-color:${escapeHtml(color)}"` : '';
  }

  function maintenanceCollectCategories(items) {
    const map = new Map();
    let hasUncategorized = false;
    (items || []).forEach((item) => {
      if (!item.category_label) {
        hasUncategorized = true;
        return;
      }
      const key = maintenanceCategoryKey(item.category_label);
      if (!map.has(key)) {
        map.set(key, { key, label: item.category_label, color: item.category_color || '' });
      }
    });
    const list = Array.from(map.values());
    if (list.length && hasUncategorized) {
      list.push({ key: '__none__', label: 'Без категории', color: '' });
    }
    return list;
  }

  function maintenanceRenderCategoryChips(container, categories, activeKey, attrName) {
    if (!container) return;
    if (categories.length < 2) {
      container.innerHTML = '';
      container.hidden = true;
      return;
    }
    container.hidden = false;
    container.innerHTML = [
      `<button class="chip ${activeKey === 'all' ? 'is-selected' : ''}" type="button" ${attrName}="all">Все категории</button>`,
      ...categories.map((cat) => {
        const dot = cat.color ? `<i class="maintenance-dot" style="background:${escapeHtml(cat.color)}" aria-hidden="true"></i>` : '';
        return `<button class="chip ${activeKey === cat.key ? 'is-selected' : ''}" type="button" ${attrName}="${escapeHtml(cat.key)}">${dot}${escapeHtml(cat.label)}</button>`;
      }),
    ].join('');
  }

  function renderMaintenanceOverview() {
    const list = document.querySelector('#maintenance-overview-list');
    const summary = document.querySelector('#maintenance-summary');
    const filtersBox = document.querySelector('#maintenance-overview-filters');
    const pointsBox = document.querySelector('#maintenance-overview-points');
    const catsBox = document.querySelector('#maintenance-overview-categories');
    const eqSelect = document.querySelector('#maintenance-overview-equipment');
    const metaBox = document.querySelector('#maintenance-overview-meta');
    if (!list || !summary) return;
    const data = maintenanceState.overview;
    if (!data) {
      list.innerHTML = '';
      summary.innerHTML = '';
      if (filtersBox) filtersBox.hidden = true;
      return;
    }

    const items = data.items || [];
    if (!items.length) {
      summary.innerHTML = '';
      if (filtersBox) filtersBox.hidden = true;
      list.innerHTML = '<p class="empty-state">Пока нечего обслуживать: заведите запчасти в Базе знаний (раздел «Оборудование») и привяжите их к установкам в панели управления, блок «Оборудование».</p>';
      return;
    }
    if (filtersBox) filtersBox.hidden = false;

    const f = maintenanceState.overviewFilter;
    const points = maintenanceState.points || [];
    if (pointsBox) {
      if (points.length > 1) {
        pointsBox.hidden = false;
        pointsBox.innerHTML = [
          `<button class="chip ${f.point === 'all' ? 'is-selected' : ''}" type="button" data-maintenance-ov-point="all">Все точки</button>`,
          ...points.map((pt) => `<button class="chip ${f.point === pt.code ? 'is-selected' : ''}" type="button" data-maintenance-ov-point="${escapeHtml(pt.code)}">${escapeHtml(pt.title_alias || pt.code)}</button>`),
        ].join('');
      } else {
        pointsBox.innerHTML = '';
        pointsBox.hidden = true;
      }
    }

    const unitsMap = new Map();
    const unitNameCounts = new Map();
    items.forEach((item) => {
      if (f.point !== 'all' && item.point_code !== f.point) return;
      if (!item.equipment_id) return;
      const key = String(item.equipment_id);
      if (!unitsMap.has(key)) {
        const name = item.equipment_name || `Оборудование #${key}`;
        unitsMap.set(key, { id: key, name, pointName: item.point_name || '' });
        unitNameCounts.set(name, (unitNameCounts.get(name) || 0) + 1);
      }
    });
    if (f.equipment !== 'all' && !unitsMap.has(f.equipment)) {
      f.equipment = 'all';
    }
    if (eqSelect) {
      const units = Array.from(unitsMap.values());
      if (units.length > 1) {
        eqSelect.hidden = false;
        eqSelect.innerHTML = [
          '<option value="all">Всё оборудование</option>',
          ...units.map((u) => {
            const suffix = f.point === 'all' && (unitNameCounts.get(u.name) || 0) > 1 && u.pointName ? ` · ${u.pointName}` : '';
            return `<option value="${escapeHtml(u.id)}">${escapeHtml(u.name + suffix)}</option>`;
          }),
        ].join('');
        eqSelect.value = f.equipment;
      } else {
        eqSelect.innerHTML = '';
        eqSelect.hidden = true;
      }
    }

    const categories = maintenanceCollectCategories(items);
    if (f.category !== 'all' && !categories.some((cat) => cat.key === f.category)) {
      f.category = 'all';
    }
    maintenanceRenderCategoryChips(catsBox, categories, f.category, 'data-maintenance-ov-category');

    const query = f.query.trim().toLowerCase();
    const baseItems = items.filter((item) => {
      if (f.point !== 'all' && item.point_code !== f.point) return false;
      if (f.equipment !== 'all' && String(item.equipment_id) !== f.equipment) return false;
      if (f.category !== 'all' && maintenanceCategoryKey(item.category_label) !== f.category) return false;
      if (query) {
        const haystack = [
          item.name, item.model, item.article,
          item.equipment_name, item.point_name, item.category_label,
        ].filter(Boolean).join(' ').toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });

    const counts = { overdue: 0, soon: 0, ok: 0, new: 0, none: 0 };
    baseItems.forEach((item) => {
      if (Object.prototype.hasOwnProperty.call(counts, item.status)) counts[item.status] += 1;
    });
    summary.innerHTML = ['overdue', 'soon', 'ok', 'new', 'none'].map((status) => {
      const active = f.status === status;
      return `<button type="button" class="maintenance-card is-${status}${active ? ' is-selected' : ''}" data-maintenance-status-filter="${status}" aria-pressed="${active}">
        <span class="maintenance-card-label"><i class="maintenance-dot is-${status}" aria-hidden="true"></i>${maintenanceStatusLabel(status)}</span>
        <strong>${Number(counts[status] || 0)}</strong>
      </button>`;
    }).join('');

    const visible = f.status === 'all' ? baseItems : baseItems.filter((item) => item.status === f.status);
    const hasActiveFilter = f.status !== 'all' || f.point !== 'all' || f.category !== 'all' || f.equipment !== 'all' || Boolean(query);
    if (metaBox) {
      if (hasActiveFilter) {
        metaBox.hidden = false;
        metaBox.innerHTML = `<span>Показано ${visible.length} из ${items.length}</span><button class="text-button" type="button" data-maintenance-ov-reset>Сбросить фильтры</button>`;
      } else {
        metaBox.innerHTML = '';
        metaBox.hidden = true;
      }
    }

    if (!visible.length) {
      list.innerHTML = '<div class="maintenance-empty"><p class="empty-state">По выбранным фильтрам ничего не найдено.</p><button class="button button-quiet" type="button" data-maintenance-ov-reset>Сбросить фильтры</button></div>';
      return;
    }

    const canManage = maintenanceState.canManage;
    const cards = visible.map((item) => {
      const due = item.next_due_date
        ? `${maintenanceDate(item.next_due_date)}${item.days_left != null ? `<small>${item.days_left < 0 ? `просрочено на ${Math.abs(item.days_left)} дн.` : item.days_left === 0 ? 'сегодня' : `через ${item.days_left} дн.`}</small>` : ''}`
        : '—';
      return `<article class="maintenance-item-card is-${item.status}">
        <div class="maintenance-item-head">
          <span class="maintenance-part">
            <i class="category-swatch"${maintenanceCategoryColorStyle(item.category_color)}></i>
            <span>
              <strong>${maintenancePartNameMarkup(item.name, item.page_id)}</strong>
              ${item.model ? `<small>${escapeHtml(item.model)}</small>` : ''}
            </span>
          </span>
          <span class="maintenance-badge is-${item.status}">${maintenanceStatusLabel(item.status)}</span>
        </div>
        <div class="maintenance-item-meta">
          <span class="point-badge"${pointColorStyle(item.point_code)}>${escapeHtml(item.point_name)}</span>
          ${item.equipment_name ? `<span class="maintenance-meta-tag">${escapeHtml(item.equipment_name)}</span>` : ''}
          ${item.category_label ? `<span class="maintenance-meta-cat">${escapeHtml(item.category_label)}</span>` : ''}
        </div>
        <dl class="maintenance-item-facts">
          <div class="maintenance-fact maintenance-fact-due is-${item.status}">
            <dt>Следующая</dt>
            <dd>${due}</dd>
          </div>
          <div class="maintenance-fact">
            <dt>Последняя</dt>
            <dd>${maintenanceDate(item.last_replaced)}</dd>
          </div>
          <div class="maintenance-fact">
            <dt>Интервал</dt>
            <dd>${item.replacement_interval_days ? `${Number(item.replacement_interval_days)} дн.` : 'по износу'}</dd>
          </div>
        </dl>
        ${canManage ? `<div class="maintenance-item-foot"><button class="button button-quiet maintenance-item-action" type="button" data-maintenance-quick-log="${escapeHtml(item.point_code)}:${Number(item.equipment_id)}:${Number(item.part_id)}"><svg class="icon" aria-hidden="true"><use href="#i-plus"></use></svg>Записать замену</button></div>` : ''}
      </article>`;
    }).join('');
    list.innerHTML = `<div class="maintenance-grid">${cards}</div>`;
  }

  function renderMaintenanceStock() {
    const box = document.querySelector('#maintenance-stock-table');
    const filtersBox = document.querySelector('#maintenance-stock-filters');
    const chipsBox = document.querySelector('#maintenance-stock-chips');
    const metaBox = document.querySelector('#maintenance-stock-meta');
    if (!box) return;
    const data = maintenanceState.stock;
    if (!data) {
      box.innerHTML = '';
      if (filtersBox) filtersBox.hidden = true;
      return;
    }
    const points = data.points || [];
    const parts = data.parts || [];
    if (!points.length) {
      if (filtersBox) filtersBox.hidden = true;
      box.innerHTML = '<p class="empty-state">Нет активных точек — заведите их в панели управления, вкладка «Основное».</p>';
      return;
    }
    if (!parts.length) {
      if (filtersBox) filtersBox.hidden = true;
      box.innerHTML = '<p class="empty-state">Каталог пуст — заведите запчасти в разделе «Оборудование» БЗ.</p>';
      return;
    }
    if (filtersBox) filtersBox.hidden = false;

    const isLowPart = (part) => {
      const quantities = part.quantities || {};
      const min = Number(part.min_stock || 0);
      return points.some((pt) => Object.prototype.hasOwnProperty.call(quantities, pt.code) && Number(quantities[pt.code]) < min);
    };

    const f = maintenanceState.stockFilter;
    const categories = maintenanceCollectCategories(parts);
    if (f.category !== 'all' && !categories.some((cat) => cat.key === f.category)) {
      f.category = 'all';
    }
    const query = f.query.trim().toLowerCase();
    const baseParts = parts.filter((part) => {
      if (f.category !== 'all' && maintenanceCategoryKey(part.category_label) !== f.category) return false;
      if (query) {
        const haystack = [part.name, part.model, part.article, part.category_label]
          .filter(Boolean).join(' ').toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });

    const lowCount = baseParts.filter(isLowPart).length;
    const visible = f.lowOnly ? baseParts.filter(isLowPart) : baseParts;

    if (chipsBox) {
      const chips = [];
      if (lowCount > 0 || f.lowOnly) {
        chips.push(`<button class="chip maintenance-chip-low${f.lowOnly ? ' is-selected' : ''}" type="button" data-maintenance-stock-low aria-pressed="${f.lowOnly}">Ниже минимума · ${lowCount}</button>`);
      }
      if (categories.length >= 2) {
        if (chips.length) chips.push('<span class="maintenance-chip-sep" aria-hidden="true"></span>');
        chips.push(`<button class="chip ${f.category === 'all' ? 'is-selected' : ''}" type="button" data-maintenance-stock-category="all">Все категории</button>`);
        categories.forEach((cat) => {
          const dot = cat.color ? `<i class="maintenance-dot" style="background:${escapeHtml(cat.color)}" aria-hidden="true"></i>` : '';
          chips.push(`<button class="chip ${f.category === cat.key ? 'is-selected' : ''}" type="button" data-maintenance-stock-category="${escapeHtml(cat.key)}">${dot}${escapeHtml(cat.label)}</button>`);
        });
      }
      chipsBox.hidden = !chips.length;
      chipsBox.innerHTML = chips.join('');
    }

    const hasActiveFilter = f.lowOnly || f.category !== 'all' || Boolean(query);
    if (metaBox) {
      if (hasActiveFilter) {
        metaBox.hidden = false;
        metaBox.innerHTML = `<span>Показано ${visible.length} из ${parts.length}</span><button class="text-button" type="button" data-maintenance-stock-reset>Сбросить фильтры</button>`;
      } else {
        metaBox.innerHTML = '';
        metaBox.hidden = true;
      }
    }

    if (!visible.length) {
      box.innerHTML = '<div class="maintenance-empty"><p class="empty-state">По выбранным фильтрам ничего не найдено.</p><button class="button button-quiet" type="button" data-maintenance-stock-reset>Сбросить фильтры</button></div>';
      return;
    }

    const canManage = maintenanceState.canManage;
    const cards = visible.map((part) => {
      const quantities = part.quantities || {};
      const hasLow = isLowPart(part);
      const cells = points.map((point) => {
        const has = Object.prototype.hasOwnProperty.call(quantities, point.code);
        const value = has ? Number(quantities[point.code]) : null;
        const low = has && value < Number(part.min_stock || 0);
        const label = has ? String(value) : '—';
        const title = escapeHtml(point.title_alias || point.code);
        const cls = `maintenance-qty-tile${low ? ' is-low' : ''}${has ? '' : ' is-empty'}`;
        const inner = `<span class="maintenance-qty-point"><i class="point-swatch" aria-hidden="true"></i><span>${title}</span></span><strong class="maintenance-qty-val">${label}</strong>`;
        if (!canManage) {
          return `<div class="${cls} is-readonly"${pointColorStyle(point.code)}>${inner}</div>`;
        }
        return `<button class="${cls}" type="button" data-maintenance-stock="${part.part_id}:${escapeHtml(point.code)}"${pointColorStyle(point.code)} title="Изменить остаток: ${title}">${inner}</button>`;
      }).join('');
      return `<article class="maintenance-stock-card${hasLow ? ' is-low' : ''}">
        <div class="maintenance-stock-head">
          <span class="maintenance-part">
            <i class="category-swatch"${maintenanceCategoryColorStyle(part.category_color)}></i>
            <span>
              <strong>${maintenancePartNameMarkup(part.name, part.page_id)}</strong>
              ${part.model ? `<small>${escapeHtml(part.model)}</small>` : ''}
            </span>
          </span>
          <span class="maintenance-min-badge">мин. ${Number(part.min_stock || 0)}</span>
        </div>
        <div class="maintenance-stock-points">${cells}</div>
      </article>`;
    }).join('');
    box.innerHTML = `<div class="maintenance-grid">${cards}</div>`;
  }

  function renderMaintenanceLogs() {
    const box = document.querySelector('#maintenance-log-list');
    const statsBox = document.querySelector('#maintenance-stats');
    const filters = document.querySelector('#maintenance-log-filters');
    if (!box) return;
    const canManage = maintenanceState.canManage;
    if (filters) {
      filters.innerHTML = [`<button class="chip ${maintenanceState.filter === 'all' ? 'is-selected' : ''}" type="button" data-maintenance-filter="all">Все точки</button>`]
        .concat(maintenanceState.points.map((item) => `<button class="chip ${maintenanceState.filter === item.code ? 'is-selected' : ''}" type="button" data-maintenance-filter="${escapeHtml(item.code)}">${escapeHtml(item.title_alias || item.code)}</button>`))
        .join('');
    }
    const stats = maintenanceState.stats || {};
    if (statsBox) {
      statsBox.innerHTML = `
        <div class="maintenance-stat"><strong>${Number(stats.total || 0)}</strong><small>всего замен</small></div>
        <div class="maintenance-stat"><strong>${Number(stats.last_30_days || 0)}</strong><small>за 30 дней</small></div>
        <div class="maintenance-stat"><strong>${Number(stats.last_90_days || 0)}</strong><small>за 90 дней</small></div>
        <div class="maintenance-stat maintenance-stat-wide"><strong>${escapeHtml((stats.by_part || []).map((row) => `${row.label} · ${row.total}`).join(' · ') || '—')}</strong><small>чаще всего меняли</small></div>`;
    }
    const items = (maintenanceState.logs || []).filter(
      (item) => maintenanceState.filter === 'all' || item.point_code === maintenanceState.filter);
    if (!items.length) {
      box.innerHTML = '<p class="empty-state">Записей пока нет. Кнопка «Записать замену» создаёт запись журнала и пересчитывает срок следующей замены.</p>';
      return;
    }
    box.innerHTML = items.map((item) => `
      <article class="maintenance-log">
        <div class="maintenance-log-main">
          <span class="maintenance-log-date">${maintenanceDate(item.replaced_at)}</span>
          <span class="maintenance-log-part"><strong>${maintenancePartNameMarkup(item.part_name, item.part_page_id)}</strong>${item.part_model ? `<small>${escapeHtml(item.part_model)}</small>` : ''}</span>
          <span class="maintenance-log-point">${escapeHtml(item.point_name)}</span>
          ${item.equipment_name ? `<span class="maintenance-log-point">${escapeHtml(item.equipment_name)}</span>` : ''}
          <span class="maintenance-log-qty">${Number(item.quantity || 1)} шт.</span>
          <span class="maintenance-log-next">${item.next_due_date ? `следующая: ${maintenanceDate(item.next_due_date)}` : 'без срока'}</span>
        </div>
        ${item.comment ? `<p class="maintenance-log-comment">${escapeHtml(item.comment)}</p>` : ''}
        <div class="maintenance-log-foot">
          ${item.author ? `<span class="maintenance-log-author">${escapeHtml(item.author)}</span>` : ''}
          ${item.photo_url ? `<a class="neft-page-link" href="${escapeHtml(item.photo_url)}" target="_blank" rel="noopener">Фото</a>` : ''}
          ${canManage ? `<button class="text-button" type="button" data-maintenance-log-delete="${Number(item.id)}">Удалить</button>` : ''}
        </div>
      </article>`).join('');
  }

  function maintenanceFormError(nodeId, message) {
    const node = document.querySelector(nodeId);
    if (!node) { showToast(message); return; }
    node.textContent = message;
    node.hidden = false;
  }

  async function openMaintenanceLogDialog(preset = null) {
    const dialog = document.querySelector('#maintenance-log-dialog');
    const form = document.querySelector('#maintenance-log-form');
    if (!dialog || !form) return;
    form.reset();
    try {
      const [points, equipment] = await Promise.all([
        maintenanceEnsurePoints(),
        maintenanceEnsureEquipment(),
      ]);
      if (!points.length) { showToast('Сначала заведите точки в панели управления'); return; }
      if (!equipment.length) { showToast('Сначала заведите оборудование в панели управления'); return; }
      form.elements.point_code.innerHTML = points
        .map((item) => `<option value="${escapeHtml(item.code)}">${escapeHtml(item.title_alias || item.code)}</option>`).join('');
      if (preset && typeof preset === 'object' && preset.point_code && points.some((pt) => pt.code === preset.point_code)) {
        form.elements.point_code.value = preset.point_code;
      }
      maintenanceFillEquipmentSelect(form, equipment);
      if (preset && typeof preset === 'object' && preset.equipment_id) {
        const eqValue = String(preset.equipment_id);
        if (Array.from(form.elements.equipment_id.options).some((opt) => opt.value === eqValue)) {
          form.elements.equipment_id.value = eqValue;
          maintenanceFillPartSelect(form, equipment);
        }
      }
      if (preset && typeof preset === 'object' && preset.part_id) {
        const partValue = String(preset.part_id);
        if (Array.from(form.elements.part_id.options).some((opt) => opt.value === partValue)) {
          form.elements.part_id.value = partValue;
        }
      }
      form.elements.replaced_at.value = maintenanceToday();
      form.elements.quantity.value = '1';
      const error = document.querySelector('#maintenance-log-error');
      if (error) error.hidden = true;
      dialog.showModal();
    } catch (error) {
      showToast(error.message);
    }
  }

  /* Оборудование в форме замены фильтруется по точке, а запчасти — по
     оборудованию: одна и та же установка использует свой список расходников. */
  function maintenanceFillEquipmentSelect(form, equipment) {
    const pointCode = form.elements.point_code.value;
    const units = (equipment || []).filter((item) => !pointCode || item.point_code === pointCode);
    form.elements.equipment_id.innerHTML = units.length
      ? units.map((item) => `<option value="${Number(item.id)}">${escapeHtml(item.name)}</option>`).join('')
      : '<option value="">Нет оборудования на точке</option>';
    maintenanceFillPartSelect(form, equipment);
  }

  function maintenanceFillPartSelect(form, equipment) {
    const unitId = Number(form.elements.equipment_id.value || 0);
    const unit = (equipment || []).find((item) => Number(item.id) === unitId);
    const parts = (unit && unit.parts) || [];
    form.elements.part_id.innerHTML = parts.length
      ? parts.map((part) => `<option value="${Number(part.part_id)}">${escapeHtml(part.name)}${part.model ? ` · ${escapeHtml(part.model)}` : ''}</option>`).join('')
      : '<option value="">Нет расходников у оборудования</option>';
  }

  async function submitMaintenanceLog(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const payload = {
      point_code: form.elements.point_code.value,
      equipment_id: Number(form.elements.equipment_id.value || 0),
      part_id: Number(form.elements.part_id.value || 0),
      quantity: Number(form.elements.quantity.value || 1),
      replaced_at: form.elements.replaced_at.value,
      comment: form.elements.comment.value.trim(),
    };
    if (!payload.equipment_id) { maintenanceFormError('#maintenance-log-error', 'Выберите оборудование'); return; }
    if (!payload.part_id) { maintenanceFormError('#maintenance-log-error', 'Выберите запчасть'); return; }
    if (form.elements.next_due_date.value) payload.next_due_date = form.elements.next_due_date.value;
    const submit = form.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      await api('/api/maintenance/logs', { method: 'POST', body: JSON.stringify(payload) });
      document.querySelector('#maintenance-log-dialog')?.close();
      showToast('Запись добавлена, остаток уменьшен');
      maintenanceState.overview = null;
      maintenanceState.stock = null;
      await loadMaintenance();
    } catch (error) {
      maintenanceFormError('#maintenance-log-error', error.message);
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  function openMaintenanceStockDialog(key) {
    const dialog = document.querySelector('#maintenance-stock-dialog');
    const form = document.querySelector('#maintenance-stock-form');
    if (!dialog || !form || !key) return;
    const [partId, pointCode] = String(key).split(':');
    const part = ((maintenanceState.stock && maintenanceState.stock.parts) || [])
      .find((item) => String(item.part_id) === partId);
    const point = maintenanceState.points.find((item) => item.code === pointCode);
    form.reset();
    form.elements.point_code.value = pointCode;
    form.elements.part_id.value = partId;
    const current = part && Object.prototype.hasOwnProperty.call(part.quantities || {}, pointCode)
      ? part.quantities[pointCode] : 0;
    form.elements.quantity.value = String(current);
    const title = document.querySelector('#maintenance-stock-title');
    if (title) title.textContent = `${part ? part.name : 'Запчасть'} · ${point ? (point.title_alias || point.code) : pointCode}`;
    const error = document.querySelector('#maintenance-stock-error');
    if (error) error.hidden = true;
    dialog.showModal();
  }

  async function submitMaintenanceStock(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const payload = {
      point_code: form.elements.point_code.value,
      part_id: Number(form.elements.part_id.value),
      quantity: Number(form.elements.quantity.value),
    };
    const submit = form.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      const data = await api('/api/maintenance/stock', { method: 'PATCH', body: JSON.stringify(payload) });
      document.querySelector('#maintenance-stock-dialog')?.close();
      maintenanceState.stock = data.matrix;
      maintenanceState.overview = null;
      renderMaintenanceStock();
      const created = Number((data.automation || {}).request || 0) + Number((data.automation || {}).replacement || 0);
      showToast(created ? `Остаток обновлён, создано задач: ${created}` : 'Остаток обновлён');
    } catch (error) {
      maintenanceFormError('#maintenance-stock-error', error.message);
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  async function deleteMaintenanceLog(logId) {
    if (!window.confirm('Удалить запись журнала?')) return;
    try {
      const data = await api(`/api/maintenance/logs/${logId}`, { method: 'DELETE' });
      maintenanceState.logs = data.items || [];
      maintenanceState.stats = data.stats || null;
      maintenanceState.overview = null;
      renderMaintenanceLogs();
      showToast('Запись удалена');
    } catch (error) {
      showToast(error.message);
    }
  }

  function setupMaintenance() {
    const bind = (selector, handler, event = 'click') => {
      const node = document.querySelector(selector);
      if (!node || node.dataset.maintenanceBound) return;
      node.dataset.maintenanceBound = '1';
      node.addEventListener(event, handler);
    };
    bind('#maintenance-tabs', (event) => {
      const button = event.target.closest('[data-maintenance-tab]');
      if (button) maintenanceSetTab(button.dataset.maintenanceTab);
    });
    bind('#maintenance-stock-table', (event) => {
      const button = event.target.closest('[data-maintenance-stock]');
      if (button) openMaintenanceStockDialog(button.dataset.maintenanceStock);
    });
    bind('#maintenance-log-list', (event) => {
      const button = event.target.closest('[data-maintenance-log-delete]');
      if (button) deleteMaintenanceLog(Number(button.dataset.maintenanceLogDelete));
    });
    bind('#maintenance-log-filters', (event) => {
      const chip = event.target.closest('[data-maintenance-filter]');
      if (!chip) return;
      maintenanceState.filter = chip.dataset.maintenanceFilter;
      renderMaintenanceLogs();
    });
    bind('#maintenance-summary', (event) => {
      const card = event.target.closest('[data-maintenance-status-filter]');
      if (!card) return;
      const status = card.dataset.maintenanceStatusFilter;
      maintenanceState.overviewFilter.status = maintenanceState.overviewFilter.status === status ? 'all' : status;
      renderMaintenanceOverview();
    });
    bind('#maintenance-overview-points', (event) => {
      const chip = event.target.closest('[data-maintenance-ov-point]');
      if (!chip) return;
      maintenanceState.overviewFilter.point = chip.dataset.maintenanceOvPoint;
      renderMaintenanceOverview();
    });
    bind('#maintenance-overview-categories', (event) => {
      const chip = event.target.closest('[data-maintenance-ov-category]');
      if (!chip) return;
      maintenanceState.overviewFilter.category = chip.dataset.maintenanceOvCategory;
      renderMaintenanceOverview();
    });
    bind('#maintenance-overview-equipment', (event) => {
      maintenanceState.overviewFilter.equipment = event.currentTarget.value || 'all';
      renderMaintenanceOverview();
    }, 'change');
    bind('#maintenance-overview-search', (event) => {
      maintenanceState.overviewFilter.query = event.currentTarget.value || '';
      renderMaintenanceOverview();
    }, 'input');
    bind('#maintenance-stock-search', (event) => {
      maintenanceState.stockFilter.query = event.currentTarget.value || '';
      renderMaintenanceStock();
    }, 'input');
    bind('#maintenance-stock-chips', (event) => {
      const lowChip = event.target.closest('[data-maintenance-stock-low]');
      if (lowChip) {
        maintenanceState.stockFilter.lowOnly = !maintenanceState.stockFilter.lowOnly;
        renderMaintenanceStock();
        return;
      }
      const catChip = event.target.closest('[data-maintenance-stock-category]');
      if (catChip) {
        maintenanceState.stockFilter.category = catChip.dataset.maintenanceStockCategory;
        renderMaintenanceStock();
      }
    });
    bind('#maintenance-view', (event) => {
      if (event.target.closest('[data-maintenance-ov-reset]')) {
        maintenanceState.overviewFilter = { status: 'all', point: 'all', category: 'all', equipment: 'all', query: '' };
        const search = document.querySelector('#maintenance-overview-search');
        if (search) search.value = '';
        renderMaintenanceOverview();
        return;
      }
      if (event.target.closest('[data-maintenance-stock-reset]')) {
        maintenanceState.stockFilter = { lowOnly: false, category: 'all', query: '' };
        const search = document.querySelector('#maintenance-stock-search');
        if (search) search.value = '';
        renderMaintenanceStock();
        return;
      }
      const quick = event.target.closest('[data-maintenance-quick-log]');
      if (quick) {
        const [pointCode, eqId, partId] = String(quick.dataset.maintenanceQuickLog).split(':');
        openMaintenanceLogDialog({
          point_code: pointCode,
          equipment_id: Number(eqId),
          part_id: Number(partId),
        });
      }
    });
    bind('#maintenance-log-add', () => openMaintenanceLogDialog());
    bind('#maintenance-log-form', submitMaintenanceLog, 'submit');
    // Точка в записи замены пересобирает список оборудования, оборудование — запчасти.
    bind('#maintenance-log-point', () => maintenanceFillEquipmentSelect(
      document.querySelector('#maintenance-log-form'), maintenanceState.equipment), 'change');
    bind('#maintenance-log-equipment', () => maintenanceFillPartSelect(
      document.querySelector('#maintenance-log-form'), maintenanceState.equipment), 'change');
    bind('#maintenance-stock-form', submitMaintenanceStock, 'submit');
    bind('#maintenance-equipment-add', () => openMaintenanceEquipmentDialog(null));
    bind('#maintenance-equipment-form', submitMaintenanceEquipment, 'submit');
    bind('#maintenance-equipment', onMaintenanceEquipmentAction);
    bind('#maintenance-responsibles', onMaintenanceResponsibleChange, 'change');
    bind('#maintenance-category-add', () => openMaintenanceCategoryDialog(null));
    bind('#maintenance-category-form', submitMaintenanceCategory, 'submit');
    bind('#maintenance-categories', onMaintenanceCategoryAction);
  }

  /* --- Панель управления: оборудование, ответственные и категории ТО ------ */

  async function loadMaintenanceAdmin() {
    setupMaintenance();
    try {
      const [points, categories, equipment, users, responsible] = await Promise.all([
        api('/api/maintenance/points'),
        api('/api/maintenance/categories'),
        api('/api/maintenance/equipment'),
        api('/api/users'),
        api('/api/maintenance/responsibles'),
      ]);
      maintenanceState.points = points.points || [];
      maintenanceState.categories = categories.categories || [];
      maintenanceState.equipment = equipment.equipment || [];
      maintenanceState.users = (users || []).filter((user) => user.is_active);
      maintenanceState.responsibles = responsible.responsibles || {};
      maintenanceState.kinds = responsible.kinds || [];
      renderMaintenanceEquipment();
      renderMaintenanceResponsibles();
      renderMaintenanceCategories();
    } catch (error) {
      showToast(error.message);
    }
  }

  function renderMaintenanceEquipment() {
    const node = document.querySelector('#maintenance-equipment');
    if (!node) return;
    const items = maintenanceState.equipment || [];
    node.innerHTML = items.length ? items.map((item) => {
      const parts = (item.parts || []).map((part) =>
        `<span class="maintenance-part-chip" style="--announcement-color:${escapeHtml(part.category_color || '#7b8794')}">${escapeHtml(part.name)}</span>`).join('');
      return `
      <article class="announcement-category">
        <span class="category-swatch" style="--announcement-color:${item.is_active ? '#4cbfa9' : '#7b8794'}"></span>
        <strong>${escapeHtml(item.name)}</strong>
        <span class="category-flags">${escapeHtml(item.point_alias || item.point_code)}${item.is_active ? '' : ' · выкл'}</span>
        <span class="maintenance-part-chips">${parts || '<span class="maintenance-part-chip is-empty">расходники не выбраны</span>'}</span>
        <div class="category-actions">
          <button class="text-button" type="button" data-maintenance-equipment-edit="${Number(item.id)}">Изменить</button>
          <button class="text-button" type="button" data-maintenance-equipment-delete="${Number(item.id)}">Удалить</button>
        </div>
      </article>`;
    }).join('') : '<p class="empty-state">Оборудования нет</p>';
  }

  /* Ответственные: на каждую точку — селект на «Заявку» и селект на «Замену». */
  function renderMaintenanceResponsibles() {
    const node = document.querySelector('#maintenance-responsibles');
    if (!node) return;
    const points = maintenanceState.points || [];
    if (!points.length) {
      node.innerHTML = '<p class="empty-state">Точек нет — заведите их в разделе «Основное».</p>';
      return;
    }
    const users = maintenanceState.users || [];
    const kinds = maintenanceState.kinds.length
      ? maintenanceState.kinds
      : [{ code: 'request', label: 'Заявка' }, { code: 'replacement', label: 'Замена' }];
    const options = (current) => '<option value="">— не выбран —</option>' + users.map((user) =>
      `<option value="${Number(user.id)}"${Number(user.id) === current ? ' selected' : ''}>${escapeHtml(user.display_name || user.name)}</option>`).join('');
    node.innerHTML = points.map((point) => {
      const assigned = (maintenanceState.responsibles || {})[point.code] || {};
      const selects = kinds.map((kind) => {
        const current = Number((assigned[kind.code] || {}).user_id || 0);
        return `<label>${escapeHtml(kind.label)}<select data-maintenance-responsible="${escapeHtml(point.code)}:${escapeHtml(kind.code)}">${options(current)}</select></label>`;
      }).join('');
      return `<article class="announcement-category maintenance-responsible-row">
        <span class="category-swatch"${pointColorStyle(point.code)}></span>
        <strong>${escapeHtml(point.title_alias || point.code)}</strong>
        <div class="maintenance-responsible-fields">${selects}</div>
      </article>`;
    }).join('');
  }

  function renderMaintenanceCategories() {
    const node = document.querySelector('#maintenance-categories');
    if (!node) return;
    const items = maintenanceState.categories || [];
    node.innerHTML = items.length ? items.map((item) => `
      <article class="announcement-category">
        <span class="category-swatch" style="--announcement-color:${escapeHtml(item.color || '#7b8794')}"></span>
        <strong>${escapeHtml(item.label)}</strong>
        <span class="category-flags">${escapeHtml(item.code)} · ${Number(item.parts_count || 0)} запч.</span>
        <div class="category-actions">
          <button class="text-button" type="button" data-maintenance-category-edit="${escapeHtml(item.code)}">Изменить</button>
          <button class="text-button" type="button" data-maintenance-category-delete="${escapeHtml(item.code)}">Удалить</button>
        </div>
      </article>`).join('') : '<p class="empty-state">Категорий нет</p>';
  }

  async function openMaintenanceEquipmentDialog(item) {
    const dialog = document.querySelector('#maintenance-equipment-dialog');
    const form = document.querySelector('#maintenance-equipment-form');
    if (!dialog || !form) return;
    form.reset();
    form.dataset.id = item ? String(item.id) : '';
    const title = document.querySelector('#maintenance-equipment-title');
    if (title) title.textContent = item ? 'Оборудование' : 'Новое оборудование';
    const points = maintenanceState.points || [];
    form.elements.point_code.innerHTML = points
      .map((point) => `<option value="${escapeHtml(point.code)}">${escapeHtml(point.title_alias || point.code)}</option>`).join('');
    if (item) {
      form.elements.name.value = item.name;
      form.elements.point_code.value = item.point_code;
      form.elements.is_active.checked = Boolean(item.is_active);
    } else {
      form.elements.is_active.checked = true;
    }
    const error = document.querySelector('#maintenance-equipment-error');
    if (error) error.hidden = true;
    dialog.showModal();
    try {
      // Каталог запчастей ведёт База знаний — берём его свежим.
      await maintenanceEnsureParts(true);
    } catch (partsError) {
      showToast(partsError.message);
    }
    renderMaintenancePartsPicker(item ? (item.parts || []).map((part) => Number(part.part_id)) : []);
  }

  /* Чекбоксы расходников: полный каталог запчастей, отмечены используемые. */
  function renderMaintenancePartsPicker(selected) {
    const node = document.querySelector('#maintenance-equipment-parts');
    if (!node) return;
    const chosen = new Set((selected || []).map((value) => Number(value)));
    const parts = maintenanceState.parts || [];
    node.innerHTML = parts.length ? parts.map((part) => `
      <label class="maintenance-part-option">
        <input type="checkbox" value="${Number(part.id)}"${chosen.has(Number(part.id)) ? ' checked' : ''}>
        <i class="category-swatch" style="--announcement-color:${escapeHtml(part.category_color || '#7b8794')}"></i>
        <span>${escapeHtml(part.name)}${part.model ? `<small>${escapeHtml(part.model)}</small>` : ''}</span>
      </label>`).join('') : '<p class="empty-state">Каталог запчастей пуст — заведите их в разделе «Оборудование» БЗ.</p>';
  }

  async function submitMaintenanceEquipment(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const id = form.dataset.id;
    const payload = {
      name: form.elements.name.value.trim(),
      point_code: form.elements.point_code.value,
      is_active: form.elements.is_active.checked,
      part_ids: Array.from(document.querySelectorAll('#maintenance-equipment-parts input:checked'))
        .map((input) => Number(input.value)),
    };
    const submit = form.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      const data = id
        ? await api(`/api/maintenance/equipment/${Number(id)}`, { method: 'PATCH', body: JSON.stringify(payload) })
        : await api('/api/maintenance/equipment', { method: 'POST', body: JSON.stringify(payload) });
      document.querySelector('#maintenance-equipment-dialog')?.close();
      maintenanceState.equipment = data.equipment || [];
      maintenanceState.overview = null;
      renderMaintenanceEquipment();
      showToast(id ? 'Оборудование сохранено' : 'Оборудование добавлено');
    } catch (error) {
      maintenanceFormError('#maintenance-equipment-error', error.message);
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  async function onMaintenanceEquipmentAction(event) {
    const edit = event.target.closest('[data-maintenance-equipment-edit]');
    if (edit) {
      const item = (maintenanceState.equipment || []).find(
        (row) => String(row.id) === edit.dataset.maintenanceEquipmentEdit);
      if (item) openMaintenanceEquipmentDialog(item);
      return;
    }
    const remove = event.target.closest('[data-maintenance-equipment-delete]');
    if (!remove) return;
    if (!window.confirm('Удалить оборудование? Его связи с расходниками будут сняты.')) return;
    try {
      const data = await api(`/api/maintenance/equipment/${Number(remove.dataset.maintenanceEquipmentDelete)}`,
        { method: 'DELETE' });
      maintenanceState.equipment = data.equipment || [];
      maintenanceState.overview = null;
      renderMaintenanceEquipment();
      showToast('Оборудование удалено');
    } catch (error) {
      showToast(error.message);
    }
  }

  /* Ответственного сохраняем сразу при выборе — отдельной кнопки не нужно. */
  async function onMaintenanceResponsibleChange(event) {
    const select = event.target.closest('[data-maintenance-responsible]');
    if (!select) return;
    const [pointCode, kind] = String(select.dataset.maintenanceResponsible).split(':');
    const payload = { point_code: pointCode, kind, user_id: select.value ? Number(select.value) : null };
    select.disabled = true;
    try {
      const data = await api('/api/maintenance/responsibles', { method: 'PUT', body: JSON.stringify(payload) });
      maintenanceState.responsibles = data.responsibles || {};
      showToast(select.value ? 'Ответственный сохранён' : 'Ответственный снят');
    } catch (error) {
      showToast(error.message);
    } finally {
      select.disabled = false;
    }
  }

  function openMaintenanceCategoryDialog(item) {
    const dialog = document.querySelector('#maintenance-category-dialog');
    const form = document.querySelector('#maintenance-category-form');
    if (!dialog || !form) return;
    form.reset();
    form.dataset.code = item ? item.code : '';
    const title = document.querySelector('#maintenance-category-title');
    if (title) title.textContent = item ? 'Категория ТО' : 'Новая категория';
    form.elements.color.value = item ? (item.color || '#7b8794') : '#7b8794';
    if (item) form.elements.label.value = item.label;
    const error = document.querySelector('#maintenance-category-error');
    if (error) error.hidden = true;
    dialog.showModal();
  }

  async function submitMaintenanceCategory(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const code = form.dataset.code;
    const payload = { label: form.elements.label.value.trim(), color: form.elements.color.value };
    const submit = form.querySelector('button[type="submit"]');
    if (submit) submit.disabled = true;
    try {
      if (code) await api(`/api/maintenance/categories/${encodeURIComponent(code)}`, { method: 'PATCH', body: JSON.stringify(payload) });
      else await api('/api/maintenance/categories', { method: 'POST', body: JSON.stringify(payload) });
      document.querySelector('#maintenance-category-dialog')?.close();
      if (typeof kbState !== 'undefined' && kbState) kbState.partCategoriesLoaded = false;   // селект в карточке БЗ перечитает список
      await loadMaintenanceAdmin();
      showToast(code ? 'Категория сохранена' : 'Категория добавлена');
    } catch (error) {
      maintenanceFormError('#maintenance-category-error', error.message);
    } finally {
      if (submit) submit.disabled = false;
    }
  }

  async function onMaintenanceCategoryAction(event) {
    const edit = event.target.closest('[data-maintenance-category-edit]');
    if (edit) {
      const item = (maintenanceState.categories || []).find((row) => row.code === edit.dataset.maintenanceCategoryEdit);
      if (item) openMaintenanceCategoryDialog(item);
      return;
    }
    const remove = event.target.closest('[data-maintenance-category-delete]');
    if (!remove) return;
    const code = remove.dataset.maintenanceCategoryDelete;
    if (!window.confirm('Удалить категорию?')) return;
    try {
      await api(`/api/maintenance/categories/${encodeURIComponent(code)}`, { method: 'DELETE' });
      if (typeof kbState !== 'undefined' && kbState) kbState.partCategoriesLoaded = false;
      await loadMaintenanceAdmin();
      showToast('Категория удалена');
    } catch (error) {
      showToast(error.message);
    }
  }

  /* Перерисовка при обновлении справочника точек (app.js::refreshPointUi). */
  function refreshPoints() {
    maintenanceState.points = [];
    if (document.querySelector('#maintenance-view')?.classList.contains('is-visible')) {
      loadMaintenance();
    } else {
      maintenanceState.overview = null;
      maintenanceState.stock = null;
    }
    if (document.querySelector('#control-view')?.classList.contains('is-visible') && can('admin')) {
      loadMaintenanceAdmin();
    }
  }

  window.NeftMaintenance = {
    open: openMaintenance,
    loadAdmin: loadMaintenanceAdmin,
    refreshPoints,
  };

  if (document.body.dataset.authenticated === 'true') {
    setupMaintenance();
    if (document.querySelector('#maintenance-view')?.classList.contains('is-visible')) {
      openMaintenance();
    }
    if (document.querySelector('#control-view')?.classList.contains('is-visible') && can('admin')) {
      loadMaintenanceAdmin();
    }
  }
})();
