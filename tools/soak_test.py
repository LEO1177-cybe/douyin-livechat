"""P1-2 长跑稳定性压测与监控工具（纯 Win32 ctypes 采 RSS 与句柄数，零额外依赖）。

支持两种模式：
  1) 真实直播间 30 分钟长跑：
     .\\.venv\\Scripts\\python.exe tools\\soak_test.py --minutes 30 --room 长跑验证
  2) 离线循环压力测试（无需开抖音，用于 CI / 快速验证内存与句柄无泄漏）：
     .\\.venv\\Scripts\\python.exe tools\\soak_test.py --offline cache\\frames --minutes 0.5
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livechat.config import load_config, load_gifts  # noqa: E402
from livechat.dedupe import TailDiffer  # noqa: E402
from livechat.ocr import OCREngine  # noqa: E402
from livechat.preprocess import read_image_bgr  # noqa: E402
from livechat.service import LiveChatService, run_frame_pipeline  # noqa: E402
from livechat.writer import SessionWriter  # noqa: E402


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_process_metrics() -> Dict[str, float]:
    """返回当前进程 RSS(MB) 与 OS 句柄数（Windows 64 位纯 ctypes）。"""
    if os.name != "nt":
        return {"rss_mb": 0.0, "handles": 0}
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    k32.GetCurrentProcess.restype = wt.HANDLE
    k32.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    k32.GetProcessHandleCount.restype = wt.BOOL
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wt.DWORD]
    psapi.GetProcessMemoryInfo.restype = wt.BOOL

    hproc = k32.GetCurrentProcess()
    pmc = _PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
    rss_mb = 0.0
    if psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
        rss_mb = round(pmc.WorkingSetSize / (1024.0 * 1024.0), 1)

    handles = wt.DWORD(0)
    k32.GetProcessHandleCount(hproc, ctypes.byref(handles))
    return {"rss_mb": rss_mb, "handles": int(handles.value)}


def run_offline_soak(frames_dir: Path, minutes: float, sample_every_s: float) -> Dict[str, Any]:
    cfg = load_config()
    gifts = load_gifts(cfg.gifts_path)
    eng = OCREngine(cfg)

    with open(frames_dir / "index.jsonl", encoding="utf-8") as f:
        records = [json.loads(l) for l in f if l.strip()]
    # 取 30 帧子集循环跑压测，保持快速且覆盖真实变化
    subset = records[:30]
    first_bgr = read_image_bgr(frames_dir / subset[0]["file"])
    eng.warmup(first_bgr[cfg.skip_top:, :])

    tmp_dir = Path(tempfile.mkdtemp(prefix="livechat_soak_"))
    t0 = time.time()
    writer = SessionWriter(tmp_dir / "soak", "长跑压测", t0, session_id="soak")
    differ = TailDiffer(sim_thr=cfg.sim_thr, mem_ttl=cfg.mem_ttl, tail_frac=cfg.tail_frac)
    last_seen_ts: Dict[Any, float] = {}

    samples: List[Dict[str, Any]] = []
    md_readable_ok = 0
    md_readable_fail = 0
    total_frames = 0
    total_events = 0
    cycle = 0
    deadline = t0 + max(5.0, minutes * 60.0)
    next_sample = t0

    try:
        while time.time() < deadline:
            cycle += 1
            for rec in subset:
                if time.time() >= deadline:
                    break
                bgr = read_image_bgr(frames_dir / rec["file"])
                now = time.time()
                evs, timings, _, _ = run_frame_pipeline(
                    bgr=bgr,
                    engine=eng,
                    differ=differ,
                    last_seen_ts=last_seen_ts,
                    ts=now,
                    config=cfg,
                    gifts=gifts,
                    skip_top=cfg.skip_top,
                )
                total_frames += 1
                for ev in evs:
                    if writer.emit(ev, now) is not None:
                        total_events += 1
                writer.maybe_flush()

                if now >= next_sample:
                    next_sample = now + sample_every_s
                    m = get_process_metrics()
                    try:
                        md_len = len(writer.md_path.read_text(encoding="utf-8"))
                        md_readable_ok += 1
                    except OSError:
                        md_len = -1
                        md_readable_fail += 1
                    samples.append(
                        {
                            "elapsed_s": round(now - t0, 1),
                            "frames": total_frames,
                            "events": total_events,
                            "rss_mb": m["rss_mb"],
                            "handles": m["handles"],
                            "md_bytes": md_len,
                            "ocr_ms": timings["total_ms"],
                        }
                    )
        summary = writer.close()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    rss_vals = [s["rss_mb"] for s in samples] or [0.0]
    hdl_vals = [s["handles"] for s in samples] or [0]
    rss_drift = round(rss_vals[-1] - rss_vals[0], 1) if len(rss_vals) >= 2 else 0.0
    handle_drift = (hdl_vals[-1] - hdl_vals[0]) if len(hdl_vals) >= 2 else 0
    ok = (
        rss_drift < 200.0
        and handle_drift < 50
        and md_readable_fail == 0
        and total_frames > 0
    )
    return {
        "ok": ok,
        "mode": "offline_loop",
        "duration_s": round(time.time() - t0, 1),
        "cycles": cycle,
        "frames": total_frames,
        "events": summary.get("events", total_events),
        "rss_mb_start": rss_vals[0],
        "rss_mb_max": max(rss_vals),
        "rss_mb_end": rss_vals[-1],
        "rss_drift_mb": rss_drift,
        "handles_start": hdl_vals[0],
        "handles_max": max(hdl_vals),
        "handles_end": hdl_vals[-1],
        "handle_drift": handle_drift,
        "md_readable_ok": md_readable_ok,
        "md_readable_fail": md_readable_fail,
        "samples": samples,
    }


def run_live_soak(room: str, minutes: float, sample_every_s: float) -> Dict[str, Any]:
    cfg = load_config()
    svc = LiveChatService(cfg)
    start_res = svc.start(room=room, auto=True, minutes=minutes)
    if not start_res.get("ok"):
        return {"ok": False, "error": start_res.get("error"), "start": start_res}

    md_path = Path(start_res["files"]["md"])
    t0 = time.time()
    samples: List[Dict[str, Any]] = []
    md_readable_ok = 0
    md_readable_fail = 0

    try:
        while svc.get_health()["state"] in ("starting", "running", "paused"):
            h = svc.get_health()
            m = get_process_metrics()
            try:
                md_len = len(md_path.read_text(encoding="utf-8"))
                md_readable_ok += 1
            except OSError:
                md_len = -1
                md_readable_fail += 1
            samples.append(
                {
                    "elapsed_s": round(time.time() - t0, 1),
                    "state": h["state"],
                    "frames": h["frames"],
                    "effective_fps": h["effective_fps"],
                    "events": h["events"],
                    "rss_mb": m["rss_mb"],
                    "handles": m["handles"],
                    "md_bytes": md_len,
                    "ocr_ms_p50": h["ocr_ms_p50"],
                }
            )
            time.sleep(sample_every_s)
    except KeyboardInterrupt:
        pass
    finally:
        stop_res = svc.stop()

    rss_vals = [s["rss_mb"] for s in samples] or [0.0]
    hdl_vals = [s["handles"] for s in samples] or [0]
    rss_drift = round(rss_vals[-1] - rss_vals[0], 1) if len(rss_vals) >= 2 else 0.0
    handle_drift = (hdl_vals[-1] - hdl_vals[0]) if len(hdl_vals) >= 2 else 0
    return {
        "ok": rss_drift < 200.0 and handle_drift < 50 and md_readable_fail == 0,
        "mode": "live",
        "duration_s": round(time.time() - t0, 1),
        "rss_mb_start": rss_vals[0],
        "rss_mb_max": max(rss_vals),
        "rss_mb_end": rss_vals[-1],
        "rss_drift_mb": rss_drift,
        "handles_start": hdl_vals[0],
        "handles_max": max(hdl_vals),
        "handles_end": hdl_vals[-1],
        "handle_drift": handle_drift,
        "md_readable_ok": md_readable_ok,
        "md_readable_fail": md_readable_fail,
        "stop": stop_res,
        "samples": samples,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="P1-2 长跑稳定性压测与 RSS/句柄监控")
    ap.add_argument("--minutes", type=float, default=30.0, help="运行时长（分钟），默认 30")
    ap.add_argument("--interval", type=float, default=15.0, help="监控采样间隔（秒），默认 15")
    ap.add_argument("--room", default="长跑稳定性验证", help="实况模式场次标题")
    ap.add_argument("--offline", help="离线循环压测帧目录（如 cache/frames，只读不改）")
    ap.add_argument("--out", default=str(ROOT / "cache" / "soak_report.json"), help="输出报告路径")
    args = ap.parse_args()

    if args.offline:
        report = run_offline_soak(Path(args.offline), args.minutes, args.interval)
    else:
        report = run_live_soak(args.room, args.minutes, args.interval)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "samples"}, ensure_ascii=False, indent=2))
    print("report ->", out_path)
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
