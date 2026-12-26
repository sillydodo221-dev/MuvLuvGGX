"""Local PP-OCRv4 adapter with explicit error separation and single-offset ROI restoration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Sequence

from ...env_probe import EXPECTED_OCR_SHA256, verify_ocr_assets
from .types import Box, Region, TextMatch, VisionResult, VisionStatus


def _poly_to_box(poly: Any) -> Box:
    xs = [float(pt[0]) for pt in poly]
    ys = [float(pt[1]) for pt in poly]
    x1, y1 = int(round(min(xs))), int(round(min(ys)))
    x2, y2 = int(round(max(xs))), int(round(max(ys)))
    return Box(x1, y1, max(1, x2 - x1), max(1, y2 - y1))


class OcrEngine:
    """Offline OCR wrapper backed by RapidOCR + ONNXRuntime (lazy-loaded)."""

    def __init__(
        self,
        resource_dir: Path,
        *,
        verify_sha256: bool = True,
        intra_op_threads: int | None = None,
        rec_batch_num: int = 16,
        runner_override: Callable[[Any], Any] | None = None,
    ) -> None:
        self.resource_dir = Path(resource_dir)
        self.verify_sha256 = verify_sha256
        self.intra_op_threads = (
            min(4, max(1, (os.cpu_count() or 4) // 2))
            if intra_op_threads is None
            else int(intra_op_threads)
        )
        self.rec_batch_num = max(1, int(rec_batch_num))
        self._runner_override = runner_override
        self._engine: Any = None
        self._init_error: VisionStatus | None = None
        self._init_error_msg: str = ""

    def _ensure_loaded(self) -> tuple[VisionStatus | None, str]:
        if self._runner_override is not None:
            return None, ""
        if self._engine is not None:
            return None, ""
        if self._init_error is not None:
            return self._init_error, self._init_error_msg

        ocr_dir = self.resource_dir / "model" / "ocr"
        det_path = ocr_dir / "det.onnx"
        rec_path = ocr_dir / "rec.onnx"
        keys_path = ocr_dir / "keys.txt"
        for name in EXPECTED_OCR_SHA256:
            if not (ocr_dir / name).is_file():
                self._init_error = VisionStatus.MISSING_MODEL
                self._init_error_msg = f"缺少 OCR 模型文件: {ocr_dir / name}"
                return self._init_error, self._init_error_msg

        if self.verify_sha256:
            report = verify_ocr_assets(self.resource_dir)
            if not report["ok"]:
                bad = [k for k, v in report["files"].items() if not v["ok"]]
                self._init_error = VisionStatus.MISSING_MODEL
                self._init_error_msg = f"OCR 模型校验失败: {bad}"
                return self._init_error, self._init_error_msg

        try:
            from rapidocr import EngineType, RapidOCR

            params = {
                "Global.use_cls": False,
                "Det.engine_type": EngineType.ONNXRUNTIME,
                "Rec.engine_type": EngineType.ONNXRUNTIME,
                "Det.model_path": str(det_path),
                "Rec.model_path": str(rec_path),
                "Rec.rec_keys_path": str(keys_path),
                "Rec.rec_batch_num": self.rec_batch_num,
                "EngineConfig.onnxruntime.intra_op_num_threads": self.intra_op_threads,
                "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            }
            self._engine = RapidOCR(params=params)
        except Exception as exc:
            self._init_error = VisionStatus.INFERENCE_ERROR
            self._init_error_msg = f"{type(exc).__name__}: {exc}"
            return self._init_error, self._init_error_msg
        return None, ""

    def _run_raw(self, crop_bgr: Any) -> tuple[list[tuple[str, Box, float]], str | None]:
        if self._runner_override is not None:
            raw = self._runner_override(crop_bgr)
            # Supports list of (text, Box, score) or RapidOCR-like object with .txts/.boxes/.scores
            if isinstance(raw, list):
                return raw, None
            out = raw
        else:
            out = self._engine(crop_bgr, use_cls=False)

        txts = list(getattr(out, "txts", None) or [])
        boxes = getattr(out, "boxes", None)
        scores = list(getattr(out, "scores", None) or [])
        items: list[tuple[str, Box, float]] = []
        for idx, txt in enumerate(txts):
            box = _poly_to_box(boxes[idx]) if boxes is not None and idx < len(boxes) else Box(0, 0, 1, 1)
            score = float(scores[idx]) if idx < len(scores) else 0.0
            items.append((str(txt), box, score))
        return items, None

    def recognize(
        self,
        image_bgr: Any,
        *,
        frame_id: int,
        roi: Region | None = None,
        min_score: float = 0.0,
        downscale: float = 1.0,
    ) -> VisionResult:
        err_status, err_msg = self._ensure_loaded()
        if err_status is not None:
            return VisionResult(frame_id=frame_id, status=err_status, error=err_msg)

        img_h, img_w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
        offset_x, offset_y = 0, 0
        crop = image_bgr
        if roi is not None:
            clamped = roi.clamp(img_w, img_h)
            if clamped is None:
                return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error=f"无效 ROI: {roi}")
            offset_x, offset_y = clamped.x, clamped.y
            crop = image_bgr[clamped.y : clamped.y + clamped.h, clamped.x : clamped.x + clamped.w]

        scale = float(downscale)
        if 0.4 <= scale < 1.0:
            try:
                import cv2

                ch, cw = int(crop.shape[0]), int(crop.shape[1])
                nw, nh = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
                infer_img = cv2.resize(crop, (nw, nh), interpolation=cv2.INTER_AREA)
            except Exception as exc:
                return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"缩放失败: {exc}")
        else:
            scale = 1.0
            infer_img = crop

        try:
            raw_items, _ = self._run_raw(infer_img)
        except Exception as exc:
            return VisionResult(
                frame_id=frame_id,
                status=VisionStatus.INFERENCE_ERROR,
                error=f"{type(exc).__name__}: {exc}",
            )

        matches: list[TextMatch] = []
        inv = 1.0 / scale
        for text, local_box, score in raw_items:
            if score < min_score:
                continue
            bx = int(round(local_box.x * inv)) + offset_x
            by = int(round(local_box.y * inv)) + offset_y
            bw = max(1, int(round(local_box.w * inv)))
            bh = max(1, int(round(local_box.h * inv)))
            matches.append(TextMatch(text=text, box=Box(bx, by, bw, bh), score=score))

        if not matches:
            return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT)
        best = max(m.score for m in matches)
        return VisionResult(frame_id=frame_id, status=VisionStatus.HIT, matches=tuple(matches), score=best)

    def recognize_regions(
        self,
        image_bgr: Any,
        regions: Sequence[Region],
        *,
        frame_id: int,
        min_score: float = 0.0,
        pad: int = 10,
    ) -> VisionResult:
        """Pack multiple ROIs vertically into one compact canvas and run a single OCR inference.

        Restores every detected TextMatch box back to its exact full-screen coordinates.
        """
        err_status, err_msg = self._ensure_loaded()
        if err_status is not None:
            return VisionResult(frame_id=frame_id, status=err_status, error=err_msg)

        img_h, img_w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
        clamped_list: list[Region] = []
        for r in regions:
            c = r.clamp(img_w, img_h)
            if c is not None:
                clamped_list.append(c)
        if not clamped_list:
            return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error="无有效 ROI")

        import numpy as np

        canvas_w = max(c.w for c in clamped_list)
        total_h = sum(c.h for c in clamped_list) + pad * max(0, len(clamped_list) - 1)
        canvas = np.zeros((total_h, canvas_w, 3), dtype=np.uint8)
        bands: list[tuple[int, int, Region]] = []
        cur_y = 0
        for c in clamped_list:
            canvas[cur_y : cur_y + c.h, 0 : c.w] = image_bgr[c.y : c.y + c.h, c.x : c.x + c.w]
            bands.append((cur_y, cur_y + c.h, c))
            cur_y += c.h + pad

        try:
            raw_items, _ = self._run_raw(canvas)
        except Exception as exc:
            return VisionResult(
                frame_id=frame_id,
                status=VisionStatus.INFERENCE_ERROR,
                error=f"{type(exc).__name__}: {exc}",
            )

        matches: list[TextMatch] = []
        for text, cbox, score in raw_items:
            if score < min_score:
                continue
            _cx, cy = cbox.center()
            for y0, y1, reg in bands:
                if y0 <= cy < y1:
                    # Clamp to original region bounds to avoid stray padding overflow
                    lx = max(0, min(reg.w - 1, cbox.x))
                    ly = max(0, min(reg.h - 1, cbox.y - y0))
                    lw = max(1, min(reg.w - lx, cbox.w))
                    lh = max(1, min(reg.h - ly, cbox.h))
                    matches.append(TextMatch(text=text, box=Box(lx + reg.x, ly + reg.y, lw, lh), score=score))
                    break

        if not matches:
            return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT)
        best = max(m.score for m in matches)
        return VisionResult(frame_id=frame_id, status=VisionStatus.HIT, matches=tuple(matches), score=best)

    def read_digits_upscaled(
        self,
        image_bgr: Any,
        *,
        frame_id: int,
        roi: Region,
        scale: int = 2,
        min_score: float = 0.0,
    ) -> VisionResult:
        """Crop and upscale ROI from the same frame, then scale boxes back and add ROI offset once."""
        if scale < 1:
            return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error="scale 必须 >= 1")
        err_status, err_msg = self._ensure_loaded()
        if err_status is not None:
            return VisionResult(frame_id=frame_id, status=err_status, error=err_msg)

        img_h, img_w = int(image_bgr.shape[0]), int(image_bgr.shape[1])
        clamped = roi.clamp(img_w, img_h)
        if clamped is None:
            return VisionResult(frame_id=frame_id, status=VisionStatus.INVALID_ROI, error=f"无效 ROI: {roi}")

        crop = image_bgr[clamped.y : clamped.y + clamped.h, clamped.x : clamped.x + clamped.w]
        if scale > 1:
            try:
                import cv2

                upscaled = cv2.resize(
                    crop,
                    (clamped.w * scale, clamped.h * scale),
                    interpolation=cv2.INTER_CUBIC,
                )
            except Exception as exc:
                return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"放大失败: {exc}")
        else:
            upscaled = crop

        try:
            raw_items, _ = self._run_raw(upscaled)
        except Exception as exc:
            return VisionResult(frame_id=frame_id, status=VisionStatus.INFERENCE_ERROR, error=f"{type(exc).__name__}: {exc}")

        matches: list[TextMatch] = []
        for text, up_box, score in raw_items:
            if score < min_score:
                continue
            bx = int(round(up_box.x / scale)) + clamped.x
            by = int(round(up_box.y / scale)) + clamped.y
            bw = max(1, int(round(up_box.w / scale)))
            bh = max(1, int(round(up_box.h / scale)))
            matches.append(TextMatch(text=text, box=Box(bx, by, bw, bh), score=score))

        if not matches:
            return VisionResult(frame_id=frame_id, status=VisionStatus.NOT_HIT)
        best = max(m.score for m in matches)
        return VisionResult(frame_id=frame_id, status=VisionStatus.HIT, matches=tuple(matches), score=best)
