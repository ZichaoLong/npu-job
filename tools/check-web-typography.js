// Run from any portal tab in a Playwright CLI session.
async page => {
    const base = await page.evaluate(() => location.origin);
    const paths = await page.locator('header nav a').evaluateAll(nodes => nodes.map(a => a.pathname));
    const checks = [];
    await page.goto(base + '/index.html');
    await page.evaluate(() => { location.hash = 'guide-web'; });
    await page.locator('#port-forward[open]').waitFor();
    await page.goto(base + '/rules.html#topic-3');
    await page.locator('#topic-3[open]').waitFor();
    const opened = page.locator('article.topic details[open]');
    if (await opened.count() !== 1) throw Error('A deep link should reveal a single topic');
    await page.locator('#toggle-topics').click();
    if (await opened.count() !== 7) throw Error('Expand all topics');
    await page.locator('#toggle-topics').click();
    if (await opened.count()) throw Error('Collapse all topics');
    await page.locator('aside a[href="#topic-3"]').click();
    if (await opened.count() !== 1) throw Error('Repeated topic link');
    await page.locator('#topic-3 summary').click();
    await page.evaluate(() => dispatchEvent(new Event('beforeprint')));
    if (await opened.count() !== 7) throw Error('Cannot print hidden topics');
    await page.evaluate(() => dispatchEvent(new Event('afterprint')));
    if (await opened.count()) throw Error('Preview should preserve the reading state');
    for (const width of [1280, 960, 680, 375, 320]) {
        await page.setViewportSize({width, height: 820});
        for (const path of paths) {
            await page.goto(base + path);
            await page.locator('header nav a[aria-current="page"]').waitFor();
            if (path === '/guide.html') await page.locator('#guarantees tr').first().waitFor();
            const result = await page.evaluate(() => {
                const props = ['fontSize', 'fontFamily', 'lineHeight', 'letterSpacing'];
                const emphasis = document.querySelectorAll('article :is(p, li, th, td) :is(strong, b)');
                const mismatch = [...emphasis].find(node => {
                    const style = getComputedStyle(node);
                    const parent = getComputedStyle(node.parentElement);
                    return Number(style.fontWeight) < 600 || props.some(key => style[key] !== parent[key]);
                });
                const covered = [...document.querySelectorAll('.snippet')].some(node => {
                    const code = node.querySelector('pre').getBoundingClientRect();
                    const copy = node.querySelector('button').getBoundingClientRect();
                    return code.top < copy.bottom && code.right > copy.left;
                });
                const missing = [...document.querySelectorAll('main a[href^="#"]')].find(a =>
                    !['#jobs-view','#accounts','#npu','#storage','#network'].includes(a.hash) && !document.getElementById(a.hash.slice(1)));
                return {
                    mismatch: mismatch?.innerText,
                    emphasis: emphasis.length,
                    path: document.querySelector('header nav a[aria-current]').pathname,
                    top: window.scrollY,
                    header: document.querySelector('header').getBoundingClientRect().top,
                    overflow: document.documentElement.scrollWidth - innerWidth,
                    missing: missing?.hash,
                    covered
                };
            });
            if (path !== result.path || result.mismatch || result.top || result.header ||
                result.overflow || result.covered || result.missing) {
                throw Error(path+' at '+width+'px '+JSON.stringify(result));
            }
            if (path === '/index.html') {
                const cards = page.locator('.summary article');
                const large = await cards.evaluateAll(nodes => nodes.length && nodes.every(card =>
                    parseFloat(getComputedStyle(card.querySelector('strong')).fontSize) >
                    parseFloat(getComputedStyle(card.querySelector('span')).fontSize)));
                if (!large) throw Error('Overview metric too small at '+width+'px');
            }
            checks.push({width, path, emphasis: result.emphasis});
        }
    }
    return checks;
}
