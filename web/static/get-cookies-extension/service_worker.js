var listurlarr,format=function(a){
    var b = (a||"192.168.0.111");
    listurlarr=b.split(/[\s\n]/);
    console.log("init",listurlarr);
},urlcheck=function(a){
    for(var l in listurlarr){
        if(a && a.indexOf(listurlarr[l])>=0){
            console.log(true);
            return true
        }
    }
    return false
};
chrome.storage.sync.get('targeturl',function (a){
    format(a.targeturl);
});
chrome.storage.onChanged.addListener(function(changes, areaName){
    if(changes.hasOwnProperty("targeturl")){
        format(changes.targeturl.newValue);
        //console.log("true");
    }
});
//全局注册监听
chrome.runtime.onConnect.addListener((port) => {
  handlePort(port);
});
function handlePort(port) {
    console.assert(port.name == "get_cookie");
    console.log("onMessageAddListener:",port);
    port.onMessage.addListener(function(request) {
        console.log(request);
        if (request.do == "get_cookie") {
            //console.log(request);
            var option1 = {},option2 = {},tempurl;
            if (request.site) {
                option1["url"] = request.site;
                //处理成域名来查找第2次
                tempurl=new URL(request.site);
                option2["domain"] = tempurl.hostname;
            }
            console.log(option1,option2);
            const obj = {};
            const getCookies = (options) => new Promise(resolve => {
                chrome.cookies.getAll(options, resolve);
            });
            Promise.all([getCookies(option1), getCookies(option2)])
                .then(([cookies1, cookies2]) => {
                    const processCookie = cookie => obj[cookie.name] = cookie.value;
                    cookies1.forEach(processCookie);
                    cookies2.forEach(processCookie);
                    const result = Object.keys(obj).length === 0 
                        ? { error: "cookies值为空，请检查是否已登陆" }
                        : obj;
                    port.postMessage(result);
                    console.log(result);
                })
                .catch(error => {
                    console.error('Cookie获取失败:', error);
                    port.postMessage({ error: "获取cookies时发生错误" });
                });
        }
    });
};
chrome.tabs.onUpdated.addListener(function(tabId, changeInfo, tab) {//tab页面刷新注入脚本
    //console.log(tab);
    if (changeInfo.status === 'loading' && urlcheck(tab.url)) {
        console.log("tab:",tab);
        chrome.scripting.executeScript({target: {tabId: tab.id},files: ["js/cookie.js"]});
    }

});

// Tier 4: Opted-in silent Cookie sync to QD /api/session/sync
const syncTimers = new Map();

function normalizeQdOrigin(rawList) {
    const entries = String(rawList || "").split(/[\r\n\s,]+/).map((s) => s.trim()).filter(Boolean);
    if (!entries.length) return "";
    const first = entries[0];
    return /^https?:\/\//i.test(first) ? first.replace(/\/+$/, "") : `http://${first.replace(/\/+$/, "")}`;
}

function domainMatchesAllowlist(cookieDomain, allowRaw) {
    const cd = String(cookieDomain || "").replace(/^\./, "").toLowerCase();
    if (!cd) return false;
    const allow = String(allowRaw || "").split(/[\r\n,]+/).map((s) => s.trim().replace(/^\./, "").toLowerCase()).filter(Boolean);
    return allow.some((entry) => cd === entry || cd.endsWith(`.${entry}`));
}

function scheduleCookieSync(domain) {
    if (syncTimers.has(domain)) clearTimeout(syncTimers.get(domain));
    syncTimers.set(domain, setTimeout(() => {
        syncTimers.delete(domain);
        chrome.storage.local.get(["autoSyncEnabled", "syncToken", "syncDomains"], (cfg) => {
            if (!cfg.autoSyncEnabled || !cfg.syncToken || !domainMatchesAllowlist(domain, cfg.syncDomains)) return;
            const origin = normalizeQdOrigin(listurlarr && listurlarr.join("\n"));
            if (!origin) return;
            chrome.cookies.getAll({ domain }, (cookies) => {
                if (!cookies || !cookies.length) return;
                const payload = {
                    domain,
                    cookies: cookies.map((c) => ({
                        name: c.name,
                        value: c.value,
                        domain: c.domain,
                        path: c.path,
                        expires: c.expirationDate || null,
                        httpOnly: Boolean(c.httpOnly),
                        secure: Boolean(c.secure),
                    })),
                };
                fetch(`${origin}/api/session/sync`, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "Authorization": `Bearer ${cfg.syncToken}`,
                    },
                    body: JSON.stringify(payload),
                }).catch((err) => console.warn("QD silent sync error:", err));
            });
        });
    }, 1500));
}

chrome.cookies.onChanged.addListener((changeInfo) => {
    if (!changeInfo || !changeInfo.cookie || changeInfo.removed) return;
    const dom = String(changeInfo.cookie.domain || "").replace(/^\./, "").toLowerCase();
    if (dom) scheduleCookieSync(dom);
});