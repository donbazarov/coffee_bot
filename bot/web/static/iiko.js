/* Crew Desk — синхронизация графика с iikoServer (панель управления).
 *
 * Модуль опциональный: интерфейс живёт в панели управления и грузится только
 * при открытии раздела «Синхронизация iiko». Никаких обращений к iiko, пока
 * администратор сам не нажмёт кнопку — все запросы идут через `/api/iiko/*`.
 *
 * Внешних зависимостей нет: используется глобальный `api()` из app.js (там же
 * CSRF-заголовок), `escapeHtml()` и `showToast()`.
 */
(function () {
  'use strict';

  const state = { loaded: false, config: null, mapping: null };

  function byId(id) {
    return document.querySelector('#' + id);
  }

  function note(id, text, isError) {
    const node = byId(id);
    if (!node) return;
    node.textContent = text || '';
    node.classList.toggle('is-error', Boolean(isError));
  }

  function formError(id, text) {
    const node = byId(id);
    if (!node) return;
    node.textContent = text || '';
    node.hidden = !text;
  }

  function isoDate(date) {
    const copy = new Date(date.getTime());
    const month = String(copy.getMonth() + 1).padStart(2, '0');
    const day = String(copy.getDate()).padStart(2, '0');
    return copy.getFullYear() + '-' + month + '-' + day;
  }

  function currentMonth() {
    const now = new Date();
    const first = new Date(now.getFullYear(), now.getMonth(), 1);
    const last = new Date(now.getFullYear(), now.getMonth() + 1, 0);
    return { from: isoDate(first), to: isoDate(last) };
  }

  function typeLabel(type) {
    const parts = [];
    if (type.code) parts.push(type.code);
    if (type.start_time) parts.push(type.start_time);
    if (type.role_name) parts.push(type.role_name);
    if (type.comment) parts.push(type.comment);
    if (!parts.length) parts.push(type.name || type.id);
    return parts.join(' · ');
  }

  async function loadConfig() {
    try {
      const config = await api('/api/iiko/config');
      state.config = config;
      state.loaded = true;
      renderConfig(config);
      return config;
    } catch (error) {
      note('iiko-config-note', error.message, true);
      return null;
    }
  }

  function renderConfig(config) {
    const form = byId('iiko-config-form');
    if (!form) return;
    form.elements.server_url.value = config.server_url || '';
    form.elements.login.value = config.login || '';
    form.elements.password.value = '';
    form.elements.password.placeholder = config.has_password ? '••••••••' : 'Пароль';
    form.elements.auto_sync.checked = Boolean(config.auto_sync);
    renderDepartments(config.departments || [], config.department_id || '');
    renderMatch(config.summary || {}, config.unmatched || []);
    renderLog(config.log || []);
    const badge = byId('iiko-state');
    if (badge) badge.textContent = config.enabled ? 'Включён' : 'Выключен';
    ['iiko-push-preview', 'iiko-push-run', 'iiko-import-preview', 'iiko-import-run',
      'iiko-retry', 'iiko-dicts', 'iiko-test'].forEach(function (id) {
      const button = byId(id);
      if (button) button.disabled = false;
    });
  }

  function renderDepartments(departments, selected) {
    const select = byId('iiko-department');
    if (!select) return;
    if (!departments.length) {
      select.innerHTML = '<option value="">Сначала проверьте подключение</option>';
      return;
    }
    select.innerHTML = ['<option value="">— не выбрано —</option>']
      .concat(departments.map(function (item) {
        const value = escapeHtml(item.id);
        const chosen = String(item.id) === String(selected) ? ' selected' : '';
        return '<option value="' + value + '"' + chosen + '>' +
          escapeHtml(item.name || item.code || item.id) + '</option>';
      }))
      .join('');
  }

  function renderMatch(summary, unmatched) {
    const box = byId('iiko-match');
    if (!box) return;
    const matched = Number(summary.employees_matched || 0);
    const missing = Number(summary.employees_unmatched || 0);
    const total = matched + missing;
    const errors = Number(summary.errors || 0);
    const parts = ['<p class="iiko-match-line"><strong>Связано ' + matched +
      ' из ' + total + '</strong> сотрудников' +
      (errors ? ' · <span class="iiko-bad">ошибок синхронизации: ' + errors + '</span>' : '') +
      '</p>'];
    if (unmatched.length) {
      parts.push('<details class="iiko-unmatched"><summary>Кого не нашли в iiko (' +
        unmatched.length + ')</summary><ul>');
      unmatched.forEach(function (item) {
        parts.push('<li>' + escapeHtml(item.name || ('#' + item.id)) +
          ' · iiko_id ' + escapeHtml(String(item.iiko_id || '')) + '</li>');
      });
      parts.push('</ul><p class="settings-hint">Проверьте поле Card Number карточки сотрудника в iikoOffice: оно должно совпадать с iiko_id в Crew Desk.</p></details>');
    }
    box.innerHTML = parts.join('');
    const retry = byId('iiko-retry');
    if (retry) {
      retry.hidden = errors === 0;
      if (errors) retry.textContent = 'Повторить ошибки (' + errors + ')';
    }
    const counter = byId('iiko-error-count');
    if (counter) counter.textContent = errors ? ('Ошибок: ' + errors) : 'Ошибок нет';
  }

  function renderLog(entries) {
    const box = byId('iiko-log');
    if (!box) return;
    if (!entries.length) {
      box.innerHTML = '<p class="settings-hint">Операций пока не было.</p>';
      return;
    }
    box.innerHTML = entries.map(function (item) {
      const status = item.status === 'ok' ? 'ok' : (item.status === 'partial' ? 'partial' : 'error');
      return '<div class="iiko-log-row is-' + status + '">' +
        '<span class="iiko-log-status">' + escapeHtml(status) + '</span>' +
        '<span class="iiko-log-body"><strong>' + escapeHtml(item.action || item.direction) +
        '</strong><small>' + escapeHtml(item.details || '') + '</small></span>' +
        '<time>' + escapeHtml(String(item.created_at || '')) + '</time></div>';
    }).join('');
  }

  async function loadMapping() {
    try {
      const view = await api('/api/iiko/mapping');
      renderMapping(view);
      return view;
    } catch (error) {
      formError('iiko-mapping-error', error.message);
      return null;
    }
  }

  function typeOption(type, selected) {
    const chosen = String(type.id) === String(selected) ? ' selected' : '';
    return '<option value="' + escapeHtml(type.id) + '"' + chosen + '>' +
      escapeHtml(typeLabel(type)) + '</option>';
  }

  /* Типы смен этой должности и «свободные» (role_id пуст) — наверх, типы других
   * должностей — ниже: одинаковые названия смен иначе неразличимы (их различает
   * только роль в подписи). */
  function mappingOptions(view, selected, roleId) {
    const head = '<option value="">— не отправлять —</option>';
    const fit = [];
    const rest = [];
    view.schedule_types.forEach(function (type) {
      if (!type.role_id || String(type.role_id) === String(roleId)) fit.push(type);
      else rest.push(type);
    });
    let html = head;
    if (fit.length) {
      html += '<optgroup label="Подходят для этой должности">' +
        fit.map(function (type) { return typeOption(type, selected); }).join('') +
        '</optgroup>';
    }
    if (rest.length) {
      html += '<optgroup label="Другие должности">' +
        rest.map(function (type) { return typeOption(type, selected); }).join('') +
        '</optgroup>';
    }
    return html;
  }

  function roleFilterIds(view) {
    const ids = (view && view.mapped_role_ids) || [];
    return ids.filter(function (id) { return Boolean(id); });
  }

  /* Панель «Должности для синхронизации»: чекбоксы справочника iiko.
   * Отмеченные должности сразу попадают в матрицу ниже и сохраняются в
   * `iiko.mapped_role_ids` — отдельной кнопки сохранения нет. */
  function renderRolePanel(view) {
    const grid = byId('iiko-role-grid');
    if (!grid) return;
    const roles = view.roles || [];
    const selected = roleFilterIds(view);
    const team = view.team_role_ids || [];
    grid.hidden = !roles.length;
    grid.innerHTML = roles.map(function (role) {
      const checked = selected.indexOf(role.id) !== -1;
      const isTeam = team.indexOf(role.id) !== -1;
      return '<label class="iiko-role-option' + (isTeam ? ' is-team' : '') + '"' +
        (isTeam ? ' title="Должность используется сотрудниками команды"' : '') + '>' +
        '<input type="checkbox" data-iiko-role="' + escapeHtml(role.id) + '"' +
        (checked ? ' checked' : '') + '><span>' +
        escapeHtml(role.name || role.code || role.id) + '</span></label>';
    }).join('');
    updateRolePanelState();
  }

  /* Счётчик «выбрано N из M» и подпись кнопки «Выбрать все / Сбросить». */
  function updateRolePanelState() {
    const total = document.querySelectorAll('[data-iiko-role]').length;
    const chosen = selectedRoleIds().length;
    const counter = byId('iiko-role-count');
    if (counter) counter.textContent = total ? chosen + ' из ' + total : '—';
    const toggle = byId('iiko-role-toggle');
    if (toggle) {
      toggle.disabled = total === 0;
      toggle.textContent = total && chosen >= total ? 'Сбросить выбор' : 'Выбрать все';
    }
    const empty = byId('iiko-role-empty');
    if (empty) empty.hidden = total > 0;
  }

  function selectedRoleIds() {
    return Array.prototype.filter.call(
      document.querySelectorAll('[data-iiko-role]'),
      function (box) { return box.checked; }
    ).map(function (box) { return box.getAttribute('data-iiko-role'); });
  }

  /* Не сохранённые вручную селекты матрицы переносим в состояние, иначе
   * мгновенная перерисовка после переключения должности их потеряет. */
  function mergeDraftMapping() {
    const view = state.mapping;
    if (!view) return;
    const current = {};
    (view.mapping || []).forEach(function (row) {
      current[row.template_id + '|' + row.day_mode + '|' + row.iiko_role_id] =
        row.iiko_schedule_type_id;
    });
    collectRows().forEach(function (row) {
      const key = row.template_id + '|' + row.day_mode + '|' + row.iiko_role_id;
      if (row.iiko_schedule_type_id) current[key] = row.iiko_schedule_type_id;
      else delete current[key];
    });
    view.mapping = Object.keys(current).map(function (key) {
      const parts = key.split('|');
      return {
        template_id: Number(parts[0]), day_mode: parts[1], iiko_role_id: parts[2],
        iiko_schedule_type_id: current[key]
      };
    });
  }

  let roleSaveTimer = null;

  /* Переключение должности: матрица перерисовывается сразу, выбор уходит на сервер. */
  function applyRoleSelection(ids) {
    const view = state.mapping;
    if (!view) return;
    mergeDraftMapping();
    view.mapped_role_ids = ids.slice();
    updateRolePanelState();
    renderMappingList(view);
    saveRoleSelection();
  }

  /* Сохранение выбора в `POST /api/iiko/config` — дебаунс, побеждает последний. */
  function saveRoleSelection() {
    note('iiko-role-note', 'Сохраняем выбор…');
    if (roleSaveTimer) clearTimeout(roleSaveTimer);
    roleSaveTimer = setTimeout(function () {
      roleSaveTimer = null;
      const ids = roleFilterIds(state.mapping || {});
      api('/api/iiko/config', {
        method: 'POST',
        body: JSON.stringify({ mapped_role_ids: ids })
      }).then(function (config) {
        state.config = config;
        const chosen = roleFilterIds(state.mapping || {}).length;
        note('iiko-role-note', chosen
          ? 'Сохранено: ' + chosen + ' должн. Матрица ниже — только по ним.'
          : 'Ничего не выбрано — матрица пуста, авто-подбор не запустится.', false);
      }).catch(function (error) {
        note('iiko-role-note', error.message, true);
      });
    }, 250);
  }

  function onRoleChange(event) {
    const box = event.target;
    if (!box || !box.hasAttribute || !box.hasAttribute('data-iiko-role')) return;
    applyRoleSelection(selectedRoleIds());
  }

  function selectTeamRoles() {
    const view = state.mapping || {};
    const team = view.team_role_ids || [];
    if (!team.length) {
      note('iiko-role-note', 'У сотрудников не заполнены должности iiko — обновите справочники', true);
      return;
    }
    Array.prototype.forEach.call(document.querySelectorAll('[data-iiko-role]'),
      function (box) {
        box.checked = team.indexOf(box.getAttribute('data-iiko-role')) !== -1;
      });
    applyRoleSelection(selectedRoleIds());
  }

  function toggleAllRoles() {
    const boxes = document.querySelectorAll('[data-iiko-role]');
    if (!boxes.length) return;
    const allChecked = Array.prototype.every.call(boxes, function (box) { return box.checked; });
    Array.prototype.forEach.call(boxes, function (box) { box.checked = !allChecked; });
    applyRoleSelection(selectedRoleIds());
  }

  function renderMapping(view) {
    state.mapping = view;
    renderRolePanel(view);
    renderMappingList(view);
  }

  function renderMappingList(view) {
    const box = byId('iiko-mapping-list');
    if (!box) return;
    if (!view.templates.length) {
      box.innerHTML = '<p class="settings-hint">Сначала заведите шаблоны смен в разделе «График смен».</p>';
      return;
    }
    if (!view.roles.length || !view.schedule_types.length) {
      box.innerHTML = '<p class="settings-hint">Справочники iiko пусты — нажмите «Обновить справочники» в блоке подключения.</p>';
      return;
    }
    const selected = roleFilterIds(view);
    if (!selected.length) {
      box.innerHTML = '<p class="settings-hint">Выберите нужные должности в блоке выше.</p>';
      updateMappingCount();
      return;
    }
    const roles = view.roles.filter(function (role) { return selected.indexOf(role.id) !== -1; });
    if (!roles.length) {
      box.innerHTML = '<p class="settings-hint">Выбранные должности не найдены в справочнике — измените выбор или обновите справочники.</p>';
      return;
    }
    const current = {};
    (view.mapping || []).forEach(function (row) {
      current[row.template_id + '|' + row.day_mode + '|' + row.iiko_role_id] =
        row.iiko_schedule_type_id;
    });
    const modeLabels = { any: 'Любой', pair: '2/2', solo: 'Одиночная' };
    box.innerHTML = view.templates.map(function (template) {
      const rows = [];
      (template.modes || ['any']).forEach(function (mode) {
        roles.forEach(function (role) {
          const key = template.id + '|' + mode + '|' + role.id;
          rows.push('<label class="iiko-mapping-row">' +
            '<span class="iiko-mapping-label"><strong>' +
            escapeHtml(modeLabels[mode] || mode) + '</strong><small>' +
            escapeHtml(role.name || role.code || role.id) + '</small></span>' +
            '<select class="iiko-mapping-select" data-template-id="' + template.id +
            '" data-day-mode="' + escapeHtml(mode) + '" data-role-id="' +
            escapeHtml(role.id) + '">' + mappingOptions(view, current[key] || '', role.id) +
            '</select></label>');
        });
      });
      const flags = [];
      if (template.is_morning) flags.push('утро');
      if (template.is_evening) flags.push('вечер');
      if (template.is_overlap) flags.push('пересмен');
      if (template.is_weekend) flags.push('выходные');
      return '<section class="iiko-mapping-group"><header><strong>' +
        escapeHtml(template.name) + '</strong><small>' + escapeHtml(template.point) +
        ' · ' + escapeHtml(template.start_time) + '–' + escapeHtml(template.end_time) +
        (flags.length ? ' · ' + escapeHtml(flags.join(', ')) : '') +
        '</small></header>' + rows.join('') + '</section>';
    }).join('');
    updateMappingCount();
  }

  function updateMappingCount() {
    const counter = byId('iiko-mapping-count');
    if (!counter) return;
    const filled = Array.prototype.filter.call(
      document.querySelectorAll('.iiko-mapping-select'),
      function (select) { return Boolean(select.value); }
    ).length;
    counter.textContent = 'Пар: ' + filled;
  }

  function collectRows() {
    const rows = [];
    Array.prototype.forEach.call(document.querySelectorAll('.iiko-mapping-select'),
      function (select) {
        rows.push({
          template_id: Number(select.getAttribute('data-template-id')),
          day_mode: select.getAttribute('data-day-mode'),
          iiko_role_id: select.getAttribute('data-role-id'),
          iiko_schedule_type_id: select.value || ''
        });
      });
    return rows;
  }

  async function saveMapping() {
    formError('iiko-mapping-error', '');
    const button = byId('iiko-mapping-save');
    if (button) button.disabled = true;
    try {
      const view = await api('/api/iiko/mapping', {
        method: 'POST',
        body: JSON.stringify({ rows: collectRows() })
      });
      renderMapping(view);
      note('iiko-mapping-note', 'Маппинг сохранён');
      showToast('Маппинг сохранён');
    } catch (error) {
      formError('iiko-mapping-error', error.message);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function autoSuggest() {
    formError('iiko-mapping-error', '');
    if (!roleFilterIds(state.mapping || {}).length) {
      note('iiko-mapping-note', 'Сначала отметьте должности в блоке «Должности для синхронизации»', false);
      return;
    }
    try {
      const data = await api('/api/iiko/mapping/auto-suggest', { method: 'POST' });
      const suggestions = data.suggestions || [];
      suggestions.forEach(function (item) {
        const selector = '.iiko-mapping-select[data-template-id="' + item.template_id +
          '"][data-day-mode="' + item.day_mode + '"][data-role-id="' +
          item.iiko_role_id + '"]';
        const select = document.querySelector(selector);
        if (select && !select.value) select.value = item.iiko_schedule_type_id;
      });
      updateMappingCount();
      note('iiko-mapping-note', 'Подобрано пар: ' + suggestions.length +
        ' — проверьте и сохраните маппинг', false);
    } catch (error) {
      formError('iiko-mapping-error', error.message);
    }
  }

  /* --- подключение ------------------------------------------------------- */

  function configPayload(form) {
    const payload = {
      server_url: form.elements.server_url.value.trim(),
      login: form.elements.login.value.trim(),
      department_id: form.elements.department_id.value || '',
      auto_sync: form.elements.auto_sync.checked
    };
    const password = form.elements.password.value;
    if (password) payload.password = password;
    return payload;
  }

  async function saveConfig(event) {
    event.preventDefault();
    const form = byId('iiko-config-form');
    if (!form) return;
    formError('iiko-config-error', '');
    const button = form.querySelector('button[type="submit"]');
    if (button) button.disabled = true;
    try {
      const config = await api('/api/iiko/config', {
        method: 'POST',
        body: JSON.stringify(configPayload(form))
      });
      state.config = config;
      renderConfig(config);
      note('iiko-config-note', 'Настройки сохранены');
      showToast('Настройки iiko сохранены');
    } catch (error) {
      formError('iiko-config-error', error.message);
    } finally {
      if (button) button.disabled = false;
    }
  }

  async function testConnection() {
    const form = byId('iiko-config-form');
    if (!form) return;
    note('iiko-config-note', 'Проверяем подключение…');
    try {
      const data = await api('/api/iiko/test-connection', {
        method: 'POST',
        body: JSON.stringify({
          server_url: form.elements.server_url.value.trim(),
          login: form.elements.login.value.trim(),
          password: form.elements.password.value
        })
      });
      const departments = data.departments || [];
      if (data.config) state.config = data.config;
      renderDepartments(departments, state.config ? state.config.department_id : '');
      note('iiko-config-note', 'Связь есть. Подразделений: ' + departments.length +
        '. Выберите нужное и сохраните настройки.');
    } catch (error) {
      note('iiko-config-note', error.message, true);
    }
  }

  async function refreshDictionaries() {
    note('iiko-config-note', 'Загружаем справочники и сотрудников…');
    try {
      const data = await api('/api/iiko/sync-dictionaries', { method: 'POST' });
      if (data.config) {
        state.config = data.config;
        renderConfig(data.config);
      }
      await loadMapping();
      note('iiko-config-note', 'Связано сотрудников: ' + data.matched +
        ', не найдено: ' + (data.unmatched || []).length);
      showToast('Справочники обновлены');
    } catch (error) {
      note('iiko-config-note', error.message, true);
    }
  }

  /* --- отправка и импорт ------------------------------------------------- */

  function period(fromId, toId) {
    const from = byId(fromId);
    const to = byId(toId);
    if (!from || !to || !from.value || !to.value) {
      throw new Error('Укажите начало и конец периода');
    }
    return { date_from: from.value, date_to: to.value };
  }

  function totalsText(totals) {
    const labels = [['created', 'создано'], ['updated', 'обновлено'],
      ['unchanged', 'без изменений'], ['deleted', 'удалено'],
      ['protected', 'защищено'], ['skipped', 'пропущено'], ['errors', 'ошибок']];
    const parts = [];
    labels.forEach(function (pair) {
      const value = Number(totals[pair[0]] || 0);
      if (value) parts.push(pair[1] + ': ' + value);
    });
    return parts.length ? parts.join(' · ') : 'изменений нет';
  }

  function resultProblems(result) {
    const problems = [];
    (result.results || []).forEach(function (day) {
      (day.messages || []).forEach(function (message) {
        problems.push(day.date + ' · ' + day.point + ' · ' +
          (message.employee || 'удаление') + ': ' + (message.error || ''));
      });
      Object.keys(day.skip_reasons || {}).forEach(function (reason) {
        problems.push(day.date + ' · ' + day.point + ' — ' + day.skip_reasons[reason]);
      });
    });
    return problems;
  }

  function renderPushResult(result) {
    const box = byId('iiko-sync-result');
    const totals = result.totals || {};
    note('iiko-sync-note', (result.dry_run ? 'Предпросмотр' : 'Синхронизация выполнена') +
      ' · дней: ' + (result.days || 0) + ' · ' + totalsText(totals), false);
    if (!box) return;
    const unique = Array.from(new Set(resultProblems(result))).slice(0, 40);
    box.innerHTML = unique.length
      ? '<details class="iiko-problems" open><summary>Что требует внимания (' +
        unique.length + ')</summary><ul><li>' + unique.map(escapeHtml).join('</li><li>') +
        '</li></ul></details>'
      : '';
  }

  function renderImportResult(result) {
    const stats = result.stats || {};
    const box = byId('iiko-sync-result');
    note('iiko-sync-note', (result.dry_run ? 'Предпросмотр импорта' : 'Импорт выполнен') +
      ' · найдено: ' + (stats.found || 0) + ' · создано: ' + (stats.created || 0) +
      ' · пропущено (уже есть): ' + (stats.skipped_existing || 0) +
      ' · без сотрудника: ' + (stats.skipped_unknown_employee || 0) +
      ' · без точки: ' + (stats.skipped_unknown_point || 0), false);
    if (!box) return;
    const rows = (result.preview || []).map(function (item) {
      return '<li>' + escapeHtml(item.date) + ' · ' + escapeHtml(item.employee) +
        ' · ' + escapeHtml(item.point) + ' · ' + escapeHtml(item.start_time) + '–' +
        escapeHtml(item.end_time) + (item.mapped ? '' : ' · разовая') + '</li>';
    });
    box.innerHTML = rows.length
      ? '<details class="iiko-problems"><summary>Первые смены периода (' + rows.length +
        ')</summary><ul>' + rows.join('') + '</ul></details>'
      : '';
  }

  async function pushPeriod(dryRun) {
    note('iiko-sync-note', dryRun ? 'Считаем операции…' : 'Отправляем смены в iiko…');
    try {
      const body = period('iiko-push-from', 'iiko-push-to');
      body.dry_run = Boolean(dryRun);
      const result = await api('/api/iiko/sync-period', {
        method: 'POST',
        body: JSON.stringify(body)
      });
      renderPushResult(result);
      await loadConfig();
    } catch (error) {
      note('iiko-sync-note', error.message, true);
    }
  }

  async function importHistory(dryRun) {
    note('iiko-sync-note', dryRun ? 'Читаем историю iiko…' : 'Импортируем историю iiko…');
    try {
      const body = period('iiko-import-from', 'iiko-import-to');
      body.dry_run = Boolean(dryRun);
      const keep = byId('iiko-import-keep');
      body.overwrite = keep ? !keep.checked : false;
      const result = await api('/api/iiko/import-history', {
        method: 'POST',
        body: JSON.stringify(body)
      });
      renderImportResult(result);
      await loadConfig();
    } catch (error) {
      note('iiko-sync-note', error.message, true);
    }
  }

  async function retryErrors() {
    note('iiko-sync-note', 'Повторяем проблемные смены…');
    try {
      const result = await api('/api/iiko/retry-errors', {
        method: 'POST',
        body: JSON.stringify({})
      });
      if (result.totals) renderPushResult(result);
      else note('iiko-sync-note', result.message || 'Нет смен для повтора', false);
      await loadConfig();
    } catch (error) {
      note('iiko-sync-note', error.message, true);
    }
  }

  /* --- запуск ------------------------------------------------------------ */

  function bindOnce(id, event, handler) {
    const node = byId(id);
    if (!node || node.dataset.iikoBound) return;
    node.dataset.iikoBound = '1';
    node.addEventListener(event, handler);
  }

  function bind() {
    const form = byId('iiko-config-form');
    if (form && !form.dataset.iikoBound) {
      form.dataset.iikoBound = '1';
      form.addEventListener('submit', saveConfig);
      const month = currentMonth();
      const pushFrom = byId('iiko-push-from');
      const pushTo = byId('iiko-push-to');
      const importFrom = byId('iiko-import-from');
      const importTo = byId('iiko-import-to');
      // Стартовый период — текущий месяц: типовой сценарий «проверить и отправить».
      if (pushFrom && !pushFrom.value) pushFrom.value = month.from;
      if (pushTo && !pushTo.value) pushTo.value = month.to;
      if (importFrom && !importFrom.value) importFrom.value = month.from;
      if (importTo && !importTo.value) importTo.value = month.to;
    }
    bindOnce('iiko-test', 'click', testConnection);
    bindOnce('iiko-dicts', 'click', refreshDictionaries);
    bindOnce('iiko-mapping-save', 'click', saveMapping);
    bindOnce('iiko-mapping-auto', 'click', autoSuggest);
    bindOnce('iiko-role-team', 'click', selectTeamRoles);
    bindOnce('iiko-role-toggle', 'click', toggleAllRoles);
    bindOnce('iiko-role-grid', 'change', onRoleChange);
    bindOnce('iiko-push-preview', 'click', function () { pushPeriod(true); });
    bindOnce('iiko-push-run', 'click', function () { pushPeriod(false); });
    bindOnce('iiko-import-preview', 'click', function () { importHistory(true); });
    bindOnce('iiko-import-run', 'click', function () { importHistory(false); });
    bindOnce('iiko-retry', 'click', retryErrors);
    bindOnce('iiko-log-refresh', 'click', loadConfig);
    bindOnce('iiko-mapping-list', 'change', updateMappingCount);
  }

  /* Точка входа: app.js зовёт её при открытии раздела в панели управления. */
  function open() {
    if (!byId('iiko-config-form')) return;
    bind();
    loadConfig();
    loadMapping();
  }

  window.NeftIiko = { open: open };
})();

