/* Crew Desk — навигация Базы знаний: автогруппировка системных разделов,
   архив неактивных карточек, теги раздела и сворачивание/разворачивание всего дерева.
   Экспортирует `window.NeftKbNav`, подключается в index.html до app.js. */
(() => {
  'use strict';

  const KB_GROUPED_KEY = 'neft-kb-grouped';
  const ARCHIVE_KEY = '__archive__';
  const GROUPABLE_SECTIONS = new Set(['drinks', 'beans', 'equipment']);
  const DEFAULT_DRINK_CATEGORIES = ['черный кофе', 'кофе с молоком', 'чай', 'не кофе', 'авторский'];
  const DRINK_CATEGORY_LABELS = { 'черный кофе': 'Чёрный кофе' };
  const ROAST_ORDER = ['espresso', 'filter', 'omni'];
  const DEFAULT_ROAST_LABELS = { espresso: 'Эспрессо', filter: 'Фильтр', omni: 'Омни' };

  function capitalize(text) {
    const clean = String(text || '').trim();
    if (!clean) return '';
    return clean.charAt(0).toUpperCase() + clean.slice(1);
  }

  function drinkCategoryLabel(raw) {
    const clean = String(raw || '').trim();
    if (!clean) return 'Без категории';
    const lower = clean.toLowerCase();
    return DRINK_CATEGORY_LABELS[lower] || capitalize(clean);
  }

  function parseRoastCodes(value, roastLabels) {
    const labels = roastLabels || DEFAULT_ROAST_LABELS;
    const raw = Array.isArray(value) ? value : String(value || '').split(',');
    return raw.map((item) => String(item).trim()).filter((code) => Boolean(labels[code]));
  }

  function formatRoastLabel(value, roastLabels) {
    const labels = roastLabels || DEFAULT_ROAST_LABELS;
    return parseRoastCodes(value, labels).map((code) => labels[code]).join(' · ');
  }

  function loadGrouped() {
    try {
      const stored = localStorage.getItem(KB_GROUPED_KEY);
      return stored === null ? true : stored !== '0';
    } catch (error) {
      return true;
    }
  }

  function saveGrouped(grouped) {
    try {
      localStorage.setItem(KB_GROUPED_KEY, grouped ? '1' : '0');
    } catch (error) { /* приватный режим */ }
  }

  /* Совместимо с прежним форматом `neft-kb-expanded` ({ nodes, categories }):
     добавляем `closedSubgroups` (активные подгруппы по умолчанию раскрыты,
     запоминаем закрытые) и `openArchives` (архив по умолчанию свёрнут). */
  function loadNavState(storageKey, categories) {
    let stored = null;
    try { stored = JSON.parse(localStorage.getItem(storageKey) || 'null'); } catch (error) { stored = null; }
    if (stored && typeof stored === 'object') {
      return {
        expanded: new Set(Array.isArray(stored.nodes) ? stored.nodes.map(Number) : []),
        openCategories: new Set(Array.isArray(stored.categories) ? stored.categories.map(String) : []),
        closedSubgroups: new Set(Array.isArray(stored.closedSubgroups) ? stored.closedSubgroups.map(String) : []),
        openArchives: new Set(Array.isArray(stored.openArchives) ? stored.openArchives.map(String) : []),
      };
    }
    return {
      expanded: new Set(),
      openCategories: new Set(Array.isArray(categories) ? categories.map(String) : []),
      closedSubgroups: new Set(),
      openArchives: new Set(),
    };
  }

  function saveNavState(storageKey, state) {
    try {
      localStorage.setItem(storageKey, JSON.stringify({
        nodes: [...state.expanded],
        categories: [...state.openCategories],
        closedSubgroups: [...state.closedSubgroups],
        openArchives: [...state.openArchives],
      }));
    } catch (error) { /* приватный режим */ }
  }

  function sectionSupportsGrouping(sectionKey) {
    return GROUPABLE_SECTIONS.has(String(sectionKey || ''));
  }

  function isArchived(item) {
    const ref = item && item.reference;
    if (!ref) return false;
    if (ref.type !== 'beans' && ref.type !== 'drinks') return false;
    return ref.is_active != null && Number(ref.is_active) === 0;
  }

  function subgroupId(sectionKey, blockKey) {
    return `${sectionKey}:${blockKey}`;
  }

  function isSubgroupOpen(state, sectionKey, block, forceOpen) {
    if (!block || !block.key) return true;
    if (forceOpen) return true;
    const id = subgroupId(sectionKey, block.key);
    return block.isArchive ? state.openArchives.has(id) : !state.closedSubgroups.has(id);
  }

  function toggleSubgroupState(state, sectionKey, blockKey, isArchive) {
    const id = subgroupId(sectionKey, blockKey);
    if (isArchive) {
      const open = !state.openArchives.has(id);
      if (open) state.openArchives.add(id); else state.openArchives.delete(id);
      return open;
    }
    const open = state.closedSubgroups.has(id);
    if (open) state.closedSubgroups.delete(id); else state.closedSubgroups.add(id);
    return open;
  }

  /* Собирает корни раздела и привязывает потомков к корню, чтобы вложенные
     подстраницы не отрывались от родителя при группировке или переносе в архив. */
  function splitSubtrees(items) {
    const ids = new Set(items.map((item) => item.id));
    const childrenByParent = new Map();
    for (const item of items) {
      if (item.parent_id != null && item.parent_id !== item.id && ids.has(item.parent_id)) {
        if (!childrenByParent.has(item.parent_id)) childrenByParent.set(item.parent_id, []);
        childrenByParent.get(item.parent_id).push(item);
      }
    }
    const roots = items.filter((item) => item.parent_id == null || item.parent_id === item.id || !ids.has(item.parent_id));
    const visited = new Set();
    const collect = (root) => {
      const bundle = [];
      const stack = [root];
      while (stack.length) {
        const current = stack.shift();
        if (visited.has(current.id)) continue;
        visited.add(current.id);
        bundle.push(current);
        const children = childrenByParent.get(current.id);
        if (children) stack.push(...children);
      }
      return bundle;
    };
    const subtrees = roots.map((root) => ({ root, items: collect(root) }));
    // Защита от циклов в parent_id: осиротевшие элементы не теряются.
    for (const item of items) {
      if (!visited.has(item.id)) subtrees.push({ root: item, items: collect(item) });
    }
    return subtrees;
  }

  function classifyRoot(sectionKey, root, options) {
    const ref = root.reference || null;
    if (sectionKey === 'drinks') {
      const raw = ref && ref.category ? String(ref.category).trim() : '';
      const key = raw ? raw.toLowerCase() : '__none__';
      const orderList = (Array.isArray(options.drinkCategories) && options.drinkCategories.length
        ? options.drinkCategories : DEFAULT_DRINK_CATEGORIES).map((c) => String(c).trim().toLowerCase());
      const index = raw ? orderList.indexOf(key) : -1;
      return {
        key,
        label: raw ? drinkCategoryLabel(raw) : 'Без категории',
        order: !raw ? 9000 : (index !== -1 ? index : 1000),
      };
    }
    if (sectionKey === 'beans') {
      const labels = options.roastLabels || DEFAULT_ROAST_LABELS;
      const codes = parseRoastCodes(ref && ref.roast_type, labels);
      if (!codes.length) return { key: '__none__', label: 'Без обжарки', order: 9000 };
      const sorted = [...new Set(codes)].sort((a, b) => {
        const ia = ROAST_ORDER.indexOf(a);
        const ib = ROAST_ORDER.indexOf(b);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      });
      const key = sorted.join(',');
      const label = sorted.map((code) => labels[code] || code).join(' · ');
      const singleIndex = sorted.length === 1 ? ROAST_ORDER.indexOf(sorted[0]) : -1;
      return {
        key,
        label,
        order: singleIndex !== -1 ? singleIndex : 100 + sorted.length * 10,
      };
    }
    if (sectionKey === 'equipment') {
      const code = ref && ref.category ? String(ref.category).trim() : '';
      const label = (ref && ref.category_label ? String(ref.category_label).trim() : '') || code || 'Без категории';
      const pos = ref && ref.category_position != null && Number.isFinite(Number(ref.category_position))
        ? Number(ref.category_position) : 1000;
      return {
        key: code || '__none__',
        label,
        order: !code ? 9000 : pos,
      };
    }
    return null;
  }

  /* Строит список блоков для одного раздела:
     - `beans`/`drinks`: отделяет неактивные (`is_active === 0`) в блок «Архив» в обоих режимах;
     - если `grouped === true` и раздел системный — бьёт активные на подгруппы;
     - иначе активные идут одним плоским блоком (`key: null`, без подзаголовка). */
  function buildSectionBlocks(sectionKey, items, options) {
    const opts = options || {};
    const grouped = Boolean(opts.grouped) && sectionSupportsGrouping(sectionKey);
    const supportsArchive = sectionKey === 'beans' || sectionKey === 'drinks';

    if (!supportsArchive && !grouped) {
      return [{ key: null, label: null, isArchive: false, hideRef: false, hideCategoryOnly: false, items }];
    }

    const subtrees = splitSubtrees(items);
    const activeTrees = [];
    const archivedItems = [];
    for (const entry of subtrees) {
      if (supportsArchive && isArchived(entry.root)) {
        archivedItems.push(...entry.items);
      } else {
        activeTrees.push(entry);
      }
    }

    const blocks = [];
    if (activeTrees.length) {
      if (grouped) {
        const buckets = new Map();
        for (const entry of activeTrees) {
          const meta = classifyRoot(sectionKey, entry.root, opts);
          if (!buckets.has(meta.key)) {
            buckets.set(meta.key, {
              key: meta.key,
              label: meta.label,
              order: meta.order,
              isArchive: false,
              hideRef: sectionKey === 'drinks' || sectionKey === 'beans',
              hideCategoryOnly: sectionKey === 'equipment',
              items: [],
            });
          }
          buckets.get(meta.key).items.push(...entry.items);
        }
        const sortedBuckets = [...buckets.values()].sort((a, b) =>
          (a.order - b.order) || String(a.label).localeCompare(String(b.label), 'ru'),
        );
        blocks.push(...sortedBuckets);
      } else {
        const activeItems = [];
        for (const entry of activeTrees) activeItems.push(...entry.items);
        blocks.push({
          key: null,
          label: null,
          isArchive: false,
          hideRef: false,
          hideCategoryOnly: false,
          items: activeItems,
        });
      }
    }

    if (archivedItems.length) {
      blocks.push({
        key: ARCHIVE_KEY,
        label: 'Архив',
        isArchive: true,
        hideRef: false,
        hideCategoryOnly: false,
        items: archivedItems,
      });
    }

    return blocks;
  }

  function hasHierarchy(items) {
    const ids = new Set(items.map((item) => item.id));
    return items.some((item) => item.parent_id != null && item.parent_id !== item.id && ids.has(item.parent_id));
  }

  /* Упорядочивает страницы внутри одного блока (как в дереве: корни и потомки А–Я). */
  function orderBlockIds(items) {
    const ids = new Set(items.map((item) => item.id));
    const byParent = (parentId) => items
      .filter((item) => item.parent_id === parentId)
      .sort((a, b) => String(a.title).localeCompare(String(b.title), 'ru'));
    const roots = items
      .filter((item) => item.parent_id == null || item.parent_id === item.id || !ids.has(item.parent_id))
      .sort((a, b) => String(a.title).localeCompare(String(b.title), 'ru'));
    const order = [];
    const seen = new Set();
    const walk = (item) => {
      if (seen.has(item.id)) return;
      seen.add(item.id);
      order.push(item.id);
      for (const child of byParent(item.id)) walk(child);
    };
    for (const root of roots) walk(root);
    for (const item of items) {
      if (!seen.has(item.id)) walk(item);
    }
    return order;
  }

  function orderedIds(sectionsModel) {
    const order = [];
    for (const section of sectionsModel) {
      for (const block of section.blocks) {
        order.push(...orderBlockIds(block.items));
      }
    }
    return order;
  }

  /* Теги текущего раздела (или всей БЗ): уникальные без учёта регистра,
     сортировка по частоте (убыв.), затем по алфавиту. */
  function collectSectionTags(items) {
    const map = new Map();
    for (const item of items) {
      const tags = Array.isArray(item.tags) ? item.tags : [];
      const seenInItem = new Set();
      for (const raw of tags) {
        const label = String(raw || '').trim();
        if (!label) continue;
        const key = label.toLowerCase();
        if (seenInItem.has(key)) continue;
        seenInItem.add(key);
        const existing = map.get(key);
        if (existing) existing.count += 1;
        else map.set(key, { key, label, count: 1 });
      }
    }
    return [...map.values()].sort((a, b) => (b.count - a.count) || a.label.localeCompare(b.label, 'ru'));
  }

  function matchesTag(item, activeTag) {
    const needle = String(activeTag || '').trim().toLowerCase();
    if (!needle) return true;
    return Array.isArray(item.tags) && item.tags.some((tag) => String(tag).trim().toLowerCase() === needle);
  }

  function matchesQuery(item, query, roastLabels) {
    const term = String(query || '').trim().toLowerCase();
    if (!term) return true;
    if (String(item.title || '').toLowerCase().includes(term)) return true;
    if (Array.isArray(item.tags) && item.tags.some((tag) => String(tag).toLowerCase().includes(term))) return true;
    const ref = item.reference;
    if (!ref) return false;
    for (const field of ['name', 'category', 'category_label', 'model']) {
      if (ref[field] && String(ref[field]).toLowerCase().includes(term)) return true;
    }
    if (ref.type === 'beans' && ref.roast_type) {
      if (formatRoastLabel(ref.roast_type, roastLabels).toLowerCase().includes(term)) return true;
    }
    return false;
  }

  function renderTagChips(container, tags, activeTag, escapeHtml) {
    if (!container) return;
    if (!tags.length) {
      container.hidden = true;
      container.innerHTML = '';
      return;
    }
    const activeKey = String(activeTag || '').trim().toLowerCase();
    container.hidden = false;
    container.innerHTML = tags.map((tag) => {
      const selected = activeKey === tag.key;
      const clearIcon = selected
        ? '<svg class="icon kb-tag-chip-x" aria-hidden="true"><use href="#i-close"></use></svg>'
        : '';
      return `<button class="chip kb-tag-filter${selected ? ' is-selected' : ''}" type="button" data-kb-tag-filter="${escapeHtml(tag.label)}" aria-pressed="${selected ? 'true' : 'false'}"><span class="kb-tag-hash" aria-hidden="true">#</span>${escapeHtml(tag.label)}<b>${tag.count}</b>${clearIcon}</button>`;
    }).join('');
  }

  /* Находит путь к странице и раскрывает её раздел, предков и подгруппу (включая Архив). */
  function expandPathToItem(state, allItems, itemId, options) {
    const byId = new Map(allItems.map((item) => [item.id, item]));
    let node = byId.get(Number(itemId));
    if (!node) return;
    const sectionKey = node.category;
    const guard = new Set();
    let root = node;
    while (node && node.parent_id != null && node.parent_id !== node.id && byId.has(node.parent_id) && !guard.has(node.id)) {
      guard.add(node.id);
      state.expanded.add(node.parent_id);
      state.openCategories.add(node.category);
      node = byId.get(node.parent_id);
      if (node) root = node;
    }
    state.openCategories.add(sectionKey);

    const sectionItems = allItems.filter((item) => item.category === sectionKey);
    const blocks = buildSectionBlocks(sectionKey, sectionItems, options);
    for (const block of blocks) {
      if (!block.key) continue;
      if (block.items.some((entry) => entry.id === Number(itemId) || entry.id === root.id)) {
        const id = subgroupId(sectionKey, block.key);
        if (block.isArchive) state.openArchives.add(id);
        else state.closedSubgroups.delete(id);
        break;
      }
    }
  }

  /* Определяет действие кнопки «Свернуть всё / Развернуть всё»:
     - в режиме «Все» ориентируется на раскрытые разделы;
     - при фильтре одного раздела — на подгруппы и вложенные узлы внутри него
       (чтобы не схлопывать единственный раздел в одну строку, когда есть подгруппы). */
  function getCollapseAction(state, sectionsModel, singleSection) {
    if (!sectionsModel.length) return 'collapse';
    if (singleSection && sectionsModel.length === 1) {
      const section = sectionsModel[0];
      const namedBlocks = section.blocks.filter((b) => Boolean(b.key));
      const nested = hasHierarchy(section.items);
      if (!state.openCategories.has(section.key)) return 'expand';
      if (namedBlocks.length || nested) {
        const anySubgroupOpen = namedBlocks.some((b) => isSubgroupOpen(state, section.key, b, false));
        const anyNodeOpen = nested && section.items.some((item) => state.expanded.has(item.id));
        return (anySubgroupOpen || anyNodeOpen) ? 'collapse' : 'expand';
      }
      return 'collapse';
    }
    const anySectionOpen = sectionsModel.some((section) => state.openCategories.has(section.key));
    return anySectionOpen ? 'collapse' : 'expand';
  }

  function applyCollapseAll(state, sectionsModel, singleSection) {
    const action = getCollapseAction(state, sectionsModel, singleSection);
    if (singleSection && sectionsModel.length === 1) {
      const section = sectionsModel[0];
      const namedBlocks = section.blocks.filter((b) => Boolean(b.key));
      const nested = hasHierarchy(section.items);
      if (action === 'collapse') {
        if (namedBlocks.length || nested) {
          state.openCategories.add(section.key);
          for (const block of namedBlocks) {
            const id = subgroupId(section.key, block.key);
            if (block.isArchive) state.openArchives.delete(id);
            else state.closedSubgroups.add(id);
          }
          for (const item of section.items) state.expanded.delete(item.id);
        } else {
          state.openCategories.delete(section.key);
        }
      } else {
        state.openCategories.add(section.key);
        for (const block of namedBlocks) {
          const id = subgroupId(section.key, block.key);
          if (!block.isArchive) state.closedSubgroups.delete(id);
        }
        // Если в разделе есть только архив — разворачиваем и его, иначе «Развернуть всё» ничего не откроет.
        if (namedBlocks.length && namedBlocks.every((b) => b.isArchive)) {
          for (const block of namedBlocks) state.openArchives.add(subgroupId(section.key, block.key));
        }
        if (nested) {
          const parentIds = new Set(section.items.map((item) => item.parent_id).filter((id) => id != null));
          for (const item of section.items) {
            if (parentIds.has(item.id)) state.expanded.add(item.id);
          }
        }
      }
      return action;
    }

    if (action === 'collapse') {
      for (const section of sectionsModel) {
        state.openCategories.delete(section.key);
        for (const block of section.blocks) {
          if (block.key && block.isArchive) state.openArchives.delete(subgroupId(section.key, block.key));
        }
        for (const item of section.items) state.expanded.delete(item.id);
      }
    } else {
      for (const section of sectionsModel) {
        state.openCategories.add(section.key);
        for (const block of section.blocks) {
          if (block.key && !block.isArchive) state.closedSubgroups.delete(subgroupId(section.key, block.key));
        }
      }
    }
    return action;
  }

  const api = {
    ARCHIVE_KEY,
    DEFAULT_DRINK_CATEGORIES,
    loadGrouped,
    saveGrouped,
    loadNavState,
    saveNavState,
    sectionSupportsGrouping,
    isArchived,
    subgroupId,
    isSubgroupOpen,
    toggleSubgroupState,
    buildSectionBlocks,
    hasHierarchy,
    orderedIds,
    collectSectionTags,
    matchesTag,
    matchesQuery,
    renderTagChips,
    expandPathToItem,
    getCollapseAction,
    applyCollapseAll,
  };

  if (typeof window !== 'undefined') window.NeftKbNav = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
