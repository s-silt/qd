// 通过 chrome.storage 保存
function saveOptions() {
    var tgurl = document.getElementById('tgurl').value;
    //console.log(tgurl,typeof tgurl);
    chrome.storage.sync.set({
        targeturl: tgurl,
    }, () => {
        // 更新状态文本
        var status = document.getElementById('status');
        status.textContent = '已保存';
        // 隐藏状态文本
        setTimeout(() => {
            status.textContent = '';
        }, 500);
    })
}
function resetOptions() {
    chrome.storage.sync.remove('targeturl',() => {
        var status = document.getElementById('status');
        status.textContent = '已重置';
        setTimeout(() => {
            status.textContent = '';
        }, 500);
    })
}
// 加载数据
function loadOptions() {
    chrome.storage.sync.get(
        'targeturl',(items) => {
        document.getElementById('tgurl').value = (items.targeturl||"192.168.0.111");//console.log(items.targeturl,typeof items.targeturl);
    });
    if (chrome.storage.local) {
        chrome.storage.local.get(['autoSyncEnabled', 'syncToken', 'syncDomains', 'syncStatus'], (cfg) => {
            var chk = document.getElementById('autoSyncEnabled');
            var tok = document.getElementById('syncToken');
            var dom = document.getElementById('syncDomains');
            if (chk) chk.checked = Boolean(cfg.autoSyncEnabled);
            if (tok) tok.value = cfg.syncToken || '';
            if (dom) dom.value = cfg.syncDomains || '';
            document.getElementById('syncStatus').textContent = cfg.syncStatus || '';
        });
    }
}
function saveSyncOptions() {
    const status = document.getElementById('syncStatus');
    if (!document.getElementById('autoSyncEnabled').checked) {
        chrome.storage.local.set({autoSyncEnabled: false, syncStatus: ''}, () => { status.textContent = '已关闭同步'; });
        return;
    }
    const target = document.getElementById('tgurl').value.trim().split(/[\s,]+/)[0];
    let syncOrigin;
    try {
        const url = new URL(target.includes('://') ? target : `http://${target}`);
        if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname))) throw Error();
        syncOrigin = url.origin;
    } catch (_) { status.textContent = '请使用 HTTPS 或本机回环 QD 地址'; return; }
    const seen = new Set();
    for (const line of document.getElementById('syncDomains').value.split(/[\r\n,]+/).map(s => s.trim()).filter(Boolean)) {
        const [host, id, extra] = line.toLowerCase().split(/\s+/);
        if (!/^[a-z0-9.-]+$/.test(host) || seen.has(host) || extra || (id && (!/^\d+$/.test(id) || !Number.isSafeInteger(+id) || +id <= 0))) {
            status.textContent = '每行填写一个唯一主机名及可选的正整数任务 ID'; return;
        }
        seen.add(host);
    }
    chrome.storage.local.set({
        syncOrigin,
        autoSyncEnabled: Boolean(document.getElementById('autoSyncEnabled').checked),
        syncToken: document.getElementById('syncToken').value.trim(),
        syncDomains: document.getElementById('syncDomains').value.trim(),
    }, () => {
        var st = document.getElementById('syncStatus');
        if (st) {
            st.textContent = '同步配置已保存';
            setTimeout(() => { st.textContent = ''; }, 800);
        }
    });
}
document.addEventListener('DOMContentLoaded', loadOptions);
document.getElementById('save').addEventListener('click', saveOptions);
document.getElementById('reset').addEventListener('click', resetOptions);
if (document.getElementById('saveSync')) {
    document.getElementById('saveSync').addEventListener('click', saveSyncOptions);
}