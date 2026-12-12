"""MAA 风格日志。

格式与 MaaAssistantArknights 的 asst.log 保持一致，方便和 MAA 生态的日志对照：

    [2026-12-10 07:41:26.123][INF][Px1F40][Tx2A4C][Tasker] task start: Game_Launch

* 时间戳精确到毫秒
* 级别：TRC / DBG / INF / WRN / ERR
* Px = 进程号，Tx = 线程号（十六进制，与 MAA 相同）
* [Tag] = 模块标签，例如 [Tasker] / [Maze] / [Guard]

日志会同时写入 `logs/muv.log`（按天切分）并广播给注册的 sink，
前端日志框就是通过 sink 拿到每一行。
"""

from __future__ import annotations

import os
import sys
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, Iterable, Optional

LEVELS = {"TRC": 0, "DBG": 1, "INF": 2, "WRN": 3, "ERR": 4}
LEVEL_ALIASES = {
    "TRACE": "TRC",
    "DEBUG": "DBG",
    "INFO": "INF",
    "WARN": "WRN",
    "WARNING": "WRN",
    "ERROR": "ERR",
}

_PID = os.getpid()


def _thread_tag() -> str:
    return f"Tx{threading.get_ident() & 0xFFFF:X}"


@dataclass(frozen=True)
class Record:
    """一条日志记录（前端按字段着色，不再解析字符串）。"""

    time: datetime
    level: str
    pid: int
    thread: str
    tag: str
    message: str

    def line(self) -> str:
        stamp = f"{self.time:%Y-%m-%d %H:%M:%S.%f}"[:-3]      # 毫秒
        return (
            f"[{stamp}][{self.level}][Px{self.pid:X}][{self.thread}][{self.tag}] {self.message}"
        )


class Logger:
    """进程级日志器。线程安全，支持文件落盘 + 任意多个 sink 回调。"""

    def __init__(
        self,
        name: str = "MuvLuv",
        log_dir: Optional[Path] = None,
        level: str = "INF",
        echo: bool = True,
        keep: int = 2000,
    ) -> None:
        self.name = name
        norm = LEVEL_ALIASES.get(level.upper(), level.upper())
        self.level = LEVELS.get(norm, 2)
        self.echo = echo
        self._lock = threading.RLock()
        self._sinks: list[Callable[[Record], None]] = []
        self._history: Deque[Record] = deque(maxlen=keep)
        self._file: Optional[Path] = None
        self._fh = None
        if log_dir is not None:
            self.bind_file(log_dir)

    # ---------- 落盘 ----------
    def bind_file(self, log_dir: Path) -> None:
        log_dir = Path(log_dir)
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            self._file = log_dir / f"{self.name.lower()}.log"
            try:
                self._fh = self._file.open("a", encoding="utf-8")
            except OSError:
                self._fh = None

    def close(self) -> None:
        with self._lock:
            if self._fh:
                try:
                    self._fh.close()
                finally:
                    self._fh = None

    # ---------- sink ----------
    def add_sink(self, sink: Callable[[Record], None]) -> Callable[[], None]:
        """注册回调（前端日志框用）；返回注销函数。"""
        with self._lock:
            self._sinks.append(sink)

        def remove() -> None:
            with self._lock:
                if sink in self._sinks:
                    self._sinks.remove(sink)

        return remove

    def history(self) -> list[Record]:
        with self._lock:
            return list(self._history)

    # ---------- 写 ----------
    def set_level(self, level: str) -> None:
        norm = LEVEL_ALIASES.get(level.upper(), level.upper())
        with self._lock:
            self.level = LEVELS.get(norm, self.level)

    def log(self, level: str, tag: str, message: str) -> None:
        level = LEVEL_ALIASES.get(level.upper(), level.upper())
        if LEVELS.get(level, 2) < self.level:
            return
        record = Record(
            time=datetime.now(),
            level=level,
            pid=_PID,
            thread=_thread_tag(),
            tag=tag or self.name,
            message=message,
        )
        line = record.line()
        with self._lock:
            self._history.append(record)
            if self._fh:
                try:
                    self._fh.write(line + "\n")
                    self._fh.flush()
                except (OSError, ValueError):
                    pass
            sinks = list(self._sinks)
        if self.echo:
            stream = sys.stderr if level == "ERR" else sys.stdout
            try:
                print(line, file=stream, flush=True)
            except Exception:
                pass
        for sink in sinks:
            try:
                sink(record)
            except Exception:
                continue

    # 便捷方法
    def trc(self, tag: str, msg: str) -> None:
        self.log("TRC", tag, msg)

    def dbg(self, tag: str, msg: str) -> None:
        self.log("DBG", tag, msg)

    def inf(self, tag: str, msg: str) -> None:
        self.log("INF", tag, msg)

    def wrn(self, tag: str, msg: str) -> None:
        self.log("WRN", tag, msg)

    def err(self, tag: str, msg: str) -> None:
        self.log("ERR", tag, msg)

    def tagged(self, tag: str) -> "TaggedLogger":
        return TaggedLogger(self, tag)


class TaggedLogger:
    """绑定标签的日志器：`log = LOG.tagged("Maze"); log.inf("...")`。"""

    __slots__ = ("_logger", "_tag")

    def __init__(self, logger: Logger, tag: str) -> None:
        self._logger = logger
        self._tag = tag

    def __call__(self, msg: str, level: str = "INF") -> None:
        self._logger.log(level, self._tag, msg)

    def trc(self, msg: str) -> None:
        self._logger.trc(self._tag, msg)

    def dbg(self, msg: str) -> None:
        self._logger.dbg(self._tag, msg)

    def inf(self, msg: str) -> None:
        self._logger.inf(self._tag, msg)

    def wrn(self, msg: str) -> None:
        self._logger.wrn(self._tag, msg)

    def err(self, msg: str) -> None:
        self._logger.err(self._tag, msg)


# 进程级单例：模块之间通过它打日志，前端通过 add_sink 接走
LOG = Logger(name="MuvLuv", level="INF", echo=True)


def setup(log_dir: Optional[Path] = None, level: str = "INF", echo: bool = True,
          name: str = "") -> Logger:
    """初始化全局日志（agent 与前端各调一次）。

    `name` 非空时改日志文件名（agent 用 MuvLuvAgent，前端读它做实时转发）。
    """
    if name:
        LOG.name = name
    LOG.set_level(level)
    LOG.echo = echo
    if log_dir is not None:
        LOG.bind_file(Path(log_dir))
    return LOG
