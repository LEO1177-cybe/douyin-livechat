"""P0-1 / P1-1 漏抓率实测工具（只读帧目录，绝不修改 cache\\frames）。

原理：
  1) 逐帧对录制的 ROI 帧执行行重建与解析（剔除第 0 帧开场已有的历史消息），
     把后续所有帧上出现过的唯一事件取并集作为「屏幕真实出现基准（union）」；
  2) 与实际入库的 events.jsonl（若未传则自动跑离线 process_offline 生成）逐条模糊比对；
  3) 输出总漏抓率与分类型（弹幕+礼物+身份 vs 进场）漏抓率，并列出每一条漏抓明细（目标 < 10%）。

用法示例：
  # 1) 在已有 60s 回归夹具上测漏抓率
  .\\.venv\\Scripts\\python.exe tools\\eval_recall.py --frames cache\\frames

  # 2) 先录 2 分钟真实直播间帧，再对比实采 events.jsonl 算漏抓率
  .\\livechat.cmd watch --auto --record D:\\抖音弹幕采集\\cache\\verify_frames --minutes 2 --room 密集房验证
  .\\.venv\\Scripts\\python.exe tools\\eval_recall.py --frames cache\\verify_frames --events 产出\\<本次目录>\\events.jsonl
"""
from __future__ import annotations

import argparse
import difflib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livechat.config import LiveChatConfig, load_config, load_gifts  # noqa: E402
from livechat.dedupe import dedupe_key_text  # noqa: E402
from livechat.ocr import OCREngine  # noqa: E402
from livechat.parse import parse_row  # noqa: E402
from livechat.preprocess import read_image_bgr  # noqa: E402
from livechat.service import _frame_changed, extract_frame_rows, process_offline  # noqa: E402


def _ev_signature(ev: Dict[str, Any]) -> str:
    kind = str(ev.get("kind", ""))
    user = dedupe_key_text(str(ev.get("alias") or ev.get("user") or ""))
    if kind == "gift":
        return f"gift|{user}|{ev.get('gift', '')}"
    if kind == "chat":
        return f"chat|{user}|{dedupe_key_text(str(ev.get('text', '')))}"
    if kind == "role":
        return f"role|{user}|{ev.get('role', '')}"
    if kind == "follow":
        return f"follow|{user}"
    if kind == "enter":
        return f"enter|{user}"
    return f"{kind}|{dedupe_key_text(str(ev.get('raw') or ev.get('text') or ''))}"


def _sig_sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    ka, _, ra = a.partition("|")
    kb, _, rb = b.partition("|")
    if ka != kb:
        return 0.0
    if not ra or not rb:
        return 0.0
    return difflib.SequenceMatcher(None, ra, rb).ratio()


def evaluate_recall(
    frames_dir: Path,
    events_jsonl: Optional[Path] = None,
    skip_top: Optional[int] = None,
    sim_thr: float = 0.85,
    config: Optional[LiveChatConfig] = None,
) -> Dict[str, Any]:
    cfg = config or load_config()
    gifts = load_gifts(cfg.gifts_path)
    idx_path = frames_dir / "index.jsonl"
    if not idx_path.is_file():
        raise FileNotFoundError(f"找不到帧索引: {idx_path}")

    with open(idx_path, encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]
    if not records:
        raise ValueError(f"帧索引为空: {idx_path}")

    eff_skip_top = cfg.skip_top if skip_top is None else int(skip_top)
    # 若录制的是已经裁掉榜单的实采 ROI（如 verify_frames 且未传 --skip-top），自动检测高度/首帧
    eng = OCREngine(cfg)
    first_bgr = read_image_bgr(frames_dir / records[0]["file"])
    warm_crop = first_bgr[eff_skip_top:, :] if eff_skip_top > 0 and first_bgr.shape[0] > eff_skip_top + 40 else first_bgr
    eng.warmup(warm_crop)

    # 1) 逐帧扫描，构建全屏「新增行并集基准」：
    #    - 第 0 帧开场已在屏幕上的旧消息记为初始在屏集合，只要一直停留在屏幕上就绝不重复计入新增；
    #    - 任意消息只要持续停留在屏幕上就刷新其在屏时间戳，只有真正新出现的行才计入 union 基准。
    on_screen_last_t: Dict[str, float] = {}
    union_items: List[Dict[str, Any]] = []
    prev_active = None

    for rec in records:
        bgr = read_image_bgr(frames_dir / rec["file"])
        changed, prev_active = _frame_changed(prev_active, bgr, eff_skip_top, cfg.frame_diff_thr)
        if not changed and rec["i"] > 0:
            continue
        rows, _, _, _ = extract_frame_rows(bgr, eng, cfg, skip_top=eff_skip_top)
        ts = float(rec["t"])
        for r in rows:
            ev = parse_row(r, gift_dict=gifts)
            if not ev or ev["kind"] in ("sys", "rank"):
                continue
            sig = _ev_signature(ev)
            if rec["i"] == 0:
                on_screen_last_t[sig] = ts
                continue

            # 若与当前仍在屏（或 20s 内刚出现过）的任意签名高度相似，刷新在屏时间并跳过
            matched_existing = None
            for prev_sig, prev_t in list(on_screen_last_t.items()):
                if (ts - prev_t) > 20.0:
                    del on_screen_last_t[prev_sig]
                    continue
                if _sig_sim(sig, prev_sig) >= 0.85:
                    matched_existing = prev_sig
                    break

            if matched_existing is not None:
                on_screen_last_t[matched_existing] = ts
                continue

            on_screen_last_t[sig] = ts
            union_items.append(
                {
                    "sig": sig,
                    "kind": ev["kind"],
                    "user": ev.get("user", ""),
                    "text": ev.get("text", ""),
                    "gift": ev.get("gift", ""),
                    "raw": ev.get("raw", ""),
                    "frame_i": rec["i"],
                    "t": ts,
                }
            )

    # 2) 加载实际入库的 events.jsonl（若未提供则离线回放生成）
    tmp_dir: Optional[Path] = None
    try:
        if events_jsonl is None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="livechat_recall_"))
            off_res = process_offline(
                frames_dir=frames_dir,
                out_root=tmp_dir,
                title="漏抓率基线",
                config=cfg,
                engine=eng,
                skip_top=eff_skip_top,
            )
            events_jsonl = Path(off_res["files"]["jsonl"])

        captured_events = [
            json.loads(line)
            for line in Path(events_jsonl).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # 3) 对齐 union_items 与 captured_events，计算漏抓率
    cap_pool = [(ev, _ev_signature(ev), float(ev.get("t_epoch", 0.0))) for ev in captured_events]
    used_cap = set()
    matched_count = 0
    missed: List[Dict[str, Any]] = []

    core_kinds = {"chat", "gift", "role", "follow"}
    core_union = 0
    core_missed = 0
    enter_union = 0
    enter_missed = 0

    for item in union_items:
        is_core = item["kind"] in core_kinds
        if is_core:
            core_union += 1
        elif item["kind"] == "enter":
            enter_union += 1

        best_idx = None
        best_sim = 0.0
        for ci, (_cev, csig, ct) in enumerate(cap_pool):
            if ci in used_cap:
                continue
            if abs(ct - item["t"]) > 25.0:
                continue
            sc = _sig_sim(item["sig"], csig)
            if sc >= sim_thr and sc > best_sim:
                best_sim = sc
                best_idx = ci

        if best_idx is not None:
            used_cap.add(best_idx)
            matched_count += 1
        else:
            missed.append(item)
            if is_core:
                core_missed += 1
            elif item["kind"] == "enter":
                enter_missed += 1

    total_union = len(union_items)
    miss_rate = round((len(missed) / total_union) * 100.0, 2) if total_union else 0.0
    core_miss_rate = round((core_missed / core_union) * 100.0, 2) if core_union else 0.0
    enter_miss_rate = round((enter_missed / enter_union) * 100.0, 2) if enter_union else 0.0

    return {
        "ok": miss_rate < 10.0,
        "frames": len(records),
        "union_total": total_union,
        "captured_total": len(captured_events),
        "matched": matched_count,
        "missed_count": len(missed),
        "miss_rate_pct": miss_rate,
        "recall_pct": round(100.0 - miss_rate, 2),
        "core": {
            "union": core_union,
            "missed": core_missed,
            "miss_rate_pct": core_miss_rate,
        },
        "enter": {
            "union": enter_union,
            "missed": enter_missed,
            "miss_rate_pct": enter_miss_rate,
        },
        "missed_items": [
            {"frame_i": m["frame_i"], "kind": m["kind"], "user": m["user"], "raw": m["raw"]}
            for m in missed
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="P0-1 漏抓率实测：将每帧所有行并集对比 events.jsonl")
    ap.add_argument("--frames", required=True, help="录制的帧目录（含 index.jsonl，只读不改）")
    ap.add_argument("--events", help="可选：实采产出的 events.jsonl（不传则自动跑离线回放）")
    ap.add_argument("--skip-top", type=int, default=None, help="顶部跳过像素（cache/frames 为 180，已裁榜单的 verify_frames 为 0）")
    ap.add_argument("--sim-thr", type=float, default=0.85, help="并集匹配相似度阈值，默认 0.85")
    args = ap.parse_args()

    res = evaluate_recall(
        frames_dir=Path(args.frames),
        events_jsonl=Path(args.events) if args.events else None,
        skip_top=args.skip_top,
        sim_thr=args.sim_thr,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
