const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const vm = require('node:vm');
const source = readFileSync(join(__dirname, '../web/static/get-cookies-extension/service_worker.js'), 'utf8');

// Chrome's domain query includes descendants. Feed the actual event handler that superset.
test('only sends the bound profile, site and store to the pinned QD origin', async () => {
    const sent = [], reads = [];
    const site = 'login.example.test';
    const cfg = {autoSyncEnabled: true, syncDomains: `${site} 17`, syncToken: 'fixture', syncOrigin: 'https://qd.example.test'};
    let target = cfg.syncOrigin, changed, timer;
    const event = {addListener() {}};
    const cookie = {name: 'sid', value: 'profile-A', path: '/', domain: site, storeId: '0'};
    let jar = [cookie, {...cookie, domain: `child.${site}`, value: 'different-site'}, {...cookie, partitionKey: {topLevelSite: 'https://elsewhere.test'}}];
    const chrome = {
        storage: {local: {get: async () => cfg, set: async () => {}}, sync: {get: async () => ({targeturl: target})}},
        tabs: {onUpdated: event}, runtime: {onConnect: event},
        cookies: {onChanged: {addListener(fn) { changed = fn; }}, getAll: async query => { reads.push({...query}); return jar; }}
    };
    vm.runInNewContext(source, {chrome, URL, console, setTimeout: fn => { timer = fn; return 1; }, clearTimeout() {},
        fetch: async (url, opts) => { sent.push({url, opts, body: JSON.parse(opts.body)}); return {ok: true}; }});
    async function trigger(c, removed = false) { timer = null; changed({cookie: c, removed}); if (timer) await timer(); }
    await trigger(cookie);
    assert.equal(sent[0].url, cfg.syncOrigin + '/api/session/sync');
    assert.equal(sent[0].opts.redirect, 'error');
    assert.equal(sent[0].body.task_id, 17);
    assert.deepEqual(sent[0].body.cookies.map(c => c.value), ['profile-A']);
    assert.deepEqual(reads[0], {domain: site, storeId: '0'});
    await trigger({...cookie, storeId: '1'});
    await trigger({...cookie, domain: `child.${site}`});
    cfg.syncDomains += `\n${site} 22`;
    await trigger(cookie);
    cfg.syncDomains = site;
    target = 'https://different-qd.test';
    await trigger(cookie);
    assert.equal(sent.length, 1);
    target = cfg.syncOrigin;
    jar = [];
    await trigger(cookie, true);
    assert.deepEqual(sent[1].body, {domain: site, cookies: [], cookie_snapshot: true});
});
