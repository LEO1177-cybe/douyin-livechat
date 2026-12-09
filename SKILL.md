---
name: douyin-livechat
description: 抖音 PC 客户端直播弹幕与礼物实时采集。用户说「开始记录这场直播」「采集抖音弹幕」「看看刚才弹幕说了什么」「结束直播记录」时使用。纯本地运行，不录屏、不登录、不上传。
---

# 抖音直播弹幕实时采集

把 Windows 上「抖音 PC 客户端」直播间右侧评论区实时转成结构化本地文档：
- `直播记录.md`（给人看：时间 · 发送者 · 内容 + 礼物汇总 + 统计；不含进场噪声）
- `弹幕.csv`（UTF-8 BOM，Excel 直接打开，含进场）
- `events.jsonl`（机器读：带 `seq` / `ts` / `t_epoch` / `offset_s` / `conf` / `session`）

> 澄清：本工具不是录屏，也不登录抖音。只通过 Windows Graphics Capture 每 ~200 ms 截一张评论区静止图，OCR 后立即丢弃，不落图片也不产生视频。

## 一句话对应命令

使用虚拟环境解释器 `D:/抖音弹幕采集/.venv/Scripts/python.exe`（在 `D:\抖音弹幕采集` 目录下执行）：

### 1) 开始记录这场直播（推荐后台常驻）
```powershell
.\.venv\Scripts\python.exe -m livechat watch --auto --room "主播名" --detach
```
或先自检窗口和评论区：
```powershell
.\.venv\Scripts\python.exe -m livechat find-window
```

### 2) 查询状态 / 近期弹幕 / 实时统计
```powershell
.\.venv\Scripts\python.exe -m livechat status
.\.venv\Scripts\python.exe -m livechat tail --kinds chat,gift --since 5m
```
或直接调本地回环 HTTP 接口（`127.0.0.1:8790`）：
- `GET  http://127.0.0.1:8790/health`
- `GET  http://127.0.0.1:8790/events?since_seq=0&kinds=chat,gift&limit=200`
- `GET  http://127.0.0.1:8790/stats?window=60`
- `GET  http://127.0.0.1:8790/stream`（SSE 实时推送）

### 3) 结束记录并出文档
```powershell
.\.venv\Scripts\python.exe -m livechat stop
```
停止后会自动写入「礼物汇总」与「统计」，并返回 `D:\抖音弹幕采集\产出\<YYYY-MM-DD_HH-MM>_<主播名>\` 下的文件路径。

### 4) 作为 MCP Server 接入任意 Agent
```powershell
.\.venv\Scripts\python.exe -m livechat mcp
```
暴露 5 个工具：`livechat_start`、`livechat_status`、`livechat_events`、`livechat_stats`、`livechat_stop`。

## 注意事项
- 抖音 PC 客户端窗口请保持**最大化**（宽度 < 1600px 时右侧评论列会被裁切缺字）。
- 仅支持右侧评论区；画面上飞过的飘屏弹幕与图片/表情正文无法还原（表情记为 `（表情/图片）`）。
- 窗口临时最小化或关闭时，服务会自动进入 `paused` 状态，窗口恢复后自动续采，不会重复写入旧消息。
