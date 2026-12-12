"""项目根目录：薄入口（Agent 进程）。

MaaFramework / MFAAvalonia 通过 `interface.json` 的 `agent.child_args`
拉起这个脚本，真正的实现在 `src/muv/server.py`。

    python agent/main.py <socket_id>
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _venv_python(root: Path) -> Path | None:
    candidates = (
        root / "python" / "python.exe",
        root / ".venv" / "Scripts" / "python.exe",
        root / ".venv" / "bin" / "python",
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def _ensure_venv_python() -> None:
    """若项目根存在便携 python/ 或 .venv 而当前是系统 Python，自动切到内置 Python。"""
    if os.environ.get("MUV_AGENT_REEXEC") == "1":
        return
    venv_py = _venv_python(ROOT)
    if venv_py is None:
        return
    try:
        current = os.path.normcase(os.path.abspath(sys.executable))
        target = os.path.normcase(os.path.abspath(str(venv_py)))
    except OSError:
        return
    if current == target:
        return
    env = os.environ.copy()
    env["MUV_AGENT_REEXEC"] = "1"
    env.setdefault("PYTHONUTF8", "1")
    proc = subprocess.run([str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]], env=env)
    sys.exit(proc.returncode)


if __name__ == "__main__":
    _ensure_venv_python()
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))

    from muv.env import configure_stdio_utf8
    from muv.local_assets import setup_message  # noqa: E402

    configure_stdio_utf8()
    if setup_error := setup_message(ROOT / "resource"):
        print(setup_error, file=sys.stderr)
        sys.exit(2)
    from muv.server import main

    sys.exit(main())
