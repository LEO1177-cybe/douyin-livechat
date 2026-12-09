"""文本规范化与行重建：先验视觉行带归位 → lines → rows（严格禁止跨行粘连）。"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence

_CN_DIGIT = "０１２３４５６７８９"
_PURE_DIGIT_RE = re.compile(r"^[0-9]+$")
_GIFT_DONE_RE = re.compile(r"[×xX*]\s*\d+\s*$")
_MASKED_MSG_RE = re.compile(r"(?:[\u4e00-\u9fffA-Za-z0-9★☆]?[*＊]{3,})")


def norm(s: str) -> str:
    """统一空白、全角数字和常见全角标点，供去重与分类使用。"""
    s = s.replace("\u200b", "").replace(" ", "").replace("\u00a0", "")
    for i, c in enumerate(_CN_DIGIT):
        s = s.replace(c, str(i))
    s = s.replace("：", ":").replace("，", ",").replace("Ｘ", "X").replace("ｘ", "x")
    return s


def _match_band_index(box: Dict[str, Any], row_bands: Sequence[Dict[str, Any]]) -> Optional[int]:
    """把 OCR 框按最大垂直重叠归位到亮度投影切出的先验视觉行带。"""
    by0, by1 = int(box["y0"]), int(box["y1"])
    byc = (by0 + by1) / 2.0
    bh = max(1, by1 - by0)

    best_idx: Optional[int] = None
    best_overlap = 0
    for idx, band in enumerate(row_bands):
        ov = min(by1, int(band["y1"])) - max(by0, int(band["y0"]))
        if ov > best_overlap:
            best_overlap = ov
            best_idx = idx
    if best_idx is not None and best_overlap > 0:
        return best_idx

    # 若框略微偏出行带边缘（如标点偏移），允许吸附到中心距 <= 0.45*bh 的最近行带
    nearest_idx: Optional[int] = None
    nearest_dist = float("inf")
    for idx, band in enumerate(row_bands):
        bc = (int(band["y0"]) + int(band["y1"])) / 2.0
        d = abs(byc - bc)
        if d < nearest_dist:
            nearest_dist = d
            nearest_idx = idx
    if nearest_idx is not None and nearest_dist <= max(6.0, bh * 0.45):
        return nearest_idx
    return None


def build_lines(
    boxes: List[Dict[str, Any]],
    row_bands: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """把 OCR 框归位并聚成行（同一行内按 x 拼接）。

    若提供亮度投影先验行带 `row_bands`，先将每个 OCR 框归位到所属行带，
    严禁跨行带合并，根治密集刷屏时相邻行被粘成一行的问题。
    """
    lines: List[Dict[str, Any]] = []

    if row_bands:
        band_buckets: Dict[int, List[Dict[str, Any]]] = {}
        unmatched: List[Dict[str, Any]] = []
        for b in boxes:
            bi = _match_band_index(b, row_bands)
            if bi is not None:
                band_buckets.setdefault(bi, []).append(b)
            else:
                unmatched.append(b)

        for bi, parts in sorted(band_buckets.items()):
            band = row_bands[bi]
            y0 = min(p["y0"] for p in parts)
            y1 = max(p["y1"] for p in parts)
            lines.append(
                {
                    "yc": (y0 + y1) / 2.0,
                    "y0": y0,
                    "y1": y1,
                    "parts": parts,
                    "band_idx": bi,
                    "has_badge": bool(band.get("has_badge", False)),
                }
            )

        # 极少数未命中先验行带的框按传统 y 聚类兜底，但绝不并入已有先验行带
        extra: List[Dict[str, Any]] = []
        for b in unmatched:
            yc = (b["y0"] + b["y1"]) / 2.0
            placed = False
            for ln in extra:
                if abs(ln["yc"] - yc) <= max(6.0, (b["y1"] - b["y0"]) * 0.45):
                    ln["parts"].append(b)
                    ln["yc"] = (ln["yc"] * (len(ln["parts"]) - 1) + yc) / len(ln["parts"])
                    ln["y0"] = min(ln["y0"], b["y0"])
                    ln["y1"] = max(ln["y1"], b["y1"])
                    placed = True
                    break
            if not placed:
                extra.append({"yc": yc, "y0": b["y0"], "y1": b["y1"], "parts": [b], "band_idx": None, "has_badge": False})
        lines.extend(extra)
    else:
        for b in boxes:
            yc = (b["y0"] + b["y1"]) / 2.0
            placed = False
            for ln in lines:
                if abs(ln["yc"] - yc) <= max(6.0, (b["y1"] - b["y0"]) * 0.45):
                    ln["parts"].append(b)
                    ln["yc"] = (ln["yc"] * (len(ln["parts"]) - 1) + yc) / len(ln["parts"])
                    ln["y0"] = min(ln["y0"], b["y0"])
                    ln["y1"] = max(ln["y1"], b["y1"])
                    placed = True
                    break
            if not placed:
                lines.append({"yc": yc, "y0": b["y0"], "y1": b["y1"], "parts": [b], "band_idx": None, "has_badge": False})

    lines.sort(key=lambda l: l["yc"])
    out: List[Dict[str, Any]] = []
    for ln in lines:
        ln["parts"].sort(key=lambda p: p["x0"])
        text = " ".join(p["text"] for p in ln["parts"]).strip()
        if not text:
            continue
        ln["text"] = text
        ln["x0"] = ln["parts"][0]["x0"]
        ln["x1"] = max(p["x1"] for p in ln["parts"])
        ln["conf"] = min(p["conf"] for p in ln["parts"])
        out.append(ln)
    return out


def _looks_like_new_message(text: str) -> bool:
    """判断一行是否明显是独立新消息而非上一行的折行续行。"""
    t = norm(text)
    if not t:
        return False
    if "送出了" in t or "为主播点赞了" in t:
        return True
    if t.endswith("来了") or "加入了直播间" in t or "进入直播间" in t or "关注了主播" in t:
        return True
    if ":" in t:
        head, _, _ = t.partition(":")
        if head and not _PURE_DIGIT_RE.fullmatch(head):
            return True
    # 密集刷屏中未登录打码用户名漏读冒号时常呈现 "杜******666" / "*****666"，绝非上一行折行
    if _MASKED_MSG_RE.search(t):
        return True
    return False


def build_rows(
    lines: List[Dict[str, Any]],
    cont_x_max: int = 80,
    cont_gap_max: int = 14,
    roi_w: int = 0,
    wrap_min_x1_ratio: float = 0.68,
    **_: object,
) -> List[Dict[str, Any]]:
    """把视觉行合并成「一条消息」，同时用四重物理不变量严防跨消息粘连：

    1) 续行所在视觉行带不得有徽章（折行第二行不可能带等级/粉丝团徽章）；
    2) 上一行必须贴近右边界才可能发生折行（x1/roi_w >= 0.68，或以「送出了」结尾且尚未以 ×N 结束）；
    3) 垂直间隙必须落在紧致折行范围内（<= min(cont_gap_max, max(9, 0.48 * prev_h))），
       与消息间距（12–36px）拉开 2 倍安全间隔；
    4) 续行必须靠左（x0 < cont_x_max）且不具备独立新消息特征（冒号/送出了/来了/点赞/打码名）。
    """
    rows: List[Dict[str, Any]] = []
    for ln in lines:
        ln_x1 = int(ln.get("x1", ln["x0"]))
        if rows:
            prev = rows[-1]
            prev_norm = norm(prev["text"])
            gap = ln["y0"] - prev["y1"]
            prev_h = max(12, prev["y1"] - prev["y0"])
            # 折行实测间距：100% DPI 0–6px、150% HiDPI 8–9px；消息间距：12–36px
            eff_gap_max = min(cont_gap_max, max(9, int(prev_h * 0.48)))

            prev_can_wrap = not bool(_GIFT_DONE_RE.search(prev_norm))
            if prev_can_wrap and roi_w > 0:
                prev_x1 = int(prev.get("x1", roi_w))
                prev_can_wrap = (prev_x1 >= roi_w * wrap_min_x1_ratio) or prev_norm.endswith("送出了")

            is_cont = (
                prev_can_wrap
                and not bool(ln.get("has_badge", False))
                and ln["x0"] < cont_x_max
                and gap <= eff_gap_max
                and not _PURE_DIGIT_RE.match(ln["text"])
                and not _looks_like_new_message(ln["text"])
            )
            if is_cont and prev["text"]:
                prev["text"] = prev["text"] + ln["text"]
                prev["y1"] = ln["y1"]
                prev["x1"] = max(int(prev.get("x1", 0)), ln_x1)
                prev["conf"] = min(prev["conf"], ln["conf"])
                continue
        rows.append(
            {
                "y0": ln["y0"],
                "y1": ln["y1"],
                "text": ln["text"],
                "x0": ln["x0"],
                "x1": ln_x1,
                "conf": ln["conf"],
            }
        )
    return rows


def filter_rows(rows: List[Dict[str, Any]], skip_top: int = 180) -> List[Dict[str, Any]]:
    """过滤顶部标签页与贡献榜区域（若 ROI 已裁掉榜单则 skip_top=0）。"""
    if skip_top <= 0:
        return list(rows)
    return [r for r in rows if r["y0"] >= skip_top]
