"""图像预处理：中文路径安全读写、自适应全高 ROI 定位、按行动态徽章掩膜。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image

from .config import DEFAULT_ROI_TABLE, LiveChatConfig


def read_image_bgr(path: str | Path) -> np.ndarray:
    """中文路径安全读图（避免 cv2.imread 遇中文路径静默返回 None）。"""
    img = Image.open(path).convert("RGB")
    return cv2.cvtColor(np.asarray(img), cv2.COLOR_RGB2BGR)


def save_image_bgr(path: str | Path, bgr: np.ndarray) -> None:
    """中文路径安全写图（避免 cv2.imwrite 遇中文路径静默失败）。"""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ext = out.suffix.lower() or ".png"
    ok, buf = cv2.imencode(ext, bgr)
    if not ok:
        raise RuntimeError(f"图像编码失败: {out}")
    buf.tofile(str(out))


def clamp_roi(roi: Tuple[int, int, int, int], width: int, height: int) -> Tuple[int, int, int, int]:
    rx, ry, rw, rh = (int(v) for v in roi)
    rx = max(0, min(rx, max(0, width - 1)))
    ry = max(0, min(ry, max(0, height - 1)))
    rw = max(1, min(rw, width - rx))
    rh = max(1, min(rh, height - ry))
    return (rx, ry, rw, rh)


def crop_roi(frame_bgr: np.ndarray, roi: Tuple[int, int, int, int]) -> np.ndarray:
    h, w = frame_bgr.shape[:2]
    rx, ry, rw, rh = clamp_roi(roi, w, h)
    return frame_bgr[ry:ry + rh, rx:rx + rw]


def suggest_roi_by_size(width: int, height: int) -> Tuple[int, int, int, int]:
    """根据窗口尺寸查表或按比例估算评论区 ROI（绝不把高窗口强行夹在 910px）。"""
    # 仅在宽高均接近 1032/1048 基准时才使用固定查表，高屏（如 1528 高）走全高比例估算
    if height <= 1120:
        if width in DEFAULT_ROI_TABLE:
            return clamp_roi(DEFAULT_ROI_TABLE[width], width, height)
        closest = min(DEFAULT_ROI_TABLE.keys(), key=lambda k: abs(k - width))
        if abs(closest - width) <= 24:
            rx, ry, rw, _ = DEFAULT_ROI_TABLE[closest]
            rh = max(200, height - ry - int(round(height * 0.065)))
            return clamp_roi((rx, ry, rw, rh), width, height)

    rw = max(240, min(580, int(round(width * 0.255))))
    rx = max(0, width - rw)
    ry = int(round(height * 0.05))
    rh = max(200, height - ry - int(round(height * 0.065)))
    return clamp_roi((rx, ry, rw, rh), width, height)


def _detect_panel_divider_x(frame_bgr: np.ndarray) -> Optional[int]:
    """在右侧 45% 区域寻找评论区面板的左边界。

    优先级：
    1) 垂直亮度阶跃投影：抖音评论区面板为统一暗色底，与左侧视频区之间存在贯穿
       y∈[0.15h, 0.85h] 的笔直阶跃线；
    2) Canny + HoughLinesP 近垂直长线段回退。
    """
    h, w = frame_bgr.shape[:2]
    if w < 400 or h < 300:
        return None
    x_start = int(w * 0.55)
    x_min = int(w * 0.60)
    x_max = int(w * 0.90)
    gray = cv2.cvtColor(frame_bgr[:, x_start:], cv2.COLOR_BGR2GRAY)

    # 方法 1：水平梯度垂直一致性投影
    y0, y1 = int(h * 0.15), int(h * 0.85)
    band = gray[y0:y1, :].astype(np.float32)
    gx = np.abs(np.diff(band, axis=1))
    col_score = (gx > 3.0).mean(axis=0)
    best_x = None
    best_score = 0.0
    for c in range(col_score.shape[0]):
        full_x = x_start + c + 1
        if not (x_min <= full_x <= x_max):
            continue
        sc = float(col_score[c])
        if sc > best_score:
            best_score = sc
            best_x = full_x
    if best_x is not None and best_score >= 0.82 and (w - best_x) >= 180:
        return best_x

    # 方法 2：Canny + HoughLinesP 回退
    edges = cv2.Canny(gray, 15, 50)
    min_len = min(400, int(h * 0.40))
    lines = cv2.HoughLinesP(
        edges, 1, np.pi / 180.0, threshold=80, minLineLength=min_len, maxLineGap=30
    )
    if lines is not None:
        cands = []
        for x1, ly1, x2, ly2 in lines.reshape(-1, 4):
            if abs(int(x2) - int(x1)) <= 2:
                full_x = x_start + (int(x1) + int(x2)) // 2
                length = abs(int(ly2) - int(ly1))
                if x_min <= full_x <= x_max and (w - full_x) >= 180:
                    cands.append((length, full_x))
        if cands:
            cands.sort(reverse=True)
            return cands[0][1]

    return None


def _detect_panel_vertical_bounds(
    frame_bgr: np.ndarray,
    div_x: int,
    cfg: LiveChatConfig,
) -> Tuple[int, int, int]:
    """在已定位的评论面板内部自动探测：
    - 顶部贡献榜 TOP3 卡片底边（作为聊天流起点 ry，避免浪费 OCR 在榜单上）
    - 底部输入框「与大家互动一下...」顶边（作为聊天流终点 y_end，不再夹死在 910）

    返回: (ry, y_end, recommended_skip_top)
    """
    h, w = frame_bgr.shape[:2]
    x0 = min(w - 2, div_x + 15)
    x1 = max(x0 + 1, w - 15)
    p_gray = cv2.cvtColor(frame_bgr[:, x0:x1], cv2.COLOR_BGR2GRAY)
    row_med = np.median(p_gray, axis=1)
    bg_med = float(np.median(row_med[int(h * 0.40):int(h * 0.82)]))

    # 1) 探测顶部榜单卡片底边（榜单卡片底色略亮于聊天区，row_med >= bg_med + 3）
    in_card = False
    card_end = 0
    for y in range(int(h * 0.05), int(h * 0.45)):
        if row_med[y] >= bg_med + 3.0:
            in_card = True
            card_end = y
        elif in_card and (y - card_end) >= 12:
            break

    # 2) 探测底部输入框顶边（从底部 15% 向上扫描亮灰输入条）
    inp_top = h - int(round(h * cfg.roi_bottom_ratio))
    for y in range(h - 10, int(h * 0.85), -1):
        if row_med[y] >= bg_med + 8.0:
            inp_top = y

    if card_end >= int(h * 0.14):
        ry = min(card_end + 4, max(0, inp_top - 200))
        rec_skip_top = 0
    else:
        ry = cfg.roi_top_margin
        rec_skip_top = min(cfg.skip_top, max(0, int((inp_top - ry) * 0.25)))

    y_end = max(ry + 200, min(h, inp_top))
    return ry, y_end, rec_skip_top


def detect_roi_with_meta(
    frame_bgr: np.ndarray,
    config: Optional[LiveChatConfig] = None,
    use_cache: bool = True,
) -> Tuple[Tuple[int, int, int, int], str, int]:
    """自动定位评论区 ROI 并返回 ((x, y, w, h), source, recommended_skip_top)。

    特点：
    - 从评论面板左分割线内侧 +2px 起裁，不带入左侧视频飘屏弹幕；
    - 上下边界自动贴合榜单底边与底部输入框顶边，兼容 1032 / 1440 / 1528 等任意高度窗口。
    """
    h, w = frame_bgr.shape[:2]
    cfg = config or LiveChatConfig()

    if use_cache:
        cached = cfg.get_cached_roi(w, h)
        if cached is not None:
            roi_c, sk_c = cached
            return clamp_roi(roi_c, w, h), "cache", sk_c

    div_x = _detect_panel_divider_x(frame_bgr)
    if div_x is not None:
        rx = min(w - 10, div_x + 2)
        ry, y_end, rec_skip = _detect_panel_vertical_bounds(frame_bgr, div_x, cfg)
        rw = w - rx
        rh = max(200, y_end - ry)
        roi = clamp_roi((rx, ry, rw, rh), w, h)
        return roi, "auto_divider", rec_skip

    roi = suggest_roi_by_size(w, h)
    return roi, "table", cfg.skip_top


def detect_roi(
    frame_bgr: np.ndarray,
    config: Optional[LiveChatConfig] = None,
    use_cache: bool = True,
) -> Tuple[Tuple[int, int, int, int], str]:
    """兼容接口：返回 ((x, y, w, h), source)。"""
    roi, src, _ = detect_roi_with_meta(frame_bgr, config=config, use_cache=use_cache)
    return roi, src


def mask_badges_with_bands(
    bgr: np.ndarray,
    v_thr: int = 72,
    bg_dist: int = 24,
    min_h: int = 14,
    fill_thr: float = 0.76,
    solid_col_thr: float = 0.72,
    **_: object,
) -> Tuple[np.ndarray, int, List[Dict[str, Any]]]:
    """按亮度投影切出视觉行带，动态遮盖左端实心徽章簇，并返回先验行带元数据。

    返回:
      (masked_bgr, painted_badge_count, row_bands)
      其中 row_bands 每项为 {"y0": int, "y1": int, "has_badge": bool, "badge_count": int}，
      供下游 build_lines / build_rows 做行边界切割，防止密集刷屏时跨行粘连。
    """
    out = bgr.copy()
    h, w = bgr.shape[:2]
    if w < 100 or h < 30:
        return out, 0, []

    # 取右侧 85% 面板区域的中位色作为背景底色（自动忽略左侧可能残留的暗色视频边）
    bg = np.median(bgr[:, int(w * 0.15):].reshape(-1, 3), axis=0)
    bg_u8 = bg.astype(np.uint8)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    dist = np.abs(bgr.astype(np.int16) - bg.astype(np.int16)).max(axis=2)
    fg = (hsv[:, :, 2] > v_thr) & (dist > bg_dist)

    # 亮度前景水平投影切出每一条视觉文本行带 [s, e]
    row_fg = fg.sum(axis=1) >= 6
    max_scan_x = min(w, max(230, int(w * 0.58)))
    max_first_x = max(90, int(w * 0.25))
    painted = 0
    row_bands: List[Dict[str, Any]] = []
    y = 0

    while y < h:
        if not row_fg[y]:
            y += 1
            continue
        s = y
        e = y
        gap = 0
        j = y
        while j < h:
            if row_fg[j]:
                e = j
                gap = 0
            else:
                gap += 1
                if gap > 3:
                    break
            j += 1

        band_h = e - s + 1
        band_badges = 0
        if band_h >= max(10, min_h - 2):
            col_on = fg[s:e + 1, :max_scan_x].sum(axis=0) >= 2
            x = 0
            seg_idx = 0
            cluster_start_x: Optional[int] = None
            while x < max_scan_x:
                if not col_on[x]:
                    x += 1
                    continue
                sx = x
                ex = x
                g = 0
                k = x
                while k < max_scan_x:
                    if col_on[k]:
                        ex = k
                        g = 0
                    else:
                        g += 1
                        if g > 3:
                            break
                    k += 1

                if seg_idx == 0 and sx > max_first_x:
                    break
                if cluster_start_x is not None and (ex - cluster_start_x + 1) > 225:
                    break

                seg_w = ex - sx + 1
                if seg_w < 8 or seg_w > 210:
                    break

                patch_fg = fg[s:e + 1, sx:ex + 1]
                ys = np.where(patch_fg.any(axis=1))[0]
                if len(ys) == 0:
                    break
                py0, py1 = int(ys[0]), int(ys[-1])
                ph = py1 - py0 + 1
                tight_fg = patch_fg[py0:py1 + 1, :]
                area_fill = float(tight_fg.mean())
                solid_cols = float((tight_fg.mean(axis=0) >= 0.65).mean())
                sat_vals = hsv[s + py0:s + py1 + 1, sx:ex + 1, 1][tight_fg]
                p75_s = float(np.percentile(sat_vals, 75)) if sat_vals.size else 0.0
                ratio = seg_w / max(1.0, float(ph))

                # 1) 标准紧凑徽章（等级药丸、心形灯牌、VIP 图标）
                is_compact_badge = (
                    ph >= min_h
                    and 0.70 <= ratio <= 3.20
                    and (
                        (area_fill >= fill_thr and solid_cols >= solid_col_thr and (p75_s >= 80.0 or area_fill >= 0.85))
                        or (
                            seg_idx > 0
                            and area_fill >= 0.70
                            and solid_cols >= 0.65
                            and p75_s >= 150.0
                        )
                    )
                )
                # 2) 宽粉丝团灯牌（如 [♥15 陈泽]，宽 55–120px，ratio≈3.2–5.5）或相邻合并彩色徽章簇（宽≤210px）
                is_wide_fan_badge = (
                    ph >= min_h
                    and 18 <= seg_w <= 210
                    and ratio <= 8.5
                    and area_fill >= 0.82
                    and solid_cols >= 0.82
                    and p75_s >= 120.0
                )

                if not (is_compact_badge or is_wide_fan_badge):
                    break

                if cluster_start_x is None:
                    cluster_start_x = sx
                y0_p = max(0, s + py0 - 2)
                y1_p = min(h, s + py1 + 3)
                x0_p = max(0, sx - 2)
                x1_p = min(w, ex + 3)
                out[y0_p:y1_p, x0_p:x1_p] = bg_u8
                painted += 1
                band_badges += 1
                seg_idx += 1
                x = k

        if band_h >= 8:
            row_bands.append(
                {
                    "y0": int(s),
                    "y1": int(e),
                    "has_badge": band_badges > 0,
                    "badge_count": band_badges,
                }
            )
        y = j

    return out, painted, row_bands


def mask_badges(
    bgr: np.ndarray,
    v_thr: int = 72,
    bg_dist: int = 24,
    min_h: int = 14,
    fill_thr: float = 0.76,
    solid_col_thr: float = 0.72,
    **kwargs: object,
) -> Tuple[np.ndarray, int]:
    """兼容接口：执行动态徽章掩膜并返回 (masked_bgr, painted_count)。"""
    out, painted, _ = mask_badges_with_bands(
        bgr,
        v_thr=v_thr,
        bg_dist=bg_dist,
        min_h=min_h,
        fill_thr=fill_thr,
        solid_col_thr=solid_col_thr,
        **kwargs,
    )
    return out, painted
