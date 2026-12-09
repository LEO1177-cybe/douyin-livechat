"""抖音直播间评论/礼物采集兼容入口（已重构至 livechat 包）。

保留原有 CLI 参数（--hwnd / --roi / --offline / --minutes / --out / --title / --no-mask / --skip-top），
内部统一调用重构后的 livechat 核心管线。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from livechat.cli import main as cli_main  # noqa: E402
from livechat.config import DEFAULT_OUT_DIR  # noqa: E402
from livechat.dedupe import TailDiffer  # noqa: F401, E402
from livechat.ocr import OCREngine  # noqa: F401, E402
from livechat.parse import canon_gift, clean_name, parse_row  # noqa: F401, E402
from livechat.preprocess import mask_badges  # noqa: F401, E402
from livechat.rebuild import build_lines, build_rows, filter_rows, norm  # noqa: F401, E402
from livechat.writer import SessionWriter as Writer  # noqa: F401, E402


def main() -> int:
    ap = argparse.ArgumentParser(description="抖音直播弹幕采集（兼容旧入口，推荐使用 python -m livechat）")
    ap.add_argument("--hwnd", type=int)
    ap.add_argument("--roi", help="可选：x,y,w,h（不传则自动检测）")
    ap.add_argument("--offline", help="帧目录（含 index.jsonl，只读不改）")
    ap.add_argument("--minutes", type=float, default=0.0, help="实时模式运行分钟数，0=直到 Ctrl+C")
    ap.add_argument("--out", default=str(DEFAULT_OUT_DIR))
    ap.add_argument("--title", default="抖音直播")
    ap.add_argument("--no-mask", action="store_true")
    ap.add_argument("--skip-top", type=int, default=180, help="ROI 顶部跳过像素（榜单/标签页）")
    ap.add_argument("--no-http", action="store_true", help="前台模式不启本地 HTTP 接口")
    args = ap.parse_args()

    argv = ["watch", "--room", args.title, "--out", args.out, "--skip-top", str(args.skip_top)]
    if args.hwnd:
        argv += ["--hwnd", str(args.hwnd)]
    if args.roi:
        argv += ["--roi", args.roi]
    else:
        argv.append("--auto")
    if args.offline:
        argv += ["--offline", args.offline]
    if args.minutes:
        argv += ["--minutes", str(args.minutes)]
    if args.no_mask:
        argv.append("--no-mask")
    if args.no_http:
        argv.append("--no-http")
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
