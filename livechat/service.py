"""采集主服务：冷启动预热（不计入采集时长）、状态机、实时采集/离线回放、det/rec 分项计时与异常恢复。"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import Counter, deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from PIL import Image

from .config import LiveChatConfig, load_config, load_gifts, save_config
from .dedupe import TailDiffer
from .ocr import OCREngine
from .parse import parse_row
from .preprocess import crop_roi, detect_roi_with_meta, mask_badges, mask_badges_with_bands, save_image_bgr, suggest_roi_by_size
from .rebuild import build_lines, build_rows, filter_rows, norm
from .window import (
    WGCCaptureSession,
    check_window_width,
    find_douyin_window,
    grab_single_frame_bgr,
    is_window_usable,
)
from .writer import SessionWriter, sanitize_filename

logger = logging.getLogger("livechat.service")


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(len(s) * pct)))
    return round(float(s[idx]), 1)


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return round(float(sum(values) / len(values)), 1)


def _frame_changed(
    prev_active: Optional[np.ndarray],
    bgr: np.ndarray,
    skip_top: int,
    thr: float,
) -> Tuple[bool, np.ndarray]:
    """检测 ROI 有效区（y >= skip_top）是否有像素变化；静止帧直接跳过 OCR 省算力。"""
    active = bgr[skip_top:, :] if skip_top > 0 and bgr.shape[0] > skip_top else bgr
    if thr <= 0 or prev_active is None or prev_active.shape != active.shape:
        return True, active
    diff = float(np.abs(active[::2, ::2].astype(np.int16) - prev_active[::2, ::2].astype(np.int16)).mean())
    if diff < thr:
        return False, prev_active
    return True, active


def _split_multiband_boxes(
    work_bgr: np.ndarray,
    boxes: List[Dict[str, Any]],
    row_bands: Sequence[Dict[str, Any]],
    engine: OCREngine,
) -> List[Dict[str, Any]]:
    """当密集刷屏导致 OCR det 自身把 2+ 条相邻视觉行框成单个超高框时，按亮度投影先验行带逐行重切识别。"""
    if not boxes or len(row_bands) < 2:
        return boxes

    h, w = work_bgr.shape[:2]
    out: List[Dict[str, Any]] = []
    recropped_bands = set()

    for b in boxes:
        by0, by1 = int(b["y0"]), int(b["y1"])
        spanned: List[int] = []
        for idx, band in enumerate(row_bands):
            ry0, ry1 = int(band["y0"]), int(band["y1"])
            bh = max(1, ry1 - ry0 + 1)
            ov = min(by1, ry1) - max(by0, ry0)
            if ov >= max(6, int(bh * 0.45)):
                spanned.append(idx)

        if len(spanned) < 2:
            out.append(b)
            continue

        # 拆成逐条先验行带单独识别，防止 '**********：666杜******666' 跨行粘连
        bx0 = max(0, int(b["x0"]) - 4)
        bx1 = min(w, int(b["x1"]) + 4)
        for bi in spanned:
            if (bi, bx0, bx1) in recropped_bands:
                continue
            recropped_bands.add((bi, bx0, bx1))
            band = row_bands[bi]
            sy0 = max(0, int(band["y0"]) - 2)
            sy1 = min(h, int(band["y1"]) + 3)
            if sy1 - sy0 < 8 or bx1 - bx0 < 8:
                continue
            strip = work_bgr[sy0:sy1, bx0:bx1]
            sub_boxes, _ = engine.ocr_bgr_detailed(strip, skip_top=0)
            for sb in sub_boxes:
                out.append(
                    {
                        "x0": int(sb["x0"]) + bx0,
                        "x1": int(sb["x1"]) + bx0,
                        "y0": int(sb["y0"]) + sy0,
                        "y1": int(sb["y1"]) + sy0,
                        "text": sb["text"],
                        "conf": sb["conf"],
                    }
                )

    out.sort(key=lambda b: (b["y0"], b["x0"]))
    return out


def extract_frame_rows(
    bgr: np.ndarray,
    engine: OCREngine,
    config: LiveChatConfig,
    do_mask: Optional[bool] = None,
    skip_top: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, float], int, List[Dict[str, Any]]]:
    """对单帧 ROI 执行：有效区裁剪 → 亮度投影行带+徽章掩膜 → OCR → 跨行框拆切 → 行重建。"""
    use_mask = config.mask_badges if do_mask is None else do_mask
    st = config.skip_top if skip_top is None else skip_top

    y_off = 0
    active_bgr = bgr
    if st > 0 and bgr.shape[0] > st + 40:
        active_bgr = bgr[st:, :]
        y_off = st

    if use_mask:
        work, painted, row_bands = mask_badges_with_bands(
            active_bgr,
            v_thr=config.badge_v_thr,
            bg_dist=config.badge_bg_dist,
            min_h=config.badge_min_h,
            fill_thr=config.badge_fill_thr,
            solid_col_thr=config.badge_solid_col_thr,
        )
    else:
        _, _, row_bands = mask_badges_with_bands(
            active_bgr,
            v_thr=config.badge_v_thr,
            bg_dist=config.badge_bg_dist,
            min_h=config.badge_min_h,
            fill_thr=config.badge_fill_thr,
            solid_col_thr=config.badge_solid_col_thr,
        )
        work = active_bgr
        painted = 0

    boxes, timings = engine.ocr_bgr_detailed(work, skip_top=0)
    if config.split_multiband_boxes and row_bands:
        boxes = _split_multiband_boxes(work, boxes, row_bands, engine)

    shifted_bands = [
        {
            "y0": int(rb["y0"]) + y_off,
            "y1": int(rb["y1"]) + y_off,
            "has_badge": bool(rb["has_badge"]),
            "badge_count": int(rb["badge_count"]),
        }
        for rb in row_bands
    ]
    if y_off > 0:
        for b in boxes:
            b["y0"] += y_off
            b["y1"] += y_off

    lines = build_lines(boxes, row_bands=shifted_bands)
    rows = filter_rows(
        build_rows(
            lines,
            cont_x_max=config.cont_x_max,
            cont_gap_max=config.cont_gap_max,
            roi_w=active_bgr.shape[1],
            wrap_min_x1_ratio=config.wrap_min_x1_ratio,
        ),
        skip_top=st,
    )
    return rows, timings, painted, boxes


def run_frame_pipeline(
    bgr: np.ndarray,
    engine: OCREngine,
    differ: TailDiffer,
    last_seen_ts: Dict[Tuple[str, str, str, str], float],
    ts: float,
    config: LiveChatConfig,
    gifts: Sequence[str],
    do_mask: Optional[bool] = None,
    skip_top: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, float], int, List[Dict[str, Any]]]:
    """对单帧 ROI BGR 图像执行：裁剪有效区 → 动态徽章掩膜 → OCR → 行重建 → 去重 → 事件解析。

    返回: (新事件列表, {det_ms, rec_ms, total_ms}, 掩膜徽章数, 原始boxes)
    """
    rows, timings, painted, boxes = extract_frame_rows(
        bgr=bgr,
        engine=engine,
        config=config,
        do_mask=do_mask,
        skip_top=skip_top,
    )
    texts = [r["text"] for r in rows]
    new_idxs = differ.update(texts, ts)

    emitted: List[Dict[str, Any]] = []
    for i in new_idxs:
        ev = parse_row(rows[i], gift_dict=gifts)
        if not ev:
            continue
        if ev["kind"] == "chat" and not ev.get("user"):
            continue
        if ev["kind"] == "gift":
            # 礼物去重键按规范化后的 (kind, user, gift, n)，避免 粉丝国/粉兰国 OCR 抖动绕过 3s 防重
            key = (
                "gift",
                norm(str(ev.get("user", ""))),
                str(ev.get("gift", "")),
                str(ev.get("n", 1)),
            )
        else:
            key = (
                ev["kind"],
                norm(str(ev.get("user", ""))),
                norm(str(ev.get("text", ""))),
                str(ev.get("gift", "")),
            )
        prev_t = last_seen_ts.get(key)
        if prev_t is not None and (ts - prev_t) < config.repeat_guard_s:
            continue
        last_seen_ts[key] = ts
        emitted.append(ev)

    if len(last_seen_ts) > 2000:
        cutoff = ts - max(60.0, config.repeat_guard_s * 10)
        for k in [k for k, v in last_seen_ts.items() if v < cutoff]:
            del last_seen_ts[k]

    return emitted, timings, painted, boxes


def process_offline(
    frames_dir: str | Path,
    out_root: str | Path,
    title: str = "抖音直播",
    config: Optional[LiveChatConfig] = None,
    engine: Optional[OCREngine] = None,
    mask: Optional[bool] = None,
    skip_top: Optional[int] = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """离线回放 cache/frames 目录（只读，不修改输入目录），输出完整文档与分项耗时统计。"""
    cfg = config or load_config()
    gifts = load_gifts(cfg.gifts_path)
    eng = engine or OCREngine(cfg)

    fdir = Path(frames_dir)
    idx_path = fdir / "index.jsonl"
    if not idx_path.is_file():
        raise FileNotFoundError(f"找不到帧索引文件: {idx_path}")

    with open(idx_path, encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]
    if limit is not None and limit > 0:
        records = records[:limit]
    if not records:
        raise ValueError(f"帧索引为空: {idx_path}")

    eff_skip_top = cfg.skip_top if skip_top is None else skip_top

    # 在正式回放计时前完成预热（用第一帧的有效区预热，不计入正式耗时）
    if not eng.warmed_up:
        first_bgr = cv2.cvtColor(np.asarray(Image.open(fdir / records[0]["file"]).convert("RGB")), cv2.COLOR_RGB2BGR)
        warm_crop = first_bgr[eff_skip_top:, :] if eff_skip_top > 0 and first_bgr.shape[0] > eff_skip_top + 40 else first_bgr
        eng.warmup(warm_crop)

    t0 = float(records[0]["t"])
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    safe_title = sanitize_filename(title)
    out_dir = Path(out_root) / f"{stamp}_{safe_title}"
    if out_dir.exists():
        out_dir = Path(out_root) / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{safe_title}"

    session_id = out_dir.name
    writer = SessionWriter(
        out_dir,
        f"{title}（回放）",
        t0,
        session_id=session_id,
        flush_interval_s=cfg.flush_interval_s,
        alias_sim_thr=cfg.alias_sim_thr,
        alias_max_len_diff=cfg.alias_max_len_diff,
        chat_merge_window_s=cfg.chat_merge_window_s,
        chat_merge_sim_thr=cfg.chat_merge_sim_thr,
    )
    differ = TailDiffer(
        sim_thr=cfg.sim_thr,
        mem_ttl=cfg.mem_ttl,
        tail_frac=cfg.tail_frac,
        mem_max_age=cfg.mem_max_age,
        mem_max_len=cfg.mem_max_len,
    )
    last_seen_ts: Dict[Tuple[str, str, str, str], float] = {}
    det_ms_list: List[float] = []
    rec_ms_list: List[float] = []
    ocr_ms_list: List[float] = []
    badges_total = 0
    events_total = 0
    frames_skipped = 0
    prev_active: Optional[np.ndarray] = None

    wall_t0 = time.perf_counter()
    try:
        for rec in records:
            img_path = fdir / rec["file"]
            img = Image.open(img_path).convert("RGB")
            bgr = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
            changed, prev_active = _frame_changed(prev_active, bgr, eff_skip_top, cfg.frame_diff_thr)
            if not changed:
                frames_skipped += 1
                continue
            ts = float(rec["t"])
            evs, timings, painted, _ = run_frame_pipeline(
                bgr=bgr,
                engine=eng,
                differ=differ,
                last_seen_ts=last_seen_ts,
                ts=ts,
                config=cfg,
                gifts=gifts,
                do_mask=mask,
                skip_top=eff_skip_top,
            )
            det_ms_list.append(timings["det_ms"])
            rec_ms_list.append(timings["rec_ms"])
            ocr_ms_list.append(timings["total_ms"])
            badges_total += painted
            for ev in evs:
                if writer.emit(ev, ts) is not None:
                    events_total += 1
    finally:
        summary = writer.close()
    events_total = int(summary.get("events", events_total))

    wall_s = max(0.001, time.perf_counter() - wall_t0)
    ocr_fps = round(len(ocr_ms_list) / max(0.001, sum(ocr_ms_list) / 1000.0), 2) if ocr_ms_list else 0.0

    return {
        "ok": True,
        "session": session_id,
        "frames": len(records),
        "frames_ocr": len(ocr_ms_list),
        "frames_skipped": frames_skipped,
        "events": events_total,
        "badges_masked": badges_total,
        "using_cuda": eng.using_cuda,
        "det_providers": eng.det_providers,
        "rec_providers": eng.rec_providers,
        "warmup_ms": eng.warmup_ms,
        "wall_s": round(wall_s, 2),
        "det_ms_avg": _mean(det_ms_list),
        "det_ms_p50": _percentile(det_ms_list, 0.5),
        "rec_ms_avg": _mean(rec_ms_list),
        "rec_ms_p50": _percentile(rec_ms_list, 0.5),
        "ocr_ms_avg": _mean(ocr_ms_list),
        "ocr_ms_p50": _percentile(ocr_ms_list, 0.5),
        "ocr_ms_p90": _percentile(ocr_ms_list, 0.9),
        "ocr_fps": ocr_fps,
        "counts": summary["counts"],
        "gift_total": summary["gift_total"],
        "out_dir": str(out_dir),
        "files": summary["files"],
        "warnings": list(eng.warnings),
    }


class LiveChatService:
    """常驻采集服务：预热与正式计时解耦、WGC 实时采集、窗口异常暂停/恢复与外部注入。"""

    def __init__(self, config: Optional[LiveChatConfig] = None) -> None:
        self.config = config or load_config()
        self.gifts = load_gifts(self.config.gifts_path)

        self._lock = threading.RLock()
        self._engine: Optional[OCREngine] = None
        self._writer: Optional[SessionWriter] = None
        self._worker: Optional[threading.Thread] = None
        self._stop_ev = threading.Event()

        self._state: str = "idle"
        self._session_id: Optional[str] = None
        self._room: str = ""
        self._hwnd: Optional[int] = None
        self._roi: Optional[Tuple[int, int, int, int]] = None
        self._roi_source: str = ""
        self._effective_skip_top: int = self.config.skip_top
        self._auto_roi: bool = True
        self._started_at: float = 0.0
        self._frames: int = 0
        self._frames_ocr: int = 0
        self._frames_skipped: int = 0
        self._badges: int = 0
        self._det_ms: Deque[float] = deque(maxlen=500)
        self._rec_ms: Deque[float] = deque(maxlen=500)
        self._ocr_ms: Deque[float] = deque(maxlen=500)
        self._warnings: List[str] = []
        self._last_error: Optional[str] = None
        self._self_check: Dict[str, Any] = {}
        self._last_summary: Optional[Dict[str, Any]] = None

        self._events: Deque[Dict[str, Any]] = deque(maxlen=2000)
        self._subscribers: List[queue.Queue] = []

    def _get_engine(self) -> OCREngine:
        with self._lock:
            if self._engine is None:
                self._engine = OCREngine(self.config)
            return self._engine

    def _add_warning(self, msg: str) -> None:
        with self._lock:
            if msg and msg not in self._warnings:
                self._warnings.append(msg)
                logger.warning(msg)

    def _publish_event(self, record: Dict[str, Any]) -> None:
        with self._lock:
            self._events.append(record)
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(record)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(record)
                except queue.Empty:
                    pass

    def subscribe_sse(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe_sse(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def start(
        self,
        room: str = "抖音直播",
        hwnd: Optional[int] = None,
        roi: Optional[Tuple[int, int, int, int]] = None,
        auto: bool = True,
        minutes: float = 0.0,
        offline_dir: Optional[str | Path] = None,
        out_root: Optional[str | Path] = None,
        record_dir: Optional[str | Path] = None,
        mask: Optional[bool] = None,
        skip_top: Optional[int] = None,
        strict_self_check: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._state in ("starting", "running", "paused"):
                return {
                    "ok": False,
                    "error": f"已有采集会话在运行中（session={self._session_id}, state={self._state}）",
                    "session": self._session_id,
                    "state": self._state,
                }
            self._state = "starting"
            self._stop_ev.clear()
            self._warnings = []
            self._last_error = None
            self._self_check = {}
            self._frames = 0
            self._frames_ocr = 0
            self._frames_skipped = 0
            self._badges = 0
            self._det_ms.clear()
            self._rec_ms.clear()
            self._ocr_ms.clear()
            self._events.clear()
            self._room = room or "抖音直播"
            self._hwnd = hwnd
            self._roi = roi
            self._roi_source = "manual" if roi else ""
            self._effective_skip_top = self.config.skip_top if skip_top is None else int(skip_top)
            self._auto_roi = auto and (roi is None)

        self.gifts = load_gifts(self.config.gifts_path)
        target_out_root = Path(out_root) if out_root else Path(self.config.out_dir)

        if offline_dir is not None:
            return self._start_offline(
                offline_dir=Path(offline_dir),
                out_root=target_out_root,
                mask=mask,
                skip_top=skip_top,
            )

        # 1) 找窗口
        win_info = None
        if self._hwnd is None:
            win_info = find_douyin_window()
            if win_info is None:
                with self._lock:
                    self._state = "error"
                    self._last_error = "未找到抖音 PC 客户端窗口，请先打开抖音并进入直播间"
                return {"ok": False, "error": self._last_error}
            self._hwnd = win_info.hwnd
            if win_info.minimized:
                self._add_warning("抖音窗口当前处于最小化状态，请还原并最大化窗口")
            else:
                w_warn = check_window_width(win_info.w, self.config.min_window_width)
                if w_warn:
                    self._add_warning(w_warn)

        # 2) 初始化引擎
        engine = self._get_engine()
        for w in engine.warnings:
            self._add_warning(w)

        # 3) 抓首帧做 ROI 定位 + CUDA 预热 + 自检（全部在正式计时之前完成！）
        probe_bgr = grab_single_frame_bgr(self._hwnd, timeout_s=3.5)
        warm_roi_bgr = None

        if self._roi is None:
            if probe_bgr is not None:
                fh, fw = probe_bgr.shape[:2]
                w_warn = check_window_width(fw, self.config.min_window_width)
                if w_warn:
                    self._add_warning(w_warn)
                det_roi, src, rec_skip = detect_roi_with_meta(probe_bgr, self.config, use_cache=True)
                self._roi = det_roi
                self._roi_source = src
                if skip_top is None:
                    self._effective_skip_top = rec_skip
                warm_roi_bgr = crop_roi(probe_bgr, det_roi)
            else:
                w_w = win_info.w if win_info else 1920
                w_h = win_info.h if win_info else 1032
                self._roi = suggest_roi_by_size(w_w, w_h)
                self._roi_source = "table_fallback"
                self._add_warning("初始抓帧超时，已按窗口尺寸回退估算 ROI")
        elif probe_bgr is not None:
            warm_roi_bgr = crop_roi(probe_bgr, self._roi)

        # 4) 正式开跑前预热 OCR（不扣减用户 --minutes 时长！）
        warm_input = warm_roi_bgr
        if warm_input is not None and self._effective_skip_top > 0 and warm_input.shape[0] > self._effective_skip_top + 40:
            warm_input = warm_input[self._effective_skip_top:, :]
        engine.warmup(warm_input)

        # 5) 预热完成后顺手完成一次评论区自检（此时已稳态，仅需 ~150-250ms）
        if warm_roi_bgr is not None:
            work_chk = warm_roi_bgr
            y_off = 0
            if self._effective_skip_top > 0 and work_chk.shape[0] > self._effective_skip_top + 40:
                work_chk = work_chk[self._effective_skip_top:, :]
                y_off = self._effective_skip_top
            masked_chk, _ = mask_badges(
                work_chk,
                v_thr=self.config.badge_v_thr,
                bg_dist=self.config.badge_bg_dist,
                min_h=self.config.badge_min_h,
                fill_thr=self.config.badge_fill_thr,
                solid_col_thr=self.config.badge_solid_col_thr,
            )
            boxes, _ = engine.ocr_bgr_detailed(masked_chk, skip_top=0)
            if y_off > 0:
                for b in boxes:
                    b["y0"] += y_off
                    b["y1"] += y_off
            chk = engine.self_check_boxes(boxes, skip_top=self._effective_skip_top)
            self._self_check = chk
            if chk["ok"] and probe_bgr is not None and self._roi is not None:
                fh, fw = probe_bgr.shape[:2]
                self.config.set_cached_roi(fw, fh, self._roi, skip_top=self._effective_skip_top)
                try:
                    save_config(self.config)
                except OSError:
                    pass
            elif not chk["ok"]:
                self._add_warning(chk["reason"])
                if strict_self_check:
                    with self._lock:
                        self._state = "error"
                        self._last_error = chk["reason"]
                    return {"ok": False, "error": chk["reason"], "self_check": chk, "roi": list(self._roi or [])}

        # 6) 预热与自检全部结束后，才开始正式采集计时！
        now = time.time()
        stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%d_%H-%M")
        safe_room = sanitize_filename(self._room)
        out_dir = target_out_root / f"{stamp}_{safe_room}"
        if out_dir.exists():
            out_dir = target_out_root / f"{datetime.fromtimestamp(now).strftime('%Y-%m-%d_%H-%M-%S')}_{safe_room}"
        session_id = out_dir.name

        writer = SessionWriter(
            out_dir,
            self._room,
            now,
            session_id=session_id,
            flush_interval_s=self.config.flush_interval_s,
            alias_sim_thr=self.config.alias_sim_thr,
            alias_max_len_diff=self.config.alias_max_len_diff,
            chat_merge_window_s=self.config.chat_merge_window_s,
            chat_merge_sim_thr=self.config.chat_merge_sim_thr,
        )

        with self._lock:
            self._writer = writer
            self._session_id = session_id
            self._started_at = now
            self._state = "running"

        self._worker = threading.Thread(
            target=self._live_loop,
            kwargs={
                "minutes": float(minutes),
                "record_dir": Path(record_dir) if record_dir else None,
                "mask": mask,
                "explicit_skip_top": skip_top,
            },
            name=f"livechat-worker-{session_id}",
            daemon=True,
        )
        self._worker.start()

        return {
            "ok": True,
            "session": session_id,
            "room": self._room,
            "hwnd": self._hwnd,
            "roi": list(self._roi) if self._roi else None,
            "roi_source": self._roi_source,
            "skip_top": self._effective_skip_top,
            "using_cuda": engine.using_cuda,
            "warmup_ms": engine.warmup_ms,
            "out_dir": str(out_dir),
            "files": writer.files(),
            "self_check": self._self_check,
            "warnings": list(self._warnings),
        }

    def _start_offline(
        self,
        offline_dir: Path,
        out_root: Path,
        mask: Optional[bool],
        skip_top: Optional[int],
    ) -> Dict[str, Any]:
        engine = self._get_engine()
        idx_path = offline_dir / "index.jsonl"
        if not idx_path.is_file():
            with self._lock:
                self._state = "error"
                self._last_error = f"找不到离线帧索引: {idx_path}"
            return {"ok": False, "error": self._last_error}

        with open(idx_path, encoding="utf-8") as f:
            records = [json.loads(line) for line in f if line.strip()]
        if not records:
            with self._lock:
                self._state = "error"
                self._last_error = "离线帧索引为空"
            return {"ok": False, "error": self._last_error}

        eff_skip_top = self.config.skip_top if skip_top is None else int(skip_top)
        if not engine.warmed_up:
            first_bgr = cv2.cvtColor(np.asarray(Image.open(offline_dir / records[0]["file"]).convert("RGB")), cv2.COLOR_RGB2BGR)
            engine.warmup(first_bgr[eff_skip_top:, :] if eff_skip_top > 0 else first_bgr)

        t0 = float(records[0]["t"])
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        safe_room = sanitize_filename(self._room)
        out_dir = out_root / f"{stamp}_{safe_room}"
        if out_dir.exists():
            out_dir = out_root / f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{safe_room}"
        session_id = out_dir.name
        writer = SessionWriter(out_dir, f"{self._room}（回放）", t0, session_id=session_id)

        with self._lock:
            self._writer = writer
            self._session_id = session_id
            self._started_at = time.time()
            self._state = "running"

        def _offline_worker():
            differ = TailDiffer(
                sim_thr=self.config.sim_thr,
                mem_ttl=self.config.mem_ttl,
                tail_frac=self.config.tail_frac,
                mem_max_age=self.config.mem_max_age,
                mem_max_len=self.config.mem_max_len,
            )
            last_seen_ts: Dict[Tuple[str, str, str, str], float] = {}
            prev_active: Optional[np.ndarray] = None
            try:
                for rec in records:
                    if self._stop_ev.is_set():
                        break
                    img = Image.open(offline_dir / rec["file"]).convert("RGB")
                    bgr = cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)
                    changed, prev_active = _frame_changed(prev_active, bgr, eff_skip_top, self.config.frame_diff_thr)
                    if not changed:
                        with self._lock:
                            self._frames += 1
                            self._frames_skipped += 1
                        continue
                    ts = float(rec["t"])
                    evs, timings, painted, _ = run_frame_pipeline(
                        bgr=bgr,
                        engine=engine,
                        differ=differ,
                        last_seen_ts=last_seen_ts,
                        ts=ts,
                        config=self.config,
                        gifts=self.gifts,
                        do_mask=mask,
                        skip_top=eff_skip_top,
                    )
                    with self._lock:
                        self._frames += 1
                        self._frames_ocr += 1
                        self._badges += painted
                        self._det_ms.append(timings["det_ms"])
                        self._rec_ms.append(timings["rec_ms"])
                        self._ocr_ms.append(timings["total_ms"])
                    for ev in evs:
                        persisted = writer.emit(ev, ts)
                        if persisted is not None:
                            self._publish_event(persisted)
            except Exception as exc:
                logger.exception("离线回放异常")
                with self._lock:
                    self._last_error = str(exc)
            finally:
                summary = writer.close()
                with self._lock:
                    self._last_summary = summary
                    self._writer = None
                    self._state = "stopped"

        self._worker = threading.Thread(target=_offline_worker, daemon=True)
        self._worker.start()
        return {
            "ok": True,
            "session": session_id,
            "mode": "offline",
            "warmup_ms": engine.warmup_ms,
            "out_dir": str(out_dir),
            "files": writer.files(),
        }

    def _live_loop(
        self,
        minutes: float,
        record_dir: Optional[Path],
        mask: Optional[bool],
        explicit_skip_top: Optional[int],
    ) -> None:
        engine = self._get_engine()
        differ = TailDiffer(
            sim_thr=self.config.sim_thr,
            mem_ttl=self.config.mem_ttl,
            tail_frac=self.config.tail_frac,
            mem_max_age=self.config.mem_max_age,
            mem_max_len=self.config.mem_max_len,
        )
        last_seen_ts: Dict[Tuple[str, str, str, str], float] = {}
        # 计时起点严格在预热完成之后
        deadline = (self._started_at + minutes * 60.0) if minutes > 0 else 0.0
        interval = engine.recommended_interval_s

        rec_idx = None
        rec_count = 0
        if record_dir is not None:
            record_dir.mkdir(parents=True, exist_ok=True)
            rec_idx = open(record_dir / "index.jsonl", "w", encoding="utf-8")

        cap: Optional[WGCCaptureSession] = None
        last_frame_size: Tuple[int, int] = (0, 0)
        prev_active: Optional[np.ndarray] = None
        self_check_deadline = time.time() + self.config.self_check_timeout_s

        try:
            while not self._stop_ev.is_set():
                now = time.time()
                if deadline and now >= deadline:
                    break

                if cap is None or cap.closed or (self._hwnd is not None and not is_window_usable(self._hwnd)):
                    if cap is not None:
                        cap.stop()
                        cap = None
                        with self._lock:
                            self._state = "paused"
                        self._add_warning("抖音窗口已关闭或最小化，采集暂停，等待窗口恢复...")
                        differ.reset_view()
                        prev_active = None

                    if self._hwnd is not None and is_window_usable(self._hwnd):
                        target_hwnd = self._hwnd
                    else:
                        win = find_douyin_window()
                        if win is not None and not win.minimized:
                            target_hwnd = win.hwnd
                            self._hwnd = target_hwnd
                        else:
                            with self._lock:
                                self._state = "paused"
                            if self._writer:
                                self._writer.maybe_flush()
                            self._stop_ev.wait(timeout=1.0)
                            continue

                    cap = WGCCaptureSession(hwnd=target_hwnd, interval_s=interval)
                    cap.start()
                    with self._lock:
                        self._state = "running"
                    continue

                item = cap.pop_frame()
                if item is None:
                    if self._writer:
                        self._writer.maybe_flush()
                    self._stop_ev.wait(timeout=0.04)
                    continue

                ft, full_bgr = item
                fh, fw = full_bgr.shape[:2]

                if last_frame_size != (fw, fh):
                    last_frame_size = (fw, fh)
                    w_warn = check_window_width(fw, self.config.min_window_width)
                    if w_warn:
                        self._add_warning(w_warn)
                    if self._auto_roi or self._roi is None:
                        det_roi, src, rec_skip = detect_roi_with_meta(full_bgr, self.config, use_cache=True)
                        with self._lock:
                            self._roi = det_roi
                            self._roi_source = src
                            if explicit_skip_top is None:
                                self._effective_skip_top = rec_skip
                        differ.reset_view()
                        prev_active = None

                roi = self._roi
                if roi is None:
                    continue
                roi_bgr = crop_roi(full_bgr, roi)
                eff_skip_top = self._effective_skip_top

                if rec_idx is not None and record_dir is not None:
                    fname = f"f_{rec_count:05d}.png"
                    save_image_bgr(record_dir / fname, roi_bgr)
                    rec_idx.write(json.dumps({"i": rec_count, "t": ft, "file": fname}) + "\n")
                    rec_idx.flush()
                    rec_count += 1

                changed, prev_active = _frame_changed(
                    prev_active, roi_bgr, eff_skip_top, self.config.frame_diff_thr
                )
                if not changed:
                    with self._lock:
                        self._frames += 1
                        self._frames_skipped += 1
                        writer = self._writer
                    if writer is not None:
                        writer.maybe_flush()
                    continue

                evs, timings, painted, boxes = run_frame_pipeline(
                    bgr=roi_bgr,
                    engine=engine,
                    differ=differ,
                    last_seen_ts=last_seen_ts,
                    ts=ft,
                    config=self.config,
                    gifts=self.gifts,
                    do_mask=mask,
                    skip_top=eff_skip_top,
                )

                if not self._self_check.get("ok") and time.time() <= self_check_deadline:
                    chk = engine.self_check_boxes(boxes, skip_top=eff_skip_top)
                    with self._lock:
                        self._self_check = chk
                    if chk["ok"]:
                        self.config.set_cached_roi(fw, fh, roi, skip_top=eff_skip_top)
                        try:
                            save_config(self.config)
                        except OSError:
                            pass

                with self._lock:
                    self._frames += 1
                    self._frames_ocr += 1
                    self._badges += painted
                    self._det_ms.append(timings["det_ms"])
                    self._rec_ms.append(timings["rec_ms"])
                    self._ocr_ms.append(timings["total_ms"])
                    writer = self._writer

                if writer is not None:
                    for ev in evs:
                        persisted = writer.emit(ev, ft)
                        if persisted is not None:
                            self._publish_event(persisted)
                    writer.maybe_flush()

        except Exception as exc:
            logger.exception("实时采集线程异常")
            with self._lock:
                self._last_error = str(exc)
                self._state = "error"
        finally:
            if cap is not None:
                cap.stop()
            if rec_idx is not None:
                rec_idx.close()
            with self._lock:
                writer = self._writer
                self._writer = None
            if writer is not None:
                summary = writer.close()
                with self._lock:
                    self._last_summary = summary
            with self._lock:
                if self._state != "error":
                    self._state = "stopped"

    def ingest(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """接收外部本地源（如网页版浏览器扩展 POST /ingest）推送的结构化事件。"""
        kind = str(payload.get("kind", "chat"))
        if kind not in ("chat", "gift", "enter", "follow", "rank", "sys", "role"):
            return {"ok": False, "error": f"不支持的 kind: {kind}"}

        with self._lock:
            if self._writer is None:
                now = time.time()
                room = str(payload.get("room") or "网页直播")
                stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%d_%H-%M")
                out_dir = Path(self.config.out_dir) / f"{stamp}_{sanitize_filename(room)}"
                if out_dir.exists():
                    out_dir = Path(self.config.out_dir) / f"{datetime.fromtimestamp(now).strftime('%Y-%m-%d_%H-%M-%S')}_{sanitize_filename(room)}"
                self._room = room
                self._session_id = out_dir.name
                self._started_at = now
                self._state = "running"
                self._writer = SessionWriter(out_dir, room, now, session_id=self._session_id)
            writer = self._writer

        ts = float(payload.get("t_epoch") or time.time())
        ev: Dict[str, Any] = {
            "kind": kind,
            "user": str(payload.get("user", "")),
            "conf": float(payload.get("conf", 1.0)),
            "raw": str(payload.get("raw") or payload.get("text") or ""),
            "source": str(payload.get("source") or "ingest"),
        }
        if kind == "gift":
            ev["gift"] = str(payload.get("gift", ""))
            ev["n"] = max(1, int(payload.get("n", 1)))
            ev["text"] = ev["raw"] or f"{ev['user']}：送出了 {ev['gift']}×{ev['n']}"
        elif kind == "role":
            ev["role"] = str(payload.get("role", "身份"))
            ev["text"] = ev["raw"] or f"{ev['user']} 开通 {ev['role']}"
        elif "text" in payload:
            ev["text"] = str(payload["text"])

        persisted = writer.emit(ev, ts)
        if persisted is not None:
            self._publish_event(persisted)
        return {"ok": True, "event": persisted, "merged": persisted is None}

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            worker = self._worker
            if self._state in ("running", "paused", "starting"):
                self._state = "stopping"
            self._stop_ev.set()

        if worker is not None and worker.is_alive():
            worker.join(timeout=8.0)

        with self._lock:
            writer = self._writer
            self._writer = None
        if writer is not None:
            summary = writer.close()
            with self._lock:
                self._last_summary = summary

        with self._lock:
            self._state = "stopped"
            summary = self._last_summary or {
                "session": self._session_id,
                "counts": {},
                "gift_total": 0,
                "files": {},
            }
            det_list = list(self._det_ms)
            rec_list = list(self._rec_ms)
            ocr_list = list(self._ocr_ms)
            return {
                "ok": True,
                "state": self._state,
                "session": self._session_id,
                "frames": self._frames,
                "frames_ocr": self._frames_ocr,
                "frames_skipped": self._frames_skipped,
                "events": len(self._events),
                "det_ms_p50": _percentile(det_list, 0.5),
                "rec_ms_p50": _percentile(rec_list, 0.5),
                "ocr_ms_p50": _percentile(ocr_list, 0.5),
                "warmup_ms": self._engine.warmup_ms if self._engine else 0.0,
                **summary,
            }

    def wait(self) -> None:
        worker = self._worker
        if worker is not None:
            worker.join()

    def get_health(self) -> Dict[str, Any]:
        with self._lock:
            det_list = list(self._det_ms)
            rec_list = list(self._rec_ms)
            ms_list = list(self._ocr_ms)
            files = self._writer.files() if self._writer else (self._last_summary or {}).get("files", {})
            out_dir = files.get("dir", "")
            using_cuda = self._engine.using_cuda if self._engine is not None else None
            warmup_ms = self._engine.warmup_ms if self._engine is not None else 0.0
            uptime = (
                round(time.time() - self._started_at, 1)
                if self._started_at and self._state in ("running", "paused")
                else 0.0
            )
            eff_fps = round(self._frames / uptime, 2) if uptime > 0.5 else 0.0
            return {
                "ok": True,
                "state": self._state,
                "session": self._session_id,
                "room": self._room,
                "hwnd": self._hwnd,
                "frames": self._frames,
                "frames_ocr": self._frames_ocr,
                "frames_skipped": self._frames_skipped,
                "effective_fps": eff_fps,
                "events": len(self._events),
                "det_ms_p50": _percentile(det_list, 0.5),
                "det_ms_avg": _mean(det_list),
                "rec_ms_p50": _percentile(rec_list, 0.5),
                "rec_ms_avg": _mean(rec_list),
                "ocr_ms_p50": _percentile(ms_list, 0.5),
                "ocr_ms_avg": _mean(ms_list),
                "warmup_ms": warmup_ms,
                "roi": list(self._roi) if self._roi else None,
                "roi_source": self._roi_source,
                "skip_top": self._effective_skip_top,
                "using_cuda": using_cuda,
                "out_dir": out_dir,
                "files": files,
                "self_check": dict(self._self_check),
                "warnings": list(self._warnings),
                "error": self._last_error,
                "uptime_s": uptime,
            }

    def get_events(
        self,
        since_seq: int = 0,
        kinds: Optional[Sequence[str]] = None,
        limit: int = 200,
        since_epoch: Optional[float] = None,
    ) -> Dict[str, Any]:
        kind_set = {k.strip() for k in kinds if k.strip()} if kinds else None
        limit = max(1, min(int(limit), 2000))
        with self._lock:
            items = list(self._events)
            session = self._session_id

        out: List[Dict[str, Any]] = []
        for ev in items:
            if int(ev.get("seq", 0)) <= since_seq:
                continue
            if kind_set is not None and ev.get("kind") not in kind_set:
                continue
            if since_epoch is not None and float(ev.get("t_epoch", 0.0)) < since_epoch:
                continue
            out.append(ev)

        if len(out) > limit:
            out = out[-limit:]
        next_seq = int(out[-1]["seq"]) if out else since_seq
        return {
            "ok": True,
            "session": session,
            "count": len(out),
            "next_seq": next_seq,
            "events": out,
        }

    def get_stats(self, window_s: float = 60.0) -> Dict[str, Any]:
        win = max(1.0, float(window_s))
        now = time.time()
        with self._lock:
            items = list(self._events)
            session = self._session_id

        anchor = now
        if items:
            latest_ep = float(items[-1].get("t_epoch", now))
            if abs(now - latest_ep) > 3600:
                anchor = latest_ep

        cutoff = anchor - win
        recent_chats = 0
        counts: Counter = Counter()
        gift_agg: Counter = Counter()
        user_chats: Counter = Counter()

        for ev in items:
            kind = str(ev.get("kind", ""))
            counts[kind] += 1
            ep = float(ev.get("t_epoch", 0.0))
            if kind == "chat":
                if ep >= cutoff:
                    recent_chats += 1
                u = ev.get("user")
                if u:
                    user_chats[u] += 1
            elif kind == "gift":
                u = ev.get("user") or "?"
                g = ev.get("gift") or ""
                n = int(ev.get("n", 1))
                gift_agg[(u, g)] += n

        gifts = [
            {"user": u, "gift": g, "n": n}
            for (u, g), n in gift_agg.most_common()
        ]
        top_users = [
            {"user": u, "count": c}
            for u, c in user_chats.most_common(10)
        ]
        return {
            "ok": True,
            "session": session,
            "window_s": win,
            "chat_per_min": round(recent_chats * (60.0 / win), 2),
            "counts": dict(counts),
            "gift_total": sum(gift_agg.values()),
            "gifts": gifts,
            "top_users": top_users,
        }
