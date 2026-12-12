"""任务会话封装：连接设备 → 加载资源 → 拉起 Agent → 跑任务。

前端（GUI / CLI）只跟这个类打交道。日志全部走 :class:`muv.log.Logger`，
并额外注册两个 Maa 事件监听，把「每进一个节点 / 每次识别 / 每次动作」
都翻译成 MAA 风格的日志行，前端日志框直接显示。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from muv import __version__, adb as adbmod, env
from muv.local_assets import missing_template_overrides, setup_message
from muv.log import LOG
from muv.log import Logger

TAG = "Session"
CREATE_NO_WINDOW = 0x08000000


@dataclass
class TaskSpec:
    """一个待执行任务。"""

    entry: str
    label: str
    override: Optional[dict[str, Any]] = None


@dataclass
class TaskResult:
    entry: str
    label: str
    ok: bool
    seconds: float
    nodes: list[str] = field(default_factory=list)
    error: str = ""
    recovery_failed: bool = False

    def summary(self) -> str:
        tail = f"，节点 {self.nodes[-3:]}" if self.nodes else ""
        if self.error:
            tail += f"，{self.error}"
        return f"{self.label}（{self.entry}）{'成功' if self.ok else '失败'}，用时 {self.seconds:.1f}s{tail}"


@dataclass
class DeviceEntry:
    """设备列表项（前端下拉框用）。"""

    name: str
    adb_path: str
    address: str
    screencap_methods: int = 0
    input_methods: int = 0
    config: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.name} · {self.address}"

    def capture_method(self) -> int:
        """仅在框架明确识别到 MuMu 插件时沿用专用截图，其余设备使用 ADB PNG。"""
        from maa.define import MaaAdbScreencapMethodEnum as Method

        extras = self.config.get("extras")
        mumu = extras.get("mumu") if isinstance(extras, dict) else None
        if (isinstance(mumu, dict) and mumu.get("enable") is True
                and self.screencap_methods & Method.EmulatorExtras):
            return Method.EmulatorExtras
        return Method.Encode


class _TaskerSink:
    """任务级事件 → MAA 风格日志。"""

    def __init__(self) -> None:
        from maa.event_sink import NotificationType
        from maa.tasker import TaskerEventSink

        class Sink(TaskerEventSink):
            def on_tasker_task(self, tasker, noti_type, detail) -> None:  # noqa: ANN001
                entry = getattr(detail, "entry", "?")
                name = noti_type.name if hasattr(noti_type, "name") else str(noti_type)
                if noti_type == NotificationType.Starting:
                    LOG.inf(TAG, f"任务开始：{entry}")
                elif noti_type == NotificationType.Succeeded:
                    LOG.inf(TAG, f"任务完成：{entry}")
                elif noti_type == NotificationType.Failed:
                    LOG.err(TAG, f"任务失败：{entry}")
                else:
                    LOG.dbg(TAG, f"任务事件 {name}: {entry}")

        self.sink = Sink()


class _ContextSink:
    """节点级事件 → MAA 风格日志（每一步可见）。"""

    def __init__(self) -> None:
        from maa.context import ContextEventSink
        from maa.event_sink import NotificationType

        class Sink(ContextEventSink):
            def on_node_pipeline_node(self, context, noti_type, detail) -> None:  # noqa: ANN001
                if noti_type == NotificationType.Starting:
                    LOG.dbg("Pipeline", f"进入节点 {detail.name}")

            def on_node_recognition(self, context, noti_type, detail) -> None:  # noqa: ANN001
                name = getattr(detail, "name", "?")
                if noti_type == NotificationType.Succeeded:
                    LOG.inf("Reco", f"识别命中 {name}")
                elif noti_type == NotificationType.Failed:
                    LOG.dbg("Reco", f"识别未命中 {name}")
                elif noti_type == NotificationType.Starting:
                    LOG.trc("Reco", f"开始识别 {name}")

            def on_node_action(self, context, noti_type, detail) -> None:  # noqa: ANN001
                name = getattr(detail, "name", "?")
                if noti_type == NotificationType.Succeeded:
                    LOG.inf("Action", f"动作完成 {name}")
                elif noti_type == NotificationType.Failed:
                    LOG.wrn("Action", f"动作失败 {name}")

            def on_node_next_list(self, context, noti_type, detail) -> None:  # noqa: ANN001
                if noti_type != NotificationType.Starting:
                    return
                names = []
                for item in getattr(detail, "next_list", []) or []:
                    names.append(getattr(item, "name", str(item)))
                if names:
                    LOG.dbg("Next", f"{detail.name} 候选 → {names}")

        self.sink = Sink()


class Assistant:
    """一次会话（连接 + 资源 + Agent + 任务器）。"""

    def __init__(self, logger: Optional[Logger] = None, *, global_dry_run: Optional[bool] = None) -> None:
        self.log = logger or LOG
        self.controller = None
        self.resource = None
        self.tasker = None
        self.agent = None
        self.agent_proc: Optional[subprocess.Popen] = None
        self.stopping = False
        self.connected = False
        self.device: Optional[DeviceEntry] = None
        self._sinks: list[Any] = []
        self._submit_lock = threading.Lock()
        self.recover_mode = "restart"
        self.global_dry_run = env.global_dry_run() if global_dry_run is None else bool(global_dry_run)

    # ---------------------------------------------------------------- 设备
    @staticmethod
    def list_devices(specified_adb: str = "") -> list[DeviceEntry]:
        """MAA 同款设备扫描（Toolkit），失败时退回本项目自己的 ADB 探测。"""
        from maa.toolkit import Toolkit

        Toolkit.init_option(str(env.ROOT))
        out: list[DeviceEntry] = []
        try:
            for device in Toolkit.find_adb_devices(specified_adb or None):
                out.append(DeviceEntry(
                    name=device.name,
                    adb_path=str(device.adb_path),
                    address=device.address,
                    screencap_methods=int(device.screencap_methods),
                    input_methods=int(device.input_methods),
                    config=dict(device.config or {}),
                ))
        except Exception as exc:
            LOG.wrn(TAG, f"Maa 设备扫描失败：{exc!r}")
        if specified_adb:
            fixed_path = os.path.normcase(os.path.abspath(specified_adb))
            out = [d for d in out if os.path.normcase(os.path.abspath(d.adb_path)) == fixed_path]
        out = [d for d in out if adbmod.device_online(d.adb_path, d.address)]
        if out or (specified_adb and not Path(specified_adb).is_file()):
            return out

        probe = adbmod.discover(specified_adb)
        for device in probe.devices:
            if device.state != "device":
                continue
            out.append(DeviceEntry(
                name=device.emulator or device.model or "ADB 设备",
                adb_path=str(probe.adb or ""),
                address=device.serial,
            ))
        return out

    @classmethod
    def select_device(cls, adb_path: str = "", target: str = "") -> DeviceEntry:
        settings = env.Settings.load()
        target = target.strip() or settings.serial.strip()
        devices = cls.list_devices(adb_path.strip() or settings.adb_path)
        if target:
            exact = [d for d in devices if d.address == target]
            matches = exact or [d for d in devices if d.name == target]
        else:
            matches = devices
        unique = {(os.path.normcase(os.path.abspath(d.adb_path)), d.address): d for d in matches}
        if len(unique) != 1:
            reason = "有多台匹配设备，请指定完整 ADB 序列号" if unique else "指定的设备不在线" if target else "没有在线设备"
            raise ValueError(reason)
        return next(iter(unique.values()))

    # ---------------------------------------------------------------- 连接
    def connect(self, device: DeviceEntry, *, dry_run_frames: Optional[Callable[[], Any]] = None) -> bool:
        if setup_error := setup_message(env.RESOURCE_DIR):
            self.log.err(TAG, setup_error)
            return False
        from maa.controller import AdbController
        from maa.resource import Resource
        from maa.tasker import Tasker
        from maa.toolkit import Toolkit

        Toolkit.init_option(str(env.ROOT))
        self.device = device
        if self.global_dry_run:
            from muv.dry_run import DryRunController

            self.log.wrn(
                TAG,
                f"[global-dry-run] 已启用全局预演隔离控制器（目标 {device.address}，"
                "真实设备点击/滑动/输入/启动/重启均为 0）",
            )
            self.controller = DryRunController(
                frame_provider=dry_run_frames,
                serial=device.address or "dry-run",
                adb_path=device.adb_path or "dry-run-adb",
            )
        else:
            self.log.inf(TAG, f"连接设备：{device.name}（{device.address}），ADB={device.adb_path}")
            kwargs: dict[str, Any] = {}
            shared_agent = env.ROOT / "libs/MaaAgentBinary"
            if (env.ROOT / "Muv-Luv.exe").is_file() and shared_agent.is_dir():
                kwargs["agent_path"] = str(shared_agent)
            method = device.capture_method()
            kwargs["screencap_methods"] = method
            self.log.inf(TAG, f"ADB 截图方式：{method.name}")
            if device.input_methods:
                kwargs["input_methods"] = device.input_methods
            if device.config:
                kwargs["config"] = device.config

            self.controller = AdbController(
                adb_path=device.adb_path,
                address=device.address,
                **kwargs,
            )
        self.controller.post_connection().wait()
        if not self.controller.connected or not self._bound_controller():
            self.log.err(TAG, "控制器连接失败：检查模拟器是否启动、ADB 地址是否正确")
            return False
        self.log.inf(TAG, "控制器已连接")

        self.resource = Resource()
        self.resource.post_bundle(str(env.RESOURCE_DIR)).wait()
        if not self.resource.loaded:
            self.log.err(TAG, f"资源加载失败：{env.RESOURCE_DIR}")
            return False
        if template_overrides := missing_template_overrides(env.RESOURCE_DIR):
            self.resource.override_pipeline(template_overrides)
        self.log.inf(TAG, "资源已加载")

        if not self._start_agent():
            return False

        self.tasker = Tasker()
        self.tasker.bind(self.resource, self.controller)
        if not self.tasker.inited:
            self.log.err(TAG, "Tasker 初始化失败")
            return False
        self.log.inf(TAG, "任务执行器就绪")

        # MAA 原版日志：框架自己写 debug/maa.log，出错帧也存下来
        env.ensure_dirs()
        try:
            self.tasker.set_log_dir(env.LOG_DIR)
            self.tasker.set_save_on_error(True)
        except Exception as exc:
            self.log.wrn(TAG, f"设置日志目录失败：{exc!r}")

        self._install_sinks()
        self.connected = True
        return True

    def _bound_controller(self) -> bool:
        if self.device is None:
            return False
        path, serial = adbmod.controller_binding(self.controller)
        return bool(path and serial == self.device.address
                    and os.path.normcase(os.path.abspath(path))
                    == os.path.normcase(os.path.abspath(self.device.adb_path)))

    def _start_agent(self) -> bool:
        from maa.agent_client import AgentClient

        client = AgentClient()
        identifier = client.identifier
        if not identifier:
            self.log.err(TAG, "AgentClient 未能创建连接标识")
            return False
        if not client.bind(self.resource):
            self.log.err(TAG, "Agent 绑定资源失败")
            return False

        cmd = [sys.executable, str(env.AGENT_ENTRY), identifier]
        stderr_path = env.LOG_DIR / "agent_stderr.log"
        stderr_fh = None
        try:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_fh = stderr_path.open("w", encoding="utf-8", errors="replace")
        except OSError:
            stderr_fh = None
        agent_env = {**os.environ, "MAA_MUV_RECOVERY_MODE": self.recover_mode}
        if self.global_dry_run:
            agent_env["MAA_MUV_GLOBAL_DRY_RUN"] = "1"
        try:
            self.agent_proc = subprocess.Popen(
                cmd,
                cwd=str(env.ROOT),
                stdout=subprocess.DEVNULL,
                stderr=stderr_fh if stderr_fh is not None else subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                env=agent_env,
            )
        finally:
            if stderr_fh is not None:
                stderr_fh.close()
        client.set_timeout(15000)
        ok = client.connect()
        client.set_timeout(-1)
        if not ok:
            self._kill_agent()
            detail = ""
            try:
                if stderr_path.is_file():
                    detail = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass
            if detail:
                self.log.err(TAG, f"Agent 进程连接失败（agent/main.py）：\n{detail[-1000:]}")
            else:
                self.log.err(TAG, "Agent 进程连接失败（agent/main.py）")
            return False
        self.agent = client
        self.log.inf(TAG, f"Agent 已就绪：{list(client.custom_action_list)}")
        return True

    def _install_sinks(self) -> None:
        try:
            tasker_sink = _TaskerSink().sink
            self.tasker.add_sink(tasker_sink)
            self._sinks.append(tasker_sink)
            context_sink = _ContextSink().sink
            self.tasker.add_context_sink(context_sink)
            self._sinks.append(context_sink)
            self.log.inf(TAG, "已注册 Maa 事件监听（任务 / 识别 / 动作 / 候选）")
        except Exception as exc:
            self.log.wrn(TAG, f"事件监听注册失败（日志会少一些细节）：{exc!r}")

    # ---------------------------------------------------------------- 任务
    def _run_one(self, spec: TaskSpec) -> TaskResult:
        started = time.time()
        result = TaskResult(spec.entry, spec.label, False, 0.0)
        try:
            with self._submit_lock:
                if self.stopping or (self.device is not None and not self._bound_controller()):
                    result.error = "任务已停止或控制器与绑定设备不符"
                    self.stopping = True
                    return result
                job = self.tasker.post_task(spec.entry, spec.override)
            job.wait()
            detail = job.get()
            result.ok = bool(getattr(job, "succeeded", False))
            nodes = detail.nodes if detail else []
            result.nodes = [n.name for n in nodes]
            failed_recoveries = [
                n.name for n in nodes
                if (n.name.startswith("Resume_") or n.name == "Recover_RestartApp")
                and getattr(getattr(n, "action", None), "success", None) is False
            ]
            result.recovery_failed = bool(failed_recoveries)
            if result.recovery_failed:
                result.ok = False
                result.error = f"流水线恢复失败（{', '.join(failed_recoveries)}）"
            if spec.entry == "Game_Launch" and not any(
                n.name == "Launch_IdentityVerified" and getattr(n, "completed", False) for n in nodes
            ):
                result.ok = False
                result.error = "启动流程未完成身份校验"
        except Exception as exc:
            result.error = repr(exc)
            self.log.err(TAG, f"任务异常：{spec.entry} → {exc!r}")
        result.seconds = time.time() - started
        return result

    def ensure_connection(self) -> bool:
        """设备掉线后重新连上：先本地 adb connect，再让控制器重连一次。"""
        if self.global_dry_run:
            return not self.stopping
        device = self.device
        if device is None or self.stopping or not self._bound_controller():
            return False
        self.log.wrn(TAG, f"尝试重新连接设备 {device.address}")
        adbmod.connect(Path(device.adb_path), device.address)
        if self.stopping or not adbmod.device_online(device.adb_path, device.address):
            return False
        try:
            self.controller.post_connection().wait()
        except Exception as exc:
            self.log.err(TAG, f"控制器重连异常：{exc!r}")
            return False
        ok = bool(getattr(self.controller, "connected", False) and self._bound_controller())
        self.log.inf(TAG, "设备已重新连接" if ok else "设备仍未连上")
        return ok

    def recover(self, mode: str = "restart", timeout: float = 180.0) -> bool:
        """跑一次 Game_Recover：拉起模拟器 / 拉起游戏 / 必要时重启 → 回主界面。"""
        self.log.wrn(TAG, f"执行故障恢复（mode={mode}）")
        if self.stopping or (self.device is not None and not self._bound_controller()):
            return False
        if not getattr(self.controller, "connected", False) and not self.ensure_connection():
            return False
        try:
            with self._submit_lock:
                if self.stopping:
                    return False
                effective_mode = "wait" if self.recover_mode == "wait" else mode
                job = self.tasker.post_task("Game_Recover", {
                    "Game_Recover": {"custom_action_param": {"mode": effective_mode, "timeout": timeout}},
                })
            job.wait()
            ok = bool(getattr(job, "succeeded", False))
            self.log.inf(TAG, f"故障恢复{'成功' if ok else '失败'}")
            return ok
        except Exception as exc:
            self.log.err(TAG, f"故障恢复异常：{exc!r}")
            return False

    def run_tasks(self, tasks: Iterable[TaskSpec],
                  on_result: Optional[Callable[[TaskResult], None]] = None,
                  auto_recover: bool = True,
                  max_retries: int = 2) -> list[TaskResult]:
        """按顺序执行任务；单个任务失败会自动恢复后重试（默认最多 2 次）。

        这条重试是「最基础的兜底」：断网 / 闪退 / 卡死 / 被切走后，
        先跑 Game_Recover 把环境拉回来，再重跑同一个任务入口。
        """
        results: list[TaskResult] = []
        halt_queue = False
        for spec in tasks:
            if self.stopping:
                self.log.wrn(TAG, "已收到停止请求，剩余任务不再执行")
                break
            attempt = 0
            spec = TaskSpec(spec.entry, spec.label, {
                **(spec.override or {}),
                "Task_Operation": {"custom_action_param": {"id": uuid4().hex}},
            })
            while True:
                self.log.inf(TAG, f"▶ 开始任务：{spec.label}（{spec.entry}）"
                                  + (f" 第 {attempt + 1} 次尝试" if attempt else ""))
                result = self._run_one(spec)
                if result.ok:
                    self.log.inf(TAG, f"✔ 完成：{spec.label}（{result.seconds:.1f}s）")
                    break
                self.log.err(TAG, f"✘ 失败：{spec.label}（{result.seconds:.1f}s）"
                                  + (f" 节点={result.nodes}" if result.nodes else ""))
                if result.recovery_failed or spec.entry in ("Game_Launch", "Game_Recover"):
                    halt_queue = True
                    break
                if not auto_recover or self.stopping or attempt >= max_retries:
                    break
                attempt += 1
                self.log.wrn(TAG, f"任务失败 → 自动恢复并重试（第 {attempt}/{max_retries} 次）")
                if not self.recover(mode=self.recover_mode) or self.stopping:
                    original = result.error or f"故障节点 {result.nodes}"
                    result.error = f"{original}；" + ("恢复期间收到停止请求" if self.stopping else "恢复失败")
                    self.log.err(TAG, result.error)
                    halt_queue = True
                    break
            results.append(result)
            if on_result:
                on_result(result)
            if halt_queue:
                break
        self.log.inf(TAG, "—— 全部任务结束 ——" if results else "—— 没有执行任何任务 ——")
        return results

    # ---------------------------------------------------------------- 停止 / 收尾
    def stop(self) -> None:
        with self._submit_lock:
            self.stopping = True
        self.log.wrn(TAG, "已请求停止…")
        for tk in (self.tasker, getattr(self, "_aux_tasker", None)):
            if tk is None:
                continue
            try:
                tk.post_stop()
            except Exception as exc:
                self.log.wrn(TAG, f"post_stop 失败：{exc!r}")

    def _kill_agent(self) -> None:
        try:
            if self.agent:
                self.agent.disconnect()
        except Exception:
            pass
        try:
            if self.agent_proc:
                self.agent_proc.terminate()
                try:
                    self.agent_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.agent_proc.kill()
                    self.agent_proc.wait(timeout=3)
        except Exception:
            pass
        self.agent_proc = None
        self.agent = None

    def shutdown(self) -> None:
        self._kill_agent()
        self._sinks.clear()
        self.connected = False
        self.log.inf(TAG, "会话已关闭")

    # ---------------------------------------------------------------- 便捷入口
    def preview(self, entry: str, override: Optional[dict] = None) -> bool:
        """只识别不动作（自检用）。

        把该节点临时覆盖成 `DoNothing` 且清空 `next` / `on_error`，
        于是任务只会对当前画面做一次识别，命中即视为「环境 + 资源 + 识别链路」正常，
        不会点击、不会跳转、不会消耗游戏内资源。
        """
        patch: dict[str, Any] = {"action": "DoNothing", "next": [], "on_error": []}
        if override:
            patch.update(override)
        try:
            job = self.tasker.post_task(entry, {entry: patch})
            job.wait()
            detail = job.get()
            hit = bool(getattr(job, "succeeded", False))
            nodes = [n.name for n in detail.nodes] if detail else []
            self.log.inf(TAG, f"自检识别 {entry} → {'命中' if hit else '未命中'}"
                              + (f"（节点 {nodes}）" if nodes else ""))
            return hit
        except Exception as exc:
            self.log.err(TAG, f"自检识别异常 {entry}: {exc!r}")
            return False

    def capture_frame(self):
        """只截一帧画面（不触发点击、输入或重启）。"""
        if self.controller is None:
            return None
        job = self.controller.post_screencap().wait()
        if not getattr(job, "succeeded", False):
            return None
        return job.get()

    def ocr_sample(self, image) -> list[str]:
        """用当前已加载资源对已知样本图执行离线 OCR，不触碰真实设备。"""
        if self.resource is None:
            raise RuntimeError("资源尚未加载")
        from maa.tasker import Tasker
        from muv.dry_run import DryRunController

        ctrl = DryRunController(frame_provider=lambda: image, serial="selftest-ocr")
        if not ctrl.post_connection().wait().succeeded:
            raise RuntimeError("离线 OCR 模拟控制器初始化失败")
        tasker = Tasker()
        if not tasker.bind(self.resource, ctrl):
            raise RuntimeError("离线 OCR Tasker 绑定失败")
        self._aux_tasker = tasker
        try:
            job = tasker.post_task("_OCRScan", {
                "_OCRScan": {
                    "roi": [0, 0, int(image.shape[1]), int(image.shape[0])],
                    "action": "DoNothing",
                    "next": [],
                    "on_error": [],
                },
            })
            job.wait()
            detail = job.get()
        finally:
            self._aux_tasker = None
        texts: list[str] = []
        for node in (detail.nodes if detail else []):
            reco = getattr(node, "recognition", None)
            if reco is None:
                continue
            for item in getattr(reco, "all_results", None) or ():
                val = getattr(item, "text", None)
                if val:
                    texts.append(str(val))
            best = getattr(reco, "best_result", None)
            if best is not None and not texts:
                val = getattr(best, "text", None)
                if val:
                    texts.append(str(val))
        return texts

    def check_agent(self) -> tuple[bool, str]:
        """执行一次无点击的 Agent 自定义动作调用，确认 IPC 与动作链路可用。"""
        if self.agent is None:
            return False, "Agent 未连接"
        actions = list(getattr(self.agent, "custom_action_list", ()) or ())
        if "TaskSettings" not in actions:
            return False, f"Agent 缺少基础动作 TaskSettings（已注册 {len(actions)} 个）"
        job = self.tasker.post_task("Task_Operation", {
            "Task_Operation": {"next": [], "on_error": [], "custom_action_param": {"id": "selftest-probe"}},
        })
        job.wait()
        if not getattr(job, "succeeded", False):
            return False, "Agent 无点击动作 Task_Operation 执行失败"
        return True, f"已注册 {len(actions)} 个动作，无点击探针通过"
