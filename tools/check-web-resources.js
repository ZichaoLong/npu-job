// Run from a portal with the optional resource panels. Use a fresh tab and synthetic records.
async page => {
    const url = await page.evaluate(() => location.origin + '/index.html#accounts');
    const tab = await page.context().newPage();
    const check = (ok, message) => { if (!ok) throw Error(message); };
    const accounts = [
        {name:'alice', display_name:'研发组', cpu:1, active:true, read:2, partial:['io']},
        {name:'bob', display_name:'Team22', cpu:3, quota_state:'expired', scratch_warning:true},
        {name:'carol', cpu:0, quota_state:'near'},
        {name:'long-account-name', display_name:'<b>Label</b>' + '测'.repeat(48), cpu:2}
    ];
    let enabled = true, count = 0, mode = 'pending';
    try {
        await tab.route('**/api/resources', route => {
            count++;
            if (mode === 'pending') {
                mode = 'ok';
                return route.fulfill({status:202, json:{pending:true}});
            }
            if (mode === 'down') return route.fulfill({status:503, json:{error:'unavailable'}});
            const at = Date.now()/1000;
            const feed = {at, volumes:[{name:'main',total:120,free:60},
                {name:'extra',total:2.0822,free:2.0819,detail:true},
                {name:'low',total:500,free:10,detail:true}], times:{cpu:at, memory:at, io:at, devices:at-80}, accounts,
                stale:['devices','net'], pending_sources:['net'], active_window_seconds:10};
            if (enabled) {
                feed.display_name_label = '团队';
                feed.resource_columns = [
                    {key:'tasks',slot:'cpu',label:'线程',precision:0,scale:1,unit:'',source:'threads',pool:true},
                    {key:'tmp',slot:'storage',label:'缓存',precision:1,scale:1024,unit:'MiB',source:'scratch',warn:.85}
                ];
                feed.pool = {extras:{tasks:[6,90]}};
                feed.extra_sources = {guard:null,threads:{at}};
                accounts[0].extras = {tasks:[3,20],tmp:[.25,1]};
                accounts[1].extras = {tasks:[0,20],tmp:[.92,1]};
            }
            else feed.accounts = accounts.map(({name,cpu}) => ({name,cpu}));
            return route.fulfill({json:feed});
        });
        await tab.setViewportSize({width:1280, height:820});
        await tab.goto(url);
        const find = tab.locator('#find'), rows = tab.locator('#readings tbody tr');
        await tab.locator('.display-name').first().waitFor();
        check(count === 2, 'Pending recovery');
        const stamp = tab.locator('#sample-time');
        check((await stamp.innerText()).includes('TCP 待采样') && (await stamp.innerText()).includes('旧'), 'Source age');
        check((await rows.first().innerText()).includes('2.00*'), 'Partial I/O');
        check((await tab.locator('#filter-active').getAttribute('title')).includes('10 秒'), 'Activity window');
        check(await tab.locator('#active-count').innerText() === '1/4', 'Active count');
        await tab.locator('#active-only').check();
        check(!await tab.locator('#quota-notices').isVisible(), 'Only a link belongs on the account panel');
        check(!await tab.locator('.pool-detail').count(), 'Keep optional account metrics folded');
        await tab.locator('#storage-link').click();
        await tab.locator('#quota-summary').click();
        check(await rows.count() === 1 && (await rows.first().innerText()).includes('alice'), 'Activity independent of quota');
        const notice = await tab.locator('#quota-list').innerText();
        check((await tab.locator('#quota-summary').innerText()).includes('2 户') &&
            notice.includes('bob') && notice.includes('carol') && notice.includes('逾期') &&
            notice.includes('临时空间'), 'Unfiltered, deduplicated quota warnings');
        check((await tab.locator('#capacities > div').count()) === 2, 'Always show low free space');
        check(!(await tab.locator('#readings thead').innerText()).includes('缓存'),'Fold optional columns');
        await tab.locator('#notice-detail').click();
        check((await tab.locator('#capacities').innerText()).includes('2.08 / 2.08'), 'Capacity precision');
        await tab.locator('#panels a[href="#network"]').click();
        await tab.locator('#panels a[href="#network"][aria-current]').waitFor();
        check(!await tab.locator('#quota-notices').isVisible() && (await tab.locator('#capacities > div').count()) === 3,'Network only');
        await tab.locator('#panels a[href="#accounts"]').click();
        await tab.locator('#panels a[href="#accounts"][aria-current]').waitFor();
        await tab.locator('#show-detail').check();
        await tab.locator('#active-only').uncheck();
        check(await tab.locator('.display-name b').count() === 0, 'Markup in a display name');
        check(await rows.filter({hasText:'carol'}).locator('.display-name').innerText() === '—', 'Missing text');
        for (const id of ['accounts','storage','network']) {
            await tab.locator('#panels a[href="#' + id + '"]').click();
            await tab.locator('#panels a[href="#' + id + '"][aria-current]').waitFor();
            for (const [term, target] of [['研发','alice'],['tEAM22','bob'],['CAROL','carol']]) {
                await find.fill(term);
                check(await rows.count() === 1 && (await rows.first().innerText()).includes(target), id + ' search');
            }
            await find.fill('');
        }
        check(count === 2, 'Unnecessary request on panel switch');
        await tab.locator('#panels a[href="#accounts"]').click();
        await tab.locator('#panels a[href="#accounts"][aria-current]').waitFor();
        await tab.getByRole('button',{name:'团队'}).click();
        check(await rows.last().locator('.display-name').innerText() === '—', 'Missing name in sort');
        await tab.getByRole('button',{name:'CPU 核'}).click();
        const widths = [1280, 681, 680, 375, 320, 960];
        for (const width of widths) {
            await tab.setViewportSize({width, height:820});
            await tab.waitForFunction(n => document.querySelectorAll('#readings th').length === n, width <= 680 ? 8 : 9);
            const valid = await tab.evaluate(() => {
                const table = document.querySelector('#readings');
                const text = table.tBodies[0].rows[0].querySelector('.display-name');
                const range = document.createRange();
                range.selectNodeContents(text);
                return text.textContent === 'Team22' && range.getClientRects().length === 1 &&
                    (text.closest('td').cellIndex === 0) === (innerWidth <= 680) &&
                    table.querySelector('[aria-sort]').textContent === 'CPU 核 ↓' &&
                    document.documentElement.scrollWidth <= innerWidth;
            });
            check(valid, 'Layout or sort at ' + width + 'px');
        }
        check((await stamp.innerText()).includes('主存保障 暂不可用') &&
            (await stamp.innerText()).includes('线程 6 / 90'), 'Independent pool source');
        check((await rows.first().innerText()).includes('线程 0 / 20'), 'Zero count');
        await tab.locator('#panels a[href="#storage"]').click();
        await tab.getByRole('button',{name:'缓存 MiB'}).click();
        check((await rows.first().innerText()).includes('bob') &&
            (await rows.first().locator('.warning').allTextContents()).includes('942.1 / 1024.0'),
            'Numeric storage sort, units and alert');
        check((await rows.nth(1).innerText()).includes('256.0 / 1024.0'), 'Sorted before missing');
        await tab.locator('#panels a[href="#accounts"]').click();
        await tab.locator('#panels a[href="#accounts"][aria-current]').waitFor();
        mode = 'down';
        await tab.waitForFunction(() => document.getElementById('sample-time').textContent.includes('上次快照'));
        check(await rows.count() === 4, 'Last good frame on failure');
        mode = 'ok';
        await tab.waitForFunction(() => !document.getElementById('sample-time').textContent.includes('上次快照'));
        enabled = false;
        await tab.reload();
        await rows.filter({hasText:'alice'}).waitFor();
        check(await tab.locator('.display-name').count() === 0, 'Unexpected column');
        await find.fill('team22');
        check(await rows.innerText() === '暂无匹配的记录', 'Disabled display name');
        return {widths, panels:3, disabled:true, pending:true, reused:true, notices:true, recovered:true};
    } finally {
        await tab.close();
    }
}
