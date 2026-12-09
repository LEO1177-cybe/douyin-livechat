"""验证 RapidOCR 的 CUDA Provider、预热耗时与多张不同帧上的 det / rec 分项耗时与吞吐。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from livechat.config import load_config  # noqa: E402
from livechat.ocr import OCREngine  # noqa: E402
from livechat.preprocess import mask_badges, read_image_bgr  # noqa: E402

cfg = load_config()
eng = OCREngine(cfg)
print(f"init: {eng.init_ms} ms")
print(f"dll_dirs_added: {eng.dll_dirs_added}")
print(f"det_providers: {eng.det_providers}")
print(f"rec_providers: {eng.rec_providers}")
print(f"using_cuda: {eng.using_cuda} (cudnn_search={cfg.cuda_cudnn_search})")

frames_dir = ROOT / "cache" / "frames"
first_path = frames_dir / "f_00000.png"
if first_path.is_file():
    warm_bgr = read_image_bgr(first_path)[cfg.skip_top:, :]
    print(f"warmup: {eng.warmup(warm_bgr)} ms")

# 严格使用多张不同帧测速，避免同图缓存假象，并分开报 det / rec
sample_names = [f"f_{i:05d}.png" for i in range(10, 260, 25)]
dets, recs, tots = [], [], []
for idx, name in enumerate(sample_names):
    p = frames_dir / name
    if not p.is_file():
        continue
    bgr = read_image_bgr(p)[cfg.skip_top:, :]
    bgr, nb = mask_badges(bgr)
    boxes, t = eng.ocr_bgr_detailed(bgr, skip_top=0)
    dets.append(t["det_ms"])
    recs.append(t["rec_ms"])
    tots.append(t["total_ms"])
    print(f"run{idx:02d} ({name}): det={t['det_ms']:5.1f}ms rec={t['rec_ms']:5.1f}ms tot={t['total_ms']:5.1f}ms boxes={len(boxes):2d} masked={nb:2d}")

if tots:
    avg_tot = sum(tots) / len(tots)
    print(
        f"\nSUMMARY ({len(tots)} distinct frames): "
        f"det_avg={sum(dets)/len(dets):.1f}ms  rec_avg={sum(recs)/len(recs):.1f}ms  "
        f"tot_avg={avg_tot:.1f}ms  -> {1000.0/avg_tot:.2f} fps"
    )
