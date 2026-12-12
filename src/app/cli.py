"""命令行入口（无 GUI 跑任务）。

    python main.py                        # 默认日常序列
    python main.py daily rank group       # 只跑指定任务
    python main.py maze --loop 3 --area 50 --hp 30
    python main.py --list                 # 列出任务 / 设备
    python main.py --recover              # 断线恢复
    python main.py launch --region server:Asia
"""

from __future__ import annotations

import argparse
import re
import sys
from typing import Any, Optional

from muv import __version__, env
from muv import adb as adbmod
from muv.local_assets import setup_message
from muv.log import LOG
from muv.params import maze_number, resolve_maze_params
from muv.sim import normalize_selection, validate_team

from .runner import Assistant, DeviceEntry, TaskSpec

# 任务别名 → pipeline 入口
TASKS: dict[str, tuple[str, str]] = {
    "launch": ("Game_Launch", "游戏启动"),
    "recover": ("Game_Recover", "断线恢复"),
    "dig": ("Dig_Claim", "采掘领取"),
    "activity": ("Activity_Do", "课外活动"),
    "enhance": ("Enhance_Char", "角色强化"),
    "sim": ("Sim_Run", "模拟战"),
    "quest": ("Quest_Main", "主线推关"),
    "rank": ("Rank_Claim", "排行榜领取"),
    "group": ("Group_Task", "压制战"),
    "maze": ("Maze_Task", "迷宫探索"),
    "exercise": ("Exercise_Task", "战术演习"),
    "daily": ("Daily_ClaimAll", "每日一键领取"),
    "date": ("Date_Task", "学园约会"),
}

DEFAULT_ORDER = ("dig", "activity", "enhance", "sim", "rank", "group", "date",
                 "exercise", "daily")


def _non_negative_int(raw: str) -> int:
    value = int(raw)
    if value < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description=f"Muv-Luv GG X 助手 v{__version__}（MaaFramework 内核）",
    )
    parser.add_argument("tasks", nargs="*", default=list(DEFAULT_ORDER),
                        help=f"要执行的任务，可用：{', '.join(TASKS)}")
    parser.add_argument("--list", action="store_true", help="列出支持的任务与当前设备")
    parser.add_argument("--check-update", action="store_true", help="检查 GitHub 源库是否有新版本（仅提示，不强制更新）")
    parser.add_argument("--no-update-check", action="store_true", help="本次运行跳过启动更新检测")
    parser.add_argument("--device", default="", help="完整 ADB 设备序列号或唯一设备名")
    parser.add_argument("--adb", default="", help="adb 路径（默认自动探测）")
    parser.add_argument("--log-level", default="", help="INF / DBG / TRC")
    parser.add_argument("--loop", type=int, default=1, help="迷宫探索次数（正整数，-1 = 无限）")
    parser.add_argument("--area", type=int, default=0, help="迷宫起始区域（0 = 沿用当前）")
    parser.add_argument("--hp", type=int, default=30, help="迷宫血量阈值百分比（0~100）")
    parser.add_argument("--sim-branches", nargs="*", default=["main"],
                        choices=["main", "aggressive", "smart", "shy", "cute", "all"],
                        help="模拟战分支，多选；all 全选，默认 main")
    parser.add_argument("--sim-main-limit", type=int, choices=range(1, 21), default=1, metavar="1~20",
                        help="模拟战主分支最多推关数；战败停止")
    parser.add_argument("--sim-team", action="append", default=[], metavar="分支=方式",
                        help="分支独立编队，可重复，例如 main=power、cute=balance；方式 default/power/defense/balance")
    parser.add_argument("--exchange", action="append", default=[],
                        metavar="技能报告I=勇猛", help="迷宫每日兑换（可重复）")
    parser.add_argument("--dig-speed", action="store_true", help="采掘：按预算执行快速领取")
    parser.add_argument("--dig-times", type=int, choices=range(1, 4), default=3, help="钻石采掘次数 1~3")
    parser.add_argument("--dig-free-only", action="store_true", help="快速领取仅允许零费用")
    parser.add_argument("--dig-max-diamonds", type=_non_negative_int, default=0, help="整项快速领取的最大钻石支出，默认 0")
    parser.add_argument("--quest-times", type=int, default=1, help="主线推关次数（-1 = 无限）")
    parser.add_argument("--team", default="", choices=["", "default", "power", "defense", "balance"],
                        help="一键配队：default 不配队 / power 火力 / defense 防御 / balance 平衡")
    parser.add_argument("--date-times", type=int, default=5, help="学园约会次数（1~5）")
    parser.add_argument(
        "--date-character",
        action="append",
        default=[],
        help="学园约会目标角色（可重复或逗号分隔最多 5 个，空=自动检测全部角色）",
    )
    parser.add_argument("--region", default="", help="区服：server:Asia / world:世界01-02")
    parser.add_argument("--recover", action="store_true", help="执行一次断线恢复（等价于 recover 任务）")
    parser.add_argument("--recover-mode", default="restart", choices=["restart", "wait"])
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="全局预演模式：使用隔离模拟控制器演练队列，真实设备点击/滑动/输入/启动/重启均为 0",
    )
    return parser


def list_all(adb_path: str) -> int:
    print("支持的任务：")
    for key, (entry, label) in TASKS.items():
        print(f"  {key:<9} {entry:<16} {label}")
    print("\n设备扫描：")
    devices = Assistant.list_devices(adb_path)
    if devices:
        for device in devices:
            print(f"  {device}")
    else:
        probe = adbmod.discover(adb_path)
        print(f"  {adbmod.describe(probe)}")
    print(f"\n项目根目录：{env.ROOT}")
    print(f"日志目录：  {env.LOG_DIR}")
    return 0


def team_override(kind: str) -> Optional[dict[str, Any]]:
    """把 --team 翻译成三个战斗任务的一键配队节点覆盖。"""
    if not kind:
        return None
    patch = {"custom_action_param": {"type": kind}}
    return {"Sim_TeamSetup": patch, "Quest_TeamSetup": patch,
            "Exercise_TeamSetup": patch, "Maze_Team": patch}


def override_for(key: str, args: argparse.Namespace) -> Optional[dict[str, Any]]:
    base: Optional[dict[str, Any]] = None
    if key == "dig":
        if args.dig_speed:
            base = {
                "Dig_OnPanel": {"next": ["[JumpBack]Popup_Interrupt", "Dig_SpeedClaim", "Dig_ClaimReward",
                                         "Dig_ClosePanel", "Dig_Finish"]},
                "Dig_Settings_Count": {"custom_action_param": {"times": args.dig_times}},
                "Dig_Settings_Budget": {"custom_action_param": {
                    "max_diamonds": 0 if args.dig_free_only else args.dig_max_diamonds,
                }},
            }
        else:
            base = {"Dig_OnPanel": {"next": ["[JumpBack]Popup_Interrupt", "Dig_ClaimReward", "Dig_ClosePanel", "Dig_Finish"]}}
    elif key == "sim":
        teams = {}
        for item in args.sim_team:
            key_name, separator, kind = item.partition("=")
            if not separator:
                raise ValueError("--sim-team 格式应为 分支=方式")
            teams[key_name] = validate_team(kind)
        base = {"Sim_Run": {"custom_action_param": {
            "branches": normalize_selection(args.sim_branches), "force_param": True,
            "teams": teams, "team": getattr(args, "team", "") or "default",
            "main_limit": args.sim_main_limit,
        }}}
    elif key == "group":
        base = {"Group_Branch_first": {"enabled": True}}
        if args.team in ("power", "defense", "balance"):
            base[f"Group_Team_first_{args.team}"] = {"enabled": True}
    elif key == "quest":
        if args.quest_times == -1:
            base = {
                "Quest_Main": {"next": ["[JumpBack]Popup_Interrupt", "Quest_ToLevel"]},
                "Quest_BackToList": {"next": ["[JumpBack]Popup_Interrupt", "Quest_ToLevel"]},
                "Quest_BattlePrep": {"custom_action_param": {"kind": "go", "unlimited": True}},
            }
        elif args.quest_times > 0:
            base = {"Quest_Main": {"next": ["[JumpBack]Popup_Interrupt", "Quest_Round"]},
                    "Quest_Round": {"max_hit": args.quest_times}}
        else:
            raise ValueError("--quest-times 只接受正整数或 -1")
    elif key == "maze":
        exchange = {}
        for item in args.exchange:
            page, sep, material = item.partition("=")
            page, material = page.strip(), material.strip()
            if not sep or not page or not material:
                raise ValueError("--exchange 格式应为 页签=材料，例如 技能报告I=勇猛")
            if page in exchange and exchange[page] != material:
                raise ValueError(f"--exchange 同一页签不能指定多种材料：{page}")
            exchange[page] = material
        cfg = {
            "loop": args.loop, "area": args.area,
            "hp_threshold": args.hp, "exchange": exchange,
            "team": getattr(args, "team", "") or "default",
            "force_param": True,          # 命令行参数优先于界面实例配置
        }
        resolve_maze_params(cfg)
        base = {"Maze_Task": {"custom_action_param": cfg}}
    elif key == "recover":
        base = {"Game_Recover": {"custom_action_param": {
            "mode": args.recover_mode, "timeout": 180,
        }}}
    elif key == "date":
        chars: list[str] = []
        raw_chars = args.date_character if isinstance(args.date_character, list) else [args.date_character]
        for item in raw_chars:
            for part in str(item or "").replace("，", ",").split(","):
                cleaned = part.strip()
                if cleaned and len(chars) < 5:
                    chars.append(cleaned)
        base = {"Date_Task": {"custom_action_param": {
            "times": max(1, min(5, args.date_times)),
            "characters": chars,
        }}}
    elif key == "launch":
        override: dict[str, Any] = {}
        region = (args.region or "").strip()
        if region.startswith("server:"):
            name = region.split(":", 1)[1]
            override.update({
                "Launch_Title": {"next": ["[JumpBack]Popup_Interrupt", "Region_Open", "Launch_Click"]},
                "Region_Open": {"next": ["[JumpBack]Popup_Interrupt", "Region_Server"]},
                "Region_Server_Pick": {"expected": "^" + re.escape(name) + "$"},
                "Launch_RegionTarget": {"custom_action_param": {"kind": "server", "name": name}},
            })
        elif region.startswith("world:"):
            world = region.split(":", 1)[1]
            override.update({
                "Launch_Title": {"next": ["[JumpBack]Popup_Interrupt", "Region_Open", "Launch_Click"]},
                "Region_Open": {"next": ["[JumpBack]Popup_Interrupt", "Region_World"]},
                "Region_World_Group": {"expected": "^" + world[:4] + "$"},
                "Region_World_Pick": {"expected": world},
                "Region_World_Pick2": {"expected": world},
                "Launch_RegionTarget": {"custom_action_param": {"kind": "world", "name": world}},
            })
        if args.recover_mode == "wait":
            override.update({
                "Launch_Kill": {"action": "DoNothing", "post_delay": 0},
                "Launch_Start": {"action": "DoNothing", "post_delay": 0},
                "Launch_ServerReload": {"action": "Custom", "custom_action": "ResumeLaunch"},
                "Launch_Restart": {"action": "Custom", "custom_action": "ResumeLaunch"},
            })
        base = override or None

    team = team_override(getattr(args, "team", ""))
    if team:
        base = {**(base or {}), **team}
    return base


def pick_device(args: argparse.Namespace) -> DeviceEntry:
    return Assistant.select_device(args.adb, args.device)


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.dig_max_diamonds < 0:
        parser.error("--dig-max-diamonds 必须是非负整数")
    # 必须先校验原始队列，避免区服或恢复参数给错误任务自动插入启动操作。
    unknown = [key for key in args.tasks if key not in TASKS]
    if unknown:
        print(f"未知任务：{'、'.join(unknown)}，已取消整批任务（--list 查看可用任务）", file=sys.stderr)
        return 2
    maze_override = None
    try:
        if "maze" in args.tasks:
            maze_override = override_for("maze", args)
        else:
            if args.exchange:
                raise ValueError("--exchange 需要指定 maze 任务")
            maze_number("loop", args.loop)
            maze_number("hp_threshold", args.hp)
    except ValueError as exc:
        print(f"迷宫参数错误：{exc}", file=sys.stderr)
        return 2
    env.ensure_dirs()
    level = (args.log_level or env.Settings.load().log_level or "INF").upper()
    LOG.set_level(level)
    LOG.bind_file(env.LOG_DIR)

    if args.list:
        return list_all(args.adb)

    if args.check_update:
        from muv.updater import check_and_notify

        check_and_notify(verbose_uptodate=True)
        return 0

    if not args.no_update_check:
        from muv.updater import check_async

        check_async()

    if setup_error := setup_message(env.RESOURCE_DIR):
        LOG.err("CLI", setup_error)
        return 2

    LOG.inf("CLI", f"Muv-Luv GG X 助手 v{__version__} 启动（日志级别 {level}）")

    task_keys = ["recover"] if args.recover and args.tasks == list(DEFAULT_ORDER) else list(args.tasks)
    if args.recover and "recover" not in task_keys:
        task_keys.insert(0, "recover")

    args.region = args.region.strip()
    if (args.region and not re.fullmatch(r"server:(?:Asia|US)|world:世界\d{2}-\d{2}", args.region)):
        LOG.err("CLI", "区服格式无效")
        return 2
    if args.region:
        task_keys = ["launch", *(key for key in task_keys if key != "launch")]

    specs: list[TaskSpec] = []
    for key in task_keys:
        entry, label = TASKS[key]
        override = maze_override if key == "maze" else override_for(key, args)
        specs.append(TaskSpec(entry, label, override))
    if not specs:
        LOG.err("CLI", "没有可执行的任务")
        return 2

    global_dry = bool(args.dry_run or env.global_dry_run())
    if global_dry:
        from muv.dry_run import cli_dry_run_override

        LOG.inf("CLI", "[global-dry-run] 静态首页帧预演：验证任务调度、首页 OCR 与设备操作隔离（真实设备 0 操作）")
        specs = [
            TaskSpec(spec.entry, spec.label, cli_dry_run_override(key, spec.entry, spec.override))
            for key, spec in zip(task_keys, specs)
        ]
    elif env.Settings.load().dry_run:
        LOG.wrn("CLI", env.SHOP_DRY_RUN_SCOPE)

    if global_dry:
        device = DeviceEntry("DryRun", "dry-run-adb", args.device.strip() or "dry-run")
    else:
        try:
            device = pick_device(args)
        except ValueError as exc:
            LOG.err("CLI", str(exc))
            return 2

    assistant = Assistant(LOG, global_dry_run=global_dry)
    assistant.recover_mode = args.recover_mode
    try:
        frame_provider = None
        if global_dry:
            from muv.dry_run import default_home_frame

            frame_provider = default_home_frame
        if not assistant.connect(device, dry_run_frames=frame_provider):
            LOG.err("CLI", "连接失败")
            return 2
        results = assistant.run_tasks(specs, auto_recover=not global_dry)
        if global_dry and hasattr(assistant.controller, "blocked_actions"):
            LOG.inf("CLI", f"[global-dry-run] 预演完成，拦截操作 {len(assistant.controller.blocked_actions)} 次（真实设备 0 操作）")
    except KeyboardInterrupt:
        assistant.stop()
        return 130
    finally:
        assistant.shutdown()

    failed = [r for r in results if not r.ok]
    for result in results:
        LOG.inf("CLI", "结果：" + result.summary())
    LOG.inf("CLI", "全部通过" if not failed else f"失败 {[r.entry for r in failed]}")
    return 0 if not failed and len(results) == len(specs) else 1


if __name__ == "__main__":
    sys.exit(main())
