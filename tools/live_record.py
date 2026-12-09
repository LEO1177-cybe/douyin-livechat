"""录制窗口 ROI 的连续帧，做离线数据集。WGC 抓窗口，按固定间隔裁图落盘。

用法:
  python live_record.py --hwnd 327770 --roi 1490,55,430,910 --seconds 60 --fps 5
"""
import argparse
import json
import os
import threading
import time

import numpy as np
from PIL import Image
from windows_capture import WindowsCapture


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hwnd", type=int, required=True)
    ap.add_argument("--roi", required=True)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--fps", type=float, default=5)
    ap.add_argument("--out", default=r"D:\抖音弹幕采集\cache\frames")
    args = ap.parse_args()

    rx, ry, rw, rh = (int(v) for v in args.roi.split(","))
    os.makedirs(args.out, exist_ok=True)
    idx_path = os.path.join(args.out, "index.jsonl")
    idx = open(idx_path, "w", encoding="utf-8")

    interval = 1.0 / args.fps
    stop = threading.Event()
    next_due = [time.time()]
    n = [0]
    t_start = time.time()

    cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=args.hwnd)

    @cap.event
    def on_frame_arrived(frame, control):
        now = time.time()
        if stop.is_set() or now >= t_start + args.seconds:
            stop.set()
            control.stop()
            return
        if now < next_due[0]:
            return  # 跳过，不复制像素
        next_due[0] = now + interval
        buf = frame.frame_buffer[ry:ry + rh, rx:rx + rw, :3][:, :, ::-1].copy()
        name = f"f_{n[0]:05d}.png"
        Image.fromarray(buf).save(os.path.join(args.out, name), compress_level=1)
        idx.write(json.dumps({"i": n[0], "t": now, "file": name}) + "\n")
        idx.flush()
        n[0] += 1

    @cap.event
    def on_closed():
        stop.set()

    th = threading.Thread(target=cap.start, daemon=True)
    th.start()
    while not stop.is_set():
        time.sleep(0.1)

    idx.close()
    dur = time.time() - t_start
    print(f"recorded {n[0]} frames in {dur:.1f}s = {n[0]/dur:.1f} fps -> {args.out}")


if __name__ == "__main__":
    main()
