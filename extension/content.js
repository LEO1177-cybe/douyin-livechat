/* 抖音直播弹幕采集 · content script
 *
 * 为什么不用 class 选择器：抖音每次构建都会重新生成 hash class（pHyWCPl7 这种），
 * 硬编码必然失效。这里改为「按文本形态识别」：
 *      用户：内容           → chat
 *      用户 送出 礼物 ×N     → gift
 *      用户 来了             → enter
 *      用户 关注了主播        → follow
 *      用户 开通了X会员       → role
 * 再配合「学习评论区容器」：统计新增节点落在哪个父容器里，命中最多的那个当评论区，
 * 之后只收该容器内的节点，避免把排行榜/礼物栏的字也当成弹幕。
 */
(() => {
  if (window.__dylc) return;

  const GIFT_WORDS = [
    // 小心心 / 常见小额
    '小心心', '玫瑰', '棒棒糖', '大啤酒', '炸鸡', '花花', '玫瑰之约',
    // 中档
    '比心兔兔', '热气球', '跑车', '私人飞机', '抖音1号', '抖音一号', '保时捷', '嘉年华',
    // 高价值
    '星海倾城', '荣耀之巅', '乘风破浪', '携手登顶', '披荆斩棘', '星光织梦', '星之所向', '星夜之约',
    '为你加冕', '为你打call', '鼓力全开', '神秘人', '摩天轮', '火箭', '时光胶囊',
    // 身份类（也常以礼物流水出现）
    '粉丝团灯牌', '灯牌', '点亮粉丝团', '粉丝团', '会员', '守护', '星守护', '超级星'
  ];

  const S = window.__dylc = {
    running: false,
    t0: 0,
    events: [],
    seen: new Map(),      // dedupe: key -> ts
    votes: new Map(),     // parentEl -> hit count
    chatRoot: null,
    rootEl: null,
    observer: null,
    room: '',
    unknowns: [],
    processed: new WeakSet()
  };

  const now = () => Date.now();
  const MAX_EVENTS = 60000;
  const INGEST_URL = 'http://127.0.0.1:8790/ingest';
  S.forward = false;   // 本机后端在跑时才为 true

  /* 可选：把事件同步推给本机 livechat 后端（127.0.0.1:8790）。
     后端没开就自动关掉这条路，扩展仍然能独立工作、独立导出。 */
  async function probeBackend() {
    try {
      const r = await fetch('http://127.0.0.1:8790/health', { cache: 'no-store' });
      S.forward = r.ok;
    } catch (e) {
      S.forward = false;
    }
    return S.forward;
  }

  function forward(ev) {
    if (!S.forward) return;
    try {
      fetch(INGEST_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          kind: ev.kind, user: ev.user, text: ev.text, gift: ev.gift, n: ev.n,
          role: ev.role, room: S.room, t_epoch: ev.t / 1000, source: 'extension'
        })
      }).catch(() => { S.forward = false; });
    } catch (e) { S.forward = false; }
  }

  // ---------- 文本 → 事件 ----------
  /* 礼物名常常不在文字里，而在礼物图标的 alt/title 上 */
  function altGift(el) {
    if (!el || !el.querySelectorAll) return '';
    const alts = [];
    for (const img of el.querySelectorAll('img')) {
      const a = (img.getAttribute('alt') || img.getAttribute('title') || '').trim();
      if (a && a.length <= 24) alts.push(a);
    }
    const hit = alts.find(a => GIFT_WORDS.some(g => a.includes(g)));
    if (hit) return hit;
    return alts.find(a => a.length <= 12 && !/^[\d\s.]+$/.test(a)) || '';
  }

  /* 礼物名统一：各种灯牌写法都记成「粉丝团灯牌」 */
  function canonGift(g) {
    if (!g) return '';
    // 抖音礼物行里带着价格（"2钻"、"5200钻"），不能当成礼物名
    g = g.replace(/^[\d.]+\s*钻\s*/, '').replace(/\s*[\d.]+\s*钻$/, '').trim();
    if (!g || /^[\d.]+\s*钻?$/.test(g)) return '';
    if (/灯牌|点亮粉丝团/.test(g)) return '粉丝团灯牌';
    if (/星守护/.test(g)) return '星守护';
    return g;
  }

  /* 兜底：文案里出现礼物词就认，用户名取礼物词之前的部分 */
  function giftByWord(t, el) {
    const word = GIFT_WORDS.find(g => t.includes(g)) || altGift(el);
    if (!word) return null;
    let user = t.includes(word) ? t.slice(0, t.indexOf(word)) : '';
    for (let i = 0; i < 3; i++) {
      user = user.replace(/[\s·\-—:：,，]+$/, '');
      user = user.replace(/(?:送出了?|送了?|赠送了?|送给主播|点亮了?|加入了?|开通了?|获得了?|续费了?|购买了?|领取了?|抽中了?|赢得了?)$/, '');
    }
    user = user.trim();
    if (!user || user.length > 24) return null;
    let n = 1;
    const cm = t.match(/[×xX*]\s*(\d+)/);
    if (cm) n = parseInt(cm[1], 10) || 1;
    return { kind: 'gift', user, gift: canonGift(word), n: Math.max(1, n) };
  }

  function classify(raw, el) {
    const t = (raw || '').replace(/\s+/g, ' ').trim();
    if (!t || t.length > 180) return null;
    // 计时器 / 时长 之类的时间文本不要
    if (/^\d{1,2}:\d{2}(:\d{2})?$/.test(t)) return null;

    // 1) 带冒号的「用户：内容」一律先判为弹幕。
    //    顺序很关键：如果先判送礼/进场，「陈泽：我送出过礼物吗」会被当成送礼、
    //    「王五：来了来了」会被当成进场事件。
    let m = t.match(/^(.{1,24}?)\s*[：:]\s*(.{1,150})$/s);
    if (m) {
      const user = m[1].trim();
      const text = m[2].trim();
      if (!user || !text) return null;
      if (/^\d{1,2}:\d{2}$/.test(user) || /在线观众|贡献用户|等级用户|全部/.test(user)) return null;
      // 「XX：为主播点赞了」这种也当噪音丢掉
      if (/^(为|给)?主播点赞了?$/.test(text) || /^点赞了?$/.test(text)) return null;
      // 「用户A：来了」「来啦」「进入直播间」——进场信息，不进发言
      if (/^(来了|来啦|进入了?直播间|进入直播间了?)$/.test(text)) return null;
      // 「谪仙：送出了 粉丝团灯牌 × 1」——冒号后面其实是礼物播报，按礼物记
      const gm = text.match(/^(?:送出了?|送了?|赠送了?|点亮了?|加入了?|获得了?)\s*(.{1,20}?)(?:\s*[×xX*]\s*(\d+))?$/);
      if (gm) {
        const w = GIFT_WORDS.find(g => gm[1].includes(g)) || gm[1];
        if (w && w.length <= 20) return { kind: 'gift', user, gift: canonGift(w), n: gm[2] ? parseInt(gm[2], 10) || 1 : 1 };
      }
      return { kind: 'chat', user, text };
    }

    // 2) 送礼：用户 送出了/送出/赠送 礼物[ ×N]
    m = t.match(/^(.{1,24}?)\s*(?:送出了?|赠送了?|送给主播)\s*(.{1,24}?)(?:\s*[×xX*]\s*(\d+))?$/);
    if (m) {
      const user = m[1].trim();
      let gift = (m[2] || '').trim();
      const n = m[3] ? parseInt(m[3], 10) : 1;
      const nm = gift.match(/^(.+?)\s*(\d+)$/);
      if (nm && !m[3]) gift = nm[1];
      gift = canonGift(gift) || altGift(el) || '礼物';
      if (user) return { kind: 'gift', user, gift, n: Math.max(1, n) };
    }

    // 3) 开通/续费身份（必须排在礼物兜底之前，否则「开通了月度会员」会被当成送礼）
    m = t.match(/^(.{1,24}?)\s*(?:开通了?|成为|续费了?|升级为)\s*(.{1,20})$/);
    if (m) {
      const role = m[2].trim().replace(/^(了|的)\s*/, '').trim();
      if (/(会员|守护|灯牌|粉丝团|舰长|贵族|星)/.test(role)) return { kind: 'role', user: m[1].trim(), role };
    }

    // 3b) 兜底：文案里出现礼物/灯牌词就认（抖音的写法不止「送出」，
    //     还有「点亮了粉丝团灯牌」「加入粉丝团」「获得 xxx」等）
    const word = giftByWord(t, el);
    if (word) return word;

    // 4) 进场
    m = t.match(/^(.{1,24}?)\s*(?:来了|进入了?直播间|来啦)$/);
    if (m) return { kind: 'enter', user: m[1].trim() };

    // 5) 关注
    m = t.match(/^(.{1,24}?)\s*(?:关注了?主播|关注了直播间)/);
    if (m) return { kind: 'follow', user: m[1].trim() };

    // 6) 点赞这类噪音直接丢（不记录、不参与排序）
    return null;
  }

  function sigOf(ev) {
    return [ev.kind, ev.user, ev.text || '', ev.gift || '', ev.n || 1].join('|');
  }

  function push(ev, el) {
    // 去重：同一条内容 + 同一 y 坐标，10 秒内只算一次（React 重渲染会重复插入同一行）
    let y = 0;
    try { y = Math.round((el && el.getBoundingClientRect().y || 0) / 4); } catch (e) {}
    const key = sigOf(ev) + '|' + y;
    const ts = now();
    const last = S.seen.get(key);
    if (last && ts - last < 10000) return false;
    S.seen.set(key, ts);
    if (S.seen.size > 5000) {
      for (const [k, v] of S.seen) { if (ts - v > 30000) S.seen.delete(k); }
    }

    ev.t = ts;
    S.events.push(ev);
    if (S.events.length > MAX_EVENTS) S.events.splice(0, S.events.length - MAX_EVENTS);
    forward(ev);
    return true;
  }

  // ---------- 评论区学习 ----------
  function voteRoot(el) {
    const p = el.parentElement;
    if (!p) return;
    const c = (S.votes.get(p) || 0) + 1;
    S.votes.set(p, c);
    if (!S.chatRoot || c > (S.votes.get(S.chatRoot) || 0) + 5) S.chatRoot = p;
  }

  function inChatArea(el) {
    if (!S.chatRoot) return true;
    return S.chatRoot.contains(el) || el.contains(S.chatRoot);
  }

  /* 备用解析：有些页面把「昵称」「内容」拆成两个子元素，innerText 里没有冒号。
     只在已确定评论区之后启用，避免把别的 UI 拆错。 */
  function classifyStructured(el) {
    if (!S.chatRoot || !S.chatRoot.contains(el)) return null;
    const kids = [...el.children].filter(k => ((k.innerText || '').trim().length > 0));
    if (kids.length < 2) return null;
    const user = (kids[0].innerText || '').trim();
    const text = kids.slice(1).map(k => (k.innerText || '').trim()).filter(Boolean).join(' ').trim();
    if (!user || !text) return null;
    if (user.length > 24 || text.length > 150) return null;
    if (/[：:]$/.test(user)) return null;
    if (/^\d{1,2}:\d{2}/.test(user)) return null;
    if (/在线观众|贡献用户|等级用户/.test(user)) return null;
    return { kind: 'chat', user, text };
  }

  // ---------- 处理新增节点 ----------
  function handleElement(el) {
    if (!el || el.nodeType !== 1) return;
    if (S.processed.has(el)) return;
    if (el.id && el.id.startsWith('dylc')) return;

    // 太高的容器不是单行
    let rect;
    try { rect = el.getBoundingClientRect(); } catch (e) { return; }
    if (rect.height > 140 || rect.width < 60) return;

    const raw = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const ev = classify(raw, el) || classifyStructured(el);
    if (!ev) {
      // 诊断：像礼物/灯牌但没认出来的行，留下来供排查
      if (raw && raw.length < 160 && /送|礼|灯牌|粉丝团|钻|守护|会员|加入|点亮/.test(raw) && inChatArea(el)) {
        if (S.unknowns.length < 300) {
          S.unknowns.push({ t: raw, alt: altGift(el), cls: (el.className || '').toString().slice(0, 40), html: el.outerHTML.slice(0, 500) });
        }
      }
      return;
    }
    // 注意：不再用 chatRoot 硬过滤。抖音的礼物行和聊天行可能在不同容器里，
    // 之前把礼物容器误当成评论区，导致聊天全被丢掉。classify 本身已经够严格了。
    if (push(ev, el)) {
      if (ev.kind === 'chat') voteRoot(el);   // 只用聊天行投票，避免礼物容器抢到
      S.processed.add(el);
      if (S.events.length % 5 === 1) persist();
    }
  }

  function walk(root) {
    if (!root || root.nodeType !== 1) return;
    handleElement(root);
    // 只有「容器」才往下钻，避免每层都算一遍
    if (root.children && root.children.length && root.children.length <= 40) {
      for (const k of root.children) { if (!S.processed.has(k)) handleElement(k); }
    }
  }

  function onMutations(muts) {
    if (!S.running) return;
    for (const m of muts) {
      for (const n of m.addedNodes) {
        if (n.nodeType !== 1) continue;
        walk(n);
      }
    }
  }

  // ---------- 生命周期 ----------
  function start() {
    if (S.running) return;
    S.running = true;
    S.t0 = S.t0 || now();
    S.chatRoot = null;
    S.votes.clear();
    S.room = (document.title || '').replace(/\s*-\s*抖音.*$/, '').trim() || ('room' + (location.pathname.match(/\d+/) || [''])[0]);
    if (S.observer) S.observer.disconnect();
    S.observer = new MutationObserver(onMutations);
    S.observer.observe(document.body, { childList: true, subtree: true });
    probeBackend();   // 后端在跑就同步推送，没跑就只做本地记录
    // 先把已经渲染出来的历史行扫一遍（只取当前可见的，作为起点）
    try { for (const el of document.body.querySelectorAll('div')) handleElement(el); } catch (e) {}
    persist();
    console.log('[dylc] 开始采集', S.room);
  }

  function stop() {
    if (!S.running) return;
    S.running = false;
    if (S.observer) { S.observer.disconnect(); S.observer = null; }
    persist();
    console.log('[dylc] 停止采集，共', S.events.length, '条');
  }

  // ---------- 持久化 ----------
  let persistTimer = null;
  function persist() {
    if (persistTimer) return;
    persistTimer = setTimeout(() => {
      persistTimer = null;
      try {
        chrome.storage.local.set({
          dylc: {
            running: S.running, t0: S.t0, room: S.room,
            events: S.events.slice(-20000), total: S.events.length, ts: now()
          }
        });
      } catch (e) {}
    }, 800);
  }

  // ---------- 导出 ----------
  const pad = n => String(n).padStart(2, '0');
  const hhmmss = t => { const d = new Date(t); return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`; };
  const isoLocal = t => { const d = new Date(t); return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${hhmmss(t)}`; };

  function aggregate(events) {
    const chat = {}, gifts = {}, roles = {}, counts = { chat:0, gift:0, enter:0, follow:0, role:0, rank:0, sys:0 };
    const giftTypes = {};
    for (const e of events) {
      counts[e.kind] = (counts[e.kind] || 0) + 1;
      if (!e.user) continue;
      if (e.kind === 'chat') chat[e.user] = (chat[e.user] || 0) + 1;
      if (e.kind === 'gift') {
        gifts[e.user] = gifts[e.user] || {};
        gifts[e.user][e.gift] = (gifts[e.user][e.gift] || 0) + (e.n || 1);
        giftTypes[e.gift] = (giftTypes[e.gift] || 0) + (e.n || 1);
      }
      if (e.kind === 'role') {
        roles[e.user] = roles[e.user] || [];
        if (!roles[e.user].includes(e.role)) roles[e.user].push(e.role);
      }
    }
    return { chat, gifts, roles, counts, giftTypes };
  }

  function buildMarkdown(events, room, t0) {
    const { chat, gifts, roles, counts, giftTypes } = aggregate(events);
    const users = new Set([...Object.keys(chat), ...Object.keys(gifts), ...Object.keys(roles)]);
    const last = events.length ? events[events.length - 1].t : now();
    const dur = Math.round((last - t0) / 1000);
    const out = [];
    out.push(`# 抖音直播弹幕记录 · ${room}\n`);
    out.push(`- 直播间：${room}`);
    out.push(`- 开始：${isoLocal(t0)}`);
    out.push(`- 结束：${isoLocal(last)}`);
    out.push(`- 时长：${Math.floor(dur / 60)} 分 ${dur % 60} 秒`);
    out.push(`- 事件：${events.length} 条（弹幕 ${counts.chat || 0} / 礼物 ${counts.gift || 0} / 进场 ${counts.enter || 0} / 身份 ${counts.role || 0}）\n`);

    out.push('## 发言排行（按弹幕次数）\n');
    out.push('| # | 用户 | 弹幕 | 礼物 / 身份 |');
    out.push('|---|---|---|---|');
    const ranked = Object.entries(chat).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    ranked.forEach(([u, c], i) => {
      const ex = [];
      for (const [g, n] of Object.entries(gifts[u] || {}).sort((a, b) => b[1] - a[1])) ex.push(`🎁 ${g}×${n}`);
      for (const r of roles[u] || []) ex.push(`⭐ ${r}`);
      out.push(`| ${i + 1} | ${u} | ${c} | ${ex.join('；') || '—'} |`);
    });

    const silent = [...new Set([...Object.keys(gifts), ...Object.keys(roles)])].filter(u => !chat[u]);
    if (silent.length) {
      out.push('\n### 只送礼/只开身份（未发言）\n');
      out.push('| 用户 | 礼物 / 身份 |');
      out.push('|---|---|');
      for (const u of silent) {
        const ex = [];
        for (const [g, n] of Object.entries(gifts[u] || {})) ex.push(`🎁 ${g}×${n}`);
        for (const r of roles[u] || []) ex.push(`⭐ ${r}`);
        out.push(`| ${u} | ${ex.join('；') || '—'} |`);
      }
    }

    if (Object.keys(giftTypes).length) {
      out.push('\n## 礼物汇总\n');
      out.push('| 礼物 | 数量 |');
      out.push('|---|---|');
      for (const [g, n] of Object.entries(giftTypes).sort((a, b) => b[1] - a[1])) out.push(`| ${g} | ${n} |`);
    }

    out.push('\n## 统计\n');
    out.push('| 项 | 值 |');
    out.push('|---|---|');
    out.push(`| 发言用户数 | ${Object.keys(chat).length} |`);
    out.push(`| 参与者总数 | ${users.size} |`);
    out.push(`| 弹幕条数 | ${counts.chat || 0} |`);
    out.push(`| 礼物件数 | ${Object.values(giftTypes).reduce((a, b) => a + b, 0)} |`);
    out.push(`| 进场次数 | ${counts.enter || 0} |`);

    out.push('\n## 各用户的弹幕（按发言次数排序）\n');
    const byUser = new Map();
    for (const e of events) {
      if (!e.user || e.kind === 'enter') continue;
      if (!byUser.has(e.user)) byUser.set(e.user, []);
      byUser.get(e.user).push(e);
    }
    const order = Object.keys(chat).sort((a, b) => chat[b] - chat[a] || a.localeCompare(b));
    order.forEach((u, i) => {
      const list = (byUser.get(u) || []).filter(e => e.kind === 'chat');
      out.push(`### ${i + 1}. ${u} · ${chat[u]} 条\n`);
      const shown = list.slice(0, 500);
      for (const e of shown) {
        const tag = e.kind === 'gift' ? `🎁 送出 ${e.gift}×${e.n}`
          : e.kind === 'role' ? `⭐ 开通 ${e.role}`
          : e.kind === 'follow' ? '关注了主播'
          : e.kind === 'rank' ? '为主播点赞'
          : (e.text || '');
        out.push(`- ${hhmmss(e.t)} ${tag}`);
      }
      if (list.length > shown.length) out.push(`- …（还有 ${list.length - shown.length} 条，见文末流水）`);
      out.push('');
    });

    out.push('\n## 弹幕流水\n');
    for (const e of events) {
      if (e.kind === 'enter') continue;
      const tag = e.kind === 'gift' ? `[礼物] ${e.user} 送出 ${e.gift}×${e.n}`
        : e.kind === 'role' ? `[身份] ${e.user} 开通 ${e.role}`
        : e.kind === 'follow' ? `[关注] ${e.user}`
        : e.kind === 'rank' ? `[点赞] ${e.user}`
        : `${e.user}：${e.text}`;
      out.push(`- [${hhmmss(e.t)}] ${tag}`);
    }
    return out.join('\n') + '\n';
  }

  function buildCSV(events) {
    const esc = v => `"${String(v == null ? '' : v).replace(/"/g, '""')}"`;
    const lines = ['时间,类型,用户,内容,礼物,数量'];
    for (const e of events) {
      if (e.kind === 'enter') continue;
      lines.push([hhmmss(e.t), e.kind, e.user, e.text || '', e.gift || '', e.gift ? (e.n || 1) : ''].map(esc).join(','));
    }
    return '\uFEFF' + lines.join('\r\n') + '\r\n';
  }

  function buildSummary(events, room, t0) {
    const { chat, gifts, roles, counts, giftTypes } = aggregate(events);
    const users = new Set([...Object.keys(chat), ...Object.keys(gifts), ...Object.keys(roles)]);
    const last = events.length ? events[events.length - 1].t : now();
    const ranking = [...users].map(u => ({
      user: u, chat: chat[u] || 0, gifts: gifts[u] || {}, gift_items: Object.values(gifts[u] || {}).reduce((a, b) => a + b, 0), roles: roles[u] || []
    })).sort((a, b) => b.chat - a.chat || b.gift_items - a.gift_items || a.user.localeCompare(b.user))
      .map((r, i) => ({ rank: i + 1, ...r }));
    return {
      source: 'douyin-web-extension',
      room,
      started_at: isoLocal(t0),
      ended_at: isoLocal(last),
      duration_s: Math.round((last - t0) / 1000),
      totals: { events: events.length, ...counts, unique_users: users.size,
                gifts_by_type: Object.fromEntries(Object.entries(giftTypes).sort((a, b) => b[1] - a[1])) },
      ranking
    };
  }

  function download(name, text, mime) {
    const blob = new Blob([text], { type: mime + ';charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = name; a.style.display = 'none';
    document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(url); a.remove(); }, 5000);
  }

  function buildHTML(events, room, t0) {
    const { chat, gifts, roles, counts, giftTypes } = aggregate(events);
    const users = new Set([...Object.keys(chat), ...Object.keys(gifts), ...Object.keys(roles)]);
    const last = events.length ? events[events.length - 1].t : now();
    const dur = Math.round((last - t0) / 1000);
    const esc = s => String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

    // 礼物 → 谁送的：{礼物: [[用户, 件数], ...]}
    const giftSenders = {};
    for (const [u, gm] of Object.entries(gifts)) {
      for (const [g, n] of Object.entries(gm)) {
        (giftSenders[g] = giftSenders[g] || []).push([u, n]);
      }
    }
    const giftRows = Object.entries(giftTypes).sort((a, b) => b[1] - a[1])
      .map(([g, n]) => {
        const senders = (giftSenders[g] || []).sort((a, b) => b[1] - a[1])
          .map(([u, k]) => `${esc(u)}×${k}`).join('、');
        return `<tr><td>${esc(g)}</td><td class="c">${n}</td><td class="xu">${senders}</td></tr>`;
      }).join('');

    const byUser = new Map();
    for (const e of events) {
      if (!e.user || e.kind === 'enter') continue;
      if (!byUser.has(e.user)) byUser.set(e.user, []);
      byUser.get(e.user).push(e);
    }
    // 所有出现过的人（发言的、只送礼的、只开身份的、只关注/点赞的）
    const allUsers = [...new Set(events.filter(e => e.user && e.kind !== 'enter').map(e => e.user))];
    const gcount = u => Object.values(gifts[u] || {}).reduce((a, b) => a + b, 0);
    const giftEvts = u => (byUser.get(u) || []).filter(e => e.kind === 'gift').length;
    // 名次 = 发言条数 + 送礼条数（只送礼没发言的人也有名次，不会沉底）
    const score = u => (chat[u] || 0) + giftEvts(u);
    const ordered = allUsers.sort((a, b) =>
      score(b) - score(a) || gcount(b) - gcount(a) || a.localeCompare(b));

    const userLines = ordered.map(u => {
      // 发言块里只放弹幕原文，礼物/身份/关注交给礼物汇总
      const list = (byUser.get(u) || []).filter(e => e.kind === 'chat');
      if (!list.length) {
        return `<div class="ug"><div class="cl"><span class="cn">${esc(u)}：</span>` +
               `<span class="ct czero">（只送了礼物 / 未发言）</span></div></div>`;
      }
      const lines = list.slice(0, 800).map((e, idx) => {
        const head = idx === 0 ? `<span class="cn">${esc(u)}：</span>` : `<span class="cn"></span>`;
        return `<div class="cl">${head}<span class="ct">${esc(e.text)}</span><span class="ctime">${hhmmss(e.t)}</span></div>`;
      }).join('');
      const more = list.length > 800 ? `<div class="cl"><span class="cn"></span><span class="ct">…还有 ${list.length - 800} 条</span></div>` : '';
      return `<div class="ug">${lines}${more}</div>`;
    }).join('');

    const flow = events.filter(e => e.kind !== 'enter').map(e => {
      const tag = e.kind === 'gift' ? `<b class="g">[礼物]</b> ${esc(e.user)} 送出 ${esc(e.gift)}×${e.n}`
        : e.kind === 'role' ? `<b class="g">[身份]</b> ${esc(e.user)} 开通 ${esc(e.role)}`
        : e.kind === 'follow' ? `<b class="g">[关注]</b> ${esc(e.user)}`
        : e.kind === 'rank' ? `<b class="g">[点赞]</b> ${esc(e.user)}`
        : `<span class="fu">${esc(e.user)}：</span>${esc(e.text)}`;
      return `<div class="fl"><span class="ft">${hhmmss(e.t)}</span>${tag}</div>`;
    }).join('');

    return `<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>抖音直播弹幕总结 · ${esc(room)}</title>
<style>
  * { box-sizing: border-box; }
  body { margin: 0; padding: 32px 20px 60px; background: #f6f7f9; color: #1b1d23;
         font: 14px/1.6 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; }
  .wrap { max-width: 960px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 6px; }
  .meta { color: #6b7280; font-size: 13px; margin-bottom: 26px; }
  h2 { font-size: 16px; margin: 30px 0 10px; padding-left: 10px; border-left: 4px solid #2e6df6; }
  table { width: 100%; border-collapse: collapse; background: #fff; border-radius: 8px; overflow: hidden;
          box-shadow: 0 1px 3px rgba(0,0,0,.06); font-size: 13.5px; }
  th, td { padding: 9px 12px; text-align: left; border-bottom: 1px solid #eef0f4; }
  th { background: #fafbfc; font-weight: 600; color: #4b5563; }
  tr:last-child td { border-bottom: 0; }
  td.n { width: 46px; color: #9ca3af; font-variant-numeric: tabular-nums; }
  td.c { width: 70px; font-variant-numeric: tabular-nums; font-weight: 600; }
  td.u { font-weight: 600; color: #111827; }
  td.x { color: #4b5563; }
  .cards { display: flex; gap: 12px; flex-wrap: wrap; margin-top: 8px; }
  .card { flex: 1; min-width: 130px; background: #fff; border-radius: 8px; padding: 12px 14px;
          box-shadow: 0 1px 3px rgba(0,0,0,.06); }
  .card .k { color: #6b7280; font-size: 12px; }
  .card .v { font-size: 20px; font-weight: 700; font-variant-numeric: tabular-nums; }
  .fl { padding: 3px 0; border-bottom: 1px dashed #f0f2f5; font-size: 13px; }
  .fl .ft { color: #9ca3af; margin-right: 8px; font-variant-numeric: tabular-nums; }
  .fu { color: #2e6df6; }
  .g { color: #d97706; }
  .xu { color: #4b5563; }
  .cgift { color: #d97706; font-weight: 600; }
  .crole { color: #7c3aed; font-weight: 600; }
  .cfol { color: #059669; }
  .crank { color: #9ca3af; }
  .czero { color: #9ca3af; font-weight: 400; font-style: normal; font-size: 12px; }
  .ug { background: #fff; border-radius: 8px; padding: 10px 16px; margin-bottom: 10px;
        box-shadow: 0 1px 3px rgba(0,0,0,.06); }
  .cl { display: flex; align-items: baseline; gap: 6px; padding: 1px 0; font-size: 13.5px; line-height: 1.6; }
  .cn { flex: 0 0 9em; text-align: right; color: #2e6df6; font-weight: 600; white-space: nowrap;
        overflow: hidden; text-overflow: ellipsis; }
  .ct { flex: 1; word-break: break-word; }
  .ctime { flex: 0 0 auto; color: #ccd0d8; font-size: 11px; font-variant-numeric: tabular-nums; }
  details summary { cursor: pointer; color: #6b7280; font-size: 13px; margin-bottom: 8px; }
  .foot { margin-top: 40px; color: #9ca3af; font-size: 12px; }
  @media print { body { background: #fff; padding: 0; } table, .card { box-shadow: none; } }
</style></head><body><div class="wrap">
<h1>抖音直播弹幕总结 · ${esc(room)}</h1>
<div class="meta">${isoLocal(t0)} → ${isoLocal(last)} &nbsp;·&nbsp; 时长 ${Math.floor(dur / 60)} 分 ${dur % 60} 秒 &nbsp;·&nbsp; 共 ${events.length} 条事件</div>

<div class="cards">
  <div class="card"><div class="k">发言用户</div><div class="v">${Object.keys(chat).length}</div></div>
  <div class="card"><div class="k">弹幕条数</div><div class="v">${counts.chat || 0}</div></div>
  <div class="card"><div class="k">礼物件数</div><div class="v">${Object.values(giftTypes).reduce((a, b) => a + b, 0)}</div></div>
  <div class="card"><div class="k">参与者总数</div><div class="v">${users.size}</div></div>
</div>

${giftRows ? `<h2>礼物汇总</h2>
<table><thead><tr><th style="width:180px">礼物</th><th style="width:80px">数量</th><th>谁送的</th></tr></thead><tbody>${giftRows}</tbody></table>` : ''}

<h2>弹幕（按用户，条数从多到少）</h2>
${userLines || '<div class="ug">没有抓到弹幕</div>'}

<h2>全量流水（按时间）</h2>
<details><summary>展开 ${events.length} 条</summary>
<div>${flow || '<div class="fl">没有抓到内容</div>'}</div>
</details>

<div class="foot">由「抖音直播弹幕采集」扩展在本机生成，数据未上传。</div>
</div></body></html>`;
  }

  function buildAll() {
    const events = S.events;
    if (!events.length) return { ok: false, error: '还没有采集到任何事件' };
    const d = new Date(S.t0 || now());
    const stamp = `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}_${pad(d.getHours())}-${pad(d.getMinutes())}`;
    const base = `抖音弹幕_${stamp}`;
    return {
      ok: true,
      count: events.length,
      base,
      files: [
        { name: `${base}_弹幕总结.html`, mime: 'text/html', text: buildHTML(events, S.room, S.t0) },
        { name: `${base}_直播记录.md`, mime: 'text/markdown', text: buildMarkdown(events, S.room, S.t0) },
        { name: `${base}_弹幕.csv`, mime: 'text/csv', text: buildCSV(events) },
        { name: `${base}_摘要.json`, mime: 'application/json', text: JSON.stringify(buildSummary(events, S.room, S.t0), null, 2) }
      ]
    };
  }

  // ---------- 与 popup 通信 ----------
  chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
    try {
      if (msg.type === 'dylc:status') {
        sendResponse({ ok: true, running: S.running, count: S.events.length, room: S.room, t0: S.t0,
                       recent: S.events.slice(-6), hasChatRoot: !!S.chatRoot });
      } else if (msg.type === 'dylc:start') {
        start(); sendResponse({ ok: true, running: S.running });
      } else if (msg.type === 'dylc:stop') {
        stop(); sendResponse({ ok: true, running: S.running, count: S.events.length });
      } else if (msg.type === 'dylc:data' || msg.type === 'dylc:export') {
        sendResponse(buildAll());
      } else if (msg.type === 'dylc:diag') {
        sendResponse({ ok: true, n: S.unknowns.length, unknowns: S.unknowns });
      } else if (msg.type === 'dylc:clear') {
        S.events = []; S.seen.clear(); S.unknowns = []; S.t0 = S.running ? now() : 0; persist();
        sendResponse({ ok: true });
      } else {
        sendResponse({ ok: false, error: 'unknown' });
      }
    } catch (e) {
      sendResponse({ ok: false, error: String(e) });
    }
    return true;
  });

  // 页面刷新后自动接着采集（如果上次是在运行状态）
  try {
    chrome.storage.local.get('dylc', r => {
      const st = r && r.dylc;
      if (st && st.running && st.events && st.events.length) {
        S.events = st.events; S.t0 = st.t0 || now(); S.room = st.room || '';
        start();
      }
    });
  } catch (e) {}

  console.log('[dylc] content script ready');
  // 调试用句柄（控制台里 __dylc._start() 可手动起）
  S._start = start; S._stop = stop; S._export = exportAll;
  S._debug = { buildMarkdown, buildCSV, buildSummary, element: () => S.chatRoot };
})();
