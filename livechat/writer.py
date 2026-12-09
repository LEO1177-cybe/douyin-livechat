"""实时落盘与导出：events.jsonl + 直播记录.md + 弹幕.csv + 摘要.json。

保留并扩展：
- render_rankings() 与 kind=="role" 分支（发言排行 + 礼物 + 身份挂靠）
- P0 用户名 OCR 变体归并（作用于 chat/gift/role，原写法保留在 jsonl 的 alias 字段）
- P1 同一人 2 秒内相似度 >= 0.9 的弹幕合并成一条，保留最高置信度
- P1 结束时输出 摘要.json（ranking[{user, chat, gifts, roles}] + totals）供 Agent 直接出文案
"""
from __future__ import annotations

import csv
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .alias import ALIAS_KINDS, UserAliasMerger, chat_similarity, consolidate_events
from .parse import clean_name


def _iso_local(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")


def sanitize_filename(name: str) -> str:
    bad = '<>:"/\\|?*'
    out = "".join("_" if ch in bad else ch for ch in (name or "").strip())
    return out.strip(" .") or "抖音直播"


def render_rankings(
    chat_counts: Dict[str, int],
    user_gifts: Dict[str, Dict[str, int]],
    user_roles: Dict[str, List[str]],
) -> List[str]:
    """发言排行 + 只送礼/只开身份名单，供 md 实时写入与重新导出共用。"""
    if not chat_counts and not user_gifts and not user_roles:
        return []
    out = [
        "\n## 发言排行（按弹幕次数）\n\n",
        "| # | 用户 | 弹幕 | 礼物 / 身份 |\n|---|---|---|---|\n",
    ]
    for i, (who, cnt) in enumerate(sorted(chat_counts.items(), key=lambda kv: (-kv[1], kv[0])), 1):
        extras = [f"🎁 {g}×{n}" for g, n in sorted(user_gifts.get(who, {}).items(), key=lambda kv: -kv[1])]
        extras += [f"⭐ {r}" for r in user_roles.get(who, [])]
        out.append(f"| {i} | {who} | {cnt} | {'；'.join(extras) or '—'} |\n")
    silent = sorted(set(list(user_gifts) + list(user_roles)) - set(chat_counts))
    if silent:
        out.append("\n### 只送礼/只开身份（未发言）\n\n| 用户 | 礼物 / 身份 |\n|---|---|\n")
        for who in silent:
            extras = [f"🎁 {g}×{n}" for g, n in user_gifts.get(who, {}).items()]
            extras += [f"⭐ {r}" for r in user_roles.get(who, [])]
            out.append(f"| {who} | {'；'.join(extras) or '—'} |\n")
    return out


def build_summary_data(
    events: Sequence[Dict[str, Any]],
    session_id: str,
    title: str,
    t0: float,
    canon_to_aliases: Optional[Dict[str, List[str]]] = None,
    files: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """构建 摘要.json 数据结构：ranking[{user, chat, gifts, roles}] + totals。"""
    counts: Dict[str, int] = {}
    chat_counts: Dict[str, int] = {}
    user_gifts: Dict[str, Dict[str, int]] = {}
    user_roles: Dict[str, List[str]] = {}
    gifts_by_type: Dict[str, int] = {}
    alias_map: Dict[str, List[str]] = {k: list(v) for k, v in (canon_to_aliases or {}).items()}

    last_epoch = t0
    for ev in events:
        ep = float(ev.get("t_epoch", t0))
        if ep > last_epoch:
            last_epoch = ep
        kind = str(ev.get("kind", ""))
        counts[kind] = counts.get(kind, 0) + 1
        who = str(ev.get("user") or "").strip()
        al = str(ev.get("alias") or "").strip()
        if who and al and al != who:
            lst = alias_map.setdefault(who, [])
            if al not in lst:
                lst.append(al)

        if kind == "chat" and who:
            chat_counts[who] = chat_counts.get(who, 0) + 1
        elif kind == "gift" and who:
            gift = str(ev.get("gift", ""))
            n = int(ev.get("n", 1))
            ug = user_gifts.setdefault(who, {})
            ug[gift] = ug.get(gift, 0) + n
            gifts_by_type[gift] = gifts_by_type.get(gift, 0) + n
        elif kind == "role" and who:
            role = str(ev.get("role", "身份"))
            lst = user_roles.setdefault(who, [])
            if role not in lst:
                lst.append(role)

    all_users = set(chat_counts) | set(user_gifts) | set(user_roles)

    def _rank_key(u: str) -> Tuple[int, int, int, str]:
        return (
            -chat_counts.get(u, 0),
            -sum(user_gifts.get(u, {}).values()),
            -len(user_roles.get(u, [])),
            u,
        )

    ranking: List[Dict[str, Any]] = []
    for idx, who in enumerate(sorted(all_users, key=_rank_key), 1):
        ug = dict(sorted(user_gifts.get(who, {}).items(), key=lambda kv: (-kv[1], kv[0])))
        ranking.append(
            {
                "rank": idx,
                "user": who,
                "aliases": list(alias_map.get(who, [])),
                "chat": chat_counts.get(who, 0),
                "gifts": ug,
                "gift_items": sum(ug.values()),
                "roles": list(user_roles.get(who, [])),
            }
        )

    gift_items_total = sum(gifts_by_type.values())
    totals = {
        "events": len(events),
        "chat": counts.get("chat", 0),
        "gift": counts.get("gift", 0),
        "gift_items": gift_items_total,
        "role": counts.get("role", 0),
        "follow": counts.get("follow", 0),
        "enter": counts.get("enter", 0),
        "rank": counts.get("rank", 0),
        "sys": counts.get("sys", 0),
        "unique_users": len(all_users),
        "gifts_by_type": dict(sorted(gifts_by_type.items(), key=lambda kv: (-kv[1], kv[0]))),
    }

    return {
        "session": session_id,
        "title": title,
        "started_at": _iso_local(t0),
        "ended_at": _iso_local(last_epoch),
        "duration_s": round(max(0.0, last_epoch - t0), 1),
        "totals": totals,
        "ranking": ranking,
        "aliases": alias_map,
        "files": dict(files or {}),
    }


def _render_session_files(
    events: Sequence[Dict[str, Any]],
    target_dir: Path,
    title: str,
    t0: float,
    session_id: str,
    canon_to_aliases: Dict[str, List[str]],
    formats: Sequence[str] = ("jsonl", "md", "csv", "json"),
) -> Tuple[Dict[str, str], Dict[str, Any], Dict[str, int], int]:
    """统一将归并后的事件列表落盘为 events.jsonl / 直播记录.md / 弹幕.csv / 摘要.json。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    fmts = {f.strip().lower() for f in formats}
    stamp = datetime.fromtimestamp(t0).astimezone().strftime("%Y-%m-%d %H:%M")

    gifts: Dict[Tuple[str, str], int] = {}
    counts: Dict[str, int] = {}
    chat_counts: Dict[str, int] = {}
    user_gifts: Dict[str, Dict[str, int]] = {}
    user_roles: Dict[str, List[str]] = {}
    md_lines: List[str] = [f"# {title} · 抖音直播记录\n", f"开始时间：{stamp}\n", "## 弹幕流水\n"]
    csv_rows: List[List[Any]] = []

    for ev in events:
        ts_str = ev.get("ts")
        if ts_str:
            try:
                hhmmss = datetime.fromisoformat(ts_str).strftime("%H:%M:%S")
            except ValueError:
                hhmmss = datetime.fromtimestamp(float(ev.get("t_epoch", t0))).strftime("%H:%M:%S")
        else:
            hhmmss = datetime.fromtimestamp(float(ev.get("t_epoch", t0))).strftime("%H:%M:%S")

        kind = str(ev.get("kind", ""))
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "chat":
            who = ev.get("user") or "?"
            text = ev.get("text") or "（表情/图片）"
            md_lines.append(f"{hhmmss}  **{who}**：{text}")
            csv_rows.append([hhmmss, "弹幕", who, text, "", ""])
            chat_counts[who] = chat_counts.get(who, 0) + 1
        elif kind == "gift":
            who = ev.get("user") or "?"
            gift = ev.get("gift", "")
            n = int(ev.get("n", 1))
            md_lines.append(f"{hhmmss}  🎁 **{who}** 送出 {gift} ×{n}")
            csv_rows.append([hhmmss, "礼物", who, "", gift, n])
            gifts[(who, gift)] = gifts.get((who, gift), 0) + n
            ug = user_gifts.setdefault(who, {})
            ug[gift] = ug.get(gift, 0) + n
        elif kind == "enter":
            csv_rows.append([hhmmss, "进场", ev.get("user", ""), "", "", ""])
        elif kind == "follow":
            who = ev.get("user", "")
            md_lines.append(f"{hhmmss}  ⭐ {who} 关注了主播")
            csv_rows.append([hhmmss, "关注", who, "", "", ""])
        elif kind == "rank":
            csv_rows.append([hhmmss, "榜单", "", ev.get("text", ""), "", ""])
        elif kind == "sys":
            csv_rows.append([hhmmss, "系统", "", ev.get("text", ""), "", ""])
        elif kind == "role":
            who = ev.get("user", "")
            role = ev.get("role", "身份")
            md_lines.append(f"{hhmmss}  ⭐ **{who}** 开通 {role}")
            csv_rows.append([hhmmss, "身份", who, role, "", ""])
            if who and role not in user_roles.setdefault(who, []):
                user_roles[who].append(role)

    written: Dict[str, str] = {"dir": str(target_dir)}

    if "jsonl" in fmts:
        jsonl_path = target_dir / "events.jsonl"
        with open(jsonl_path, "w", encoding="utf-8", newline="\n") as fj:
            for ev in events:
                fj.write(json.dumps(ev, ensure_ascii=False) + "\n")
        written["jsonl"] = str(jsonl_path)

    if "md" in fmts:
        md_path = target_dir / "直播记录.md"
        with open(md_path, "w", encoding="utf-8", newline="\n") as fm:
            fm.write("\n".join(md_lines) + "\n")
            fm.write("".join(render_rankings(chat_counts, user_gifts, user_roles)))
            fm.write("\n## 礼物汇总\n\n| 用户 | 礼物 | 数量 |\n|---|---|---|\n")
            for (who, gift), n in sorted(gifts.items(), key=lambda kv: (-kv[1], kv[0])):
                fm.write(f"| {who} | {gift} | {n} |\n")
            fm.write("\n## 统计\n\n")
            names = {
                "chat": "弹幕",
                "gift": "礼物",
                "enter": "进场",
                "follow": "关注",
                "rank": "榜单",
                "sys": "系统",
                "role": "身份",
            }
            for k, v in sorted(counts.items(), key=lambda kv: -kv[1]):
                fm.write(f"- {names.get(k, k)}：{v}\n")
            fm.write(f"- 礼物总件数：{sum(gifts.values())}\n")
        written["md"] = str(md_path)

    if "csv" in fmts:
        csv_path = target_dir / "弹幕.csv"
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as fc:
            w = csv.writer(fc)
            w.writerow(["时间", "类型", "用户", "内容", "礼物", "数量"])
            w.writerows(csv_rows)
        written["csv"] = str(csv_path)

    summary_path = target_dir / "摘要.json"
    if "json" in fmts:
        written["summary"] = str(summary_path)

    summary_data = build_summary_data(
        events=events,
        session_id=session_id,
        title=title,
        t0=t0,
        canon_to_aliases=canon_to_aliases,
        files=written,
    )

    if "json" in fmts:
        summary_path.write_text(json.dumps(summary_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return written, summary_data, counts, sum(gifts.values())


class SessionWriter:
    """线程安全的会话落盘器：
    - 运行期实时写 jsonl/md/csv 并在线归并同人变体与 2 秒相似弹幕；
    - 结束时执行全局频次归并、重写干净文档并产出 摘要.json。
    """

    def __init__(
        self,
        out_dir: str | Path,
        title: str,
        t0: float,
        session_id: Optional[str] = None,
        flush_interval_s: float = 30.0,
        alias_sim_thr: float = 0.8,
        alias_max_len_diff: int = 2,
        chat_merge_window_s: float = 2.0,
        chat_merge_sim_thr: float = 0.9,
    ) -> None:
        self.dir = Path(out_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.title = title or "抖音直播"
        self.t0 = float(t0)
        self.session_id = session_id or self.dir.name
        self.flush_interval_s = float(flush_interval_s)
        self.alias_sim_thr = float(alias_sim_thr)
        self.alias_max_len_diff = int(alias_max_len_diff)
        self.chat_merge_window_s = float(chat_merge_window_s)
        self.chat_merge_sim_thr = float(chat_merge_sim_thr)

        self.jsonl_path = self.dir / "events.jsonl"
        self.md_path = self.dir / "直播记录.md"
        self.csv_path = self.dir / "弹幕.csv"
        self.summary_path = self.dir / "摘要.json"

        self._lock = threading.Lock()
        self._closed = False
        self._seq = 0
        self._last_ts = self.t0
        self._last_flush = time.time()

        self._fj = open(self.jsonl_path, "w", encoding="utf-8", newline="\n")
        self._fc = open(self.csv_path, "w", encoding="utf-8-sig", newline="")
        self._csv_writer = csv.writer(self._fc)
        self._csv_writer.writerow(["时间", "类型", "用户", "内容", "礼物", "数量"])

        stamp = datetime.fromtimestamp(self.t0).astimezone().strftime("%Y-%m-%d %H:%M")
        self._fm = open(self.md_path, "w", encoding="utf-8", newline="\n")
        self._fm.write(f"# {self.title} · 抖音直播记录\n\n开始时间：{stamp}\n\n## 弹幕流水\n\n")
        self._flush_all_locked()

        self.gifts: Dict[Tuple[str, str], int] = {}
        self.counts: Dict[str, int] = {}
        self.chat_counts: Dict[str, int] = {}
        self.user_gifts: Dict[str, Dict[str, int]] = {}
        self.user_roles: Dict[str, List[str]] = {}
        self.role_events: List[Tuple[str, str, str]] = []

        self._merger = UserAliasMerger(sim_thr=self.alias_sim_thr, max_len_diff=self.alias_max_len_diff)
        self._records: List[Dict[str, Any]] = []
        self._recent_chats: Dict[str, List[int]] = {}
        self._final_summary: Optional[Dict[str, Any]] = None

    def _flush_all_locked(self) -> None:
        self._fj.flush()
        self._fm.flush()
        self._fc.flush()
        self._last_flush = time.time()

    def maybe_flush(self) -> None:
        with self._lock:
            if not self._closed and (time.time() - self._last_flush) >= self.flush_interval_s:
                self._flush_all_locked()

    def emit(self, ev: Dict[str, Any], ts: float) -> Optional[Dict[str, Any]]:
        """写入一条事件并返回持久化字典；若与同人 2 秒内相似弹幕合并则返回 None。"""
        with self._lock:
            if self._closed:
                raise RuntimeError("SessionWriter 已关闭")

            eff_ts = max(float(ts), self._last_ts)
            self._last_ts = eff_ts

            dt = datetime.fromtimestamp(eff_ts).astimezone()
            record: Dict[str, Any] = dict(ev)
            kind = str(record.get("kind", ""))

            # 在线归并 chat / gift / role 用户名，原写法保留在 alias 字段
            orig_user = str(record.get("alias") or record.get("user") or "").strip()
            if kind in ALIAS_KINDS and orig_user:
                cleaned_u = clean_name(orig_user) or orig_user
                canon = self._merger.register(cleaned_u, float(record.get("conf", 1.0)))
                record["user"] = canon
                if orig_user != canon:
                    record["alias"] = orig_user

            # P1 #5：同一归并用户 2 秒内相似度 >= 0.9 的弹幕合并成一条，保留置信度最高的
            if kind == "chat" and record.get("user"):
                who = str(record["user"])
                cur_text = str(record.get("text") or "（表情/图片）")
                cur_conf = float(record.get("conf", 0.0))
                hist = self._recent_chats.get(who, [])
                for idx in reversed(hist):
                    prev = self._records[idx]
                    if (eff_ts - float(prev.get("t_epoch", 0.0))) > self.chat_merge_window_s:
                        break
                    if chat_similarity(cur_text, str(prev.get("text", ""))) >= self.chat_merge_sim_thr:
                        if cur_conf > float(prev.get("conf", 0.0)):
                            prev["text"] = cur_text
                            prev["raw"] = record.get("raw", prev.get("raw", ""))
                            prev["conf"] = cur_conf
                            if "alias" in record:
                                prev["alias"] = record["alias"]
                        return None

            self._seq += 1
            record["seq"] = self._seq
            record["ts"] = dt.isoformat(timespec="milliseconds")
            record["t_epoch"] = round(eff_ts, 3)
            record["offset_s"] = round(eff_ts - self.t0, 2)
            record["session"] = self.session_id

            rec_idx = len(self._records)
            self._records.append(record)
            if kind == "chat" and record.get("user"):
                who_key = str(record["user"])
                hist = self._recent_chats.setdefault(who_key, [])
                hist.append(rec_idx)
                # 长跑内存控制：只保留最近时间窗口内的索引
                if len(hist) > 16:
                    cutoff = eff_ts - max(5.0, self.chat_merge_window_s * 2.0)
                    self._recent_chats[who_key] = [
                        i for i in hist if float(self._records[i].get("t_epoch", 0.0)) >= cutoff
                    ]

            self._fj.write(json.dumps(record, ensure_ascii=False) + "\n")

            hhmmss = dt.strftime("%H:%M:%S")
            self.counts[kind] = self.counts.get(kind, 0) + 1

            if kind == "chat":
                who = record.get("user") or "?"
                text = record.get("text") or "（表情/图片）"
                self.chat_counts[who] = self.chat_counts.get(who, 0) + 1
                self._fm.write(f"{hhmmss}  **{who}**：{text}\n")
                self._csv_writer.writerow([hhmmss, "弹幕", who, text, "", ""])
            elif kind == "gift":
                who = record.get("user") or "?"
                gift = record.get("gift", "")
                n = int(record.get("n", 1))
                self._fm.write(f"{hhmmss}  🎁 **{who}** 送出 {gift} ×{n}\n")
                self._csv_writer.writerow([hhmmss, "礼物", who, "", gift, n])
                key = (who, gift)
                self.gifts[key] = self.gifts.get(key, 0) + n
                ug = self.user_gifts.setdefault(who, {})
                ug[gift] = ug.get(gift, 0) + n
            elif kind == "enter":
                self._csv_writer.writerow([hhmmss, "进场", record.get("user", ""), "", "", ""])
            elif kind == "follow":
                who = record.get("user", "")
                self._fm.write(f"{hhmmss}  ⭐ {who} 关注了主播\n")
                self._csv_writer.writerow([hhmmss, "关注", who, "", "", ""])
            elif kind == "rank":
                self._csv_writer.writerow([hhmmss, "榜单", "", record.get("text", ""), "", ""])
            elif kind == "sys":
                self._csv_writer.writerow([hhmmss, "系统", "", record.get("text", ""), "", ""])
            elif kind == "role":
                who = record.get("user", "")
                role = record.get("role", "身份")
                self._fm.write(f"{hhmmss}  ⭐ **{who}** 开通 {role}\n")
                self._csv_writer.writerow([hhmmss, "身份", who, role, "", ""])
                if who:
                    lst = self.user_roles.setdefault(who, [])
                    if role not in lst:
                        lst.append(role)
                self.role_events.append((hhmmss, who, role))

            self._flush_all_locked()
            return record

    def _write_rankings(self, fm) -> None:
        """按发言次数排行，礼物与身份（灯牌/会员/星守护）挂在对应用户名下。"""
        fm.write("".join(render_rankings(self.chat_counts, self.user_gifts, self.user_roles)))

    def files(self) -> Dict[str, str]:
        return {
            "dir": str(self.dir),
            "jsonl": str(self.jsonl_path),
            "md": str(self.md_path),
            "csv": str(self.csv_path),
            "summary": str(self.summary_path),
        }

    def close(self) -> Dict[str, Any]:
        with self._lock:
            if self._closed:
                return self._summary_locked()
            self._closed = True
            self._flush_all_locked()
            self._fm.close()
            self._fj.close()
            self._fc.close()

            # 收尾执行全局归并（按全会话出现频次选定规范名 + 合并跨别名 2 秒相似弹幕）并输出 摘要.json
            consolidated, canon_to_aliases = consolidate_events(
                self._records,
                alias_sim_thr=self.alias_sim_thr,
                alias_max_len_diff=self.alias_max_len_diff,
                chat_merge_window_s=self.chat_merge_window_s,
                chat_merge_sim_thr=self.chat_merge_sim_thr,
            )
            self._records = consolidated
            _written, summary_data, counts, gift_total = _render_session_files(
                events=consolidated,
                target_dir=self.dir,
                title=self.title,
                t0=self.t0,
                session_id=self.session_id,
                canon_to_aliases=canon_to_aliases,
                formats=("jsonl", "md", "csv", "json"),
            )
            self.counts = counts
            self._final_summary = {
                "session": self.session_id,
                "events": len(consolidated),
                "counts": dict(counts),
                "gift_total": gift_total,
                "files": self.files(),
                "summary": summary_data,
            }
            return dict(self._final_summary)

    def _summary_locked(self) -> Dict[str, Any]:
        if self._final_summary is not None:
            return dict(self._final_summary)
        return {
            "session": self.session_id,
            "events": len(self._records),
            "counts": dict(self.counts),
            "gift_total": sum(self.gifts.values()),
            "files": self.files(),
        }


def export_session(
    jsonl_path: str | Path,
    out_dir: Optional[str | Path] = None,
    formats: Sequence[str] = ("md", "csv", "json"),
    title: Optional[str] = None,
) -> Dict[str, str]:
    """从已有 events.jsonl 执行全局归并并重新生成 直播记录.md / 弹幕.csv / 摘要.json。"""
    src = Path(jsonl_path)
    if src.is_dir():
        src = src / "events.jsonl"
    if not src.is_file():
        raise FileNotFoundError(f"找不到事件文件: {src}")

    target_dir = Path(out_dir) if out_dir else src.parent
    raw_events: List[Dict[str, Any]] = []
    with open(src, encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if s:
                raw_events.append(json.loads(s))

    consolidated, canon_to_aliases = consolidate_events(raw_events)
    t0 = float(consolidated[0].get("t_epoch", time.time())) if consolidated else time.time()
    doc_title = title or src.parent.name
    session_id = str(consolidated[0].get("session") or src.parent.name) if consolidated else src.parent.name

    written, _summary, _counts, _gift_total = _render_session_files(
        events=consolidated,
        target_dir=target_dir,
        title=doc_title,
        t0=t0,
        session_id=session_id,
        canon_to_aliases=canon_to_aliases,
        formats=formats,
    )
    return written
