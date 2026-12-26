"""Muv-Luv GG X independent execution framework (no MaaFramework dependency)."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
import tomllib

PACKAGE_NAME = "muv-standalone"
_FALLBACK_VERSION = "0.2.0a1"


def _load_version() -> str:
    try:
        return metadata.version(PACKAGE_NAME)
    except metadata.PackageNotFoundError:
        pass
    try:
        pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if pyproject.is_file():
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            ver = str(data.get("project", {}).get("version", "")).strip()
            if ver:
                return ver
    except Exception:
        pass
    return _FALLBACK_VERSION


__version__ = _load_version()

__all__ = ["PACKAGE_NAME", "__version__"]
