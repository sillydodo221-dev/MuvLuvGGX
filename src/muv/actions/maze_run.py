"""迷宫探索的自定义动作（分段执行）。

`Maze_Task` 的 next 指向自己，每进入一次推进一小片，并在动作内的设备操作
和等待期间检查停止。分段保留探索进度，跑完转到统一的 Task_ReturnHome 收尾。
"""

from __future__ import annotations

import time

from maa.context import Context
from maa.custom_action import CustomAction

from .. import state
from ..device import CaptureError, Device
from ..log import LOG
from ..maze import Maze
from ..maze_vision import optional_event
from ..params import parse_cfg, parse_node_param, resolve_maze_params
from ..recover import recover_task
from ..spending import spend_record
from ..stop import StopRequested, request_stop
from . import busy_action

TAG = "Maze"

MAZE_STATE: dict = {}
state.reset_maze_state(MAZE_STATE)

TICK_BUDGET = 20.0        # 单片最长（秒）→ 决定「点停止」的响应延迟
FLOOR_STEPS = 12          # floor 阶段单片最多走几步
MAX_FAILS = 5             # 连续失败几次后收手

HEAD_MARKERS = (
    "探索准备", "探索开始区域", "中断探索", "遗物选择", "TURN", "SKIP",
    "VICTORY", "CTORY", "战斗报告", "SEARCH RESULTS", "购买倍率",
    "强化倍率", "进行阶层", "关卡准备", "请选择想要编入的外援属性",
    "TRANSMISSION", "龙宫矿交换的遗物",
)
FLOOR_MARKERS = (
    "中断探索", "遗物选择", "路线选择", "TURN", "VICTORY", "CTORY",
    "战斗报告", "SEARCH RESULTS", "关卡准备", "购买倍率", "强化倍率",
    "TRANSMISSION", "龙宫矿交换的遗物",
)


def code_stamp() -> str:
    """当前进程里跑的 maze_vision 是哪一版：磁盘被改过就会提示重启。"""
    import os
    import time as _time

    from .. import maze_vision as vision

    path = getattr(vision, "__file__", "") or ""
    if not path or not os.path.exists(path):
        return "源码指纹未知"
    mtime = os.path.getmtime(path)
    shown = _time.strftime("%m-%d %H:%M:%S", _time.localtime(mtime))
    if mtime > getattr(vision, "LOADED_AT", mtime) + 1:
        return f"maze_vision.py 已更新到 {shown}，但当前进程加载的是旧代码 → 重启前端/助手后再生效"
    return f"maze_vision.py {shown}"


@busy_action("MazeRun")
class MazeRun(CustomAction):
    """迷宫探索分段执行器。"""

    # ---------------------------------------------------------------- 参数
    @staticmethod
    def _params(cfg, context=None):
        return resolve_maze_params(cfg, context)

    # ---------------------------------------------------------------- 初始化
    def _init(self, context, cfg, task_id: int, game: Device) -> bool:
        log = LOG.tagged(TAG)
        try:
            loop, area, hp, exchange, source = self._params(cfg, context)
        except ValueError as exc:
            log.err(f"迷宫参数错误：{exc}")
            request_stop("参数无效，禁止迷宫恢复重试")
            return False
        st = MAZE_STATE
        st.update({
            "task_id": task_id,
            "phase": "start",
            "loop_target": loop,
            "infinite": loop == -1,
            "done": 0,
            "fails": 0,
            "area": area,
            "hp": hp,
            "exchange": exchange,
            "last_state": None,
            "same": 0,
        })
        shown_loop = "∞" if loop == -1 else loop
        log.inf(f"参数（{source}）：探索次数={shown_loop} 起始区域={area or '沿用当前'} 血量阈值={hp}%")
        log.inf(f"路线识别版本：{code_stamp()}")
        if exchange:
            log.inf(f"每日兑换：{'、'.join(f'{k}→{v}' for k, v in exchange.items())}（先兑换，有余币继续升基建）")
        else:
            log.inf("每日兑换：未选择 → 商店里自动检测未升级基建并升级")

        head = game.ocr(dismiss_popups=True) if game.ensure_device() else []
        if game.has(head, *HEAD_MARKERS) or optional_event(head):
            log.inf("已在迷宫流程内，跳过回主界面")
            st["phase"] = "floor" if game.has(head, *FLOOR_MARKERS) or optional_event(head) else "start"
        else:
            if not recover_task(game, timeout=150, allow_maze=True):
                return False
            head = game.ocr(dismiss_popups=True)
            if game.has(head, *FLOOR_MARKERS) or optional_event(head):
                st["phase"] = "floor"

        st["game"] = game
        team = str(cfg.get("team") or "")
        st["team"] = team
        st["maze"] = Maze(game, hp_threshold=hp, exchange=exchange,
                          step_shots=game.settings.step_shots,
                          team=team or game.settings.team_type or "default",
                          team_setup=self._make_team_setup(context, game, team))
        log.inf(f"分段执行：每个节点最多 {TICK_BUDGET:.0f} 秒，点停止最多延迟一片")
        return True

    def _make_team_setup(self, context, game: Device, kind: str):
        return lambda current_game=None: self._team_setup(context, current_game or game, kind)

    @staticmethod
    def _team_setup(context, game: Device, kind: str = "default") -> None:
        """读取 pipeline 里 `Maze_Team` 节点的配置，在关卡准备页执行一键配队。

        Maze 是自循环的自定义动作，插不进 pipeline 节点，所以用
        `Context.get_node_data("Maze_Team")` 把界面「一键配队」下拉覆盖后的
        `custom_action_param.type` 读出来，再直接调 AutoTeam 的同一套点击逻辑。
        （比 `context.run_task` 嵌套任务更稳，不会和主任务抢执行权。）
        """
        from .team import apply_team

        explicit = (kind or "").lower()
        fallback = str(getattr(getattr(game, "settings", None), "team_type", "default") or "default").lower()
        node_kind = "default"
        try:
            param = parse_node_param(context.get_node_data("Maze_Team"))
            node_kind = str(param.get("type", "default") or "default").lower()
        except Exception as exc:
            LOG.wrn(TAG, f"读取 Maze_Team 配置失败（按 {explicit or fallback} 处理）：{exc!r}")
        if explicit not in ("", "default"):
            resolved = explicit
        elif node_kind not in ("", "default"):
            resolved = node_kind
        else:
            resolved = fallback
        LOG.inf(TAG, f"迷宫一键配队：参数={explicit or 'default'} 节点={node_kind} 默认={fallback} → 使用 {resolved}")
        apply_team(game, resolved)

    # ---------------------------------------------------------------- 分段
    def _tick(self, st) -> str:
        deadline = time.time() + TICK_BUDGET
        phase = st["phase"]
        game, maze = st["game"], st["maze"]
        log = LOG.tagged(TAG)

        if phase == "start":
            if not st["infinite"] and st["done"] >= st["loop_target"]:
                return "done"
            total = "∞" if st["infinite"] else st["loop_target"]
            log.inf(f"第 {st['done'] + 1}/{total} 次探索开始（区域={st['area'] or '当前'}）")
            if not maze.goto_maze_home():
                return self._fail(st, "未能进入迷宫主页")
            if hasattr(game, "ocr"):
                current_texts = game.ocr(dismiss_popups=True)
                if game.has(current_texts, *FLOOR_MARKERS) or optional_event(current_texts):
                    log.inf("当前已在迷宫道中，跳过选区域直接继续 floor 阶段")
                    st["last_state"], st["same"] = None, 0
                    return "floor"
            if st["area"]:
                if not maze.select_area(st["area"]):
                    return self._fail(st, f"未能选择指定区域 {st['area']}，禁止出发")
                actual_area = maze.read_home_area()
                if actual_area != st["area"]:
                    return self._fail(st, f"主页区域读数为 {actual_area}，与指定区域 {st['area']} 不符，禁止出发")
            else:
                maze.select_area(0)
            if not maze.start_explore():
                spending = getattr(maze, "shop_spending", None)
                if spending and spending.pending is not None:
                    return "failed"
                return self._fail(st, "未能开始探索")
            st["last_state"], st["same"] = None, 0
            return "floor"

        if phase == "floor":
            for _ in range(FLOOR_STEPS):
                if time.time() > deadline:
                    return "floor"                 # 时间片用完，下个节点接着打
                state_name = maze.step()
                log.inf(f"界面状态: {state_name}")
                if state_name == "shop":
                    return "shop"
                if state_name == "daily_reset":
                    log.wrn("探索途中检测到跨日 / 返回标题或主界面 → 清理日常签到弹窗并无缝恢复")
                    maze.reset_loading()
                    if not recover_task(game, timeout=180, allow_maze=True):
                        return self._fail(st, "跨日恢复未确认可操作界面", restart=True)
                    st["last_state"], st["same"] = None, 0
                    texts = game.ocr(dismiss_popups=True)
                    if game.has(texts, *FLOOR_MARKERS) or optional_event(texts):
                        return "floor"
                    return "start"
                if state_name == "network":
                    return self._fail(st, "探索中断（断线 / 连接超时）", restart=True)
                if state_name == "stalled":
                    return self._fail(st, "探索加载超时", restart=True)
                if state_name in ("loading", "prep"):
                    st["last_state"], st["same"] = None, 0
                    continue
                if state_name == st["last_state"]:
                    st["same"] += 1
                    limit = 6 if state_name in ("route_wait", "support_type_exit", "transmission_exit") else 60
                    if state_name == "unknown":
                        limit = 12
                    if st["same"] > limit:
                        log.wrn("状态长时间不变，放弃本层并重启游戏")
                        return self._fail(st, "状态长时间不变", restart=True)
                else:
                    st["last_state"], st["same"] = state_name, 0
            return "floor"

        if phase == "shop":
            if not maze.shop(st["exchange"]):
                spending = getattr(maze, "shop_spending", None)
                if spending and spending.pending is not None:
                    return "failed"
                return self._fail(st, "商店完成后未确认退出")
            return "wrap"

        if phase == "wrap":
            texts = game.ocr(dismiss_popups=True)
            if not (game.has(texts, "探索准备", "探索开始区域") or game.on_main_page(texts)):
                return self._fail(st, "未回到迷宫主页，不能累计完成次数")
            st["done"] += 1
            st["fails"] = 0
            log.inf(f"已回到迷宫主页（累计完成 {st['done']} 次）")
            return "start"

        return "failed"

    def _fail(self, st, why: str, *, restart: bool = False) -> str:
        """本轮没走通：恢复后继续下一轮（累计 5 次才收手）。"""
        log = LOG.tagged(TAG)
        st["fails"] += 1
        log.wrn(f"{why}（累计失败 {st['fails']} 次）→ 恢复后继续")
        if st.get("maze") is not None:
            st["maze"].reset_loading()
        game = st["game"]
        try:
            if not recover_task(game, timeout=150, force_restart=restart, allow_maze=True):
                return "failed"
            if st["fails"] < MAX_FAILS:
                st["last_state"], st["same"] = None, 0
                texts = game.ocr(dismiss_popups=True)
                if game.has(texts, *FLOOR_MARKERS) or optional_event(texts):
                    return "floor"
        except StopRequested:
            raise
        except Exception as exc:
            log.err(f"恢复异常：{exc!r}")
            return "failed"
        return "failed" if st["fails"] >= MAX_FAILS else "start"

    def _finish(self, context: Context, st) -> None:
        st["phase"] = "done"
        state.set_maze_active(False)
        try:
            context.override_next("Maze_Task", ["Task_ReturnHome"])
        except Exception as exc:
            LOG.dbg(TAG, f"结束节点覆盖失败（不影响结果）：{exc!r}")
        LOG.tagged(TAG).inf(f"本次迷宫任务结束，共完成 {st['done']} 次")

    # ---------------------------------------------------------------- 入口
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        cfg = parse_cfg(argv)
        task_id = int(getattr(argv.task_detail, "task_id", 0) or 0)
        st = MAZE_STATE

        # Maa 每次回调都会重建 Context，上次缓存的 controller 句柄已失效
        game = Device(context)

        if st.get("task_id") != task_id:
            if not self._init(context, cfg, task_id, game):
                st["phase"] = "failed"
                state.set_maze_active(False)
                return False
            state.set_maze_active(True)
            st["maze"].shop_spending = spend_record(context, argv, "maze_shop")
        elif st.get("phase") == "done":
            # 结束节点没能切断自循环（override_next 失败）时不要重开一轮
            state.set_maze_active(False)
            return True
        elif st.get("phase") == "failed":
            state.set_maze_active(False)
            return False
        else:
            st["game"] = game
            if st.get("maze") is not None:
                st["maze"].g = game
                st["maze"].team_setup = self._make_team_setup(context, game, st.get("team", "default"))

        try:
            phase = self._tick(st)
        except StopRequested:
            request_stop("迷宫动作内检测到停止")
            st["phase"] = "done"
            self._finish(context, st)
            raise
        except CaptureError:
            phase = self._fail(st, "截图失败，检查模拟器连接")
        except Exception as exc:
            LOG.tagged(TAG).err(f"分段异常：{exc!r}")
            phase = "failed"

        st["phase"] = phase
        state.set_maze_active(phase not in (None, "idle", "done", "failed"))
        if phase == "failed":
            from ..home import return_home
            LOG.tagged(TAG).err(f"迷宫未完成：成功 {st['done']} 次，不能报告任务成功")
            if st["maze"].shop_spending.pending is None:
                return_home(game)
            if hasattr(context, "override_pipeline"):
                context.override_pipeline({"Maze_Task": {"on_error": []}})
            return False
        if phase == "done":
            self._finish(context, st)
        return True
