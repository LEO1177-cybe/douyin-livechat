"""评论列尾部新增去重器（TailDiffer）。

核心原则：
1) 比对相似度前必须先剥离徽章/符号前缀（strip_badge_prefix），
   避免 "Q33 竖白同异:..." 与 "竖白同异:..."、"）沅:..." 与 "沅:..." 相似度跌破阈值造成重复写入；
2) 仅对列表下半部（j >= tail_from）持续停留的 equal 行刷新 mem 时间戳，
   既防止静止超 20s 的旧消息因偶发 OCR 抖动重发，又不影响上半部旧礼物滚出后同一用户再次送礼。
"""
from __future__ import annotations

import difflib
import re
from typing import Dict, List, Sequence, Tuple

from .parse import strip_badge_prefix
from .rebuild import norm

_FLICKER_PUNCT_RE = re.compile(r"[!！?？.。·,，;；送出]")


def sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def dedupe_key_text(text: str) -> str:
    """去重专用文本标准化：先在保留空格的原文上剥除徽章前缀，再归一空白与 OCR 抖动符号。"""
    stripped = strip_badge_prefix(text)
    s = norm(stripped)
    s = s.replace("粉丝国", "粉丝团").replace("粉兰国", "粉丝团").replace("粉红国", "粉丝团")
    s = s.replace("×", "x").replace("X", "x").replace("*", "x")
    s = _FLICKER_PUNCT_RE.sub("", s)
    return s


class TailDiffer:
    """只放行「列表下半部的新增行」，并用模糊记忆窗口压制 OCR 抖动。"""

    def __init__(
        self,
        sim_thr: float = 0.9,
        mem_ttl: float = 20.0,
        tail_frac: float = 0.5,
        mem_max_age: float = 120.0,
        mem_max_len: int = 400,
    ) -> None:
        self.prev: List[str] = []
        self.mem: List[Tuple[str, float]] = []  # [(normalized_prefix_stripped_text, ts)]
        self.sim_thr = sim_thr
        self.mem_ttl = mem_ttl
        self.tail_frac = tail_frac
        self.mem_max_age = mem_max_age
        self.mem_max_len = mem_max_len
        self.stats: Dict[str, int] = {"cand": 0, "suppressed": 0}

    def reset_view(self) -> None:
        """清空上一帧视图（用于窗口恢复/切换直播间），保留最近记忆防重复写旧消息。"""
        self.prev = []

    def _seen(self, text: str, now: float) -> bool:
        for t, ts in self.mem:
            if now - ts < self.mem_ttl and sim(t, text) >= self.sim_thr:
                return True
        return False

    def update(self, texts: Sequence[str], now: float) -> List[int]:
        cur = [dedupe_key_text(t) for t in texts]
        if not self.prev:
            self.prev = cur
            for t in cur:
                if t:
                    self.mem.append((t, now))
            self._prune(now)
            return []  # 首帧当作已有历史，不写入文档

        sm = difflib.SequenceMatcher(a=self.prev, b=cur, autojunk=False)
        tail_from = int(len(cur) * self.tail_frac)
        # 仅对最底部的稳定停留行刷新 mem 时间戳，避免中上部旧礼物/弹幕刷长 TTL 后误杀同一用户再次发言/送礼
        refresh_from = max(tail_from, int(len(cur) * 0.55))
        out: List[int] = []
        still_visible = set()
        for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                for j in range(j1, j2):
                    if j >= refresh_from and cur[j]:
                        still_visible.add(cur[j])
                continue
            if tag not in ("insert", "replace"):
                continue
            for j in range(j1, j2):
                if j < tail_from:
                    continue  # 顶部冒出来的多是旧消息重排，不是新消息
                if not cur[j]:
                    continue
                self.stats["cand"] += 1
                if self._seen(cur[j], now):
                    self.stats["suppressed"] += 1
                    continue
                out.append(j)

        # 刷新仍在下半部停留的旧消息时间戳，避免静止超过 mem_ttl 后因偶发 OCR 抖动重复写入
        if still_visible:
            self.mem = [(t, now if t in still_visible else ts) for t, ts in self.mem]
            known = {t for t, _ in self.mem}
            for t in still_visible:
                if t not in known:
                    self.mem.append((t, now))

        for j in out:
            self.mem.append((cur[j], now))
        self._prune(now)
        self.prev = cur
        return out

    def _prune(self, now: float) -> None:
        cutoff = now - self.mem_max_age
        self.mem = [(t, ts) for t, ts in self.mem if ts >= cutoff][-self.mem_max_len:]
