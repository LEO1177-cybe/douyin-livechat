"""Windows 窗口探测与 Windows Graphics Capture (WGC) 封装。

特点：
- 纯 ctypes 调用 Win32 API（零额外依赖），自动定位 douyin.exe 最大可见窗口
- 支持窗口尺寸变化检测、最小化/关闭检测与窗口宽度告警（<1600 提示最大化）
- WGC 可抓取被其他窗口遮挡的抖音直播间画面（PrintWindow 抓视频层会全黑，已排除）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable, List, Optional, Tuple

import numpy as np

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_IS_WINDOWS = os.name == "nt"
if _IS_WINDOWS:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
else:
    user32 = None
    kernel32 = None


@dataclass
class WindowInfo:
    hwnd: int
    pid: int
    process_name: str
    title: str
    cls: str
    x: int
    y: int
    w: int
    h: int
    minimized: bool = False

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    def to_dict(self) -> dict:
        return asdict(self)


def _get_process_name(pid: int) -> str:
    if not _IS_WINDOWS or kernel32 is None:
        return ""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = wt.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def enum_windows(process_names: Optional[Tuple[str, ...]] = None) -> List[WindowInfo]:
    """枚举当前可见顶层窗口；可选按进程名过滤（不区分大小写）。"""
    if not _IS_WINDOWS or user32 is None:
        return []

    wanted = {p.lower() for p in process_names} if process_names else None
    results: List[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        proc = _get_process_name(pid.value)
        if wanted is not None and proc.lower() not in wanted:
            return True

        minimized = bool(user32.IsIconic(hwnd))
        r = wt.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(r))
        w, h = int(r.right - r.left), int(r.bottom - r.top)
        if not minimized and (w <= 200 or h <= 200 or r.left <= -10000):
            return True

        n = user32.GetWindowTextLengthW(hwnd)
        title_buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, title_buf, n + 1)
        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        results.append(
            WindowInfo(
                hwnd=int(hwnd),
                pid=int(pid.value),
                process_name=proc,
                title=title_buf.value,
                cls=cls_buf.value,
                x=int(r.left),
                y=int(r.top),
                w=w,
                h=h,
                minimized=minimized,
            )
        )
        return True

    user32.EnumWindows(cb, 0)
    return results


def find_douyin_window(
    process_name: str = "douyin.exe",
    title_hint: Optional[str] = None,
) -> Optional[WindowInfo]:
    """定位抖音 PC 客户端最大可见窗口（优先非最小化窗口）。"""
    wins = enum_windows(process_names=(process_name,))
    if not wins and title_hint:
        wins = [w for w in enum_windows() if title_hint in w.title]
    if not wins:
        return None
    if title_hint:
        matched = [w for w in wins if title_hint in w.title]
        if matched:
            wins = matched
    non_min = [w for w in wins if not w.minimized and w.w > 200 and w.h > 200]
    pool = non_min or wins
    return max(pool, key=lambda w: w.area)


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """返回窗口当前 (x, y, w, h)；若窗口无效或已关闭返回 None。"""
    if not _IS_WINDOWS or user32 is None or not user32.IsWindow(int(hwnd)):
        return None
    r = wt.RECT()
    if not user32.GetWindowRect(int(hwnd), ctypes.byref(r)):
        return None
    return (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))


def is_window_usable(hwnd: int) -> bool:
    """判断窗口是否仍存在、可见且未最小化。"""
    if not _IS_WINDOWS or user32 is None:
        return False
    h = int(hwnd)
    if not user32.IsWindow(h) or not user32.IsWindowVisible(h) or user32.IsIconic(h):
        return False
    rect = get_window_rect(h)
    return rect is not None and rect[2] > 200 and rect[3] > 200


def check_window_width(width: int, min_width: int = 1600) -> Optional[str]:
    if width < min_width:
        return f"当前抖音窗口宽度 {width}px < {min_width}px，评论列右侧可能被裁切缺字，请把抖音窗口最大化"
    return None


def grab_single_frame_bgr(hwnd: int, timeout_s: float = 3.5) -> Optional[np.ndarray]:
    """使用 WGC 抓取指定窗口的一帧完整 BGR 图像（供自动定位 ROI 与自检使用）。"""
    from windows_capture import WindowsCapture

    result: dict = {"bgr": None}
    done = threading.Event()
    cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=int(hwnd))

    @cap.event
    def on_frame_arrived(frame, control):
        if not done.is_set():
            # frame.frame_buffer 为 BGRA
            result["bgr"] = frame.frame_buffer[:, :, :3].copy()
            done.set()
        control.stop()

    @cap.event
    def on_closed():
        done.set()

    th = threading.Thread(target=cap.start, daemon=True)
    th.start()
    done.wait(timeout=timeout_s)
    return result["bgr"]


class WGCCaptureSession:
    """后台 WGC 抓取会话：按目标间隔采样最新帧（BGR），自动汇报尺寸变化与窗口关闭。"""

    def __init__(
        self,
        hwnd: int,
        interval_s: float = 0.19,
        on_closed: Optional[Callable[[], None]] = None,
    ) -> None:
        self.hwnd = int(hwnd)
        self.interval_s = float(interval_s)
        self._on_closed_cb = on_closed
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._latest: Optional[Tuple[float, np.ndarray]] = None
        self._next_due = 0.0
        self._frame_size: Tuple[int, int] = (0, 0)
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._error: Optional[str] = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def error(self) -> Optional[str]:
        return self._error

    @property
    def frame_size(self) -> Tuple[int, int]:
        return self._frame_size

    def start(self) -> None:
        from windows_capture import WindowsCapture

        cap = WindowsCapture(cursor_capture=False, draw_border=False, window_hwnd=self.hwnd)
        self._next_due = time.time()

        @cap.event
        def on_frame_arrived(frame, control):
            now = time.time()
            if self._stop.is_set():
                control.stop()
                return
            if now < self._next_due:
                return
            self._next_due = now + self.interval_s
            bgr = frame.frame_buffer[:, :, :3].copy()
            h, w = bgr.shape[:2]
            with self._lock:
                self._frame_size = (w, h)
                self._latest = (now, bgr)

        @cap.event
        def on_closed():
            self._closed = True
            self._stop.set()
            if self._on_closed_cb is not None:
                try:
                    self._on_closed_cb()
                except Exception:
                    pass

        def _runner():
            try:
                cap.start()
            except Exception as exc:
                self._error = str(exc)
                self._closed = True
                self._stop.set()
                if self._on_closed_cb is not None:
                    try:
                        self._on_closed_cb()
                    except Exception:
                        pass

        self._thread = threading.Thread(target=_runner, name=f"wgc-{self.hwnd}", daemon=True)
        self._thread.start()

    def pop_frame(self) -> Optional[Tuple[float, np.ndarray]]:
        with self._lock:
            item = self._latest
            self._latest = None
            return item

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
