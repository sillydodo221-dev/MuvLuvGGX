"""本次任务的消费进度，适用于节点恢复、嵌套任务和 CLI 重提。"""

from collections import OrderedDict
from dataclasses import dataclass, field

from . import state
from .params import parse_node_param


@dataclass
class SpendRecord:
    count: int = 0
    spent: int = 0
    pending: tuple[str, int, int | None] | None = None
    exhausted: bool = False
    completed: set[str] = field(default_factory=set)

    def confirm(self) -> None:
        if self.pending is not None:
            self.completed.add(self.pending[0])
            self.count += 1
            self.spent += self.pending[1]
            self.pending = None


_records: OrderedDict[tuple[int | str, str], SpendRecord] = OrderedDict()


def operation_id(context, argv) -> int | str:
    get_node = getattr(context, "get_node_data", None)
    param = parse_node_param(get_node("Task_Operation")) if callable(get_node) else {}
    return param.get("id") or argv.task_detail.task_id


def spend_record(context, argv, kind: str) -> SpendRecord:
    key = operation_id(context, argv), kind
    with state.lock():
        record = _records.setdefault(key, SpendRecord())
        _records.move_to_end(key)
        if len(_records) > 128:
            _records.popitem(last=False)
    return record


def unknown_spend(context, argv, *, ignore_kinds: tuple[str, ...] = ()) -> bool:
    operation = operation_id(context, argv)
    with state.lock():
        return any(
            key[0] == operation and key[1] not in ignore_kinds and record.pending is not None
            for key, record in _records.items()
        )
