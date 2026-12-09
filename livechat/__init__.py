"""抖音直播弹幕/礼物实时采集核心包（纯本地，不录屏、不登录、不上传）。"""

__version__ = "0.2.0"

from .alias import UserAliasMerger, consolidate_events, same_user_name
from .config import LiveChatConfig, load_config, load_gifts, save_config
from .dedupe import TailDiffer
from .hermes_plugin import register
from .ocr import OCREngine
from .parse import canon_gift, clean_name, parse_row
from .preprocess import crop_roi, detect_roi, mask_badges
from .rebuild import build_lines, build_rows, filter_rows, norm
from .writer import SessionWriter, build_summary_data, export_session, render_rankings

__all__ = [
    "__version__",
    "register",
    "UserAliasMerger",
    "consolidate_events",
    "same_user_name",
    "LiveChatConfig",
    "load_config",
    "save_config",
    "load_gifts",
    "OCREngine",
    "TailDiffer",
    "SessionWriter",
    "build_summary_data",
    "export_session",
    "render_rankings",
    "crop_roi",
    "detect_roi",
    "mask_badges",
    "build_lines",
    "build_rows",
    "filter_rows",
    "norm",
    "clean_name",
    "canon_gift",
    "parse_row",
]
