// Run from a portal with the optional resource panels. Use a fresh tab and synthetic records.
async page => {
    const url = await page.evaluate(() => location.origin + '/index.html#accounts');
    const tab = await page.context().newPage();
    const check = (ok, message) => { if (!ok) throw Error(message); };
    const accounts = [
        {name:'alice', display_name:'研发组', cpu:1, active:true},
        {name:'bob', display_name:'Team22', cpu:3},
        {name:'carol', cpu:0},
        {name:'long-account-name', display_name:'<b>Label</b>' + '测'.repeat(48), cpu:2}
    ];
    let enabled = true;
    try {
        await tab.route('**/api/resources', route => {
            const feed = {at:Date.now()/1000, times:{}, accounts};
            if (enabled) feed.display_name_label = '团队';
            else feed.accounts = accounts.map(({name,cpu}) => ({name,cpu}));
            return route.fulfill({json:feed});
        });
        await tab.setViewportSize({width:1280, height:820});
        await tab.goto(url);
        const find = tab.locator('#find'), rows = tab.locator('#readings tbody tr');
        await tab.locator('.display-name').first().waitFor();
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
        await tab.locator('#panels a[href="#accounts"]').click();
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
        enabled = false;
        await tab.reload();
        await rows.filter({hasText:'alice'}).waitFor();
        check(await tab.locator('.display-name').count() === 0, 'Unexpected column');
        await find.fill('team22');
        check(await rows.innerText() === '暂无匹配的记录', 'Disabled display name');
        return {widths, panels:3, disabled:true};
    } finally {
        await tab.close();
    }
}
