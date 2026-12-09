"""用户名 OCR 变体归并与短窗重复弹幕合并。

规则：
1) 名字归并（作用于 chat / gift / role）：
   - 比较前先清洗徽章残片与空白；
   - 长度差 <= 2 且相似度 >= 0.8 视为同一人；
   - 兼顾 3–4 字中文名单个 OCR 形近字错认（如 冷笙炽 / 冷笙烂 / 冷笙烬，同位 2/3 汉字一致）；
   - 合并到出现次数最多的写法（同频按平均置信度、清洗干净度与首次出现顺序择优）；
   - 原写法保留在事件 `alias` 字段，完全可追溯。
2) 2 秒内同人相似弹幕合并：
   - 同一归并用户在 2 秒窗口内，规范化后相似度 >= 0.9 的弹幕合并为一条，保留置信度最高的写法。
"""
from __future__ import annotations

import difflib
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .parse import clean_name

ALIAS_KINDS = frozenset({"chat", "gift", "role"})

_CHAT_PUNCT_TRANS = str.maketrans({
    "．": ".",
    "。": ".",
    "？": "?",
    "！": "!",
    "，": ",",
    "：": ":",
    "；": ";",
    "（": "(",
    "）": ")",
    "　": " ",
})
_SPACE_RE = re.compile(r"\s+")


def _norm_user_cmp(name: str) -> str:
    """用户比对用标准化：清洗残留徽章并去空白与空引号，避免 '15F陈泽 宽泛' 与 '陈泽宽泛' 割裂。"""
    cleaned = clean_name(name) or name.strip()
    s = _SPACE_RE.sub("", cleaned).strip("“”\"'")
    return s.lower()


def _is_cjk(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff"


def same_user_name(
    a: str,
    b: str,
    sim_thr: float = 0.8,
    max_len_diff: int = 2,
) -> bool:
    """判断两个用户名写法是否属于同一人的 OCR 变体。"""
    ca = _norm_user_cmp(a)
    cb = _norm_user_cmp(b)
    if not ca or not cb:
        return False
    # 抖音对未登录观众的名字会打码（"徐*****"）。打码名之间毫无区分度，
    # 一旦参与归并会把不同观众合并成一个人，必须直接排除。
    if ("*" in ca or "＊" in ca or "*" in cb or "＊" in cb) and ca != cb:
        return False
    if ca == cb:
        return True
    if abs(len(ca) - len(cb)) > max_len_diff:
        return False

    ratio = difflib.SequenceMatcher(None, ca, cb).ratio()
    if ratio >= sim_thr:
        return True

    # 3–4 字中文名单个 OCR 错字（如 冷笙炽 / 冷笙烂 / 冷笙烬，SequenceMatcher 为 4/6=0.667）
    if len(ca) == len(cb) and 3 <= len(ca) <= 4:
        same_pos = sum(1 for x, y in zip(ca, cb) if x == y)
        cjk_same = sum(1 for x, y in zip(ca, cb) if x == y and _is_cjk(x))
        if same_pos == len(ca) - 1 and cjk_same >= 2:
            return True

    return False


def norm_chat_text(text: str) -> str:
    """弹幕比对标准化：统一全角标点与空白。"""
    s = str(text or "").translate(_CHAT_PUNCT_TRANS)
    s = _SPACE_RE.sub("", s).lower()
    return s


def chat_similarity(a: str, b: str) -> float:
    na = norm_chat_text(a)
    nb = norm_chat_text(b)
    if na == nb:
        return 1.0
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


class UserAliasMerger:
    """在线 + 离线全局用户名归并器（并查集聚类，按簇内频次择优）。"""

    def __init__(self, sim_thr: float = 0.8, max_len_diff: int = 2) -> None:
        self.sim_thr = float(sim_thr)
        self.max_len_diff = int(max_len_diff)
        self._parent: Dict[str, str] = {}
        self._counts: Dict[str, int] = {}
        self._conf_sum: Dict[str, float] = {}
        self._first_order: Dict[str, int] = {}
        self._seq = 0

    def _find(self, x: str) -> str:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            nxt = self._parent[x]
            self._parent[x] = root
            x = nxt
        return root

    def _union(self, a: str, b: str) -> None:
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            if self._first_order[ra] <= self._first_order[rb]:
                self._parent[rb] = ra
            else:
                self._parent[ra] = rb

    def _pick_winner(self, members: Iterable[str]) -> str:
        def _sort_key(name: str) -> Tuple[int, int, float, int]:
            cnt = self._counts.get(name, 0)
            avg_conf = self._conf_sum.get(name, 0.0) / max(1, cnt)
            cleaned = clean_name(name)
            # 1) 频次最高优先；2) 无残留徽章/多余空格优先；3) 平均置信度最高；4) 最早出现
            is_clean = 0 if (cleaned and cleaned == name and " " not in name) else (1 if cleaned == name else 2)
            return (-cnt, is_clean, -round(avg_conf, 4), self._first_order.get(name, 0))

        return min(members, key=_sort_key)

    def register(self, raw_name: str, conf: float = 1.0) -> str:
        """登记一次用户名出现并返回当前簇的规范主名。"""
        name = str(raw_name or "").strip()
        if not name:
            return ""
        if name not in self._parent:
            self._parent[name] = name
            self._counts[name] = 0
            self._conf_sum[name] = 0.0
            self._first_order[name] = self._seq
            self._seq += 1
            for other in list(self._parent.keys()):
                if other != name and same_user_name(name, other, self.sim_thr, self.max_len_diff):
                    self._union(name, other)

        self._counts[name] += 1
        self._conf_sum[name] += float(conf)

        root = self._find(name)
        members = [m for m in self._parent if self._find(m) == root]
        return self._pick_winner(members)

    def build_mapping(self) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
        """生成全局最终映射：
        - raw_to_canon: 每个原始写法 -> 最终规范主名
        - canon_to_aliases: 存在变体的规范主名 -> 其他原始写法列表（按频次降序）
        """
        clusters: Dict[str, List[str]] = defaultdict(list)
        for name in self._parent:
            clusters[self._find(name)].append(name)

        raw_to_canon: Dict[str, str] = {}
        canon_to_aliases: Dict[str, List[str]] = {}
        for members in clusters.values():
            winner = self._pick_winner(members)
            for m in members:
                raw_to_canon[m] = winner
            others = [m for m in members if m != winner]
            if others:
                others.sort(key=lambda m: (-self._counts.get(m, 0), self._first_order.get(m, 0)))
                canon_to_aliases[winner] = others
        return raw_to_canon, canon_to_aliases


def consolidate_events(
    events: Sequence[Dict[str, Any]],
    alias_sim_thr: float = 0.8,
    alias_max_len_diff: int = 2,
    chat_merge_window_s: float = 2.0,
    chat_merge_sim_thr: float = 0.9,
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """对会话事件列表执行：
    1) chat / gift / role 用户名全局归并（原写法保留在 `alias` 字段）；
    2) 同一归并用户 2 秒内相似度 >= 0.9 的弹幕合并成一条，保留置信度最高的一条。

    返回: (归并后的事件列表, {规范名: [别名列表]})
    """
    merger = UserAliasMerger(sim_thr=alias_sim_thr, max_len_diff=alias_max_len_diff)

    # 第一遍：统计并聚类所有 chat / gift / role 的原始用户名
    prepared: List[Tuple[Dict[str, Any], str, str]] = []
    for ev in events:
        rec = dict(ev)
        kind = str(rec.get("kind", ""))
        orig_user = str(rec.get("alias") or rec.get("user") or "").strip()
        if kind in ALIAS_KINDS and orig_user:
            cleaned_u = clean_name(orig_user)
            if not cleaned_u:
                # 丢弃明显属于徽章/系统截断碎片的无效用户名（如 "级灯牌)"）
                continue
            merger.register(cleaned_u, float(rec.get("conf", 1.0)))
            prepared.append((rec, orig_user, cleaned_u))
        else:
            prepared.append((rec, orig_user, orig_user))

    raw_to_canon, _ = merger.build_mapping()
    canon_to_aliases: Dict[str, List[str]] = {}

    # 第二遍：回写规范名 + 保留真实原始写法 alias，并合并 2 秒内同人相似弹幕（保留最高 conf）
    out: List[Dict[str, Any]] = []
    recent_chat_idx: Dict[str, List[int]] = defaultdict(list)

    for rec, orig_user, cleaned_u in prepared:
        kind = str(rec.get("kind", ""))
        if kind in ALIAS_KINDS and orig_user:
            canon = raw_to_canon.get(cleaned_u, cleaned_u)
            rec["user"] = canon
            if orig_user != canon:
                rec["alias"] = orig_user
                lst = canon_to_aliases.setdefault(canon, [])
                if orig_user not in lst:
                    lst.append(orig_user)
            else:
                rec.pop("alias", None)

        if kind == "chat" and rec.get("user"):
            who = str(rec["user"])
            cur_t = float(rec.get("t_epoch", 0.0))
            cur_text = str(rec.get("text", ""))
            cur_conf = float(rec.get("conf", 0.0))

            merged_into: Optional[int] = None
            for idx in reversed(recent_chat_idx[who]):
                prev = out[idx]
                prev_t = float(prev.get("t_epoch", 0.0))
                if (cur_t - prev_t) > chat_merge_window_s:
                    break
                if chat_similarity(cur_text, str(prev.get("text", ""))) >= chat_merge_sim_thr:
                    merged_into = idx
                    break

            if merged_into is not None:
                prev = out[merged_into]
                prev_conf = float(prev.get("conf", 0.0))
                if cur_conf > prev_conf:
                    # 保留置信度更高的文本、raw、conf 与原写法 alias，时间戳保持最早出现时刻以保单调
                    prev["text"] = cur_text
                    prev["raw"] = rec.get("raw", prev.get("raw", ""))
                    prev["conf"] = cur_conf
                    if "alias" in rec:
                        prev["alias"] = rec["alias"]
                    else:
                        prev.pop("alias", None)
                continue

            recent_chat_idx[who].append(len(out))

        out.append(rec)

    # 重排 seq 保持连续单调
    for seq_i, rec in enumerate(out, 1):
        rec["seq"] = seq_i

    return out, canon_to_aliases
