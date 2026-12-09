"""WGC 抓窗口测试：被遮挡的抖音窗口能否抓到、帧率多少。"""
import sys
import time

import numpy as np
from PIL import Image
from windows_capture import WindowsCapture

HWND = int(sys.argv[1]) if len(sys.argv) > 1 else 327770
OUT = sys.argv[2] if len(sys.argv) > 2 else r"D:\抖音弹幕采集\samples\wgc_frame.png"
MAX_FRAMES = int(sys.argv[3]) if len(sys.argv) > 3 else 10

cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=HWND)
state = {"n": 0, "t0": None, "saved": False}


@cap.event
def on_frame_arrived(frame, control):
    if state["t0"] is None:
        state["t0"] = time.time()
    state["n"] += 1
    if not state["saved"]:
        img = Image.fromarray(frame.frame_buffer[:, :, :3][:, :, ::-1])  # BGRA->RGB
        img.save(OUT)
        print("frame", frame.width, "x", frame.height, "->", OUT)
        state["saved"] = True
    if state["n"] >= MAX_FRAMES:
        dt = time.time() - state["t0"]
        print(f"{state['n']} frames in {dt:.2f}s = {state['n'] / dt:.1f} fps")
        control.stop()


@cap.event
def on_closed():
    print("capture closed")


print("start capture on hwnd", HWND)
cap.start()
