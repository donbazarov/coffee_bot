/* Crew Desk — общий rich-редактор (Editor.js + Markdown-тулбар),
 * рендер блоков и единая система `@`-упоминаний (БЗ, анонсы, сотрудники).
 *
 * Используется в Базе знаний, Анонсах, Задачах и Чате.
 * Без сборки: экспортирует `window.NeftRichEditor`.
 */
(function () {
  'use strict';

  const KB_PAGE_LINK_RE = /@\[([^\]\n]{1,200})\]\(kb:(\d{1,12})\)/g;
  const ANN_LINK_RE = /@\[([^\]\n]{1,200})\]\(ann:(\d{1,12})\)/g;
  const ANY_LINK_TOKEN_RE = /@\[([^\]\n]{1,200})\]\((kb|ann):(\d{1,12})\)|(https?:\/\/[^\s<]+)|(^|[\s(\u00A0«„]|&quot;|&#39;)(@[\p{L}\p{N}_.-]{1,64})/gu;
  const MENTION_TRIGGER_RE = /(?:^|\s)@([^@\n\]()]{0,40})$/u;
  const KB_INLINE_HEX = /^#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i;
  const KB_BLOCK_PREFIX = /^(\s*)(?:#{1,3}\s+|[*-]\s+|\d+\.\s+|>\s?)/;

  const LINK_CACHE_TTL_MS = 30 * 1000;
  const USER_CACHE_STORAGE = 'neft-mention-users:v1';

  const defaultEscapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (character) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[character]);

  let deps = {
    api: null,
    escapeHtml: defaultEscapeHtml,
    avatarMarkup: null,
    showToast: () => {},
    getCsrfToken: () => '',
    localKbTargets: () => [],
    localAnnouncementTargets: () => [],
    openKbPage: () => {},
    openAnnouncementCard: () => {},
  };

  function configure(next) {
    deps = { ...deps, ...(next || {}) };
  }

  function esc(value) {
    return (deps.escapeHtml || defaultEscapeHtml)(value);
  }

  function kbPageHref(id) {
    return `/?view=kb&page=${Number(id)}`;
  }

  function announcementHref(id) {
    return `/?view=announcements&announcement=${Number(id)}`;
  }

  /* Подпись ссылки по умолчанию: чистим символы, ломающие разбор и HTML. */
  function cleanLinkTitle(value, fallback = 'Страница') {
    const title = String(value == null ? '' : value)
      .replace(/[\[\]()<>&\r\n]+/g, ' ')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 120);
    return title || fallback;
  }

  /* Заменяет маркеры `@[...](kb:12)`, `@[...](ann:7)`, `@упоминания` и
     (при autoUrls) обычные URL внутри уже экранированного HTML. Идёт по
     текстовым сегментам вне тегов и вне `<a>…</a>`, чтобы не ломать атрибуты
     и не вкладывать ссылки. */
  function linkify(html, options = {}) {
    const value = String(html == null ? '' : html);
    if (!value) return '';
    const autoUrls = Boolean(options.autoUrls);
    const hasLinkOrMention = value.includes('@') || (autoUrls && /https?:\/\//i.test(value));
    if (!hasLinkOrMention) return value;

    const parts = value.split(/(<[^>]+>)/g);
    let linkDepth = 0;
    for (let i = 0; i < parts.length; i += 1) {
      const part = parts[i];
      if (!part) continue;
      if (i % 2 === 1) {
        if (/^<a\b/i.test(part)) linkDepth += 1;
        else if (/^<\/a\b/i.test(part)) linkDepth = Math.max(0, linkDepth - 1);
        continue;
      }
      if (linkDepth > 0) continue;
      parts[i] = part.replace(ANY_LINK_TOKEN_RE, (match, title, kind, id, url, prefix, mention) => {
        if (kind && id) {
          const num = Number(id);
          if (kind === 'ann') {
            return `<a class="neft-page-link neft-ann-link" href="${announcementHref(num)}" data-ann-link="${num}"><svg class="icon" aria-hidden="true"><use href="#i-bell"></use></svg>${title}</a>`;
          }
          return `<a class="neft-page-link" href="${kbPageHref(num)}" data-kb-page="${num}"><svg class="icon" aria-hidden="true"><use href="#i-book"></use></svg>${title}</a>`;
        }
        if (url) {
          return autoUrls
            ? `<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`
            : url;
        }
        if (mention) {
          const clean = mention.replace(/[.-]+$/, '');
          const trail = mention.slice(clean.length);
          if (clean.length <= 1) return match;
          return `${prefix || ''}<span class="chat-mention">${clean}</span>${trail}`;
        }
        return match;
      });
    }
    return parts.join('');
  }

  function inlineFormat(text) {
    const html = String(text == null ? '' : text)
      .replace(/\[color:(#[0-9a-fA-F]{3,8})\]([\s\S]*?)\[\/color\]/g, (match, hex, inner) => (KB_INLINE_HEX.test(hex) ? `<span style="color:${hex}">${inner}</span>` : inner))
      .replace(/\[bg:(#[0-9a-fA-F]{3,8})\]([\s\S]*?)\[\/bg\]/g, (match, hex, inner) => (KB_INLINE_HEX.test(hex) ? `<span style="background:${hex}">${inner}</span>` : inner))
      .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    return linkify(html, { autoUrls: true });
  }

  function contentToHtml(text) {
    const lines = esc(text).replace(/\r\n?/g, '\n').split('\n');
    const parts = [];
    let list = null;
    const closeList = () => {
      if (list) {
        parts.push(`</${list}>`);
        list = null;
      }
    };
    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        closeList();
        continue;
      }
      let align = '';
      let body = line;
      const openAlign = body.match(/^\[(center|right|left)\]/i);
      const closeAlign = body.match(/\[\/(center|right|left)\]$/i);
      if (openAlign && closeAlign && openAlign[1].toLowerCase() === closeAlign[1].toLowerCase()) {
        align = ` style="text-align:${openAlign[1].toLowerCase()}"`;
        body = body.slice(openAlign[0].length, body.length - closeAlign[0].length).trim();
      }
      const heading = body.match(/^(#{1,3})\s+(.*)$/);
      const bullet = body.match(/^[*-]\s+(.*)$/);
      const numbered = body.match(/^\d+\.\s+(.*)$/);
      const quote = body.match(/^&gt;\s?(.*)$/);
      if (heading) {
        closeList();
        const tag = ['h2', 'h3', 'h4'][heading[1].length - 1] || 'h4';
        parts.push(`<${tag}${align}>${inlineFormat(heading[2])}</${tag}>`);
      } else if (bullet) {
        if (list !== 'ul') {
          closeList();
          parts.push('<ul>');
          list = 'ul';
        }
        parts.push(`<li>${inlineFormat(bullet[1])}</li>`);
      } else if (numbered) {
        if (list !== 'ol') {
          closeList();
          parts.push('<ol>');
          list = 'ol';
        }
        parts.push(`<li>${inlineFormat(numbered[1])}</li>`);
      } else if (quote) {
        closeList();
        parts.push(`<blockquote>${inlineFormat(quote[1])}</blockquote>`);
      } else {
        closeList();
        parts.push(`<p${align}>${inlineFormat(body)}</p>`);
      }
    }
    closeList();
    return parts.join('');
  }

  /* Безопасный инлайн-рендер содержимого блока: сначала экранируем ВСЁ, затем
     возвращаем только простые теги, которые ставит Editor.js и его тулбар. */
  function sanitizeInline(value) {
    const escaped = esc(String(value == null ? '' : value));
    const html = escaped
      .replace(/&lt;(\/?)(b|strong|i|em|u|s|code|mark|br|sub|sup)(\s*\/?)&gt;/gi, '<$1$2$3>')
      .replace(/&lt;a\b(?:(?!&gt;).)*?href=&quot;(https?:\/\/(?:(?!&quot;|\s).)+)&quot;(?:(?!&gt;).)*?&gt;/gi, '<a href="$1" target="_blank" rel="noopener noreferrer">')
      .replace(/&lt;\/a&gt;/gi, '</a>');
    return linkify(html, { autoUrls: true });
  }

  function safeMediaUrl(value) {
    const url = String(value == null ? '' : value).trim();
    if (/^\/api\/kb\/photos\/[0-9a-f]{32}\.webp$/.test(url)) return url;
    if (/^data:image\/(png|jpe?g|webp|gif);base64,[a-z0-9+/=]+$/i.test(url)) return url;
    return '';
  }

  function renderListBlock(style, items) {
    const rows = Array.isArray(items) ? items : [];
    if (!rows.length) return '';
    if (style === 'checklist') {
      const lis = rows.map((item) => {
        if (typeof item === 'string') {
          return `<li class="kb-check"><span class="kb-check-box" aria-hidden="true"></span>${sanitizeInline(item)}</li>`;
        }
        const checked = (item && (item.checked || item.meta?.checked)) ? ' is-checked' : '';
        const text = sanitizeInline((item && (item.content ?? item.text)) || '');
        const nested = item && Array.isArray(item.items) && item.items.length
          ? renderListBlock(style, item.items)
          : '';
        return `<li class="kb-check${checked}"><span class="kb-check-box" aria-hidden="true"></span><span>${text}${nested}</span></li>`;
      }).join('');
      return `<ul class="kb-checklist">${lis}</ul>`;
    }
    const tag = style === 'ordered' ? 'ol' : 'ul';
    const lis = rows.map((item) => {
      if (typeof item === 'string') return `<li>${sanitizeInline(item)}</li>`;
      const text = sanitizeInline((item && (item.content ?? item.text)) || '');
      const nested = item && Array.isArray(item.items) && item.items.length
        ? renderListBlock(style, item.items)
        : '';
      return `<li>${text}${nested}</li>`;
    }).join('');
    return `<${tag}>${lis}</${tag}>`;
  }

  function blocksToHtml(blocks) {
    if (!Array.isArray(blocks)) return '';
    const parts = [];
    for (const block of blocks) {
      if (!block || typeof block !== 'object') continue;
      const data = block.data || {};
      const type = block.type;
      if (type === 'header') {
        const level = Math.min(4, Math.max(2, Number(data.level) || 2));
        parts.push(`<h${level}>${sanitizeInline(data.text)}</h${level}>`);
      } else if (type === 'paragraph') {
        parts.push(`<p>${sanitizeInline(data.text)}</p>`);
      } else if (type === 'list') {
        parts.push(renderListBlock(data.style, data.items));
      } else if (type === 'checklist') {
        parts.push(renderListBlock('checklist', data.items));
      } else if (type === 'table') {
        const rows = Array.isArray(data.content) ? data.content : [];
        const withHeadings = Boolean(data.withHeadings);
        const body = rows.map((row, index) => {
          const cell = withHeadings && index === 0 ? 'th' : 'td';
          const cells = (Array.isArray(row) ? row : []).map((value) => `<${cell}>${sanitizeInline(value)}</${cell}>`).join('');
          return `<tr>${cells}</tr>`;
        }).join('');
        parts.push(`<div class="kb-table-wrap"><table>${body}</table></div>`);
      } else if (type === 'quote') {
        const caption = data.caption ? `<cite>${sanitizeInline(data.caption)}</cite>` : '';
        parts.push(`<blockquote>${sanitizeInline(data.text)}${caption}</blockquote>`);
      } else if (type === 'delimiter') {
        parts.push('<div class="kb-delimiter" role="presentation">***</div>');
      } else if (type === 'image') {
        const url = safeMediaUrl(data.url);
        if (url) {
          const caption = data.caption ? `<figcaption>${esc(String(data.caption))}</figcaption>` : '';
          parts.push(`<figure class="kb-image"><img src="${esc(url)}" alt="${esc(String(data.caption || ''))}" loading="lazy" data-media-url="${esc(url)}">${caption}</figure>`);
        }
      }
    }
    return parts.join('');
  }

  function renderRichHtml(raw) {
    if (!raw) return '';
    let parsed = null;
    if (typeof raw === 'object' && Array.isArray(raw.blocks)) {
      parsed = raw;
    } else {
      try {
        parsed = JSON.parse(String(raw));
      } catch (error) {
        parsed = null;
      }
    }
    if (parsed && typeof parsed === 'object' && Array.isArray(parsed.blocks)) {
      return blocksToHtml(parsed.blocks);
    }
    let text = String(raw);
    if (typeof parsed === 'string') text = parsed;
    else if (parsed && typeof parsed === 'object' && typeof parsed.text === 'string') text = parsed.text;
    else if (parsed && typeof parsed === 'object') text = JSON.stringify(parsed, null, 2);
    return contentToHtml(text);
  }

  function decodeHtmlEntities(value) {
    return String(value == null ? '' : value)
      .replace(/<br\s*\/?>/gi, ' ')
      .replace(/<[^>]+>/g, '')
      .replace(/&nbsp;/gi, ' ')
      .replace(/&amp;/gi, '&')
      .replace(/&lt;/gi, '<')
      .replace(/&gt;/gi, '>')
      .replace(/&quot;/gi, '"')
      .replace(/&#0*39;|&#x0*27;/gi, "'")
      .replace(/\s+/g, ' ')
      .trim();
  }

  function extractListSummaryLines(items, out) {
    if (!Array.isArray(items)) return;
    items.forEach((item) => {
      if (typeof item === 'string') {
        const line = decodeHtmlEntities(item);
        if (line) out.push(line);
      } else if (item && typeof item === 'object') {
        const line = decodeHtmlEntities(item.content ?? item.text ?? '');
        if (line) out.push(line);
        extractListSummaryLines(item.items, out);
      }
    });
  }

  function stripMarkdownTokens(raw) {
    return String(raw == null ? '' : raw)
      .replace(/\[color:#[0-9a-fA-F]{3,8}\]/gi, '')
      .replace(/\[\/color\]/gi, '')
      .replace(/\[bg:#[0-9a-fA-F]{3,8}\]/gi, '')
      .replace(/\[\/bg\]/gi, '')
      .replace(/\[\/?(?:center|right|left)\]/gi, '')
      .replace(/\*\*([^*\n]+)\*\*/g, '$1')
      .replace(/`([^`\n]+)`/g, '$1')
      .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1$2');
  }

  /* Компактное текстовое представление для 2-строчного превью и карточек задач:
     сохраняет маркеры `@[...](kb:|ann:)` и `@упоминания`, убирая блоки и HTML. */
  function plainSummary(raw) {
    if (!raw) return '';
    let parsed = null;
    if (typeof raw === 'object' && Array.isArray(raw.blocks)) {
      parsed = raw;
    } else if (typeof raw === 'string' && raw.trim().startsWith('{')) {
      try {
        parsed = JSON.parse(raw);
      } catch (error) {
        parsed = null;
      }
    }
    if (!parsed || typeof parsed !== 'object' || !Array.isArray(parsed.blocks)) {
      return stripMarkdownTokens(String(raw));
    }
    const lines = [];
    let hasImage = false;
    for (const block of parsed.blocks) {
      if (!block || typeof block !== 'object') continue;
      const data = block.data || {};
      const type = block.type;
      if (type === 'header' || type === 'paragraph') {
        const part = decodeHtmlEntities(data.text);
        if (part) lines.push(part);
      } else if (type === 'list' || type === 'checklist') {
        extractListSummaryLines(data.items, lines);
      } else if (type === 'quote') {
        const part = decodeHtmlEntities(data.text);
        if (part) lines.push(part);
      } else if (type === 'table') {
        const rows = Array.isArray(data.content) ? data.content : [];
        for (const row of rows) {
          if (!Array.isArray(row)) continue;
          const cells = row.map((cell) => decodeHtmlEntities(cell)).filter(Boolean);
          if (cells.length) lines.push(cells.join(' · '));
        }
      } else if (type === 'image') {
        if (safeMediaUrl(data.url)) hasImage = true;
        const caption = decodeHtmlEntities(data.caption);
        if (caption) lines.push(caption);
      }
    }
    if (!lines.length && hasImage) return 'Фото';
    return lines.join(' · ');
  }

  function inlinePlainMarkup(raw) {
    const summary = plainSummary(raw);
    if (!summary) return '';
    return linkify(esc(summary), { autoUrls: true });
  }

  function textHasContent(value) {
    return String(value || '')
      .replace(/<[^>]*>/g, '')
      .replace(/&nbsp;/gi, ' ')
      .trim() !== '';
  }

  function listItemsHaveContent(items) {
    if (!Array.isArray(items)) return false;
    return items.some((item) => {
      if (typeof item === 'string') return textHasContent(item);
      if (!item || typeof item !== 'object') return false;
      return textHasContent(item.content || item.text) || listItemsHaveContent(item.items);
    });
  }

  function blocksHaveContent(blocks) {
    if (!Array.isArray(blocks) || !blocks.length) return false;
    return blocks.some((block) => {
      if (!block || typeof block !== 'object') return false;
      const data = block.data || {};
      if (block.type === 'paragraph' || block.type === 'header') {
        return textHasContent(data.text);
      }
      if (block.type === 'quote') {
        return textHasContent(data.text) || textHasContent(data.caption);
      }
      if (block.type === 'image') {
        return Boolean(String(data.url || '').trim());
      }
      if (block.type === 'list' || block.type === 'checklist') {
        return listItemsHaveContent(data.items);
      }
      if (block.type === 'table') {
        return Array.isArray(data.content) && data.content.some(
          (row) => Array.isArray(row) && row.some((cell) => textHasContent(cell)),
        );
      }
      return true;
    });
  }

  function contentHasContent(raw) {
    const text = String(raw || '').trim();
    if (!text) return false;
    try {
      const parsed = JSON.parse(text);
      if (parsed && typeof parsed === 'object' && Array.isArray(parsed.blocks)) {
        return blocksHaveContent(parsed.blocks);
      }
    } catch (error) {
      /* Обычный текст или Markdown — не JSON. */
    }
    return true;
  }

  /* --- Единый индекс поиска `@` (БЗ, анонсы, сотрудники) ---------------- */

  const linkCache = new Map();
  let cachedUsers = null;

  function loadStoredUsers() {
    if (cachedUsers) return cachedUsers;
    cachedUsers = [];
    try {
      const raw = localStorage.getItem(USER_CACHE_STORAGE);
      const parsed = raw ? JSON.parse(raw) : [];
      if (Array.isArray(parsed)) cachedUsers = parsed;
    } catch (error) {
      cachedUsers = [];
    }
    return cachedUsers;
  }

  function rememberUsers(list) {
    if (!Array.isArray(list) || !list.length) return;
    const map = new Map();
    loadStoredUsers().forEach((u) => {
      if (u && u.id) map.set(Number(u.id), u);
    });
    list.forEach((u) => {
      if (u && u.id) map.set(Number(u.id), u);
    });
    cachedUsers = Array.from(map.values());
    try {
      localStorage.setItem(USER_CACHE_STORAGE, JSON.stringify(cachedUsers));
    } catch (error) {
      /* Приватный режим */
    }
  }

  function localUserTargets(key, limit) {
    const list = loadStoredUsers();
    return list
      .filter((u) => !key
        || String(u.display_name || '').toLowerCase().includes(key)
        || String(u.name || '').toLowerCase().includes(key)
        || String(u.handle || '').toLowerCase().includes(key))
      .sort((a, b) => {
        const rank = (u) => {
          const h = String(u.handle || '').toLowerCase();
          const d = String(u.display_name || u.name || '').toLowerCase();
          return (h.startsWith(key) || d.startsWith(key)) ? 0 : 1;
        };
        return rank(a) - rank(b) || String(a.display_name || a.name || '').localeCompare(String(b.display_name || b.name || ''), 'ru');
      })
      .slice(0, limit);
  }

  function clearLinkCache() {
    linkCache.clear();
  }

  async function searchLinkTargets(query, options = {}) {
    const types = String(options.types || 'kb,ann,user');
    const limit = Math.max(1, Math.min(20, Number(options.limit) || 5));
    const key = String(query == null ? '' : query).trim().toLowerCase();
    const cacheKey = `${types}|${limit}|${key}`;
    const cached = linkCache.get(cacheKey);
    if (cached && Date.now() - cached.at < LINK_CACHE_TTL_MS) {
      return cached.data;
    }

    if (typeof deps.api === 'function') {
      try {
        const data = await deps.api(
          `/api/link-targets?q=${encodeURIComponent(key)}&limit=${limit}&types=${encodeURIComponent(types)}`,
        );
        const result = {
          kb: Array.isArray(data?.kb) ? data.kb : [],
          announcements: Array.isArray(data?.announcements) ? data.announcements : [],
          users: Array.isArray(data?.users) ? data.users : [],
        };
        rememberUsers(result.users);
        if (linkCache.size > 60) linkCache.clear();
        linkCache.set(cacheKey, { at: Date.now(), data: result });
        return result;
      } catch (error) {
        /* Офлайн или сбой сети — падаем на локальный кэш */
      }
    }

    const want = new Set(types.split(',').map((item) => item.trim()).filter(Boolean));
    return {
      kb: want.has('kb') ? (deps.localKbTargets?.(key, limit) || []) : [],
      announcements: want.has('ann') ? (deps.localAnnouncementTargets?.(key, limit) || []) : [],
      users: want.has('user') ? localUserTargets(key, limit) : [],
    };
  }

  /* --- Выпадающая подсказка `@` ------------------------------------------- */

  const mentionPicker = {
    owner: null,
    mode: 'textarea',
    items: [],
    index: 0,
    context: null,
    anchor: null,
    seq: 0,
    timer: null,
    loading: false,
  };
  let mentionPopup = null;

  function mentionPopupNode(owner) {
    const host = owner && owner.closest ? (owner.closest('dialog') || document.body) : document.body;
    if (!mentionPopup) {
      mentionPopup = document.createElement('div');
      mentionPopup.className = 'page-link-popup';
      mentionPopup.setAttribute('role', 'listbox');
      mentionPopup.setAttribute('aria-label', 'Упоминания и ссылки');
      mentionPopup.hidden = true;
      mentionPopup.addEventListener('pointerdown', (event) => {
        const button = event.target.closest('[data-mention-index]');
        if (!button) return;
        event.preventDefault();
        mentionApply(Number(button.dataset.mentionIndex));
      });
    }
    if (mentionPopup.parentElement !== host) host.appendChild(mentionPopup);
    mentionPopup.classList.toggle('is-fixed', host === document.body);
    return mentionPopup;
  }

  function positionMentionPopup(node, anchor) {
    const host = node.parentElement || document.body;
    const fixed = node.classList.contains('is-fixed');
    const box = fixed
      ? { left: 0, top: 0, right: window.innerWidth, bottom: window.innerHeight }
      : host.getBoundingClientRect();
    const width = Math.max(220, Math.min(380, anchor.right - anchor.left));
    const spaceAbove = anchor.top - box.top - 8;
    const spaceBelow = box.bottom - anchor.bottom - 8;
    const below = spaceAbove < 180 && spaceBelow > spaceAbove;
    const offsetTop = fixed ? 0 : host.scrollTop;
    const offsetLeft = fixed ? 0 : host.scrollLeft;
    node.style.width = `${width}px`;
    node.style.maxHeight = `${Math.max(120, Math.min(280, below ? spaceBelow : spaceAbove))}px`;
    node.style.left = `${Math.min(Math.max(box.left + 8, anchor.left), Math.max(box.left + 8, box.right - width - 8)) - box.left + offsetLeft}px`;
    node.style.top = `${(below ? anchor.bottom + 6 : anchor.top - 6) - box.top + offsetTop}px`;
    node.style.transform = below ? 'none' : 'translateY(-100%)';
  }

  function mentionRender() {
    if (!mentionPicker.owner) return;
    const node = mentionPopupNode(mentionPicker.owner);
    const items = mentionPicker.items;
    if (!items.length) {
      if (!mentionPicker.loading) {
        mentionClose();
        return;
      }
      node.innerHTML = '<p class="page-link-group">Поиск</p><p class="page-link-empty">Ищем…</p>';
      node.hidden = false;
      positionMentionPopup(node, mentionPicker.anchor);
      return;
    }

    const active = mentionPicker.index;
    const groupLabels = { kb: 'База знаний', ann: 'Анонсы', user: 'Сотрудники' };
    let currentGroup = null;
    const rows = [];
    items.forEach((entry, index) => {
      if (entry.kind !== currentGroup) {
        currentGroup = entry.kind;
        rows.push(`<p class="page-link-group">${groupLabels[entry.kind]}</p>`);
      }
      const selected = index === active;
      const cls = `page-link-item${selected ? ' is-active' : ''}`;
      const attrs = `type="button" role="option" aria-selected="${selected}" data-mention-index="${index}"`;
      if (entry.kind === 'kb' || entry.kind === 'ann') {
        const icon = entry.kind === 'ann' ? 'i-bell' : 'i-book';
        rows.push(`
          <button class="${cls}" ${attrs}>
            <svg class="icon" aria-hidden="true"><use href="#${icon}"></use></svg>
            <span class="page-link-name">${esc(entry.item.title)}</span>
            <span class="page-link-section">${esc(entry.item.category_label || '')}</span>
          </button>`);
      } else {
        const person = entry.item;
        const fullName = person.display_name || person.name || 'Сотрудник';
        const avatar = typeof deps.avatarMarkup === 'function'
          ? deps.avatarMarkup(person.id, person.avatar_rev, fullName)
          : esc(fullName.slice(0, 1).toUpperCase());
        rows.push(`
          <button class="${cls}" ${attrs}>
            <span class="page-link-avatar">${avatar}</span>
            <span class="page-link-name">${esc(fullName)}</span>
            <span class="page-link-section">@${esc(person.handle)}</span>
          </button>`);
      }
    });
    node.innerHTML = rows.join('');
    node.hidden = false;
    positionMentionPopup(node, mentionPicker.anchor);
    const focused = node.querySelector('.page-link-item.is-active');
    if (focused) node.scrollTop = Math.max(0, focused.offsetTop - node.clientHeight / 2);
  }

  function textareaLinkContext(node) {
    const value = node.value || '';
    const caret = node.selectionStart == null ? value.length : node.selectionStart;
    const match = MENTION_TRIGGER_RE.exec(value.slice(0, caret));
    if (!match) return null;
    return { query: match[1].trim(), start: caret - match[1].length - 1, caret };
  }

  function editableRange(node) {
    const selection = window.getSelection();
    if (!selection || !selection.rangeCount) return null;
    const range = selection.getRangeAt(0);
    return node.contains(range.startContainer) ? range : null;
  }

  function editableLinkContext(node) {
    const range = editableRange(node);
    if (!range || !range.collapsed || range.startContainer.nodeType !== 3) return null;
    const before = range.startContainer.nodeValue.slice(0, range.startOffset);
    const match = MENTION_TRIGGER_RE.exec(before);
    if (!match) return null;
    return {
      query: match[1].trim(),
      startNode: range.startContainer,
      startOffset: range.startOffset - match[1].length - 1,
      endNode: range.startContainer,
      endOffset: range.startOffset,
      range,
    };
  }

  function fieldAnchor(node) {
    const rect = node && node.getBoundingClientRect ? node.getBoundingClientRect() : null;
    if (!rect) return { left: 8, right: 208, top: window.innerHeight / 2, bottom: window.innerHeight / 2 };
    return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom };
  }

  function caretAnchor(node) {
    const range = editableRange(node);
    const rect = range && range.getClientRects()[0];
    if (rect) return { left: rect.left, right: rect.left + 1, top: rect.top, bottom: rect.bottom };
    const holder = range && range.startContainer.parentElement
      ? (range.startContainer.parentElement.closest('.ce-block') || range.startContainer.parentElement)
      : node;
    return fieldAnchor(holder);
  }

  function mentionUpdate(node, mode) {
    const context = mode === 'editable' ? editableLinkContext(node) : textareaLinkContext(node);
    if (!context) {
      if (mentionPicker.owner === node) mentionClose();
      return;
    }
    mentionPicker.owner = node;
    mentionPicker.mode = mode;
    mentionPicker.context = context;
    mentionPicker.anchor = mode === 'editable' ? caretAnchor(node) : fieldAnchor(node);
    const seq = ++mentionPicker.seq;
    clearTimeout(mentionPicker.timer);
    mentionPicker.loading = true;
    if (mentionPopup && !mentionPopup.hidden && !mentionPicker.items.length) {
      mentionRender();
    }
    mentionPicker.timer = setTimeout(async () => {
      if (seq !== mentionPicker.seq || mentionPicker.owner !== node) return;
      if (!mentionPicker.items.length) mentionRender();
      const data = await searchLinkTargets(context.query, { types: 'kb,ann,user', limit: 5 });
      if (seq !== mentionPicker.seq || mentionPicker.owner !== node) return;
      mentionPicker.loading = false;
      const items = [
        ...(data.kb || []).slice(0, 5).map((item) => ({ kind: 'kb', item })),
        ...(data.announcements || []).slice(0, 5).map((item) => ({ kind: 'ann', item })),
        ...(data.users || []).slice(0, 5).map((item) => ({ kind: 'user', item })),
      ];
      mentionPicker.items = items;
      mentionPicker.index = 0;
      mentionRender();
    }, 150);
  }

  function mentionClose() {
    mentionPicker.owner = null;
    mentionPicker.items = [];
    mentionPicker.index = 0;
    mentionPicker.context = null;
    mentionPicker.loading = false;
    mentionPicker.seq += 1;
    clearTimeout(mentionPicker.timer);
    if (mentionPopup) {
      mentionPopup.hidden = true;
      mentionPopup.innerHTML = '';
    }
  }

  function mentionApply(index) {
    const entry = mentionPicker.items[index];
    const node = mentionPicker.owner;
    const context = mentionPicker.context;
    if (!entry || !node || !context) {
      mentionClose();
      return;
    }
    let inserted = '';
    if (entry.kind === 'kb') {
      inserted = `@[${cleanLinkTitle(entry.item.title, 'Страница')}](kb:${Number(entry.item.id)}) `;
    } else if (entry.kind === 'ann') {
      inserted = `@[${cleanLinkTitle(entry.item.title, 'Анонс')}](ann:${Number(entry.item.id)}) `;
    } else {
      inserted = `@${entry.item.handle} `;
    }
    if (mentionPicker.mode === 'editable') {
      try {
        context.range.setStart(context.startNode, context.startOffset);
        context.range.setEnd(context.endNode, context.endOffset);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(context.range);
        const ok = document.execCommand && document.execCommand('insertText', false, inserted);
        if (!ok) {
          context.range.deleteContents();
          const textNode = document.createTextNode(inserted);
          context.range.insertNode(textNode);
          context.range.setStartAfter(textNode);
          context.range.collapse(true);
          selection.removeAllRanges();
          selection.addRange(context.range);
          node.dispatchEvent(new Event('input', { bubbles: true }));
        }
      } catch (error) {
        /* Поле могло потерять выделение */
      }
    } else {
      const value = node.value || '';
      node.value = value.slice(0, context.start) + inserted + value.slice(context.caret);
      const caret = context.start + inserted.length;
      try {
        node.setSelectionRange(caret, caret);
      } catch (error) {
        /* Не поддерживается */
      }
      node.focus();
      node.dispatchEvent(new Event('input', { bubbles: true }));
    }
    mentionClose();
  }

  function attachMentionSuggest(node, mode = 'textarea') {
    if (!node || node.dataset.pageLinks === '1') return;
    node.dataset.pageLinks = '1';
    node.addEventListener('input', () => mentionUpdate(node, mode));
    node.addEventListener('focusout', (event) => {
      if (mentionPicker.owner !== node) return;
      const next = event.relatedTarget;
      if (next && (node.contains(next) || (mentionPopup && mentionPopup.contains(next)))) return;
      mentionClose();
    });
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('keydown', (event) => {
      const owner = mentionPicker.owner;
      if (!owner || !mentionPicker.items.length) return;
      if (event.target !== owner && !(owner.contains && owner.contains(event.target))) return;
      const count = mentionPicker.items.length;
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        mentionPicker.index = (mentionPicker.index + 1) % count;
        mentionRender();
      } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        mentionPicker.index = (mentionPicker.index - 1 + count) % count;
        mentionRender();
      } else if (event.key === 'Enter' || event.key === 'Tab') {
        event.preventDefault();
        mentionApply(mentionPicker.index);
      } else if (event.key === 'Escape') {
        event.preventDefault();
        mentionClose();
      }
    }, true);

    /* Делегированный переход по внутренним ссылкам на страницы БЗ и анонсы. */
    document.addEventListener('click', (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target || event.defaultPrevented) return;
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const kbLink = target.closest('[data-kb-page]');
      if (kbLink) {
        event.preventDefault();
        event.stopImmediatePropagation();
        deps.openKbPage?.(kbLink.dataset.kbPage);
        return;
      }
      const annLink = target.closest('[data-ann-link]');
      if (annLink) {
        event.preventDefault();
        event.stopImmediatePropagation();
        deps.openAnnouncementCard?.(Number(annLink.dataset.annLink));
      }
    });
  }

  /* --- Блочный редактор (Editor.js) + фолбэк-тулбар Markdown ----------- */

  class RichImageTool {
    constructor({ data, config }) {
      this.data = { url: (data && data.url) || '', caption: (data && data.caption) || '' };
      this.onChange = config && typeof config.onChange === 'function' ? config.onChange : null;
    }

    static get toolbox() {
      return {
        title: 'Фото',
        icon: '<svg width="17" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>',
      };
    }

    render() {
      const wrap = document.createElement('div');
      wrap.className = 'kb-image-tool';
      if (this.data.url) wrap.appendChild(this._figure());
      const label = document.createElement('label');
      label.className = 'kb-photo-pick';
      label.textContent = this.data.url ? 'Заменить фото' : 'Загрузить фото';
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = 'image/*';
      label.appendChild(input);
      const status = document.createElement('p');
      status.className = 'kb-image-tool-status';
      input.addEventListener('change', () => this._upload(input.files && input.files[0], wrap));
      wrap.appendChild(label);
      wrap.appendChild(status);
      return wrap;
    }

    _figure() {
      const figure = document.createElement('figure');
      figure.className = 'kb-image';
      const image = document.createElement('img');
      image.src = this.data.url;
      image.alt = this.data.caption || '';
      image.loading = 'lazy';
      image.setAttribute('data-media-url', this.data.url);
      figure.appendChild(image);
      if (this.data.caption) {
        const caption = document.createElement('figcaption');
        caption.textContent = this.data.caption;
        figure.appendChild(caption);
      }
      return figure;
    }

    async _upload(file, wrap) {
      if (!file) return;
      const status = wrap.querySelector('.kb-image-tool-status');
      if (status) status.textContent = 'Загрузка…';
      try {
        const response = await fetch('/api/kb/photos', {
          method: 'POST',
          headers: {
            'X-CSRF-Token': deps.getCsrfToken ? deps.getCsrfToken() : '',
            'Content-Type': file.type || 'application/octet-stream',
          },
          body: file,
          credentials: 'same-origin',
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || 'Не удалось загрузить фото');
        this.data.url = data.url;
        const label = wrap.querySelector('.kb-photo-pick');
        wrap.querySelector('figure.kb-image')?.remove();
        wrap.insertBefore(this._figure(), label || wrap.firstChild);
        if (label) label.firstChild.nodeValue = 'Заменить фото';
        if (status) status.textContent = '';
        if (this.onChange) this.onChange();
      } catch (error) {
        if (status) status.textContent = error.message;
      }
    }

    save() {
      return { url: this.data.url, caption: this.data.caption };
    }
  }

  function editorAvailable() {
    return typeof window !== 'undefined'
      && typeof window.EditorJS === 'function'
      && typeof window.Header === 'function'
      && typeof window.EditorjsList === 'function'
      && typeof window.Checklist === 'function'
      && typeof window.Table === 'function'
      && typeof window.Quote === 'function'
      && typeof window.Delimiter === 'function';
  }

  function editorMessages() {
    return {
      ui: {
        blockTunes: { toggler: { 'Click to tune': 'Настроить блок', 'or drag to move': 'или перетащите мышью' } },
        inlineToolbar: { converter: { 'Convert to': 'Преобразовать в' } },
        toolbar: { toolbox: { Add: 'Добавить блок' } },
        popover: { Filter: 'Поиск', 'Nothing found': 'Ничего не найдено', 'Convert to': 'Преобразовать в' },
      },
      toolNames: {
        Text: 'Текст',
        Link: 'Ссылка',
        Bold: 'Полужирный',
        Italic: 'Курсив',
        Heading: 'Заголовок',
        'Unordered List': 'Маркированный список',
        'Ordered List': 'Нумерованный список',
        Checklist: 'Чек-лист',
        Table: 'Таблица',
        Quote: 'Цитата',
        Delimiter: 'Разделитель',
      },
      tools: {
        link: { 'Add a link': 'Вставьте ссылку' },
        stub: { 'The block can not be displayed correctly.': 'Блок не может быть отображён корректно' },
        header: { 'Heading 2': 'Заголовок 2', 'Heading 3': 'Заголовок 3', 'Heading 4': 'Заголовок 4' },
        list: {
          Unordered: 'Маркированный',
          Ordered: 'Нумерованный',
          Checklist: 'Чек-лист',
          'Start with': 'Начать с',
          'Counter type': 'Тип нумерации',
          Numeric: 'Цифры',
          'Lower Roman': 'Римские строчные',
          'Upper Roman': 'Римские заглавные',
          'Lower Alpha': 'Латинские строчные',
          'Upper Alpha': 'Латинские заглавные',
        },
        table: {
          Heading: 'Заголовок',
          'Add column to left': 'Вставить столбец слева',
          'Add column to right': 'Вставить столбец справа',
          'Add row above': 'Вставить строку выше',
          'Add row below': 'Вставить строку ниже',
          'Delete column': 'Удалить столбец',
          'Delete row': 'Удалить строку',
          'With headings': 'С заголовками',
          'Without headings': 'Без заголовков',
          Collapse: 'Свернуть',
          Stretch: 'Растянуть',
        },
        quote: {
          'Enter a quote': 'Введите цитату',
          'Enter a caption': 'Подпись (необязательно)',
          'Align Left': 'По левому краю',
          'Align Center': 'По центру',
        },
      },
      blockTunes: {
        delete: { Delete: 'Удалить', 'Click to delete': 'Нажмите, чтобы удалить' },
        moveUp: { 'Move up': 'Переместить вверх' },
        moveDown: { 'Move down': 'Переместить вниз' },
        'move-up': { 'Move up': 'Переместить вверх' },
        'move-down': { 'Move down': 'Переместить вниз' },
      },
    };
  }

  function editorTools(onChange) {
    return {
      header: { class: window.Header, inlineToolbar: true, config: { levels: [2, 3, 4], defaultLevel: 2, placeholder: 'Заголовок' } },
      list: { class: window.EditorjsList, inlineToolbar: true, config: { defaultStyle: 'unordered' } },
      checklist: { class: window.Checklist, inlineToolbar: true },
      table: { class: window.Table, inlineToolbar: true },
      quote: { class: window.Quote, inlineToolbar: true },
      delimiter: { class: window.Delimiter },
      image: { class: RichImageTool, config: { onChange } },
    };
  }

  function parseContentToBlocks(rawText) {
    const raw = String(rawText || '').trim();
    if (!raw) return [];
    let parsed = null;
    try {
      parsed = JSON.parse(raw);
    } catch (error) {
      parsed = null;
    }
    if (parsed && typeof parsed === 'object' && Array.isArray(parsed.blocks)) {
      return parsed.blocks.filter((block) => block && typeof block.type === 'string');
    }
    return [{ type: 'paragraph', data: { text: esc(raw).replace(/\n/g, '<br>') } }];
  }

  function setSelection(textarea, start, end) {
    textarea.focus();
    textarea.setSelectionRange(start, end);
  }

  function wrapSelection(textarea, before, after, placeholder) {
    const start = textarea.selectionStart;
    const end = textarea.selectionEnd;
    const selected = textarea.value.slice(start, end) || placeholder || '';
    textarea.setRangeText(before + selected + after, start, end, 'end');
    const selStart = start + before.length;
    setSelection(textarea, selStart, selStart + selected.length);
  }

  function prefixLines(textarea, prefix) {
    const start = textarea.value.lastIndexOf('\n', textarea.selectionStart - 1) + 1;
    let end = textarea.value.indexOf('\n', textarea.selectionEnd);
    if (end === -1) end = textarea.value.length;
    const block = textarea.value.slice(start, end);
    const insert = block.split('\n')
      .map((line) => `${prefix}${line.replace(KB_BLOCK_PREFIX, '$1')}`)
      .join('\n');
    textarea.setRangeText(insert, start, end, 'end');
    setSelection(textarea, start, start + insert.length);
  }

  function clearFormatting(textarea) {
    let start = textarea.selectionStart;
    let end = textarea.selectionEnd;
    if (start === end) {
      start = textarea.value.lastIndexOf('\n', start - 1) + 1;
      let lineEnd = textarea.value.indexOf('\n', end);
      if (lineEnd === -1) lineEnd = textarea.value.length;
      end = lineEnd;
    }
    const cleaned = textarea.value.slice(start, end)
      .replace(/\[color:#[0-9a-fA-F]{3,8}\]/gi, '').replace(/\[\/color\]/gi, '')
      .replace(/\[bg:#[0-9a-fA-F]{3,8}\]/gi, '').replace(/\[\/bg\]/gi, '')
      .replace(/\[\/?(?:center|right|left)\]/gi, '')
      .replace(/\*\*/g, '').replace(/`/g, '')
      .replace(/\*([^*\n]+)\*/g, '$1')
      .replace(/^(\s*)(?:#{1,3}\s+|[*-]\s+|\d+\.\s+|>\s?)/gm, '$1');
    textarea.setRangeText(cleaned, start, end, 'end');
    setSelection(textarea, start, start + cleaned.length);
  }

  function applyFormat(textarea, cmd, color, draftScope) {
    if (!textarea) return;
    if (cmd === 'bold') wrapSelection(textarea, '**', '**', 'текст');
    else if (cmd === 'italic') wrapSelection(textarea, '*', '*', 'текст');
    else if (cmd === 'heading') prefixLines(textarea, '### ');
    else if (cmd === 'ul') prefixLines(textarea, '* ');
    else if (cmd === 'ol') prefixLines(textarea, '1. ');
    else if (cmd === 'quote') prefixLines(textarea, '> ');
    else if (cmd === 'color') wrapSelection(textarea, `[color:${color}]`, '[/color]', 'текст');
    else if (cmd === 'bg') wrapSelection(textarea, `[bg:${color}]`, '[/bg]', 'текст');
    else if (cmd === 'align-left' || cmd === 'align-center' || cmd === 'align-right') {
      const side = cmd.slice('align-'.length);
      wrapSelection(textarea, `[${side}]`, `[/${side}]`, 'текст');
    } else if (cmd === 'clear') clearFormatting(textarea);
    if (draftScope) window.NeftDrafts?.schedule(draftScope);
  }

  function createEditor(options = {}) {
    const dialog = typeof options.dialog === 'string' ? document.querySelector(options.dialog) : options.dialog;
    const form = typeof options.form === 'string' ? document.querySelector(options.form) : options.form;
    const textarea = typeof options.textarea === 'string' ? document.querySelector(options.textarea) : options.textarea;
    const mount = typeof options.mount === 'string' ? document.querySelector(options.mount) : options.mount;
    const fallback = typeof options.fallback === 'string' ? document.querySelector(options.fallback) : options.fallback;
    const toolbar = typeof options.toolbar === 'string' ? document.querySelector(options.toolbar) : options.toolbar;
    const colorText = typeof options.colorText === 'string' ? document.querySelector(options.colorText) : options.colorText;
    const colorTextChip = typeof options.colorTextChip === 'string' ? document.querySelector(options.colorTextChip) : options.colorTextChip;
    const colorBg = typeof options.colorBg === 'string' ? document.querySelector(options.colorBg) : options.colorBg;
    const colorBgChip = typeof options.colorBgChip === 'string' ? document.querySelector(options.colorBgChip) : options.colorBgChip;
    const placeholder = options.placeholder || 'Начните писать или нажмите «+» слева…';
    const draftScope = options.draftScope || '';
    const shouldSyncDraft = typeof options.shouldSyncDraft === 'function' ? options.shouldSyncDraft : () => true;
    const minHeight = Number(options.minHeight || 120);

    let instance = null;
    let syncTimer = null;
    let syncSeq = 0;
    let bound = false;

    function syncChips() {
      if (colorText && colorTextChip) colorTextChip.style.setProperty('--swatch', colorText.value);
      if (colorBg && colorBgChip) colorBgChip.style.setProperty('--swatch', colorBg.value);
    }

    function cancelSync() {
      if (syncTimer) {
        clearTimeout(syncTimer);
        syncTimer = null;
      }
      syncSeq += 1;
    }

    async function syncToTextarea() {
      if (!instance || (dialog && !dialog.open) || !shouldSyncDraft() || !textarea) return;
      const seq = ++syncSeq;
      try {
        const data = await instance.save();
        if (seq !== syncSeq || !instance || (dialog && !dialog.open) || !shouldSyncDraft()) return;
        const blocks = (data && data.blocks) || [];
        textarea.value = blocksHaveContent(blocks)
          ? JSON.stringify({ time: Date.now(), blocks, version: '2.31.7' })
          : '';
        if (draftScope) window.NeftDrafts?.schedule(draftScope);
      } catch (error) {
        /* Редактор закрыт или ещё не инициализирован */
      }
    }

    function scheduleSync() {
      if (!instance || !shouldSyncDraft()) return;
      if (syncTimer) clearTimeout(syncTimer);
      syncTimer = setTimeout(() => {
        syncTimer = null;
        syncToTextarea();
      }, 250);
    }

    function ensure() {
      if (instance || !editorAvailable() || !mount) return;
      try {
        instance = new window.EditorJS({
          holder: mount,
          data: { blocks: parseContentToBlocks(textarea ? textarea.value : '') },
          placeholder,
          minHeight,
          i18n: { messages: editorMessages() },
          tools: editorTools(scheduleSync),
          onChange: () => { scheduleSync(); },
        });
        attachMentionSuggest(mount, 'editable');
      } catch (error) {
        instance = null;
        deps.showToast?.('Не удалось открыть редактор — используется простой режим');
      }
    }

    function destroy() {
      cancelSync();
      if (instance) {
        try {
          instance.destroy();
        } catch (error) {
          /* Editor.js мог не успеть подняться */
        }
        instance = null;
      }
      mentionClose();
      if (mount) mount.innerHTML = '';
    }

    function syncMode(useBlocks = true) {
      if (useBlocks && editorAvailable() && mount) {
        if (fallback) fallback.hidden = true;
        mount.hidden = false;
        ensure();
        if (!instance) {
          if (fallback) fallback.hidden = false;
          mount.hidden = true;
        }
      } else {
        destroy();
        if (fallback) fallback.hidden = false;
        if (mount) mount.hidden = true;
      }
    }

    async function collect() {
      if (instance) {
        try {
          const data = await instance.save();
          const blocks = (data && data.blocks) || [];
          if (blocksHaveContent(blocks)) {
            return JSON.stringify({ time: Date.now(), blocks, version: '2.31.7' });
          }
          return '';
        } catch (error) {
          /* Редактор не готов — падаем на textarea */
        }
      }
      return textarea ? textarea.value.trim() : '';
    }

    function bind() {
      if (bound) return controller;
      bound = true;
      if (toolbar && textarea) {
        toolbar.addEventListener('click', (event) => {
          const button = event.target.closest('[data-kb-cmd]');
          if (!button) return;
          event.preventDefault();
          applyFormat(textarea, button.dataset.kbCmd, undefined, draftScope);
        });
        colorText?.addEventListener('change', () => {
          applyFormat(textarea, 'color', colorText.value, draftScope);
          syncChips();
        });
        colorBg?.addEventListener('change', () => {
          applyFormat(textarea, 'bg', colorBg.value, draftScope);
          syncChips();
        });
        syncChips();
      }
      if (textarea) attachMentionSuggest(textarea, 'textarea');
      mount?.addEventListener('focusout', () => {
        if (instance) syncToTextarea();
      });
      dialog?.addEventListener('close', destroy);
      return controller;
    }

    const controller = {
      bind,
      syncMode,
      ensure,
      destroy,
      collect,
      syncToTextarea,
      scheduleSync,
      cancelSync,
      hasInstance: () => Boolean(instance),
    };
    return controller;
  }

  const apiExport = {
    KB_PAGE_LINK_RE,
    ANN_LINK_RE,
    configure,
    kbPageHref,
    announcementHref,
    cleanLinkTitle,
    linkify,
    inlineFormat,
    contentToHtml,
    sanitizeInline,
    blocksToHtml,
    renderRichHtml,
    plainSummary,
    inlinePlainMarkup,
    textHasContent,
    listItemsHaveContent,
    blocksHaveContent,
    contentHasContent,
    searchLinkTargets,
    clearLinkCache,
    attachMentionSuggest,
    closeMentions: mentionClose,
    createEditor,
  };

  if (typeof window !== 'undefined') window.NeftRichEditor = apiExport;
  if (typeof module !== 'undefined' && module.exports) module.exports = apiExport;
}());
