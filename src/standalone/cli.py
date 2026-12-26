"""Standalone CLI entry point (standard library only at import time)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from . import PACKAGE_NAME, __version__

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE_ERROR = 2
EXIT_INTERRUPTED = 130


class _CLIParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # pragma: no cover - standard argparse behavior
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE_ERROR)


def build_parser() -> argparse.ArgumentParser:
    parser = _CLIParser(
        prog="python -m standalone",
        description=f"{PACKAGE_NAME} v{__version__} — 独立执行框架命令行（无 Maa 依赖）",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="输出独立框架版本号并退出",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    p_catalog = sub.add_parser("catalog", help="输出独立任务目录")
    p_catalog.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_validate = sub.add_parser("validate", help="校验并冻结执行计划")
    p_validate.add_argument("--plan", required=True, help="计划 JSON 文件路径")
    p_validate.add_argument(
        "--insert-launch",
        action="store_true",
        help="全部校验通过后，若队首不是 launch 且非单独 recover，则插入启动项",
    )
    p_validate.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_replay = sub.add_parser("replay", help="执行离线多帧回放用例")
    p_replay.add_argument("--case", required=True, dest="case_ref", help="回放用例名或 JSON 文件路径")
    p_replay.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_run = sub.add_parser("run", help="执行冻结计划队列（使用真实任务注册表）")
    p_run.add_argument("--plan", required=True, help="计划 JSON 文件路径")
    p_run.add_argument("--scenario", default="", help="可选：覆盖计划中的回放场景 JSON")
    p_run.add_argument("--resource-dir", default="", help="可选：OCR 与模板 resource 目录")
    p_run.add_argument("--db", default="", help="可选：实跑账本 SQLite 文件路径")
    p_run.add_argument("--capture-mode", default="auto", choices=("auto", "mumu_ipc", "adb_raw", "adb_png"), help="截图通道")
    p_run.add_argument("--vm-index", type=int, default=0, help="MuMu 实例编号")
    p_run.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_env = sub.add_parser("env-check", help="检查当前运行时可选组件与 WebView2 状态")
    p_env.add_argument("--resource-dir", default="", help="可选：待校验的 OCR 模型所在 resource 目录")
    p_env.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    p_doctor = sub.add_parser("doctor", help="执行独立版离线自检与只读设备观察")
    doctor_mode = p_doctor.add_mutually_exclusive_group()
    doctor_mode.add_argument("--offline", action="store_true", help="仅执行离线自检（默认）")
    doctor_mode.add_argument("--observe", action="store_true", help="离线自检 + 只读 adb devices 观察")
    p_doctor.add_argument("--resource-dir", default="", help="OCR 模型所在 resource 目录")
    p_doctor.add_argument("--db", default="", help="可选：账本文件路径（用于可写性与完整性检查）")
    p_doctor.add_argument("--adb", default="", help="可选：指定 adb.exe 路径")
    p_doctor.add_argument("--serial", default="", help="可选：观察时关注的目标设备序列号")
    p_doctor.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    sub.add_parser("worker", help="启动本地 JSONL 工作进程（供 Studio 连接）")
    sub.add_parser("studio", help="启动独立 Liquid Glass 桌面工作台")

    p_pending = sub.add_parser("pending", help="查看或人工处置待核实账本记录")
    pending_sub = p_pending.add_subparsers(dest="pending_cmd", required=True)
    p_plist = pending_sub.add_parser("list", help="列出待核实记录")
    p_plist.add_argument("--db", default="", help="可选：账本文件路径")
    p_plist.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")
    p_pres = pending_sub.add_parser("resolve", help="人工处置单条待核实记录（不自动续跑）")
    p_pres.add_argument("--id", required=True, dest="operation_id", help="operation_id")
    p_pres.add_argument("--status", required=True, choices=("CONFIRMED", "REJECTED"), help="处置结果")
    p_pres.add_argument("--reason", required=True, help="处置原因")
    p_pres.add_argument("--evidence", required=True, help="证据引用（不可为空或占位符）")
    p_pres.add_argument("--expected-version", type=int, default=None, help="期望的记录版本号（CAS 防并发覆盖）")
    p_pres.add_argument("--operator", default="cli_manual", help="操作者标识")
    p_pres.add_argument("--lock-path", default="", help="可选：跨进程写锁文件路径")
    p_pres.add_argument("--db", default="", help="可选：账本文件路径")
    p_pres.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出")

    return parser


def _cmd_catalog(args: argparse.Namespace) -> int:
    from .games.ggx.catalog import GGX_CATALOG

    if args.as_json:
        print(json.dumps(GGX_CATALOG.to_dict(), ensure_ascii=False, indent=2))
        return EXIT_OK

    print(f"Game: {GGX_CATALOG.game_id} (catalog v{GGX_CATALOG.version})")
    print(f"Tasks ({len(GGX_CATALOG.tasks)}):")
    for task in GGX_CATALOG.tasks:
        label = GGX_CATALOG.text(task.label_key)
        flags = []
        if task.is_recovery:
            flags.append("recovery")
        if task.beta:
            flags.append("beta")
        flags.append("live=disabled" if not task.live_enabled else "live=enabled")
        print(f"  - {task.key:10s} {label} ({', '.join(flags)})")
    print(f"Legacy options mapped: {len(GGX_CATALOG.legacy_option_map)}")
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    from .contracts import PlanValidationError
    from .games.ggx.catalog import GGX_CATALOG
    from .plan import validate_and_freeze

    plan_path = Path(args.plan)
    if not plan_path.is_file():
        msg = f"计划文件不存在：{plan_path}"
        if args.as_json:
            print(json.dumps({"ok": False, "issues": [{"path": "plan", "code": "file_not_found", "message": msg}]}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR

    try:
        raw = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"计划文件无法解析为 JSON：{exc}"
        if args.as_json:
            print(json.dumps({"ok": False, "issues": [{"path": "plan", "code": "invalid_json", "message": msg}]}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR

    try:
        frozen = validate_and_freeze(raw, catalog=GGX_CATALOG, insert_launch=args.insert_launch)
    except PlanValidationError as exc:
        if args.as_json:
            payload = {
                "ok": False,
                "issues": [issue.to_dict() for issue in exc.issues],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_USAGE_ERROR

    if args.as_json:
        print(frozen.to_json(indent=2))
    else:
        print(f"OK digest={frozen.digest}")
        print(f"mode={frozen.mode} queue={len(frozen.queue)}")
        for item in frozen.queue:
            tag = " [auto]" if item.auto_inserted else ""
            print(f"  - {item.item_id}: {item.task}{tag} {json.dumps(item.params_dict(), ensure_ascii=False)}")
    return EXIT_OK


def _resolve_case_path(case_ref: str) -> Path | None:
    from importlib import resources

    direct = Path(case_ref)
    if direct.is_file():
        return direct
    if direct.suffix != ".json":
        with_ext = Path(f"{case_ref}.json")
        if with_ext.is_file():
            return with_ext
    # Search relative to cwd / source tree
    candidates = [
        Path.cwd() / "tests" / "standalone" / "cases" / case_ref,
        Path.cwd() / "tests" / "standalone" / "cases" / f"{case_ref}.json",
        Path(__file__).resolve().parents[2] / "tests" / "standalone" / "cases" / case_ref,
        Path(__file__).resolve().parents[2] / "tests" / "standalone" / "cases" / f"{case_ref}.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    # Fallback to builtin cases bundled inside the wheel
    try:
        builtin_dir = resources.files("standalone").joinpath("builtin_cases")
        for fname in (case_ref, f"{case_ref}.json" if not case_ref.endswith(".json") else case_ref):
            res = builtin_dir.joinpath(fname)
            if res.is_file():
                return Path(str(res))
    except (ModuleNotFoundError, FileNotFoundError, TypeError):
        pass
    return None


def _cmd_replay(args: argparse.Namespace) -> int:
    # Route HOME-01..HOME-05 to the dedicated return_home state-machine replay runner
    normalized_ref = args.case_ref.removesuffix(".json").upper()
    if normalized_ref in {"HOME-01", "HOME-02", "HOME-03", "HOME-04", "HOME-05"}:
        from .games.ggx.pages.return_home import run_builtin_home_case

        result = run_builtin_home_case(normalized_ref)
        if args.as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(
                f"case={result['case_id']} ok={result['ok']} status={result['status']} "
                f"writes={result['writes']} reason={result['reason']}"
            )
            for err in result.get("failures", ()):
                print(f"  FAIL: {err}", file=sys.stderr)
        return EXIT_OK if result["ok"] else EXIT_FAILED

    from .adapters.replay import ReplayError, load_case, run_replay_case

    case_path = _resolve_case_path(args.case_ref)
    if case_path is None:
        msg = f"找不到回放用例：{args.case_ref}"
        if args.as_json:
            print(json.dumps({"ok": False, "error": "case_not_found", "message": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR

    try:
        case = load_case(case_path)
    except (OSError, json.JSONDecodeError, ReplayError, ValueError) as exc:
        msg = f"回放用例解析失败：{exc}"
        if args.as_json:
            print(json.dumps({"ok": False, "error": "invalid_case", "message": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR

    result = run_replay_case(case, base_dir=case_path.parent)
    if args.as_json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(
            f"case={result.case_id} ok={result.ok} status={result.status.value} "
            f"expected={result.expected_status.value} reason={result.reason} "
            f"actions={len(result.actions)} elapsed_ms={result.elapsed_ms}"
        )
        for err in result.failures:
            print(f"  FAIL: {err}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_FAILED


def _cmd_env_check(args: argparse.Namespace) -> int:
    from .env_probe import probe_environment

    resource_dir = Path(args.resource_dir) if args.resource_dir else None
    report = probe_environment(resource_dir=resource_dir)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Python: {report['python']['version']} ({report['python']['executable']})")
        wv2 = report["webview2"]
        print(f"WebView2: {'OK ' + wv2['version'] if wv2['available'] else 'MISSING - ' + wv2['guidance']}")
        print("Optional packages:")
        for name, info in report["packages"].items():
            ver = info.get("version") or "not installed"
            print(f"  - {name:24s} {ver}")
        if report["ocr_assets"] is not None:
            ocr = report["ocr_assets"]
            print(f"OCR assets: ok={ocr['ok']} dir={ocr['resource_dir']}")
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import run_doctor_observe, run_doctor_offline

    res_dir = Path(args.resource_dir) if args.resource_dir else None
    db_path = Path(args.db) if args.db else None
    if args.observe:
        report = run_doctor_observe(
            resource_dir=res_dir,
            ledger_path=db_path,
            adb_path=args.adb,
            serial=args.serial,
        )
    else:
        report = run_doctor_offline(
            resource_dir=res_dir,
            ledger_path=db_path,
        )

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Doctor ({report['mode']}): ok={report['ok']}")
        checks = report["checks"]
        wv2 = checks["python_webview2"]["webview2"]
        print(f"  - Python {checks['python_webview2']['python_version']} / WebView2: {'OK ' + wv2['version'] if wv2['available'] else 'MISSING'}")
        print(f"  - OCR assets: ok={checks['ocr_assets']['ok']} dir={checks['ocr_assets']['resource_dir']}")
        print(f"  - Replays: ok={checks['replays']['ok']}")
        print(f"  - Worker IPC: ok={checks['worker_ipc']['ok']} elapsed_ms={checks['worker_ipc'].get('elapsed_ms', 0)}")
        print(f"  - Ledger: ok={checks['ledger']['ok']} path={checks['ledger']['path']}")
        if report["blocking_failures"]:
            print(f"  BLOCKING FAILURES: {', '.join(report['blocking_failures'])}", file=sys.stderr)
        if "observe" in report:
            obs = report["observe"]
            print(f"  - Observe (read-only): adb_found={obs['adb_found']} devices={obs['device_count']} online={obs['online_count']}")
    return EXIT_OK if report["ok"] else EXIT_FAILED


def _cmd_pending(args: argparse.Namespace) -> int:
    from .adapters.device_lock import WriterLockError
    from .adapters.ledger import CorruptLedgerError, LedgerConflictError, LedgerError, LedgerStore, default_ledger_path
    from .engine.reconcile import ReconciliationService

    db_path = Path(args.db) if args.db else default_ledger_path("live")
    try:
        if args.pending_cmd == "list":
            if not db_path.is_file():
                items: list[dict] = []
            else:
                with LedgerStore(db_path, mode="live", read_only=True) as store:
                    items = [r.to_dict() for r in store.list_pending()]
            if args.as_json:
                print(json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=False, indent=2))
            else:
                print(f"Pending operations: {len(items)}")
                for it in items:
                    print(f"  - {it['operation_id']} [{it['status']} v{it.get('version', 1)}] {it['task_kind']}:{it['target']} cost={it['expected_cost']} reason={it['reason']}")
            return EXIT_OK

        lock_path = Path(args.lock_path) if getattr(args, "lock_path", "") else None
        with LedgerStore(db_path, mode="live") as store:
            svc = ReconciliationService(store, lock_path=lock_path)
            out = svc.resolve_manual(
                args.operation_id,
                disposition=args.status,
                reason=args.reason,
                evidence=args.evidence,
                operator=getattr(args, "operator", "cli_manual"),
                expected_version=getattr(args, "expected_version", None),
            )
            if args.as_json:
                print(json.dumps({"ok": True, **out}, ensure_ascii=False, indent=2))
            else:
                rec = out["record"]
                print(f"Resolved {args.operation_id} -> {args.status} (v{rec.get('version', 1)}, auto_resume=False)")
            return EXIT_OK
    except (WriterLockError, LedgerConflictError) as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_FAILED
    except (CorruptLedgerError, LedgerError, ValueError) as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_USAGE_ERROR


def _cmd_run(args: argparse.Namespace) -> int:
    import uuid
    from .adapters.ledger import default_ledger_path
    from .contracts import PlanValidationError
    from .engine.runner import evaluate_run_ok
    from .engine.runtime import RuntimeExecutor
    from .engine.session import RunSession
    from .engine.steps import SystemMonotonicClock
    from .games.ggx.catalog import GGX_CATALOG
    from .plan import validate_and_freeze

    plan_path = Path(args.plan)
    if not plan_path.is_file():
        msg = f"计划文件不存在：{plan_path}"
        if args.as_json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR
    try:
        raw = json.loads(plan_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"计划文件无法解析：{exc}"
        if args.as_json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
        else:
            print(msg, file=sys.stderr)
        return EXIT_USAGE_ERROR
    if args.scenario:
        if str(raw.get("mode", "")) != "replay":
            msg = "--scenario 仅允许用于 replay 模式计划"
            if args.as_json:
                print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=2))
            else:
                print(msg, file=sys.stderr)
            return EXIT_USAGE_ERROR
        raw["case"] = str(args.scenario)
    try:
        frozen = validate_and_freeze(raw, catalog=GGX_CATALOG)
    except PlanValidationError as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(exc), "issues": [i.to_dict() for i in exc.issues]}, ensure_ascii=False, indent=2))
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_USAGE_ERROR

    run_id = f"cli_{uuid.uuid4().hex[:8]}"
    session = RunSession(run_id=run_id, plan=frozen, clock=SystemMonotonicClock())
    events: list[dict[str, object]] = []
    ledger_path = args.db or (str(default_ledger_path("live")) if frozen.mode == "live" else None)
    runtime_cfg = {
        "adb_path": (frozen.device.adb_path if frozen.device is not None else ""),
        "resource_dir": (args.resource_dir or None),
        "ledger_path": ledger_path,
        "capture_mode": args.capture_mode,
        "mumu_vm_index": args.vm_index,
    }
    executor = RuntimeExecutor(runtime_config=runtime_cfg)
    try:
        runner, meta = executor.build_runner(session, event_sink=lambda t, p: events.append({"type": t, **p}))
        results = runner.run(session)
    finally:
        executor.close()
    all_ok = evaluate_run_ok(results, frozen.mode)
    payload = {
        "ok": all_ok,
        "run_id": run_id,
        "mode": frozen.mode,
        "case": frozen.case,
        "source": meta.get("source", ""),
        "error": meta.get("error", ""),
        "summary": session.status_summary(),
        "results": [r.to_dict() for r in results],
        "event_count": len(events),
    }
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Run ok={all_ok} mode={frozen.mode} source={meta.get('source', '')} summary={session.status_summary()}")
        for r in results:
            print(f"  - {r.item_id} ({r.task}): {r.status.value} reason={r.reason} writes={r.writes}")
    return EXIT_OK if all_ok else EXIT_FAILED


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not getattr(stream, "isatty", lambda: True)():
            reconfig = getattr(stream, "reconfigure", None)
            if callable(reconfig):
                try:
                    reconfig(encoding="utf-8", errors="replace")
                except Exception:
                    pass


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.version:
            print(f"{PACKAGE_NAME} {__version__}")
            return EXIT_OK
        if args.command is None:
            parser.print_help()
            return EXIT_OK
        if args.command == "catalog":
            return _cmd_catalog(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "replay":
            return _cmd_replay(args)
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "env-check":
            return _cmd_env_check(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "worker":
            from .worker import WorkerServer

            return WorkerServer().serve()
        if args.command == "studio":
            from .studio.app import launch_studio

            return launch_studio()
        if args.command == "pending":
            return _cmd_pending(args)
        parser.error(f"未知子命令：{args.command}")
        return EXIT_USAGE_ERROR
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    raise SystemExit(main())
