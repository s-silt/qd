(() => {
  'use strict';

  const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
  let drawerLock = false;
  let drawerReloadOnClose = false;

  // ---------- 1. RFC 1321 MD5 (UTF-8) & UTF-8 Base64 Decode ----------
  const K = new Uint32Array([
    0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613, 0xfd469501,
    0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193, 0xa679438e, 0x49b40821,
    0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d, 0x02441453, 0xd8a1e681, 0xe7d3fbc8,
    0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed, 0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a,
    0xfffa3942, 0x8771f681, 0x6d9d6122, 0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70,
    0x289b7ec6, 0xeaa127fa, 0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665,
    0xf4292244, 0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
    0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb, 0xeb86d391,
  ]);
  const S = [
    7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22,
    5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20, 5,  9, 14, 20,
    4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
    6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
  ];

  function md5Hex(input) {
    const src = new TextEncoder().encode(String(input ?? ''));
    const bitLen = src.length * 8;
    const paddedLen = (((src.length + 8) >> 6) + 1) << 6;
    const buf = new Uint8Array(paddedLen);
    buf.set(src);
    buf[src.length] = 0x80;
    const view = new DataView(buf.buffer);
    view.setUint32(paddedLen - 8, bitLen >>> 0, true);
    view.setUint32(paddedLen - 4, Math.floor(bitLen / 0x100000000) >>> 0, true);

    let a0 = 0x67452301;
    let b0 = 0xefcdab89;
    let c0 = 0x98badcfe;
    let d0 = 0x10325476;

    for (let off = 0; off < paddedLen; off += 64) {
      let a = a0, b = b0, c = c0, d = d0;
      for (let i = 0; i < 64; i++) {
        let f, g;
        if (i < 16) {
          f = (b & c) | (~b & d);
          g = i;
        } else if (i < 32) {
          f = (d & b) | (~d & c);
          g = (5 * i + 1) & 15;
        } else if (i < 48) {
          f = b ^ c ^ d;
          g = (3 * i + 5) & 15;
        } else {
          f = c ^ (b | ~d);
          g = (7 * i) & 15;
        }
        const word = view.getUint32(off + (g << 2), true);
        const sum = (a + f + K[i] + word) >>> 0;
        const rot = S[i];
        const rotated = ((sum << rot) | (sum >>> (32 - rot))) >>> 0;
        a = d;
        d = c;
        c = b;
        b = (b + rotated) >>> 0;
      }
      a0 = (a0 + a) >>> 0;
      b0 = (b0 + b) >>> 0;
      c0 = (c0 + c) >>> 0;
      d0 = (d0 + d) >>> 0;
    }

    return [a0, b0, c0, d0].map((w) => {
      let out = '';
      for (let i = 0; i < 4; i++) out += ((w >>> (i * 8)) & 0xff).toString(16).padStart(2, '0');
      return out;
    }).join('');
  }

  function b64DecodeUtf8(str) {
    try {
      const bin = atob(str);
      const bytes = Uint8Array.from(bin, (c) => c.charCodeAt(0));
      return new TextDecoder('utf-8').decode(bytes);
    } catch (_err) {
      return String(str || '');
    }
  }

  function withViewTransition(fn) {
    if (document.startViewTransition && !(reduced && reduced.matches)) {
      return document.startViewTransition(() => fn());
    }
    fn();
    return null;
  }

  function escapeHtml(s) {
    return String(s ?? '').replace(/[&<>"']/g, (ch) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
    ));
  }

  function routeInteger(value) {
    if (!/^\d+$/.test(value)) return null;
    const number = Number(value);
    return Number.isSafeInteger(number) ? number : null;
  }

  // ---------- 2. Toast Notifications ----------
  const QDToast = {
    show(message, kind = 'info', opts = {}) {
      let root = document.getElementById('qd-toast-root');
      if (!root) {
        root = document.createElement('div');
        root.id = 'qd-toast-root';
        root.className = 'qd-toast-root';
        document.body.appendChild(root);
      }
      const item = document.createElement('div');
      item.className = 'qd-toast';
      item.dataset.kind = kind;
      item.setAttribute('role', 'status');
      const txt = document.createElement('span');
      txt.textContent = message;
      item.appendChild(txt);
      if (typeof opts.retryFn === 'function') {
        const retryBtn = document.createElement('button');
        retryBtn.type = 'button';
        retryBtn.className = 'qd-toast-retry';
        retryBtn.textContent = '重试';
        retryBtn.addEventListener('click', () => {
          item.remove();
          opts.retryFn();
        });
        item.appendChild(retryBtn);
      }
      root.appendChild(item);
      requestAnimationFrame(() => item.classList.add('is-visible'));
      const ttl = typeof opts.retryFn === 'function' ? 5200 : 3600;
      setTimeout(() => {
        item.classList.remove('is-visible');
        setTimeout(() => item.remove(), 220);
      }, ttl);
    },
  };
  window.QDToast = QDToast;

  // ---------- 3. Slide-over Drawer + 120ms Hover/Focus Prefetch ----------
  const PREFETCH_TTL_MS = 20000;
  const PREFETCH_MAX = 32;
  const drawerPrefetchCache = new Map();
  let prefetchTimer = null;
  let prefetchTargetEl = null;

  function extractDrawerFragment(htmlText) {
    if (htmlText && (htmlText.includes('<!DOCTYPE') || htmlText.includes('<html')) && window.DOMParser) {
      try {
        const doc = new DOMParser().parseFromString(htmlText, 'text/html');
        const main = doc.querySelector('main[data-tasklog-root], main');
        if (main) {
          const wrap = document.createElement('div');
          wrap.className = 'space-y-4';
          if (main.hasAttribute('data-tasklog-root')) wrap.setAttribute('data-tasklog-root', '');
          wrap.innerHTML = main.innerHTML;
          return wrap.outerHTML;
        }
      } catch (_err) {}
    }
    return htmlText;
  }

  function cachePrefetch(url, htmlText) {
    if (!url || !htmlText) return;
    if (drawerPrefetchCache.size >= PREFETCH_MAX) {
      const oldest = drawerPrefetchCache.keys().next().value;
      if (oldest) drawerPrefetchCache.delete(oldest);
    }
    drawerPrefetchCache.set(url, { html: extractDrawerFragment(htmlText), ts: Date.now() });
  }

  function getCachedPrefetch(url) {
    const entry = drawerPrefetchCache.get(url);
    if (!entry) return null;
    if (Date.now() - entry.ts > PREFETCH_TTL_MS) {
      drawerPrefetchCache.delete(url);
      return null;
    }
    return entry.html;
  }

  async function prefetchDrawerUrl(url) {
    if (!url || getCachedPrefetch(url)) return;
    try {
      const resp = await fetch(url, {
        method: 'GET',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
      });
      if (!resp.ok) return;
      const text = await resp.text();
      if (text.trim()) cachePrefetch(url, text);
    } catch (_err) {}
  }

  function schedulePrefetch(el) {
    const btn = el?.closest?.('.modal_load, [data-drawer]');
    if (!btn) return;
    const method = (btn.dataset.loadMethod || 'GET').toUpperCase();
    const href = btn.getAttribute('href') || btn.dataset.href;
    if (!href || method !== 'GET') return;
    if (prefetchTimer && prefetchTargetEl === btn) return;
    clearTimeout(prefetchTimer);
    prefetchTargetEl = btn;
    prefetchTimer = setTimeout(() => {
      prefetchDrawerUrl(href);
    }, 120);
  }

  function cancelPrefetch(el) {
    const btn = el?.closest?.('.modal_load, [data-drawer]');
    if (btn && btn === prefetchTargetEl) {
      clearTimeout(prefetchTimer);
      prefetchTimer = null;
      prefetchTargetEl = null;
    }
  }

  document.addEventListener('pointerenter', (e) => schedulePrefetch(e.target), true);
  document.addEventListener('pointerleave', (e) => cancelPrefetch(e.target), true);
  document.addEventListener('focusin', (e) => schedulePrefetch(e.target), true);
  document.addEventListener('focusout', (e) => cancelPrefetch(e.target), true);

  function getDrawerEls() {
    return {
      drawer: document.getElementById('qd-drawer'),
      backdrop: document.getElementById('qd-drawer-backdrop'),
      title: document.getElementById('qd-drawer-title'),
      body: document.getElementById('qd-drawer-body'),
    };
  }

  let drawerCloseTimer = null;
  let drawerAbort = null;

  function openDrawer(titleText = '操作面板') {
    const { drawer, backdrop, title, body } = getDrawerEls();
    if (!drawer || !body) return null;
    if (drawerCloseTimer) {
      clearTimeout(drawerCloseTimer);
      drawerCloseTimer = null;
    }
    if (title) title.textContent = titleText;
    drawer.hidden = false;
    if (backdrop) backdrop.hidden = false;
    requestAnimationFrame(() => {
      drawer.classList.add('is-open');
      if (backdrop) backdrop.classList.add('is-open');
    });
    document.body.classList.add('overflow-hidden');
    return body;
  }

  function closeDrawer() {
    if (drawerAbort) {
      drawerAbort.abort();
      drawerAbort = null;
    }
    drawerLock = false;
    const { drawer, backdrop, body } = getDrawerEls();
    if (!drawer || drawer.hidden) return;
    drawer.classList.remove('is-open');
    if (backdrop) backdrop.classList.remove('is-open');
    document.body.classList.remove('overflow-hidden');
    if (drawerCloseTimer) clearTimeout(drawerCloseTimer);
    const finish = () => {
      drawerCloseTimer = null;
      drawer.hidden = true;
      if (backdrop) backdrop.hidden = true;
      if (body) body.innerHTML = '';
      if (drawerReloadOnClose) {
        drawerReloadOnClose = false;
        window.location.reload();
      }
    };
    drawerCloseTimer = setTimeout(finish, 180);
  }

  async function loadIntoDrawer(url, method = 'GET', titleText = '操作详情') {
    if (drawerAbort) {
      drawerAbort.abort();
      drawerAbort = null;
    }
    const upperMethod = method.toUpperCase();
    const cachedHtml = upperMethod === 'GET' ? getCachedPrefetch(url) : null;
    const body = openDrawer(titleText);
    if (!body) {
      window.location.assign(url);
      return;
    }
    drawerReloadOnClose = false;
    if (cachedHtml) {
      drawerLock = false;
      body.innerHTML = cachedHtml;
      hydrateFragment(body);
      return;
    }
    const ctrl = (drawerAbort = new AbortController());
    drawerLock = true;
    body.innerHTML = '<div class="qd-alert qd-alert-info">正在加载…</div>';
    try {
      const resp = await fetch(url, {
        method: upperMethod,
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
        signal: ctrl.signal,
      });
      const text = await resp.text();
      if (!resp.ok && !text.trim()) {
        throw new Error(`请求失败 (${resp.status})`);
      }
      const frag = extractDrawerFragment(text);
      if (upperMethod === 'GET') cachePrefetch(url, frag);
      if (drawerAbort !== ctrl) return;
      body.innerHTML = frag;
      hydrateFragment(body);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      body.innerHTML = `<div class="qd-alert qd-alert-danger">${escapeHtml(err.message || '加载超时或失败')}</div>`;
    } finally {
      if (drawerAbort === ctrl) {
        drawerAbort = null;
        drawerLock = false;
      }
    }
  }

  document.addEventListener('keydown', (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      if (document.getElementById('qd-cmdk')?.hidden === false) closeCmdK();
      else openCmdK();
      return;
    }
    if (event.key === 'Escape') {
      const cmdk = document.getElementById('qd-cmdk');
      if (cmdk && !cmdk.hidden) {
        event.preventDefault();
        closeCmdK();
        return;
      }
      closeDrawer();
    }
  });

  // ---------- 4. Storage Helpers for Selections & Group Collapse ----------
  function readJsonStorage(storage, key, fallback = {}) {
    try {
      const raw = storage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (_err) {
      return fallback;
    }
  }

  function writeJsonStorage(storage, key, val) {
    try {
      storage.setItem(key, JSON.stringify(val));
    } catch (_err) {}
  }

  function syncSelectionCounters(storageKey, selector) {
    const map = readJsonStorage(sessionStorage, storageKey, {});
    document.querySelectorAll(selector).forEach((el) => {
      const id = el.dataset.taskSelect || el.dataset.repoSelect || el.name;
      if (id in map) el.checked = !!map[id];
    });
    document.querySelectorAll('[data-group-select]').forEach((master) => {
      const group = master.dataset.groupSelect;
      const items = [...document.querySelectorAll(`[data-group-item="${CSS.escape(group)}"]`)];
      if (!items.length) return;
      const checkedCount = items.filter((c) => c.checked).length;
      master.checked = checkedCount === items.length;
      master.indeterminate = checkedCount > 0 && checkedCount < items.length;
    });
    const badge = document.querySelector('[data-selected-count]');
    if (badge) {
      const count = Object.values(map).filter(Boolean).length;
      badge.textContent = String(count);
      badge.hidden = count === 0;
    }
  }

  // ---------- 5. Dashboard Group Filter, Collapse, Live Search & Table Sort ----------
  let activeTaskGroup = 'all';
  let activeTplGroup = 'all';

  function applyDashboardFilters() {
    const query = (document.getElementById('search-input')?.value || '').trim().toLowerCase();
    const applySection = (tableSelector, activeGroup) => {
      const table = document.querySelector(tableSelector);
      if (!table) return;
      table.querySelectorAll('tbody[data-group-body]').forEach((tbody) => {
        const group = tbody.dataset.groupBody;
        const hiddenMap = readJsonStorage(localStorage, tbody.dataset.collapseKey || 'qd-collapsed', {});
        const groupAllowed = activeGroup === 'all' || activeGroup === group;
        const collapsed = !!hiddenMap[group] && activeGroup === 'all' && !query;
        const rows = [...tbody.querySelectorAll('tr[data-filter-row]')];
        let visibleRows = 0;
        rows.forEach((row) => {
          const text = (row.textContent || '').toLowerCase();
          const match = !query || text.includes(query);
          const show = groupAllowed && !collapsed && match;
          row.hidden = !show;
          if (match) visibleRows += 1;
        });
        tbody.hidden = !groupAllowed || (query ? visibleRows === 0 : false);
      });
    };
    applySection('#task_list', activeTaskGroup);
    applySection('#tpl_list', activeTplGroup);

    const searchEmpty = document.getElementById('qd-search-empty');
    if (searchEmpty) {
      const taskRows = [...document.querySelectorAll('#task_list tr[data-filter-row]')];
      const shownCount = taskRows.filter((r) => !r.hidden).length;
      searchEmpty.hidden = !(query && taskRows.length > 0 && shownCount === 0);
    }

    document.querySelectorAll('table[data-searchable-table] tbody tr[data-filter-row]').forEach((row) => {
      const text = (row.textContent || '').toLowerCase();
      row.hidden = !!query && !text.includes(query);
    });
  }

  function applyPinnedOrder() {
    const pinned = readJsonStorage(localStorage, 'qd-pinned-tasks', {});
    document.querySelectorAll('#task_list tbody[data-group-body]').forEach((tbody) => {
      const header = tbody.querySelector('tr.qd-group-header-row');
      const rows = [...tbody.querySelectorAll('tr[data-task-row]')];
      rows.sort((a, b) => {
        const pa = pinned[a.dataset.taskRow] ? 1 : 0;
        const pb = pinned[b.dataset.taskRow] ? 1 : 0;
        return pb - pa;
      });
      rows.forEach((row) => {
        const btn = row.querySelector('[data-pin-task]');
        const isPinned = !!pinned[row.dataset.taskRow];
        if (btn) {
          btn.textContent = isPinned ? '★' : '☆';
          btn.setAttribute('aria-pressed', String(isPinned));
          btn.classList.toggle('is-pinned', isPinned);
        }
        tbody.appendChild(row);
      });
      if (header) tbody.prepend(header);
    });
  }

  function sortTableColumn(th) {
    const table = th.closest('table');
    if (!table) return;
    const colIndex = [...th.parentElement.children].indexOf(th);
    if (colIndex < 0) return;
    const asc = th.dataset.sortDir !== 'asc';
    th.parentElement.querySelectorAll('th[data-sort-col]').forEach((h) => {
      delete h.dataset.sortDir;
    });
    th.dataset.sortDir = asc ? 'asc' : 'desc';
    withViewTransition(() => {
      table.querySelectorAll('tbody').forEach((tbody) => {
        const headerRow = tbody.querySelector('tr.qd-group-header-row');
        const rows = [...tbody.querySelectorAll('tr[data-filter-row]')];
        rows.sort((a, b) => {
          const ca = a.children[colIndex];
          const cb = b.children[colIndex];
          const va = (ca?.dataset.sortVal ?? ca?.textContent ?? '').trim();
          const vb = (cb?.dataset.sortVal ?? cb?.textContent ?? '').trim();
          const na = Number(va), nb = Number(vb);
          const cmp = (!Number.isNaN(na) && !Number.isNaN(nb) && va !== '' && vb !== '')
            ? na - nb
            : va.localeCompare(vb, 'zh-CN');
          return asc ? cmp : -cmp;
        });
        rows.forEach((r) => tbody.appendChild(r));
        if (headerRow) tbody.prepend(headerRow);
      });
    });
  }

  // ---------- 6. Result Rendering Helpers ----------
  function showTargetResult(container, htmlText, kind = 'info') {
    const target = container.querySelector('#run-result') || container;
    if (!target) {
      QDToast.show(htmlText, kind);
      return;
    }
    target.hidden = false;
    target.style.display = 'block';
    target.innerHTML = htmlText;
    hydrateFragment(target);
  }

  async function postForm(url, body, headers = {}) {
    drawerPrefetchCache.clear();
    const resp = await fetch(url, {
      method: 'POST',
      body,
      headers: { 'X-Requested-With': 'XMLHttpRequest', ...headers },
    });
    const text = await resp.text();
    return { resp, text };
  }

  async function postQuickAction(taskId, payload) {
    drawerPrefetchCache.clear();
    const resp = await fetch(`/task/${taskId}/quick`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
      body: JSON.stringify(payload),
    });
    let data = {};
    try { data = await resp.json(); } catch (_err) {}
    if (!resp.ok || !data.ok) {
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function downloadBlob(blob, disposition, fallbackName = 'backup.bin') {
    let filename = fallbackName;
    if (disposition) {
      const m = disposition.match(/filename="?([^";]+)"?/i);
      if (m && m[1]) filename = m[1];
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  // ---------- 7. Delegated Fragment Hydration ----------
  function hydrateFragment(root) {
    if (!root) return;

    // Select2-style fallback & group checkbox sync
    syncSelectionCounters('selectedtask', '[data-task-select]');
    syncSelectionCounters('selectedrepo', '[data-repo-select]');

    // Multi-task info table fetch
    const multiForm = root.querySelector('[data-qd-form="taskmulti"]');
    if (multiForm) {
      const uid = multiForm.dataset.userid;
      const selected = readJsonStorage(sessionStorage, 'selectedtask', {});
      const infoBox = multiForm.querySelector('#tasktable');
      if (infoBox && Object.keys(selected).length > 0) {
        const params = new URLSearchParams();
        for (const [k, v] of Object.entries(selected)) params.append(k, String(v));
        postForm(`/task/${uid}/get_tasksinfo`, params)
          .then(({ resp, text }) => {
            if (resp.ok) infoBox.innerHTML = text;
            else infoBox.innerHTML = `<div class="qd-alert qd-alert-danger">${escapeHtml(text)}</div>`;
          })
          .catch((e) => {
            infoBox.innerHTML = `<div class="qd-alert qd-alert-danger">${escapeHtml(e.message)}</div>`;
          });
      } else if (infoBox) {
        showTargetResult(multiForm, '<div class="qd-alert qd-alert-warning">请先在任务列表勾选任务</div>');
      }
      multiForm.querySelectorAll('#oneCheck input[type="checkbox"]').forEach((cb) => {
        cb.addEventListener('change', () => {
          if (cb.checked) {
            multiForm.querySelectorAll('#oneCheck input[type="checkbox"]').forEach((o) => {
              if (o !== cb) o.checked = false;
            });
          }
        });
      });
    }

    // Unsubscribe repo info fetch
    const unsubForm = root.querySelector('[data-qd-form="unsub"]');
    if (unsubForm) {
      const uid = unsubForm.dataset.userid;
      const selected = readJsonStorage(sessionStorage, 'selectedrepo', {});
      const repoTable = unsubForm.querySelector('#repotable');
      if (Object.keys(selected).length > 0 && repoTable) {
        const params = new URLSearchParams();
        for (const [k, v] of Object.entries(selected)) params.append(k, String(v));
        postForm(`/subscribe/${uid}/get_reposinfo`, params)
          .then(({ resp, text }) => {
            if (resp.ok) repoTable.innerHTML = text;
            else showTargetResult(unsubForm, `<div class="qd-alert qd-alert-danger">${escapeHtml(text)}</div>`);
          })
          .catch((e) => showTargetResult(unsubForm, `<div class="qd-alert qd-alert-danger">${escapeHtml(e.message)}</div>`));
      } else if (repoTable) {
        showTargetResult(unsubForm, '<div class="qd-alert qd-alert-danger">请选择要退订的仓库</div>');
      }
    }

    // Custom pusher GET/POST toggle
    const cusForm = root.querySelector('[data-qd-form="cus-pusher"]');
    if (cusForm) {
      const modeSel = cusForm.querySelector('#pusher_method');
      const syncMode = () => {
        const v = modeSel?.value || 'GET';
        cusForm.querySelectorAll('[data-pusher-panel]').forEach((p) => {
          p.hidden = p.dataset.pusherPanel !== v;
        });
      };
      if (modeSel) {
        modeSel.addEventListener('change', syncMode);
        syncMode();
      }
    }

    // SetTime mode toggle
    const timeForm = root.querySelector('[data-qd-form="settime"]');
    if (timeForm) {
      const modeSel = timeForm.querySelector('#ontime_method');
      const syncTimePanel = () => {
        const v = modeSel?.value || 'ontime';
        timeForm.querySelectorAll('[data-time-panel]').forEach((p) => {
          p.hidden = p.dataset.timePanel !== v;
        });
      };
      if (modeSel) {
        modeSel.addEventListener('change', syncTimePanel);
        syncTimePanel();
      }
    }

    // Sync template external URL link from #variables [data-tpl-siteurl]
    const varMeta = root.querySelector('[data-tpl-siteurl]');
    const siteLink = document.getElementById('siteurl');
    if (varMeta && siteLink) {
      const targetUrl = varMeta.dataset.tplSiteurl || '';
      if (targetUrl) siteLink.setAttribute('href', targetUrl);
      else siteLink.removeAttribute('href');
    }

    // Single-select group checkboxes in #oneCheck (task_new)
    root.querySelectorAll('#oneCheck input[type="checkbox"]').forEach((cb) => {
      if (!cb.dataset.singleBound) {
        cb.dataset.singleBound = '1';
        cb.addEventListener('change', () => {
          if (cb.checked) {
            cb.closest('#oneCheck')?.querySelectorAll('input[type="checkbox"]').forEach((o) => {
              if (o !== cb) o.checked = false;
            });
          }
        });
      }
    });

    // TaskLog initial counts
    const logRoot = root.querySelector('[data-tasklog-root]') || (root.matches?.('[data-tasklog-root]') ? root : null);
    if (logRoot) {
      const all = logRoot.querySelectorAll('tbody tr.log-entry').length;
      const ok = logRoot.querySelectorAll('tbody tr.log-entry-success').length;
      const fail = logRoot.querySelectorAll('tbody tr.log-entry-fail').length;
      const setTxt = (id, v) => { const el = logRoot.querySelector(id); if (el) el.textContent = String(v); };
      setTxt('#count-all', all);
      setTxt('#count-success', ok);
      setTxt('#count-fail', fail);
    }

    // Pubtpl Wait WebSocket
    const waitRoot = root.querySelector('[data-pubtpl-wait]') || (root.matches?.('[data-pubtpl-wait]') ? root : null);
    if (waitRoot && !waitRoot.dataset.wsBound) {
      waitRoot.dataset.wsBound = '1';
      connectSubscribeWs(waitRoot);
    }
  }

  function connectSubscribeWs(waitRoot) {
    const uid = waitRoot.dataset.userid;
    const statusEl = waitRoot.querySelector('#update_loading');
    const msgEl = waitRoot.querySelector('#error-msg');
    if (!window.WebSocket) {
      if (statusEl) statusEl.textContent = '当前浏览器不支持 WebSocket，请更换浏览器重试。';
      return;
    }
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${window.location.host}/subscribe/${uid}/updating/`);
    const appendMsg = (text) => {
      if (!msgEl || !text) return;
      msgEl.hidden = false;
      const p = document.createElement('p');
      p.textContent = text;
      msgEl.appendChild(p);
      msgEl.scrollTop = msgEl.scrollHeight;
    };
    ws.onopen = () => {
      if (statusEl) statusEl.textContent = '正在更新公共模板，请稍候…';
    };
    ws.onmessage = (evt) => {
      try {
        const data = JSON.parse(evt.data);
        if (data.message) appendMsg(data.message);
      } catch (_err) {
        appendMsg(evt.data);
      }
    };
    ws.onclose = (evt) => {
      if (evt.code === 1000) {
        if (statusEl) statusEl.textContent = '更新公共模板成功，正在跳转…';
        setTimeout(() => window.location.assign(`/subscribe/${uid}/`), 700);
      } else if (evt.code === 1005 && !evt.reason) {
        appendMsg(`连接断开 (${evt.code})，1s 后重试…`);
        setTimeout(() => connectSubscribeWs(waitRoot), 1000);
      } else {
        if (statusEl) statusEl.textContent = '更新公共模板失败，请稍后刷新重试。';
        appendMsg(`错误代码 ${evt.code}: ${evt.reason || '未知错误'}`);
      }
    };
    ws.onerror = () => {
      appendMsg('WebSocket 连接出现异常');
    };
  }

  // ---------- 8. Global Event Delegation ----------
  document.addEventListener('click', async (event) => {
    // Close drawer
    if (event.target.closest('[data-drawer-close]') || event.target.id === 'qd-drawer-backdrop') {
      closeDrawer();
      return;
    }

    // Command Palette open/close/item
    if (event.target.closest('[data-open-cmdk]')) {
      event.preventDefault();
      openCmdK();
      return;
    }
    if (event.target.id === 'qd-cmdk-backdrop') {
      closeCmdK();
      return;
    }
    const cmdkItem = event.target.closest('[data-cmdk-index]');
    if (cmdkItem) {
      executeCmdKIndex(Number(cmdkItem.dataset.cmdkIndex));
      return;
    }

    // Optimistic Pin toggle
    const pinBtn = event.target.closest('[data-pin-task]');
    if (pinBtn) {
      event.preventDefault();
      const tid = pinBtn.dataset.pinTask;
      const map = readJsonStorage(localStorage, 'qd-pinned-tasks', {});
      map[tid] = !map[tid];
      if (!map[tid]) delete map[tid];
      writeJsonStorage(localStorage, 'qd-pinned-tasks', map);
      withViewTransition(() => applyPinnedOrder());
      QDToast.show(map[tid] ? '已置顶任务' : '已取消置顶', 'info');
      return;
    }

    // Optimistic Enable / Disable toggle with automatic rollback
    const optToggle = event.target.closest('[data-optimistic-toggle]');
    if (optToggle) {
      event.preventDefault();
      if (optToggle.dataset.busy === '1') return;
      const tid = optToggle.dataset.optimisticToggle;
      const row = optToggle.closest('tr[data-task-row]');
      const badge = row?.querySelector('[data-task-disabled-badge]');
      const textSpan = optToggle.querySelector('[data-status-text]');
      const prevPressed = optToggle.getAttribute('aria-pressed') === 'true';
      const prevClass = optToggle.className;
      const prevText = textSpan ? textSpan.textContent : '';
      const prevBadgeHidden = badge ? badge.hidden : true;
      const prevOpacity = row ? row.classList.contains('opacity-85') : false;

      const applyState = (enabled) => {
        optToggle.setAttribute('aria-pressed', String(enabled));
        optToggle.className = `qd-pill-toggle ${enabled ? 'qd-badge-success' : 'qd-badge-warning'}`;
        if (textSpan) textSpan.textContent = enabled ? '运行中' : '已禁用';
        if (badge) badge.hidden = enabled;
        if (row) row.classList.toggle('opacity-85', !enabled);
      };
      const rollback = () => {
        optToggle.setAttribute('aria-pressed', String(prevPressed));
        optToggle.className = prevClass;
        if (textSpan) textSpan.textContent = prevText;
        if (badge) badge.hidden = prevBadgeHidden;
        if (row) row.classList.toggle('opacity-85', prevOpacity);
      };
      const attemptToggle = async () => {
        optToggle.dataset.busy = '1';
        applyState(!prevPressed);
        try {
          const data = await postQuickAction(tid, { op: 'toggle_disable' });
          applyState(!data.disabled);
          QDToast.show(data.disabled ? '已暂停任务调度' : '已启用任务调度', 'success');
        } catch (err) {
          rollback();
          QDToast.show(err.message || '切换状态失败，已回滚', 'error', { retryFn: attemptToggle });
        } finally {
          optToggle.dataset.busy = '0';
        }
      };
      attemptToggle();
      return;
    }

    // Optimistic Push notification toggle
    const pushBtn = event.target.closest('[data-optimistic-push]');
    if (pushBtn) {
      event.preventDefault();
      if (pushBtn.dataset.busy === '1') return;
      const tid = pushBtn.dataset.optimisticPush;
      const prevOn = pushBtn.getAttribute('aria-pressed') === 'true';
      const renderBell = (on) => {
        pushBtn.setAttribute('aria-pressed', String(on));
        pushBtn.textContent = on ? '🔔' : '🔕';
      };
      const attemptPush = async () => {
        pushBtn.dataset.busy = '1';
        renderBell(!prevOn);
        try {
          const data = await postQuickAction(tid, { op: 'toggle_push', key: 'pushen' });
          const nextOn = Boolean((data.pushsw || {}).pushen);
          renderBell(nextOn);
          QDToast.show(nextOn ? '已开启任务通知推送' : '已关闭任务通知推送', 'success');
        } catch (err) {
          renderBell(prevOn);
          QDToast.show(err.message || '切换推送开关失败，已回滚', 'error', { retryFn: attemptPush });
        } finally {
          pushBtn.dataset.busy = '0';
        }
      };
      attemptPush();
      return;
    }

    // Inline Quick Note edit with optimistic save & rollback
    const noteBtn = event.target.closest('[data-quick-note]');
    if (noteBtn) {
      event.preventDefault();
      if (noteBtn.dataset.editing === '1') return;
      noteBtn.dataset.editing = '1';
      const tid = noteBtn.dataset.quickNote;
      const prevNote = noteBtn.dataset.noteVal || '';
      const input = document.createElement('input');
      input.type = 'text';
      input.className = 'qd-input text-xs py-0.5 px-1.5 w-36';
      input.value = prevNote;
      input.placeholder = '输入备注…';
      noteBtn.hidden = true;
      noteBtn.after(input);
      input.focus();
      input.select();

      const commit = async (save) => {
        if (!input.isConnected) return;
        const nextVal = save ? input.value.trim() : prevNote;
        input.remove();
        noteBtn.hidden = false;
        noteBtn.dataset.editing = '0';
        if (!save || nextVal === prevNote) return;
        const renderNote = (val) => {
          noteBtn.dataset.noteVal = val;
          noteBtn.textContent = val ? (val.length > 18 ? `${val.slice(0, 15)}...` : val) : '+ 备注';
          noteBtn.title = val || '点击添加备注';
          const copyBtn = noteBtn.parentElement?.querySelector('[data-task-note-copy]');
          if (copyBtn) {
            copyBtn.dataset.copyText = val;
            copyBtn.hidden = !val;
          }
        };
        const attemptSave = async () => {
          renderNote(nextVal);
          try {
            const data = await postQuickAction(tid, { op: 'set_note', value: nextVal });
            renderNote(data.note || '');
            QDToast.show('备注已保存', 'success');
          } catch (err) {
            renderNote(prevNote);
            QDToast.show(err.message || '备注保存失败，已回滚', 'error', { retryFn: attemptSave });
          }
        };
        attemptSave();
      };
      input.addEventListener('keydown', (ke) => {
        if (ke.key === 'Enter') { ke.preventDefault(); commit(true); }
        else if (ke.key === 'Escape') { ke.preventDefault(); commit(false); }
      });
      input.addEventListener('blur', () => commit(true));
      return;
    }

    // One-click clipboard copy pill
    const directCopy = event.target.closest('[data-copy-text]');
    if (directCopy) {
      event.preventDefault();
      const val = directCopy.dataset.copyText || '';
      if (val && navigator.clipboard) {
        navigator.clipboard.writeText(val).then(() => {
          const prev = directCopy.textContent;
          directCopy.textContent = '✓ 已复制';
          QDToast.show('已复制到剪贴板', 'success');
          setTimeout(() => { directCopy.textContent = prev; }, 1100);
        }).catch(() => {});
      }
      return;
    }

    // Drawer links/buttons (.modal_load or [data-drawer])
    const drawerBtn = event.target.closest('.modal_load, [data-drawer]');
    if (drawerBtn) {
      event.preventDefault();
      if (drawerBtn.dataset.confirm && !window.confirm(drawerBtn.dataset.confirm)) return;
      const href = drawerBtn.getAttribute('href') || drawerBtn.dataset.href;
      if (href) loadIntoDrawer(href, drawerBtn.dataset.loadMethod || 'GET', drawerBtn.getAttribute('title') || drawerBtn.textContent.trim());
      return;
    }

    // Inline manual run micro-interaction (idempotency lock + phased progress)
    const runBtn = event.target.closest('[data-run-task]');
    if (runBtn) {
      event.preventDefault();
      if (runBtn.dataset.busy === '1') return;
      runBtn.dataset.busy = '1';
      runBtn.disabled = true;
      runBtn.setAttribute('aria-busy', 'true');
      const origHtml = runBtn.innerHTML;
      runBtn.classList.add('is-running');
      runBtn.innerHTML = '<span class="qd-spinner" aria-hidden="true"></span><span>连接池就绪…</span>';
      const phTimer1 = setTimeout(() => {
        if (runBtn.dataset.busy === '1') runBtn.innerHTML = '<span class="qd-spinner" aria-hidden="true"></span><span>发送请求…</span>';
      }, 90);
      const phTimer2 = setTimeout(() => {
        if (runBtn.dataset.busy === '1') runBtn.innerHTML = '<span class="qd-spinner" aria-hidden="true"></span><span>校验回执…</span>';
      }, 240);
      try {
        const { resp, text } = await postForm(runBtn.dataset.runTask, '');
        const result = resp.headers.get('X-QD-Result');
        if (resp.ok && result === 'success') {
          runBtn.classList.remove('is-running');
          runBtn.classList.add('is-success');
          runBtn.innerHTML = '<span>✓ 成功</span>';
          QDToast.show('任务执行成功', 'success');
          setTimeout(() => window.location.reload(), 950);
        } else if (result === 'verify') {
          runBtn.classList.remove('is-running');
          runBtn.innerHTML = '<span>待验证</span>';
          QDToast.show('需要重新验证，请在工作台恢复', 'warning');
        } else {
          runBtn.classList.remove('is-running');
          runBtn.classList.add('is-error');
          runBtn.innerHTML = '<span>✕ 失败</span>';
          QDToast.show('任务运行未通过，已打开详情', 'error');
          const body = openDrawer('运行结果');
          if (body) body.innerHTML = text;
        }
      } catch (err) {
        runBtn.classList.remove('is-running');
        runBtn.innerHTML = origHtml;
        QDToast.show(err.message || '执行请求失败', 'error');
      } finally {
        clearTimeout(phTimer1);
        clearTimeout(phTimer2);
        runBtn.dataset.busy = '0';
        runBtn.disabled = false;
        runBtn.removeAttribute('aria-busy');
      }
      return;
    }

    // POST action links/buttons (a[data-method])
    const methodEl = event.target.closest('[data-method]');
    if (methodEl) {
      event.preventDefault();
      if (methodEl.dataset.confirm && !window.confirm(methodEl.dataset.confirm)) return;
      let promptVal = '';
      if (methodEl.dataset.prompt && !(promptVal = window.prompt(methodEl.dataset.prompt))) return;
      const form = document.createElement('form');
      form.method = methodEl.dataset.method || 'POST';
      form.action = methodEl.getAttribute('href') || methodEl.dataset.action || '';
      if (promptVal) {
        const inp = document.createElement('input');
        inp.type = 'hidden';
        inp.name = 'prompt';
        inp.value = promptVal;
        form.appendChild(inp);
      }
      document.body.appendChild(form);
      form.submit();
      return;
    }

    // Clipboard copy
    const copyBtn = event.target.closest('[data-copy-target], .hljs-button');
    if (copyBtn) {
      event.preventDefault();
      const targetSel = copyBtn.dataset.copyTarget || copyBtn.dataset.clipboardTarget;
      const targetEl = targetSel ? document.querySelector(targetSel) : copyBtn.parentElement;
      const val = targetEl ? (targetEl.value ?? targetEl.innerText ?? targetEl.textContent ?? '').trim() : '';
      if (val && navigator.clipboard) {
        navigator.clipboard.writeText(val).then(() => {
          const prev = copyBtn.textContent;
          copyBtn.textContent = '已复制';
          setTimeout(() => { copyBtn.textContent = prev; }, 1100);
        }).catch(() => {});
      }
      return;
    }

    // Bento group filter pills
    const pill = event.target.closest('[data-group-pill]');
    if (pill) {
      event.preventDefault();
      const scope = pill.dataset.pillScope || 'task';
      const val = pill.dataset.groupPill;
      pill.closest('[data-pill-bar]')?.querySelectorAll('[data-group-pill]').forEach((b) => {
        b.setAttribute('aria-pressed', String(b === pill));
      });
      withViewTransition(() => {
        if (scope === 'tpl') activeTplGroup = val;
        else activeTaskGroup = val;
        applyDashboardFilters();
      });
      return;
    }

    // Group collapse toggles
    const grpToggle = event.target.closest('[data-group-toggle]');
    if (grpToggle) {
      event.preventDefault();
      const key = grpToggle.dataset.collapseKey || 'qd-collapsed';
      const group = grpToggle.dataset.groupToggle;
      const map = readJsonStorage(localStorage, key, {});
      map[group] = !map[group];
      writeJsonStorage(localStorage, key, map);
      grpToggle.setAttribute('aria-expanded', String(!map[group]));
      withViewTransition(() => applyDashboardFilters());
      return;
    }

    // Search clear
    if (event.target.closest('[data-search-clear]')) {
      const inp = document.getElementById('search-input');
      if (inp) {
        inp.value = '';
        withViewTransition(() => applyDashboardFilters());
        inp.focus();
      }
      return;
    }

    // Sortable table header
    const sortTh = event.target.closest('th[data-sort-col]');
    if (sortTh) {
      sortTableColumn(sortTh);
      return;
    }

    // Task New / Index: Test Template button (/tpl/run expects env=JSON, _binux_tplid)
    const testTplBtn = event.target.closest('[data-tpl-test], [data-tpl-drawer-run]');
    if (testTplBtn) {
      event.preventDefault();
      if (testTplBtn.dataset.busy === '1') return;
      const form = testTplBtn.closest('form');
      if (!form) return;
      const tplid = form.querySelector('select[name="_binux_tplid"]')?.value || '';
      const env = {};
      for (const [k, v] of new FormData(form).entries()) {
        env[k] = v;
      }
      const params = new URLSearchParams({
        env: JSON.stringify(env),
        _binux_tplid: tplid,
      });
      const inDrawer = testTplBtn.hasAttribute('data-tpl-drawer-run');
      testTplBtn.dataset.busy = '1';
      testTplBtn.disabled = true;
      testTplBtn.setAttribute('aria-busy', 'true');
      const origTxt = testTplBtn.textContent;
      testTplBtn.textContent = '1/2 渲染环境变量…';
      const tplPhaseTimer = setTimeout(() => {
        if (testTplBtn.dataset.busy === '1') testTplBtn.textContent = '2/2 请求试跑中…';
      }, 100);
      try {
        const { resp, text } = await postForm('/tpl/run', params);
        if (inDrawer) {
          const body = openDrawer('模板试跑结果');
          if (body) body.innerHTML = text;
        } else {
          const box = form.querySelector('#task-test-result') || form.querySelector('#run-result');
          if (box) {
            box.hidden = false;
            box.style.display = 'block';
            box.innerHTML = text;
          }
        }
        const passed = resp.ok && resp.headers.get('X-QD-Result') === 'success';
        const testedInput = form.querySelector('input[name="_binux_tested"]');
        if (testedInput) testedInput.checked = passed;
        if (passed) {
          QDToast.show('模板试跑成功', 'success');
        }
      } catch (err) {
        QDToast.show(err.message || '试跑请求失败', 'error');
      } finally {
        clearTimeout(tplPhaseTimer);
        testTplBtn.dataset.busy = '0';
        testTplBtn.disabled = false;
        testTplBtn.removeAttribute('aria-busy');
        testTplBtn.textContent = origTxt;
      }
      return;
    }

    // Get-Cookies plugin install helper
    const getCookieBtn = event.target.closest('[data-toggle="get-cookie"]');
    if (getCookieBtn && !getCookieBtn.disabled) {
      if (document.body.getAttribute('get-cookie') !== 'true') {
        if (getCookieBtn.dataset.getmod === '1') {
          getCookieBtn.setAttribute('href', 'https://github.com/qd-today/get-cookies/');
          getCookieBtn.setAttribute('target', '_blank');
          getCookieBtn.textContent = '安装插件后请刷新';
        } else {
          event.preventDefault();
          getCookieBtn.dataset.getmod = '1';
          getCookieBtn.textContent = '再次点击前往安装 Get-Cookies 插件';
        }
      }
      return;
    }

    // TaskLog filter tabs & trim button
    const logFilter = event.target.closest('[data-log-filter]');
    if (logFilter) {
      const root = logFilter.closest('[data-tasklog-root]');
      if (!root) return;
      const mode = logFilter.dataset.logFilter;
      root.querySelectorAll('[data-log-filter]').forEach((b) => b.classList.toggle('is-active', b === logFilter));
      withViewTransition(() => {
        let shown = 0;
        root.querySelectorAll('tbody tr.log-entry').forEach((row) => {
          const ok = mode === 'all'
            || (mode === 'success' && row.classList.contains('log-entry-success'))
            || (mode === 'fail' && row.classList.contains('log-entry-fail'));
          row.hidden = !ok;
          if (ok) shown += 1;
        });
        const emptyRow = root.querySelector('#empty-row');
        if (emptyRow) emptyRow.hidden = shown > 0;
      });
      return;
    }

    const logTrim = event.target.closest('[data-log-trim]');
    if (logTrim) {
      const root = logTrim.closest('[data-tasklog-root]');
      const days = root?.querySelector('#day')?.value?.trim();
      if (!days) {
        QDToast.show('请输入需要保留的天数', 'warning');
        return;
      }
      const { resp, text } = await postForm(logTrim.dataset.logTrim, new URLSearchParams({ day: JSON.stringify(days) }));
      if (resp.ok) {
        QDToast.show(`已清理 ${days} 天前的日志`, 'success');
        setTimeout(() => window.location.reload(), 600);
      } else {
        showTargetResult(root, `<div class="qd-alert qd-alert-danger">${escapeHtml(text)}</div>`);
      }
      return;
    }

    // Multi-action button triggers inside special forms
    const actionBtn = event.target.closest('[data-qd-action]');
    if (actionBtn) {
      event.preventDefault();
      await handleSpecialAction(actionBtn);
      return;
    }

    // TotalLog days switch
    const totalLogBtn = event.target.closest('[data-total-log-go]');
    if (totalLogBtn) {
      event.preventDefault();
      const days = routeInteger(document.getElementById('day')?.value.trim());
      const uid = routeInteger(totalLogBtn.dataset.totalLogGo);
      if (days > 0 && uid > 0) window.location.assign(`/task/${uid}/log/total/${days}`);
      else QDToast.show('请输入有效的日志天数', 'warning');
      return;
    }
  });

  async function handleSpecialAction(btn) {
    const form = btn.closest('form');
    if (!form) return;
    const mode = form.dataset.qdForm;
    const action = btn.dataset.qdAction;

    if (mode === 'user-manage' || mode === 'site-manage') {
      const uid = form.dataset.userid;
      const params = new URLSearchParams();
      if (mode === 'user-manage') {
        const checked = [...form.querySelectorAll('.userlist-chkbox:checked')];
        if (!checked.length) {
          showTargetResult(form, '<div class="qd-alert qd-alert-danger">请至少选择一个成员</div>');
          return;
        }
        checked.forEach((cb) => params.set(cb.name, 'on'));
      } else {
        form.querySelectorAll('input[type="checkbox"][name]').forEach((cb) => {
          if (cb.checked) params.set(cb.name, 'on');
        });
        const regEn = form.querySelector('[name="regEn"]');
        const mustVerify = form.querySelector('[name="MustVerifyEmailEn"]');
        const logDay = form.querySelector('[name="logDay"]');
        if (regEn) params.set('regEn', regEn.checked ? 'on' : '');
        if (mustVerify) params.set('MustVerifyEmailEn', mustVerify.checked ? 'on' : '');
        if (logDay) params.set('logDay', logDay.value || '365');
      }
      params.set('adminmail', form.querySelector('[name="adminmail"]')?.value || '');
      params.set('adminpwd', md5Hex(form.querySelector('[name="adminpwd"]')?.value || ''));
      if (action) params.set(action, '');
      const url = form.getAttribute('action');
      const { text } = await postForm(url, params);
      if (mode === 'user-manage' && text.includes('alert-success')) {
        loadIntoDrawer(`/user/${uid}/manage?flg=success&title=操作成功`, 'GET', '用户管理');
        return;
      }
      showTargetResult(form, text);
      return;
    }

    if (mode === 'db-manage') {
      const adminpwd = md5Hex(form.querySelector('[name="adminpwd"]')?.value || '');
      const adminmail = form.querySelector('[name="adminmail"]')?.value || '';
      const url = form.getAttribute('action');
      if (action === 'recover') {
        const fileInput = form.querySelector('input[type="file"]');
        const fileObj = fileInput?.files?.[0];
        if (!fileObj || fileObj.size <= 0) {
          showTargetResult(form, '<div class="qd-alert qd-alert-danger">请先选择有效的恢复文件</div>');
          return;
        }
        if (fileObj.name.toUpperCase().endsWith('.DB')) {
          if (!window.confirm('请确认用于恢复的文件为 SQLite 数据库文件，是否继续？')) return;
          if (!window.confirm('恢复 SQLite 数据库将覆盖原始数据库，是否覆盖？')) return;
        }
        const fd = new FormData();
        fd.append('adminpwd', adminpwd);
        fd.append('adminmail', adminmail);
        fd.append('recoverytplsbtn', '');
        fd.append('recfile', fileObj);
        btn.disabled = true;
        try {
          const resp = await fetch(url, { method: 'POST', body: fd });
          const text = await resp.text();
          if (!resp.ok) {
            const hdr = resp.headers.get('error-message');
            const msg = hdr ? b64DecodeUtf8(hdr) : (text || resp.statusText);
            showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(msg)}</div>`);
          } else {
            showTargetResult(form, text);
          }
        } finally {
          btn.disabled = false;
        }
        return;
      }

      const params = new URLSearchParams({ adminpwd, adminmail });
      params.set(action, '');
      btn.disabled = true;
      try {
        const resp = await fetch(url, { method: 'POST', body: params });
        if (!resp.ok) {
          const hdr = resp.headers.get('error-message');
          const msg = hdr ? b64DecodeUtf8(hdr) : resp.statusText;
          showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(msg)}</div>`);
        } else {
          const blob = await resp.blob();
          downloadBlob(blob, resp.headers.get('Content-Disposition'), action === 'backupbtn' ? 'qd_backup.db' : 'tpls_backup.json');
          showTargetResult(form, '<div class="qd-alert qd-alert-success">备份下载已触发</div>');
        }
      } finally {
        btn.disabled = false;
      }
      return;
    }

    if (mode === 'pusher-reg') {
      const uid = form.dataset.userid;
      if (action === 'show-pvar') {
        const params = new URLSearchParams({
          adminpwd: md5Hex(form.querySelector('#adminpwd')?.value || ''),
          adminmail: form.querySelector('#adminmail')?.value || '',
        });
        const { resp, text } = await postForm(`/user/${uid}/UserPushShowPvar`, params);
        try {
          const data = JSON.parse(text);
          if (resp.ok && data) {
            for (const [k, v] of Object.entries(data)) {
              const inp = form.querySelector(`[name="${k}"]`);
              if (inp && v) inp.value = v;
            }
            QDToast.show('已显示已保存的推送密钥', 'success');
          } else {
            showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(text)}</div>`);
          }
        } catch (_err) {
          showTargetResult(form, text);
        }
        return;
      }
      const env = {};
      ['barkurl', 'skey', 'wxpusher_token', 'qywx_token', 'tg_token', 'dingding_token', 'qywx_webhook'].forEach((k) => {
        env[k] = form.querySelector(`[name="${k}"]`)?.value || '';
      });
      const params = new URLSearchParams({ env: JSON.stringify(env), func: action });
      const { text } = await postForm(`/user/${uid}/regpush`, params);
      showTargetResult(form, text);
      return;
    }

    if (mode === 'cus-pusher') {
      const uid = form.dataset.userid;
      const pmode = form.querySelector('#pusher_method')?.value || 'GET';
      const params = new URLSearchParams({ mode: pmode, btn: btn.name || action });
      if (pmode === 'GET') {
        params.set('curl', form.querySelector('#pusher_get_url')?.value || '');
        params.set('headers', form.querySelector('#pusher_get_header')?.value || '');
      } else {
        params.set('curl', form.querySelector('#pusher_post_url')?.value || '');
        params.set('headers', form.querySelector('#pusher_post_header')?.value || '');
        params.set('postMethod', form.querySelector('#pusher_post_data_method')?.value || 'FORM');
        params.set('postData', form.querySelector('#pusher_post_data')?.value || '');
      }
      const { text } = await postForm(`/util/custom/${uid}/pusher`, params);
      showTargetResult(form, text);
      return;
    }

    if (mode === 'notepad') {
      const uid = routeInteger(form.dataset.userid);
      if (!uid) return;
      const nid = form.querySelector('#notepad_list')?.value || '1';
      if (action === 'view') {
        const number = routeInteger(nid.trim());
        if (number === null) QDToast.show('请输入有效的记事本编号', 'warning');
        else window.location.assign(`/util/toolbox/${uid}/notepad/${number}`);
        return;
      }
      const email = form.querySelector('[name="email"]')?.value || '';
      const pwd = md5Hex(form.querySelector('[name="pwd"]')?.value || '');
      const isListOp = action === 'add' || action === 'delete';
      const url = isListOp ? `/util/toolbox/${uid}/notepad/list` : `/util/toolbox/${uid}/notepad`;
      const params = new URLSearchParams({
        email,
        pwd,
        f: action,
        id_notepad: nid,
        data: form.querySelector('[name="data"]')?.value || '',
      });
      const { resp, text } = await postForm(url, params);
      const box = form.querySelector('#run-result');
      if (box) {
        box.hidden = false;
        box.className = `qd-alert ${resp.ok ? 'qd-alert-success' : 'qd-alert-danger'}`;
        box.textContent = text;
      }
      if (resp.ok && (action === 'add' || action === 'delete')) {
        setTimeout(() => window.location.assign(`/util/toolbox/${uid}/notepad/${action === 'add' ? '0' : '1'}`), 700);
      }
      return;
    }

    if (mode === 'get-cookies') {
      const siteUrl = form.querySelector('#cookie-site-url')?.value?.trim() || '';
      const ua = form.querySelector('#cookie-user-agent')?.value?.trim() || '';
      if (!siteUrl) {
        QDToast.show('请输入站点网址', 'warning');
        return;
      }
      if (action === 'start') {
        btn.disabled = true;
        try {
          const resp = await fetch('/get_cookies', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: siteUrl, user_agent: ua || null }),
          });
          const data = await resp.json();
          const out = document.getElementById('cookie-output');
          const meta = document.getElementById('cookie-meta');
          const resBox = document.getElementById('cookie-result');
          if (data.ok) {
            if (meta) meta.textContent = `域名 ${data.domain} · ${data.cookie_count} 个 Cookie · 耗时 ${(data.elapsed_ms / 1000).toFixed(1)}s`;
            if (out) out.value = data.cookies || '';
            if (resBox) resBox.hidden = false;
            QDToast.show('Cookie 获取成功', 'success');
          } else {
            showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(data.error || '获取失败')}</div>`);
          }
        } catch (err) {
          showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(err.message || '请求失败')}</div>`);
        } finally {
          btn.disabled = false;
        }
      } else if (action === 'use') {
        const cookieStr = document.getElementById('cookie-output')?.value || '';
        window.location.assign(`/har/edit?url=${encodeURIComponent(siteUrl)}&cookie=${encodeURIComponent(cookieStr)}`);
      }
    }
  }

  // ---------- 9. Form Submit & Change Delegation ----------
  document.addEventListener('change', (event) => {
    const t = event.target;

    // Task selection checkbox
    if (t.matches?.('[data-task-select]')) {
      const map = readJsonStorage(sessionStorage, 'selectedtask', {});
      map[t.dataset.taskSelect || t.name] = t.checked;
      writeJsonStorage(sessionStorage, 'selectedtask', map);
      syncSelectionCounters('selectedtask', '[data-task-select]');
      return;
    }

    // Group master checkbox
    if (t.matches?.('[data-group-select]')) {
      const grp = t.dataset.groupSelect;
      const map = readJsonStorage(sessionStorage, 'selectedtask', {});
      document.querySelectorAll(`[data-group-item="${CSS.escape(grp)}"]`).forEach((cb) => {
        cb.checked = t.checked;
        map[cb.dataset.taskSelect || cb.name] = t.checked;
      });
      writeJsonStorage(sessionStorage, 'selectedtask', map);
      syncSelectionCounters('selectedtask', '[data-task-select]');
      return;
    }

    // Repo selection checkbox
    if (t.matches?.('[data-repo-select]')) {
      const map = readJsonStorage(sessionStorage, 'selectedrepo', {});
      map[t.dataset.repoSelect || t.name] = t.checked;
      writeJsonStorage(sessionStorage, 'selectedrepo', map);
      syncSelectionCounters('selectedrepo', '[data-repo-select]');
      return;
    }

    // Task new template picker -> load /tpl/<id>/var
    if (t.matches?.('select[name="_binux_tplid"]')) {
      const form = t.closest('form');
      const varsBox = form?.querySelector('#variables');
      if (varsBox && t.value) {
        fetch(`/tpl/${t.value}/var`)
          .then((r) => r.text())
          .then((html) => {
            varsBox.innerHTML = html;
            hydrateFragment(varsBox);
          })
          .catch(() => {});
      }
      return;
    }

    // Task new auto-fill note from username
    if (t.matches?.('#variables [name="username"]')) {
      const note = document.getElementById('note');
      if (note && !note.value) note.value = t.value;
    }
  });

  document.addEventListener('input', (event) => {
    if (event.target.id === 'search-input') {
      applyDashboardFilters();
    }
  });

  document.addEventListener('submit', async (event) => {
    const form = event.target;
    const mode = form.dataset.qdForm;
    if (!mode) return;
    event.preventDefault();

    const submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;

    try {
      const actionUrl = form.getAttribute('action') || window.location.pathname;

      if (mode === 'urlencoded' || mode === 'task-new') {
        const params = new URLSearchParams(new FormData(form));
        const { resp, text } = await postForm(actionUrl, params);
        if (resp.redirected && new URL(resp.url).pathname === '/my/') {
          window.location.assign('/my/');
          return;
        }
        if (resp.ok && (text.includes('alert-success') || text.includes('设置成功'))) {
          drawerReloadOnClose = true;
          QDToast.show('保存成功', 'success');
          showTargetResult(form, text);
          setTimeout(() => {
            if (window.location.pathname === '/my/') {
              drawerReloadOnClose = false;
              closeDrawer();
              window.location.reload();
            }
          }, 550);
          return;
        }
        showTargetResult(form, text);
        return;
      }

      if (mode === 'setnewpwd') {
        const newpwd = form.querySelector('[name="newpwd"]')?.value || '';
        const renew = form.querySelector('[name="renewpwd"]')?.value || '';
        if (newpwd !== renew) {
          showTargetResult(form, '<div class="qd-alert qd-alert-danger">两次输入的新密码不一致</div>');
          return;
        }
        if (newpwd.length < 6) {
          showTargetResult(form, '<div class="qd-alert qd-alert-danger">密码长度至少 6 位</div>');
          return;
        }
        const params = new URLSearchParams({
          adminmail: form.querySelector('[name="adminmail"]')?.value || '',
          adminpwd: md5Hex(form.querySelector('[name="adminpwd"]')?.value || ''),
          newpwd,
          usermail: form.dataset.usermail || '',
        });
        const { text } = await postForm(actionUrl, params);
        showTargetResult(form, text);
        return;
      }

      if (mode === 'settime') {
        const randsw = !!(form.querySelector('#randtimezonesw') || form.querySelector('#randtimezone_flg'))?.checked;
        const tz1 = parseInt(form.querySelector('#randtimezone1')?.value || '0', 10);
        const tz2 = parseInt(form.querySelector('#randtimezone2')?.value || '0', 10);
        if (randsw && (tz1 >= tz2 || tz1 > 604800 || tz2 > 604800)) {
          showTargetResult(form, '<div class="qd-alert qd-alert-danger">随机范围无效（需满足 tz1 &lt; tz2 且 ≤ 604800）</div>');
          return;
        }
        const sw = !!form.querySelector('#ontime_flg')?.checked;
        const tmode = form.querySelector('#ontime_method')?.value || 'ontime';
        const params = new URLSearchParams({
          randsw: String(randsw),
          tz1: String(tz1 || 0),
          tz2: String(tz2 || 0),
          sw: String(sw),
          mode: tmode,
          date: form.querySelector('#ontime_run_date')?.value || '',
          time: form.querySelector('#ontime_val')?.value || '',
          cron_val: form.querySelector('#cron_val')?.value || '',
        });
        const { text } = await postForm(actionUrl, params);
        drawerReloadOnClose = true;
        showTargetResult(form, text);
        return;
      }

      if (mode === 'taskmulti') {
        const uid = form.dataset.userid;
        const op = form.dataset.op;
        const selected = readJsonStorage(sessionStorage, 'selectedtask', {});
        const params = new URLSearchParams({ selectedtasks: JSON.stringify(selected) });
        if (op === 'setgroup') {
          const checkedBox = form.querySelector('#oneCheck input[type="checkbox"]:checked');
          params.set('setgroup', JSON.stringify({
            newgroup: form.querySelector('#New_group')?.value || '',
            checkgroupname: checkedBox ? checkedBox.name : '',
          }));
        } else if (op === 'settime') {
          const tz1 = parseInt(form.querySelector('#randtimezone1')?.value || '0', 10);
          const tz2 = parseInt(form.querySelector('#randtimezone2')?.value || '0', 10);
          if (tz1 >= tz2 || tz1 > 604800 || tz2 > 604800) {
            showTargetResult(form, '<div class="qd-alert qd-alert-danger">随机范围无效（需满足 tz1 &lt; tz2 且 ≤ 604800）</div>');
            return;
          }
          params.set('settime', JSON.stringify({
            ontime_method: form.querySelector('#ontime_method')?.value || 'ontime',
            ontime_run_date: form.querySelector('#ontime_run_date')?.value || '',
            ontime_val: form.querySelector('#ontime_val')?.value || '',
            randtimezone1: tz1,
            randtimezone2: tz2,
            cron_val: form.querySelector('#cron_val')?.value || '',
          }));
        }
        const { text } = await postForm(`/task/${uid}/multi?op=${encodeURIComponent(op)}`, params);
        drawerReloadOnClose = true;
        showTargetResult(form, text);
        return;
      }

      if (mode === 'pushsw') {
        const env = {};
        form.querySelectorAll('input').forEach((inp) => {
          if (!inp.name) return;
          if (inp.type === 'checkbox') {
            if (inp.checked) env[inp.name] = 'on';
          } else {
            env[inp.name] = inp.value;
          }
        });
        const { text } = await postForm(actionUrl, new URLSearchParams({ env: JSON.stringify(env) }));
        drawerReloadOnClose = true;
        showTargetResult(form, text);
        return;
      }

      if (mode === 'pubtpl-reg') {
        const params = new URLSearchParams({
          reponame: form.querySelector('#reponame')?.value || '',
          repourl: form.querySelector('#repourl')?.value || '',
          repobranch: form.querySelector('#repobranch')?.value || '',
          repoacc: String(!!form.querySelector('#repoacc')?.checked),
        });
        const { text } = await postForm(actionUrl, params);
        drawerReloadOnClose = true;
        showTargetResult(form, text);
        return;
      }

      if (mode === 'unsub') {
        const selected = readJsonStorage(sessionStorage, 'selectedrepo', {});
        const { text } = await postForm(actionUrl, new URLSearchParams({ selectedrepos: JSON.stringify(selected) }));
        try { sessionStorage.removeItem('selectedrepo'); } catch (_err) {}
        drawerReloadOnClose = true;
        showTargetResult(form, text);
      }
    } catch (err) {
      showTargetResult(form, `<div class="qd-alert qd-alert-danger">${escapeHtml(err.message || '提交失败')}</div>`);
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  // Get-Cookies browser extension postMessage listener
  window.addEventListener('message', (event) => {
    if (event.origin !== window.location.origin) return;
    const msg = event.data;
    if (!msg || !msg.info) return;
    const cookieInput = document.getElementById('input-cookie');
    if (!cookieInput) return;
    if (msg.info === 'cookieRaw' && msg.data) {
      const cookieStr = Object.entries(msg.data).map(([k, v]) => `${k}=${v}; `).join('');
      if (cookieStr) cookieInput.value = cookieStr;
    } else if (msg.info === 'get-cookieModReady') {
      cookieInput.value = 'get-cookie扩展已就绪';
    }
  });

  // ---------- 10. Global Command Palette (Cmd/Ctrl + K) ----------
  let cmdkItems = [];
  let cmdkFiltered = [];
  let cmdkActiveIdx = 0;

  function buildCmdKItems() {
    const items = [
      { kind: '导航', title: '返回任务控制台', hint: '/my/', run: () => window.location.assign('/my/') },
      { kind: '创建', title: '新建签到任务', hint: 'Drawer', run: () => loadIntoDrawer('/task/new', 'GET', '新建任务') },
      { kind: '工作室', title: '打开 HAR Studio 抓包编辑器', hint: '/har/edit', run: () => window.location.assign('/har/edit') },
      { kind: '沙箱', title: '打开 App Studio 云端抓包工作台', hint: '/app-studio/', run: () => window.location.assign('/app-studio/') },
      { kind: '智能', title: '打开 AI 签到工作台', hint: '/ai-workbench/', run: () => window.location.assign('/ai-workbench/') },
      { kind: '外观', title: '切换 深色 / 浅色 主题', hint: 'Theme', run: () => document.querySelector('[data-theme-toggle]')?.click() },
    ];
    document.querySelectorAll('tr[data-task-row]').forEach((row) => {
      const tid = row.dataset.taskRow;
      const name = row.dataset.taskName || `任务 #${tid}`;
      const note = row.querySelector('[data-quick-note]')?.dataset.noteVal || '';
      const logUrl = `/task/${tid}/log`;
      items.push({
        kind: `任务 #${tid}`,
        title: `${name}${note ? ` (${note})` : ''}`,
        hint: '打开日志',
        run: () => loadIntoDrawer(logUrl, 'GET', `${name} · 日志`),
      });
      const runBtn = row.querySelector('[data-run-task]');
      if (runBtn) {
        items.push({
          kind: `执行 #${tid}`,
          title: `立即签到 · ${name}`,
          hint: 'Run Now',
          run: () => runBtn.click(),
        });
      }
    });
    document.querySelectorAll('tr[data-tpl-row]').forEach((row) => {
      const id = row.dataset.tplRow;
      const name = row.dataset.tplName || `模板 #${id}`;
      items.push({
        kind: `模板 #${id}`,
        title: `编辑模板 · ${name}`,
        hint: `/tpl/${id}/edit`,
        run: () => window.location.assign(`/tpl/${id}/edit`),
      });
    });
    return items;
  }

  function renderCmdKList(query = '') {
    const list = document.getElementById('qd-cmdk-list');
    if (!list) return;
    const q = query.trim().toLowerCase();
    cmdkFiltered = cmdkItems.filter((it) => !q || `${it.kind} ${it.title} ${it.hint}`.toLowerCase().includes(q)).slice(0, 24);
    if (cmdkActiveIdx >= cmdkFiltered.length) cmdkActiveIdx = Math.max(0, cmdkFiltered.length - 1);
    list.innerHTML = '';
    if (!cmdkFiltered.length) {
      const li = document.createElement('li');
      li.className = 'qd-cmdk-empty';
      li.textContent = '未找到匹配的命令、任务或模板';
      list.appendChild(li);
      return;
    }
    cmdkFiltered.forEach((it, idx) => {
      const li = document.createElement('li');
      li.className = `qd-cmdk-item ${idx === cmdkActiveIdx ? 'is-active' : ''}`;
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', String(idx === cmdkActiveIdx));
      li.dataset.cmdkIndex = String(idx);
      li.innerHTML = `<span class="qd-cmdk-kind">${escapeHtml(it.kind)}</span><span class="qd-cmdk-title">${escapeHtml(it.title)}</span><span class="qd-cmdk-hint">${escapeHtml(it.hint)}</span>`;
      list.appendChild(li);
    });
  }

  let cmdkCloseTimer = null;

  function openCmdK() {
    const modal = document.getElementById('qd-cmdk');
    const backdrop = document.getElementById('qd-cmdk-backdrop');
    const input = document.getElementById('qd-cmdk-input');
    if (!modal || !backdrop || !input) return;
    if (cmdkCloseTimer) {
      clearTimeout(cmdkCloseTimer);
      cmdkCloseTimer = null;
    }
    cmdkItems = buildCmdKItems();
    cmdkActiveIdx = 0;
    input.value = '';
    modal.hidden = false;
    backdrop.hidden = false;
    requestAnimationFrame(() => {
      modal.classList.add('is-open');
      backdrop.classList.add('is-open');
    });
    renderCmdKList('');
    input.focus();
  }

  function closeCmdK() {
    const modal = document.getElementById('qd-cmdk');
    const backdrop = document.getElementById('qd-cmdk-backdrop');
    if (!modal || modal.hidden) return;
    modal.classList.remove('is-open');
    if (backdrop) backdrop.classList.remove('is-open');
    if (cmdkCloseTimer) clearTimeout(cmdkCloseTimer);
    cmdkCloseTimer = setTimeout(() => {
      cmdkCloseTimer = null;
      modal.hidden = true;
      if (backdrop) backdrop.hidden = true;
    }, 120);
  }

  function executeCmdKIndex(idx) {
    const item = cmdkFiltered[idx];
    if (!item) return;
    closeCmdK();
    item.run();
  }

  document.addEventListener('DOMContentLoaded', () => {
    const cmdkInput = document.getElementById('qd-cmdk-input');
    if (cmdkInput) {
      cmdkInput.addEventListener('input', () => {
        cmdkActiveIdx = 0;
        renderCmdKList(cmdkInput.value);
      });
      cmdkInput.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (cmdkFiltered.length) cmdkActiveIdx = (cmdkActiveIdx + 1) % cmdkFiltered.length;
          renderCmdKList(cmdkInput.value);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (cmdkFiltered.length) cmdkActiveIdx = (cmdkActiveIdx - 1 + cmdkFiltered.length) % cmdkFiltered.length;
          renderCmdKList(cmdkInput.value);
        } else if (e.key === 'Enter') {
          e.preventDefault();
          executeCmdKIndex(cmdkActiveIdx);
        }
      });
    }
    hydrateFragment(document);
    applyPinnedOrder();
    applyDashboardFilters();
  });
})();
