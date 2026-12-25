'use strict';
const byId = id => document.getElementById(id);
const set = (id, value) => { byId(id).textContent = value; };
const textNode = (tag, value) => { const element=document.createElement(tag); element.textContent=value; return element; };
const asTime = at => at == null || at < 0 ? '—' : new Date(at*1000).toLocaleTimeString('zh-CN',{hour12:false});
function ids(mask) {
    const devices = [];
    for (let id = 0; mask > 0; id++, mask = Math.floor(mask / 2)) {
        if (mask % 2) devices.push(id);
    }
    return devices;
}
const span = seconds => seconds == null || seconds < 0 ? '不限' : seconds < 60 ? Math.round(seconds)+'s' : seconds < 3600 ? (seconds/60).toFixed(1)+'m' : (seconds/3600).toFixed(1)+'h';
const stateName = j => j.allocation_state || ({pending:'等待',restore:'补保障',starting:'待节点接单',running:j.loan?'临时回填':'正式持卡',saving:'保存',ending:'交还'})[j.state]||j.state;
const runState = j => stateName(j)+(j.requeues?' · 重排 '+j.requeues+' 次':'');
const runDate = at => at ? new Date(at*1000).toLocaleString('zh-CN',{hour12:false}) : '至今';
const preferenceText = job => (job.preference_reason || '').replace('，脚本 ', '，脚本作业 ');
function guaranteeText(job) {
    const remaining = job.award >= 0 ? (job.tier === 1 ? '至交还' : span(job.remaining)) : '';
    const current = job.current_guarantee ? '当前保障 ' + remaining : remaining;
    return [current, job.prefer_next ? '下轮首选' : ''].filter(Boolean).join(' · ') || '—';
}
const humanGiB = n => n == null ? '—' : (n/1073741824).toFixed(1)+' GiB';
let latest=null, selected=null, loading=false, statusFailed=false, lastStatusRead=0;
function renderJobs() {
    if (!latest) return;
    const q=latest.queue, filter=byId('state').value, term=byId('query').value.trim().toLowerCase();
    const jobs=q.jobs.filter(j=>(!filter || filter===(j.state==='starting'?'starting':j.mask?'active':'queued')) && (!term || (j.user+' '+j.key).toLowerCase().includes(term)));
    const table=byId('jobs'); table.replaceChildren();
    for (const j of jobs) {
        const row=document.createElement('tr'); const id=textNode('button',j.key);
        id.type='button'; id.addEventListener('click',()=>{selected=j.key;renderDetail();});
        const cell=document.createElement('td');cell.append(id);row.append(cell);
        const waiting = [j.rank ? j.lane+'队 #'+j.rank : '', j.reason,j.interactive?preferenceText(j):(j.deferrals?'交互让位 '+j.deferrals+'/'+q.rules.deferrals:'')].filter(Boolean).join(' · ');
        for (const value of [j.user,j.qos,j.interactive?'交互':'脚本作业',runState(j),ids(j.mask||j.fixed).join(', ')||'任意 '+j.n,guaranteeText(j),waiting||'—']) row.append(textNode('td',value));
        table.append(row);
    }
    byId('empty').hidden=jobs.length>0;
    set('empty',q.jobs.length?'没有匹配的作业':'当前没有调度作业');
    renderDetail();
}
function renderDetail() {
    const job=latest?.queue.jobs.find(j=>j.key===selected);
    byId('detail').hidden=!job;
    if (!job) return;
    set('detailTitle','Job '+job.key+' · '+job.user);
    const list=byId('detailFields');list.replaceChildren();
    const rules=latest.queue.rules, user=job.user_counts;
    const fields=[
        ['状态',runState(job)+' · '+(job.interactive?'交互':'脚本作业')+' · '+(job.backfill?'接受回填':'关闭回填')],
        ...(job.submitted ? [['提交时间',runDate(job.submitted)]] : []),
        [job.state==='starting'?'启动预留':'分配与请求',ids(job.mask).join(', ')||'等待 '+(ids(job.fixed).join(', ')||'任意 '+job.n)],
        ['上次 Device',ids(job.previous).join(', ')||'—'],
        ...(user && 'current_guarantee' in user ? [['此用户的保障','当前 '+(user.current_guarantee||'无')+' · 下轮首选 '+(user.next_preference||'无')]] : []),
        ['同档参考顺位',job.rank==null?'—':job.lane+' #'+job.rank+' · '+job.age_reason],
        ['本轮保障外 / 中断',Number(job.borrowed).toFixed(3)+' 卡时 / '+job.cuts+' 次'],
        ['累计持卡 / 硬时限余额',span(job.held)+' / '+span(job.budget)],
        ['预计具备条件',asTime(job.earliest_if_unchanged)],['保存截止',asTime(job.deadline)],
        ['公平分', ['W','U','C','S'].map(k=>k+' '+Number(job[k]).toFixed(2)).join('  ·  ')],
        ['当前阻塞',(job.blockers||[]).map(v=>'Job '+v.job+' / Device '+v.devices.join(',')+' · '+(v.condition||v.state)).join('，')||job.reason||'—'],
        ['回填窗口',(job.loan_windows||[]).map(v=>'Job '+v.job+' / Device '+v.devices.join(',')).join('，')||'—'],
        ['队龄',job.age_reason],
        ...(job.interactive ? [['交互优先',preferenceText(job)||'按普通规则或等待整组设备']] :
                              [['为同档交互让位',job.deferrals+'/'+rules.deferrals+' 次']]),
        ...(user ? [['属主计数','未结束 '+user.unfinished+'/'+rules.unfinished+' · 并发上限 '+rules.running+'（持卡 '+user.held+'，启动预留 '+user.starting+'，交接预留 '+user.handoff+'） · 计时 '+user.aging+'/'+rules.aging]] : []),
        ...(job.retry_at>latest.queue.at ? [['下次启动复查',asTime(job.retry_at)]] : []),
        ['交还后',job.next_queue||'—']
    ];
    if (job.runs?.length) {
        const panel=document.createElement('details');
        panel.open=expanded.get(job.key) ?? (job.runs.length<=3);
        panel.append(textNode('summary','共 '+job.total+' 次'+(job.total>job.runs.length?'，最近 '+job.runs.length+' 次':'')+'运行'));
        for (const run of job.runs) panel.append(textNode('div','第 '+run.number+' 次 · '+runDate(run.start)+' — '+runDate(run.end)+' · Device '+ids(run.mask).join(',')+' · '+run.reason));
        if (job.total>job.runs.length) panel.append(textNode('div','本人用 npu-job show '+job.key+' 查看全部记录'));
        panel.addEventListener('toggle',()=>{if(panel.isConnected) expanded.set(job.key,panel.open);});
        fields.splice(2,0,['运行记录',panel]);
    }
    for(const [name,value] of fields) if (value instanceof Node) {
        const cell=document.createElement('dd'); cell.append(value); list.append(textNode('dt',name),cell);
    } else list.append(textNode('dt',name),textNode('dd',value));
}
function renderGuide(rules, webPort) {
    const port = webPort || 8788;
    set('tunnel', `ssh -N -L 127.0.0.1:${port}:127.0.0.1:${port} <user>@<ip>`);
    set('local-url', `http://127.0.0.1:${port}/`);
    const groups = [];
    for (const [index, seconds] of rules.guarantees.entries()) {
        const previous = groups[groups.length - 1];
        if (previous && previous.seconds === seconds) previous.last = index + 1;
        else groups.push({ first: index + 1, last: index + 1, seconds });
    }
    const rows = groups.map(({ first, last, seconds }) => {
        const row = document.createElement('tr');
        const cards = textNode('th', first === last ? first : first + '–' + last);
        cards.scope = 'row';
        const duration = seconds % 3600 === 0 ? seconds / 3600 + ' 小时' : seconds / 60 + ' 分钟';
        row.append(cards, textNode('td', duration));
        return row;
    });
    byId('guarantees').replaceChildren(...rows);
    set('limit-total', rules.unfinished);
    set('limit-running', rules.running);
    set('limit-aging', rules.aging);
    set('score', rules.formula);
    set('half-life', rules.half_life);
    set('save-grace', rules.grace);
    const caps=rules.interactive_seconds_by_qos;
    const unlimited=['primary-wait','primary-preempt'].every(q=>caps?.[q]===null);
    set('primary-types',unlimited?'脚本和交互作业':'脚本作业');
    set('interactive-cap',(unlimited?'standard 和 priority':'各档')+' 最长 '+rules.interactive_seconds/60+' 分钟。'+
        (unlimited?'两种 primary 省略 --time 时不限时。':''));
    const display={...rules,devices:rules.guarantees.length,target_minutes:rules.terminal_target/60,
        interactive_minutes:rules.interactive_seconds/60,window_hours:rules.deferral_window/3600};
    document.querySelectorAll('[data-rule]').forEach(el=>{
        const value=display[el.dataset.rule];
        el.textContent=Number.isFinite(value)?value:'—';
    });
}
const expanded = new Map();
function render(data) {
    if (latest && data.queue.epoch!==latest.queue.epoch) { selected=null; expanded.clear(); }
    statusFailed=false;
    latest=data;
    const q=data.queue,h=data.hardware,count=q.device_count,active=q.jobs.filter(j=>j.mask),holders=new Map();
    active.forEach(j=>ids(j.mask).forEach(i=>holders.set(i,j)));
    set('node',q.node ? '节点 · '+q.node : '');set('stamp','队列 '+asTime(q.at));
    set('health',data.queue_stale?'快照已过期':q.access_mode==='direct'?'直用模式':q.access_mode==='blocked'?'设备权限待核验':q.frozen?'分配已暂停':'调度在线');
    byId('health').classList.toggle('warn',data.queue_stale||q.frozen);
    const starting=active.filter(j=>j.state==='starting'), reserved=starting.reduce((n,j)=>n+ids(j.mask).length,0);
    set('allocated',(holders.size-reserved)+' / '+count);set('capacity',(reserved?'启动预留 '+reserved+' · ':'')+(q.frozen?'暂停分配 · 未分配 ':'可调度 ')+Array.from({length:count},(_,i)=>i).filter(i=>!q.offline.includes(i)&&!holders.has(i)).length);
    set('running',active.length-starting.length);set('startingCount',starting.length?'另有 '+starting.length+' 份待节点接单':'');set('waiting',q.jobs.length-active.length);const restoring=q.jobs.filter(j=>j.state==='restore').length;set('restoring',restoring?'其中 '+restoring+' 份待补保障':'');
    const hostFresh=h && data.at>=h.at && data.at-h.at<=65;
    set('mem',hostFresh?humanGiB(h.memory.MemAvailable):'—');set('load',hostFresh?'CPU '+h.cpu_total+' 核 · 1m 负载 '+h.load_1m.toFixed(1):'主机采样待更新');
    set('hardwareTime',data.hardware_stale?'驱动采样不可用或过期':'驱动采样 '+asTime(h.at));
    const stats=new Map((!data.hardware_stale?h.devices:[]).map(d=>[d.id,d]));
    const cells=byId('devices');cells.replaceChildren();
    for(let i=0;i<count;i++){
        const card=document.createElement('article');const owner=holders.get(i),down=q.offline.includes(i),s=stats.get(i);
        card.className='device'+(owner?' on':down?' down':'');
        card.append(textNode('b',String(i).padStart(2,'0')),textNode('span',owner?(owner.state==='starting'?'启动预留 · ':'')+owner.user+' · #'+owner.key:down?(q.sharing_blocks?.[i]?'共享状态未确认':'维护'):q.frozen?'暂停分配':'可调度'),
            textNode('small','HBM '+(s?.hbm_mib?(s.hbm_mib[0]/1024).toFixed(1)+' GiB':'—')),
            textNode('small','Core '+(s?.core!=null?s.core+'%':'—')+' · 进程 '+(s?.processes??'—')));
        cells.append(card);
    }
    set('version','站点策略 '+q.version);renderJobs();
    document.dispatchEvent(new Event("hardware"));
}
async function refresh() {
    if (loading) return;
    loading=true;
    try {
        const response=await fetch('api/status',{cache:'no-store',signal:AbortSignal.timeout(6000)});
        if (!response.ok) throw new Error();
        const data=await response.json();
        lastStatusRead=performance.now();
        render(data);
    } catch {
        statusFailed=true;
        document.dispatchEvent(new Event('hardware'));
        set('health','状态服务不可用');byId('health').classList.add('warn');
        set('hardwareTime','采样连接中断');if(!latest) set('empty','暂时无法读取队列');
    } finally { loading=false; }
}
if (byId('guide')) {
    fetch('/api/guide').then(r=>r.json()).then(data=>{
        renderGuide(data.rules, data.port);
        if (location.hash && performance.getEntriesByType('navigation')[0]?.type !== 'back_forward')
            document.getElementById(location.hash.slice(1))?.scrollIntoView();
    }).catch(()=>{byId('score').textContent='当前无法取得站点规则，请运行 npu-job policy';});
} else {
    byId('query').addEventListener('input',renderJobs);
    byId('state').addEventListener('change',renderJobs);
    byId('close').addEventListener('click',()=>{selected=null;renderDetail();});
    function refreshVisible() {
        if (!document.hidden && (location.hash==='#npu' || !byId('jobs-panel').hidden)) refresh();
    }
    // monitor.js sets the active panel before the first network request.
    window.addEventListener('DOMContentLoaded', refreshVisible);
    setInterval(refreshVisible,5000);
    document.addEventListener('visibilitychange',refreshVisible);
    document.addEventListener('panelchange',()=>{
        if (!latest || statusFailed || performance.now()-lastStatusRead>=2500) refreshVisible();
    });
}
