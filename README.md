# 抖音直播弹幕实时采集 (`livechat`)

从抖音直播间里实时读出右侧评论列，落成本地文档：谁说了什么、谁送了什么礼物，并附礼物汇总与统计。

> **安全边界**：纯本机运行，不录屏、不切片、不读 Cookie、不修改抖音目录、不联网上传；本地 HTTP/SSE 接口严格绑定回环地址 `127.0.0.1`。

## 两条路线，先选一条

| | **A. 浏览器扩展**（推荐） | **B. 客户端 OCR**（本仓库主体） |
|---|---|---|
| 装什么 | `extension/` 目录，**20 KB，秒装** | Python 3.12 + 590 MB 依赖 |
| 在哪看播 | 浏览器 `live.douyin.com`（**需登录**） | 抖音 PC 客户端（`douyin.exe`） |
| 名字准确率 | DOM 原文，**100%** | 靠 OCR，偶尔错字 |
| 漏抓 | **0**（MutationObserver 事件级） | 8 fps 采样，密集房会漏 |
| 产出 | md / csv / json 一键下载 | 同样四个文件，实时落盘 + 本地 HTTP/MCP |
| 适合 | 只想拿弹幕写文案 | 需要常驻服务 / 给 Agent 调用 / 离线回放 |

- **路线 A** → 见 [`extension/README.md`](extension/README.md)，装完点「开始采集」就行。
- **路线 B** → 继续往下看。


## 核心能力

| 能力 | 状态 | 说明 |
|---|---|---|
| 模块化核心管线 | ✅ `livechat/` | 窗口探测 / ROI 自动定位 / 徽章掩膜 / GPU+CPU OCR / 行重建 / 解析纠错 / TailDiffer 去重 / 实时落盘 |
| 自动找抖音窗口 + 自动定位评论区 + 自检 | ✅ `livechat find-window` / `--auto` | 垂直阶跃投影 + Hough 检测 + 宽表回退 + `config.json` 按尺寸缓存 + 3 秒 OCR 自检 |
| 窗口异常自恢复 | ✅ `livechat/service.py` | 最小化/关闭进入 `paused`，恢复后重置视图续采且不重复写旧消息 |
| CLI 统一入口 | ✅ `python -m livechat` / `livechat.cmd` | `watch` / `serve` / `status` / `tail` / `stop` / `export` / `find-window` / `mcp` |
| 本地 HTTP + SSE | ✅ `127.0.0.1:8790` | `/health` `/events` `/stream` `/stats` `/start` `/stop` `/ingest` `/shutdown` |
| 跨 Agent 接入 | ✅ MCP + Skill + Plugin | 零依赖 stdio MCP Server（5 个工具）+ `SKILL.md` + `plugin.yaml` |
| 回归测试 | ✅ `tests/test_replay.py` | 离线 286 帧回放验证 + 单元/HTTP/MCP 集成测试 |

## 在新机器上安装（Windows 10 1903+ / 11）

前置：Python 3.11+（推荐 3.12）、抖音 PC 客户端。

```powershell
git clone https://github.com/LEO1177-cybe/douyin-livechat.git
cd douyin-livechat
powershell -ExecutionPolicy Bypass -File .\setup.ps1            # 有 NVIDIA 显卡
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -CpuOnly   # 没显卡，纯 CPU
```

三个必踩的坑（`setup.ps1` 已经处理，手工装时务必注意）：

1. **`rapidocr-onnxruntime` 必须加 `--no-deps`**：它依赖 plain `onnxruntime`，会和
   `onnxruntime-gpu` 写进同一个 `onnxruntime/` 目录互相覆盖，GPU 直接失效（140 ms/帧 → 2.5 s/帧）。
2. **别用 onnxruntime 1.19 那代 CPU 内核**：det 要 2.8 s/帧；1.22 只要 0.3 s。
3. **GPU 需要 CUDA 12 + cuDNN 9**。不想装 CUDA 就把 `LIVECHAT_CUDA_DLL_DIR` 指向一个含
   `cudnn_*.dll`/`cublas*.dll` 的目录（例如某个 PyTorch 环境的 `torch\lib`），否则自动回落 CPU。

装完自检：

```powershell
.\livechat.cmd find-window        # 打开抖音进直播间、窗口最大化后跑，输出 RESULT {json}
```

## 快速开始

在 `D:\抖音弹幕采集` 目录下运行（可直接用 `livechat.cmd` 或 `.venv\Scripts\python.exe -m livechat`）：

```powershell
# 1) 自动找窗口 + 定位评论区 + OCR 自检（输出 RESULT {json}）
.\livechat.cmd find-window

# 2) 开始实时采集（前台，Ctrl+C 停止并写汇总表）
.\livechat.cmd watch --auto --room 主播名

# 2b) 或后台常驻启动（推荐给 Agent 使用）
.\livechat.cmd watch --auto --room 主播名 --detach
.\livechat.cmd status
.\livechat.cmd tail --kinds chat,gift --since 5m
.\livechat.cmd stop

# 3) 离线回放验证（只读 cache\frames，不会修改数据集）
.\livechat.cmd watch --offline cache\frames --out cache\offline_out --room 回归测试
```

### 产物结构

每次采集写入 `D:\抖音弹幕采集\产出\<YYYY-MM-DD_HH-MM>_<主播名>\`：

- `直播记录.md`：给人看，含 **发言排行（按弹幕次数）**、只送礼/未发言名单、礼物汇总表与统计（进场不进正文）
- `摘要.json`：机器读的汇总，`ranking[]`（用户 / 弹幕数 / 礼物明细 / 身份）+ `totals` + `aliases`（OCR 名字变体归并记录），Agent 只读这一个文件就能写文案
- `弹幕.csv`：UTF-8 BOM（Excel 直接打开，标准 CSV 转义），列：`时间,类型,用户,内容,礼物,数量`
- `events.jsonl`：机器读，每行含 `seq` / `kind` / `user` / `text` / `gift` / `n` / `conf` / `raw` / `ts`（含本地时区）/ `t_epoch` / `offset_s` / `session`

从已有 `events.jsonl` 重新导出文档：
```powershell
.\livechat.cmd export --session 2026-12-08 --format md,csv
```

## 本地 HTTP + SSE 接口（任何脚本/Agent 可消费）

只绑定 `127.0.0.1:8790`：

```powershell
curl http://127.0.0.1:8790/health
curl "http://127.0.0.1:8790/events?since_seq=0&kinds=chat,gift&limit=200"
curl "http://127.0.0.1:8790/stats?window=60"
curl -N http://127.0.0.1:8790/stream
```

- `POST /start` `{"room": "主播名"}` — 启动采集
- `POST /stop` — 停止并写入汇总表
- `POST /ingest` — 预留给网页版浏览器扩展推送结构化弹幕（仅本机回环）

## MCP Server 接入

```json
{
  "command": "D:/抖音弹幕采集/.venv/Scripts/python.exe",
  "args": ["-m", "livechat", "mcp"]
}
```

提供工具：`livechat_status`、`livechat_events`、`livechat_stats`、`livechat_start`、`livechat_stop`。

## 目录结构

```
D:\抖音弹幕采集\
├─ livechat\            核心 Python 包（config/window/preprocess/ocr/rebuild/parse/dedupe/writer/service/http_api/mcp_server/cli）
├─ tools\               兼容入口与调参/探测脚本（find_window.py / live_collect.py / debug_*.py / live_record.py / live_bench.py）
├─ tests\               回归与单元测试（test_replay.py）
├─ gifts.txt            可编辑礼物词表（OCR 首字缺失纠错）
├─ plugin.yaml          Hermes 插件薄壳声明
├─ SKILL.md             Agent 技能说明
├─ livechat.cmd         Windows 快捷命令行入口
├─ cache\frames\        60 秒真实回放夹具（286 帧 + index.jsonl，只读勿删改）
├─ cache\samples\       调参用样本截图
└─ 产出\                每次采集的文档目录
```

## 已知限制

- 一屏约显示 13 行，**极快房间（>200 条/分）会漏**
- **飘屏弹幕**（飞过视频画面的渲染层）不在评论列里，读不到
- 图片/表情评论记为 `（表情/图片）`
- 抖音 PC 客户端窗口请**最大化**（宽度 < 1600px 时评论列右侧被裁会缺字）
- 抖音改版（布局/字号/徽章样式变化）可在 `config.json` 中调整 ROI 与徽章列参数，或在 `gifts.txt` 中追加新礼物

## 环境说明

Python 3.12 venv（`.venv`），依赖见 `requirements.txt`。
GPU 模式自动通过 `os.add_dll_directory` 借用 `D:\AI\miniconda3\envs\comfyui\Lib\site-packages\torch\lib` 下的 cudnn9/cublas12（可用环境变量 `LIVECHAT_CUDA_DLL_DIR` 覆盖），启动后自动校验 `CUDAExecutionProvider`；若不可用则自动回退 CPU 模式并限频到 1 fps 且给出提示。
