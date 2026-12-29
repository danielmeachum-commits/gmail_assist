// Runs before the dashboard's own script, in the iPhone app only.
(() => {
  // Let the page reach the screen's edges; companion.css adds the margins back.
  const cover = () => {
    const meta = document.querySelector('meta[name=viewport]');
    if (meta && !meta.content.includes('viewport-fit')) meta.content += ', viewport-fit=cover';
    return !!meta;
  };
  if (!cover()) new MutationObserver((_, seen) => { if (cover()) seen.disconnect(); })
    .observe(document, {childList: true, subtree: true});

  // On the open Duo the calendar has half the screen: too narrow for a week of
  // columns, which the page decides by asking about the whole window.
  const NARROW = '(max-width: 720px)', ask = window.matchMedia.bind(window);
  const HALF = '(min-width: 860px) and (max-width: 1100px) and (orientation: landscape)';
  window.matchMedia = (q) => ask(q === NARROW ? `${NARROW}, ${HALF}` : q);

  // Folding and unfolding crosses that line with the page open.
  ask(HALF).addEventListener('change', () => { if (typeof renderCalendar === 'function') renderCalendar(); });
})();
