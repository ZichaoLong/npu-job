async page=>{
  const base=await page.evaluate(()=>location.origin);
  const checks=[];
  for(const width of [1280,375,320]){
    await page.setViewportSize({width,height:820});
    await page.goto(base+'/guide.html');
    await page.waitForFunction(()=>document.querySelector('#interactive-cap')?.textContent.includes('primary'));
    const cap=await page.locator('#interactive-cap').innerText();
    if(!cap.includes('60 分钟')|| !cap.includes('--time 时不限时')||!(await page.locator('#primary-types').innerText()).includes('交互')) throw Error(cap);
    await page.goto(base+'/index.html');
    await page.locator('#jobs button').first().waitFor();
    for(const id of ['1','2']){
      await page.locator('#jobs button').getByText(id,{exact:true}).or(page.locator('#jobs button').filter({hasText:new RegExp('^'+id+'$')})).first().click();
      const detail=await page.locator('#detailFields').innerText();
      if(!detail.includes(id==='1'?' / 不限':' / 2.0h'))throw Error(detail);
    }
    if(!(await page.locator('#devices').innerText()).includes('共享状态未确认')) throw Error('missing blocked Device');
    checks.push({width,cap});
  }
  await page.route('**/api/guide', async route=>{
    const data=await (await route.fetch()).json();
    delete data.rules.interactive_seconds_by_qos;
    await route.fulfill({json:data});
  });
  await page.goto(base+'/guide.html');
  await page.waitForFunction(()=>document.querySelector('#interactive-cap')?.textContent.includes('各档'));
  checks.push({legacy:await page.locator('#interactive-cap').innerText()});
  await page.unroute('**/api/guide');
  return checks;
}
