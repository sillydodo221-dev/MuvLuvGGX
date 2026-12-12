"""自定义动作注册表。

所有动作类都通过 :func:`busy_action` 注册，它做三件事：

1. 注册到 MaaFramework 的 AgentServer；
2. 进入 / 退出时维护「忙」计数（后台巡视靠它判断该不该动手）；
3. 统一处理停止：动作内部抛出的 :class:`StopRequested` 会被吞成 False 返回，
   框架收到 False 后可以结束当前动作。
"""

from __future__ import annotations

from typing import Callable, Type

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from .. import state, stop
from ..log import LOG

TAG = "Action"

REGISTERED: dict[str, Type[CustomAction]] = {}


def busy_action(name: str) -> Callable[[Type[CustomAction]], Type[CustomAction]]:
    def deco(cls: Type[CustomAction]) -> Type[CustomAction]:
        original = cls.run

        def run(self, context, argv):  # noqa: ANN001 - Maa 的签名固定
            state.busy_enter()
            previous = stop.context()
            stop.bind_context(context)
            try:
                stop.begin_task(argv.task_detail.task_id)
                stop.check_stop()
                pending = state.get("identity_pending")
                if pending is not None and pending != argv.task_detail.task_id and name != "LaunchCheck":
                    LOG.err(TAG, f"启动身份尚未确认，阻止 {name}")
                    return False
                if state.get("recovery_failed") and name not in ("LaunchCheck", "GameRecover"):
                    LOG.err(TAG, f"上一次恢复失败，阻止 {name}")
                    return False
                return original(self, context, argv)
            except stop.StopRequested:
                LOG.wrn(TAG, f"「{name}」收到停止请求，立即中止")
                return False
            except Exception as exc:
                # 异常必须往上抛：框架把它记成节点 Failed，才会走节点的 on_error
                # 去启动 Resume_* 恢复链。吞掉异常等于「卡死了也不恢复」。
                LOG.err(TAG, f"「{name}」异常退出：{exc!r}")
                raise
            finally:
                stop.bind_context(previous)
                state.busy_exit()

        cls.run = run
        cls.action_name = name                            # type: ignore[attr-defined]
        REGISTERED[name] = cls
        return AgentServer.custom_action(name)(cls)

    return deco


def register_all() -> list[str]:
    """导入所有动作模块（import 即注册），返回已注册动作名。"""
    from . import (  # noqa: F401
        region,
        daily,
        date,
        dig,
        enhance,
        exercise,
        group,
        guard,
        maze_run,
        recover_actions,
        quest,
        sim,
        story,
        team,
    )

    LOG.inf(TAG, f"已注册自定义动作：{sorted(REGISTERED)}")
    return sorted(REGISTERED)
