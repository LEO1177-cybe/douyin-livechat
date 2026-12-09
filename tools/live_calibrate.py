"""标定工具：截取指定窗口/屏幕区域，跑 OCR，输出带坐标的文本行，并落盘供人工核对。

用法:
  python live_calibrate.py --pid 1234              # 按进程取最大可见窗口
  python live_calibrate.py --title 抖音             # 按标题子串取窗口
  python live_calibrate.py --rect 100,200,700,900  # 直接给屏幕区域
可选:
  --save D:/path/frame.png   保存整帧
  --roi x,y,w,h              只在该区域内 OCR（坐标相对截取区域）
  --repeat N --interval 0.2  连续跑 N 帧，测 OCR 吞吐
"""
import argparse
import json
import os
import sys
import time

import ctypes
import ctypes.wintypes as wt

from PIL import Image, ImageGrab

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
user32.SetProcessDPIAware()


class _BIH(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


def grab_window(hwnd):
    """用 PrintWindow 取窗口自身画面：被遮挡也能截（最小化不行）。"""
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    w, h = r.right - r.left, r.bottom - r.top
    hdc = user32.GetDC(0)
    mfc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(mfc, bmp)
    ok = user32.PrintWindow(hwnd, mfc, 2)  # PW_RENDERFULLCONTENT
    bi = _BIH()
    bi.biSize = ctypes.sizeof(_BIH)
    bi.biWidth, bi.biHeight = w, -h
    bi.biPlanes, bi.biBitCount = 1, 32
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mfc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mfc)
    user32.ReleaseDC(0, hdc)
    img = Image.frombuffer("RGBA", (w, h), buf, "raw", "BGRA", 0, 1).convert("RGB")
    return img if ok else None



def enum_windows():
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        r = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        w, h = r.right - r.left, r.bottom - r.top
        if w > 200 and h > 200 and r.left > -10000:
            out.append(dict(hwnd=hwnd, pid=pid.value, title=buf.value, cls=cls.value,
                            x=r.left, y=r.top, w=w, h=h))
        return True

    user32.EnumWindows(cb, 0)
    return out


def pick_window(pid=None, title_sub=None):
    wins = enum_windows()
    if pid:
        wins = [w for w in wins if w["pid"] == pid]
    if title_sub:
        wins = [w for w in wins if title_sub in w["title"]]
    if not wins:
        return None
    return max(wins, key=lambda w: w["w"] * w["h"])


def grab(rect):
    x, y, w, h = rect
    return ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True).convert("RGB")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int)
    ap.add_argument("--title")
    ap.add_argument("--rect")
    ap.add_argument("--save")
    ap.add_argument("--roi")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--interval", type=float, default=0.25)
    ap.add_argument("--json")
    ap.add_argument("--method", choices=["auto", "printwindow", "screen"], default="auto")
    args = ap.parse_args()

    hwnd = None
    if args.rect:
        rect = tuple(int(v) for v in args.rect.split(","))
        label = "rect"
    else:
        win = pick_window(args.pid, args.title)
        if not win:
            sys.exit("找不到窗口")
        hwnd = win["hwnd"]
        rect = (win["x"], win["y"], win["w"], win["h"])
        label = f'{win["title"] or win["cls"]} pid={win["pid"]}'
    print("target:", label, "rect(屏幕坐标)=", rect, "hwnd=", hwnd)

    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR()

    def snap():
        if hwnd and args.method in ("auto", "printwindow"):
            im = grab_window(hwnd)
            if im is not None:
                return im
            if args.method == "printwindow":
                sys.exit("PrintWindow 失败")
        return grab(rect)

    timings = []
    for i in range(args.repeat):
        t0 = time.time()
        img = snap()
        t_cap = time.time() - t0

        work = img
        ox, oy = 0, 0
        if args.roi:
            rx, ry, rw, rh = (int(v) for v in args.roi.split(","))
            work = img.crop((rx, ry, rx + rw, ry + rh))
            ox, oy = rx, ry

        t1 = time.time()
        res, _ = engine(work)  # res: [[box, text, score], ...]
        t_ocr = time.time() - t1
        timings.append((t_cap, t_ocr))

        if i == 0:
            if args.save:
                os.makedirs(os.path.dirname(args.save), exist_ok=True)
                img.save(args.save)
                print("frame saved ->", args.save, img.size)
            lines = []
            for item in (res or []):
                box, text, score = item[0], item[1], float(item[2])
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                lines.append(dict(x=int(min(xs) + ox), y=int(min(ys) + oy),
                                  w=int(max(xs) - min(xs)), h=int(max(ys) - min(ys)),
                                  text=text, conf=round(score, 3)))
            lines.sort(key=lambda l: (l["y"], l["x"]))
            print(f"OCR lines: {len(lines)}  (capture {t_cap*1000:.0f}ms, ocr {t_ocr*1000:.0f}ms)")
            for l in lines:
                print(f'  y={l["y"]:4d} x={l["x"]:4d} {l["w"]:3d}x{l["h"]:2d} conf={l["conf"]:.2f}  {l["text"]}')
            if args.json:
                os.makedirs(os.path.dirname(args.json), exist_ok=True)
                with open(args.json, "w", encoding="utf-8") as f:
                    json.dump(lines, f, ensure_ascii=False, indent=1)
                print("json ->", args.json)
        if i + 1 < args.repeat:
            time.sleep(args.interval)

    if args.repeat > 1:
        caps = [t[0] for t in timings]
        ocrs = [t[1] for t in timings]
        print(f"repeat={args.repeat}: capture avg {sum(caps)/len(caps)*1000:.0f}ms, "
              f"ocr avg {sum(ocrs)/len(ocrs)*1000:.0f}ms, total avg {(sum(caps)+sum(ocrs))/len(caps)*1000:.0f}ms")


if __name__ == "__main__":
    main()
