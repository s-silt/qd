(() => {
  'use strict';

  const KEY = 'qd-theme';
  const root = document.documentElement;
  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');

  function preferredTheme() {
    try {
      const saved = localStorage.getItem(KEY);
      if (saved === 'dark' || saved === 'light') return saved;
    } catch (_err) {}
    const def = root.dataset.defaultTheme;
    if (def === 'dark' || def === 'light') return def;
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }

  function applyTheme(theme, persist = false) {
    const isDark = theme === 'dark';
    root.classList.toggle('dark', isDark);
    root.dataset.theme = isDark ? 'dark' : 'light';
    if (persist) {
      try {
        localStorage.setItem(KEY, isDark ? 'dark' : 'light');
      } catch (_err) {}
    }
    document.querySelectorAll('[data-theme-toggle]').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(isDark));
      btn.setAttribute('title', isDark ? '切换浅色模式' : '切换深色模式');
      const label = btn.querySelector('[data-theme-label]');
      if (label) label.textContent = isDark ? '浅色' : '深色';
    });
  }

  function toggleTheme() {
    const next = root.classList.contains('dark') ? 'light' : 'dark';
    if (document.startViewTransition && !(reduced && reduced.matches)) {
      document.startViewTransition(() => applyTheme(next, true));
    } else {
      applyTheme(next, true);
    }
  }

  applyTheme(preferredTheme());

  window.QDTheme = { apply: applyTheme, toggle: toggleTheme, current: () => (root.classList.contains('dark') ? 'dark' : 'light') };

  document.addEventListener('click', (event) => {
    const btn = event.target.closest('[data-theme-toggle]');
    if (!btn) return;
    event.preventDefault();
    toggleTheme();
  });

  document.addEventListener('DOMContentLoaded', () => applyTheme(root.dataset.theme || preferredTheme()));
})();
