"""项目根目录：薄入口（命令行）。

真正的实现在 `src/app/cli.py`，这里只保证 `python main.py ...` 依然可用。

    python main.py
    python main.py daily rank
    python main.py maze --loop 3 --area 50 --hp 30
    python main.py --list
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from app.cli import main  # noqa: E402

if __name__ == "__main__":
    from muv.env import configure_stdio_utf8

    configure_stdio_utf8()
    sys.exit(main())
