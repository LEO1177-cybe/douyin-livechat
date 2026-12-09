"""探测：抖音（Electron）窗口是否暴露 UIAutomation 文本树。

如果 UIA 能读到节点文本，就说明可以「直接读文字」，不需要截屏 + OCR。
输出：前 N 个带 Name 的节点（ControlType / Name / 位置），以及是否出现界面上的已知文字。
"""
import ctypes
import ctypes.wintypes as wt
import sys

import uiautomation as auto

user32 = ctypes.windll.user32
user32.SetProcessDPIAware()


def find_douyin_window():
    out = []
    pids = set()
    import subprocess
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "(Get-Process douyin).Id"], capture_output=True, text=True)
    for line in r.stdout.split():
        if line.strip().isdigit():
            pids.add(int(line))

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, lp):
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w, h = rect.right - rect.left, rect.bottom - rect.top
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if w > 100 and h > 100:
                out.append((w * h, hwnd, pid.value, w, h, cls.value))
        return True

    user32.EnumWindows(cb, 0)
    out.sort(reverse=True)
    return out


wins = find_douyin_window()
print("douyin windows:", wins[:3])
if not wins:
    sys.exit("没有可见抖音窗口")

_, hwnd, pid, w, h, cls = wins[0]
print(f"picked hwnd={hwnd} pid={pid} {w}x{h} class={cls}")

# 叫出来（最小化时 UIA 树可能是空的）
user32.ShowWindow(hwnd, 9)  # SW_RESTORE
user32.SetForegroundWindow(hwnd)
auto.SetGlobalSearchTimeout(2)

root = auto.ControlFromHandle(hwnd)
print("root:", root.ControlTypeName, repr(root.Name))

count = 0
texts = []


def walk(ctrl, depth=0, max_depth=12):
    global count
    if depth > max_depth or count > 400:
        return
    try:
        children = ctrl.GetChildren()
    except Exception:
        children = []
    for c in children:
        count += 1
        try:
            name = c.Name
            ct = c.ControlTypeName
        except Exception:
            continue
        if name:
            texts.append((depth, ct, name[:80]))
            if len(texts) <= 60:
                try:
                    r = c.BoundingRectangle
                    print(f'{"  " * depth}[{ct}] {name[:60]!r} @({r.left},{r.top},{r.right - r.left}x{r.bottom - r.top})')
                except Exception:
                    print(f'{"  " * depth}[{ct}] {name[:60]!r}')
        walk(c, depth + 1, max_depth)


walk(root)
print(f"\n节点总数={count} 带文本={len(texts)}")

known = ["搜索", "直播", "推荐", "关注", "全部", "贡献用户", "评论", "发送"]
hit = {k: any(k in t for _, _, t in texts) for k in known}
print("已知界面文字命中:", hit)
print("UIA 可用" if any(hit.values()) else "UIA 读不到文字（Electron 未开无障碍）")
