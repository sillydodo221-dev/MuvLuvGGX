"""Stage D (D1-D3) tests: unified version, release manifests, GUI integrity/repair, and pinned dependencies."""

import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import package_release
import prepare_windows
from app import cli
from muv import __version__, env
from muv.local_assets import OCR_FILES


def _make_fake_gui_archive(path: Path, *, version: str = "v2.16.6", omit: set[str] | None = None) -> str:
    omit = omit or set()
    ver_num = version.lstrip("v")
    entries = {
        "MFAAvalonia/MFAAvalonia.exe": f"MZ-EXE-{version}".encode(),
        "MFAAvalonia/MFAAvalonia.dll": f"DLL-{version}".encode(),
        "MFAAvalonia/libloader.dll": b"LOADER-DLL",
        "MFAAvalonia/MFAAvalonia.deps.json": json.dumps({
            "runtimeTarget": {"name": ".NETCoreApp,Version=v10.0"},
            "targets": {".NETCoreApp,Version=v10.0": {f"MFAAvalonia/{ver_num}": {}}},
        }).encode("utf-8"),
        "MFAAvalonia/MFAAvalonia.runtimeconfig.json": json.dumps({
            "runtimeOptions": {"tfm": "net10.0"},
        }).encode("utf-8"),
        "MFAAvalonia/libs/Avalonia.dll": b"AVALONIA",
        "MFAAvalonia/runtimes/win-x64/native/MaaFramework.dll": b"MAA",
        "MFAAvalonia/runtimes/win-x64/native/onnxruntime_maa.dll": b"ONNX",
        "MFAAvalonia/LICENSE": b"GPL-3.0",
    }
    with ZipFile(path, "w") as zf:
        for rel, content in entries.items():
            short = rel.split("/", 1)[1]
            if short in omit:
                continue
            zf.writestr(rel, content)
    return hashlib.sha256(path.read_bytes()).hexdigest()


class StageD1VersionAndPackagingTests(unittest.TestCase):
    def test_single_version_source_is_consistent_across_interface_cli_and_readme(self):
        from muv import _FALLBACK_VERSION

        iface = env.read_json(ROOT / "interface.json")
        version = iface["version"]
        self.assertEqual(__version__, version)
        self.assertEqual(_FALLBACK_VERSION, version)
        self.assertIn(f"v{version}", iface["title"])
        self.assertIn(f"v{version}", cli.build_parser().description)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"v{version}", readme)
        self.assertIn(f"MuvLuvGGX-v{version}-windows-x64.zip", readme)
        self.assertNotIn("仍待验证", readme)

    def test_source_and_windows_packages_include_required_files_and_exclude_private_or_runtime_files(self):
        with TemporaryDirectory() as tmp:
            src_zip = Path(tmp) / f"MuvLuvGGX-v{__version__}-source.zip"
            win_zip = Path(tmp) / f"MuvLuvGGX-v{__version__}-windows-x64.zip"

            src_count = package_release.package(ROOT, src_zip, windows=False)
            self.assertGreater(src_count, 50)

            with ZipFile(src_zip) as zf:
                src_names = set(zf.namelist())
            for must in (
                "main.py", "interface.json", "requirements.txt", "启动助手.bat",
                "src/muv/local_assets.py", "tools/prepare_windows.py", "tools/setup_resources.py",
                "config/settings.example.json", "config/config.template.json",
                "appsettings.example.json",
                "LICENSE", "THIRD_PARTY.md", "LICENSE-MaaFramework.md",
                "LICENSE-GPL-3.0.txt", "LICENSE-PaddleOCR.txt", "LICENSE-MaaCommonAssets.txt",
            ):
                self.assertIn(must, src_names)
            for forbidden_prefix in (
                "resource/data/", "config/settings.json", "config/instances/",
                "appsettings.json", "logs/", "screen/", "debug/", "tests/fixtures/",
                "resource/image/", "resource/model/ocr/", "libs/", "runtimes/",
            ):
                self.assertFalse(
                    any(n == forbidden_prefix or n.startswith(forbidden_prefix) for n in src_names),
                    f"source 包不应包含 {forbidden_prefix}",
                )
            self.assertFalse(any(n.endswith((".exe", ".dll")) for n in src_names))

            # 若本机已具备校验过的 OCR 模型，同时校验 windows 包
            if all((ROOT / "resource/model/ocr" / f).is_file() for f in OCR_FILES):
                win_count = package_release.package(ROOT, win_zip, windows=True)
                self.assertEqual(win_count, src_count + len(OCR_FILES))
                with ZipFile(win_zip) as zf:
                    win_names = set(zf.namelist())
                for ocr_file in OCR_FILES:
                    self.assertIn(f"resource/model/ocr/{ocr_file}", win_names)
                self.assertFalse(any(n.startswith("resource/image/") for n in win_names))
                self.assertFalse(any(n.startswith("tests/fixtures/") for n in win_names))
                self.assertFalse(any(n.endswith((".exe", ".dll")) for n in win_names))


class StageD2GuiIntegrityAndRepairTests(unittest.TestCase):
    def test_damaged_installations_are_never_skipped_and_legacy_launcher_is_unified(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "official.zip"
            digest = _make_fake_gui_archive(archive)

            # 1) 仅剩 EXE → 校验失败，不跳过
            (root / "MFAAvalonia.exe").write_bytes(b"EXE-ONLY")
            ok, problems = prepare_windows.inspect_gui(root, expected_digest=digest)
            self.assertFalse(ok)
            self.assertIsNone(prepare_windows.select_launcher(root, expected_digest=digest))
            self.assertTrue(any("MFAAvalonia.dll" in p for p in problems))

            # 2) 完整安装后，模拟删除必要 DLL → 校验失败
            launcher = prepare_windows.install_gui(archive, root, expected_digest=digest)
            self.assertEqual(launcher, root / "MFAAvalonia.exe")
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest)[0])
            (root / "libloader.dll").unlink()
            ok, problems = prepare_windows.inspect_gui(root, expected_digest=digest)
            self.assertFalse(ok)
            self.assertTrue(any("libloader.dll" in p for p in problems))

            # 2b) 仅删除 runtimes/ 内单个关键 DLL（同目录仍留有其它 DLL）也必须被清单核验检出
            prepare_windows.install_gui(archive, root, expected_digest=digest)
            (root / "runtimes" / "win-x64" / "native" / "MaaFramework.dll").unlink()
            ok, problems = prepare_windows.inspect_gui(root, expected_digest=digest)
            self.assertFalse(ok)
            self.assertTrue(any("MaaFramework.dll" in p for p in problems))

            # 3) 再次安装即可完成修复
            prepare_windows.install_gui(archive, root, expected_digest=digest)
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest)[0])

            # 4) 旧版启动器 MuvLuvGGX.exe 并存时，统一选择官方 MFAAvalonia.exe
            (root / "MuvLuvGGX.exe").write_bytes(b"LEGACY-EXE")
            self.assertEqual(
                prepare_windows.select_launcher(root, expected_digest=digest),
                root / "MFAAvalonia.exe",
            )
            # 只有旧版启动器没有官方 MFAAvalonia.exe → 判定不完整
            (root / "MFAAvalonia.exe").unlink()
            self.assertIsNone(prepare_windows.select_launcher(root, expected_digest=digest))

    def test_bad_digest_and_interrupted_extraction_or_swap_preserve_working_version(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            good_v1 = root / "v1.zip"
            digest_v1 = _make_fake_gui_archive(good_v1, version="v2.16.6")
            prepare_windows.install_gui(good_v1, root, expected_digest=digest_v1)
            orig_exe = (root / "MFAAvalonia.exe").read_bytes()

            # 1) 归档 SHA-256 校验失败：拒绝安装并保留原可用版本
            bad_zip = root / "bad.zip"
            bad_zip.write_bytes(b"corrupted-zip")
            with self.assertRaises(ValueError):
                prepare_windows.install_gui(bad_zip, root, expected_digest=digest_v1)
            self.assertEqual((root / "MFAAvalonia.exe").read_bytes(), orig_exe)
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest_v1)[0])

            # 2) 临时目录解包阶段中断（缺 DLL 或抛异常）：原版本完全不动
            incomplete_zip = root / "incomplete.zip"
            inc_digest = _make_fake_gui_archive(incomplete_zip, omit={"MFAAvalonia.dll"})
            with self.assertRaises(ValueError):
                prepare_windows.install_gui(incomplete_zip, root, expected_digest=inc_digest)
            self.assertEqual((root / "MFAAvalonia.exe").read_bytes(), orig_exe)
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest_v1)[0])

            def abort_stage(_stage):
                raise OSError("simulated disk full during extraction")

            with self.assertRaises(OSError):
                prepare_windows.install_gui(good_v1, root, expected_digest=digest_v1, _after_stage_hook=abort_stage)
            self.assertEqual((root / "MFAAvalonia.exe").read_bytes(), orig_exe)
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest_v1)[0])

            # 3) 切换阶段中途失败：自动回滚并保留旧可用版本
            moved = {"n": 0}

            def abort_swap(_name):
                moved["n"] += 1
                if moved["n"] == 2:
                    raise OSError("simulated interruption during swap")

            with self.assertRaises(OSError):
                prepare_windows.install_gui(good_v1, root, expected_digest=digest_v1, _swap_hook=abort_swap)
            self.assertEqual((root / "MFAAvalonia.exe").read_bytes(), orig_exe)
            self.assertTrue(prepare_windows.inspect_gui(root, expected_digest=digest_v1)[0])

    def test_inspect_gui_detects_version_from_core_dll_without_manifest(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "official.zip"
            digest = _make_fake_gui_archive(archive, version="v2.16.6")
            prepare_windows.install_gui(archive, root, expected_digest=digest)
            (root / prepare_windows.GUI_MANIFEST).unlink()
            # 官方 MFAAvalonia.deps.json 只写 1.0.0 / 2.14.0，MFAAvalonia.dll 不含版本号，实际 v2.16.6 存在 MFAAvalonia.Core.dll 中
            (root / "MFAAvalonia.dll").write_bytes(b"DLL-1.0.0")
            (root / "MFAAvalonia.deps.json").write_text(json.dumps({
                "runtimeTarget": {"name": ".NETCoreApp,Version=v10.0"},
                "targets": {".NETCoreApp,Version=v10.0": {"MFAAvalonia/1.0.0": {}, "MFAAvalonia.Core/2.14.0": {}}},
            }), encoding="utf-8")
            core_dll = root / "libs" / "MFAAvalonia.Core.dll"
            core_dll.write_bytes(b"HEADER" + "v2.16.6".encode("utf-16le") + b"TAIL")
            self.assertEqual(prepare_windows.inspect_gui(root, expected_digest=digest), (True, []))

            core_dll.write_bytes(b"HEADER" + "v2.15.0".encode("utf-16le") + b"TAIL")
            ok, problems = prepare_windows.inspect_gui(root, expected_digest=digest)
            self.assertFalse(ok)
            self.assertTrue(any("v2.16.6" in p for p in problems))

    def test_launcher_bat_check_is_strictly_read_only_without_venv(self):
        import shutil

        if os.name != "nt":
            self.skipTest("Windows batch launcher check only runs on Windows")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(ROOT / "启动助手.bat", root / "启动助手.bat")
            for rel in (
                "tools/prepare_windows.py",
                "tools/setup_resources.py",
                "src/muv/__init__.py",
                "src/muv/env.py",
                "src/muv/local_assets.py",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)

            proc = subprocess.run(
                ["cmd", "/c", "启动助手.bat", "--check"],
                cwd=str(root),
                capture_output=True,
                timeout=30,
            )
            out = proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 1)
            self.assertFalse((root / ".venv").exists(), "--check 绝不能创建 .venv")
            self.assertNotIn("Collecting ", out)
            self.assertIn("GUI 完整性检查", out)


class StageD3PinnedDependenciesTests(unittest.TestCase):
    def test_requirements_pins_exact_versions_and_launcher_script_syncs_checks(self):
        lines = [
            line.strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        pinned = {}
        for line in lines:
            self.assertIn("==", line, f"依赖必须使用精确锁定版本：{line}")
            pkg, ver = line.split("==", 1)
            pinned[pkg.lower()] = ver
        self.assertEqual(set(pinned.keys()), {"maafw", "numpy", "pillow"})

        bat = (ROOT / "启动助手.bat").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("requirements.txt", bat)
        self.assertIn("--repair", bat)
        self.assertIn("--print-launcher", bat)
        self.assertIn("(3, 12)", bat)
        self.assertIn("Python 3.12", readme)
        self.assertIn('.venv\\Scripts\\python.exe tools\\prepare_windows.py --print-launcher', bat)

    def test_configure_agent_python_binds_venv_for_direct_exe_launch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            iface = root / "interface.json"
            sample = (
                '{\n'
                '    // keep comment\n'
                '    "agent": {\n'
                '        "child_exec": "python",\n'
                '        "child_args": ["agent/main.py"]\n'
                '    }\n'
                '}\n'
            )
            iface.write_text(sample, encoding="utf-8")

            # 没有 .venv 时不改动 interface.json
            self.assertFalse(prepare_windows.configure_agent_python(root))
            self.assertEqual(iface.read_text(encoding="utf-8"), sample)

            # 创建 .venv 后自动绑定到 {PROJECT_DIR}/.venv/Scripts/python.exe 且保留注释
            venv_py = root / ".venv" / "Scripts" / "python.exe"
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_bytes(b"PY")

            self.assertTrue(prepare_windows.configure_agent_python(root))
            updated = iface.read_text(encoding="utf-8")
            self.assertIn("// keep comment", updated)
            parsed = json.loads(env._strip_jsonc(updated))
            self.assertEqual(parsed["agent"]["child_exec"], prepare_windows.AGENT_VENV_EXEC)
            # 幂等：再次调用不再重写
            self.assertFalse(prepare_windows.configure_agent_python(root))

    def test_agent_main_reexecs_into_venv_when_started_by_system_python(self):
        import importlib.util
        from unittest.mock import Mock, patch

        spec = importlib.util.spec_from_file_location("agent_main_mod", ROOT / "agent" / "main.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            venv_py = fake_root / ".venv" / "Scripts" / "python.exe"
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_bytes(b"PY")

            mock_run = Mock(return_value=Mock(returncode=0))
            with (
                patch.object(mod, "ROOT", fake_root),
                patch.object(mod.subprocess, "run", mock_run),
                patch.dict("os.environ", {}, clear=False),
                patch.object(mod.sys, "argv", ["agent/main.py", "sock123"]),
            ):
                import os
                os.environ.pop("MUV_AGENT_REEXEC", None)
                with self.assertRaises(SystemExit) as ctx:
                    mod._ensure_venv_python()
                self.assertEqual(ctx.exception.code, 0)
                mock_run.assert_called_once()
                cmd = mock_run.call_args.args[0]
                self.assertEqual(cmd[0], str(venv_py))
                self.assertEqual(cmd[-1], "sock123")
                passed_env = mock_run.call_args.kwargs["env"]
                self.assertEqual(passed_env["MUV_AGENT_REEXEC"], "1")
                self.assertEqual(passed_env["PYTHONUTF8"], "1")

    def test_portable_leaves_hotkeys_and_encrypted_webhook_fields_unset(self):
        settings = json.loads((ROOT / "appsettings.example.json").read_text(encoding="utf-8"))
        self.assertFalse({"ShowGui", "LinkStart"} & settings.keys())
        cfg = json.loads((ROOT / "config/config.template.json").read_text(encoding="utf-8"))
        # MFA 2.16.6 attempts to decrypt plaintext defaults when these keys are absent.
        for key in ("ExternalNotificationCustomWebhookContentType",
                    "ExternalNotificationCustomWebhookPayloadTemplate"):
            self.assertEqual(cfg[key], "")

    def test_crop_without_tk_explains_box_and_accepts_coordinates(self):
        from unittest.mock import patch
        import setup_resources
        from PIL import Image

        with TemporaryDirectory() as tmp, patch.dict(sys.modules, {"tkinter": None}), \
                patch.object(setup_resources, "RESOURCE", Path(tmp)):
            screenshot = Path(tmp) / "screen.png"
            Image.new("RGB", (1280, 720)).save(screenshot)
            name = "home_dig_cart.png"
            with self.assertRaisesRegex(ValueError, "--box X Y W H"):
                setup_resources.crop_template(name, screenshot, None)
            self.assertTrue(setup_resources.crop_template(name, screenshot, [940, 490, 80, 80]))
            with Image.open(Path(tmp) / "image" / name) as template:
                self.assertEqual(template.size, (80, 80))

    def test_portable_announcement_matches_launcher_and_daily_tasks(self):
        import build_portable

        name = "resource/announcement/使用须知.md"
        self.assertIn(name, build_portable.PORTABLE_STATIC_FILES)
        notice = (ROOT / name).read_text(encoding="utf-8")
        self.assertIn(build_portable.PORTABLE_EXE_NAME, notice)
        self.assertNotIn("启动助手.bat", notice)
        self.assertRegex(notice, "压制战.*学园约会.*迷宫探索.*战术演习.*每日一键领取")

    def test_portable_includes_diagnostics_and_preserves_existing_directory(self):
        import build_portable

        for name in ("main.py", "tools/selftest.py", "tools/setup_resources.py"):
            self.assertIn(name, build_portable.PORTABLE_STATIC_FILES)
            self.assertTrue((ROOT / name).is_file())
        with TemporaryDirectory() as tmp:
            marker = Path(tmp) / "settings.json"
            marker.write_text("{}", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                build_portable.build_portable(stage_dir=Path(tmp))
            self.assertEqual(marker.read_text(encoding="utf-8"), "{}")
            stage = Path(tmp) / "stage"
            (stage / "__pycache__").mkdir(parents=True)
            (stage / "__pycache__" / "local.pyc").write_bytes(b"local")
            (stage / "main.py").write_bytes(b"")
            archive = Path(tmp) / "portable.zip"
            build_portable.zip_directory(stage, archive)
            with ZipFile(archive) as zf:
                self.assertEqual(zf.namelist(), ["main.py"])

    def test_portable_builder_renames_exe_binds_embedded_python_and_agent_prefers_it(self):
        import importlib.util
        import build_portable

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "official.zip"
            digest = _make_fake_gui_archive(archive)

            # 1) install_portable_gui 将官方 MFAAvalonia.exe 重命名为 Muv-Luv.exe
            exe = build_portable.install_portable_gui(archive, root, expected_digest=digest)
            self.assertEqual(exe, root / "Muv-Luv.exe")
            self.assertTrue(exe.is_file())
            self.assertFalse((root / "MFAAvalonia.exe").exists())
            self.assertTrue((root / "MFAAvalonia.dll").is_file())

            # 2) configure_portable_interface 绑定 {PROJECT_DIR}/python/python.exe 与 -u
            iface = root / "interface.json"
            iface.write_text(
                '{\n'
                '    // keep comment\n'
                '    "agent": {\n'
                '        "child_exec": "python",\n'
                '        "child_args": ["agent/main.py"]\n'
                '    }\n'
                '}\n',
                encoding="utf-8",
            )
            build_portable.configure_portable_interface(iface)
            parsed = json.loads(env._strip_jsonc(iface.read_text(encoding="utf-8")))
            self.assertEqual(parsed["agent"]["child_exec"], "{PROJECT_DIR}/python/python.exe")
            self.assertEqual(parsed["agent"]["child_args"], ["-u", "agent/main.py"])

            # 3) agent/main.py 优先发现内置 python/python.exe（高于 .venv）
            spec = importlib.util.spec_from_file_location("agent_main_portable", ROOT / "agent" / "main.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            embedded = root / "python" / "python.exe"
            embedded.parent.mkdir(parents=True, exist_ok=True)
            embedded.write_bytes(b"PY")
            venv_py = root / ".venv" / "Scripts" / "python.exe"
            venv_py.parent.mkdir(parents=True, exist_ok=True)
            venv_py.write_bytes(b"VENV")
            self.assertEqual(mod._venv_python(root), embedded)


class PortableRuntimeTests(unittest.TestCase):
    def test_shared_runtime_requires_every_dll_to_match_and_is_relocatable(self):
        import build_portable

        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "stage"
            bin_dir = root / "python/Lib/site-packages/maa/bin"
            native = root / "runtimes/win-x64/native"
            plugin = root / "plugins/win-x64/MaaPluginDemo.dll"
            for directory in (bin_dir / "plugins", native, plugin.parent):
                directory.mkdir(parents=True)
            for directory in (bin_dir, native):
                (directory / "MaaFramework.dll").write_bytes(b"maa")
            (bin_dir / "plugins" / plugin.name).write_bytes(b"demo")
            for data in (None, b"xxxx"):
                if data is not None:
                    plugin.write_bytes(data)
                self.assertFalse(build_portable.share_maa_runtime(root))
                self.assertTrue((bin_dir / "MaaFramework.dll").is_file())
                self.assertFalse((root / "python/sitecustomize.py").exists())
            plugin.write_bytes(b"demo")
            self.assertTrue(build_portable.share_maa_runtime(root))
            self.assertFalse(bin_dir.exists())
            moved = root.rename(Path(tmp) / "解压 目录")
            hook = moved / "python/sitecustomize.py"
            from unittest.mock import patch
            import runpy
            with patch.dict(os.environ, MAAFW_BINARY_PATH="old"):
                runpy.run_path(str(hook))
                self.assertEqual(Path(os.environ["MAAFW_BINARY_PATH"]), moved.resolve() / "runtimes/win-x64/native")

    def test_numpy_pruning_keeps_runtime_and_updates_manifest(self):
        import build_portable

        with TemporaryDirectory() as tmp:
            site = Path(tmp)
            keep = ("numpy/testing/__init__.py", "numpy/_core/_multiarray_umath.pyd",
                    "numpy-2.dist-info/licenses/LICENSE", "other/tests/example.py", "bin/other.exe")
            remove = ("numpy/tests/test_public.py", "numpy/_core/tests/data/sample.npy", "bin/f2py.exe")
            for name in keep + remove:
                path = site / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            record = site / "numpy-2.dist-info/RECORD"
            record.write_text("numpy/testing/__init__.py,,\nnumpy/tests/test_public.py,,\n../../bin/f2py.exe,,\n",
                              encoding="utf-8")
            build_portable.trim_numpy(site)
            self.assertEqual(record.read_text(encoding="utf-8"), "numpy/testing/__init__.py,,\n")
            self.assertEqual({p.relative_to(site).as_posix() for p in site.rglob("*") if p.is_file() and p != record},
                             set(keep))

    def test_cli_utf8_with_legacy_redirect_encoding(self):
        for args, rc, expected in [
            (["--help"], 0, "列出支持的任务与当前设备"),
            (["--未知参数"], 2, "--未知参数"),
        ]:
            with self.subTest(args=args):
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "main.py"), *args],
                    env={**os.environ, "PYTHONIOENCODING": "gbk"},
                    capture_output=True, timeout=30,
                )
                self.assertEqual(proc.returncode, rc)
                self.assertIn(expected, (proc.stderr if rc else proc.stdout).decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
