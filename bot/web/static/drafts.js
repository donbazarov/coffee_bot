/* Crew Desk — движок черновиков форм в localStorage.
 *
 * Вынесен из app.js: перехватывает ввод, закрытие модалки (`close`) и уход
 * в фон (`visibilitychange`/`pagehide`), но не трогает хранилище, когда диалог
 * закрыт, идёт загрузка или форма работает в режиме правки существующей записи.
 *
 * Контракт `window.NeftDrafts`:
 *   bind(form, scope, { serialize, hasContent, shouldTrack }) -> controller
 *   read(scope, hasContent) / save(scope, data) / clear(scope) / discard(scope)
 *   schedule(scope) / flush(scope)
 *   serializeFields(form) / applyFields(form, data)
 *   renderNotice(form, scope, onClear) / clearNotice(form)
 */
(function () {
  'use strict';

  const DRAFT_TTL_MS = 24 * 60 * 60 * 1000;
  const DEBOUNCE_MS = 400;
  const controllers = new Map();

  function keyFor(scope) {
    return `neft-draft:${document.body.dataset.userId || '0'}:${scope}`;
  }

  function removeStorage(scope) {
    try {
      localStorage.removeItem(keyFor(scope));
    } catch (error) {
      /* Приватный режим — localStorage недоступен. */
    }
  }

  function writeStorage(scope, data) {
    try {
      if (!data) {
        removeStorage(scope);
        return;
      }
      localStorage.setItem(keyFor(scope), JSON.stringify({ ...data, savedAt: Date.now() }));
    } catch (error) {
      /* Приватный режим — черновики просто не работают. */
    }
  }

  function read(scope, hasContent) {
    try {
      const raw = localStorage.getItem(keyFor(scope));
      if (!raw) return null;
      const data = JSON.parse(raw);
      const savedAt = data && typeof data === 'object' ? Number(data.savedAt) : NaN;
      if (!data || typeof data !== 'object' || !data.savedAt || !Number.isFinite(savedAt)) {
        removeStorage(scope);
        return null;
      }
      if (Date.now() - savedAt > DRAFT_TTL_MS) {
        removeStorage(scope);
        return null;
      }
      if (typeof hasContent === 'function' && !hasContent(data)) {
        removeStorage(scope);
        return null;
      }
      return data;
    } catch (error) {
      return null;
    }
  }

  function save(scope, data) {
    writeStorage(scope, data);
  }

  function clear(scope) {
    const controller = controllers.get(scope);
    if (controller) controller.clear();
    else removeStorage(scope);
  }

  function discard(scope) {
    const controller = controllers.get(scope);
    if (controller) controller.discard();
    else removeStorage(scope);
  }

  function schedule(scope) {
    controllers.get(scope)?.schedule();
  }

  function flush(scope) {
    controllers.get(scope)?.flush();
  }

  /* Поля формы как объект `{name: value}` — годится и анонсам, и базе знаний. */
  function serializeFields(form) {
    const data = {};
    Array.from(form.elements).forEach((node) => {
      if (!node.name || ['file', 'submit', 'button', 'reset'].includes(node.type)) return;
      if (node.type === 'checkbox') {
        data[node.name] = node.checked;
        return;
      }
      if (node.type === 'radio') {
        if (node.checked || !(node.name in data)) data[node.name] = node.checked ? node.value : '';
        return;
      }
      data[node.name] = node.value;
    });
    return data;
  }

  function applyFields(form, data) {
    if (!data || typeof data !== 'object') return;
    Array.from(form.elements).forEach((node) => {
      if (!node.name || !(node.name in data)) return;
      if (node.type === 'checkbox') {
        node.checked = Boolean(data[node.name]);
        return;
      }
      if (node.type === 'radio') {
        node.checked = String(data[node.name]) === node.value;
        return;
      }
      if (node.tagName === 'SELECT') {
        const val = data[node.name] == null ? '' : String(data[node.name]);
        if (Array.from(node.options).some((opt) => opt.value === val)) node.value = val;
        return;
      }
      node.value = data[node.name] == null ? '' : String(data[node.name]);
    });
  }

  function clearNotice(form) {
    form?.querySelector('[data-draft-notice]')?.remove();
  }

  /* Плашка «черновик восстановлен» внутри формы. */
  function renderNotice(form, scope, onClear) {
    if (!form) return;
    clearNotice(form);
    form.insertAdjacentHTML(
      'afterbegin',
      '<div class="draft-notice" data-draft-notice><span>Черновик восстановлен — можно продолжить с того же места.</span><button class="button button-quiet" type="button" data-draft-clear>Очистить</button></div>',
    );
    form.querySelector('[data-draft-clear]')?.addEventListener('click', () => {
      clear(scope);
      clearNotice(form);
      if (onClear) onClear();
    });
  }

  /* Автосохранение: debounce на ввод, а также на закрытие открытого диалога и
     уход в фон (мобильный сценарий «заблокировал телефон» модалку не закрывает). */
  function bind(form, scope, options) {
    const opts = typeof options === 'function' ? { serialize: options } : (options || {});
    const { serialize, hasContent, shouldTrack } = opts;
    if (!form || form.dataset.draftBound === scope) return controllers.get(scope) || null;
    form.dataset.draftBound = scope;

    const dialog = form.closest('dialog');
    let timer = null;
    let skipClose = false;

    const isOpen = () => (!dialog || Boolean(dialog.open));
    const canTrack = () => (typeof shouldTrack === 'function' ? Boolean(shouldTrack()) : true);
    const cancelTimer = () => {
      if (timer) {
        clearTimeout(timer);
        timer = null;
      }
    };

    const persist = () => {
      const payload = typeof serialize === 'function' ? serialize() : null;
      if (payload == null) {
        removeStorage(scope);
        return;
      }
      if (typeof hasContent === 'function' && !hasContent(payload)) {
        removeStorage(scope);
        return;
      }
      writeStorage(scope, payload);
    };

    const flushDraft = (reason = 'manual') => {
      cancelTimer();
      if (reason === 'close') {
        if (skipClose) {
          skipClose = false;
          return;
        }
        if (!canTrack()) return;
        persist();
        return;
      }
      if (!isOpen() || !canTrack()) return;
      skipClose = false;
      persist();
    };

    const scheduleDraft = () => {
      if (!isOpen() || !canTrack()) return;
      skipClose = false;
      cancelTimer();
      timer = setTimeout(() => flushDraft('timer'), DEBOUNCE_MS);
    };

    const discardDraft = () => {
      cancelTimer();
      removeStorage(scope);
      if (dialog) {
        // Событие `close` у HTML <dialog> ставится в очередь асинхронно — гасим
        // ближайший flush('close'), иначе опубликованная форма запишется снова.
        skipClose = true;
        if (!dialog.open) {
          setTimeout(() => { skipClose = false; }, 0);
        }
      }
    };

    form.addEventListener('input', scheduleDraft);
    form.addEventListener('change', scheduleDraft);
    dialog?.addEventListener('close', () => flushDraft('close'));
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) flushDraft('hidden');
    });
    window.addEventListener('pagehide', () => flushDraft('hidden'));

    const controller = {
      flush: () => flushDraft('manual'),
      schedule: scheduleDraft,
      clear: () => {
        cancelTimer();
        removeStorage(scope);
      },
      discard: discardDraft,
    };
    controllers.set(scope, controller);
    return controller;
  }

  window.NeftDrafts = {
    keyFor,
    read,
    save,
    clear,
    discard,
    schedule,
    flush,
    serializeFields,
    applyFields,
    renderNotice,
    clearNotice,
    bind,
  };
}());
