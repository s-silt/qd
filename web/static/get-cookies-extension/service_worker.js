function originOf(raw) {
    try {
        const url = new URL(raw.includes('://') ? raw : `http://${raw}`);
        if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url.origin;
    } catch (_) { /* Invalid configuration is not an origin. */ }
    return '';
}
async function trusted(origin) {
    const {targeturl} = await chrome.storage.sync.get('targeturl');
    return Boolean(origin && String(targeturl || '').split(/[\s,]+/).filter(Boolean).some(raw => originOf(raw) === origin));
}
chrome.tabs.onUpdated.addListener(async (id, change, tab) => {
    if (change.status === 'loading' && tab.url && await trusted(originOf(tab.url))) {
        await chrome.scripting.executeScript({target: {tabId: id}, files: ['js/cookie.js']});
    }
});
chrome.runtime.onConnect.addListener(port => {
    if (port.name !== 'get_cookie' || port.sender?.frameId !== 0) return;
    port.onMessage.addListener(async request => {
        if (request.do !== 'get_cookie' || !await trusted(port.sender.origin)) return;
        try {
            const site = new URL(request.site);
            if (!['https:', 'http:'].includes(site.protocol)) throw Error();
            const cookies = await chrome.cookies.getAll({url: site.href});
            const result = Object.fromEntries(cookies.filter(c => !c.partitionKey).map(c => [c.name, c.value]));
            port.postMessage(Object.keys(result).length ? result : {error: '此网址没有 Cookie'});
        } catch (_) { port.postMessage({error: '无法读取该网址的 Cookie'}); }
    });
});

const timers = new Map();
chrome.cookies.onChanged.addListener(({cookie}) => {
    if (cookie.partitionKey || cookie.storeId !== '0') return;
    const domain = cookie.domain.replace(/^\./, '').toLowerCase();
    clearTimeout(timers.get(domain));
    timers.set(domain, setTimeout(async () => {
        timers.delete(domain);
        const cfg = await chrome.storage.local.get(['autoSyncEnabled', 'syncToken', 'syncDomains', 'syncOrigin']);
        if (!cfg.autoSyncEnabled || !cfg.syncToken || !await trusted(cfg.syncOrigin)) return;
        const lines = String(cfg.syncDomains || '').trim().toLowerCase().split(/[\r\n,]+/).map(line => line.trim().split(/\s+/));
        const matches = lines.filter(([host]) => host === domain);
        if (matches.length !== 1) return;
        const [, id] = matches[0];
        if (matches[0].length > 2 || (id && (!/^\d+$/.test(id) || !Number.isSafeInteger(+id) || +id <= 0))) return;
        const cookies = (await chrome.cookies.getAll({domain, storeId: cookie.storeId}))
            .filter(c => !c.partitionKey && c.domain.replace(/^\./, '').toLowerCase() === domain)
            .map(c => ({name: c.name, value: c.value, domain, path: c.path, secure: c.secure, httpOnly: c.httpOnly, expires: c.expirationDate}));
        const res = await fetch(`${cfg.syncOrigin}/api/session/sync`, {method: 'POST', redirect: 'error', credentials: 'omit',
            headers: {'Content-Type': 'application/json', Authorization: `Bearer ${cfg.syncToken}`},
            body: JSON.stringify({domain, cookies, cookie_snapshot: true, task_id: id ? Number(id) : undefined})});
        await chrome.storage.local.set({syncStatus: res.ok ? `${domain} 已同步` : `${domain} 同步失败 (${res.status})，请检查任务绑定或凭据`});
    }, 1500));
});
