# 探测：抖音 PC 客户端窗口能否捕获、当前画面是什么
import ctypes, ctypes.wintypes as wt, sys, os
from PIL import Image

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
user32.SetProcessDPIAware()

PID = int(sys.argv[1]) if len(sys.argv) > 1 else 19352
hits = []

@ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
def cb(hwnd, lp):
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == PID and user32.IsWindowVisible(hwnd):
        r = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        n = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls, 256)
        hits.append((hwnd, r.left, r.top, r.right - r.left, r.bottom - r.top, buf.value, cls.value))
    return True

user32.EnumWindows(cb, 0)
for h in hits:
    print("HWND", h)
if not hits:
    sys.exit("no visible window for pid")

hwnd, x, y, w, hh, title, cls = max(hits, key=lambda t: t[3] * t[4])
print("picked", hwnd, title, cls, w, "x", hh)

# 方法1: PrintWindow + PW_RENDERFULLCONTENT
hdc_screen = user32.GetDC(0)
mfc = gdi32.CreateCompatibleDC(hdc_screen)
bmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, hh)
gdi32.SelectObject(mfc, bmp)
ok = user32.PrintWindow(hwnd, mfc, 2)

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]

bi = BITMAPINFOHEADER()
bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
bi.biWidth = w
bi.biHeight = -hh
bi.biPlanes = 1
bi.biBitCount = 32
bi.biCompression = 0
buf = ctypes.create_string_buffer(w * hh * 4)
lines = gdi32.GetDIBits(mfc, bmp, 0, hh, buf, ctypes.byref(bi), 0)
img = Image.frombuffer("RGBA", (w, hh), buf, "raw", "BGRA", 0, 1)
out1 = r"D:\抖音弹幕采集\samples\live_probe_printwindow.png"
img.convert("RGB").save(out1)
print("PrintWindow ok=", ok, "lines=", lines, "->", out1, "size", os.path.getsize(out1))

# 方法2: 直接屏幕区域抓（需要窗口可见）
img2 = None
try:
    from PIL import ImageGrab
    img2 = ImageGrab.grab(bbox=(x, y, x + w, y + hh), all_screens=True)
    out2 = r"D:\抖音弹幕采集\samples\live_probe_screen.png"
    img2.save(out2)
    print("ImageGrab ->", out2, "size", os.path.getsize(out2))
except Exception as e:
    print("ImageGrab failed:", e)
