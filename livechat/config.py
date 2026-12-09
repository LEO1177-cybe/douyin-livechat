"""配置、默认参数、ROI 缓存与礼物词表加载。

安全边界：
- 仅操作本项目目录与回环地址 127.0.0.1
- 不读取/不修改抖音客户端安装目录与用户数据目录
- 不发起任何外网请求
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = PROJECT_ROOT / "产出"
DEFAULT_CACHE_DIR = PROJECT_ROOT / "cache"
DEFAULT_RUNTIME_DIR = DEFAULT_CACHE_DIR / "runtime"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
DEFAULT_GIFTS_PATH = PROJECT_ROOT / "gifts.txt"

# 默认礼物词表（可由根目录 gifts.txt 覆盖/追加）
DEFAULT_GIFTS: List[str] = [
    "小心心", "人气票", "玫瑰", "你最好看", "点亮粉丝团", "粉丝团灯牌", "星光闪耀",
    "为你闪耀", "为你加冕", "为你打call", "PK宝箱", "鼓力全开", "Thuglife",
    "星之所向", "星夜之约", "私人飞机", "比心兔兔", "星海微城", "热气球", "抖音1号",
    "抖音飞艇", "嘉年华", "大啤酒", "棒棒糖", "飞吻", "爱心", "跑车", "游艇",
    "火箭", "城堡", "奇幻八音盒", "加油鸭", "甜甜圈", "气球", "拳击手套", "魔法书",
    "恐龙扛狼", "干杯", "爱心发射", "闪耀星辰", "梦幻城堡", "守护之翼", "亲吻",
    "鲜花", "皇冠", "能量石",
]

# 按窗口宽度查表的回退 ROI（仅当自动分割线检测失败时使用）
DEFAULT_ROI_TABLE: Dict[int, Tuple[int, int, int, int]] = {
    1936: (1490, 55, 430, 910),
    1920: (1490, 55, 430, 910),
    1211: (873, 60, 338, 950),
    960: (738, 60, 222, 880),
}

DEFAULT_CUDA_DLL_DIRS: List[str] = [
    r"D:\AI\miniconda3\envs\comfyui\Lib\site-packages\torch\lib",
]


@dataclass
class LiveChatConfig:
    """采集与识别核心可调参数（抖音改版时只需修改 config.json，无需改代码）。"""

    # 路径
    out_dir: str = str(DEFAULT_OUT_DIR)
    gifts_path: str = str(DEFAULT_GIFTS_PATH)
    config_path: str = str(DEFAULT_CONFIG_PATH)

    # 窗口与 ROI（不限死 910 高度，自动贴合评论区上下边界）
    min_window_width: int = 1600
    roi_top_margin: int = 55
    roi_bottom_ratio: float = 0.065  # 输入框检测失败时的底部留白比例
    skip_top: int = 180              # 未裁掉顶部榜单卡时的默认跳过高度（如 cache/frames 离线回放）
    roi_cache_v2: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    # 徽章掩膜参数（按行检测左端实心色块簇，自适应任意窗口宽度与 DPI）
    mask_badges: bool = True
    badge_v_thr: int = 72
    badge_bg_dist: int = 24
    badge_min_h: int = 14
    badge_fill_thr: float = 0.76
    badge_solid_col_thr: float = 0.72

    # 行重建参数（结合先验视觉行带切割，防止密集刷屏跨行粘连）
    cont_x_max: int = 80
    cont_gap_max: int = 14
    wrap_min_x1_ratio: float = 0.68
    split_multiband_boxes: bool = True

    # 去重与名字归并参数
    tail_frac: float = 0.35
    sim_thr: float = 0.9
    mem_ttl: float = 20.0
    mem_max_age: float = 120.0
    mem_max_len: int = 400
    repeat_guard_s: float = 3.0
    alias_sim_thr: float = 0.8
    alias_max_len_diff: int = 2
    chat_merge_window_s: float = 2.0
    chat_merge_sim_thr: float = 0.9

    # OCR 与采样频率
    det_limit_side_len: int = 960
    det_limit_type: str = "max"
    rec_batch_num: int = 16
    use_cuda: bool = True
    cuda_cudnn_search: str = "HEURISTIC"  # 关键：避免 EXHAUSTIVE 在每个动态文本宽度上耗时 2-10s
    gpu_interval_s: float = 0.12          # GPU 模式 ~8 fps 上限（密集刷屏房少漏行）
    cpu_interval_s: float = 0.65          # CPU 回退限频 ~1.5 fps
    frame_diff_thr: float = 0.05          # ROI 有效区平均像素差低于此值视为静止帧，直接跳过 OCR
    cuda_dll_dirs: List[str] = field(default_factory=lambda: list(DEFAULT_CUDA_DLL_DIRS))

    # 落盘与服务
    flush_interval_s: float = 30.0
    self_check_timeout_s: float = 3.0
    http_host: str = "127.0.0.1"          # 严格绑定回环地址
    http_port: int = 8790

    def get_cached_roi(self, width: int, height: int) -> Optional[Tuple[Tuple[int, int, int, int], int]]:
        entry = self.roi_cache_v2.get(f"{width}x{height}")
        if isinstance(entry, dict):
            roi = entry.get("roi")
            if isinstance(roi, (list, tuple)) and len(roi) == 4:
                return tuple(int(v) for v in roi), int(entry.get("skip_top", 0))  # type: ignore[return-value]
        return None

    def set_cached_roi(
        self, width: int, height: int, roi: Tuple[int, int, int, int], skip_top: int = 0
    ) -> None:
        self.roi_cache_v2[f"{width}x{height}"] = {
            "roi": [int(v) for v in roi],
            "skip_top": int(skip_top),
        }

    def resolved_cuda_dirs(self) -> List[str]:
        dirs: List[str] = []
        env_dir = os.environ.get("LIVECHAT_CUDA_DLL_DIR", "").strip()
        if env_dir:
            dirs.extend(p for p in env_dir.split(os.pathsep) if p)
        dirs.extend(self.cuda_dll_dirs)
        return dirs


def load_config(path: Optional[str | Path] = None) -> LiveChatConfig:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    cfg = LiveChatConfig(config_path=str(cfg_path))
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                valid = set(asdict(cfg).keys())
                for k, v in data.items():
                    if k in valid:
                        setattr(cfg, k, v)
        except (OSError, json.JSONDecodeError):
            pass
    return cfg


def save_config(cfg: LiveChatConfig, path: Optional[str | Path] = None) -> Path:
    cfg_path = Path(path) if path else Path(cfg.config_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    data = asdict(cfg)
    cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg_path


def load_gifts(path: Optional[str | Path] = None) -> List[str]:
    gifts_path = Path(path) if path else DEFAULT_GIFTS_PATH
    items: List[str] = []
    seen = set()
    if gifts_path.is_file():
        try:
            for line in gifts_path.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s not in seen:
                    seen.add(s)
                    items.append(s)
        except OSError:
            pass
    for g in DEFAULT_GIFTS:
        if g not in seen:
            seen.add(g)
            items.append(g)
    return items


def parse_roi_str(roi_str: str) -> Tuple[int, int, int, int]:
    parts = [int(v.strip()) for v in roi_str.split(",")]
    if len(parts) != 4:
        raise ValueError(f"ROI 必须是 x,y,w,h 四个整数，收到: {roi_str!r}")
    x, y, w, h = parts
    if w <= 0 or h <= 0 or x < 0 or y < 0:
        raise ValueError(f"ROI 坐标无效: {roi_str!r}")
    return (x, y, w, h)
