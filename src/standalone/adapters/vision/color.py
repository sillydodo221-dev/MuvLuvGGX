"""Same-frame BGR color ratio and blank-frame detection helpers."""

from __future__ import annotations

from typing import Any

from .types import Box, Region, VisionResult, VisionStatus


def match_color_ratio(
    image_bgr: Any,
    *,
    frame_id: int,
    roi: Region,
    bgr_min: tuple[int, int, int],
    bgr_max: tuple[int, int, int],
    min_ratio: float = 0.3,
) -> VisionResult:
    try:
        import numpy as np
    except Exception as exc:
        return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"缺少 NumPy: {exc}")

    img_h, img_w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
    clamped = roi.clamp(img_w, img_h)
    if clamped is None:
        return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error=f"无效 ROI: {roi}")

    patch = image_bgr[clamped.y : clamped.y + clamped.h, clamped.x : clamped.x + clamped.w]
    b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
    mask = (
        (b >= bgr_min[0]) & (b <= bgr_max[0])
        & (g >= bgr_min[1]) & (g <= bgr_max[1])
        & (r >= bgr_min[2]) & (r <= bgr_max[2])
    )
    ratio = float(np.mean(mask))
    if ratio >= min_ratio:
        return VisionResult(
            frame_id=frame_id,
            status=VisionStatus.HIT,
            matches=(Box(clamped.x, clamped.y, clamped.w, clamped.h).to_list(),),
            score=ratio,
        )
    return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT, score=ratio)


def is_blank_frame(image_bgr: Any, *, std_threshold: float = 4.0) -> bool:
    """Detect solid-color black/white/flat frames in BGR uint8."""
    import numpy as np

    if image_bgr is None or getattr(image_bgr, "size", 0) == 0:
        return True
    return float(np.std(image_bgr)) < std_threshold
