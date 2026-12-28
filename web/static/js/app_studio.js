(() => {
  'use strict';

  const sheet = new CSSStyleSheet();
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];

  const state = {
    sessionId: null,
    mode: null,
    frameUrl: null,
    frameBusy: null,
    framePending: false,
    canReplay: false,
    ws: null,
    mounted: false,
    recording: true,
    entries: [],
    checkedIds: new Set(),
    activeFlowId: null,
    activeKind: 'ALL',
    aiOnly: false,
    hintSort: false,
    search: '',
    inspTab: 'headers',
    synthesized: null,
    macroCount: 0,
    leftW: 368,
    rightW: 440,
    points: 120,
    streak: 7,
    clipText: 'user@example.com',
    lastAppHint: '等待操作 · 点击下方功能测试交互抓包',
    ripples: [],
    trails: [],
    hitboxes: [],
    draggingPointer: false,
    pointerStart: null,
  };

  const $ = (sel) => document.querySelector(sel);
  const el = {
    apkBadge: $('#as-apk-badge'),
    demoBtn: $('#as-demo-btn'),
    uploadTrigger: $('#as-upload-trigger'),
    apkInput: $('#as-apk-input'),
    chassis: $('#as-chassis'),
    dropzone: $('#as-dropzone'),
    dropDemo: $('#as-drop-demo'),
    dropPick: $('#as-drop-pick'),
    islandText: $('#as-island-text'),
    canvas: $('#as-phone-canvas'),
    frame: $('#as-device-frame'),
    closeDevice: $('#as-close-device'),
    refreshFrame: $('#as-refresh-frame'),
    receiptText: $('#as-receipt-text'),
    clipPop: $('#as-clip-pop'),
    clipInput: $('#as-clip-input'),
    clipSend: $('#as-clip-send'),
    clipCancel: $('#as-clip-cancel'),
    recBtn: $('#as-rec-btn'),
    recCount: $('#as-rec-count'),
    backBtn: $('#as-back-btn'),
    homeBtn: $('#as-home-btn'),
    clipBtn: $('#as-clip-btn'),
    clearBtn: $('#as-clear-btn'),
    splitLeft: $('#as-splitter-left'),
    splitRight: $('#as-splitter-right'),
    search: $('#as-search'),
    aiOnly: $('#as-ai-only'),
    hintSort: $('#as-hint-sort'),
    flowList: $('#as-flow-list'),
    inspector: $('#as-inspector'),
    inspClose: $('#as-insp-close'),
    inspBody: $('#as-insp-body'),
    sitename: $('#as-sitename'),
    synthBtn: $('#as-synthesize-btn'),
    pipelineCards: $('#as-pipeline-cards'),
    trialBox: $('#as-trial-box'),
    trialStatus: $('#as-trial-status'),
    macroCount: $('#as-macro-count'),
    trialLog: $('#as-trial-log'),
    trialBtn: $('#as-trial-btn'),
    selfcheckBtn: $('#as-selfcheck-btn'),
    saveBtn: $('#as-save-btn'),
    saveMacroBtn: $('#as-save-macro-btn'),
  };

  function updateMacroUi(count) {
    state.macroCount = Math.max(0, Number(count || 0));
    el.macroCount.textContent = `UI 兜底动作: ${state.macroCount} 步`;
    el.saveMacroBtn.disabled = !state.sessionId || state.macroCount === 0 || (state.mode === 'apk_sandbox' && !state.canReplay);
  }

  function syncLayoutVars() {
    sheet.replaceSync(`:root { --as-left-w: ${state.leftW}px; --as-right-w: ${state.rightW}px; }`);
  }
  syncLayoutVars();

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, { credentials: 'same-origin', ...opts, headers: { 'X-QD-Studio': '1', ...opts.headers } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(data.error || data.message || `HTTP ${res.status}`), { code: data.code });
    return data;
  }

  function latencyWidthClass(ms) {
    if (ms < 30) return 'as-lat-w1';
    if (ms < 50) return 'as-lat-w2';
    if (ms < 85) return 'as-lat-w3';
    return 'as-lat-w4';
  }

  function updateIslandAndDock() {
    el.recBtn.classList.toggle('is-recording', state.recording && state.mounted);
    el.recBtn.setAttribute('aria-pressed', String(state.recording));
    el.recCount.textContent = String(state.entries.length);
    if (!state.mounted) {
      el.islandText.textContent = 'Idle';
    } else {
      el.islandText.textContent = state.recording ? 'Recording' : 'Paused';
    }
    el.synthBtn.disabled = !state.entries.some((item) => !item.noise);
  }

  function appendHighlightedText(parent, text, dynamicKeys) {
    const src = String(text || '');
    const keys = (dynamicKeys || []).filter(Boolean);
    if (!keys.length) {
      parent.appendChild(document.createTextNode(src));
      return;
    }
    const escaped = keys.map((k) => k.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
    const re = new RegExp(`(${escaped.join('|')})`, 'gi');
    let last = 0;
    let m;
    while ((m = re.exec(src)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(src.slice(last, m.index)));
      const mark = document.createElement('mark');
      mark.className = 'as-dyn-mark';
      mark.textContent = m[0];
      parent.appendChild(mark);
      last = m.index + m[0].length;
    }
    if (last < src.length) parent.appendChild(document.createTextNode(src.slice(last)));
  }

  function formatMaybeJson(text) {
    if (!text) return '(empty)';
    try {
      return JSON.stringify(JSON.parse(text), null, 2);
    } catch (_err) {
      return String(text);
    }
  }

  function renderInspector() {
    const flow = state.entries.find((item) => item.id === state.activeFlowId);
    if (!flow) {
      el.inspector.classList.remove('is-open');
      return;
    }
    el.inspector.classList.add('is-open');
    document.querySelectorAll('[data-insp-tab]').forEach((btn) => {
      btn.setAttribute('aria-pressed', String(btn.dataset.inspTab === state.inspTab));
    });
    el.inspBody.textContent = '';

    if (state.inspTab === 'headers') {
      const headers = Array.isArray(flow.headers) ? flow.headers : [];
      if (!headers.length) {
        const empty = document.createElement('div');
        empty.className = 'as-muted';
        empty.textContent = '无自定义请求头';
        el.inspBody.appendChild(empty);
        return;
      }
      headers.forEach((h) => {
        const row = document.createElement('div');
        row.className = 'as-kv-row';
        const k = document.createElement('span');
        k.className = 'as-mono as-muted';
        k.textContent = String(h.name || '');
        const v = document.createElement('span');
        v.className = 'as-mono';
        appendHighlightedText(v, h.value || '', flow.dynamic_keys);
        row.append(k, v);
        el.inspBody.appendChild(row);
      });
      return;
    }

    if (state.inspTab === 'cookies') {
      const diff = Array.isArray(flow.cookie_diff) ? flow.cookie_diff : [];
      if (!diff.length) {
        const empty = document.createElement('div');
        empty.className = 'as-muted';
        empty.textContent = '当前请求未检测到 Cookie 变更';
        el.inspBody.appendChild(empty);
        return;
      }
      diff.forEach((c) => {
        const row = document.createElement('div');
        row.className = 'as-kv-row';
        const k = document.createElement('span');
        k.className = 'as-mono as-muted';
        k.textContent = `${c.name} (${c.state})`;
        const v = document.createElement('span');
        v.className = 'as-mono';
        v.textContent = String(c.value || '');
        row.append(k, v);
        el.inspBody.appendChild(row);
      });
      return;
    }

    const pre = document.createElement('pre');
    pre.className = 'as-pre as-mono';
    const rawText = state.inspTab === 'payload' ? formatMaybeJson(flow.body) : formatMaybeJson(flow.response_body);
    appendHighlightedText(pre, rawText, flow.dynamic_keys);
    el.inspBody.appendChild(pre);
  }

  const hintRanks = new Map([['CHECKIN_ACTION', 0], ['TOKEN_REFRESH', 1], ['AUTH_LOGIN', 2]]);

  function hintSortRank(item) {
    return !item.noise && item.ai_hint_confidence >= 0.45 ? (hintRanks.get(item.ai_hint_tag) ?? 3) : 3;
  }

  function appendFlowEntry(entry) {
    if (state.entries.some((e) => e.seq === entry.seq && e.id === entry.id)) return;
    state.entries.push(entry);
    if (entry.ai_tag) state.checkedIds.add(entry.id);
    renderFlowList(entry.id);
  }

  function filteredEntries() {
    const q = state.search.trim().toLowerCase();
    const list = state.entries.filter((item) => {
      if (state.activeKind !== 'ALL' && item.kind !== state.activeKind) return false;
      if (state.aiOnly && !item.ai_tag && !item.ai_hint_badge && !hintRanks.has(item.ai_hint_tag)) return false;
      if (!q) return true;
      const hay = `${item.method || ''} ${item.host || ''} ${item.path || ''} ${item.url || ''} ${item.ai_label || ''} ${item.ai_hint_badge || ''} ${item.ai_hint_tag || ''}`.toLowerCase();
      return hay.includes(q);
    });
    if (!state.hintSort) return list;
    return list.sort((a, b) => {
      const rank = hintSortRank(a);
      return rank - hintSortRank(b) || (rank === 3 ? 0 : b.ai_hint_confidence - a.ai_hint_confidence);
    });
  }

  function renderFlowList(newestId = null) {
    const list = filteredEntries();
    el.flowList.textContent = '';
    if (!list.length) {
      const empty = document.createElement('div');
      empty.className = 'as-empty';
      empty.textContent = state.entries.length
        ? '当前过滤条件下无匹配请求，请调整上方协议标签或关键字。'
        : (state.mode === 'apk_sandbox' ? '尚无授权网关的真实请求。设备画面和触控不依赖网关。' : '加载演示 App 或导入 HAR 后可查看请求。');
      el.flowList.appendChild(empty);
      updateIslandAndDock();
      return;
    }

    const frag = document.createDocumentFragment();
    list.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'as-flow-row';
      if (item.id === state.activeFlowId) row.classList.add('is-selected');
      if (newestId && item.id === newestId && item.ai_tag) row.classList.add('is-ai-sweep');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', String(item.id === state.activeFlowId));

      const chk = document.createElement('input');
      chk.type = 'checkbox';
      chk.className = 'as-flow-check';
      chk.checked = state.checkedIds.has(item.id);
      chk.setAttribute('aria-label', `勾选 ${item.path}`);
      chk.addEventListener('click', (ev) => {
        ev.stopPropagation();
        if (chk.checked) state.checkedIds.add(item.id);
        else state.checkedIds.delete(item.id);
      });

      const method = document.createElement('span');
      const mUpper = String(item.method || 'GET').toUpperCase();
      method.className = `as-method as-mono ${mUpper === 'POST' ? 'as-m-post' : mUpper === 'GET' ? 'as-m-get' : 'as-m-other'}`;
      method.textContent = mUpper;

      const urlCell = document.createElement('div');
      urlCell.className = 'as-url-cell as-mono';
      const hostSpan = document.createElement('span');
      hostSpan.className = 'as-url-host';
      hostSpan.textContent = item.host || '';
      const pathSpan = document.createElement('span');
      pathSpan.className = 'as-url-path';
      pathSpan.textContent = item.path || item.display_url || '/';
      urlCell.append(hostSpan, pathSpan);

      const badgeSlot = document.createElement('div');
      if (item.ai_label) {
        const badge = document.createElement('span');
        badge.className = 'as-ai-badge';
        badge.textContent = `${item.ai_tag === 'checkin' ? '✨' : '🔑'} ${item.ai_label}`;
        badgeSlot.appendChild(badge);
      } else if (item.ai_hint_badge) {
        const hintBadge = document.createElement('span');
        hintBadge.className = 'as-ai-badge';
        hintBadge.textContent = String(item.ai_hint_badge);
        const pct = Math.round(Math.max(0, Math.min(1, Number(item.ai_hint_confidence) || 0)) * 100);
        hintBadge.title = `C2 协议嗅探提示 (${pct}%) · 仅供参考，不丢弃任何抓包`;
        badgeSlot.appendChild(hintBadge);
      } else if (item.noise) {
        const nTag = document.createElement('span');
        nTag.className = 'as-muted';
        nTag.textContent = '静态降噪';
        badgeSlot.appendChild(nTag);
      }

      const statusCell = document.createElement('div');
      statusCell.className = 'as-status-cell as-mono';
      const dot = document.createElement('span');
      dot.className = `as-s-dot ${Number(item.status) >= 400 ? 'is-err' : ''}`;
      const stCode = document.createElement('span');
      stCode.textContent = String(item.status || 200);
      statusCell.append(dot, stCode);

      const latCell = document.createElement('div');
      latCell.className = 'as-lat-cell as-mono';
      const latTxt = document.createElement('span');
      const dur = Math.round(Number(item.duration_ms || 0));
      latTxt.textContent = `${dur}ms`;
      const track = document.createElement('div');
      track.className = 'as-lat-track';
      const fill = document.createElement('div');
      fill.className = `as-lat-fill ${latencyWidthClass(dur)}`;
      track.appendChild(fill);
      latCell.append(latTxt, track);

      row.append(chk, method, urlCell, badgeSlot, statusCell, latCell);
      row.addEventListener('click', () => {
        state.activeFlowId = item.id;
        renderFlowList();
        renderInspector();
      });
      frag.appendChild(row);
    });
    el.flowList.appendChild(frag);
    updateIslandAndDock();
  }

  function applySessionPayload(data) {
    state.frameBusy = null;
    state.framePending = false;
    if (state.frameUrl) URL.revokeObjectURL(state.frameUrl);
    state.frameUrl = null;
    el.frame.removeAttribute('src');
    state.mode = data.mode;
    const live = data.mode === 'apk_sandbox';
    state.canReplay = Boolean(data.meta?.replay_available);
    state.synthesized = null;
    el.pipelineCards.replaceChildren();
    el.trialBtn.disabled = el.saveBtn.disabled = true;
    el.frame.hidden = !live;
    el.canvas.hidden = data.mode !== 'demo';
    $('#as-har-only').hidden = data.mode !== 'har_import';
    el.closeDevice.hidden = el.refreshFrame.hidden = !live;
    $('#as-receipt-field').hidden = !live || !state.canReplay;
    el.receiptText.value = '';
    el.homeBtn.disabled = el.clipBtn.disabled = data.mode !== 'demo';
    el.backBtn.disabled = data.mode === 'har_import';
    el.clipPop.hidden = true;
    state.sessionId = data.session;
    state.mounted = true;
    state.recording = true;
    state.entries = Array.isArray(data.entries) ? data.entries : [];
    state.checkedIds = new Set(state.entries.filter((e) => !e.noise && e.ai_tag).map((e) => e.id));
    state.activeFlowId = state.entries[0]?.id || null;
    const meta = data.meta || {};
    const presets = $('#as-presets');
    presets.open = false;
    presets.querySelectorAll('[data-package]').forEach((row) => {
      const matches = live && row.dataset.package === meta.package;
      if (matches) presets.open = true;
      const button = row.querySelector('button');
      button.hidden = !matches;
      button.disabled = !state.canReplay;
      button.onclick = async () => {
        if (data.session !== state.sessionId || button.disabled) return;
        button.disabled = true;
        setTrialState('', '正在试跑', '按控件定位签到，核对回执后保存为私有模板。');
        try {
          await saveMacro({ preset: true });
        } finally {
          if (data.session === state.sessionId) {
            button.disabled = false;
            refreshDeviceFrame(data.session);
          }
        }
      };
    });
    const abis = Array.isArray(meta.abis) && meta.abis.length ? ` · ${meta.abis.join(',')}` : '';
    const splits = Number(meta.split_count || 1) > 1 ? ` (${meta.split_count} splits)` : '';
    el.apkBadge.textContent = `${meta.filename || 'Demo App'}${abis}${splits}`;
    el.dropzone.classList.add('is-hidden');
    state.lastAppHint = '容器已就绪 · 点击按钮录制实时流量';
    updateMacroUi(Array.isArray(data.ui_actions) ? data.ui_actions.length : 0);
    renderFlowList();
    renderInspector();
    if (live) {
      setTrialState('', '设备已启动', `${meta.package} · ${meta.activity}。${meta.capture_state === 'manual_har' ? '未接入网关流量；可另行导入授权 HAR。' : '仅显示网关观察到的授权请求。'}${state.canReplay ? '' : ' 未启用安装包留存，不能保存设备回放宏。'}`);
      refreshDeviceFrame(data.session);
    } else {
      setTrialState('', data.mode === 'demo' ? '演示数据' : 'HAR 已导入', '请选择要合成的请求。');
    }
    openSocket(data.session);
  }

  function openSocket(sid) {
    if (state.ws) {
      try { state.ws.close(); } catch (_err) {}
    }
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${location.host}/app-studio/session/${encodeURIComponent(sid)}/ws`);
    state.ws = ws;
    ws.onmessage = (ev) => {
      if (state.sessionId !== sid) return;
      const msg = JSON.parse(ev.data || '{}');
      if (msg.type === 'snapshot' && msg.data) {
        state.entries = msg.data.entries || [];
        state.recording = Boolean(msg.data.recording);
        if (Array.isArray(msg.data.ui_actions)) updateMacroUi(msg.data.ui_actions.length);
        renderFlowList();
      } else if (msg.type === 'flow' && msg.data) {
        appendFlowEntry(msg.data);
      } else if (msg.type === 'macro_step' && msg.data) {
        updateMacroUi(msg.data.macro_count);
      } else if (msg.type === 'state' && msg.data) {
        state.recording = Boolean(msg.data.recording);
        updateIslandAndDock();
      } else if (msg.type === 'cleared') {
        state.entries = [];
        state.checkedIds.clear();
        state.activeFlowId = null;
        if (msg.data && typeof msg.data.macro_count === 'number') updateMacroUi(msg.data.macro_count);
        renderFlowList();
        renderInspector();
      }
    };
  }

  async function refreshDeviceFrame(sid) {
    if (state.sessionId !== sid || state.mode !== 'apk_sandbox') return;
    if (state.frameBusy === sid) { state.framePending = true; return; }
    state.frameBusy = sid;
    el.refreshFrame.disabled = true;
    try {
      do {
        state.framePending = false;
        const response = await fetch(`/app-studio/session/${encodeURIComponent(sid)}/frame`, {cache: 'no-store'});
        if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || `HTTP ${response.status}`);
        const blob = await response.blob();
        if (state.sessionId !== sid) return;
        const previous = state.frameUrl;
        state.frameUrl = URL.createObjectURL(blob);
        el.frame.src = state.frameUrl;
        if (previous) URL.revokeObjectURL(previous);
      } while (state.framePending);
    } catch (err) {
      if (state.sessionId === sid) {
        el.frame.removeAttribute('src');
        setTrialState('fail', '未取得设备画面', err.message);
      }
    } finally {
      if (state.frameBusy === sid) { state.frameBusy = null; el.refreshFrame.disabled = false; }
    }
  }

  async function releaseDevice() {
    if (state.mode !== 'apk_sandbox' || !state.sessionId) return;
    const sid = state.sessionId;
    await apiJson(`/app-studio/session/${encodeURIComponent(sid)}/close`, {method: 'POST'});
    state.sessionId = state.mode = null;
    state.mounted = false;
    state.frameBusy = null;
    state.framePending = false;
    if (state.frameUrl) URL.revokeObjectURL(state.frameUrl);
    state.frameUrl = null;
    el.frame.removeAttribute('src');
    el.frame.hidden = el.refreshFrame.hidden = el.closeDevice.hidden = $('#as-receipt-field').hidden = true;
    $('#as-presets').open = false;
    document.querySelectorAll('#as-presets button').forEach((button) => { button.hidden = true; });
    state.ws?.close();
    state.entries = []; state.synthesized = null; state.activeFlowId = null; state.checkedIds.clear();
    el.pipelineCards.replaceChildren(); updateMacroUi(0); renderFlowList(); renderInspector();
    el.trialBtn.disabled = el.saveBtn.disabled = true;
    el.dropzone.classList.remove('is-hidden');
    el.apkBadge.textContent = '未连接设备';
    setTrialState('', '设备已释放', '本会话安装的应用已卸载。');
  }

  async function launchDemoSession() {
    await releaseDevice();
    const res = await apiJson('/app-studio/session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: 'demo' }),
    });
    applySessionPayload(res);
  }

  const deviceUploadErrors = new Map([
    ['sandbox_offline', '隔离设备不可用'],
    ['device_busy', '隔离设备被占用'],
    ['device_denied', '设备操作未获授权'],
    ['device_mismatch', '设备未确认应用启动'],
  ]);

  async function uploadArtifactFile(file) {
    if (!file || el.apkInput.dataset.qdBusy === '1') return;
    el.apkInput.dataset.qdBusy = '1';
    el.uploadTrigger.disabled = true;
    el.uploadTrigger.setAttribute('aria-busy', 'true');
    const origTriggerText = el.uploadTrigger.textContent;
    el.uploadTrigger.textContent = '校验安装包中…';
    let phase = 'release';
    try {
      const name = String(file.name || '').toLowerCase();
      await releaseDevice();
      el.uploadTrigger.textContent = '正在导入…';
      if (name.endsWith('.har') || name.endsWith('.json')) {
        phase = 'har';
        const parsed = JSON.parse((await file.text()).replace(/^\ufeff/, ''));
        const res = await apiJson('/app-studio/session', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode: 'har', har: parsed }),
        });
        applySessionPayload(res);
        return;
      }
      phase = 'apk';
      if (file.size > Number(document.body.dataset.maxApkMb) * 1024 * 1024) {
        setTrialState('fail', '安装包未通过预检', '安装包超过站点大小限制');
        return;
      }
      el.uploadTrigger.textContent = '正在上传、安装并验证启动…';
      const res = await apiJson(`/app-studio/apk?filename=${encodeURIComponent(file.name)}`, {
        method: 'POST', headers: {'Content-Type': 'application/octet-stream'}, body: file,
      });
      applySessionPayload(res);
    } catch (err) {
      if (phase === 'release') setTrialState('fail', '原设备未释放', err.message);
      else if (phase === 'har') setTrialState('fail', 'HAR 导入失败', err.message);
      else if (deviceUploadErrors.has(err.code)) {
        setTrialState('fail', deviceUploadErrors.get(err.code), `安装包已通过结构预检，未确认应用启动。\n${err.message}`);
      } else {
        setTrialState('fail', err.code === 'apk_preflight_failed' ? '安装包未通过预检' : '安装包导入失败', err.message);
      }
    } finally {
      el.apkInput.dataset.qdBusy = '0';
      el.uploadTrigger.disabled = false;
      el.uploadTrigger.removeAttribute('aria-busy');
      el.apkInput.value = '';
      el.uploadTrigger.textContent = origTriggerText;
    }
  }

  async function triggerPhoneAction(action, nx = null, ny = null) {
    if (!state.sessionId) return;
    if (action === 'tap_checkin') {
      state.points += 15;
      state.streak += 1;
      state.lastAppHint = '已触发每日签到 POST /v2/checkin/daily';
    } else if (action === 'tap_graphql') {
      state.points += 20;
      state.lastAppHint = '已触发 GraphQL Mutation ClaimDailyBonus';
    } else {
      state.lastAppHint = '已触发 OAuth2 Token 刷新请求';
    }
    const payload = { action };
    if (typeof nx === 'number' && typeof ny === 'number') {
      payload.nx = nx;
      payload.ny = ny;
    }
    const res = await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (typeof res.macro_count === 'number') updateMacroUi(res.macro_count);
    if (res.entry) appendFlowEntry(res.entry);
  }

  async function recordUiEvent(payload) {
    if (!state.sessionId) return;
    const sid = state.sessionId;
    const res = await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'ui_event', ...payload }),
    });
    if (state.sessionId !== sid) return;
    if (typeof res.macro_count === 'number') updateMacroUi(res.macro_count);
    if (state.mode === 'apk_sandbox') await refreshDeviceFrame(sid);
  }

  function renderPipelineCards(result) {
    el.pipelineCards.textContent = '';
    (result.steps_ui || []).forEach((s) => {
      const card = document.createElement('div');
      card.className = 'as-step-card';
      const top = document.createElement('div');
      top.className = 'as-step-top';
      const title = document.createElement('span');
      title.className = 'as-title';
      title.textContent = `Step ${s.step} · ${s.label}${s.stage ? ` (${s.stage})` : ''}`;
      const m = document.createElement('span');
      m.className = 'as-method as-mono as-m-post';
      m.textContent = s.method;
      top.append(title, m);

      const urlLine = document.createElement('div');
      urlLine.className = 'as-step-meta as-mono';
      urlLine.textContent = s.url;

      const chips = document.createElement('div');
      chips.className = 'as-var-chips';
      (s.dynamic_vars || []).forEach((v) => {
        const chip = document.createElement('span');
        chip.className = 'as-var-chip as-mono';
        chip.textContent = `动态参数: ${v}`;
        chips.appendChild(chip);
      });
      (s.extracts || []).forEach((ex) => {
        const chip = document.createElement('span');
        chip.className = 'as-var-chip as-mono';
        chip.textContent = `提取变量: ${ex}`;
        chips.appendChild(chip);
      });
      card.append(top, urlLine, chips);
      el.pipelineCards.appendChild(card);
    });
  }

  function setTrialState(kind, statusText, logText) {
    el.trialBox.classList.remove('is-pass', 'is-fail');
    if (kind === 'pass') el.trialBox.classList.add('is-pass');
    if (kind === 'fail') el.trialBox.classList.add('is-fail');
    el.trialStatus.textContent = statusText;
    el.trialLog.textContent = logText;
  }

  async function runProtocolTrial(tplSteps, label) {
    if (el.trialBtn.dataset.qdBusy === '1') return;
    el.trialBtn.dataset.qdBusy = '1';
    el.trialBtn.disabled = true;
    el.trialBtn.setAttribute('aria-busy', 'true');
    setTrialState('', `${label} · 签名校验中`, '1/2 构造动态参数与签名头...');
    const phaseTimer = setTimeout(() => {
      setTrialState('', `${label} · 协议执行中`, '2/2 通过异步 HTTP/GraphQL 引擎验证回执...');
    }, 110);
    try {
      const res = await fetch('/tpl/run?format=json', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-QD-Editor': '1' },
        body: JSON.stringify({ tpl: tplSteps, env: { variables: {}, session: [] } }),
      });
      const data = await res.json();
      const ok = Boolean(data.success ?? data.ok);
      const stepSummary = (data.steps || [])
        .map((st, i) => `#${st.step || i + 1} -> ${String(st.outcome || (st.ok ? 'passed' : 'failed')).toUpperCase()}`)
        .join(' | ');
      setTrialState(ok ? 'pass' : 'fail', ok ? 'PASS' : 'FAILED', `${data.message || ''}${stepSummary ? `\n${stepSummary}` : ''}`);
    } catch (err) {
      setTrialState('fail', 'ERROR', String(err.message || err));
    } finally {
      clearTimeout(phaseTimer);
      el.trialBtn.dataset.qdBusy = '0';
      el.trialBtn.disabled = !state.synthesized;
      el.trialBtn.removeAttribute('aria-busy');
    }
  }

  /* 60/120fps Interactive Device Canvas & Touch Ripple Loop */
  function drawPhoneFrame(now) {
    const canvas = el.canvas;
    const rect = canvas.getBoundingClientRect();
    if (rect.width > 0 && rect.height > 0) {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const targetW = Math.round(rect.width * dpr);
      const targetH = Math.round(rect.height * dpr);
      if (canvas.width !== targetW || canvas.height !== targetH) {
        canvas.width = targetW;
        canvas.height = targetH;
      }
      const ctx = canvas.getContext('2d');
      ctx.save();
      ctx.scale(dpr, dpr);
      const w = rect.width;
      const h = rect.height;

      const bgGrad = ctx.createLinearGradient(0, 0, 0, h);
      bgGrad.addColorStop(0, '#13131a');
      bgGrad.addColorStop(1, '#09090d');
      ctx.fillStyle = bgGrad;
      ctx.fillRect(0, 0, w, h);

      ctx.fillStyle = '#e4e4e7';
      ctx.font = '600 13px Inter, sans-serif';
      ctx.fillText('DailyCheckin · Debuggable', 16, 62);
      ctx.fillStyle = '#a1a1aa';
      ctx.font = '11px "JetBrains Mono", monospace';
      ctx.fillText(`Account: ${state.clipText.slice(0, 24)}`, 16, 82);

      // Points balance card
      ctx.fillStyle = 'rgba(99, 102, 241, 0.14)';
      ctx.strokeStyle = 'rgba(99, 102, 241, 0.4)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect(14, 100, w - 28, 92, 14);
      ctx.fill();
      ctx.stroke();

      ctx.fillStyle = '#a5b4fc';
      ctx.font = '600 11px Inter, sans-serif';
      ctx.fillText('当前积分余额', 28, 126);
      ctx.fillStyle = '#ffffff';
      ctx.font = '700 28px "JetBrains Mono", monospace';
      ctx.fillText(`${state.points}`, 28, 160);
      ctx.fillStyle = '#10b981';
      ctx.font = '600 11px Inter, sans-serif';
      ctx.fillText(`连续签到 ${state.streak} 天 · SSRF Guard Active`, 28, 180);

      const buttons = [
        { action: 'tap_login', label: '刷新 OAuth2 Token', sub: 'POST /oauth2/token', y: 214, fill: 'rgba(255,255,255,0.06)', stroke: 'rgba(255,255,255,0.14)' },
        { action: 'tap_checkin', label: '立即每日签到 (+15)', sub: 'POST /v2/checkin/daily', y: 280, fill: '#6366f1', stroke: '#818cf8' },
        { action: 'tap_graphql', label: 'GraphQL 额外奖励 (+20)', sub: 'POST /graphql', y: 346, fill: 'rgba(139,92,246,0.22)', stroke: 'rgba(139,92,246,0.5)' },
      ];
      state.hitboxes = [];
      buttons.forEach((b) => {
        const bx = 14;
        const bw = w - 28;
        const bh = 52;
        ctx.fillStyle = b.fill;
        ctx.strokeStyle = b.stroke;
        ctx.beginPath();
        ctx.roundRect(bx, b.y, bw, bh, 12);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = '#ffffff';
        ctx.font = '600 13px Inter, sans-serif';
        ctx.fillText(b.label, bx + 14, b.y + 23);
        ctx.fillStyle = 'rgba(228,228,231,0.72)';
        ctx.font = '10px "JetBrains Mono", monospace';
        ctx.fillText(b.sub, bx + 14, b.y + 40);
        state.hitboxes.push({ ...b, x: bx, w: bw, h: bh });
      });

      ctx.fillStyle = '#a1a1aa';
      ctx.font = '11px Inter, sans-serif';
      ctx.fillText(state.lastAppHint, 16, h - 24);

      state.trails = state.trails.filter((pt) => now - pt.t < 260);
      if (state.trails.length > 1) {
        ctx.strokeStyle = 'rgba(255, 255, 255, 0.35)';
        ctx.lineWidth = 3;
        ctx.lineCap = 'round';
        ctx.beginPath();
        state.trails.forEach((pt, idx) => (idx === 0 ? ctx.moveTo(pt.x, pt.y) : ctx.lineTo(pt.x, pt.y)));
        ctx.stroke();
      }

      state.ripples = state.ripples.filter((r) => now - r.t < 420);
      state.ripples.forEach((r) => {
        const p = (now - r.t) / 420;
        ctx.strokeStyle = `rgba(255, 255, 255, ${(1 - p) * 0.65})`;
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(r.x, r.y, 6 + p * 34, 0, Math.PI * 2);
        ctx.stroke();
      });

      ctx.restore();
    }
    requestAnimationFrame(drawPhoneFrame);
  }
  requestAnimationFrame(drawPhoneFrame);

  /* Event Bindings */
  const demoClick = () => launchDemoSession().catch((err) => setTrialState('fail', '演示未启动', err.message));
  el.demoBtn.addEventListener('click', demoClick);
  el.dropDemo.addEventListener('click', demoClick);
  el.closeDevice.addEventListener('click', () => releaseDevice().catch((err) => setTrialState('fail', '释放失败', err.message)));
  el.refreshFrame.addEventListener('click', () => refreshDeviceFrame(state.sessionId));
  window.addEventListener('pagehide', () => {
    if (state.mode === 'apk_sandbox' && state.sessionId) fetch(`/app-studio/session/${encodeURIComponent(state.sessionId)}/close`, {method:'POST',headers:{'X-QD-Studio':'1'},keepalive:true}).catch(() => {});
  });
  el.uploadTrigger.addEventListener('click', () => el.apkInput.click());
  el.dropPick.addEventListener('click', () => el.apkInput.click());
  el.apkInput.addEventListener('change', (ev) => uploadArtifactFile(ev.target.files?.[0]));

  el.chassis.addEventListener('dragover', (ev) => { ev.preventDefault(); el.chassis.classList.add('is-dragover'); });
  el.chassis.addEventListener('dragleave', () => el.chassis.classList.remove('is-dragover'));
  el.chassis.addEventListener('drop', (ev) => {
    ev.preventDefault();
    el.chassis.classList.remove('is-dragover');
    uploadArtifactFile(ev.dataTransfer?.files?.[0]);
  });

  // Map only the displayed PNG, excluding letterboxing, to Android coordinates.
  function imagePoint(event) {
    if (!el.frame.naturalWidth || !el.frame.naturalHeight || !el.frame.hasAttribute('src')) return null;
    const rect = el.frame.getBoundingClientRect();
    const scale = Math.min(rect.width / el.frame.naturalWidth, rect.height / el.frame.naturalHeight);
    const w = el.frame.naturalWidth * scale, h = el.frame.naturalHeight * scale;
    const nx = (event.clientX - rect.left - (rect.width - w) / 2) / w;
    const ny = (event.clientY - rect.top - (rect.height - h) / 2) / h;
    return nx >= 0 && nx <= 1 && ny >= 0 && ny <= 1 ? {nx, ny} : null;
  }
  let devicePress = null;
  el.frame.addEventListener('pointerdown', (ev) => {
    const p = imagePoint(ev);
    if (!p || !ev.isPrimary || ev.button !== 0) return;
    el.frame.setPointerCapture(ev.pointerId);
    devicePress = {...p, x:ev.clientX, y:ev.clientY, id:ev.pointerId, at:performance.now(), sid:state.sessionId};
  });
  el.frame.addEventListener('pointercancel', () => { devicePress = null; });
  el.frame.addEventListener('pointerup', (ev) => {
    const a = devicePress, b = imagePoint(ev);
    devicePress = null;
    if (!a || !b || a.sid !== state.sessionId || a.id !== ev.pointerId) return;
    const step = Math.hypot(ev.clientX-a.x, ev.clientY-a.y) < 16 ? {event_type:'tap'} :
      {event_type:'swipe', nx2:b.nx, ny2:b.ny, duration_ms:Math.min(5000, Math.max(80, Math.round(performance.now()-a.at)))};
    recordUiEvent({...step, nx:a.nx, ny:a.ny}).catch((err) => setTrialState('fail', '设备动作失败', err.message));
  });

  el.canvas.addEventListener('pointerdown', (ev) => {
    const r = el.canvas.getBoundingClientRect();
    const x = ev.clientX - r.left;
    const y = ev.clientY - r.top;
    state.draggingPointer = true;
    state.pointerStart = { x, y, w: r.width || 1, h: r.height || 1, t: performance.now() };
    state.ripples.push({ x, y, t: performance.now() });
    state.trails.push({ x, y, t: performance.now() });
  });
  el.canvas.addEventListener('pointermove', (ev) => {
    if (!state.draggingPointer) return;
    const r = el.canvas.getBoundingClientRect();
    state.trails.push({ x: ev.clientX - r.left, y: ev.clientY - r.top, t: performance.now() });
  });
  window.addEventListener('pointerup', (ev) => {
    if (!state.draggingPointer || !state.pointerStart) {
      state.draggingPointer = false;
      return;
    }
    const start = state.pointerStart;
    state.draggingPointer = false;
    state.pointerStart = null;
    if (!state.mounted) return;
    const r = el.canvas.getBoundingClientRect();
    const x = Math.min(Math.max(ev.clientX - r.left, 0), r.width || start.w);
    const y = Math.min(Math.max(ev.clientY - r.top, 0), r.height || start.h);
    const dist = Math.hypot(x - start.x, y - start.y);
    const clamp01 = (v) => Math.min(1, Math.max(0, v));
    const nx = clamp01(start.x / start.w);
    const ny = clamp01(start.y / start.h);
    if (dist >= 24) {
      const nx2 = clamp01(x / (r.width || start.w));
      const ny2 = clamp01(y / (r.height || start.h));
      const dur = Math.min(5000, Math.max(80, Math.round(performance.now() - start.t)));
      recordUiEvent({ event_type: 'swipe', nx, ny, nx2, ny2, duration_ms: dur, label: 'swipe' }).catch(() => {});
      return;
    }
    const hit = state.hitboxes.find((b) => start.x >= b.x && start.x <= b.x + b.w && start.y >= b.y && start.y <= b.y + b.h);
    if (hit) {
      triggerPhoneAction(hit.action, nx, ny).catch((err) => setTrialState('fail', '动作失败', err.message));
    } else {
      recordUiEvent({ event_type: 'tap', nx, ny, label: 'screen_tap' }).catch(() => {});
    }
  });

  el.recBtn.addEventListener('click', async () => {
    if (!state.sessionId) return;
    const res = await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'record_toggle' }),
    });
    state.recording = Boolean(res.recording);
    updateIslandAndDock();
  });

  el.clearBtn.addEventListener('click', async () => {
    if (!state.sessionId) return;
    await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/action`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'clear_flows' }),
    });
    state.entries = [];
    state.checkedIds.clear();
    state.activeFlowId = null;
    updateMacroUi(0);
    renderFlowList();
    renderInspector();
  });

  el.backBtn.addEventListener('click', () => {
    state.lastAppHint = '已发送导航键: Back';
    recordUiEvent({ event_type: 'keyevent', key: 'BACK', label: 'Back' }).catch((err) => setTrialState('fail', '返回失败', err.message));
  });
  el.homeBtn.addEventListener('click', () => {
    state.lastAppHint = '已返回仿真桌面 Home';
    recordUiEvent({ event_type: 'keyevent', key: 'HOME', label: 'Home' }).catch(() => {});
  });
  el.clipBtn.addEventListener('click', () => { el.clipPop.hidden = !el.clipPop.hidden; });
  el.clipCancel.addEventListener('click', () => { el.clipPop.hidden = true; });
  el.clipSend.addEventListener('click', () => {
    if (el.clipInput.value.trim()) {
      state.clipText = el.clipInput.value.trim();
      recordUiEvent({ event_type: 'text', text: state.clipText, label: 'clipboard_input' }).catch(() => {});
    }
    el.clipPop.hidden = true;
    state.lastAppHint = `剪贴板已同步: ${state.clipText}`;
  });

  document.querySelectorAll('[data-kind]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.activeKind = btn.dataset.kind;
      document.querySelectorAll('[data-kind]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
      renderFlowList();
    });
  });

  el.aiOnly.addEventListener('click', () => {
    state.aiOnly = !state.aiOnly;
    el.aiOnly.setAttribute('aria-pressed', String(state.aiOnly));
    renderFlowList();
  });
  if (el.hintSort) {
    el.hintSort.addEventListener('click', () => {
      state.hintSort = !state.hintSort;
      el.hintSort.setAttribute('aria-pressed', String(state.hintSort));
      renderFlowList();
    });
  }
  el.search.addEventListener('input', () => { state.search = el.search.value; renderFlowList(); });

  document.querySelectorAll('[data-insp-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.inspTab = btn.dataset.inspTab;
      renderInspector();
    });
  });
  el.inspClose.addEventListener('click', () => {
    state.activeFlowId = null;
    el.inspector.classList.remove('is-open');
    renderFlowList();
  });

  el.synthBtn.addEventListener('click', async () => {
    if (!state.sessionId || el.synthBtn.dataset.qdBusy === '1') return;
    el.synthBtn.dataset.qdBusy = '1';
    el.synthBtn.disabled = true;
    el.synthBtn.setAttribute('aria-busy', 'true');
    const origSynthText = el.synthBtn.textContent;
    el.synthBtn.textContent = '1/2 识别认证与滚动参数…';
    const synthTimer = setTimeout(() => {
      el.synthBtn.textContent = '2/2 合成 QD 变量模板…';
    }, 120);
    try {
      const res = await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/synthesize`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entry_ids: [...state.checkedIds], sitename: el.sitename.value.trim() || 'App 签到模板' }),
      });
      state.synthesized = res;
      renderPipelineCards(res);
      el.trialBtn.disabled = false;
      el.saveBtn.disabled = false;
      setTrialState('', '已合成模板', `提取 ${(res.steps_ui || []).length} 个请求步骤，识别滚动凭证 ${(res.rolling_keys || []).join(', ') || '无'}`);
    } catch (err) {
      setTrialState('fail', '合成失败', err.message);
    } finally {
      clearTimeout(synthTimer);
      el.synthBtn.dataset.qdBusy = '0';
      el.synthBtn.disabled = false;
      el.synthBtn.removeAttribute('aria-busy');
      el.synthBtn.textContent = origSynthText;
    }
  });

  el.trialBtn.addEventListener('click', () => {
    if (state.synthesized) runProtocolTrial(state.synthesized.task_tpl, '纯协议试跑');
  });

  el.selfcheckBtn.addEventListener('click', () => {
    const selfcheckTpl = [{
      request: {
        method: 'POST',
        url: 'api://util/timestamp',
        headers: [{ name: 'X-QD-Nonce', value: '{{nonce(16)}}' }, { name: 'X-QD-Sig', value: "{{hmac_sha256('app_studio_demo', 'qd_secret')}}" }],
        cookies: [],
        data: '{"ts": "{{timestamp_ms()}}"}',
      },
      rule: {
        success_asserts: [{ re: '完整时间戳', from: 'content' }],
        failed_asserts: [],
        extract_variables: [{ name: '__log__', re: '"北京时间":\\s*"([^"]+)"', from: 'content' }],
        signin_receipt: true,
      },
    }];
    runProtocolTrial(selfcheckTpl, '签名原语本地验证');
  });

  el.saveBtn.addEventListener('click', async () => {
    if (!state.synthesized) return;
    try {
      const res = await apiJson('/har/save', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          har: state.synthesized.har,
          tpl: state.synthesized.task_tpl,
          setting: {
            sitename: el.sitename.value.trim() || state.synthesized.sitename,
            siteurl: state.synthesized.siteurl || '',
            note: 'Created via QD App Studio',
            interval: 86400,
          },
        }),
      });
      setTrialState('pass', 'SAVED', `模板已加密入库 (ID: ${res.id})，可在 /my/ 中新建定时任务。`);
    } catch (err) {
      setTrialState('fail', 'SAVE_ERR', err.message);
    }
  });

  el.saveMacroBtn.addEventListener('click', () => saveMacro({
    sitename: el.sitename.value.trim() || 'App UI 兜底任务',
    expected_text: el.receiptText.value.trim(),
  }));

  async function saveMacro(payload) {
    if (!state.sessionId) return;
    try {
      const res = await apiJson(`/app-studio/session/${encodeURIComponent(state.sessionId)}/save-macro`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      setTrialState('pass', 'SAVED', `UI 兜底宏已加密入库 (ID: ${res.id}, 共 ${res.step_count} 步 · 按需唤醒/用完销毁)。`);
    } catch (err) {
      setTrialState('fail', 'MACRO_ERR', err.message);
    }
  }

  function wireSplitter(splitter, side) {
    splitter.addEventListener('dblclick', () => {
      if (side === 'left') state.leftW = 368;
      else state.rightW = 440;
      syncLayoutVars();
    });
    splitter.addEventListener('pointerdown', (ev) => {
      ev.preventDefault();
      const startX = ev.clientX;
      const startW = side === 'left' ? state.leftW : state.rightW;
      splitter.classList.add('is-dragging');
      const onMove = (mEv) => {
        const dx = mEv.clientX - startX;
        if (side === 'left') state.leftW = Math.min(420, Math.max(340, startW + dx));
        else state.rightW = Math.min(560, Math.max(320, startW - dx));
        syncLayoutVars();
      };
      const onUp = () => {
        splitter.classList.remove('is-dragging');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
    });
  }
  wireSplitter(el.splitLeft, 'left');
  wireSplitter(el.splitRight, 'right');
})();
