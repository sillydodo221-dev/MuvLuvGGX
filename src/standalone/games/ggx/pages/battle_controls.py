"""Fast, read-only GGX battle control checks for 1280x720 MuMu captures.

Templates are cropped in memory from reviewed game frames. Never use a match
alone as authorization. The caller still owns the active battle, quota, fresh
frame confirmation, foreground check and WriteGate.
"""
from __future__ import annotations

from typing import Any

# Fixed native-resolution regions. The left side of VICTORY is often occluded.
_REGIONS = {
    "victory_next": ((1110, 654, 74, 28), (878, 17, 172, 71), (1071, 18, 165, 66)),
    "defeat": ((1108, 658, 86, 23), (463, 29, 262, 112)),
    "skip": ((1165, 52, 74, 28), (998, 57, 35, 20), (1089, 55, 22, 22)),
    "dig_level_up": ((595, 208, 74, 28), (474, 148, 309, 37), (429, 258, 77, 26)),
    "exercise_next": ((1114, 654, 74, 28), (431, 229, 158, 32), (422, 300, 100, 35)),
}


def _patches(image: Any, name: str):
    for x, y, w, h in _REGIONS[name]:
        yield image[y:y+h, x:x+w]


class BattleControls:
    def __init__(self, **references: Any):
        self._templates = {}
        for name, image in references.items():
            if name not in _REGIONS or getattr(image, "shape", ()) != (720, 1280, 3):
                raise ValueError(f"invalid reference: {name}")
            parts = tuple(part.copy() for part in _patches(image, name))
            if any(part.std() < 6 for part in parts):
                raise ValueError(f"blank reference: {name}")
            self._templates[name] = parts

    def recognize(self, image: Any) -> str | None:
        if getattr(image, "shape", ()) != (720, 1280, 3):
            return None
        import cv2

        found = None
        for name, templates in self._templates.items():
            for actual, expected in zip(_patches(image, name), templates):
                if name == "skip":
                    # The battle HUD is translucent. Match glyphs across light/dark arenas.
                    score = cv2.matchTemplate(cv2.cvtColor(actual, cv2.COLOR_BGR2GRAY),
                                              cv2.cvtColor(expected, cv2.COLOR_BGR2GRAY),
                                              cv2.TM_CCOEFF_NORMED)[0, 0]
                    if not score >= .76:
                        break
                elif cv2.absdiff(actual, expected).mean() >= 10:
                    break
            else:
                if found is not None:
                    return None
                found = name
        return found

