"""允许 `python -m livechat ...` 直接运行。"""
from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
