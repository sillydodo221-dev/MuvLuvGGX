"""恢复类自定义动作。

* `RecoverHome` / `ReturnHome`  普通任务用：先把迷宫彻底退出，再回主界面
* `GameRecover`   完整恢复（后台 Supervisor / 手动调试用）
* `ResumeTask`    任务途中被闪退 / 卡死 / 断线打断后的接管，恢复完 next 回任务入口
"""

from __future__ import annotations

from maa.context import Context
from maa.custom_action import CustomAction

from .. import env, state
from ..device import Device
from ..local_assets import missing_template_overrides
from ..log import LOG
from ..params import parse_cfg
from ..recover import recover_task
from ..home import return_home
from ..spending import operation_id, unknown_spend
from . import busy_action

TAG = "Recover"


@busy_action("TaskSettings")
class TaskSettings(CustomAction):
    """仅保存当前 Pipeline 的设置，使 Maa 保留自定义参数字段。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        return True


@busy_action("RecoverHome")
class RecoverHome(CustomAction):
    """普通任务用：先把迷宫探索彻底退出，再回到主界面。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        if hasattr(context, "override_pipeline"):
            if template_overrides := missing_template_overrides(env.RESOURCE_DIR):
                context.override_pipeline(template_overrides)
        game = Device(context)
        return return_home(game) and game.game_running()


@busy_action("ReturnHome")
class ReturnHome(RecoverHome):
    """所有任务的统一收尾，首页识别成功才能结束（与 RecoverHome 复用同一实现）。"""


@busy_action("DismissPopup")
class DismissPopup(CustomAction):
    """流水线的临时中断：处理礼包 / 升级 / 日常签到 / 跨日弹窗；遇到断线 / 连接超时 / 内部错误直接重启游戏。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        game = Device(context)
        image = game.shot()
        net = context.run_recognition("Popup_NetworkError", image)
        if net and net.hit:
            if redirect := _parent_resume_redirect(context, argv):
                parent_name, target, orig_next = redirect
                task_id = getattr(getattr(argv, "task_detail", None), "task_id", None)
                if task_id is not None:
                    while len(_SAVED_NEXT) >= _MAX_SAVED_NEXT:
                        _SAVED_NEXT.pop(next(iter(_SAVED_NEXT)), None)
                    _SAVED_NEXT[task_id] = (parent_name, orig_next)
                state.put("force_restart_next", True)
                LOG.wrn(TAG, f"任务途中检测到断线 / 连接超时 / 错误弹窗 → 转交 {target} 重启并恢复")
                return bool(context.override_next(parent_name, [target]))
            LOG.wrn(TAG, "任务途中检测到断线 / 连接超时 / 错误弹窗 → 直接重启游戏并恢复")
            return recover_task(game, timeout=180, force_restart=True)
        date_chg = context.run_recognition("Popup_DateChange", image)
        if date_chg and date_chg.hit:
            game.dismiss_popup(image)
            if redirect := _parent_resume_redirect(context, argv):
                parent_name, target, orig_next = redirect
                task_id = getattr(getattr(argv, "task_detail", None), "task_id", None)
                if task_id is not None:
                    while len(_SAVED_NEXT) >= _MAX_SAVED_NEXT:
                        _SAVED_NEXT.pop(next(iter(_SAVED_NEXT)), None)
                    _SAVED_NEXT[task_id] = (parent_name, orig_next)
                LOG.wrn(TAG, f"任务途中检测到跨日 / 日期更新弹窗 → 确认并转交 {target} 恢复")
                return bool(context.override_next(parent_name, [target]))
            LOG.wrn(TAG, "任务途中检测到跨日 / 日期更新弹窗 → 确认并恢复到可操作界面")
            return recover_task(game, timeout=180, allow_maze=state.is_maze_active())
        game.clear_popups(image)
        return True


@busy_action("SafeBack")
class SafeBack(CustomAction):
    """安全返回：仅在游戏确实位于前台时点击左上返回箭头，避免闪退到桌面后误点应用分身等图标。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        game = Device(context)
        if not game.game_running():
            LOG.wrn(TAG, "游戏不在前台，禁止点击左上返回（防止误触桌面图标）")
            return False
        game.back(0.9)
        return True


@busy_action("GameRecover")
class GameRecover(CustomAction):
    """完整恢复流程（前端已不提供任务入口，由 Supervisor / CLI 按需调用）。

    mode: restart（默认，允许重启游戏进程）/ wait（只重连不重启）
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        cfg = parse_cfg(argv)
        mode = str(cfg.get("mode", "restart") or "restart")
        timeout = float(cfg.get("timeout", 180) or 180)
        ok = recover_task(Device(context), mode=mode, timeout=timeout)
        state.put("recovery_failed", not ok)
        return ok


_SAVED_NEXT: dict[int, tuple[str, list[str]]] = {}
_MAX_SAVED_NEXT = 64


def _format_next_item(item) -> str:
    if isinstance(item, dict):
        prefix = ("[JumpBack]" if item.get("jump_back") else "") + ("[Anchor]" if item.get("anchor") else "")
        return f"{prefix}{item.get('name', '')}"
    return str(item)


def _parent_resume_redirect(context: Context, argv: CustomAction.RunArg) -> tuple[str, str, list[str]] | None:
    if not (hasattr(context, "get_node_data") and hasattr(context, "override_next")):
        return None
    nodes = getattr(getattr(argv, "task_detail", None), "nodes", None) or []
    cur_name = getattr(argv, "node_name", "")
    for node in reversed(nodes):
        parent_name = getattr(node, "name", "")
        if not parent_name or parent_name == cur_name:
            continue
        data = context.get_node_data(parent_name) or {}
        raw_next = data.get("next") or []
        if cur_name and not any(
            (item.get("name", "") if isinstance(item, dict) else str(item).split("]")[-1]) == cur_name
            for item in raw_next
        ):
            # Ignore completed [JumpBack] helpers (e.g. Popup_Close / Common_Back) to find the active node.
            continue
        on_error = [item.get("name", "") if isinstance(item, dict) else str(item) for item in data.get("on_error") or []]
        target = next((name for name in on_error if name.startswith("Resume_") or name == "Recover_RestartApp"), "")
        if not target:
            return None
        orig_next = [_format_next_item(item) for item in raw_next]
        return parent_name, target, orig_next
    return None


def _restore_parent_next(context: Context, argv: CustomAction.RunArg) -> None:
    task_id = getattr(getattr(argv, "task_detail", None), "task_id", None)
    if task_id is None:
        return
    saved = _SAVED_NEXT.pop(task_id, None)
    if saved and hasattr(context, "override_next"):
        parent_name, orig_next = saved
        context.override_next(parent_name, orig_next)


@busy_action("ResumeLaunch")
class ResumeLaunch(CustomAction):
    def run(self, context, argv):
        _restore_parent_next(context, argv)
        return recover_task(Device(context), timeout=180, force_restart=True)


RESUME_COUNT: dict[str, int] = {}
_MAX_RESUME_KEYS = 64


@busy_action("ResumeTask")
class ResumeTask(CustomAction):
    """闪退 / 卡死 / 断线 / 被切走后的接管：拉起模拟器 → 拉起游戏 → 回主界面。"""

    MAX_RESUME = 8

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        _restore_parent_next(context, argv)
        log = LOG.tagged("Resume")
        cfg = parse_cfg(argv)
        entry = str(cfg.get("entry", "") or "?")
        reconciled = {"Dig_Claim": ("dig",), "Sim_Run": ("sim",)}.get(entry, ())
        if unknown_spend(context, argv, ignore_kinds=reconciled):
            state.set_paused(True)
            state.put("recovery_failed", True)
            log.err(f"{entry} 有未确认的消费，暂停恢复重提")
            return False
        task_id = operation_id(context, argv)
        key = f"{task_id}:{entry}"
        RESUME_COUNT[key] = RESUME_COUNT.get(key, 0) + 1
        while len(RESUME_COUNT) > _MAX_RESUME_KEYS:
            RESUME_COUNT.pop(next(iter(RESUME_COUNT)), None)
        n = RESUME_COUNT[key]
        log.wrn(f"界面异常 → 接管恢复（第 {n} 次，entry={entry}）")
        if n > self.MAX_RESUME:
            log.err(f"{entry} 已连续恢复 {n} 次，放弃本任务")
            state.put("recovery_failed", True)
            return False

        force_restart = bool(state.get("force_restart_next", False))
        if force_restart:
            state.put("force_restart_next", False)
            log.wrn(f"{entry} 由真卡死触发 → 立即重启游戏恢复")
        ok = recover_task(Device(context), timeout=180, force_restart=force_restart)
        if not ok:
            state.set_paused(True)
            state.put("recovery_failed", True)
        log.inf(f"恢复成功，继续 {entry}" if ok else f"未恢复，结束 {entry}")
        return ok
