"""Standalone architecture & dependency boundary checker (G01)."""

from __future__ import annotations

import argparse
import ast
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_IMPORT_ROOTS = frozenset({"maa", "maafw", "muv", "app", "agent"})
FORBIDDEN_STRING_MARKERS = (
    "interface.json",
    "resource/pipeline",
    "resource\\pipeline",
    "agent/main.py",
    "agent\\main.py",
    "MaaFramework.dll",
)


def _scan_python_file(path: Path, rel: str, *, check_string_markers: bool) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError) as exc:
        return [{"file": rel, "line": 0, "code": "parse_error", "detail": str(exc)}]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_IMPORT_ROOTS:
                    violations.append(
                        {"file": rel, "line": node.lineno, "code": "forbidden_import", "detail": alias.name}
                    )
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in FORBIDDEN_IMPORT_ROOTS:
                violations.append(
                    {"file": rel, "line": node.lineno, "code": "forbidden_import", "detail": node.module}
                )
        elif isinstance(node, ast.Call):
            func = node.func
            is_dyn = (
                (isinstance(func, ast.Name) and func.id == "__import__")
                or (isinstance(func, ast.Attribute) and func.attr == "import_module")
            )
            if is_dyn and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                target = node.args[0].value
                if target.split(".", 1)[0] in FORBIDDEN_IMPORT_ROOTS:
                    violations.append(
                        {"file": rel, "line": node.lineno, "code": "forbidden_dynamic_import", "detail": target}
                    )

    if check_string_markers:
        # Collect docstring Constant nodes so prose mentions don't trigger false positives
        docstring_nodes: set[int] = set()
        for parent in ast.walk(tree):
            if isinstance(parent, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if (
                    parent.body
                    and isinstance(parent.body[0], ast.Expr)
                    and isinstance(parent.body[0].value, ast.Constant)
                    and isinstance(parent.body[0].value.value, str)
                ):
                    docstring_nodes.add(id(parent.body[0].value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstring_nodes:
                for marker in FORBIDDEN_STRING_MARKERS:
                    if marker in node.value:
                        violations.append(
                            {"file": rel, "line": getattr(node, "lineno", 0), "code": "forbidden_legacy_reference", "detail": marker}
                        )
    return violations


def scan_tree(src_dir: Path, tests_dir: Path | None = None) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    if src_dir.is_dir():
        for p in sorted(src_dir.rglob("*.py")):
            rel = p.relative_to(src_dir).as_posix()
            violations.extend(_scan_python_file(p, f"src/{rel}", check_string_markers=True))
    if tests_dir is not None and tests_dir.is_dir():
        for p in sorted(tests_dir.rglob("*.py")):
            rel = p.relative_to(tests_dir).as_posix()
            # Tests may assert literal legacy strings (e.g. interface.json spy), so check imports strictly
            violations.extend(_scan_python_file(p, f"tests/{rel}", check_string_markers=False))
    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="Check standalone boundary and run tests")
    parser.add_argument("--skip-tests", action="store_true")
    args = parser.parse_args()

    src_dir = ROOT / "src" / "standalone"
    tests_dir = ROOT / "tests" / "standalone"
    violations = scan_tree(src_dir, tests_dir)
    if violations:
        print(f"FAIL: found {len(violations)} standalone boundary violation(s):", file=sys.stderr)
        for v in violations:
            print(f"  {v['file']}:{v['line']} [{v['code']}] {v['detail']}", file=sys.stderr)
        return 1

    print(f"OK: boundary scan clean ({src_dir}, {tests_dir})")
    if args.skip_tests:
        return 0

    proc = subprocess.run(
        [sys.executable, "-I", "-m", "unittest", "discover", "-s", str(tests_dir), "-p", "test_*.py"],
        cwd=str(ROOT),
    )
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
