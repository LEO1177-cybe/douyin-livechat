"""调试 TailDiffer：逐帧打印行数、新增索引与解析事件（只读 cache\\frames）。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from livechat.config import load_config, load_gifts  # noqa: E402
from livechat.dedupe import TailDiffer  # noqa: E402
from livechat.ocr import OCREngine  # noqa: E402
from livechat.parse import parse_row  # noqa: E402
from livechat.preprocess import mask_badges, read_image_bgr  # noqa: E402
from livechat.rebuild import build_lines, build_rows, filter_rows  # noqa: E402

frames_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "cache" / "frames"
limit = int(sys.argv[2]) if len(sys.argv) > 2 else 40

cfg = load_config()
gifts = load_gifts(cfg.gifts_path)
engine = OCREngine(cfg)
with open(frames_dir / "index.jsonl", encoding="utf-8") as f:
    idx = [json.loads(line) for line in f if line.strip()][:limit]

differ = TailDiffer(sim_thr=cfg.sim_thr, mem_ttl=cfg.mem_ttl, tail_frac=cfg.tail_frac)
for rec in idx:
    bgr = read_image_bgr(frames_dir / rec["file"])
    bgr, _ = mask_badges(bgr)
    boxes, ms = engine.ocr_bgr(bgr)
    rows = filter_rows(
        build_rows(build_lines(boxes), cont_x_max=cfg.cont_x_max, cont_gap_max=cfg.cont_gap_max, cont_new_msg_x=cfg.cont_new_msg_x),
        skip_top=cfg.skip_top,
    )
    texts = [r["text"] for r in rows]
    idxs = differ.update(texts, float(rec["t"]))
    print(f'#{rec["i"]:03d} rows={len(rows):2d} ocr={ms:5.1f}ms mem={len(differ.mem):3d} new={idxs}')
    for i in idxs:
        ev = parse_row(rows[i], gift_dict=gifts)
        print(f'      NEW  [{ev["kind"] if ev else "SKIP"}] {texts[i][:70]}')
