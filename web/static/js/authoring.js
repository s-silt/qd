(() => {
  'use strict';

  const byId = (id) => document.getElementById(id);
  const form = byId('author-form');
  const fileInput = byId('author-file');
  const submit = form.querySelector('button[type="submit"]');
  const status = byId('author-status');
  const error = byId('author-error');
  const preview = byId('author-draft');
  let draft;

  function showDraft(result) {
    draft = result;
    byId('author-summary').textContent = result.summary;
    const warnings = byId('author-warnings');
    warnings.replaceChildren(...result.warnings.map((message) => {
      const item = document.createElement('li');
      item.textContent = message;
      return item;
    }));
    warnings.hidden = warnings.childElementCount === 0;

    const bindings = Array.isArray(result.bindings) ? result.bindings : [];
    byId('author-steps').replaceChildren(...result.steps.map((step, offset) => {
      const item = document.createElement('li');
      const request = document.createElement('code');
      request.textContent = step.request.method + ' ' + step.request.url;
      const rules = document.createElement('small');
      const count = step.rule.success_asserts.filter((condition) => condition.re !== '(?!)').length;
      rules.textContent = count ? ('响应判定 ' + count + ' 项') : '缺少可确认的响应判定';
      item.append(request, rules);
      for (const binding of bindings.filter((entry) => entry.target_step === offset + 1)) {
        const flow = document.createElement('small');
        flow.textContent = '自动传值 · 从第 ' + binding.source_step + ' 步响应读取 ' + binding.field;
        item.append(flow);
      }
      return item;
    }));
    byId('author-json').textContent = JSON.stringify(result.steps, null, 2);
    preview.hidden = false;
    byId('author-draft-title').focus();
  }

  function scopedHar(entries, site) {
    const origin = new URL(site).origin;
    const selected = [];
    for (const entry of entries) {
      const request = entry?.request;
      const response = entry?.response;
      if (!response || typeof request?.method !== 'string' || !/^(GET|POST)$/i.test(request.method)) continue;
      let url;
      try {
        url = new URL(request.url);
      } catch {
        continue;
      }
      if (url.origin !== origin || url.username || url.password) continue;
      const mime = String(response.content?.mimeType || '');
      if (/^(image|audio|video|font)\//i.test(mime)) continue;
      if (!/json/i.test(mime) && /\.(css|m?js|map|woff2?|ttf|png|jpe?g|gif|svg|webp|ico)$/i.test(url.pathname)) continue;
      // The draft builder needs header names and cookie presence, never their values.
      const headers = Array.isArray(request.headers)
        ? request.headers.map((header) => ({ name: header?.name })) : [];
      const cookies = request.cookies?.length ? [{}] : [];
      const responseHeaders = Array.isArray(response.headers)
        ? response.headers.filter((header) => /^(server|cf-mitigated|cf-chl-bypass|x-vercel-mitigated|x-waf-event)$/i.test(header?.name))
        : [];
      selected.push({
        _resourceType: entry._resourceType,
        request: { url: request.url, method: request.method, postData: request.postData, headers, cookies },
        response: { status: response.status, headers: responseHeaders, content: response.content },
      });
    }
    if (!selected.length) throw new Error('未找到同源请求，请核对签到接口的网址和端口。');
    return { log: { entries: selected } };
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const file = fileInput.files[0];
    const limit = Number(form.dataset.limit);
    error.textContent = '';
    status.textContent = '';
    draft = undefined;
    preview.hidden = true;
    if (!file || file.size > 50 * 1024 * 1024) {
      error.textContent = '请选择不超过 50 MB 的 HAR。';
      fileInput.focus();
      return;
    }
    submit.disabled = true;
    form.setAttribute('aria-busy', 'true');
    status.textContent = '正在分析签到记录…';
    try {
      let har;
      try {
        har = JSON.parse((await file.text()).replace(/^\ufeff/, ''));
      } catch (_) {
        throw new Error('读取失败。请选择 JSON 格式的 HAR。');
      }
      if (!Array.isArray(har?.log?.entries)) throw new Error('文件缺少 HAR 请求列表。');
      const site = byId('author-site').value.trim();
      const scoped = scopedHar(har.log.entries, site);
      const body = JSON.stringify({ har: scoped, site });
      if (new Blob([body]).size > limit) throw new Error('文件过大，请只保留这次签到的请求。');
      const response = await fetch('/ai-workbench/author', {
        method: 'POST',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json', 'X-QD-Workbench': '1' },
        body,
      });
      if (response.redirected || response.status === 403) throw new Error('请重新登录 QD 后再分析。');
      if (response.status === 413) throw new Error('文件过大，请只保留这次签到的请求。');
      const result = await response.json().catch(() => ({}));
      if (!response.ok || !Array.isArray(result.steps) || !result.steps.length) {
        throw new Error(result.error || '这次没有生成草稿，请检查 HAR 后重试。');
      }
      showDraft(result);
      status.textContent = `共 ${har.log.entries.length} 条记录，已分析 ${scoped.log.entries.length} 条同源请求。请审核草稿后试跑。`;
    } catch (failure) {
      status.textContent = '';
      error.textContent = failure.message;
    } finally {
      form.removeAttribute('aria-busy');
      submit.disabled = false;
    }
  });

  byId('author-edit').addEventListener('click', () => {
    if (!draft) return;
    try {
      sessionStorage.setItem('qd-authoring-draft', JSON.stringify({
        owner: String(form.dataset.owner), site: draft.site, steps: draft.steps,
        bindings: draft.bindings,
      }));
      window.location.assign('/har/edit?workbench=1');
    } catch (_) {
      error.textContent = '浏览器未允许暂存草稿。请下载草稿，再到模板编辑器上传。';
    }
  });

  byId('author-download').addEventListener('click', () => {
    if (!draft) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(draft.steps, null, 2)], { type: 'application/json' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'qd-signin-draft.har';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
})();
