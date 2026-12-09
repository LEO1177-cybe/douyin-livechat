# 抖音网页版弹幕直读扩展（零 OCR / 零漏读）

当你改用 Chrome / Edge 在 `https://live.douyin.com/` 看直播时，加载此扩展可直接从页面 DOM 监听弹幕、礼物与身份事件，实时推送到本地 `http://127.0.0.1:8790/ingest`，自动复用 `livechat` 的名字归并、2 秒重弹幕合并与 `直播记录.md` / `弹幕.csv` / `events.jsonl` / `摘要.json` 落盘能力。

## 使用步骤

1. 在 `D:\抖音弹幕采集` 启动本地回环接收服务：
   ```powershell
   .\livechat.cmd serve
   ```
2. 在 Chrome / Edge 打开 `chrome://extensions`（或 `edge://extensions`），打开右上角**开发者模式**。
3. 点击**加载已解压的扩展程序**，选择目录 `D:\抖音弹幕采集\browser_extension`。
4. 打开任意 `https://live.douyin.com/<房间号>` 页面，扩展会自动挂接评论区并推送至本机；点击扩展图标可查看状态或一键**结束并出文档**。

## 安全边界
- 权限仅限 `https://live.douyin.com/*` 与 `http://127.0.0.1:8790/*`
- 不读取 Cookie、不注入账号凭据、不发起任何外网请求
