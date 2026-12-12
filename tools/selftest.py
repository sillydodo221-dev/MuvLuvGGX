#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""真机自检：连接模拟器 → 加载资源 → 拉起 Agent → 分别校验调度、截图、OCR 与 Agent 链路。

    python tools/selftest.py                     # 自动探测设备（只检查不点击）
    python tools/selftest.py --serial 127.0.0.1:16384
    python tools/selftest.py --adb D:\\MuMuPlayer\\nx_main\\adb.exe
    python tools/selftest.py --run Sim_Run       # 额外真跑一个任务（会点击游戏）

用途：不打开 GUI 也能确认「调度 + 截图尺寸 + 已知样本 OCR + 无点击 Agent 调用」全部畅通。
区分必测失败（FAIL，退出码非零）、页面不适用（NA）和可选资源缺失（WARN）。
常规自检不会产生点击、滑动、输入或重启。
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from muv import __version__, env  # noqa: E402
from muv.local_assets import TEMPLATES  # noqa: E402
from muv.log import LOG  # noqa: E402

ENTRIES = (
    ("Game_Launch", "游戏启动"),
    ("Dig_Claim", "采掘领取"),
    ("Activity_Do", "课外活动"),
    ("Enhance_Char", "角色强化"),
    ("Sim_Run", "模拟战"),
    ("Quest_Main", "主线推关"),
    ("Rank_Claim", "排行榜领取"),
    ("Group_Task", "压制战"),
    ("Date_Task", "学园约会"),
    ("Maze_Task", "迷宫探索"),
    ("Exercise_Task", "战术演习"),
    ("Daily_ClaimAll", "每日一键领取"),
    ("Guard_Watch", "后台巡视"),
    ("Game_Recover", "断线恢复"),
)

SAMPLE_TEXT_ASCII = "MUVLUV 12345"
SAMPLE_TEXT_CJK = "总战力 12345"
CJK_FONT_CANDIDATES = (
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/simhei.ttf"),
    Path("C:/Windows/Fonts/simsun.ttc"),
)


@dataclass(frozen=True)
class CheckResult:
    category: str      # schedule | screencap | ocr | agent | page | optional_asset
    name: str
    status: str        # OK | FAIL | NA | WARN
    required: bool
    detail: str = ""
    seconds: float = 0.0


def build_ocr_sample_image() -> tuple[np.ndarray, tuple[str, ...]]:
    """生成一张 1280x720 的确定性已知文字样本图（BGR ndarray），返回 (图像, 预期关键词)。"""
    img = Image.new("RGB", (env.SCREEN_W, env.SCREEN_H), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = None
    expected: tuple[str, ...] = ("12345",)
    sample_text = SAMPLE_TEXT_ASCII
    for font_path in CJK_FONT_CANDIDATES:
        if font_path.is_file():
            try:
                font = ImageFont.truetype(str(font_path), 64)
                sample_text = SAMPLE_TEXT_CJK
                expected = ("总战力", "12345")
                break
            except OSError:
                continue
    if font is None:
        try:
            font = ImageFont.load_default(size=64)
        except TypeError:
            font = ImageFont.load_default()
    draw.text((220, 260), sample_text, fill=(0, 0, 0), font=font)
    rgb = np.asarray(img, dtype=np.uint8)
    bgr = rgb[:, :, ::-1].copy()
    return bgr, expected


def run_with_timeout(
    fn: Callable[[], Any],
    timeout: float = 20.0,
    on_timeout: Optional[Callable[[], None]] = None,
) -> tuple[bool, Any, str, bool]:
    """在带超时的线程中运行单项检查；超时后立即触发取消回调并等待收敛。"""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["value"] = fn()
        except Exception as exc:
            box["error"] = repr(exc)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        if on_timeout is not None:
            try:
                on_timeout()
            except Exception:
                pass
        thread.join(min(2.0, max(0.2, timeout)))
        return False, None, f"超时（>{timeout:.1f}s）", True
    if "error" in box:
        return False, None, str(box["error"]), False
    return True, box.get("value"), "", False


def recognize_with_timeout(assistant, entry: str, timeout: float = 20.0) -> tuple[bool, str]:
    """保留兼容封装：检查单个入口可调度性，超时后主动停止 tasker。"""
    ok, value, error, _timed_out = run_with_timeout(
        lambda: assistant.preview(entry),
        timeout=timeout,
        on_timeout=getattr(assistant, "stop", None),
    )
    if not ok:
        return False, error
    return bool(value), ""


def check_schedule(assistant, entries=ENTRIES, timeout: float = 20.0) -> tuple[list[CheckResult], bool]:
    """必测 1：逐项检查任务入口可调度性（DirectHit 入口 MISS 或异常均为失败）。"""
    results: list[CheckResult] = []
    timed_out_any = False
    for entry, label in entries:
        started = time.monotonic()
        ok, hit, error, timed_out = run_with_timeout(
            lambda e=entry: assistant.preview(e),
            timeout=timeout,
            on_timeout=getattr(assistant, "stop", None),
        )
        cost = time.monotonic() - started
        if ok and bool(hit):
            results.append(CheckResult("schedule", f"{entry} ({label})", "OK", True, "可调度", cost))
        else:
            reason = error or "入口未命中（MISS）"
            results.append(CheckResult("schedule", f"{entry} ({label})", "FAIL", True, reason, cost))
        if timed_out:
            timed_out_any = True
            break
    return results, timed_out_any


def check_screencap(assistant, timeout: float = 20.0) -> tuple[CheckResult, bool]:
    """必测 2：真实截图与尺寸检查（须为 1280x720 三通道图像）。"""
    started = time.monotonic()
    ok, image, error, timed_out = run_with_timeout(
        assistant.capture_frame,
        timeout=timeout,
        on_timeout=getattr(assistant, "stop", None),
    )
    cost = time.monotonic() - started
    if not ok:
        return CheckResult("screencap", "真实截图与尺寸", "FAIL", True, error or "截图异常", cost), timed_out
    if image is None or not hasattr(image, "shape") or len(image.shape) != 3 or getattr(image, "size", 0) == 0:
        return CheckResult("screencap", "真实截图与尺寸", "FAIL", True, "截图为空或非三通道图像", cost), False
    height, width, channels = int(image.shape[0]), int(image.shape[1]), int(image.shape[2])
    if channels != 3:
        return CheckResult("screencap", "真实截图与尺寸", "FAIL", True, f"通道数不符：{channels}（期望 3）", cost), False
    if (width, height) != (env.SCREEN_W, env.SCREEN_H):
        return (
            CheckResult(
                "screencap", "真实截图与尺寸", "FAIL", True,
                f"尺寸不符：{width}×{height}（期望 {env.SCREEN_W}×{env.SCREEN_H}）", cost,
            ),
            False,
        )
    return CheckResult("screencap", "真实截图与尺寸", "OK", True, f"{width}×{height}", cost), False


def check_ocr(assistant, timeout: float = 20.0) -> tuple[CheckResult, bool]:
    """必测 3：对已知文字样本执行离线 OCR，验证模型与识别输出非空且命中预期文字。"""
    started = time.monotonic()
    sample_image, expected_tokens = build_ocr_sample_image()
    ok, texts, error, timed_out = run_with_timeout(
        lambda: assistant.ocr_sample(sample_image),
        timeout=timeout,
        on_timeout=getattr(assistant, "stop", None),
    )
    cost = time.monotonic() - started
    if not ok:
        return CheckResult("ocr", "已知样本 OCR", "FAIL", True, error or "OCR 异常", cost), timed_out
    recognized = [str(t).strip() for t in (texts or ()) if str(t).strip()]
    joined = "".join(recognized).replace(" ", "")
    if not recognized:
        return CheckResult("ocr", "已知样本 OCR", "FAIL", True, "OCR 返回空结果", cost), False
    missing = [tok for tok in expected_tokens if tok not in joined]
    if missing:
        return (
            CheckResult(
                "ocr", "已知样本 OCR", "FAIL", True,
                f"未识别到预期文本 {missing}（实际={recognized}）", cost,
            ),
            False,
        )
    return CheckResult("ocr", "已知样本 OCR", "OK", True, f"识别命中：{' | '.join(recognized)}", cost), False


def check_agent(assistant, timeout: float = 20.0) -> tuple[CheckResult, bool]:
    """必测 4：无点击的 Agent 自定义动作调用。"""
    started = time.monotonic()
    ok, outcome, error, timed_out = run_with_timeout(
        assistant.check_agent,
        timeout=timeout,
        on_timeout=getattr(assistant, "stop", None),
    )
    cost = time.monotonic() - started
    if not ok:
        return CheckResult("agent", "无点击 Agent 调用", "FAIL", True, error or "Agent 异常", cost), timed_out
    passed, detail = outcome if isinstance(outcome, tuple) and len(outcome) == 2 else (bool(outcome), "")
    status = "OK" if passed else "FAIL"
    return CheckResult("agent", "无点击 Agent 调用", status, True, str(detail or ("通过" if passed else "失败")), cost), False


def check_live_page(assistant, timeout: float = 10.0) -> tuple[CheckResult, bool]:
    """非必测：当前画面是否为首页（不在首页记为页面不适用 NA，不导致自检失败）。"""
    started = time.monotonic()
    ok, hit, error, timed_out = run_with_timeout(
        lambda: assistant.preview("Flag_MainPage", {"timeout": 1500}),
        timeout=timeout,
        on_timeout=getattr(assistant, "stop", None),
    )
    cost = time.monotonic() - started
    if not ok:
        return CheckResult("page", "首页标志探测", "NA", False, f"页面探测未完成：{error}", cost), timed_out
    if hit:
        return CheckResult("page", "首页标志探测", "OK", False, "当前位于游戏主界面", cost), False
    return CheckResult("page", "首页标志探测", "NA", False, "页面不适用（当前不在主界面，非故障）", cost), False


def check_optional_assets(resource_dir: Path = env.RESOURCE_DIR) -> CheckResult:
    """非必测：检查可选本机截图模板是否存在。"""
    missing = [name for name in TEMPLATES if not (resource_dir / "image" / name).is_file()]
    if missing:
        return CheckResult(
            "optional_asset", "可选本机模板", "WARN", False,
            f"可选资源缺失（不影响核心运行）：{'、'.join(missing)}", 0.0,
        )
    return CheckResult("optional_asset", "可选本机模板", "OK", False, f"齐全（{len(TEMPLATES)} 项）", 0.0)


def run_selftest(
    assistant,
    *,
    entries=ENTRIES,
    timeout: float = 20.0,
    resource_dir: Path = env.RESOURCE_DIR,
    logger=LOG,
) -> tuple[bool, list[CheckResult]]:
    """执行完整自检并分组输出结果；任一超时后立即停止后续依赖设备/Tasker 的检查。"""
    results: list[CheckResult] = []

    logger.inf("Selftest", "1/4 调度检查（任务入口只识别不点击）")
    sched_results, timed_out = check_schedule(assistant, entries=entries, timeout=timeout)
    results.extend(sched_results)
    for item in sched_results:
        logger.inf("Selftest", f"  [{item.status:<4}] [调度] {item.name:<28} {item.seconds:5.2f}s {item.detail}")

    if not timed_out:
        logger.inf("Selftest", "2/4 真实截图与尺寸检查")
        cap_res, timed_out = check_screencap(assistant, timeout=timeout)
        results.append(cap_res)
        logger.inf("Selftest", f"  [{cap_res.status:<4}] [截图] {cap_res.name:<28} {cap_res.seconds:5.2f}s {cap_res.detail}")

    if not timed_out:
        logger.inf("Selftest", "3/4 已知样本 OCR 检查（离线样本，不操作设备）")
        ocr_res, timed_out = check_ocr(assistant, timeout=timeout)
        results.append(ocr_res)
        logger.inf("Selftest", f"  [{ocr_res.status:<4}] [OCR ] {ocr_res.name:<28} {ocr_res.seconds:5.2f}s {ocr_res.detail}")

    if not timed_out:
        logger.inf("Selftest", "4/4 无点击 Agent 调用检查")
        agent_res, timed_out = check_agent(assistant, timeout=timeout)
        results.append(agent_res)
        logger.inf("Selftest", f"  [{agent_res.status:<4}] [Agent] {agent_res.name:<27} {agent_res.seconds:5.2f}s {agent_res.detail}")

    if not timed_out:
        page_res, _page_timed_out = check_live_page(assistant, timeout=min(10.0, timeout))
        results.append(page_res)
        logger.inf("Selftest", f"  [{page_res.status:<4}] [页面] {page_res.name:<28} {page_res.seconds:5.2f}s {page_res.detail}")

    asset_res = check_optional_assets(resource_dir)
    results.append(asset_res)
    logger.inf("Selftest", f"  [{asset_res.status:<4}] [资源] {asset_res.name:<28} {asset_res.seconds:5.2f}s {asset_res.detail}")

    required_failures = [r for r in results if r.required and r.status != "OK"]
    ok_all = (not timed_out) and (not required_failures)
    if required_failures:
        summary = "；".join(f"{r.category}:{r.name}({r.detail})" for r in required_failures)
        logger.err("Selftest", f"必测失败项（{len(required_failures)}）：{summary}")
    return ok_all, results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Muv-Luv GG X 助手 · 真机自检")
    parser.add_argument("--adb", default="", help="adb 路径（默认自动探测）")
    parser.add_argument("--serial", default="", help="设备地址，如 127.0.0.1:16384")
    parser.add_argument("--run", default="", help="额外真跑一个任务入口（会点击游戏）")
    parser.add_argument("--timeout", type=float, default=20.0, help="单项检查超时秒数（默认 20）")
    parser.add_argument("--log-level", default="INF")
    args = parser.parse_args(argv)

    env.ensure_dirs()
    LOG.set_level(args.log_level.upper())
    LOG.bind_file(env.LOG_DIR)
    LOG.inf("Selftest", f"Muv-Luv GG X 助手 v{__version__} 自检开始")
    LOG.inf("Selftest", f"项目根 {env.ROOT}")

    from app.runner import Assistant

    try:
        chosen = Assistant.select_device(args.adb, args.serial)
    except ValueError as exc:
        LOG.err("Selftest", str(exc))
        return 2

    assistant = Assistant(LOG)
    ok_all = False
    try:
        if not assistant.connect(chosen):
            LOG.err("Selftest", "连接失败")
            return 2

        ok_all, _results = run_selftest(assistant, timeout=args.timeout, logger=LOG)

        if args.run and ok_all:
            LOG.wrn("Selftest", f"真跑任务 {args.run}（会操作游戏）")
            from app.runner import TaskSpec

            results = assistant.run_tasks([TaskSpec(args.run, args.run)])
            ok_all = ok_all and all(r.ok for r in results)
    finally:
        assistant.shutdown()

    LOG.inf("Selftest", "自检通过" if ok_all else "自检存在必测失败项，请看上面日志")
    return 0 if ok_all else 1


if __name__ == "__main__":
    env.configure_stdio_utf8()
    sys.exit(main())
