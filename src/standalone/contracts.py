"""Versioned, immutable contracts for the standalone framework."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
from types import MappingProxyType
from typing import Any, Mapping

SCHEMA_VERSION = 1


class TaskStatus(str, Enum):
    SUCCESS = "SUCCESS"
    SKIPPED = "SKIPPED"
    BUDGET = "BUDGET"
    OFFLINE = "OFFLINE"
    RECOGNITION = "RECOGNITION"
    UNKNOWN = "UNKNOWN"
    BLOCKED = "BLOCKED"
    RECOVERY = "RECOVERY"
    STOPPED = "STOPPED"
    NOT_RUN = "NOT_RUN"


def freeze_data(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): freeze_data(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_data(v) for v in value)
    return value


def thaw_data(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: thaw_data(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw_data(v) for v in value]
    return value


def canonical_json(data: Any, *, indent: int | None = None) -> str:
    if indent is None:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=indent)


@dataclass(frozen=True)
class ValidationIssue:
    path: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code, "message": self.message}


class PlanValidationError(ValueError):
    def __init__(self, issues: tuple[ValidationIssue, ...] | list[ValidationIssue]) -> None:
        self.issues: tuple[ValidationIssue, ...] = tuple(issues)
        detail = "; ".join(f"{i.path}: {i.message}" for i in self.issues)
        super().__init__(f"计划校验失败 ({len(self.issues)} 项): {detail}")


@dataclass(frozen=True)
class RecoveryPolicy:
    mode: str = "wait"
    max_retries: int = 2
    timeout_s: int = 180

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "max_retries": self.max_retries,
            "timeout_s": self.timeout_s,
        }


@dataclass(frozen=True)
class DeviceBinding:
    serial: str = ""
    adb_path: str = ""
    label: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "serial": self.serial,
            "adb_path": self.adb_path,
            "label": self.label,
        }


@dataclass(frozen=True)
class AuthorizationScope:
    confirmed: bool = False
    account_confirmed: bool = False
    allowed_tasks: tuple[str, ...] = ()
    allowed_capabilities: tuple[str, ...] = ()
    anon_account_id: str = ""
    region: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "confirmed": self.confirmed,
            "account_confirmed": self.account_confirmed,
            "allowed_tasks": list(self.allowed_tasks),
            "allowed_capabilities": list(self.allowed_capabilities),
        }
        if self.anon_account_id:
            payload["anon_account_id"] = self.anon_account_id
        if self.region:
            payload["region"] = self.region
        return payload


@dataclass(frozen=True)
class QueueItem:
    item_id: str
    task: str
    params: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    auto_inserted: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "params", freeze_data(self.params))

    def params_dict(self) -> dict[str, Any]:
        return thaw_data(self.params)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "task": self.task,
            "params": self.params_dict(),
            "auto_inserted": self.auto_inserted,
        }


@dataclass(frozen=True)
class RunPlan:
    schema: int
    mode: str
    case: str
    recovery: RecoveryPolicy
    queue: tuple[QueueItem, ...]
    digest: str
    device: DeviceBinding | None = None
    authorization: AuthorizationScope | None = None

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "mode": self.mode,
            "case": self.case,
            "recovery": self.recovery.to_dict(),
            "queue": [item.to_dict() for item in self.queue],
        }
        if self.device is not None:
            payload["device"] = self.device.to_dict()
        if self.authorization is not None:
            payload["authorization"] = self.authorization.to_dict()
        if include_digest:
            payload["digest"] = self.digest
        return payload

    def to_json(self, *, indent: int | None = None) -> str:
        return canonical_json(self.to_dict(), indent=indent)


@dataclass(frozen=True)
class Event:
    v: int
    run_id: str
    seq: int
    type: str
    payload: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze_data(self.payload))

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.v,
            "run_id": self.run_id,
            "seq": self.seq,
            "type": self.type,
            **thaw_data(self.payload),
        }
