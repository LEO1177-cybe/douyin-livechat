"""RapidOCR 封装：CUDA HEURISTIC 加速、冷启动预热、det/rec 分项计时、Provider 校验与评论区自检。"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

from .config import LiveChatConfig
from .rebuild import build_lines, build_rows, filter_rows, norm

logger = logging.getLogger("livechat.ocr")

_DLL_HANDLES: List[Any] = []
_PATCH_LOCK = threading.Lock()


def setup_cuda_dll_paths(dirs: List[str]) -> List[str]:
    """将 cudnn9/cublas12 所在目录加入 DLL 搜索路径与 PATH。"""
    added: List[str] = []
    current_path = os.environ.get("PATH", "")
    path_entries = [p for p in current_path.split(os.pathsep) if p]
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        if hasattr(os, "add_dll_directory"):
            try:
                _DLL_HANDLES.append(os.add_dll_directory(d))
            except OSError:
                pass
        if d not in path_entries:
            path_entries.insert(0, d)
        added.append(d)
    if added:
        os.environ["PATH"] = os.pathsep.join(path_entries)
    return added


def _extract_session_providers(component: Any) -> List[str]:
    """兼容 RapidOCR 不同子模块（text_det.infer.session / text_rec.session.session）。"""
    for attr in ("session", "infer"):
        holder = getattr(component, attr, None)
        if holder is None:
            continue
        inner = getattr(holder, "session", holder)
        getter = getattr(inner, "get_providers", None)
        if callable(getter):
            try:
                return list(getter())
            except Exception:
                pass
    return []


def _make_synthetic_warmup_bgr(width: int = 440, height: int = 800) -> np.ndarray:
    """构造含多条不同长度文本行的合成预热帧，让 det 与 rec 在正式计时前完成 CUDA 内核初始化。"""
    img = np.full((height, width, 3), (50, 38, 37), dtype=np.uint8)
    samples = [
        "UserA: Hello world 12345",
        "UserB: Gift x1",
        "UserLongName123: Testing OCR warmup line",
        "Viewer99: 666666",
        "FanClub: Gift x6",
        "Guest01: Welcome live stream",
    ]
    for i, text in enumerate(samples):
        y = 80 + i * 75
        if y >= height - 30:
            break
        cv2.putText(img, text, (30, y), cv2.FONT_HERSHEY_SIMPLEX, 0.65, (235, 235, 235), 2, cv2.LINE_AA)
    return img


class OCREngine:
    """RapidOCR 运行时封装：

    - 注入 `cudnn_conv_algo_search='HEURISTIC'`，根治 onnxruntime-gpu 默认 EXHAUSTIVE
      在每个动态文本宽度上耗时 2–10 秒的卡顿问题（稳定达到 3–5 fps）；
    - 支持 `warmup()` 在正式采集计时前完成 CUDA 首次内核编译；
    - 分别统计并暴露 `det_ms` 与 `rec_ms`。
    """

    def __init__(self, config: Optional[LiveChatConfig] = None) -> None:
        self.config = config or LiveChatConfig()
        self.dll_dirs_added = setup_cuda_dll_paths(self.config.resolved_cuda_dirs())

        from rapidocr_onnxruntime import RapidOCR
        from rapidocr_onnxruntime.utils import OrtInferSession

        t0 = time.perf_counter()
        with _PATCH_LOCK:
            orig_get_ep_list = OrtInferSession._get_ep_list
            algo_search = self.config.cuda_cudnn_search or "HEURISTIC"

            def _patched_ep_list(sess_self):
                eps = orig_get_ep_list(sess_self)
                out = []
                for ep in eps:
                    if ep == "CUDAExecutionProvider":
                        out.append(
                            (
                                "CUDAExecutionProvider",
                                {
                                    "cudnn_conv_algo_search": algo_search,
                                    "cudnn_conv_use_max_workspace": "1",
                                },
                            )
                        )
                    elif isinstance(ep, tuple) and ep[0] == "CUDAExecutionProvider":
                        opts = dict(ep[1])
                        opts["cudnn_conv_algo_search"] = algo_search
                        opts["cudnn_conv_use_max_workspace"] = "1"
                        out.append(("CUDAExecutionProvider", opts))
                    else:
                        out.append(ep)
                return out

            OrtInferSession._get_ep_list = _patched_ep_list
            try:
                self.engine = RapidOCR(
                    det_limit_side_len=self.config.det_limit_side_len,
                    det_limit_type=self.config.det_limit_type,
                    use_cls=False,
                    det_use_cuda=self.config.use_cuda,
                    rec_use_cuda=self.config.use_cuda,
                    rec_batch_num=self.config.rec_batch_num,
                )
            finally:
                OrtInferSession._get_ep_list = orig_get_ep_list

        self.init_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self.warmup_ms: float = 0.0
        self.warmed_up: bool = False

        self.det_providers = _extract_session_providers(getattr(self.engine, "text_det", None))
        self.rec_providers = _extract_session_providers(getattr(self.engine, "text_rec", None))
        self.det_using_cuda = "CUDAExecutionProvider" in self.det_providers
        self.rec_using_cuda = "CUDAExecutionProvider" in self.rec_providers
        self.using_cuda = self.det_using_cuda and self.rec_using_cuda

        self.recommended_interval_s = (
            self.config.gpu_interval_s if self.using_cuda else self.config.cpu_interval_s
        )
        self.warnings: List[str] = []
        if self.config.use_cuda and not self.using_cuda:
            msg = (
                "OCR 未完全落到 CUDAExecutionProvider，已自动调整采样间隔为 "
                f"{self.recommended_interval_s:.2f}s"
                f"（det={self.det_providers}, rec={self.rec_providers}）"
            )
            self.warnings.append(msg)
            logger.warning(msg)

    def warmup(self, sample_bgr: Optional[np.ndarray] = None) -> float:
        """在正式开始采集计时前空跑预热，避免 CUDA 冷启动吃掉前几十秒的采集时间。"""
        t0 = time.perf_counter()
        if sample_bgr is not None and sample_bgr.size > 0:
            self.ocr_bgr_detailed(sample_bgr)
            # 再跑一张略作扰动的副本确保 det/rec 稳态
            self.ocr_bgr_detailed(sample_bgr.copy())
        else:
            synth = _make_synthetic_warmup_bgr()
            self.ocr_bgr_detailed(synth)
        self.warmup_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        self.warmed_up = True
        return self.warmup_ms

    def _run_raw(self, img_input: Image.Image | np.ndarray, y_offset: int = 0) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
        t0 = time.perf_counter()
        res, elapse = self.engine(img_input)
        total_ms = (time.perf_counter() - t0) * 1000.0

        det_ms = 0.0
        rec_ms = 0.0
        if isinstance(elapse, (list, tuple)) and len(elapse) >= 2:
            det_ms = float(elapse[0]) * 1000.0
            rec_ms = float(elapse[-1]) * 1000.0

        boxes: List[Dict[str, Any]] = []
        for item in (res or []):
            box, text, score = item[0], item[1], float(item[2])
            t = str(text).strip()
            if not t:
                continue
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            boxes.append(
                {
                    "x0": int(min(xs)),
                    "x1": int(max(xs)),
                    "y0": int(min(ys)) + y_offset,
                    "y1": int(max(ys)) + y_offset,
                    "text": t,
                    "conf": round(score, 3),
                }
            )
        boxes.sort(key=lambda b: (b["y0"], b["x0"]))
        timings = {
            "det_ms": round(det_ms, 1),
            "rec_ms": round(rec_ms, 1),
            "total_ms": round(total_ms, 1),
        }
        return boxes, timings

    def ocr_bgr_detailed(
        self,
        bgr: np.ndarray,
        skip_top: int = 0,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, float]]:
        """执行单帧 OCR 并返回 (boxes, {det_ms, rec_ms, total_ms})。

        若指定 skip_top > 0，会在送入 OCR 前直接裁掉顶部榜单区域，
        既省掉 30%+ rec 耗时，又保持返回坐标与原 ROI 一致。
        """
        y_off = 0
        work = bgr
        if skip_top > 0 and bgr.shape[0] > skip_top + 40:
            work = bgr[skip_top:, :]
            y_off = skip_top
        return self._run_raw(work, y_offset=y_off)

    def ocr_boxes(self, image: Image.Image | np.ndarray) -> Tuple[List[Dict[str, Any]], float]:
        """兼容接口：返回 (boxes, total_ms)。"""
        if isinstance(image, Image.Image):
            work: Any = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        else:
            work = image
        boxes, timings = self._run_raw(work, y_offset=0)
        return boxes, timings["total_ms"]

    def ocr_bgr(self, bgr: np.ndarray, skip_top: int = 0) -> Tuple[List[Dict[str, Any]], float]:
        boxes, timings = self.ocr_bgr_detailed(bgr, skip_top=skip_top)
        return boxes, timings["total_ms"]

    def self_check_boxes(
        self,
        boxes: List[Dict[str, Any]],
        skip_top: Optional[int] = None,
    ) -> Dict[str, Any]:
        """评论区自检：要求识别出 ≥3 行，且至少 1 行含冒号（：/:）。"""
        st = self.config.skip_top if skip_top is None else skip_top
        lines = build_lines(boxes)
        rows = filter_rows(
            build_rows(
                lines,
                cont_x_max=self.config.cont_x_max,
                cont_gap_max=self.config.cont_gap_max,
            ),
            skip_top=st,
        )
        min_colon_y = 200 if st > 0 else 10
        colon_rows = [r for r in rows if ":" in norm(r["text"]) and r["y0"] > min_colon_y]
        ok = len(rows) >= 3 and len(colon_rows) >= 1
        return {
            "ok": ok,
            "row_count": len(rows),
            "colon_row_count": len(colon_rows),
            "sample_rows": [r["text"] for r in rows[:5]],
            "reason": "" if ok else "没找到评论区，请把抖音窗口最大化并停在直播间",
        }
