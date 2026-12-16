/* АДАПТИВНЫЙ ФЕЙД ГОРИЗОНТАЛЬНЫХ РЯДОВ ЧИПОВ (.chip-row).
 *
 * Маска прозрачности на краях включается только когда ряд реально скроллится,
 * и только с той стороны, куда ещё можно прокрутить (слева при scrollLeft > EPS,
 * справа при scrollLeft < maxScroll - EPS).
 *
 * Используем локальные обработчики scroll на .chip-row (без document-level
 * scroll-перехвата), ResizeObserver и один MutationObserver на body.
 */
(function () {
  'use strict';

  const EPS = 2; // допуск в px от дробного масштабирования (125%/150% DPI) и iOS bounce

  const tracked = new WeakSet();
  const pending = new Set();
  let scheduled = false;

  const resizeObserver = typeof ResizeObserver === 'function'
    ? new ResizeObserver((entries) => {
        for (const entry of entries) schedule(entry.target);
      })
    : null;

  function update(el) {
    if (!el || !el.isConnected) {
      if (el) resizeObserver?.unobserve(el);
      return;
    }
    const cw = el.clientWidth;
    const maxScroll = el.scrollWidth - cw;
    if (cw <= 0 || maxScroll <= EPS) {
      el.classList.remove('is-scrollable', 'has-fade-left', 'has-fade-right');
      return;
    }
    const left = el.scrollLeft;
    el.classList.add('is-scrollable');
    el.classList.toggle('has-fade-left', left > EPS);
    el.classList.toggle('has-fade-right', left < maxScroll - EPS);
  }

  function flush() {
    scheduled = false;
    const batch = Array.from(pending);
    pending.clear();
    for (const el of batch) update(el);
  }

  function schedule(el) {
    if (!el) return;
    pending.add(el);
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(flush);
  }

  function onScroll(event) {
    schedule(event.currentTarget);
  }

  function track(el) {
    if (!el || tracked.has(el)) return;
    tracked.add(el);
    el.addEventListener('scroll', onScroll, { passive: true });
    resizeObserver?.observe(el);
    schedule(el);
  }

  function scanAddedNode(node) {
    if (!node || node.nodeType !== 1) return;
    if (node.classList?.contains('chip-row')) track(node);
    const nested = node.getElementsByClassName?.('chip-row');
    if (!nested) return;
    for (let i = 0; i < nested.length; i += 1) track(nested[i]);
  }

  function refresh() {
    const rows = document.getElementsByClassName('chip-row');
    for (let i = 0; i < rows.length; i += 1) {
      track(rows[i]);
      schedule(rows[i]);
    }
  }

  const rootObserver = typeof MutationObserver === 'function'
    ? new MutationObserver((mutations) => {
        for (const mutation of mutations) {
          const host = mutation.target?.closest?.('.chip-row');
          if (host) schedule(host);
          const added = mutation.addedNodes;
          for (let i = 0; i < added.length; i += 1) scanAddedNode(added[i]);
        }
      })
    : null;

  function init() {
    refresh();
    if (rootObserver && document.body) {
      rootObserver.observe(document.body, { childList: true, subtree: true });
    }
    if (!resizeObserver) {
      window.addEventListener('resize', refresh, { passive: true });
    }
    document.fonts?.ready?.then?.(refresh);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init, { once: true });
  } else {
    init();
  }

  window.NeftChipFade = { refresh };
})();
