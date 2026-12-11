// Run in a Playwright CLI session that has the dashboard open.
async page => {
    const base = await page.evaluate(() => new URL('./', location.href).href);
    const checks = [];
    for (const width of [1280, 375, 320]) {
        await page.setViewportSize({width, height: 820});
        for (const path of ['rules.html', '#guide']) {
            await page.goto(base + path);
            const guide = page.locator('.guide:visible');
            await guide.waitFor();
            const result = await guide.evaluate(root => {
                const emphasis = root.querySelectorAll('article :is(p, li, th, td) :is(strong, b)');
                const properties = ['fontSize', 'fontFamily', 'lineHeight', 'letterSpacing'];
                const different = [...emphasis].find(node => {
                    const style = getComputedStyle(node);
                    const parent = getComputedStyle(node.parentElement);
                    return Number(style.fontWeight) < 600 || properties.some(key => style[key] !== parent[key]);
                });
                return {count: emphasis.length, mismatch: different?.textContent};
            });
            if (!result.count || result.mismatch) {
                throw Error(`${path} at ${width}px: unexpected emphasis: ${result.mismatch ?? 'none found'}`);
            }
            checks.push({width, path, emphasis: result.count});
        }
        await page.goto(base + '#overview');
        const cards = page.locator('.summary article');
        await cards.first().waitFor();
        const large = await cards.evaluateAll(nodes => nodes.every(card =>
            parseFloat(getComputedStyle(card.querySelector('strong')).fontSize) >
            parseFloat(getComputedStyle(card.querySelector('span')).fontSize)));
        if (!large) throw Error(`Overview metric too small at ${width}px`);
    }
    return checks;
}
