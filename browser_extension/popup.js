const BASE = "http://127.0.0.1:8790";

async function refresh() {
  const daemonEl = document.getElementById("daemon");
  const sessionEl = document.getElementById("session");
  const eventsEl = document.getElementById("events");
  const msgEl = document.getElementById("msg");
  try {
    const res = await fetch(`${BASE}/health`);
    const data = await res.json();
    daemonEl.textContent = data.state || "online";
    daemonEl.className = "badge ok";
    sessionEl.textContent = data.session || "待接收";
    eventsEl.textContent = String(data.events || 0);
    if (data.out_dir) {
      msgEl.textContent = `输出目录：${data.out_dir}`;
    }
  } catch {
    daemonEl.textContent = "未启动";
    daemonEl.className = "badge off";
    sessionEl.textContent = "-";
    eventsEl.textContent = "0";
    msgEl.textContent = "请先在本机运行 .\\livechat.cmd serve";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.getElementById("toggle");
  chrome.storage.local.get({ enabled: true }, (res) => {
    toggle.checked = Boolean(res.enabled);
  });
  toggle.addEventListener("change", () => {
    chrome.storage.local.set({ enabled: toggle.checked });
  });
  document.getElementById("refresh").addEventListener("click", refresh);
  document.getElementById("stop").addEventListener("click", async () => {
    const msgEl = document.getElementById("msg");
    try {
      const res = await fetch(`${BASE}/stop`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      const data = await res.json();
      msgEl.textContent = data.files?.summary ? `已输出：${data.files.summary}` : "已停止会话";
      refresh();
    } catch {
      msgEl.textContent = "本地服务未运行";
    }
  });
  refresh();
});
