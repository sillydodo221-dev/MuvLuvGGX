"""AgentServer 进程入口（由前端 / MFA 通过 socket_id 拉起）。

    python agent/main.py <socket_id>

职责：注册全部自定义动作 → 连回前端 → 常驻后台守护。
"""

from __future__ import annotations

import os
import sys

from . import env, log
from .actions import register_all
from .log import LOG

TAG = "Agent"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        print("Usage: python agent/main.py <socket_id>", file=sys.stderr)
        return 1

    socket_id = argv[-1]
    settings = env.Settings.load()
    env.ensure_dirs()
    # agent 单独一份日志文件：前端会 tail 它并转发到日志框，
    # 这样「后台守护 / 恢复 / 迷宫」的每一步在前端也能看到。
    log.setup(env.LOG_DIR, level=settings.log_level, echo=True, name="MuvLuvAgent")

    LOG.inf(TAG, f"启动 AgentServer（socket_id={socket_id}）")
    actions = register_all()

    from maa.agent.agent_server import AgentServer

    AgentServer.start_up(socket_id)
    LOG.inf(TAG, f"已连接前端，自定义动作 {len(actions)} 个：{actions}")

    try:
        from .actions.guard import GuardSink

        AgentServer.add_tasker_sink(GuardSink())
    except Exception as exc:            # 旧框架不转发事件也不影响守护线程
        LOG.wrn(TAG, f"任务事件监听注册失败（不影响主流程）：{exc!r}")

    from .actions.guard import Supervisor
    from .stop import FrontWatch
    from . import updater

    Supervisor().start()
    FrontWatch().start()
    if not os.getenv("MFA_INSTANCE_ID"):
        updater.check_async(settings=settings)

    AgentServer.join()
    LOG.wrn("Stop", "前端连接已断开 → agent 退出，所有 Maa 脚本结束")
    AgentServer.shut_down()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
