"""调试：对单帧跑预处理 + OCR + 行/消息重建，打印中间结果（绝不改写 cache\\frames）。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from livechat.config import load_config, load_gifts  # noqa: E402
from livechat.ocr import OCREngine  # noqa: E402
from livechat.parse import parse_row  # noqa: E402
from livechat.preprocess import mask_badges, read_image_bgr, save_image_bgr  # noqa: E402
from livechat.rebuild import build_lines, build_rows  # noqa: E402

img_path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "cache" / "frames" / "f_00150.png"
do_mask = "--no-mask" not in sys.argv
save_debug = "--save-masked" in sys.argv

cfg = load_config()
gifts = load_gifts(cfg.gifts_path)
engine = OCREngine(cfg)
print(f"OCR providers det={engine.det_providers} rec={engine.rec_providers} cuda={engine.using_cuda}")

bgr = read_image_bgr(img_path)
if do_mask:
    bgr, n = mask_badges(
        bgr,
        v_thr=cfg.badge_v_thr,
        bg_dist=cfg.badge_bg_dist,
        min_h=cfg.badge_min_h,
        fill_thr=cfg.badge_fill_thr,
        solid_col_thr=cfg.badge_solid_col_thr,
    )
    print("masked badges:", n)
    if save_debug:
        # 始终输出到 cache/samples，绝不写入 cache/frames
        out_path = ROOT / "cache" / "samples" / f"debug_{img_path.stem}_masked.png"
        save_image_bgr(out_path, bgr)
        print("saved masked preview ->", out_path)

boxes, timings = engine.ocr_bgr_detailed(bgr, skip_top=0)
print(f"\n=== boxes {len(boxes)} (det={timings['det_ms']}ms rec={timings['rec_ms']}ms tot={timings['total_ms']}ms) ===")
for b in boxes:
    print(f'  y={b["y0"]:3d}-{b["y1"]:3d} x={b["x0"]:3d}-{b["x1"]:3d} c={b["conf"]:.2f} {b["text"]}')

lines = build_lines(boxes)
print(f"\n=== lines {len(lines)} ===")
for l in lines:
    print(f'  yc={l["yc"]:5.1f} x0={l["x0"]:3d} parts={len(l["parts"])} :: {l["text"]}')

rows = build_rows(lines, cont_x_max=cfg.cont_x_max, cont_gap_max=cfg.cont_gap_max)
print(f"\n=== rows {len(rows)} ===")
for r in rows:
    ev = parse_row(r, gift_dict=gifts)
    tag = f'{ev["kind"]}/{ev.get("user", "")}/{ev.get("gift", "")}/{ev.get("n", "")}' if ev else "SKIP"
    print(f'  y={r["y0"]:3d}-{r["y1"]:3d} x0={r["x0"]:3d} [{tag}] {r["text"]}')
