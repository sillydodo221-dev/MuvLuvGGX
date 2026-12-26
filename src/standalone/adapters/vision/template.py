"""OpenCV template matching with single-offset ROI restoration and NMS deduplication."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from .types import Box, Region, TemplateMatch, VisionResult, VisionStatus


def _nms(candidates: list[TemplateMatch], iou_threshold: float, max_candidates: int) -> list[TemplateMatch]:
    ordered = sorted(candidates, key=lambda c: c.score, reverse=True)
    kept: list[TemplateMatch] = []
    for cand in ordered:
        if any(cand.box.iou(k.box) > iou_threshold for k in kept):
            continue
        kept.append(cand)
        if len(kept) >= max_candidates:
            break
    return kept


@lru_cache(maxsize=64)
def _load_template_cached(resolved_path: str, mtime_ns: int, size: int) -> Any:
    import numpy as np
    from PIL import Image

    with Image.open(resolved_path) as img:
        rgb = img.convert("RGB")
        bgr = np.asarray(rgb, dtype=np.uint8)[:, :, ::-1].copy()
    bgr.setflags(write=False)
    return bgr


def template_cache_info() -> Any:
    return _load_template_cached.cache_info()


def clear_template_cache() -> None:
    _load_template_cached.cache_clear()


def _load_template_bgr(template: Any) -> tuple[Any | None, VisionStatus | None, str]:
    if isinstance(template, (str, Path)):
        path = Path(template)
        if not path.is_file():
            return None, VisionStatus.MISSING_TEMPLATE, f"模板文件不存在: {path}"
        try:
            st = path.stat()
            resolved = str(path.resolve())
            bgr = _load_template_cached(resolved, st.st_mtime_ns, st.st_size)
            return bgr, None, ""
        except Exception as exc:
            return None, VisionStatus.INFERENCE_ERROR, f"模板读取失败: {exc}"
    if template is None:
        return None, VisionStatus.MISSING_TEMPLATE, "模板为空"
    return template, None, ""


def match_template(
    image_bgr: Any,
    template_bgr_or_path: Any,
    *,
    frame_id: int,
    roi: Region | None = None,
    threshold: float = 0.8,
    max_candidates: int = 5,
    nms_iou: float = 0.3,
) -> VisionResult:
    tpl_bgr, err_status, err_msg = _load_template_bgr(template_bgr_or_path)
    if err_status is not None:
        return VisionResult(frame_id=frame_id, status=err_status, error=err_msg)

    try:
        import cv2
        import numpy as np
    except Exception as exc:
        return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"缺少 OpenCV/NumPy: {exc}")

    img_h, img_w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
    tpl_h, tpl_w = int(tpl_bgr.shape[0]), int(tpl_bgr.shape[1])
    offset_x, offset_y = 0, 0
    search = image_bgr
    if roi is not None:
        clamped = roi.clamp(img_w, img_h)
        if clamped is None:
            return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error=f"无效 ROI: {roi}")
        offset_x, offset_y = clamped.x, clamped.y
        search = image_bgr[clamped.y : clamped.y + clamped.h, clamped.x : clamped.x + clamped.w]

    sh, sw = int(search.shape[0]), int(search.shape[1])
    if tpl_h > sh or tpl_w > sw:
        return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT, error="模板尺寸大于搜索区域")

    try:
        heat = cv2.matchTemplate(search, tpl_bgr, cv2.TM_CCOEFF_NORMED)
        ys, xs = np.where(heat >= threshold)
        raw_matches: list[TemplateMatch] = []
        for y, x in zip(ys.tolist(), xs.tolist()):
            score = float(heat[y, x])
            # Single-offset restore to full-screen coordinates
            raw_matches.append(TemplateMatch(box=Box(x + offset_x, y + offset_y, tpl_w, tpl_h), score=score))
        if not raw_matches:
            max_val = float(heat.max()) if heat.size else 0.0
            return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT, score=max_val)
        kept = _nms(raw_matches, nms_iou, max_candidates)
        return VisionResult(
            frame_id=frame_id,
            status=VisionStatus.HIT,
            matches=tuple(kept),
            score=kept[0].score,
        )
    except Exception as exc:
        return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"{type(exc).__name__}: {exc}")
