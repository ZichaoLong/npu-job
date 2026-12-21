'use strict';
(() => {
  function oldGuideLink() {
    const here = location.hash;
    if (!['/', '/index.html'].includes(location.pathname) || !/^#guide(?:-[a-z-]+)?$/.test(here)) return false;
    const target =
      here === '#guide-image' && document.querySelector('nav a[href="/images.html"]')
        ? '/images.html'
        : '/guide.html' + (here === '#guide' ? '' : here);
    location.replace(target);
    return true;
  }
  if (oldGuideLink()) return;
  window.addEventListener('hashchange', oldGuideLink);
  const header = document.querySelector('header');
  const measure = () => document.documentElement.style.setProperty('--header', header.offsetHeight + 'px');
  measure();
  new ResizeObserver(measure).observe(header);
  const tab = header.querySelector('a[aria-current]');
  if (tab && tab.offsetLeft + tab.offsetWidth > window.innerWidth)
    tab.parentElement.scrollLeft += tab.getBoundingClientRect().right - innerWidth + 26;
  for (const pre of document.querySelectorAll('pre')) {
    if (!pre.querySelector('code')) continue;
    const block = document.createElement('div');
    block.className = 'snippet';
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = '复制';
    button.setAttribute('aria-live', 'polite');
    pre.replaceWith(block);
    block.append(pre, button);
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(pre.textContent.trimEnd());
        button.textContent = '已复制';
      } catch {
        const range = document.createRange();
        range.selectNodeContents(pre);
        const sel = getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        button.textContent = '请手动复制';
      }
      setTimeout(() => {
        button.textContent = '复制';
      }, 2000);
    };
  }
  for (const table of document.querySelectorAll('main .rules table')) {
    const wrapper = document.createElement('div');
    wrapper.className = 'scroll';
    table.replaceWith(wrapper);
    wrapper.append(table);
  }
  const topics = [...document.querySelectorAll('article.topic details')];
  const all = document.getElementById('toggle-topics');
  const label = () => { all.textContent = topics.every(t => t.open) ? '全部收起' : '全部展开'; };
  if (all) {
    all.hidden = false;
    all.onclick = () => {
      const expand = topics.some(t => !t.open);
      for (const t of topics) t.open = expand;
    };
    for (const t of topics) t.addEventListener('toggle', label);
  }
  let folded = [];
  window.addEventListener('beforeprint', () => {
    folded = Array.from(document.querySelectorAll('main details:not([open])'));
    for (const t of folded) t.open = true;
  });
  window.addEventListener('afterprint', () => { for (const t of folded) t.open = false; });
  function reveal() {
    const target = document.getElementById(location.hash.slice(1));
    if (target?.matches('details')) target.open = true;
    if (target?.id === 'guide-web') document.getElementById('port-forward').open = true;
  }
  window.addEventListener('hashchange', reveal);
  // A second click on a collapsed topic with the same hash has no hashchange.
  document.addEventListener('click', event => {
    const link = event.target.closest('a[href^="#"]');
    if (link && link.hash === location.hash) reveal();
  });
  reveal();
  if (location.hash && performance.getEntriesByType('navigation')[0]?.type !== 'back_forward') {
    const heading = document.getElementById(location.hash.slice(1));
    if (heading?.matches('article,section,h2,h3,details')) heading.scrollIntoView();
  }
})();
