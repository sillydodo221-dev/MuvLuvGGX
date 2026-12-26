"""Core data types for frame-scoped vision results (standard library only)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class VisionStatus(str, Enum):
    HIT = "HIT"
    NOT_HIT = "NOT_HIT"
    MISSING_MODEL = "MISSING_MODEL"
    MISSING_TEMPLATE = "MISSING_TEMPLATE"
    INFERENCE_ERROR = "INFERENCE_ERROR"
    INVALID_ROI = "INVALID_ROI"


@dataclass(frozen=True)
class Region:
    """Rectangle in [left, top, width, height] format."""

    x: int
    y: int
    w: int
    h: int

    def clamp(self, img_w: int, img_h: int) -> Region | None:
        if img_w <= 0 or img_h <= 0 or self.w <= 0 or self.h <= 0:
            return None
        x1 = max(0, int(self.x))
        y1 = max(0, int(self.y))
        x2 = min(int(img_w), int(self.x) + int(self.w))
        y2 = min(int(img_h), int(self.y) + int(self.h))
        if x2 <= x1 or y2 <= y1:
            return None
        return Region(x1, y1, x2 - x1, y2 - y1)

    def to_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]


@dataclass(frozen=True)
class Box:
    """Full-screen bounding box in [left, top, width, height] format."""

    x: int
    y: int
    w: int
    h: int

    def center(self) -> tuple[int, int]:
        return (self.x + self.w // 2, self.y + self.h // 2)

    def offset(self, dx: int, dy: int) -> Box:
        return Box(self.x + dx, self.y + dy, self.w, self.h)

    def iou(self, other: Box) -> float:
        ax2, ay2 = self.x + self.w, self.y + self.h
        bx2, by2 = other.x + other.w, other.y + other.h
        ix1, iy1 = max(self.x, other.x), max(self.y, other.y)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        iw, ih = max(0, ix2 - ix1), max(0, iy2 - iy1)
        inter = iw * ih
        if inter <= 0:
            return 0.0
        union = self.w * self.h + other.w * other.h - inter
        return inter / union if union > 0 else 0.0

    def to_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]


@dataclass(frozen=True)
class TextMatch:
    text: str
    box: Box
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "box": self.box.to_list(), "score": round(float(self.score), 4)}


@dataclass(frozen=True)
class TemplateMatch:
    box: Box
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {"box": self.box.to_list(), "score": round(float(self.score), 4)}


@dataclass(frozen=True)
class VisionResult:
    frame_id: int
    status: VisionStatus
    matches: tuple[Any, ...] = ()
    error: str = ""
    score: float = 0.0

    @property
    def hit(self) -> bool:
        return self.status == VisionStatus.HIT and len(self.matches) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_id": self.frame_id,
            "status": self.status.value,
            "score": round(float(self.score), 4),
            "matches": [m.to_dict() if hasattr(m, "to_dict") else m for m in self.matches],
            "error": self.error,
        }
