'use strict';
(() => {
  const panelLinks = Array.from(byId('panels').querySelectorAll('a'));
  const keys = { npuutil: 'NPUUtil', core: 'AICore', vector: 'AIVector', cpu: 'AICPU' };
  const periods = { 120: '2 分钟', 480: '8 分钟', 3600: '1 小时' };
  const fmt = (n, dec = 1) => (Number.isFinite(n) ? n.toFixed(dec) : '—');
  const sum = (a, b) => (a == null || b == null ? null : a + b);
  const time = (t) => (t ? asTime(t) : '—');
  const pretty = (s) =>
    s < 60 ? Math.floor(s) + ' 秒' : s < 3600 ? Math.floor(s / 60) + ' 分钟' : fmt(s / 3600) + ' 小时';
  const pct = (n) => (n == null ? '—' : fmt(n) + '%');
  const table = byId('readings');
  const trend = byId('trend');
  const compact = window.matchMedia('(max-width: 680px)');
  let panel,
    order,
    desc,
    nameColumn = false,
    device = null,
    resources,
    pending = false,
    unavailable = false;
  const refreshMs = 2500;
  let timer, nextLoad = 0, received = 0;
  const searches = new Map();
  const detailed = new Set();
  const toggle = byId('show-detail');
  function changeDetail() {
    if (toggle.checked) detailed.add(panel);
    else detailed.delete(panel);
    if (panel === 'storage' && order >= 8) { order = 0; desc = false; }
    render();
  }
  toggle.onchange = changeDetail;
  byId('notice-detail').onclick = () => {
    toggle.checked = true;
    changeDetail();
    toggle.focus();
  };
  const accounts = () => !['jobs-view', 'npu'].includes(panel);

  function heading(labels) {
    const header = document.createElement('tr');
    labels.forEach((value, i) => {
      const col = textNode('th', '');
      col.scope = 'col';
      const link = textNode('button', value + (i === order ? (desc ? ' ↓' : ' ↑') : ''));
      link.type = 'button';
      if (i === order) col.setAttribute('aria-sort', desc ? 'descending' : 'ascending');
      link.onclick = () => {
        desc = i === order ? !desc : i > 0 && !(nameColumn && i === 1);
        order = i;
        render();
        table.tHead.rows[0].cells[i].firstChild.focus({ preventScroll: true });
      };
      col.append(link);
      header.append(col);
    });
    table.tHead.replaceChildren(header);
  }

  function showRows(labels, data) {
    const current = document.activeElement,
      anchor = current?.closest('#readings th');
    const focusedId = current?.dataset?.device;
    heading(labels);
    const body = table.tBodies[0],
      frag = document.createDocumentFragment();
    data.sort((a, b) => {
      const x = a.key[order],
        y = b.key[order];
      if (x == null || y == null) return (x == null) - (y == null);
      return (
        (desc ? -1 : 1) *
        (typeof x === 'number' ? x - y : String(x).localeCompare(String(y), 'zh-CN', { numeric: true }))
      );
    });
    for (const record of data) {
      const row = document.createElement('tr');
      if (record.selected) row.className = 'chosen';
      record.view.forEach((v, i) => {
        const cell = textNode('td', '');
        if (record.warn?.includes(i)) cell.className = 'warning';
        cell.append(v ?? '—');
        row.append(cell);
      });
      frag.append(row);
    }
    if (!data.length) {
      const row = document.createElement('tr');
      const td = textNode('td', accounts() && !resources ? '等待读取资源快照' : '暂无匹配的记录');
      td.colSpan = labels.length;
      row.append(td);
      frag.append(row);
    }
    body.replaceChildren(frag);
    if (anchor) table.tHead.rows[0].cells[anchor.cellIndex]?.firstChild.focus({ preventScroll: true });
    else if (focusedId)
      body.querySelector('[data-device="' + focusedId + '"]')?.focus({ preventScroll: true });
  }

  function chart(points, id, end, label) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 360 70');
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', label + ' 近一小时，纵轴 0% 至 100%');
    const add = (tag, attrs) => {
      const node = document.createElementNS(svg.namespaceURI, tag);
      for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
      svg.append(node);
      return node;
    };
    for (const y of [5, 35, 65]) add('line', { x1: 0, x2: 360, y1: y, y2: y, stroke: 'var(--line)' });
    let last = null,
      path = '';
    for (const [at, values] of points || []) {
      const v = values[id];
      if (v == null || at <= end - 3600) {
        last = null;
        continue;
      }
      const x = 360 - (end - at) / 10,
        y = 65 - 0.6 * v;
      path += (last && at - last <= 45 ? 'L' : 'M') + x + ' ' + y + ' ';
      const dot = add('circle', { cx: x, cy: y, r: 1.55, fill: 'var(--accent)' });
      const title = document.createElementNS(svg.namespaceURI, 'title');
      title.textContent = time(at) + ' · ' + pct(v);
      dot.append(title);
      last = at;
    }
    add('path', {
      d: path,
      stroke: 'var(--accent)',
      'stroke-width': 1.6,
      fill: 'none',
      'pointer-events': 'none',
    });
    return svg;
  }

  function details(h, d) {
    trend.hidden = !d;
    if (!d) return;
    if (trend.dataset.at === String(h.at) && trend.dataset.id === String(d.id)) return;
    trend.dataset.at = h.at;
    trend.dataset.id = d.id;
    const top = textNode('div', '');
    top.className = 'panelhead';
    const close = textNode('button', '收起');
    close.onclick = () => {
      device = null;
      render();
      table.querySelector('[data-device="' + d.id + '"]')?.focus();
    };
    top.append(textNode('h2', 'Device ' + d.id + ' · 最近一小时'), close);
    const grid = textNode('div', '');
    grid.className = 'plots';
    for (const [k, name] of Object.entries(keys)) {
      const plot = textNode('div', '');
      const row = textNode('div', '');
      row.className = 'panelhead';
      row.append(textNode('b', name), textNode('span', '最近一次 ' + pct(d.rates?.[k])));
      const means = Object.entries(periods).map(([interval, title]) => {
        const w = d.windows?.[k]?.[interval];
        return title + ' ' + pct(w?.[0]) + (w?.[1] ? '*' : '');
      });
      plot.append(row, chart(h.history?.[k], d.id, h.at, name), textNode('small', means.join('　')));
      grid.append(plot);
    }
    trend.replaceChildren(
      top,
      grid,
      textNode(
        'small',
        time(h.at - 3600) + ' 至 ' + time(h.at) + '　纵轴 0–100%　* 窗口未满或存在缺样，空白处没有有效采样',
      ),
    );
  }

  function npu(term) {
    const h = latest?.hardware,
      q = latest?.queue;
    if (!h || !q) {
      set('sample-time', statusFailed ? '状态服务不可用' : '尚无设备采样');
      byId('sample-time').classList.toggle('warning', statusFailed);
      table.tHead.replaceChildren();
      table.tBodies[0].replaceChildren();
      trend.hidden = true;
      set('notes', '');
      return;
    }
    const duration = byId('interval').value;
    const age = Math.max(0, performance.now() - lastStatusRead) / 1000;
    const stale = statusFailed || latest.hardware_stale || latest.at - h.at + age > 65;
    const owners = new Map();
    for (const j of q.jobs) for (const id of ids(j.mask)) owners.set(id, j.user + ' · #' + j.key);
    const sources = ['smi', 'dcmi'].map((src) => h.last?.[src]).filter(Boolean);
    const durationSoFar = Math.min(3600, ...Object.values(h.first || {}).map((t) => Math.max(0, h.at - t)));
    const queueStale = latest.queue_stale || latest.at - q.at + age > 8;
    const note =
      (statusFailed ? '连接中断，显示上次快照　' : '') +
      (queueStale ? '队列已过期　' : '') +
      (stale ? '设备数据缺失或过期　' : '') +
      (h.errors?.includes('dcmi') ? 'DCMI 已过期　' : '') +
      '驱动 ' +
      time(h.last?.smi ?? (h.schema ? null : h.at)) +
      ' · DCMI ' +
      time(h.last?.dcmi) +
      (sources.length ? ' · 已积累 ' + pretty(durationSoFar) : '');
    const windowMissing = duration !== 'now' && durationSoFar < Number(duration);
    const showSources = toggle.checked || stale || queueStale || h.errors?.length ||
      sources.length < 2 || Math.abs(sources[0] - sources[1]) > 5 || windowMissing;
    set('sample-time', showSources ? note : '更新于 ' + time(h.at));
    byId('sample-time').classList.toggle('warning', !!(stale || h.errors?.length || queueStale));
    const data = [];
    for (const d of h.devices) {
      const owner = owners.get(d.id) || (q.offline.includes(d.id) ? '维护' : '未分配');
      const users = Object.entries(d.users || {}).map(
        ([u, [n, age]]) => u + ' (' + n + ' / ' + pretty(age) + ')',
      );
      if (d.unknown) users.push('归属未知 (' + d.unknown + ')');
      const actors = users.join('，') || (d.processes == null ? '待采样' : '—');
      if (
        !String(d.id + ' ' + owner + ' ' + actors)
          .toLowerCase()
          .includes(term)
      )
        continue;
      const link = textNode('button', String(d.id).padStart(2, '0') + (device === d.id ? ' −' : ' ＋'));
      link.type = 'button';
      link.dataset.device = d.id;
      link.setAttribute('aria-expanded', String(device === d.id));
      link.setAttribute('aria-controls', 'trend');
      link.onclick = () => {
        device = device === d.id ? null : d.id;
        render();
        if (device != null) trend.scrollIntoView({ block: 'start' });
      };
      const cells = Object.keys(keys).map((k) =>
        duration === 'now' ? [d.rates?.[k]] : d.windows?.[k]?.[duration],
      );
      const hbm = d.hbm_mib;
      data.push({
        key: [d.id, owner, actors, ...cells.map((w) => w?.[0]), hbm?.[0]],
        selected: device === d.id,
        view: [
          link,
          owner,
          actors,
          ...cells.map((w) => pct(w?.[0]) + (w?.[1] ? '*' : '')),
          hbm
            ? fmt(hbm[0] / 1024) + ' / ' + fmt(hbm[1] / 1024, 0) + ' GiB · ' + pct((100 * hbm[0]) / hbm[1])
            : '—',
        ],
      });
    }
    showRows(['Device', '获配作业', '实际使用者', ...Object.values(keys), 'HBM · 当前'], data);
    set(
      'notes',
      '点设备编号查看趋势。使用者后为进程数和最长进程时长。* 未满窗口或缺样，只计算有效值。利用率与 HBM 反映设备整体，未分配也可能有直用进程。',
    );
    details(
      h,
      h.devices.find((d) => d.id === device && data.some((row) => row.selected)),
    );
  }

  function quotaInfo(v, at) {
    // Older publishers only send limits and deadlines. Prefer the sampled state.
    const when = v.deadline;
    let state = v.quota_state;
    if (!state) {
      if (v.project == null || v.hard == null) state = 'unknown';
      else if (v.hard === 0 && v.soft === 0) state = 'unlimited';
      else if (v.hard && v.project >= v.hard) state = 'hard';
      else if (v.soft && v.project >= v.soft) state = when && when <= at ? 'expired' : 'soft';
      else state = v.soft && v.project >= v.soft * 0.9 ? 'near' : 'normal';
    }
    const labels = { normal: '正常', unlimited: '无限额', near: '接近软限', soft: '已达软限',
      expired: '宽限已逾期', hard: '已达硬限', unset: '限额未设置', unknown: '未知' };
    let text = labels[state];
    if (state === 'expired' && when && when <= at) text = '已逾期 ' + pretty(at - when);
    if (state === 'soft' && when > at) text = '余 ' + pretty(when - at);
    const scratch = v.scratch_warning ?? (v.limit > 0 && v.scratch >= v.limit * 0.9);
    const warning = !['normal', 'unlimited', 'unknown'].includes(state) || v.quota_state === 'unknown';
    return { text, warning, scratch, category: labels[state] };
  }

  const high = (v, c) => {
    const pair = v.extras?.[c.key];
    return c.warn && pair && pair[0] >= c.warn * pair[1];
  };
  const quantity = (pair, c) => pair
    ? pair.map(n => fmt(n * c.scale, c.precision)).join(' / ')
    : '—';

  function showNotices(rows, info, windowSeconds, columns) {
    const active = rows.filter(v => v.active).length;
    set('active-count', rows.length ? active + '/' + rows.length : '');
    byId('filter-active').title = windowSeconds
      ? '当前或最近 ' + windowSeconds + ' 秒有资源使用。配额提醒单独统计。' : '';
    const groups = new Map();
    function add(label, name) {
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(name);
    }
    let count = 0;
    for (const v of rows) {
      const q = info.get(v);
      if (q.warning) add(q.category, v.name);
      if (q.scratch) add('临时空间接近或达到上限', v.name);
      const exceeded = columns.filter(c => high(v, c));
      for (const c of exceeded) add(c.label + '用量达到 ' + fmt(c.warn * 100, 0) + '%', v.name);
      if (q.warning || q.scratch || exceeded.length) count++;
    }
    byId('quota-notices').hidden = panel !== 'storage' || !count;
    const link = byId('storage-link');
    link.hidden = panel !== 'accounts' || !count;
    link.textContent = '存储提醒 · ' + count + ' 户';
    byId('notice-detail').hidden = toggle.checked || !columns.some(c => c.slot === 'storage');
    set('quota-summary', '全站配额提醒 · ' + count + ' 户');
    byId('quota-list').replaceChildren(
      ...Array.from(groups, ([label, names]) => textNode('p', label + '　' + names.join('、'))),
    );
  }

  function accountRows(term) {
    const r = resources;
    const label = r?.display_name_label;
    const columns = r?.resource_columns || [];
    const detail = toggle.checked;
    const storage = detail ? columns.filter(c => c.slot === 'storage') : [];
    const cpu = detail && columns.find(c => c.slot === 'cpu');
    searchHint(label ? '查找账户或' + label : '查找账户');
    const separate = !!label && panel === 'accounts' && !compact.matches;
    if (separate !== nameColumn) {
      // Keep the selected metric when the display name moves into the account cell.
      if (order > 0) order += separate ? 1 : -1;
      if (order === 0) desc = false;
      nameColumn = separate;
    }
    const old = unavailable || r?.expired || (r && performance.now() - received > 10000);
    const bad = r?.stale || [];
    const partial = r?.partial || [];
    const title = {
      cpu: 'CPU',
      devices: 'NPU',
      memory: '内存',
      io: 'I/O',
      net: 'TCP',
      scratch: '临时盘',
      nfs: '网络存储',
      project: '配额',
    };
    const stamps =
      panel === 'accounts'
        ? ['cpu', 'memory', 'io', 'net', 'devices']
        : panel === 'storage'
          ? ['project', 'scratch', 'nfs']
          : ['net'];
    const issues = stamps.filter(k => bad.includes(k) || partial.includes(k) || r?.pending_sources?.includes(k) ||
      r?.accounts.some(v => v.partial?.includes(k)));
    const stamp = k => {
      const at = r.times[k];
      if (!at) return title[k] + (bad.includes(k) && !r.pending_sources?.includes(k) ? ' 未知' : ' 待采样');
      return title[k] + ' ' + time(at) + (bad.includes(k) ? ' 旧' : issues.includes(k) ? ' 部分' : '');
    };
    set(
      'sample-time',
      (old ? (r ? '暂时显示上次快照 · ' : '采样暂不可用，正在重试') : '') +
        (r?.at ? ['更新于 ' + time(r.at), ...(detail ? stamps : issues).map(stamp)].join(' · ') : old ? '' : '首次采样中'),
    );
    if (panel === 'accounts' && r?.pool?.pressure) {
      const m = r.pool;
      const level = {normal:'正常', pressure:'紧张', critical:'严重'}[m.pressure];
      byId('sample-time').append(' · 开发池 ' + fmt(m.used) + ' / ' + fmt(m.hard) +
        ' GiB · 压力' + level + (m.mode === 'observe' ? '（观察）' : ''));
    }
    if (detail && panel === 'accounts') {
      for (const c of columns.filter(c => c.pool)) {
        const pair = r.pool?.extras?.[c.key];
        if (pair) byId('sample-time').append(' · 开发池' + c.label + ' ' + quantity(pair, c) + c.unit);
      }
    }
    for (const [source, state] of Object.entries(r?.extra_sources || {})) {
      if (state && !state.partial) continue;
      const name = source === 'guard' ? '主存保障' : '线程';
      if (panel === 'accounts' || (panel === 'storage' && storage.some(c => c.source === source))) {
        byId('sample-time').append(' · ' + name + (state ? ' 部分' : ' 暂不可用'));
        issues.push(source);
      }
    }
    byId('sample-time').classList.toggle('warning', !!(old || issues.length || (panel === 'accounts' && ['pressure','critical'].includes(r?.pool?.pressure))));
    const data = [],
      active = byId('active-only').checked;
    const rows = r?.accounts || [];
    const quotas = new Map(rows.map(v => [v, quotaInfo(v, r.times.project || r.at)]));
    showNotices(rows, quotas, r?.active_window_seconds, columns);
    let labels = [];
    if (panel === 'accounts') labels = ['账户', 'CPU 核', '内存 GiB', 'NPU 设备', '读', '写', '网收', '网发'];
    if (panel === 'storage')
      labels = [
        '账户',
        '个人 GiB',
        '软限',
        '硬限',
        '宽限状态',
        '临时 GiB',
        '临时上限',
        '临时剩余',
        ...storage.map(c => (c.label + ' ' + c.unit).trim()),
        'NFS GiB',
      ];
    if (panel === 'network')
      labels = ['账户', '公网接收', '公网发送', '内网接收', '内网发送', '总接收', '总发送'];
    if (nameColumn) labels.splice(1, 0, label);
    if (order >= labels.length) { order = 0; desc = false; }
    for (const v of rows) {
      const display = label ? v.display_name : null;
      if (active && !v.active) continue;
      if (!v.name.toLowerCase().includes(term) && !display?.toLowerCase().includes(term)) continue;
      const rx = sum(v.ext_rx, v.int_rx),
        tx = sum(v.ext_tx, v.int_tx);
      const mark = (k, text) => {
        if (text === '?' || text === '—') return text;
        const prefix = bad.includes(k) ? '~' : '';
        const suffix = partial.includes(k) || v.partial?.includes(k) ? '*' : '';
        return prefix + text + suffix;
      };
      let key,
        view,
        warn = [];
      if (panel === 'accounts') {
        key = [v.name, v.cpu, v.memory, v.devices?.length, v.read, v.write, rx, tx];
        view = [
          v.name,
          mark('cpu', fmt(v.cpu)),
          mark('memory', fmt(v.memory)),
          mark('devices', v.devices?.join(', ') || (v.devices && !bad.includes('devices') ? '—' : '?')),
          ...key.slice(4).map((n, i) => mark(i < 2 ? 'io' : 'net', fmt(n, 2))),
        ];
        if (cpu) {
          const content = textNode('span', view[1]);
          const sub = textNode('small', cpu.label + ' ' + quantity(v.extras?.[cpu.key], cpu) + cpu.unit);
          sub.className = 'pool-detail';
          if (high(v, cpu)) sub.classList.add('warning');
          content.title = cpu.hint;
          content.append(sub);
          view[1] = content;
        }
        if (detail && v.protected_gib != null) {
          const memory = textNode('span', view[2]);
          const sub = textNode('small', '保护 ' + fmt(v.protected_gib) + ' · 借用 ' + fmt(v.extra_gib));
          sub.className = 'pool-detail';
          memory.title = '首行为进程 PSS。保障按作业与作业外分别计算，超额按匿名与共享内存估算。可借用空闲容量。';
          memory.append(sub);
          view[2] = memory;
        }
        if (label) {
          const caption = textNode(nameColumn ? 'span' : 'small', display ?? '—');
          caption.className = 'display-name';
          if (nameColumn) {
            key.splice(1, 0, display);
            view.splice(1, 0, caption);
          } else {
            const account = textNode('div', v.name);
            account.className = 'account-stack';
            account.append(caption);
            view[0] = account;
          }
        }
      } else if (panel === 'storage') {
        const quota = quotas.get(v);
        const remain = v.limit != null && v.scratch != null ? Math.max(0, v.limit - v.scratch) : null;
        const when = v.deadline;
        if (quota.warning) warn.push(4);
        if (quota.scratch) warn.push(5, 7);
        key = [v.name, v.project, v.soft, v.hard, when || null, v.scratch, v.limit, remain];
        const usage = storage.map(c => {
          const pair = v.extras?.[c.key];
          if (high(v, c)) warn.push(key.length);
          key.push(pair?.[0]);
          const node = textNode('span', mark(c.source, quantity(pair, c)));
          node.title = c.hint;
          return node;
        });
        key.push(v.nfs);
        view = [
          v.name,
          mark('project', fmt(v.project)),
          mark('project', fmt(v.soft || null, 0)),
          mark('project', fmt(v.hard || null, 0)),
          mark('project', quota.text),
          mark('scratch', fmt(v.scratch, 2)),
          mark('scratch', fmt(v.limit, 0)),
          mark('scratch', fmt(remain, 2)),
          ...usage,
          mark('nfs', fmt(v.nfs)),
        ];
      } else {
        key = [v.name, v.ext_rx, v.ext_tx, v.int_rx, v.int_tx, rx, tx];
        view = [v.name, ...key.slice(1).map((n) => mark('net', fmt(n, 2)))];
      }
      data.push({ key, view, warn });
    }
    const cards = byId('capacities');
    cards.replaceChildren();
    function metric(name, value, notice = false) {
      const entry = textNode('div', '');
      entry.append(textNode('small', name), textNode('b', value));
      if (notice) entry.className = 'warning';
      cards.append(entry);
    }
    if (panel === 'storage') {
      for (const v of r?.volumes || []) {
        const low = v.total > 0 && v.free != null && v.free < v.total * 0.1;
        if (v.detail && !detail && !low) continue;
        const precision = v.total < 10 ? 2 : 1;
        metric(v.name + ' · 可用 / 总量',
          fmt(v.free, precision) + ' / ' + fmt(v.total, precision) + ' GiB', low);
      }
    }
    if (panel === 'network') {
      const rate = key => {
        const speeds = r?.accounts.map(v => v[key]);
        const total = fmt(speeds?.length ? speeds.reduce(sum, 0) : null, 2);
        return total === '—' ? total : (bad.includes('net') ? '~' : '') + total + (partial.includes('net') ? '*' : '');
      };
      for (const [label, prefix] of [['公网', 'ext'], ['内网', 'int']])
        metric('账户' + label + ' · 收 / 发', rate(prefix + '_rx') + ' / ' + rate(prefix + '_tx') + ' MB/s');
      metric('整机网卡 · 收 / 发', fmt(r?.nic?.[0], 2) + ' / ' + fmt(r?.nic?.[1], 2) + ' MB/s');
    }
    showRows(labels, data);
    set(
      'notes',
      (active && r?.active_window_seconds ? '显示当前或最近 ' + r.active_window_seconds + ' 秒有资源使用的账户。' : '') +
      (issues.length ? '~ 为上次读数，* 为部分统计，缺失值不计作零。' : '') +
      (panel === 'accounts'
        ? 'CPU 按逻辑核，内存按 PSS，读写与网络按 MB/s。点列名排序。' +
          (detail && r?.pool?.pressure ? '保护量按作业与作业外分别计算，借用量按匿名页和共享内存估算。空闲时可以借用。' : '')
        : panel === 'network'
          ? '单位 MB/s。' + (detail ? '账户统计为可归属的 TCP 流量估计，短连接和其他协议可能未计入。整机网卡包含其他流量。' : '')
          : (storage.length ? '扩展列按列名单位显示已用 / 上限。' : '单位 GiB。') +
            '临时剩余按个人额度计算，实际可用量还受共享临时盘剩余空间限制。NFS 读取已有快照。'),
    );
  }

  function searchHint(hint) {
    const input = byId('find');
    input.placeholder = hint;
    input.setAttribute('aria-label', hint);
  }
  function render() {
    if (panel === 'jobs-view') return;
    const term = byId('find').value.trim().toLowerCase();
    if (panel === 'npu') npu(term);
    else accountRows(term);
  }
  async function load() {
    clearTimeout(timer);
    if (pending || !accounts() || document.hidden) return;
    const remaining = nextLoad - performance.now();
    if (remaining > 0) {
      timer = setTimeout(load, Math.ceil(remaining));
      return;
    }
    pending = true;
    let delay = refreshMs;
    try {
      const res = await fetch('/api/resources', { cache: 'no-store', signal: AbortSignal.timeout(3500) });
      if (res.status === 202) {
        unavailable = !!resources;
        delay = 350;
      } else {
        if (!res.ok) throw Error();
        resources = await res.json();
        received = performance.now();
        unavailable = false;
      }
    } catch {
      unavailable = true;
    } finally {
      pending = false;
      nextLoad = performance.now() + delay;
      if (accounts() && !document.hidden) timer = setTimeout(load, delay);
    }
    if (accounts()) render();
  }
  function select() {
    const link = panelLinks.find((el) => el.hash === location.hash) || panelLinks[0];
    for (const el of panelLinks) {
      if (el === link) el.setAttribute('aria-current', 'page');
      else el.removeAttribute('aria-current');
    }
    if (panel) searches.set(panel, byId('find').value);
    panel = link.hash.slice(1);
    toggle.checked = detailed.has(panel);
    byId('storage-link').hidden = true;
    byId('quota-notices').open = false;
    order = 0;
    desc = false;
    nameColumn = false;
    byId('find').value = searches.get(panel) || '';
    if (panel === 'npu') searchHint('账户、Device 或 JobID');
    byId('jobs-panel').hidden = panel !== 'jobs-view';
    byId('monitor').hidden = panel === 'jobs-view';
    byId('interval').hidden = panel !== 'npu';
    byId('filter-active').hidden = !accounts();
    byId('quota-notices').hidden = true;
    byId('capacities').hidden = !accounts();
    trend.hidden = true;
    render();
    load();
  }
  window.addEventListener('hashchange', () => {
    select();
    document.dispatchEvent(new Event('panelchange'));
  });
  document.addEventListener('hardware', () => {
    if (panel === 'npu') render();
  });
  document.addEventListener('visibilitychange', () => {
    if (accounts() && !document.hidden) render();
    load();
  });
  compact.addEventListener('change', () => {
    if (panel === 'accounts') render();
  });
  byId('interval').onchange = render;
  byId('find').oninput = render;
  byId('active-only').onchange = render;
  select();
})();
