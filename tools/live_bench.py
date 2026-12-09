"""OCR 吞吐基准：WGC 连续抓窗口，按固定间隔 OCR 评论区 ROI，测速度与质量。

用法:
  python live_bench.py --hwnd 327770 --roi 1490,55,430,910 --seconds 15 --fps 3
"""
import argparse
import json
import os
import threading
import time

import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR
from windows_capture import WindowsCapture


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hwnd", type=int, required=True)
    ap.add_argument("--roi", required=True, help="x,y,w,h 相对窗口")
    ap.add_argument("--seconds", type=float, default=12)
    ap.add_argument("--fps", type=float, default=3, help="OCR 采样频率上限")
    ap.add_argument("--det-limit", type=int, default=960)
    ap.add_argument("--out", default=r"D:\抖音弹幕采集\cache\bench_ocr.jsonl")
    ap.add_argument("--save-frames", default=None)
    args = ap.parse_args()

    rx, ry, rw, rh = (int(v) for v in args.roi.split(","))
    engine = RapidOCR(det_limit_side_len=args.det_limit, det_limit_type="max",
                      use_cls=False, use_det=True, use_rec=True)

    latest = {"frame": None, "t": 0.0}
    lock = threading.Lock()
    stop_flag = threading.Event()

    cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=args.hwnd)

    @cap.event
    def on_frame_arrived(frame, control):
        if stop_flag.is_set():
            control.stop()
            return
        with lock:
            # BGRA -> RGB，裁 ROI
            latest["frame"] = frame.frame_buffer[ry:ry + rh, rx:rx + rw, :3][:, :, ::-1].copy()
            latest["t"] = time.time()

    @cap.event
    def on_closed():
        stop_flag.set()

    th = threading.Thread(target=cap.start, daemon=True)
    th.start()
    time.sleep(1.0)  # 等首帧

    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    fout = open(args.out, "w", encoding="utf-8")
    t_end = time.time() + args.seconds
    n = 0
    timings = []
    interval = 1.0 / args.fps

    while time.time() < t_end:
        loop_t0 = time.time()
        with lock:
            buf = latest["frame"]
            ft = latest["t"]
        if buf is None:
            time.sleep(0.05)
            continue
        t0 = time.time()
        res, elapse = engine(Image.fromarray(buf))
        dt = time.time() - t0
        timings.append(dt)
        lines = []
        for item in (res or []):
            box, text, score = item[0], item[1], float(item[2])
            ys = [p[1] for p in box]
            xs = [p[0] for p in box]
            lines.append(dict(y=int(min(ys)), x=int(min(xs)),
                              w=int(max(xs) - min(xs)), h=int(max(ys) - min(ys)),
                              text=text, conf=round(score, 3)))
        lines.sort(key=lambda l: (l["y"], l["x"]))
        rec = dict(t=round(ft, 3), n=len(lines), ms=round(dt * 1000), lines=lines)
        fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fout.flush()
        if args.save_frames and n < 3:
            Image.fromarray(buf).save(os.path.join(args.save_frames, f"roi_{n:02d}.png"))
        n += 1
        if n % 5 == 1:
            print(f"[{n}] {dt*1000:.0f}ms  lines={len(lines)}  {lines[1]['text'] if len(lines)>1 else ''}")
        rest = interval - (time.time() - loop_t0)
        if rest > 0:
            time.sleep(rest)

    stop_flag.set()
    fout.close()
    if timings:
        s = sorted(timings)
        print(f"\nOCR calls={len(timings)}  avg={sum(timings)/len(timings)*1000:.0f}ms  "
              f"p50={s[len(s)//2]*1000:.0f}ms  p90={s[int(len(s)*0.9)]*1000:.0f}ms  "
              f"max={s[-1]*1000:.0f}ms  -> 上限 {1/(sum(timings)/len(timings)):.1f} fps")
    print("jsonl ->", args.out)


if __name__ == "__main__":
    main()
