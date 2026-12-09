"""零依赖 stdio MCP Server（JSON-RPC 2.0）。

提供工具：
  - livechat_status
  - livechat_events
  - livechat_stats
  - livechat_start
  - livechat_stop

优先连接本地 HTTP 守护服务（127.0.0.1:8790）；若守护服务未运行，
自动回退到进程内 LiveChatService，确保开箱即用。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from . import __version__
from .config import load_config, parse_roi_str
from .service import LiveChatService

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "livechat_status",
        "description": "查询抖音直播弹幕采集器当前状态：是否在运行、已采集条数、OCR 延迟、ROI 与输出路径。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "livechat_events",
        "description": "读取近期采集到的直播弹幕/礼物/关注/进场事件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_seq": {"type": "integer", "description": "只返回 seq 大于此值的新事件", "default": 0},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["chat", "gift", "enter", "follow", "rank", "sys"]},
                    "description": "按事件类型过滤，例如 ['chat', 'gift']",
                },
                "limit": {"type": "integer", "description": "最多返回条数（1-2000）", "default": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "livechat_stats",
        "description": "获取指定时间窗口内的弹幕速率、礼物汇总与活跃用户榜。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "window": {"type": "number", "description": "统计窗口秒数，默认 60", "default": 60},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "livechat_start",
        "description": "启动抖音 PC 客户端直播弹幕/礼物实时采集（自动找窗口、定位评论区、自检并落盘）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"type": "string", "description": "主播名或场次标题", "default": "抖音直播"},
                "hwnd": {"type": "integer", "description": "可选：指定抖音窗口句柄"},
                "roi": {"type": "string", "description": "可选：手动指定评论区 ROI，格式 x,y,w,h"},
                "minutes": {"type": "number", "description": "可选：定时采集分钟数，0 为手动停止", "default": 0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "livechat_stop",
        "description": "停止当前直播弹幕采集，写入礼物汇总与统计表，并返回落盘文件路径。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


class LiveChatMCPServer:
    def __init__(self, http_base: str = "http://127.0.0.1:8790") -> None:
        self.http_base = http_base.rstrip("/")
        self._local_service: Optional[LiveChatService] = None

    def _get_local_service(self) -> LiveChatService:
        if self._local_service is None:
            self._local_service = LiveChatService(load_config())
        return self._local_service

    def _http_call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        url = f"{self.http_base}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return json.loads(exc.read().decode("utf-8"))
            except Exception:
                return {"ok": False, "error": f"HTTP {exc.code}"}
        except (urllib.error.URLError, OSError, TimeoutError):
            return None

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        args = arguments or {}
        if name == "livechat_status":
            res = self._http_call("GET", "/health")
            return res if res is not None else self._get_local_service().get_health()

        if name == "livechat_events":
            since_seq = int(args.get("since_seq", 0))
            limit = int(args.get("limit", 100))
            kinds = args.get("kinds")
            params: Dict[str, Any] = {"since_seq": since_seq, "limit": limit}
            if kinds:
                params["kinds"] = ",".join(kinds)
            res = self._http_call("GET", "/events?" + urllib.parse.urlencode(params))
            return res if res is not None else self._get_local_service().get_events(
                since_seq=since_seq, kinds=kinds, limit=limit
            )

        if name == "livechat_stats":
            window = float(args.get("window", 60))
            res = self._http_call("GET", f"/stats?window={window}")
            return res if res is not None else self._get_local_service().get_stats(window_s=window)

        if name == "livechat_start":
            res = self._http_call("POST", "/start", args)
            if res is not None:
                return res
            roi = parse_roi_str(args["roi"]) if args.get("roi") else None
            return self._get_local_service().start(
                room=str(args.get("room") or "抖音直播"),
                hwnd=int(args["hwnd"]) if args.get("hwnd") else None,
                roi=roi,
                auto=True,
                minutes=float(args.get("minutes") or 0.0),
            )

        if name == "livechat_stop":
            res = self._http_call("POST", "/stop", {})
            return res if res is not None else self._get_local_service().stop()

        return {"ok": False, "error": f"未知工具: {name}"}

    def handle_request(self, req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notifications have no id and expect no response
        if method and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "douyin-livechat", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                result = self.call_tool(tool_name, tool_args)
                is_err = not bool(result.get("ok", True))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False, indent=2),
                            }
                        ],
                        "isError": is_err,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def run_stdio(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            resp = self.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main(port: int = 8790) -> None:
    server = LiveChatMCPServer(http_base=f"http://127.0.0.1:{port}")
    server.run_stdio()


if __name__ == "__main__":
    main()
