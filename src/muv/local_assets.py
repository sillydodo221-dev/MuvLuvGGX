"""本机识别资源及各模板所属的搜索区域。"""

from pathlib import Path
from typing import Any

SCREEN_SIZE = (1280, 720)

# 搜索区域使用 Pillow 的左、上、右、下坐标。
TEMPLATES = {
    "home_dig_cart.png": ("首页右下方的采掘车", (850, 450, 1070, 600)),
    "level_rank.png": ("关卡页右下方的排行榜入口", (1100, 470, 1280, 630)),
    "nav_home.png": ("右上方的返回首页按钮", (1030, 0, 1155, 85)),
    "sim/victory.png": ("战斗胜利结算页右上方的胜利标识", (980, 0, 1270, 150)),
}

OCR_FILES = {
    "det.onnx": "767e663dded50813dca0abc9a49859e345e0f74a48b387661188f096a9211d74",
    "rec.onnx": "da4815ea386ee8083be319da8d20e70f4fdb0b6404ba0d2da7f675831e1b37fa",
    "keys.txt": "28b2362ad4ab2dc38769aa72feb535e3a9ddb3fd2a7585a05920e6393b1dc7f7",
}


def missing_assets(resource_dir: Path) -> list[Path]:
    paths = (Path("model/ocr") / name for name in OCR_FILES)
    return [path for path in paths if not (resource_dir / path).is_file()]


def setup_message(resource_dir: Path) -> str:
    missing = missing_assets(resource_dir)
    if not missing:
        return ""
    files = "、".join(path.as_posix() for path in missing)
    return f"缺少 OCR 文件：{files}。请运行 python tools/setup_resources.py fetch-ocr，或重新双击启动助手.bat。"


def missing_template_overrides(resource_dir: Path) -> dict[str, dict[str, Any]]:
    """当本机可选截图模板缺失时，关闭/跳过对应 TemplateMatch 分支，避免框架报错日志刷屏。"""
    image_dir = Path(resource_dir) / "image"
    overrides: dict[str, dict[str, Any]] = {}

    if not (image_dir / "home_dig_cart.png").is_file():
        overrides["Dig_Cart"] = {
            "all_of": [
                "Flag_MainPage",
                {
                    "recognition": "Or",
                    "any_of": [
                        {
                            "recognition": "OCR",
                            "roi": [760, 430, 440, 220],
                            "expected": "[0-9]+小时[0-9]+分钟|[0-9]+分钟",
                        },
                        {
                            "recognition": "OCR",
                            "roi": [0, 0, 1280, 720],
                            "expected": "[0-9]+小时[0-9]+分钟|[0-9]+分钟",
                        },
                    ],
                },
            ]
        }

    if not (image_dir / "level_rank.png").is_file():
        overrides["Rank_Entry"] = {"enabled": False}

    if not (image_dir / "nav_home.png").is_file():
        overrides["Home_TopButton"] = {"enabled": False}

    if not (image_dir / "sim" / "victory.png").is_file():
        overrides["Sim_ResultVictory"] = {
            "any_of": [
                {
                    "recognition": "OCR",
                    "roi": [680, 0, 600, 165],
                    "expected": "VICTORY|VIGTORY|CTORY|胜利",
                }
            ]
        }

    return overrides
