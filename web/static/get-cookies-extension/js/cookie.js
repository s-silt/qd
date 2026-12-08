function enableCookieImport() {
    if (document.body.getAttribute('get-cookie') === 'true') return;
    document.body.setAttribute('get-cookie', 'true');
    window.postMessage({info: 'get-cookieModReady'}, location.origin);
    window.addEventListener('click', event => {
        const button = event.target.closest?.('[data-toggle="get-cookie"]');
        if (!event.isTrusted || !button) return;
        let site;
        try { site = new URL(button.dataset.site); } catch (_) { return; }
        if (!['https:', 'http:'].includes(site.protocol) ||
            !window.confirm(`允许将 ${site.origin} 对该网址有效的 Cookie 发送给 ${location.origin}？`)) return;
        const port = chrome.runtime.connect({name: 'get_cookie'});
        port.onMessage.addListener(data => {
            window.postMessage({info: 'cookieRaw', data}, location.origin);
            port.disconnect();
        });
        port.postMessage({do: 'get_cookie', site: site.href});
    });
}
if (document.readyState === 'complete') enableCookieImport();
else window.addEventListener('load', enableCookieImport, {once: true});
