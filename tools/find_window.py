"""自动查找抖音 PC 客户端窗口、检测评论区 ROI 并执行 OCR 自检。

输出格式：最后一行打印 `RESULT {json}`，便于脚本与 Agent 直接解析。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from livechat.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(["find-window", *sys.argv[1:]]))
