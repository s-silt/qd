(() => {
    const MAX_DEPTH = 4;
    const candidates = [];
    const seen = new Set();
    const selectors = ['button', 'a', '[role="button"]', 'input[type="submit"]', 'input[type="button"]'];
    function buildSelector(el) {
        const testid = el.getAttribute && el.getAttribute('data-testid');
        if (testid) return `[data-testid="${CSS.escape(testid)}"]`;
        if (el.id) return '#' + CSS.escape(el.id);
        const name = el.getAttribute && el.getAttribute('name');
        if (name && (el.tagName === 'INPUT' || el.tagName === 'BUTTON')) {
            return `${el.tagName.toLowerCase()}[name="${CSS.escape(name)}"]`;
        }
        // 兜底: nth-of-type 路径, 限制 4 层
        let cur = el;
        const parts = [];
        for (let depth = 0; depth < MAX_DEPTH && cur && cur.nodeType === 1 && cur.tagName !== 'HTML'; depth++) {
            const tag = cur.tagName.toLowerCase();
            let nth = 1;
            let sib = cur.previousElementSibling;
            while (sib) {
                if (sib.tagName === cur.tagName) nth++;
                sib = sib.previousElementSibling;
            }
            parts.unshift(`${tag}:nth-of-type(${nth})`);
            cur = cur.parentElement;
        }
        return parts.join(' > ');
    }
    for (const sel of selectors) {
        for (const el of document.querySelectorAll(sel)) {
            if (seen.has(el)) continue;
            seen.add(el);
            const rect = el.getBoundingClientRect();
            const visible = rect.width > 0 && rect.height > 0 &&
                window.getComputedStyle(el).visibility !== 'hidden' &&
                window.getComputedStyle(el).display !== 'none';
            if (!visible) continue;
            const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
            if (!text) continue;
            const path = buildSelector(el);
            // 标记 selector 稳定性, 让 UI 提示用户
            let quality = 'fragile';
            if (path.startsWith('[data-testid=')) quality = 'stable';
            else if (path.startsWith('#')) quality = 'stable';
            else if (path.includes('[name=')) quality = 'medium';
            candidates.push({
                text: text.slice(0, 100),
                tag: el.tagName.toLowerCase(),
                selector: path,
                quality: quality,
                href: el.tagName === 'A' ? (el.href || '') : '',
            });
        }
    }
    return candidates;
})
