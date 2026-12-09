const $ = id => document.getElementById(id);

let tabId = null;

function fmtTime(t) {
  const d = new Date(t);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function send(msg) {
  return new Promise(resolve => {
    if (tabId == null) return resolve({ ok: false, error: 'no-tab' });
    chrome.tabs.sendMessage(tabId, msg, res => {
      if (chrome.runtime.lastError) return resolve({ ok: false, error: chrome.runtime.lastError.message });
      resolve(res || { ok: false, error: 'empty' });
    });
  });
}

function render(st) {
  const running = !!(st && st.running);
  $('dot').className = 'dot' + (running ? ' on' : '');
  $('state').textContent = running ? '采集中' : '未运行';
  $('count').textContent = (st && st.count) || 0;
  $('room').textContent = st && st.room ? `直播间：${st.room}` : '';
  $('btnStart').disabled = running;
  $('btnStop').disabled = !running;

  const box = $('recent');
  const evs = (st && st.recent) || [];
  if (!evs.length) {
    box.innerHTML = '<div class="empty">还没有抓到事件。确认直播间开着、并且点过「开始采集」。</div>';
    return;
  }
  box.innerHTML = evs.map(e => {
    const body = e.kind === 'gift' ? `送出 ${e.gift}×${e.n}`
      : e.kind === 'role' ? `开通 ${e.role}`
      : e.kind === 'enter' ? '来了'
      : e.kind === 'follow' ? '关注了主播'
      : e.kind === 'rank' ? '点赞'
      : (e.text || '');
    return `<div class="ev"><span class="t">${fmtTime(e.t)}</span>` +
           `<span class="u">${escapeHtml(e.user || '')}</span>` +
           `<span class="x">${escapeHtml(body)}</span></div>`;
  }).join('');
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

async function refresh() {
  const st = await send({ type: 'dylc:status' });
  if (!st.ok) {
    $('hint').textContent = '当前页面不是抖音直播间。请打开 live.douyin.com 的直播间后再点插件图标。';
    $('btnStart').disabled = true;
    $('btnStop').disabled = true;
    $('btnExport').disabled = true;
    return;
  }
  render(st);
}

$('btnStart').onclick = async () => {
  const r = await send({ type: 'dylc:start' });
  if (!r.ok) $('hint').textContent = '启动失败：' + (r.error || '未知');
  setTimeout(refresh, 300);
};

$('btnStop').onclick = async () => {
  await send({ type: 'dylc:stop' });
  setTimeout(refresh, 200);
};

$('btnDoc').onclick = () => exportFiles(true);
$('btnAll').onclick = () => exportFiles(false);

async function exportFiles(onlyDoc) {
  const r = await send({ type: 'dylc:data' });
  if (!r.ok) {
    $('hint').textContent = '导出失败：' + (r.error || '未知');
    return;
  }
  const files = onlyDoc ? r.files.slice(0, 1) : r.files;
  for (const f of files) {
    const blob = new Blob([f.text], { type: f.mime + ';charset=utf-8' });
    const url = URL.createObjectURL(blob);
    try {
      // onlyDoc 时弹「另存为」，选一次桌面，Chrome 以后就记住这个位置
      await chrome.downloads.download({ url, filename: f.name, saveAs: onlyDoc });
    } catch (e) {
      $('hint').textContent = '已取消或下载失败：' + (e && e.message ? e.message : e);
      return;
    }
    setTimeout(() => URL.revokeObjectURL(url), 120000);
  }
  $('hint').textContent = onlyDoc
    ? `已导出 ${r.count} 条事件。若刚才选了桌面，文件就在桌面（Chrome 会记住位置）。`
    : `已导出 ${r.count} 条事件，三个文件在「下载」文件夹。`;
}

$('btnDiag').onclick = async () => {
  const r = await send({ type: 'dylc:diag' });
  if (!r.ok) { $('hint').textContent = '诊断失败：' + (r.error || '未知'); return; }
  const text = JSON.stringify({ when: new Date().toISOString(), n: r.n, unknowns: r.unknowns || [] }, null, 2);
  const blob = new Blob([text], { type: 'application/json;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  try {
    await chrome.downloads.download({ url, filename: 'dylc_diag.json', saveAs: false });
  } catch (e) {}
  setTimeout(() => URL.revokeObjectURL(url), 60000);
  $('hint').textContent = `诊断已导出（${r.n} 条没认出来的行），文件在「下载」文件夹：dylc_diag.json`;
};

$('btnClear').onclick = async () => {
  if (!confirm('清空已采集的事件？导出前不要点。')) return;
  await send({ type: 'dylc:clear' });
  setTimeout(refresh, 200);
};

// 每 2 秒刷新一次计数
setInterval(refresh, 2000);

chrome.tabs.query({ active: true, currentWindow: true }, tabs => {
  const t = tabs && tabs[0];
  if (t) tabId = t.id;
  refresh();
});
