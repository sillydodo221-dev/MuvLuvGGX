"""学园约会头像模板匹配、地图气泡检测与 Tweety 回复条识别（纯 NumPy + PIL）。"""

from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Optional

import numpy as np
from PIL import Image

from . import env

AVATAR_SIZE = 36
COARSE_SIZE = 18

# 校区地图 ROI（1280×720）
MAP_ROI_X = (220, 1080)
MAP_ROI_Y = (155, 650)

# 学园场景列表页「登场学员」头像区 X 范围
HOME_AVATAR_X = (395, 765)


@dataclass(frozen=True)
class AvatarTemplate:
    name: str
    template_id: str
    bgr36: np.ndarray
    mask36: np.ndarray
    zero36: np.ndarray
    norm36: float
    bgr18: np.ndarray
    mask18: np.ndarray
    zero18: np.ndarray
    norm18: float


@dataclass(frozen=True)
class CharacterEntry:
    name: str
    aliases: tuple[str, ...]
    templates: tuple[AvatarTemplate, ...]


@dataclass(frozen=True)
class AvatarMatch:
    name: str
    point: tuple[int, int]
    score: float
    has_heart: bool
    template_id: str = ""


def _prepare_template(name: str, template_id: str, path: Path) -> AvatarTemplate:
    with Image.open(path) as img:
        rgba = np.asarray(img.convert("RGBA"), dtype=np.uint8)
    if rgba.shape[:2] != (AVATAR_SIZE, AVATAR_SIZE):
        with Image.open(path) as img:
            rgba = np.asarray(
                img.convert("RGBA").resize((AVATAR_SIZE, AVATAR_SIZE), Image.BILINEAR),
                dtype=np.uint8,
            )
    bgr36 = np.ascontiguousarray(rgba[:, :, 2::-1])
    mask36 = rgba[:, :, 3] >= 128
    vals36 = bgr36[mask36].astype(np.float32).ravel()
    zero36 = vals36 - vals36.mean()
    norm36 = float(np.linalg.norm(zero36)) + 1e-6

    bgr18 = np.ascontiguousarray(bgr36[::2, ::2])
    mask18 = np.ascontiguousarray(mask36[::2, ::2])
    vals18 = bgr18[mask18].astype(np.float32).ravel()
    zero18 = vals18 - vals18.mean()
    norm18 = float(np.linalg.norm(zero18)) + 1e-6

    return AvatarTemplate(
        name=name,
        template_id=template_id,
        bgr36=bgr36,
        mask36=mask36,
        zero36=zero36,
        norm36=norm36,
        bgr18=bgr18,
        mask18=mask18,
        zero18=zero18,
        norm18=norm18,
    )


@lru_cache(maxsize=4)
def _load_catalog_cached(avatar_dir: str) -> tuple[CharacterEntry, ...]:
    base = Path(avatar_dir)
    catalog_path = base / "catalog.json"
    if not catalog_path.is_file():
        return ()
    raw = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
    entries: list[CharacterEntry] = []
    for item in raw:
        name = str(item.get("name", "") or "").strip()
        if not name:
            continue
        aliases = tuple(
            dict.fromkeys(
                a.strip() for a in ([name] + list(item.get("aliases") or [])) if a and a.strip()
            )
        )
        tpls: list[AvatarTemplate] = []
        for fname in item.get("templates") or ():
            tpath = base / str(fname)
            if tpath.is_file():
                tpls.append(_prepare_template(name, str(fname), tpath))
        if tpls:
            entries.append(CharacterEntry(name=name, aliases=aliases, templates=tuple(tpls)))
    return tuple(entries)


def load_catalog(avatar_dir: Optional[Path] = None) -> tuple[CharacterEntry, ...]:
    """加载约会角色目录与头像模板（进程内缓存）。"""
    target = Path(avatar_dir) if avatar_dir is not None else (env.RESOURCE_DIR / "date_avatars")
    return _load_catalog_cached(str(target.resolve()))


def resolve_character_entry(
    name: str, catalog: Optional[tuple[CharacterEntry, ...]] = None
) -> Optional[CharacterEntry]:
    """按全名或别名查找角色条目。"""
    key = (name or "").strip()
    if not key:
        return None
    cat = catalog if catalog is not None else load_catalog()
    compact = key.replace("·", "").replace(" ", "")
    for entry in cat:
        if key == entry.name or key in entry.aliases:
            return entry
        if any(compact == a.replace("·", "").replace(" ", "") for a in entry.aliases):
            return entry
    return None


def _as_bgr(image) -> Optional[np.ndarray]:
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] < 3:
        return None
    return image[:, :, :3]


def has_heart_badge(image, point: tuple[int, int]) -> bool:
    """头像左下角那枚粉色心 = 今日提示对象（BGR 帧）。"""
    bgr = _as_bgr(image)
    if bgr is None:
        return False
    h, w, _ = bgr.shape
    cx, cy = int(point[0]), int(point[1])
    x0, x1 = max(0, cx - 44), min(w, cx - 6)
    y0, y1 = max(0, cy + 6), min(h, cy + 40)
    if x1 <= x0 or y1 <= y0:
        return False
    patch = bgr[y0:y1, x0:x1]
    b = patch[:, :, 0].astype(np.int16)
    g = patch[:, :, 1].astype(np.int16)
    r = patch[:, :, 2].astype(np.int16)
    pink = (r > 195) & (g < 135) & (b > 105) & (b < 210)
    return float(pink.mean()) > 0.03


def _zncc_patch(patch: np.ndarray, tpl_zero: np.ndarray, tpl_norm: float, mask: np.ndarray) -> float:
    vals = patch[mask].astype(np.float32).ravel()
    pz = vals - vals.mean()
    pn = float(np.linalg.norm(pz))
    if pn < 1e-3:
        return -1.0
    return float(np.dot(pz, tpl_zero) / (pn * tpl_norm))


def _nms_points(
    candidates: list[tuple[float, int, int, str]], min_dist: int = 36
) -> list[tuple[float, int, int, str]]:
    kept: list[tuple[float, int, int, str]] = []
    min_sq = min_dist * min_dist
    for cand in sorted(candidates, key=lambda item: item[0], reverse=True):
        _, cx, cy, _ = cand
        if all((cx - kx) ** 2 + (cy - ky) ** 2 >= min_sq for _, kx, ky, _ in kept):
            kept.append(cand)
    return kept


def _coarse_candidates(
    roi_bgr: np.ndarray,
    tpl: AvatarTemplate,
    *,
    x_offset: int,
    y_offset: int,
    top_k: int = 10,
) -> list[tuple[int, int]]:
    """在 2× 下采样图上用向量化 ZNCC 找出候选坐标中心（全分辨率坐标）。"""
    down = roi_bgr[::2, ::2]
    dh, dw, _ = down.shape
    if dh < COARSE_SIZE or dw < COARSE_SIZE:
        return []
    # 隔点步进 2（等效全图步进 4 px），再用精细窗收敛到 1 px
    windows = np.lib.stride_tricks.sliding_window_view(down, (COARSE_SIZE, COARSE_SIZE, 3))
    windows = windows[::2, ::2, 0]  # (nh, nw, 18, 18, 3)
    nh, nw = windows.shape[:2]
    masked = windows[:, :, tpl.mask18, :].reshape(nh * nw, -1).astype(np.float32)
    means = masked.mean(axis=1, keepdims=True)
    pz = masked - means
    norms = np.linalg.norm(pz, axis=1) * tpl.norm18
    valid = norms > 1e-3
    scores = np.full(nh * nw, -1.0, dtype=np.float32)
    if valid.any():
        scores[valid] = (pz[valid] @ tpl.zero18) / norms[valid]

    order = np.argsort(scores)[::-1]
    peaks: list[tuple[int, int]] = []
    for idx in order[: top_k * 8]:
        if scores[idx] < 0.40:
            break
        ry = int(idx // nw) * 4
        rx = int(idx % nw) * 4
        cx = x_offset + rx + AVATAR_SIZE // 2
        cy = y_offset + ry + AVATAR_SIZE // 2
        if all((cx - px) ** 2 + (cy - py) ** 2 >= 24 * 24 for px, py in peaks):
            peaks.append((cx, cy))
            if len(peaks) >= top_k:
                break
    return peaks


def locate_character_on_map(
    image,
    name: str,
    *,
    catalog: Optional[tuple[CharacterEntry, ...]] = None,
    threshold: float = 0.72,
) -> list[AvatarMatch]:
    """在校区地图 ROI 中定位指定角色的所有头像位置，按粉心优先、分数降序排列。"""
    bgr = _as_bgr(image)
    if bgr is None:
        return []
    entry = resolve_character_entry(name, catalog)
    if entry is None:
        return []
    h, w, _ = bgr.shape
    x0, x1 = max(0, MAP_ROI_X[0]), min(w, MAP_ROI_X[1])
    y0, y1 = max(0, MAP_ROI_Y[0]), min(h, MAP_ROI_Y[1])
    if x1 - x0 < AVATAR_SIZE or y1 - y0 < AVATAR_SIZE:
        return []
    roi = bgr[y0:y1, x0:x1]
    half = AVATAR_SIZE // 2

    raw_hits: list[tuple[float, int, int, str]] = []
    for tpl in entry.templates:
        for pcx, pcy in _coarse_candidates(roi, tpl, x_offset=x0, y_offset=y0):
            best_s = -1.0
            best_pt = (pcx, pcy)
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    cx, cy = pcx + dx, pcy + dy
                    px0, py0 = cx - half, cy - half
                    if px0 < 0 or py0 < 0 or px0 + AVATAR_SIZE > w or py0 + AVATAR_SIZE > h:
                        continue
                    s = _zncc_patch(bgr[py0 : py0 + AVATAR_SIZE, px0 : px0 + AVATAR_SIZE], tpl.zero36, tpl.norm36, tpl.mask36)
                    if s > best_s:
                        best_s = s
                        best_pt = (cx, cy)
            if best_s >= threshold:
                raw_hits.append((best_s, best_pt[0], best_pt[1], tpl.template_id))

    matches = [
        AvatarMatch(
            name=entry.name,
            point=(cx, cy),
            score=score,
            has_heart=has_heart_badge(bgr, (cx, cy)),
            template_id=tpl_id,
        )
        for score, cx, cy, tpl_id in _nms_points(raw_hits, min_dist=36)
    ]
    matches.sort(key=lambda m: (m.has_heart, m.score), reverse=True)
    return matches


def _match_point_against_catalog(
    bgr: np.ndarray,
    point: tuple[int, int],
    catalog: tuple[CharacterEntry, ...],
    *,
    radius: int = 3,
    threshold: float = 0.70,
) -> AvatarMatch:
    h, w, _ = bgr.shape
    cx0, cy0 = int(point[0]), int(point[1])
    half = AVATAR_SIZE // 2
    best_score = -1.0
    best_name = ""
    best_tpl_id = ""
    best_pt = (cx0, cy0)

    # 先按步进 2 粗搜（大幅降低 Python 循环开销），再对前 3 个高分模板在 ±2 像素内精搜
    per_tpl: dict[str, tuple[float, int, int, AvatarTemplate, str]] = {}
    step = 2 if radius >= 3 else 1
    for dy in range(-radius, radius + 1, step):
        for dx in range(-radius, radius + 1, step):
            cx, cy = cx0 + dx, cy0 + dy
            px0, py0 = cx - half, cy - half
            if px0 < 0 or py0 < 0 or px0 + AVATAR_SIZE > w or py0 + AVATAR_SIZE > h:
                continue
            patch = bgr[py0 : py0 + AVATAR_SIZE, px0 : px0 + AVATAR_SIZE]
            for entry in catalog:
                for tpl in entry.templates:
                    s = _zncc_patch(patch, tpl.zero36, tpl.norm36, tpl.mask36)
                    prev = per_tpl.get(tpl.template_id)
                    if prev is None or s > prev[0]:
                        per_tpl[tpl.template_id] = (s, cx, cy, tpl, entry.name)

    top_candidates = sorted(per_tpl.values(), key=lambda item: item[0], reverse=True)[:3]
    for s0, tx0, ty0, tpl, entry_name in top_candidates:
        if s0 > best_score:
            best_score, best_name, best_tpl_id, best_pt = s0, entry_name, tpl.template_id, (tx0, ty0)
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                cx, cy = tx0 + dx, ty0 + dy
                px0, py0 = cx - half, cy - half
                if px0 < 0 or py0 < 0 or px0 + AVATAR_SIZE > w or py0 + AVATAR_SIZE > h:
                    continue
                s = _zncc_patch(
                    bgr[py0 : py0 + AVATAR_SIZE, px0 : px0 + AVATAR_SIZE],
                    tpl.zero36,
                    tpl.norm36,
                    tpl.mask36,
                )
                if s > best_score:
                    best_score, best_name, best_tpl_id, best_pt = s, entry_name, tpl.template_id, (cx, cy)

    matched_name = best_name if best_score >= threshold else ""
    return AvatarMatch(
        name=matched_name,
        point=best_pt if matched_name else (cx0, cy0),
        score=max(0.0, best_score),
        has_heart=has_heart_badge(bgr, best_pt if matched_name else (cx0, cy0)),
        template_id=best_tpl_id if matched_name else "",
    )


def scan_homepage_row_avatars(
    image,
    row_y_top: int,
    row_y_bot: int,
    *,
    catalog: Optional[tuple[CharacterEntry, ...]] = None,
    threshold: float = 0.70,
) -> list[AvatarMatch]:
    """扫描学园场景列表页单个校区行「登场学员」右侧的所有圆形头像。"""
    bgr = _as_bgr(image)
    if bgr is None:
        return []
    h, w, _ = bgr.shape
    x0, x1 = max(0, HOME_AVATAR_X[0]), min(w, HOME_AVATAR_X[1])
    y0, y1 = max(0, int(row_y_top)), min(h, int(row_y_bot))
    if x1 <= x0 or y1 <= y0:
        return []

    roi = bgr[y0:y1, x0:x1]
    nonwhite = (roi[:, :, 0] < 236) | (roi[:, :, 1] < 236) | (roi[:, :, 2] < 236)
    col_counts = nonwhite.sum(axis=0)
    spans: list[tuple[int, int]] = []
    cur: Optional[int] = None
    for i, cnt in enumerate(col_counts):
        if cnt >= 10 and cur is None:
            cur = i
        elif cnt < 10 and cur is not None:
            if i - cur >= 34:
                spans.append((x0 + cur, x0 + i - 1))
            cur = None
    if cur is not None and len(col_counts) - cur >= 34:
        spans.append((x0 + cur, x0 + len(col_counts) - 1))

    cat = catalog if catalog is not None else load_catalog()
    results: list[AvatarMatch] = []
    for sx0, sx1 in spans:
        sub = nonwhite[:, sx0 - x0 : sx1 - x0 + 1]
        ys = np.where(sub.any(axis=1))[0]
        if ys.size == 0:
            continue
        cx = (sx0 + sx1) // 2
        cy = y0 + int(np.median(ys))
        if cat:
            results.append(_match_point_against_catalog(bgr, (cx, cy), cat, radius=3, threshold=threshold))
        else:
            results.append(AvatarMatch(name="", point=(cx, cy), score=0.0, has_heart=has_heart_badge(bgr, (cx, cy))))
    return results


def _connected_bboxes(mask: np.ndarray) -> list[tuple[int, int, int, int]]:
    """纯 NumPy/Python 连通域外接框（8 邻域，输入为 2× 下采样小图掩码）。"""
    h, w = mask.shape
    visited = np.zeros_like(mask, dtype=bool)
    boxes: list[tuple[int, int, int, int]] = []
    ys, xs = np.where(mask)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if visited[sy, sx]:
            continue
        visited[sy, sx] = True
        q = deque([(sy, sx)])
        min_x = max_x = sx
        min_y = max_y = sy
        area = 0
        while q:
            cy, cx = q.popleft()
            area += 1
            if cx < min_x:
                min_x = cx
            if cx > max_x:
                max_x = cx
            if cy < min_y:
                min_y = cy
            if cy > max_y:
                max_y = cy
            for ny in range(max(0, cy - 2), min(h, cy + 3)):
                for nx in range(max(0, cx - 2), min(w, cx + 3)):
                    if mask[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))
        if area >= 25:
            boxes.append((min_x, min_y, max_x + 1, max_y + 1))
    return boxes


def _detect_bubble_slots(bgr: np.ndarray) -> list[tuple[int, int]]:
    """检测校区地图上悬浮的白色/蓝框/粉框角色气泡并返回每个头像槽位中心。"""
    h, w, _ = bgr.shape
    x0, x1 = max(0, MAP_ROI_X[0]), min(w, MAP_ROI_X[1])
    y0, y1 = max(0, MAP_ROI_Y[0]), min(h, MAP_ROI_Y[1])
    if x1 <= x0 or y1 <= y0:
        return []

    sub = bgr[y0:y1:2, x0:x1:2]
    sb = sub[:, :, 0].astype(np.int16)
    sg = sub[:, :, 1].astype(np.int16)
    sr = sub[:, :, 2].astype(np.int16)

    blue_ring = (sb > 190) & (sr < 155) & (sg > 125) & (sg < 215) & ((sb - sr) > 55)
    pink_ring = (sr > 210) & (sg < 120) & (sb > 110) & (sb < 205) & ((sr - sg) > 85)
    ring_mask = blue_ring | pink_ring

    slots: list[tuple[int, int]] = []
    for bx0, by0, bx1, by1 in _connected_bboxes(ring_mask):
        fx0, fy0 = x0 + bx0 * 2, y0 + by0 * 2
        fx1, fy1 = min(w, x0 + bx1 * 2), min(h, y0 + by1 * 2)
        bw, bh = fx1 - fx0, fy1 - fy0
        if not (50 <= bh <= 98 and 56 <= bw <= 340):
            continue
        # 验证气泡内有白色衬底，过滤地图上的蓝色河流/网格线
        patch = bgr[fy0:fy1, fx0:fx1]
        white = (patch[:, :, 0] > 236) & (patch[:, :, 1] > 236) & (patch[:, :, 2] > 236)
        if float(white.mean()) < 0.12:
            continue
        k = max(1, round((bw - 24) / 53.5))
        # 以气泡顶边下移 34px 锚定头像 y（不受底部地点圆圈蓝背景干扰），x 按 53.5px 对称排布
        cy = min(fy0 + 34, (fy0 + fy1) // 2 + 2)
        mid_x = (fx0 + fx1) / 2.0
        for idx in range(k):
            slots.append((int(round(mid_x + (idx - (k - 1) / 2.0) * 53.5)), cy))
    return slots


def detect_map_avatars(
    image,
    *,
    catalog: Optional[tuple[CharacterEntry, ...]] = None,
    threshold: float = 0.72,
) -> list[AvatarMatch]:
    """检测校区地图上的全部角色头像位置（先识别气泡槽位，再全图模板兜底）。"""
    bgr = _as_bgr(image)
    if bgr is None:
        return []
    cat = catalog if catalog is not None else load_catalog()
    slots = _detect_bubble_slots(bgr)
    matches: list[AvatarMatch] = []

    if slots:
        for slot in slots:
            if cat:
                matches.append(_match_point_against_catalog(bgr, slot, cat, radius=4, threshold=min(threshold, 0.70)))
            else:
                matches.append(
                    AvatarMatch(name="", point=slot, score=0.5, has_heart=has_heart_badge(bgr, slot))
                )
    elif cat:
        for entry in cat:
            matches.extend(locate_character_on_map(bgr, entry.name, catalog=cat, threshold=threshold))

    # 32px 内去重，保留高分 / 有粉心
    deduped: list[AvatarMatch] = []
    for item in sorted(matches, key=lambda m: (m.has_heart, m.score), reverse=True):
        if all(math.hypot(item.point[0] - k.point[0], item.point[1] - k.point[1]) >= 32 for k in deduped):
            deduped.append(item)
    deduped.sort(key=lambda m: (m.has_heart, m.score), reverse=True)
    return deduped


def find_tweety_reply_pills(image) -> list[tuple[int, int]]:
    """检测 Tweety 底部「请选择留言」下的粉色椭圆回复选项按钮中心坐标（BGR 帧）。"""
    bgr = _as_bgr(image)
    if bgr is None:
        return []
    h, w, _ = bgr.shape
    x0, x1 = max(0, 420), min(w, 880)
    y0, y1 = max(0, 460), min(h, 700)
    if x1 <= x0 or y1 <= y0:
        return []
    roi = bgr[y0:y1, x0:x1]
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    pink_row = ((r > 215) & (g < 150) & (b > 100) & (b < 195)).mean(axis=1) >= 0.45

    pills: list[tuple[int, int]] = []
    cur: Optional[int] = None
    cx = (x0 + x1) // 2
    for idx, flag in enumerate(pink_row.tolist()):
        if flag and cur is None:
            cur = idx
        elif not flag and cur is not None:
            if idx - cur >= 14:
                pills.append((cx, y0 + (cur + idx - 1) // 2))
            cur = None
    if cur is not None and len(pink_row) - cur >= 14:
        pills.append((cx, y0 + (cur + len(pink_row) - 1) // 2))
    return pills
