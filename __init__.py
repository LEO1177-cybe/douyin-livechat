"""Hermes Agent 插件薄壳入口（纯标准库，不依赖项目 .venv 中的第三方包）。

放置于项目根目录（与 plugin.yaml 同级），当目录被链接或复制到
`$HERMES_HOME/plugins/livechat/` 时，Hermes 自动调用 `register(ctx)`
注册 `plugin.yaml` 中声明的 5 个工具。

所有实际采集工作通过本地回环 HTTP（127.0.0.1:8790）交由 `.venv` 中的
`python -m livechat serve` 守护进程完成。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_DIR = Path(__file__).resolve().parent
DEFAULT_HTTP_BASE = os.environ.get("LIVECHAT_HTTP_BASE", "http://127.0.0.1:8790").rstrip("/")
DEFAULT_PORT = int(urllib.parse.urlparse(DEFAULT_HTTP_BASE).port or 8790)


def _find_venv_python() -> str:
    env_py = os.environ.get("LIVECHAT_PYTHON", "").strip()
    if env_py and Path(env_py).is_file():
        return env_py
    for candidate in (
        PLUGIN_DIR / ".venv" / "Scripts" / "python.exe",
        Path(r"D:\抖音弹幕采集\.venv\Scripts\python.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "python"


def _find_project_dir() -> Path:
    if (PLUGIN_DIR / "livechat").is_dir():
        return PLUGIN_DIR
    fallback = Path(r"D:\抖音弹幕采集")
    if (fallback / "livechat").is_dir():
        return fallback
    return PLUGIN_DIR


def _http_call(
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    base: str = DEFAULT_HTTP_BASE,
    timeout: float = 15.0,
) -> Optional[Dict[str, Any]]:
    url = f"{base.rstrip('/')}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def _ensure_daemon(base: str = DEFAULT_HTTP_BASE) -> bool:
    if _http_call("GET", "/health", base=base, timeout=1.5) is not None:
        return True
    port = int(urllib.parse.urlparse(base).port or DEFAULT_PORT)
    py = _find_venv_python()
    cwd = _find_project_dir()
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
    try:
        subprocess.Popen(
            [py, "-m", "livechat", "serve", "--port", str(port)],
            cwd=str(cwd),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    except OSError:
        return False

    for _ in range(40):
        time.sleep(0.25)
        if _http_call("GET", "/health", base=base, timeout=1.0) is not None:
            return True
    return False


TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "livechat_start",
        "description": "启动抖音 PC 客户端直播弹幕/礼物实时采集（自动找窗口、定位评论区、预热并落盘）。",
        "parameters": {
            "type": "object",
            "properties": {
                "room": {"type": "string", "description": "主播名或场次标题，默认「抖音直播」"},
                "minutes": {"type": "number", "description": "可选：定时采集分钟数（预热不计入时长），0 为手动停止"},
                "hwnd": {"type": "integer", "description": "可选：指定抖音窗口句柄"},
                "roi": {"type": "string", "description": "可选：手动指定评论区 ROI（x,y,w,h）"},
            },
            "required": [],
        },
    },
    {
        "name": "livechat_status",
        "description": "查询抖音直播弹幕采集器当前状态：是否在跑、帧数、FPS、det/rec 耗时、事件数与输出目录。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "livechat_events",
        "description": "读取近期采集到的直播弹幕/礼物/身份/关注/进场事件。",
        "parameters": {
            "type": "object",
            "properties": {
                "since_seq": {"type": "integer", "description": "只返回 seq 大于此值的新事件，默认 0"},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "按类型过滤，如 ['chat', 'gift', 'role']",
                },
                "limit": {"type": "integer", "description": "最多返回条数（1-2000），默认 100"},
            },
            "required": [],
        },
    },
    {
        "name": "livechat_stats",
        "description": "获取近期弹幕速率、礼物汇总与活跃发言用户统计。",
        "parameters": {
            "type": "object",
            "properties": {
                "window": {"type": "number", "description": "统计时间窗口（秒），默认 60"},
            },
            "required": [],
        },
    },
    {
        "name": "livechat_stop",
        "description": "停止当前采集，完成名字归并与 2 秒重弹幕合并，输出 直播记录.md / 弹幕.csv / events.jsonl / 摘要.json。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


def _make_handler(tool_name: str, http_base: str):
    def _handler(args: Optional[Dict[str, Any]] = None, **_kwargs: Any) -> str:
        params = dict(args or {})
        if tool_name == "livechat_start":
            if not _ensure_daemon(http_base):
                return json.dumps(
                    {"ok": False, "error": f"无法启动本地 livechat 服务（{http_base}）"},
                    ensure_ascii=False,
                )
            body: Dict[str, Any] = {
                "room": str(params.get("room") or "抖音直播"),
                "auto": True,
                "minutes": float(params.get("minutes") or 0.0),
            }
            if params.get("hwnd"):
                body["hwnd"] = int(params["hwnd"])
            if params.get("roi"):
                body["roi"] = str(params["roi"])
            res = _http_call("POST", "/start", body=body, base=http_base, timeout=30.0)
            return json.dumps(res or {"ok": False, "error": "启动请求无响应"}, ensure_ascii=False)

        if tool_name == "livechat_status":
            res = _http_call("GET", "/health", base=http_base, timeout=5.0)
            if res is None:
                res = {"ok": True, "state": "offline", "message": "livechat 服务当前未运行"}
            return json.dumps(res, ensure_ascii=False)

        if tool_name == "livechat_events":
            qs: Dict[str, Any] = {
                "since_seq": int(params.get("since_seq", 0)),
                "limit": int(params.get("limit", 100)),
            }
            kinds = params.get("kinds")
            if isinstance(kinds, list) and kinds:
                qs["kinds"] = ",".join(str(k) for k in kinds)
            elif isinstance(kinds, str) and kinds.strip():
                qs["kinds"] = kinds.strip()
            res = _http_call("GET", "/events?" + urllib.parse.urlencode(qs), base=http_base, timeout=5.0)
            return json.dumps(
                res or {"ok": False, "error": "livechat 服务未运行"},
                ensure_ascii=False,
            )

        if tool_name == "livechat_stats":
            win = float(params.get("window", 60.0))
            res = _http_call("GET", f"/stats?window={win}", base=http_base, timeout=5.0)
            return json.dumps(
                res or {"ok": False, "error": "livechat 服务未运行"},
                ensure_ascii=False,
            )

        if tool_name == "livechat_stop":
            res = _http_call("POST", "/stop", body={}, base=http_base, timeout=20.0)
            return json.dumps(
                res or {"ok": False, "error": "livechat 服务未运行"},
                ensure_ascii=False,
            )

        return json.dumps({"ok": False, "error": f"未知工具: {tool_name}"}, ensure_ascii=False)

    return _handler


def register(ctx: Any) -> None:
    """Hermes Agent 插件注册入口：注册 plugin.yaml 声明的 5 个 livechat 工具。"""
    http_base = DEFAULT_HTTP_BASE
    cfg = getattr(ctx, "config", None)
    if isinstance(cfg, dict) and cfg.get("http_base"):
        http_base = str(cfg["http_base"]).rstrip("/")

    for spec in TOOL_SPECS:
        name = spec["name"]
        ctx.register_tool(
            name=name,
            toolset="livechat",
            schema=spec,
            handler=_make_handler(name, http_base),
        )
