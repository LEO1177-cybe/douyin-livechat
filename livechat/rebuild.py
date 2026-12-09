"""文本规范化与行重建：OCR boxes → lines（y 聚合）→ rows（折行合并）。"""
from __future__ import annotations

import re
from typing import Any, Dict, List

_CN_DIGIT = "０１２３４５６７８９"
_PURE_DIGIT_RE = re.compile(r"^[0-9]+$")


def norm(s: str) -> str:
    """统一空白、全角数字和常见全角标点，供去重与分类使用。"""
    s = s.replace("\u200b", "").replace(" ", "").replace("\u00a0", "")
    for i, c in enumerate(_CN_DIGIT):
        s = s.replace(c, str(i))
    s = s.replace("：", ":").replace("，", ",").replace("Ｘ", "X").replace("ｘ", "x")
    return s


def build_lines(boxes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 OCR 框按 y 中心聚成行（同一行内按 x 拼接）。"""
    lines: List[Dict[str, Any]] = []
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
            lines.append({"yc": yc, "y0": b["y0"], "y1": b["y1"], "parts": [b]})

    lines.sort(key=lambda l: l["yc"])
    out: List[Dict[str, Any]] = []
    for ln in lines:
        ln["parts"].sort(key=lambda p: p["x0"])
        text = " ".join(p["text"] for p in ln["parts"]).strip()
        if not text:
            continue
        ln["text"] = text
        ln["x0"] = ln["parts"][0]["x0"]
        ln["conf"] = min(p["conf"] for p in ln["parts"])
        out.append(ln)
    return out


def _looks_like_new_message(text: str) -> bool:
    """判断一行是否明显是独立新消息而非上一行的折行续行。

    无论该行是否带有徽章（有徽章 x0≈68..180，无徽章如「放特：送出了…」x0≈29），
    只要行本身就是「用户名：内容」或礼物/进场/关注句式，就绝不能并入上一行。
    """
    t = norm(text)
    if not t:
        return False
    if "送出了" in t:
        return True
    if t.endswith("来了") or "加入了直播间" in t or "进入直播间" in t or "关注了主播" in t:
        return True
    if ":" in t:
        head, _, _ = t.partition(":")
        # 排除类似 "12:30" 的纯数字时间折行
        if head and not _PURE_DIGIT_RE.fullmatch(head):
            return True
    return False


def build_rows(
    lines: List[Dict[str, Any]],
    cont_x_max: int = 80,
    cont_gap_max: int = 14,
    **_: object,
) -> List[Dict[str, Any]]:
    """把行合并成「一条消息」：折行续行靠左（x0 < 80）且紧跟上一行下方。

    垂直间隙阈值随上一行高度自适应（max(cont_gap_max, int(prev_h * 0.85))），
    同时兼容 100% DPI（行高~16px，间隙≤14px）与 150% HiDPI（行高~25px，间隙≤21px）。
    """
    rows: List[Dict[str, Any]] = []
    for ln in lines:
        if rows:
            prev = rows[-1]
            gap = ln["y0"] - prev["y1"]
            prev_h = max(12, prev["y1"] - prev["y0"])
            eff_gap_max = max(cont_gap_max, int(prev_h * 0.85))
            is_cont = (
                ln["x0"] < cont_x_max
                and gap <= eff_gap_max
                and not _PURE_DIGIT_RE.match(ln["text"])
                and not _looks_like_new_message(ln["text"])
            )
            if is_cont and prev["text"]:
                prev["text"] = prev["text"] + ln["text"]
                prev["y1"] = ln["y1"]
                prev["conf"] = min(prev["conf"], ln["conf"])
                continue
        rows.append(
            {
                "y0": ln["y0"],
                "y1": ln["y1"],
                "text": ln["text"],
                "x0": ln["x0"],
                "conf": ln["conf"],
            }
        )
    return rows


def filter_rows(rows: List[Dict[str, Any]], skip_top: int = 180) -> List[Dict[str, Any]]:
    """过滤顶部标签页与贡献榜区域（若 ROI 已裁掉榜单则 skip_top=0）。"""
    if skip_top <= 0:
        return list(rows)
    return [r for r in rows if r["y0"] >= skip_top]
