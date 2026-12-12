"""C1 可重复离线回放样本集与性能基线脚本（无需启动模拟器）。

涵盖 6 类场景：首页、迷宫路线、战斗结算、商店、弹窗、空帧。
- 公共测试与离线回放全部基于确定性合成图与模拟 OCR，不依赖本机隐私截图；
- 若本机存在 `tests/fixtures/` 真实截图，则额外纳入对照，缺失场景单列说明；
- 可独立作为命令行基准脚本运行，记录版本、环境、分辨率、样本数、重复次数与耗时。
"""

from __future__ import annotations

import json
import platform
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from muv import __version__, env  # noqa: E402
from muv.device import Box, Device  # noqa: E402
from muv.health import is_network_or_internal_error, loading_screen  # noqa: E402
from muv import maze_vision as vision  # noqa: E402
from muv.sim import battle_result  # noqa: E402

FIXTURES_DIR = ROOT / "tests" / "fixtures"
SCENE_FIXTURES = {
    "home": ("home.png",),
    "route": ("maze_cave_route.png", "maze_three_routes.png", "maze_live_three_cards.png", "maze_live_two_cards.png"),
    "battle_result": ("battle_result.png",),
    "shop": ("shop.png",),
    "popup": ("popup.png",),
    "blank": (),
}

CJK_FONTS = (
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("C:/Windows/Fonts/simhei.ttf"),
    Path("C:/Windows/Fonts/simsun.ttc"),
)


def _load_font(size: int):
    for p in CJK_FONTS:
        if p.is_file():
            try:
                return ImageFont.truetype(str(p), size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _render_scene(draw_items: list[tuple[tuple[int, int], str, int]], bg=(32, 38, 52)) -> np.ndarray:
    img = Image.new("RGB", (env.SCREEN_W, env.SCREEN_H), bg)
    draw = ImageDraw.Draw(img)
    for (x, y), text, size in draw_items:
        draw.text((x, y), text, fill=(242, 245, 250), font=_load_font(size))
    return np.asarray(img, dtype=np.uint8)[:, :, ::-1].copy()


def _box(text: str, x: int, y: int, w: int = 100, h: int = 24) -> tuple[str, Box]:
    return text, Box([x, y, w, h])


@dataclass(frozen=True)
class ReplaySample:
    scene: str
    name: str
    expected_state: str
    allowed_actions: tuple[str, ...]
    image: np.ndarray
    ocr_texts: tuple[tuple[str, Box], ...]


def build_synthetic_samples() -> list[ReplaySample]:
    """构建确定性 1280x720 合成样本集，覆盖首页、路线、战斗结算、商店、弹窗和空帧。"""
    # 1) 首页
    home_img = _render_scene([
        ((40, 20), "测试指挥官", 28),
        ((180, 56), "总战力 123456", 32),
        ((910, 520), "1小时25分钟", 26),
        ((80, 660), "首页  社团  剧情  关卡  学员  道具  招募  商店", 28),
    ])
    home_ocr = (
        _box("总战力", 180, 56), _box("首页", 80, 660), _box("社团", 180, 660),
        _box("剧情", 280, 660), _box("关卡", 380, 660), _box("学员", 480, 660),
        _box("礼物", 1210, 220), _box("1小时25分钟", 910, 520),
    )

    # 2) 迷宫路线
    route_img = np.full((720, 1280, 3), (40, 80, 30), dtype=np.uint8)
    route_img[70:575, 410:630] = (200, 95, 25)
    route_ocr = (
        _box("SELECT", 470, 60),
        _box("REST", 415, 100),
        _box("BATTLE", 415, 400),
        _box("HP85%", 300, 670),
        _box("中断探索", 938, 641),
    )

    # 3) 战斗结算
    result_img = _render_scene([
        ((960, 45), "VICTORY", 54),
        ((80, 640), "战斗报告", 30),
        ((1110, 648), "下一步", 30),
    ])
    result_ocr = (_box("VICTORY", 960, 45), _box("战斗报告", 80, 640), _box("下一步", 1110, 648))

    # 4) 商店
    shop_img = np.zeros((720, 1280, 3), dtype=np.uint8)
    shop_img[218:246, 27:137] = (255, 175, 20)
    shop_img[109:137, 190:300] = (255, 175, 20)
    shop_ocr = (
        _box("调装", 120, 22), _box("每日", 62, 220, 40, 24),
        _box("技能报告I", 221, 111, 48, 24), _box("今日购买次数:5/14", 200, 600),
        _box("300", 1180, 30), _box("勇猛", 450, 210), _box("购买", 574, 226, 40, 20),
        _box("20", 590, 256, 30, 20), _box("完成", 1130, 644, 60, 28),
    )

    # 5) 弹窗（网络错误 / 奖励弹窗）
    popup_img = _render_scene([
        ((460, 260), "网络连接超时", 40),
        ((580, 490), "重新连接", 32),
    ])
    popup_ocr = (_box("网络连接超时", 460, 260), _box("重新连接", 580, 490))

    # 6) 空帧（白屏加载）
    blank_img = np.full((720, 1280, 3), 245, dtype=np.uint8)
    blank_ocr: tuple[tuple[str, Box], ...] = ()

    return [
        ReplaySample("home", "synthetic_home", "main_page", ("enter_task",), home_img, home_ocr),
        ReplaySample("route", "synthetic_route", "route_battle", ("tap_card", "confirm_route"), route_img, route_ocr),
        ReplaySample("battle_result", "synthetic_victory", "win", ("tap_next",), result_img, result_ocr),
        ReplaySample("shop", "synthetic_shop", "shop", ("exchange", "upgrade", "leave_shop"), shop_img, shop_ocr),
        ReplaySample("popup", "synthetic_network_popup", "network_error", ("recover_restart",), popup_img, popup_ocr),
        ReplaySample("blank", "synthetic_blank", "loading", ("wait",), blank_img, blank_ocr),
    ]


def classify_sample(sample: ReplaySample) -> tuple[str, tuple[str, ...]]:
    """纯离线确定性回放判定：返回 (判定状态, 允许动作集合)。"""
    texts = list(sample.ocr_texts)
    if Device.is_blank(sample.image) or (not texts and loading_screen(texts)):
        return "loading", ("wait",)
    if is_network_or_internal_error(texts):
        return "network_error", ("recover_restart",)
    if vision.is_shop(texts):
        return "shop", ("exchange", "upgrade", "leave_shop")
    if Device.has(texts, "中断探索"):
        col = vision.select_column(sample.image, texts)
        hp_list = vision.hp_values(texts)
        hp = min(hp_list) if hp_list else None
        if col is not None and hp is not None:
            choice = vision.choose_route(vision.route_choices(sample.image, texts, col), hp, 30)
            if choice is not None:
                return f"route_{choice.kind}", ("tap_card", "confirm_route")
        return "route_wait", ("wait",)
    res = battle_result(texts)
    if res != "unknown":
        return res, ("tap_next",) if res == "win" else ("return_home",)
    if Device.on_main_page(SimpleNamespace(has=Device.has, home_menu_open=Device.home_menu_open), texts):
        return "main_page", ("enter_task",)
    return "unknown", ("wait",)


def fixture_inventory() -> dict[str, dict[str, Any]]:
    """盘点本地 tests/fixtures/ 真实截图覆盖情况，缺样本场景单列。"""
    inv: dict[str, dict[str, Any]] = {}
    for scene, names in SCENE_FIXTURES.items():
        present = [n for n in names if (FIXTURES_DIR / n).is_file()]
        missing = [n for n in names if not (FIXTURES_DIR / n).is_file()]
        inv[scene] = {"present": present, "missing": missing}
    return inv


def run_logic_replay(repeats: int = 20) -> dict[str, Any]:
    """不依赖模拟器，重复执行合成样本逻辑回放并校验输出完全一致。"""
    samples = build_synthetic_samples()
    snapshots: list[list[tuple[str, str, tuple[str, ...]]]] = []
    started = time.perf_counter()
    for _ in range(repeats):
        run_out = []
        for sample in samples:
            state_name, actions = classify_sample(sample)
            run_out.append((sample.name, state_name, actions))
        snapshots.append(run_out)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    consistent = all(snap == snapshots[0] for snap in snapshots)
    mismatches = [
        (s.name, s.expected_state, got_state, s.allowed_actions, got_actions)
        for s, (_n, got_state, got_actions) in zip(samples, snapshots[0])
        if got_state != s.expected_state or got_actions != s.allowed_actions
    ]
    return {
        "version": __version__,
        "python": platform.python_version(),
        "resolution": f"{env.SCREEN_W}x{env.SCREEN_H}",
        "samples": len(samples),
        "repeats": repeats,
        "consistent": consistent,
        "mismatches": mismatches,
        "total_ms": round(elapsed_ms, 2),
        "per_sample_ms": round(elapsed_ms / (repeats * len(samples)), 4),
        "fixtures": fixture_inventory(),
    }


def run_native_ocr_benchmark(repeats: int = 5) -> dict[str, Any]:
    """在 MaaFramework 宿主进程中用同一批样本对比全屏 OCR（优化前）与当前局部优先节点（优化后）的纯识别耗时。"""
    from maa.custom_action import CustomAction
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit
    from muv.dry_run import DryRunController

    Toolkit.init_option(str(ROOT))
    resource = Resource()
    if not resource.post_bundle(str(env.RESOURCE_DIR)).wait().succeeded:
        raise RuntimeError("资源加载失败")

    probe_cases = [
        ("Flag_MainPage", "总战力", _render_scene([((180, 56), "总战力 123456", 32), ((100, 660), "首页 社团 剧情 关卡", 26)])),
        ("Activity_OnLevel", "^主线关卡$", _render_scene([((770, 280), "主线关卡", 36), ((820, 430), "模拟战斗", 30)])),
        ("Dig_OnPanel", "^采掘$", _render_scene([((580, 42), "采掘", 38), ((758, 550), "快速领取", 30), ((950, 555), "领取", 30), ((610, 640), "关闭", 30)])),
        ("Sim_SkipBattle", "SKIP", _render_scene([((1170, 55), "SKIP", 36), ((860, 20), "TURN 1", 28)])),
        ("Sim_VictoryNext", "战斗报告|VICTORY|DEFEAT|败北|失败|胜利", _render_scene([((960, 45), "VICTORY", 54), ((80, 640), "战斗报告", 30), ((1110, 648), "下一步", 30)])),
        ("Quest_BattlePrep", "^出击$|一键编队", _render_scene([((110, 25), "关卡准备", 34), ((1130, 595), "一键编队", 26), ((1120, 655), "出击", 32)])),
    ]
    sim_stage_fixture = FIXTURES_DIR / "sim_stages.png"
    if sim_stage_fixture.is_file():
        probe_cases.append((
            "Sim_ClickStage",
            "出击准备",
            np.asarray(Image.open(sim_stage_fixture).convert("RGB"), dtype=np.uint8)[:, :, ::-1].copy(),
        ))

    report: dict[str, Any] = {}

    class _OcrBenchAction(CustomAction):
        def run(self, context, argv):
            # 预热 ONNX 会话（不计入耗时）
            context.run_recognition("_OCRScan", probe_cases[0][2])
            before_ms = 0.0
            after_ms = 0.0
            before_hits = 0
            after_hits = 0
            miss_before_ms = 0.0
            miss_after_ms = 0.0
            false_positives = 0
            per_node: dict[str, Any] = {}
            # 负面（未命中）对比样本：贴近实机密度的主线详情页（左上角含「主线关卡」+ 多条文本）
            miss_img = _render_scene([
                ((40, 20), "主线关卡", 30),
                ((110, 110), "第5章 突入作战 NORMAL", 28),
                ((110, 175), "5-1 前哨防线 推荐战力 65000", 24),
                ((110, 230), "5-2 地下通道 推荐战力 68000", 24),
                ((110, 285), "5-3 动力核心 推荐战力 71000", 24),
                ((110, 340), "5-4 中枢防壁 推荐战力 74000", 24),
                ((110, 395), "5-5 决战前夜 推荐战力 78000", 24),
                ((110, 450), "5-6 最终防线 推荐战力 82000", 24),
                ((640, 175), "初次通关奖励 钻石 50", 24),
                ((640, 230), "可能掉落 强化模块 经验芯片", 24),
                ((640, 285), "消耗体力 12 当前体力 145/160", 24),
                ((640, 340), "三星条件 全员存活 10回合内", 24),
                ((640, 395), "敌方属性 物理 能量 敏捷", 24),
                ((640, 450), "已获得星星 15/18", 24),
                ((120, 645), "章节切换 剧情回顾 报酬一览", 24),
                ((1100, 650), "开始关卡", 30),
            ])
            for node_name, expected, img in probe_cases:
                full_ov = {"_OCRScan": {"roi": [0, 0, env.SCREEN_W, env.SCREEN_H], "expected": expected}}
                t0 = time.perf_counter()
                bh = 0
                for _ in range(repeats):
                    r = context.run_recognition("_OCRScan", img, full_ov)
                    bh += int(bool(r and r.hit))
                b_dt = (time.perf_counter() - t0) * 1000.0

                t1 = time.perf_counter()
                ah = 0
                for _ in range(repeats):
                    r = context.run_recognition(node_name, img)
                    ah += int(bool(r and r.hit))
                a_dt = (time.perf_counter() - t1) * 1000.0

                tm0 = time.perf_counter()
                for _ in range(repeats):
                    context.run_recognition("_OCRScan", miss_img, full_ov)
                mb_dt = (time.perf_counter() - tm0) * 1000.0

                tm1 = time.perf_counter()
                fp = 0
                for _ in range(repeats):
                    r = context.run_recognition(node_name, miss_img)
                    fp += int(bool(r and r.hit))
                ma_dt = (time.perf_counter() - tm1) * 1000.0

                before_ms += b_dt
                after_ms += a_dt
                before_hits += bh
                after_hits += ah
                miss_before_ms += mb_dt
                miss_after_ms += ma_dt
                false_positives += fp
                per_node[node_name] = {
                    "repeats": repeats,
                    "before_avg_ms": round(b_dt / repeats, 1),
                    "after_avg_ms": round(a_dt / repeats, 1),
                    "miss_before_avg_ms": round(mb_dt / repeats, 1),
                    "miss_after_avg_ms": round(ma_dt / repeats, 1),
                    "before_hits": bh,
                    "after_hits": ah,
                    "false_positives": fp,
                }
            total_calls = len(probe_cases) * repeats
            report.update({
                "version": __version__,
                "resolution": f"{env.SCREEN_W}x{env.SCREEN_H}",
                "nodes": len(probe_cases),
                "repeats": repeats,
                "total_calls": total_calls,
                "before_total_ms": round(before_ms, 1),
                "before_avg_ms": round(before_ms / total_calls, 1),
                "before_misses": total_calls - before_hits,
                "after_total_ms": round(after_ms, 1),
                "after_avg_ms": round(after_ms / total_calls, 1),
                "after_misses": total_calls - after_hits,
                "speedup": round(before_ms / max(0.1, after_ms), 2),
                "miss_before_total_ms": round(miss_before_ms, 1),
                "miss_after_total_ms": round(miss_after_ms, 1),
                "miss_speedup": round(miss_before_ms / max(0.1, miss_after_ms), 2),
                "false_positives": false_positives,
                "per_node": per_node,
            })
            return True

    resource.register_custom_action("_OcrBenchAction", _OcrBenchAction())
    ctrl = DryRunController(frame_provider=lambda: probe_cases[0][2], serial="c1-bench")
    if not ctrl.post_connection().wait().succeeded:
        raise RuntimeError("模拟控制器初始化失败")
    tasker = Tasker()
    if not tasker.bind(resource, ctrl):
        raise RuntimeError("Tasker 绑定失败")
    job = tasker.post_task("_OcrBenchNode", {
        "_OcrBenchNode": {
            "recognition": "DirectHit",
            "action": "Custom",
            "custom_action": "_OcrBenchAction",
            "next": [],
            "on_error": [],
        },
    })
    job.wait()
    if not job.succeeded:
        raise RuntimeError("OCR 基准测试执行失败")
    return report


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "all"
    out: dict[str, Any] = {}
    if mode in ("all", "logic"):
        out["logic"] = run_logic_replay(repeats=20)
    if mode in ("all", "native"):
        out["native_ocr"] = run_native_ocr_benchmark(repeats=5)
    print(json.dumps(out, ensure_ascii=False, indent=2))
