"""Boundary tests proving standalone has zero legacy or optional-dep imports."""

from __future__ import annotations

import contextlib
import importlib.abc
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

FORBIDDEN_ROOTS = frozenset(
    {
        "maa",
        "muv",
        "app",
        "agent",
        "cv2",
        "webview",
        "rapidocr",
        "onnxruntime",
        "openvino",
    }
)


class _BlockForbiddenImports(importlib.abc.MetaPathFinder):
    def __init__(self, blocked: set[str]) -> None:
        self.blocked = blocked
        self.attempts: list[str] = []

    def find_spec(self, fullname: str, path=None, target=None):
        root = fullname.split(".", 1)[0]
        if root in self.blocked:
            self.attempts.append(fullname)
            raise ModuleNotFoundError(f"Blocked by boundary test: {fullname}", name=fullname)
        return None


class BoundaryTests(unittest.TestCase):
    def test_base_cli_blocks_legacy_and_optional_imports(self) -> None:
        blocker = _BlockForbiddenImports(set(FORBIDDEN_ROOTS))
        saved_modules = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == "standalone" or k.startswith("standalone.") or k.split(".", 1)[0] in FORBIDDEN_ROOTS
        }
        sys.meta_path.insert(0, blocker)
        try:
            import standalone
            from standalone import cli

            self.assertEqual(standalone.__version__, "0.2.0a1")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli.main(["--version"])
            self.assertEqual(code, 0)
            self.assertIn("0.2.0a1", buf.getvalue())

            buf_help = io.StringIO()
            with contextlib.redirect_stdout(buf_help):
                code_help = cli.main([])
            self.assertEqual(code_help, 0)
            self.assertIn("catalog", buf_help.getvalue())
            self.assertIn("validate", buf_help.getvalue())
            self.assertIn("replay", buf_help.getvalue())

            self.assertEqual(blocker.attempts, [])
            for name in sys.modules:
                root = name.split(".", 1)[0]
                self.assertNotIn(root, FORBIDDEN_ROOTS, f"Unexpectedly imported {name}")
        finally:
            sys.meta_path.remove(blocker)
            for k in list(sys.modules):
                if k == "standalone" or k.startswith("standalone."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_modules)

    def test_standalone_never_reads_interface_json(self) -> None:
        orig_read_text = Path.read_text
        accessed: list[str] = []

        def spy_read_text(self_path: Path, *args, **kwargs):
            if self_path.name == "interface.json":
                accessed.append(str(self_path))
                raise AssertionError(f"standalone must not read {self_path}")
            return orig_read_text(self_path, *args, **kwargs)

        saved_modules = {
            k: sys.modules.pop(k)
            for k in list(sys.modules)
            if k == "standalone" or k.startswith("standalone.")
        }
        try:
            with patch.object(Path, "read_text", spy_read_text):
                import standalone
                from standalone import cli

                self.assertTrue(standalone.__version__)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["--version"]), 0)
                    self.assertEqual(cli.main(["catalog", "--json"]), 0)
        finally:
            for k in list(sys.modules):
                if k == "standalone" or k.startswith("standalone."):
                    sys.modules.pop(k, None)
            sys.modules.update(saved_modules)
        self.assertEqual(accessed, [])

    def test_isolated_subprocess_version_and_help(self) -> None:
        import os
        import subprocess
        import tempfile

        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        with tempfile.TemporaryDirectory() as td:
            # Verify python -I -m standalone works when standalone is installed (skip cleanly if editable source only)
            probe = subprocess.run(
                [sys.executable, "-I", "-c", "import importlib.util; raise SystemExit(0 if importlib.util.find_spec('standalone') else 3)"],
                cwd=td,
                env=env,
                capture_output=True,
                text=True,
            )
            if probe.returncode == 3:
                self.skipTest("muv-standalone not installed in current interpreter site-packages")
            for args in (["--version"], ["--help"]):
                proc = subprocess.run(
                    [sys.executable, "-I", "-m", "standalone", *args],
                    cwd=td,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("0.2.0a1", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
