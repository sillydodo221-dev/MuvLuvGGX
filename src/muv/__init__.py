"""Muv-Luv GG X 助手 · 核心包。

本项目是「MaaFramework 资源包 + Agent 脚本 + 前端」的三层结构：

    resource/        MaaFramework 资源包（pipeline / image / OCR 模型）
    src/muv/         Agent 与设备逻辑（自定义动作、恢复、迷宫状态机）
    src/app/         前端（CLI 与任务会话封装）

版本号以仓库根目录 `interface.json` 的 `version` 字段为唯一来源。
第三方组件与许可见仓库根目录的 THIRD_PARTY.md / LICENSE。
"""

from __future__ import annotations

import json
from pathlib import Path

_FALLBACK_VERSION = "0.1.7"


def _load_version() -> str:
    try:
        root = Path(__file__).resolve().parents[2]
        raw = (root / "interface.json").read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        ver = str(data.get("version", "")).strip()
        if ver:
            return ver
    except Exception:
        pass
    return _FALLBACK_VERSION


__version__ = _load_version()
__title__ = "Muv-Luv GG X 助手"
__author__ = "MuvLuvGGX contributors"
__license__ = "MIT"

__all__ = ["__version__", "__title__", "__author__", "__license__"]
