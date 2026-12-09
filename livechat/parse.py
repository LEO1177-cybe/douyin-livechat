"""行解析与事件分类：分类、空格感知用户名清洗、礼物名词表纠错。"""
from __future__ import annotations

import difflib
import re
from typing import Any, Dict, Iterable, List, Optional

from .config import DEFAULT_GIFTS
from .rebuild import norm

CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

# 1) 徽章漏涂时常见前导符号+数字：Q33竖白同异 / ?8晚睡早起 / ）26
_SYM_DIGIT_PREFIX_RE = re.compile(r"^[?？^）)Q]\s*\d{1,3}(?:\.\d+)?(?=\s|[\u4e00-\u9fffA-Za-z@“\"])")
# 2) 等级+大写徽章字母前缀（如 15F陈泽 / 6F陈泽 / 12V某人；不误伤 2OnE张）
_DIGIT_BADGE_LETTER_RE = re.compile(r"^\d{1,2}[A-Z](?=[\u4e00-\u9fff\s）)])")
# 3) 空格分隔的纯数字徽章残留（可连续多个，如 "031 112 休斯炖小狗"、"15 Jay"、"22 10.7 呆呆"）
_SPACED_DIGIT_PREFIX_RE = re.compile(r"^\d{1,3}(?:\.\d+)?\s+")
# 4) 黏在汉字前的 1–2 位等级数字（"5麒麟墨影"、"25无际"；不误伤 "1vwdv" / "2OnE张"）
_GLUED_DIGIT_CJK_RE = re.compile(r"^\d{1,2}\s*(?=[\u4e00-\u9fff])")
# 5) 徽章右边缘残留的单字符/空引号碎片（"）沅"、"?贝才"、"^忘言-"、"“”陈泽又又子"）
_STRAY_EDGE_PUNCT_RE = re.compile(r"^(?:[）)?？^]+|[“”\"']{2,})(?=\s*[\u4e00-\u9fffA-Za-z0-9@“\"])")
# 6) 明显是徽章/提示截断碎片而非真实用户名（如 "级灯牌)" / "灯牌)" / "15级灯牌)"）
_USER_FRAGMENT_RE = re.compile(r"^(?:\d{0,2}级)?(?:粉丝团)?(?:灯牌|粉丝团|会员|星守护|守护)[)）\s]*$")

_PURE_DIGIT_RE = re.compile(r"^[0-9\s.]+$")
_NON_WORD_CJK_RE = re.compile(r"[^\w\u4e00-\u9fff]")
_GIFT_NOISE_RE = re.compile(r"(送出了|送出|[×xX*])")

GIFT_RAW_RE = re.compile(r"^(?P<rest>.*?)送出了(?P<gift>.*?)[×xX*]\s*(?P<n>\d+)")
GIFT_RAW_NOCOUNT_RE = re.compile(r"^(?P<rest>.*?)送出了(?P<gift>.*)$")


def strip_badge_prefix(text: str) -> str:
    """剥离行首可能残留的等级/粉丝团徽章字符（保留空格信息以便区分 "15 Jay" 与 "1vwdv"）。"""
    u = text.strip()
    while True:
        prev = u
        while u and u[0] in CIRCLED:
            u = u[1:].lstrip()
        u = _SYM_DIGIT_PREFIX_RE.sub("", u).lstrip()
        u = _DIGIT_BADGE_LETTER_RE.sub("", u).lstrip()
        u = _SPACED_DIGIT_PREFIX_RE.sub("", u).lstrip()
        u = _GLUED_DIGIT_CJK_RE.sub("", u).lstrip()
        u = _STRAY_EDGE_PUNCT_RE.sub("", u).lstrip()
        if u == prev:
            break
    return u


def clean_name(user: str) -> str:
    """清洗用户名：在去空格前先剥离徽章残留，丢弃纯数字与徽章截断碎片（如 "级灯牌)"）。"""
    u = user.strip().strip(":：").strip()
    u = strip_badge_prefix(u)
    # 剥离名字内部因宽粉丝团灯牌右边界混入的孤立右括号（如 "陈泽 ）又又子不爱冬天"）
    if "）" in u and "（" not in u:
        u = re.sub(r"\s*）\s*", "", u)
    if ")" in u and "(" not in u and "（" not in u:
        u = u.rstrip(") ").strip()
    # 合并内部多余空格并去零宽字符
    u = re.sub(r"\s+", " ", u.replace("\u200b", "").replace("\u00a0", " ")).strip().strip(":：").strip()
    # 徽章漏涂时会黏在名字前（"31③手*****"）。只在后面紧跟汉字或掩码星号时才剥，
    # 避免误伤 "1vwdv" / "2OnE张" 这类真名。
    u = re.sub(r"^[\d\u2460-\u2473@!|｜•·・.,、:：]+(?=[\u4e00-\u9fff*＊])", "", u).strip()
    if not u or _PURE_DIGIT_RE.fullmatch(u) or _USER_FRAGMENT_RE.fullmatch(u):
        return ""
    return u


def canon_gift(name: str, gift_dict: Optional[Iterable[str]] = None) -> str:
    """将 OCR 读到的礼物名对齐到词表。

    处理三类常见实测畸变：
    1) 图标占位吃掉首字：小心心→心心、你最好看→最好看、星光闪耀→星光、粉丝团灯牌→粉丝团灯；
    2) 粉丝团灯牌图标自带「粉丝团/粉丝国」字样导致重复：粉丝国粉丝团灯牌 / 粉丝团灯送出牌 / 粉丝国粉丝团；
    3) 英文礼物大小写差异（如 thuglife → Thuglife）。
    """
    vocab: List[str] = list(gift_dict) if gift_dict is not None else list(DEFAULT_GIFTS)
    raw = str(name or "").strip()
    if not raw:
        return ""

    cleaned = _GIFT_NOISE_RE.sub("", raw)
    cleaned = cleaned.replace("粉丝国", "粉丝团").replace("粉兰国", "粉丝团").replace("粉红国", "粉丝团")
    cleaned = _NON_WORD_CJK_RE.sub("", cleaned)
    if not cleaned:
        return ""

    # 折叠直接重复的前缀词（如 "粉丝团粉丝团" -> "粉丝团"）
    if len(cleaned) >= 4 and len(cleaned) % 2 == 0 and cleaned[: len(cleaned) // 2] == cleaned[len(cleaned) // 2 :]:
        cleaned = cleaned[: len(cleaned) // 2]

    lower_map = {g.lower(): g for g in vocab}

    # 1) 精确匹配（忽略大小写）
    if cleaned.lower() in lower_map:
        return lower_map[cleaned.lower()]

    # 2) 词表中的完整礼物名被包含在 OCR 结果中（如 "粉丝团粉丝团灯牌" 包含 "粉丝团灯牌"），取最长匹配
    contained = [g for g in vocab if len(g) >= 2 and g.lower() in cleaned.lower()]
    if contained:
        return max(contained, key=len)

    # 3) OCR 截断子串被包含在词表礼物中（如 "心心" -> "小心心"、"星光" -> "星光闪耀"、"粉丝团" -> "粉丝团灯牌"）
    if cleaned == "粉丝团" and "粉丝团灯牌" in vocab:
        return "粉丝团灯牌"
    subs = [g for g in vocab if len(cleaned) >= 2 and cleaned.lower() in g.lower()]
    if subs:
        return min(subs, key=len)

    # 4) 模糊相似度兜底（≥ 0.6）
    best, best_score = raw, 0.0
    cl_low = cleaned.lower()
    for g in vocab:
        score = difflib.SequenceMatcher(None, cl_low, g.lower()).ratio()
        if score > best_score:
            best, best_score = g, score
    return best if best_score >= 0.6 else cleaned


def parse_row(
    row: Dict[str, Any],
    gift_dict: Optional[Iterable[str]] = None,
) -> Optional[Dict[str, Any]]:
    """按优先级将一行重建文本解析为结构化事件字典；噪声/无用户名行返回 None。"""
    raw = str(row.get("text", "")).strip()
    t = norm(raw)
    if not t:
        return None

    ev: Dict[str, Any] = {
        "raw": raw,
        "conf": round(float(row.get("conf", 0.0)), 3),
        "x0": int(row.get("x0", 0)),
    }

    # 1. 系统公告
    # 系统公告常被 OCR 读花（"欢迎"->"欠迎"），用多个关键词模糊命中
    if ("欢迎来到直播间" in t or "抖音严禁" in t or "直播间内" in t
            or ("严禁" in t and ("未成年" in t or "理性消费" in t))
            or ("理性消费" in t and "直播间" in t)):
        # 行首若黏了用户名（"徐*****：欠迎来到直播间…"），先剥掉
        if ":" in t and ("直播间" in t.split(":", 1)[1]):
            ev.update(kind="sys", text=t.split(":", 1)[1])
            return ev
        ev.update(kind="sys", text=raw)
        return ev

    # 2. 进场（保留 raw 空格用于 clean_name，防止 "15 Jay来了" 黏连）
    if "加入了直播间" in t or "进入直播间" in t or t.endswith("来了"):
        raw_user = raw.replace("加入了直播间", "").replace("进入直播间", "").strip()
        if raw_user.endswith("来了"):
            raw_user = raw_user[:-2]
        user = clean_name(raw_user)
        if not user:
            return None
        ev.update(kind="enter", user=user)
        return ev

    # 3. 榜单 / 恭喜
    # 身份/开通（灯牌、会员、星守护）：必须排在 rank 的「恭喜」之前，
    # 抖音这类提示常以「恭喜 XX 开通了月度会员」出现
    if ("开通" in t or "续费" in t or "成为" in t) and any(
        k in t for k in ("会员", "守护", "灯牌", "舰长")
    ):
        head = re.split(r"开通|续费|成为", t, maxsplit=1)[0]
        head = head.replace("恭喜", "").replace("!", "").replace("！", "")
        user = clean_name(head)
        role = (
            "会员" if "会员" in t else
            "星守护" if "星守护" in t else
            "粉丝团灯牌" if "灯牌" in t else
            "守护" if "守护" in t else "舰长"
        )
        if user:
            ev.update(kind="role", user=user, role=role, text=raw)
            return ev

    if "在线观" in t or "在线听众" in t or "成为在线观众TOP" in t or t.startswith("恭喜"):
        ev.update(kind="rank", text=raw)
        return ev

    # 4. 关注
    if "关注了主播" in t:
        user = clean_name(raw.replace("关注了主播", ""))
        if not user:
            return None
        ev.update(kind="follow", user=user)
        return ev

    # 5. 礼物（在 raw 上匹配以保留用户名中的空格，同时兼容全角标点）
    raw_for_gift = raw.replace("：", ":").replace("Ｘ", "X").replace("ｘ", "x")
    m = GIFT_RAW_RE.match(raw_for_gift)
    if m:
        user = clean_name(m.group("rest"))
        gift = canon_gift(m.group("gift"), gift_dict)
        if not user or not gift:
            return None
        ev.update(
            kind="gift",
            user=user,
            gift=gift,
            n=max(1, int(m.group("n"))),
            text=raw,
        )
        return ev

    m2 = GIFT_RAW_NOCOUNT_RE.match(raw_for_gift)
    if m2:
        user = clean_name(m2.group("rest"))
        gift = canon_gift(m2.group("gift"), gift_dict)
        # 丢弃底部半截折行导致的空礼物名（如 "xxx：送出了"），下一帧完整出现后再记录
        if not user or not gift:
            return None
        ev.update(
            kind="gift",
            user=user,
            gift=gift,
            n=1,
            text=raw,
        )
        return ev

    # 6. 过滤顶部标签页与纯数字噪声
    if t in ("全部", "高等级用户") or t.startswith("1000贡献用户"):
        return None
    if _PURE_DIGIT_RE.fullmatch(t):
        return None

    # 7. 普通弹幕：在 raw 上按第一个冒号切分（保留用户名空格给 clean_name）
    raw_colon = raw.replace("：", ":")
    if ":" in raw_colon:
        raw_user, _, content = raw_colon.partition(":")
        user = clean_name(raw_user)
        if not user:
            return None
        ev.update(
            kind="chat",
            user=user,
            text=(content.strip() or "（表情/图片）"),
            raw=raw,
        )
        return ev

    # 8. 用户名解析不出来：宁缺毋滥，直接丢弃
    return None
