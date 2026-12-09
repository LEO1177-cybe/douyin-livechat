"""Hermes 插件注册入口复用模块（委托给根目录纯标准库 __init__.py）。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

_ROOT_INIT = Path(__file__).resolve().parent.parent / "__init__.py"


def _load_root_plugin():
    spec = importlib.util.spec_from_file_location("livechat_hermes_root_plugin", _ROOT_INIT)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载插件入口: {_ROOT_INIT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def register(ctx: Any) -> None:
    """Hermes Agent 插件注册入口。"""
    _load_root_plugin().register(ctx)
