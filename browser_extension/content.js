/**
 * 抖音网页版直播间 DOM 直读桥（零 OCR、零漏读）。
 * 安全边界：仅读取页面公开评论区 DOM 文本，仅向本机 127.0.0.1:8790/ingest 推送，不读 Cookie、不联网。
 */
(() => {
  "use strict";

  const INGEST_URL = "http://127.0.0.1:8790/ingest";
  const CHAT_SELECTORS = [
    ".webcast-chatroom___items",
    '[class*="webcast-chatroom___items"]',
    '[data-e2e="live-chat-list"]',
    '[class*="chatroom"] [class*="items"]',
  ];

  let enabled = true;
  let observer = null;
  let observedContainer = null;
  let sentCount = 0;
  const seenKeys = new Map(); // key -> timestamp ms

  // 读取开关状态
  if (chrome?.storage?.local) {
    chrome.storage.local.get({ enabled: true }, (res) => {
      enabled = Boolean(res.enabled);
    });
    chrome.storage.onChanged.addListener((changes) => {
      if (changes.enabled) {
        enabled = Boolean(changes.enabled.newValue);
      }
    });
  }

  function getRoomName() {
    const title = (document.title || "").replace(/\s*[-–|·]\s*抖音直播.*$/i, "").trim();
    return title || "网页直播";
  }

  function pruneSeen(now) {
    if (seenKeys.size < 400) return;
    for (const [k, t] of seenKeys.entries()) {
      if (now - t > 20000) seenKeys.delete(k);
    }
  }

  function cleanText(s) {
    return String(s || "")
      .replace(/\u200b/g, "")
      .replace(/\u00a0/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function parseMessageNode(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return null;
    const raw = cleanText(node.innerText || node.textContent || "");
    if (!raw || raw.length < 2) return null;

    // 跳过系统欢迎公告
    if (raw.includes("欢迎来到直播间") || raw.includes("抖音严禁") || raw.includes("理性消费")) {
      return null;
    }

    const room = getRoomName();

    // 1) 身份开通（会员/星守护/灯牌/舰长）
    if (
      (raw.includes("开通") || raw.includes("续费") || raw.includes("成为")) &&
      /(会员|守护|灯牌|舰长)/.test(raw)
    ) {
      const head = raw.split(/开通|续费|成为/)[0].replace(/恭喜|[!！]/g, "").trim();
      const role = raw.includes("会员")
        ? "会员"
        : raw.includes("星守护")
        ? "星守护"
        : raw.includes("灯牌")
        ? "粉丝团灯牌"
        : raw.includes("守护")
        ? "守护"
        : "舰长";
      if (head) {
        return { kind: "role", user: head, role, raw, room, conf: 1.0, source: "web_ext" };
      }
    }

    // 2) 进场
    if (raw.includes("加入了直播间") || raw.includes("进入直播间") || raw.endsWith("来了")) {
      const user = raw
        .replace(/加入了直播间|进入直播间/g, "")
        .replace(/来了$/, "")
        .trim();
      if (!user) return null;
      return { kind: "enter", user, raw, room, conf: 1.0, source: "web_ext" };
    }

    // 3) 关注
    if (raw.includes("关注了主播")) {
      const user = raw.replace("关注了主播", "").trim();
      if (!user) return null;
      return { kind: "follow", user, raw, room, conf: 1.0, source: "web_ext" };
    }

    // 4) 礼物
    const giftMatch = raw.match(/^(.+?)[：:]?\s*送出了\s*(.*?)\s*[×xX*]\s*(\d+)/);
    if (giftMatch) {
      const user = giftMatch[1].replace(/[：:]$/, "").trim();
      let gift = giftMatch[2].trim();
      if (!gift) {
        const img = node.querySelector("img[alt]");
        if (img) gift = cleanText(img.getAttribute("alt"));
      }
      const n = Math.max(1, parseInt(giftMatch[3], 10) || 1);
      if (user && gift) {
        return { kind: "gift", user, gift, n, raw, room, conf: 1.0, source: "web_ext" };
      }
    }

    // 5) 弹幕（按第一个冒号切分）
    const colonIdx = raw.search(/[：:]/);
    if (colonIdx > 0) {
      const user = raw.slice(0, colonIdx).trim();
      const text = raw.slice(colonIdx + 1).trim() || "（表情/图片）";
      if (user) {
        return { kind: "chat", user, text, raw, room, conf: 1.0, source: "web_ext" };
      }
    }

    return null;
  }

  async function pushEvent(ev) {
    if (!enabled) return;
    const now = Date.now();
    const key = `${ev.kind}|${ev.user}|${ev.text || ev.gift || ev.role || ""}|${ev.n || ""}`;
    const prev = seenKeys.get(key);
    if (prev && now - prev < 3000) return;
    seenKeys.set(key, now);
    pruneSeen(now);

    try {
      const resp = await fetch(INGEST_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...ev, t_epoch: now / 1000 }),
      });
      if (resp.ok) {
        sentCount += 1;
      }
    } catch {
      // 本地 livechat serve 未启动时静默忽略，不打扰页面观看
    }
  }

  function findChatContainer() {
    for (const sel of CHAT_SELECTORS) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    // 启发式兜底：找子节点里有多条「用户名：内容」或「来了」的滚动容器
    const candidates = document.querySelectorAll("div");
    let best = null;
    let bestHits = 2;
    for (const el of candidates) {
      if (el.children.length < 3 || el.children.length > 200) continue;
      let hits = 0;
      for (let i = 0; i < Math.min(el.children.length, 20); i += 1) {
        const txt = cleanText(el.children[i].textContent || "");
        if (txt.length > 2 && txt.length < 160 && (/[：:]/.test(txt) || txt.endsWith("来了") || txt.includes("送出了"))) {
          hits += 1;
        }
      }
      if (hits > bestHits) {
        bestHits = hits;
        best = el;
      }
    }
    return best;
  }

  function attachObserver() {
    const container = findChatContainer();
    if (!container || container === observedContainer) return;

    if (observer) observer.disconnect();
    observedContainer = container;

    // 首次绑定时将当前屏幕已有条目登记为历史，避免开场灌入旧消息
    const now = Date.now();
    for (const child of Array.from(container.children)) {
      const ev = parseMessageNode(child);
      if (ev) {
        const key = `${ev.kind}|${ev.user}|${ev.text || ev.gift || ev.role || ""}|${ev.n || ""}`;
        seenKeys.set(key, now);
      }
    }

    observer = new MutationObserver((mutations) => {
      for (const m of mutations) {
        for (const added of m.addedNodes) {
          if (added.nodeType !== Node.ELEMENT_NODE) continue;
          const ev = parseMessageNode(added);
          if (ev) {
            pushEvent(ev);
          } else if (added.children && added.children.length > 0) {
            for (const sub of Array.from(added.children)) {
              const subEv = parseMessageNode(sub);
              if (subEv) pushEvent(subEv);
            }
          }
        }
      }
    });

    observer.observe(container, { childList: true, subtree: true });
    console.info("[livechat-web] 已挂接评论区 DOM 容器，推送至", INGEST_URL);
  }

  chrome?.runtime?.onMessage?.addListener((msg, _sender, sendResponse) => {
    if (msg?.type === "livechat_page_status") {
      sendResponse({
        attached: Boolean(observedContainer && document.contains(observedContainer)),
        room: getRoomName(),
        sentCount,
        enabled,
      });
    }
  });

  // 定期检查切换直播间后的容器重建
  attachObserver();
  setInterval(() => {
    if (!observedContainer || !document.contains(observedContainer)) {
      observedContainer = null;
      attachObserver();
    }
  }, 2000);
})();
