"""统一命令行入口：watch / serve / status / tail / stop / export / find-window / mcp。"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

from .config import DEFAULT_OUT_DIR, load_config, parse_roi_str, save_config
from .http_api import LiveChatHTTPServer
from .mcp_server import LiveChatMCPServer
from .ocr import OCREngine
from .preprocess import crop_roi, detect_roi_with_meta, mask_badges, save_image_bgr, suggest_roi_by_size
from .service import LiveChatService, process_offline
from .window import check_window_width, find_douyin_window, grab_single_frame_bgr
from .writer import export_session


def _http_request(
    port: int,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    url = f"http://127.0.0.1:{port}{path}"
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
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return {"ok": False, "error": f"无法连接本地服务 127.0.0.1:{port}（{exc}）"}


def _parse_since_seconds(spec: str) -> Optional[float]:
    if not spec:
        return None
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", spec.lower())
    if not m:
        raise ValueError(f"无法解析时间范围: {spec!r}（示例：30s / 5m / 1h）")
    val = float(m.group(1))
    unit = m.group(2) or "s"
    mul = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    return val * mul


def _format_event_line(ev: Dict[str, Any]) -> str:
    ts = str(ev.get("ts", ""))
    hhmmss = ts[11:19] if len(ts) >= 19 else ts
    kind = ev.get("kind", "")
    if kind == "chat":
        return f"{hhmmss}  {ev.get('user', '?')}：{ev.get('text', '')}"
    if kind == "gift":
        return f"{hhmmss}  [礼物] {ev.get('user', '?')} 送出 {ev.get('gift', '')} ×{ev.get('n', 1)}"
    if kind == "enter":
        return f"{hhmmss}  [进场] {ev.get('user', '')}"
    if kind == "follow":
        return f"{hhmmss}  [关注] {ev.get('user', '')}"
    return f"{hhmmss}  [{kind}] {ev.get('text', ev.get('raw', ''))}"


def cmd_find_window(args: argparse.Namespace) -> int:
    cfg = load_config()
    win = find_douyin_window(title_hint=args.title)
    if win is None:
        res = {"ok": False, "error": "未找到抖音 PC 客户端窗口（douyin.exe）"}
        print("RESULT " + json.dumps(res, ensure_ascii=False))
        return 1

    warnings = []
    if win.minimized:
        warnings.append("抖音窗口已最小化，请还原并最大化后再采集")
    else:
        w_warn = check_window_width(win.w, cfg.min_window_width)
        if w_warn:
            warnings.append(w_warn)

    roi = suggest_roi_by_size(win.w, win.h)
    roi_source = "table"
    rec_skip_top = cfg.skip_top
    self_check: Dict[str, Any] = {}

    if not win.minimized:
        frame = grab_single_frame_bgr(win.hwnd, timeout_s=3.5)
        if frame is not None:
            fh, fw = frame.shape[:2]
            roi, roi_source, rec_skip_top = detect_roi_with_meta(frame, cfg, use_cache=not args.no_cache)
            if args.save_preview:
                crop = crop_roi(frame, roi)
                save_image_bgr(args.save_preview, crop)
            if not args.no_ocr:
                eng = OCREngine(cfg)
                warnings.extend(eng.warnings)
                crop = crop_roi(frame, roi)
                active_crop = crop[rec_skip_top:, :] if rec_skip_top > 0 and crop.shape[0] > rec_skip_top + 40 else crop
                eng.warmup(active_crop)
                work, n_badges = mask_badges(
                    active_crop,
                    v_thr=cfg.badge_v_thr,
                    bg_dist=cfg.badge_bg_dist,
                    min_h=cfg.badge_min_h,
                    fill_thr=cfg.badge_fill_thr,
                    solid_col_thr=cfg.badge_solid_col_thr,
                )
                boxes, timings = eng.ocr_bgr_detailed(work, skip_top=0)
                if rec_skip_top > 0:
                    for b in boxes:
                        b["y0"] += rec_skip_top
                        b["y1"] += rec_skip_top
                self_check = eng.self_check_boxes(boxes, skip_top=rec_skip_top)
                self_check["det_ms"] = timings["det_ms"]
                self_check["rec_ms"] = timings["rec_ms"]
                self_check["ocr_ms"] = timings["total_ms"]
                self_check["warmup_ms"] = eng.warmup_ms
                self_check["badges_masked"] = n_badges
                self_check["using_cuda"] = eng.using_cuda
                if self_check["ok"]:
                    cfg.set_cached_roi(fw, fh, roi, skip_top=rec_skip_top)
                    save_config(cfg)
                elif self_check.get("reason"):
                    warnings.append(self_check["reason"])
        else:
            warnings.append("WGC 抓取单帧超时，已按窗口尺寸给出建议 ROI")

    result = {
        "ok": True,
        "window": win.to_dict(),
        "roi": list(roi),
        "roi_str": ",".join(str(v) for v in roi),
        "roi_source": roi_source,
        "skip_top": rec_skip_top,
        "self_check": self_check,
        "warnings": warnings,
    }
    print("RESULT " + json.dumps(result, ensure_ascii=False))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port
    service = LiveChatService(cfg)
    server = LiveChatHTTPServer(service, host="127.0.0.1", port=port)

    def _handle_sig(_signum, _frame):
        service.stop()
        server.close()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    print(f"livechat HTTP+SSE 服务已启动：http://127.0.0.1:{server.port}", flush=True)
    server.serve_forever()
    return 0


def _ensure_daemon_running(port: int) -> bool:
    health = _http_request(port, "GET", "/health", timeout=1.5)
    if health.get("ok"):
        return True

    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
    subprocess.Popen(
        [sys.executable, "-m", "livechat", "serve", "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    for _ in range(40):
        time.sleep(0.25)
        health = _http_request(port, "GET", "/health", timeout=1.0)
        if health.get("ok"):
            return True
    return False


def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port

    # 离线回放模式：直接同步跑完并汇报
    if args.offline:
        res = process_offline(
            frames_dir=args.offline,
            out_root=args.out or cfg.out_dir,
            title=args.room,
            config=cfg,
            mask=not args.no_mask,
            skip_top=args.skip_top,
            limit=args.limit,
        )
        print(
            f"\nframes={res['frames']} (ocr={res['frames_ocr']}, skipped={res['frames_skipped']}) "
            f"events={res['events']} badges_masked={res['badges_masked']} cuda={res['using_cuda']}"
        )
        print(
            f"warmup={res['warmup_ms']}ms  det_p50={res['det_ms_p50']}ms  rec_p50={res['rec_ms_p50']}ms  "
            f"ocr_avg={res['ocr_ms_avg']}ms  ocr_p50={res['ocr_ms_p50']}ms  ocr_p90={res['ocr_ms_p90']}ms  "
            f"ocr_fps={res['ocr_fps']}"
        )
        print("out ->", res["out_dir"])
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    # 后台常驻模式
    if args.detach:
        if not _ensure_daemon_running(port):
            print(json.dumps({"ok": False, "error": f"启动后台服务 127.0.0.1:{port} 失败"}, ensure_ascii=False))
            return 1
        body: Dict[str, Any] = {
            "room": args.room,
            "auto": True,
            "minutes": args.minutes,
            "strict_self_check": bool(args.strict_self_check),
        }
        if args.hwnd:
            body["hwnd"] = args.hwnd
        if args.roi:
            body["roi"] = args.roi
        if args.out:
            body["out"] = args.out
        if args.record:
            body["record"] = args.record
        res = _http_request(port, "POST", "/start", body=body, timeout=30.0)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    # 前台运行模式（同时默认挂本地 HTTP+SSE，方便其他 Agent/脚本查询）
    roi = parse_roi_str(args.roi) if args.roi else None
    service = LiveChatService(cfg)
    http_server: Optional[LiveChatHTTPServer] = None
    if not args.no_http:
        try:
            http_server = LiveChatHTTPServer(service, host="127.0.0.1", port=port)
            http_server.start_background()
            print(f"[livechat] 本地 HTTP/SSE: http://127.0.0.1:{http_server.port}", flush=True)
        except OSError as exc:
            print(f"[livechat] 提示：端口 {port} 已被占用（{exc}），继续纯前台采集", flush=True)

    res = service.start(
        room=args.room,
        hwnd=args.hwnd,
        roi=roi,
        auto=True,
        minutes=args.minutes,
        out_root=args.out,
        record_dir=args.record,
        mask=not args.no_mask,
        skip_top=args.skip_top,
        strict_self_check=bool(args.strict_self_check),
    )
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2), file=sys.stderr)
        if http_server is not None:
            http_server.close()
        return 1

    print(
        f"[livechat] 预热完成({res.get('warmup_ms', 0)}ms)，开始采集 session={res['session']} "
        f"hwnd={res['hwnd']} roi={res['roi']} ({res['roi_source']}, skip_top={res.get('skip_top', 0)}) "
        f"cuda={res['using_cuda']}",
        flush=True,
    )
    print(f"[livechat] 输出目录：{res['out_dir']}", flush=True)
    for w in res.get("warnings") or []:
        print(f"[livechat] 警告：{w}", flush=True)

    sub_q = service.subscribe_sse()
    try:
        while service.get_health()["state"] in ("starting", "running", "paused"):
            try:
                ev = sub_q.get(timeout=0.5)
                if ev.get("kind") != "enter" or args.show_enter:
                    print(_format_event_line(ev), flush=True)
            except Exception:
                continue
    except KeyboardInterrupt:
        print("\n[livechat] 收到停止信号，正在写入礼物汇总与统计...", flush=True)
    finally:
        service.unsubscribe_sse(sub_q)
        summary = service.stop()
        if http_server is not None:
            http_server.close()

    print(
        f"[livechat] 采集完成：frames={summary['frames']} (ocr={summary.get('frames_ocr', 0)}, "
        f"skipped={summary.get('frames_skipped', 0)}) events={summary['events']} "
        f"det_p50={summary.get('det_ms_p50', 0)}ms rec_p50={summary.get('rec_ms_p50', 0)}ms "
        f"ocr_p50={summary['ocr_ms_p50']}ms",
        flush=True,
    )
    files = summary.get("files") or {}
    for k in ("md", "csv", "jsonl", "summary"):
        if files.get(k):
            print(f"  {k:7s} -> {files[k]}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port
    res = _http_request(port, "GET", "/health", timeout=3.0)
    if args.json or not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1
    print(
        f"状态={res['state']}  会话={res['session'] or '-'}  "
        f"帧数={res['frames']} (OCR={res.get('frames_ocr', 0)} 跳过={res.get('frames_skipped', 0)} "
        f"FPS={res.get('effective_fps', 0)})  事件={res['events']}  "
        f"det_p50={res.get('det_ms_p50', 0)}ms  rec_p50={res.get('rec_ms_p50', 0)}ms  "
        f"ocr_p50={res['ocr_ms_p50']}ms  CUDA={res['using_cuda']}  ROI={res['roi']}"
    )
    if res.get("out_dir"):
        print(f"产物目录：{res['out_dir']}")
    for w in res.get("warnings") or []:
        print(f"警告：{w}")
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port
    params: Dict[str, Any] = {"limit": args.limit}
    if args.kinds:
        params["kinds"] = args.kinds
    if args.since:
        since_s = _parse_since_seconds(args.since)
        if since_s is not None:
            params["since_s"] = since_s

    res = _http_request(port, "GET", "/events?" + urllib.parse.urlencode(params), timeout=5.0)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False), file=sys.stderr)
        return 1

    last_seq = res.get("next_seq", 0)
    for ev in res.get("events", []):
        print(_format_event_line(ev), flush=True)

    if args.follow:
        try:
            while True:
                time.sleep(0.6)
                p2: Dict[str, Any] = {"since_seq": last_seq, "limit": 200}
                if args.kinds:
                    p2["kinds"] = args.kinds
                nxt = _http_request(port, "GET", "/events?" + urllib.parse.urlencode(p2), timeout=5.0)
                if not nxt.get("ok"):
                    break
                for ev in nxt.get("events", []):
                    print(_format_event_line(ev), flush=True)
                last_seq = nxt.get("next_seq", last_seq)
        except KeyboardInterrupt:
            pass
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port
    endpoint = "/shutdown" if args.shutdown else "/stop"
    res = _http_request(port, "POST", endpoint, body={}, timeout=15.0)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def _resolve_session_path(session_arg: str, out_root: Path) -> Path:
    p = Path(session_arg)
    if p.exists():
        return p
    if out_root.is_dir():
        matches = sorted(
            [d for d in out_root.iterdir() if d.is_dir() and session_arg in d.name],
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        if matches:
            return matches[0]
    raise FileNotFoundError(f"找不到匹配会话 {session_arg!r}（已搜索 {out_root}）")


def cmd_export(args: argparse.Namespace) -> int:
    cfg = load_config()
    src = _resolve_session_path(args.session, Path(cfg.out_dir))
    fmts = [f.strip() for f in args.format.split(",") if f.strip()]
    written = export_session(src, out_dir=args.out, formats=fmts, title=args.title)
    print(json.dumps({"ok": True, "source": str(src), "written": written}, ensure_ascii=False, indent=2))
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    cfg = load_config()
    port = args.port or cfg.http_port
    LiveChatMCPServer(http_base=f"http://127.0.0.1:{port}").run_stdio()
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="livechat",
        description="抖音 PC 客户端直播弹幕/礼物实时采集工具（纯本地、不录屏、不登录、不上传）",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    # watch
    p_watch = sub.add_parser("watch", help="开始采集直播弹幕（支持自动找窗口+定位评论区或离线回放）")
    p_watch.add_argument("--room", "--title", dest="room", default="抖音直播", help="主播名/场次标题")
    p_watch.add_argument("--auto", action="store_true", help="自动找窗口、识别评论区并自检")
    p_watch.add_argument("--strict-self-check", action="store_true", help="启动自检不通过时直接报错退出")
    p_watch.add_argument("--hwnd", type=int, help="可选：手动指定抖音窗口 HWND")
    p_watch.add_argument("--roi", help="可选：手动指定评论区 ROI（x,y,w,h）")
    p_watch.add_argument("--detach", action="store_true", help="后台常驻运行，返回 session id")
    p_watch.add_argument("--minutes", type=float, default=0.0, help="定时采集分钟数，0=手动停止")
    p_watch.add_argument("--offline", help="离线回放帧目录（含 index.jsonl，只读不改）")
    p_watch.add_argument("--limit", type=int, help="离线模式最多回放前 N 帧（调试用）")
    p_watch.add_argument("--out", help=f"输出根目录（默认：{DEFAULT_OUT_DIR}）")
    p_watch.add_argument("--record", help="调试开关：显式将 ROI 帧录制到指定目录")
    p_watch.add_argument("--no-mask", action="store_true", help="关闭徽章掩膜（调试用）")
    p_watch.add_argument("--skip-top", type=int, default=None, help="跳过 ROI 顶部像素高度（默认 180）")
    p_watch.add_argument("--port", type=int, default=8790, help="本地 HTTP/SSE 端口（仅绑定 127.0.0.1）")
    p_watch.add_argument("--no-http", action="store_true", help="前台模式不启本地 HTTP/SSE 接口")
    p_watch.add_argument("--show-enter", action="store_true", help="前台终端也打印进场事件")
    p_watch.add_argument("--json", action="store_true", help="输出 JSON 结果")
    p_watch.set_defaults(func=cmd_watch)

    # serve
    p_serve = sub.add_parser("serve", help="启动本地常驻 HTTP + SSE 服务（仅 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8790)
    p_serve.set_defaults(func=cmd_serve)

    # status
    p_status = sub.add_parser("status", help="查看当前采集状态、条数、OCR 延迟与 ROI")
    p_status.add_argument("--port", type=int, default=8790)
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    # tail
    p_tail = sub.add_parser("tail", help="查看近期弹幕/礼物事件")
    p_tail.add_argument("--kinds", default="chat,gift", help="事件类型过滤，逗号分隔（空串表示全部）")
    p_tail.add_argument("--since", default="", help="最近时间窗口，如 5m / 30s")
    p_tail.add_argument("--limit", type=int, default=50)
    p_tail.add_argument("--follow", "-f", action="store_true", help="持续跟踪新事件")
    p_tail.add_argument("--port", type=int, default=8790)
    p_tail.set_defaults(func=cmd_tail)

    # stop
    p_stop = sub.add_parser("stop", help="停止当前采集并生成礼物汇总与统计表")
    p_stop.add_argument("--port", type=int, default=8790)
    p_stop.add_argument("--shutdown", action="store_true", help="同时退出后台 HTTP 守护进程")
    p_stop.set_defaults(func=cmd_stop)

    # export
    p_export = sub.add_parser("export", help="从已有 events.jsonl 重新导出 md / csv")
    p_export.add_argument("--session", required=True, help="会话目录名、片段或 events.jsonl 路径")
    p_export.add_argument("--format", default="md,csv,json", help="导出格式：md,csv,json")
    p_export.add_argument("--out", help="可选：自定义导出目录")
    p_export.add_argument("--title", help="可选：自定义文档标题")
    p_export.set_defaults(func=cmd_export)

    # find-window
    p_find = sub.add_parser("find-window", help="自动查找抖音窗口、识别评论区 ROI 并执行 OCR 自检")
    p_find.add_argument("--title", help="可选：按窗口标题子串过滤")
    p_find.add_argument("--no-ocr", action="store_true", help="跳过 OCR 自检")
    p_find.add_argument("--no-cache", action="store_true", help="忽略缓存的 ROI 重新检测")
    p_find.add_argument("--save-preview", help="可选：保存裁切后的 ROI 预览图")
    p_find.set_defaults(func=cmd_find_window)

    # mcp
    p_mcp = sub.add_parser("mcp", help="启动 stdio MCP Server 供各类 Agent 调用")
    p_mcp.add_argument("--port", type=int, default=8790)
    p_mcp.set_defaults(func=cmd_mcp)

    return ap


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
