"""Tests for H03 vision adapters (OCR, template, color, ROI offsets, error separation)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from standalone.adapters.vision.types import Box, Region, VisionStatus
from standalone.adapters.vision.ocr import OcrEngine


class VisionTests(unittest.TestCase):
    def test_roi_clamp_and_box_offset(self) -> None:
        r = Region(1250, 700, 100, 50).clamp(1280, 720)
        self.assertEqual(r, Region(1250, 700, 30, 20))
        self.assertIsNone(Region(1300, 10, 20, 20).clamp(1280, 720))
        self.assertEqual(Box(10, 20, 30, 40).offset(100, 200), Box(110, 220, 30, 40))

    def test_ocr_missing_model_not_hit_inference_error_and_single_offset(self) -> None:
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        blank = np.zeros((720, 1280, 3), dtype=np.uint8)
        missing_engine = OcrEngine(Path(r"Z:\no_such_resource_dir"))
        res_missing = missing_engine.recognize(blank, frame_id=1)
        self.assertEqual(res_missing.status, VisionStatus.MISSING_MODEL)
        self.assertFalse(res_missing.hit)

        not_hit_engine = OcrEngine(Path("."), runner_override=lambda _crop: [])
        res_empty = not_hit_engine.recognize(blank, frame_id=2)
        self.assertEqual(res_empty.status, VisionStatus.NOT_HIT)

        def boom(_crop):
            raise RuntimeError("mock engine crash")

        err_engine = OcrEngine(Path("."), runner_override=boom)
        res_err = err_engine.recognize(blank, frame_id=3)
        self.assertEqual(res_err.status, VisionStatus.INFERENCE_ERROR)
        self.assertIn("mock engine crash", res_err.error)

        # Single-offset restoration inside ROI (680, 220, 420, 160)
        offset_engine = OcrEngine(
            Path("."),
            runner_override=lambda _crop: [("主线关卡", Box(12, 8, 80, 24), 0.99)],
        )
        res_hit = offset_engine.recognize(blank, frame_id=4, roi=Region(680, 220, 420, 160))
        self.assertTrue(res_hit.hit)
        self.assertEqual(res_hit.matches[0].box, Box(692, 228, 80, 24))

        # Upscaled digit read restores coordinates without double-offsetting
        digit_engine = OcrEngine(
            Path("."),
            runner_override=lambda _crop: [("123", Box(20, 10, 60, 30), 0.98)],
        )
        res_dig = digit_engine.read_digits_upscaled(blank, frame_id=5, roi=Region(100, 200, 120, 60), scale=2)
        self.assertTrue(res_dig.hit)
        self.assertEqual(res_dig.matches[0].box, Box(110, 205, 30, 15))

        # recognize_regions packs multiple ROIs into ONE single canvas and restores exact full-screen coords
        calls = {"n": 0}

        def fake_packed(canvas):
            calls["n"] += 1
            # Band 0: y=0..100 (Region(10,20,200,100)); Band 1: y=110..200 (Region(300,500,250,90))
            return [
                ("HDR", Box(5, 10, 40, 20), 0.95),
                ("BTM", Box(15, 120, 50, 20), 0.96),
            ]

        pack_engine = OcrEngine(Path("."), runner_override=fake_packed)
        res_pack = pack_engine.recognize_regions(
            blank,
            [Region(10, 20, 200, 100), Region(300, 500, 250, 90)],
            frame_id=6,
            pad=10,
        )
        self.assertEqual(calls["n"], 1)
        self.assertTrue(res_pack.hit)
        self.assertEqual(res_pack.matches[0].box, Box(15, 30, 40, 20))
        self.assertEqual(res_pack.matches[1].box, Box(315, 510, 50, 20))

        # downscale restores coordinates accurately
        try:
            import cv2  # noqa: F401
        except ImportError:
            pass
        else:
            ds_engine = OcrEngine(Path("."), runner_override=lambda _c: [("OK", Box(10, 20, 30, 15), 0.99)])
            res_ds = ds_engine.recognize(blank, frame_id=7, downscale=0.5)
            self.assertTrue(res_ds.hit)
            self.assertEqual(res_ds.matches[0].box, Box(20, 40, 60, 30))

    def test_template_match_bgr_nms_and_missing_template(self) -> None:
        try:
            import cv2  # noqa: F401
            import numpy as np
        except ImportError:
            self.skipTest("cv2/numpy not installed")

        from standalone.adapters.vision.template import match_template

        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        # Missing template path
        res_missing = match_template(img, Path(r"Z:\missing_tpl.png"), frame_id=1)
        self.assertEqual(res_missing.status, VisionStatus.MISSING_TEMPLATE)

        # Unique BGR patch placed twice inside ROI (1000, 0, 200, 120)
        tpl = np.zeros((24, 32, 3), dtype=np.uint8)
        tpl[2:22, 2:30] = (255, 80, 20)  # strong blue channel (BGR)
        tpl[6:12, 8:16] = (20, 240, 250)
        img[20:44, 1050:1082] = tpl
        img[70:94, 1110:1142] = tpl

        res = match_template(img, tpl, frame_id=2, roi=Region(1000, 0, 200, 120), threshold=0.95)
        self.assertTrue(res.hit)
        self.assertEqual(len(res.matches), 2)
        coords = sorted((m.box.x, m.box.y) for m in res.matches)
        self.assertEqual(coords, [(1050, 20), (1110, 70)])

    def test_color_ratio_bgr_distinction_and_blank_frame(self) -> None:
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy not installed")

        from standalone.adapters.vision.color import is_blank_frame, match_color_ratio

        img = np.zeros((100, 100, 3), dtype=np.uint8)
        self.assertTrue(is_blank_frame(img))
        img[10:50, 10:50] = (240, 20, 10)  # pure blue in BGR
        self.assertFalse(is_blank_frame(img))

        blue_hit = match_color_ratio(
            img,
            frame_id=1,
            roi=Region(10, 10, 40, 40),
            bgr_min=(200, 0, 0),
            bgr_max=(255, 50, 50),
            min_ratio=0.9,
        )
        red_miss = match_color_ratio(
            img,
            frame_id=1,
            roi=Region(10, 10, 40, 40),
            bgr_min=(0, 0, 200),
            bgr_max=(50, 50, 255),
            min_ratio=0.9,
        )
        self.assertTrue(blue_hit.hit)
        self.assertFalse(red_miss.hit)


if __name__ == "__main__":
    unittest.main(verbosity=2)
