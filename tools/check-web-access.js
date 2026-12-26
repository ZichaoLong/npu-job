async page=>{
  const base=await page.evaluate(()=>location.origin);
  const checks=[];
  for(const width of [1440,768,375,320]){
    await page.setViewportSize({width,height:820});
    for(const [mode,label] of [['direct','直用模式'],['blocked','设备权限待核验'],['scheduled','调度在线']]){
      await page.route('**/api/status',async route=>{
        const json=await (await route.fetch()).json();
        json.queue.access_mode=mode;
        json.queue.frozen=mode!=='scheduled';
        await route.fulfill({json});
      });
      await page.goto(base+'/index.html');
      await page.waitForFunction(label=>document.querySelector('#health')?.textContent===label,label,{timeout:4000});
      const w=await page.evaluate(()=>document.documentElement.scrollWidth);
      if(w>width+1) throw Error('Overflow '+width+' '+mode+' '+w);
      checks.push({width,mode,label});
      await page.unroute('**/api/status');
    }
  }
  return checks;
}
