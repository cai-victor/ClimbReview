"""Suggest hold outlines that share the color of a point the user tapped.

This is color grouping, not hold recognition. It cannot tell a hold from tape, a tag, or
clothing of the same color, and it cannot see which route a hold belongs to. Every
suggestion needs the user's confirmation before it becomes a marked hold.

Colored holds are compared by hue and saturation with lightness divided out, so the shaded
underside of a hold matches its lit top, and paler pixels of the same hue (chalk) still count
as the hold. A tap that lands on a pale chalk spot takes its color from the nearest clearly
colored pixels around it. Because shade no longer separates neighboring holds, same-colored
holds that touch are separated by their shape (a narrow neck) or a thin dark line between them.
White, grey and black holds have no reliable hue, so they are compared by Lab color with
lightness, as before.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import cv2
import numpy as np

from . import camera_compensation as cc

SUGGEST_VERSION = "color-suggest-v3"
TOLERANCES = {"strict": 12.0, "normal": 17.0, "loose": 23.0}   # for white, grey and black holds: Lab color distance; lightness counts half
HUE_TOLERANCES = {"strict": 8.0, "normal": 12.0, "loose": 17.0}   # for colored holds: degrees of hue
HUE_SHARE = 0.75                     # neutral holds: the color part alone must be within this share of the tolerance
MEAN_SHARE = 0.7                     # a region's average color must be this close to the tapped color
CHROMA_RANGE = (0.3, 2.5)            # a pixel's saturation as a share of the hold's: lower is chalk on the hold, higher is still the same paint
MEAN_CHROMA_RANGE = {"strict": (0.7, 1.4), "normal": (0.55, 1.8), "loose": (0.45, 2.2)}   # a region's median saturation, as a share of the tapped hold's
COLORED = 20.0                       # saturation (lightness divided out) above which a hue is trusted
DARK = 10.0                          # Lab lightness below which a pixel's hue is noise
PALE = 60.0                          # Lab lightness: a colorless tap this pale may be chalk, and borrows the color around it
MIN_CORE_PX = 4.0                    # a core must be at least this many pixels from the region's edge
NECK = 0.55                          # a core joined to a deeper one by a neck narrower than this share of its own depth is a separate hold
CREASE = 8.0                         # Lab lightness: a thin line this much darker than both sides is the gap between two touching holds
CREASE_WIDTH = 7                     # pixels: the widest such line; a shadow's edge is a step, not a line, and is not cut
MIN_FILL = 0.15                      # a hold fills its enclosing circle; streaks and wall texture do not
SIZE_RANGE = (1 / 30, 12.0)          # other regions are kept only within this range of the tapped region's area
LIGHTNESS_WEIGHT = 0.5
SEED_HALF_PATCH_PX = 3
SEED_SEARCH_FRACTION = 0.03          # of image width: how far around a tap to look for the hold's color and full saturation
SEED_NEAREST = 30                    # colored pixels used for that color
MIN_RADIUS_FRACTION = 0.006          # of image width; smaller specks are ignored
MAX_AREA_FRACTION = 0.04             # a larger same-colored region is wall or a panel, not a hold
RADIUS_LIMITS = (0.012, 0.15)        # of image width
MAX_SUGGESTIONS = 30
CLEAN_MIN_FRAMES = 5
CLEAN_MAX_CORNER_MOTION_PX = 8.0


class SuggestionError(ValueError):
    """The tap cannot be used; the message says what to do."""


@dataclass
class _Seed:
    colored: bool
    hue: float = 0.0          # radians
    chroma: float = 0.0       # saturation with lightness divided out
    lab: np.ndarray | None = None


def _pixels(image_bgr: np.ndarray):
    """Lab, plus hue and saturation with lightness divided out: in Lab, a shadow scales L+16, a and b together."""
    lab = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2LAB).astype(np.float32)
    lightness = lab[..., 0] * (100 / 255)
    scale = 100 / (lightness + 16)
    u, v = (lab[..., 1] - 128) * scale, (lab[..., 2] - 128) * scale
    return lab, lightness, np.hypot(u, v), np.arctan2(v, u)


def _hue_gap(hue: np.ndarray, reference: float) -> np.ndarray:
    return np.abs(np.angle(np.exp(1j * (hue - reference))))


def _circular_median(hue: np.ndarray) -> float:
    mean = float(np.angle(np.exp(1j * hue).mean()))
    return float(mean + np.median(np.angle(np.exp(1j * (hue - mean)))))


def _colored_seed(lightness, chroma, hue, xs, ys, px, py, tolerance, around: tuple[np.ndarray, np.ndarray] | None = None) -> _Seed | None:
    """The hold's own hue, from colored pixels nearest the tap, and its full saturation; None when there are none.

    Chalk pales a hold without changing its hue, so the saturation is taken from the stronger same-hue pixels in
    `around` (the area searched near the tap), not only from the pixels under the tap.
    """
    near = np.hypot(xs - px, ys - py)
    usable = (chroma[ys, xs] >= COLORED) & (lightness[ys, xs] >= DARK)
    if not usable.any():
        return None
    order = np.argsort(np.where(usable, near, np.inf))[:SEED_NEAREST]
    order = order[usable[order]]
    hue_0 = _circular_median(hue[ys[order], xs[order]])
    pool_xs, pool_ys = around if around is not None else (xs, ys)
    same = (chroma[pool_ys, pool_xs] >= COLORED) & (lightness[pool_ys, pool_xs] >= DARK) & (_hue_gap(hue[pool_ys, pool_xs], hue_0) <= np.radians(HUE_TOLERANCES[tolerance]))
    pool = chroma[pool_ys[same], pool_xs[same]] if same.sum() >= 5 else chroma[ys[order], xs[order]]
    return _Seed(True, hue_0, float(np.percentile(pool, 75)))


def _mask(image_bgr: np.ndarray, seed: _Seed, lab, lightness, chroma, hue, tolerance: str) -> np.ndarray:
    if seed.colored:
        mask = ((_hue_gap(hue, seed.hue) <= np.radians(HUE_TOLERANCES[tolerance]))
                & (chroma >= CHROMA_RANGE[0] * seed.chroma) & (chroma <= CHROMA_RANGE[1] * seed.chroma)
                & (chroma >= 0.6 * COLORED) & (lightness >= DARK * 0.5))
    else:
        difference = lab - seed.lab
        difference[..., 0] *= LIGHTNESS_WEIGHT
        limit = TOLERANCES[tolerance]
        mask = (np.linalg.norm(difference, axis=2) < limit) & (np.linalg.norm(difference[..., 1:], axis=2) < HUE_SHARE * limit)
    mask = mask.astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    if seed.colored:
        # Shade no longer separates holds, so cut along the thin dark line where two same-colored holds touch.
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (CREASE_WIDTH, CREASE_WIDTH))
        mask[cv2.morphologyEx(lightness, cv2.MORPH_BLACKHAT, kernel) > CREASE] = 0
    return mask


def _fill_holes(mask: np.ndarray) -> np.ndarray:
    """Fill enclosed gaps (chalk, a bolt hole, a glint) inside each region, when the gap is smaller than the region around it."""
    count, holes, stats, _ = cv2.connectedComponentsWithStats((mask == 0).astype(np.uint8), connectivity=4)
    if count <= 2:
        return mask
    _, regions, region_stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    height, width = mask.shape
    filled = mask.copy()
    for hole in range(1, count):
        left, top, box_w, box_h, area = (int(v) for v in stats[hole])
        if left == 0 or top == 0 or left + box_w >= width or top + box_h >= height:
            continue                    # open to the picture's edge, so it is background, not a gap
        y0, y1, x0, x1 = max(0, top - 1), min(height, top + box_h + 1), max(0, left - 1), min(width, left + box_w + 1)
        inside = holes[y0:y1, x0:x1] == hole
        border = cv2.dilate(inside.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool) & ~inside
        around = regions[y0:y1, x0:x1][border]
        around = around[around > 0]
        if around.size == 0 or (around != around[0]).any():
            continue                    # touches more than one region: a gap between holds, not inside one
        if area <= region_stats[around[0], cv2.CC_STAT_AREA]:
            filled[y0:y1, x0:x1][inside] = 1
    return filled


def _split_necks(mask: np.ndarray) -> np.ndarray:
    """Separate same-colored holds that touch: two deep cores joined by a narrow neck are cut apart at the neck.

    Depth is the distance to the region's edge. A core is kept as its own hold when the neck to any deeper core is
    narrower than NECK times its own depth, so a small hold touching a big one is separated too.
    """
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    out = mask.copy()
    for label in range(1, count):
        left, top, box_w, box_h, area = (int(v) for v in stats[label])
        if area < 200:
            continue
        region = (labels[top: top + box_h, left: left + box_w] == label).astype(np.uint8)
        depth = cv2.distanceTransform(np.pad(region, 1), cv2.DIST_L2, 5)[1:-1, 1:-1]
        peaks = (depth >= MIN_CORE_PX) & (depth >= cv2.dilate(depth, np.ones((5, 5), np.uint8)))
        ys, xs = np.nonzero(peaks)
        if len(ys) < 2:
            continue
        markers = np.zeros(depth.shape, np.int32)
        for y, x in sorted(zip(ys, xs), key=lambda p: -depth[p]):
            if markers[y, x]:
                continue
            _, core = cv2.connectedComponents((depth >= NECK * depth[y, x]).astype(np.uint8), connectivity=8)
            reach = core == core[y, x]
            if (markers[reach] > 0).any():
                continue                  # joined to a deeper core by a wide enough neck: the same hold
            markers[(depth >= max(NECK * depth[y, x], depth[y, x] - 2)) & reach] = markers.max() + 1
        if markers.max() < 2:
            continue
        # Each pixel of the region goes to its nearest core; the line where two cores' pixels meet is cut.
        _, nearest = cv2.distanceTransformWithLabels((markers == 0).astype(np.uint8), cv2.DIST_L2, 3, labelType=cv2.DIST_LABEL_PIXEL)
        ys, xs = np.nonzero(markers)
        lookup = np.zeros(int(nearest.max()) + 1, np.int32)
        lookup[nearest[ys, xs]] = markers[ys, xs]
        owner = np.where(region == 1, lookup[nearest], 0)
        seam = np.zeros(region.shape, bool)
        seam[:, 1:] |= (owner[:, 1:] != owner[:, :-1]) & (owner[:, 1:] > 0) & (owner[:, :-1] > 0)
        seam[1:, :] |= (owner[1:, :] != owner[:-1, :]) & (owner[1:, :] > 0) & (owner[:-1, :] > 0)
        out[top: top + box_h, left: left + box_w][seam] = 0
    return out


def _regions(mask: np.ndarray, colored: bool):
    mask = _fill_holes(mask)
    if colored:
        mask = _split_necks(mask)        # shade no longer separates touching holds, so their shape has to
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=4 if colored else 8)
    return count, labels, stats


def _nearest_label(labels: np.ndarray, px: int, py: int, reach: int) -> int:
    """The region under the tap, or the nearest one within reach (a tap on a chalk spot or a glint)."""
    if labels[py, px]:
        return int(labels[py, px])
    height, width = labels.shape
    y0, y1, x0, x1 = max(0, py - reach), min(height, py + reach + 1), max(0, px - reach), min(width, px + reach + 1)
    ys, xs = np.nonzero(labels[y0:y1, x0:x1])
    if ys.size == 0:
        return 0
    distance = np.hypot(xs + x0 - px, ys + y0 - py)
    best = int(np.argmin(distance))
    return int(labels[ys[best] + y0, xs[best] + x0]) if distance[best] <= reach else 0


def _color_regions(image_bgr: np.ndarray, px: int, py: int, tolerance: str):
    """Regions colored like the tapped hold: (labels, stats, tapped label, seed, pixel data)."""
    height, width = image_bgr.shape[:2]
    data = _pixels(image_bgr)
    lab, lightness, chroma, hue = data
    reach = max(4, int(round(SEED_SEARCH_FRACTION * width)))
    max_area = MAX_AREA_FRACTION * width * height
    ys, xs = np.mgrid[max(0, py - reach): min(height, py + reach + 1), max(0, px - reach): min(width, px + reach + 1)]
    inside = np.hypot(xs - px, ys - py) <= reach
    xs, ys = xs[inside], ys[inside]
    patch = np.hypot(xs - px, ys - py) <= SEED_HALF_PATCH_PX
    tap_colored = np.median(chroma[ys[patch], xs[patch]]) >= COLORED and np.median(lightness[ys[patch], xs[patch]]) >= DARK
    neutral = _Seed(False, lab=np.median(lab[ys[patch], xs[patch]].reshape(-1, 3), axis=0))
    colored = _colored_seed(lightness, chroma, hue, xs[patch], ys[patch], px, py, tolerance, (xs, ys)) if tap_colored else None
    tap_lightness = float(np.median(lightness[ys[patch], xs[patch]]))
    if colored is None and tap_lightness >= PALE:
        # The tap is pale and colorless: chalk on a colored hold, or a white hold.
        candidate = _colored_seed(lightness, chroma, hue, xs, ys, px, py, tolerance)
        if candidate is not None:
            count, labels, stats = _regions(_mask(image_bgr, candidate, *data, tolerance), True)
            label = _nearest_label(labels, px, py, max(2, reach // 2))
            if label and stats[label, cv2.CC_STAT_AREA] <= max_area:
                return labels, stats, label, candidate, data
    seed = colored or neutral
    count, labels, stats = _regions(_mask(image_bgr, seed, *data, tolerance), seed.colored)
    return labels, stats, _nearest_label(labels, px, py, max(2, reach // 2)), seed, data


def _close_in_color(seed: _Seed, data, region: np.ndarray, top: int, left: int, box_h: int, box_w: int, tolerance: str,
                    reference_chroma: float) -> tuple[bool, float]:
    """Whether a region's typical color matches the tapped hold's, and how far it is (degrees of hue, or Lab distance).

    For colored holds the saturation is compared with the tapped hold as a whole, not with the tapped pixels,
    because deep shade reads as more saturated than the lit part of the same hold.
    """
    lab, lightness, chroma, hue = data
    window = (slice(top, top + box_h), slice(left, left + box_w))
    if seed.colored:
        gap = float(np.degrees(_hue_gap(np.array(_circular_median(hue[window][region])), seed.hue)))
        ratio = float(np.median(chroma[window][region])) / max(reference_chroma, 1e-6)
        low, high = MEAN_CHROMA_RANGE[tolerance]
        return gap <= MEAN_SHARE * HUE_TOLERANCES[tolerance] and low <= ratio <= high, gap
    mean = lab[window][region].mean(axis=0) - seed.lab
    mean[0] *= LIGHTNESS_WEIGHT
    distance = float(np.linalg.norm(mean))
    return distance <= MEAN_SHARE * TOLERANCES[tolerance], distance


def fit_region(image_bgr: np.ndarray, x: float, y: float, tolerance: str = "normal") -> dict[str, Any]:
    """The circle around the one region colored like the tapped point, for sizing a mark the climber already placed."""
    height, width = image_bgr.shape[:2]
    px, py = int(round(x * (width - 1))), int(round(y * (height - 1)))
    labels, stats, tapped, _, _ = _color_regions(image_bgr, px, py, tolerance)
    if not tapped:
        raise SuggestionError("No evenly colored region was found under this mark. Set its size by dragging the handle on its edge.")
    if stats[tapped, cv2.CC_STAT_AREA] > MAX_AREA_FRACTION * width * height:
        raise SuggestionError("The color under this mark covers a large part of the picture, so it looks like wall. Set the size by dragging the handle on its edge.")
    (cx, cy), radius = cv2.minEnclosingCircle(cv2.findNonZero((labels == tapped).astype(np.uint8)))
    return {"method": SUGGEST_VERSION, "x": round(float(cx / width), 5), "y": round(float(cy / height), 5),
            "radius": round(float(np.clip(radius / width, *RADIUS_LIMITS)), 4),
            "note": "Sized to the patch of matching color under the mark. This is color matching, not hold recognition, so check it."}


def suggest(image_bgr: np.ndarray, x: float, y: float, tolerance: str = "normal",
            existing: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """Regions colored like the tapped hold. Coordinates are normalized; radius is a fraction of width.

    Deliberately cautious: a region is suggested only when its color is close to the tapped one, it is compact like a
    hold, it does not touch the edge of the picture, and it is not far larger or smaller than the tapped region.
    Nothing is suggested inside another suggestion or an existing mark.
    """
    height, width = image_bgr.shape[:2]
    px, py = int(round(x * (width - 1))), int(round(y * (height - 1)))
    labels, stats, tapped, seed, data = _color_regions(image_bgr, px, py, tolerance)
    max_area = MAX_AREA_FRACTION * width * height
    if tapped and stats[tapped, cv2.CC_STAT_AREA] > max_area:
        raise SuggestionError("That color covers a large part of the picture, so it looks like wall. A hold or volume the same color as the wall behind it cannot be found by color: add it by hand, or try the strict setting.")
    min_area = np.pi * (MIN_RADIUS_FRACTION * width) ** 2
    low, high = min_area, max_area
    reference_chroma = seed.chroma
    if tapped and seed.colored:
        left, top, box_w, box_h, _ = (int(v) for v in stats[tapped])
        reference_chroma = float(np.median(data[2][top: top + box_h, left: left + box_w][labels[top: top + box_h, left: left + box_w] == tapped]))
    if tapped and stats[tapped, cv2.CC_STAT_AREA] >= min_area:
        reference = float(stats[tapped, cv2.CC_STAT_AREA])
        low, high = max(low, SIZE_RANGE[0] * reference), min(high, SIZE_RANGE[1] * reference)
    found = []
    for label in range(1, len(stats)):
        left, top, box_w, box_h, area = (int(v) for v in stats[label])
        if label != tapped and not low <= area <= high:
            continue
        if label != tapped and (left == 0 or top == 0 or left + box_w >= width or top + box_h >= height):
            continue          # runs off the picture, so it is more likely floor, wall, or a mat than a hold
        region = labels[top: top + box_h, left: left + box_w] == label
        (cx, cy), radius = cv2.minEnclosingCircle(cv2.findNonZero(region.astype(np.uint8)))
        cx, cy = cx + left, cy + top
        if label != tapped and area < MIN_FILL * np.pi * max(radius, 1.0) ** 2:
            continue          # a streak or scattered texture
        close, distance = _close_in_color(seed, data, region, top, left, box_h, box_w, tolerance, reference_chroma)
        if label != tapped and not close:
            continue
        found.append({"x": round(float(cx / width), 5), "y": round(float(cy / height), 5), "radius": round(float(np.clip(radius / width, *RADIUS_LIMITS)), 4),
                      "area_px": area, "color_distance": round(distance, 2)})
    inside = lambda item, other: np.hypot((item["x"] - other["x"]) * width, (item["y"] - other["y"]) * height) <= other["radius"] * width
    kept: list[dict[str, Any]] = []
    for item in sorted(found, key=lambda item: -item["area_px"]):      # larger regions first, so a speck inside a hold is dropped
        if any(inside(item, hold) for hold in existing) or any(inside(item, other) or inside(other, item) for other in kept):
            continue
        kept.append(item)
    kept = sorted(kept, key=lambda item: item["color_distance"])[:MAX_SUGGESTIONS]
    kept.sort(key=lambda item: -item["y"])
    b, g, r = (int(v) for v in np.median(image_bgr[max(0, py - 3): py + 4, max(0, px - 3): px + 4].reshape(-1, 3), axis=0))
    return {"method": SUGGEST_VERSION, "tolerance": tolerance, "seed_color": f"#{r:02x}{g:02x}{b:02x}", "suggestions": kept,
            "note": "Suggestions share the tapped hold's color and are roughly hold-shaped. Shade and chalk are allowed for on colored holds. They are not confirmed holds, may include other objects, and can miss holds of mixed color, white, grey or black holds in shadow, or holds much larger or smaller than the one you tapped."}


# ---- finding holds from two dragged boxes: the climb's region, then one hold of the climb

BOX_VERSION = "box-suggest-v1"
BOX_TARGET_PX = 60                   # small holds are enlarged until the dragged hold box is about this many pixels across
BOX_MAX_UPSCALE = 3.0
GRABCUT_ITERATIONS = 4
GRABCUT_PAD = 0.3                    # share of the hold box added on each side as background for separating the hold
SAMPLE_MIN_SHARE = 0.08              # a separated hold smaller than this share of its box is not trusted; the box's middle is used
UV_RANGE = 110.0                     # hue-and-saturation plane, lightness divided out, clipped to plus or minus this
UV_BINS, L_BINS = 44, 6
LIKELIHOOD = {"strict": 6.0, "normal": 3.0, "loose": 3.0}   # a pixel's color must be this many times more typical of the hold than of the region
REGION_LIKELIHOOD = {"strict": 2.0, "normal": 2.0, "loose": 0.0}   # a region's median, as a multiple of that
BOX_SIZE_RANGE = (1 / 25, 8.0)       # other regions are kept within this range of the boxed hold's area
MIN_ROUTE_PX = 20


def _box_px(box: Sequence[float], width: float, height: float) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = box
    return min(x0, x1) * width, min(y0, y1) * height, max(x0, x1) * width, max(y0, y1) * height


def _separate_hold(crop: np.ndarray, box: tuple[float, float, float, float]) -> np.ndarray:
    """The boxed hold's pixels, separated from the wall around it by GrabCut. Falls back to the box's middle."""
    height, width = crop.shape[:2]
    x0, y0, x1, y1 = box
    box_w, box_h = x1 - x0, y1 - y0
    wx0, wy0 = max(0, int(x0 - GRABCUT_PAD * box_w - 4)), max(0, int(y0 - GRABCUT_PAD * box_h - 4))
    wx1, wy1 = min(width, int(x1 + GRABCUT_PAD * box_w + 4)), min(height, int(y1 + GRABCUT_PAD * box_h + 4))
    window = np.ascontiguousarray(crop[wy0:wy1, wx0:wx1])
    out = np.zeros((height, width), bool)
    try:
        state = np.zeros(window.shape[:2], np.uint8)
        rect = (int(x0 - wx0), int(y0 - wy0), max(2, int(box_w)), max(2, int(box_h)))
        cv2.grabCut(window, state, rect, np.zeros((1, 65)), np.zeros((1, 65)), GRABCUT_ITERATIONS, cv2.GC_INIT_WITH_RECT)
        fg = cv2.morphologyEx(((state == cv2.GC_FGD) | (state == cv2.GC_PR_FGD)).astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, labels, stats, centers = cv2.connectedComponentsWithStats(fg, connectivity=8)
        if count > 1:
            cx, cy = (x0 + x1) / 2 - wx0, (y0 + y1) / 2 - wy0
            best = max(range(1, count), key=lambda i: stats[i, cv2.CC_STAT_AREA] / (1 + np.hypot(centers[i][0] - cx, centers[i][1] - cy) / max(box_w, box_h)))
            out[wy0:wy1, wx0:wx1] = labels == best
            out = _fill_holes(out.astype(np.uint8)).astype(bool)
    except cv2.error:
        out[:] = False
    if out.sum() < SAMPLE_MIN_SHARE * box_w * box_h:
        middle = np.zeros((height, width), np.uint8)
        cv2.ellipse(middle, (int((x0 + x1) / 2), int((y0 + y1) / 2)), (max(1, int(box_w * 0.3)), max(1, int(box_h * 0.3))), 0, 0, 360, 1, -1)
        out = middle.astype(bool)
    return out


def _sample_seed(data, sample: np.ndarray, tolerance: str) -> _Seed:
    lab, lightness, chroma, hue = data
    usable = sample & (lightness >= DARK)
    colored = usable & (chroma >= COLORED)
    if usable.sum() and colored.sum() >= 0.4 * usable.sum():
        hue_0 = _circular_median(hue[colored])
        same = colored & (_hue_gap(hue, hue_0) <= np.radians(HUE_TOLERANCES[tolerance]))
        return _Seed(True, hue_0, float(np.percentile(chroma[same if same.sum() >= 5 else colored], 75)))
    return _Seed(False, lab=np.median(lab[sample].reshape(-1, 3), axis=0))


def _smooth(histogram: np.ndarray, axis: int, sigma: float) -> np.ndarray:
    radius = int(np.ceil(2.5 * sigma))
    kernel = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    return np.apply_along_axis(lambda line: np.convolve(line, kernel / kernel.sum(), mode="same"), axis, histogram)


def _likelihood(data, sample: np.ndarray, colored: bool) -> np.ndarray:
    """For each pixel, how much more typical its color is of the boxed hold than of the rest of the climb's region.

    Color is hue and saturation with lightness divided out, plus coarse lightness, which is blurred more for colored
    holds so their shaded parts still count. Learning both colors from this picture lets a pale hold on a white wall,
    or an orange hold on a red one, be told apart without one fixed threshold.
    """
    lab, lightness, chroma, hue = data
    u = np.clip(((chroma * np.cos(hue) + UV_RANGE) / (2 * UV_RANGE) * UV_BINS).astype(int), 0, UV_BINS - 1)
    v = np.clip(((chroma * np.sin(hue) + UV_RANGE) / (2 * UV_RANGE) * UV_BINS).astype(int), 0, UV_BINS - 1)
    level = np.clip((lightness / 100 * L_BINS).astype(int), 0, L_BINS - 1)
    around = cv2.dilate(sample.astype(np.uint8), np.ones((9, 9), np.uint8)) > 0

    def histogram(selected: np.ndarray) -> np.ndarray:
        counts = np.zeros((UV_BINS, UV_BINS, L_BINS), np.float64)
        np.add.at(counts, (u[selected], v[selected], level[selected]), 1)
        for axis, sigma in ((0, 1.0), (1, 1.0), (2, 1.5 if colored else 0.7)):
            counts = _smooth(counts, axis, sigma)
        return counts / max(counts.sum(), 1.0)

    ratio = histogram(sample) / (histogram(~around) + 1e-5)
    return ratio[u, v, level]


def suggest_in_box(image_bgr: np.ndarray, route: Sequence[float], hold: Sequence[float], tolerance: str = "normal",
                   existing: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """Holds colored like the one in the `hold` box, inside the `route` box. Boxes are (x0, y0, x1, y1) as fractions.

    The boxed hold is separated from the wall around it, its colors and the region's other colors are learned from
    this picture, and regions much more like the hold than the wall are suggested. The boxed hold itself comes first,
    marked `sample`. Nothing is suggested on an existing mark.
    """
    height, width = image_bgr.shape[:2]
    rx0, ry0, rx1, ry1 = _box_px(route, width, height)
    rx0, ry0, rx1, ry1 = int(max(0, rx0)), int(max(0, ry0)), int(min(width, np.ceil(rx1))), int(min(height, np.ceil(ry1)))
    if rx1 - rx0 < MIN_ROUTE_PX or ry1 - ry0 < MIN_ROUTE_PX:
        raise SuggestionError("The climb's region is too small. Drag a box around the whole climb.")
    hx0, hy0, hx1, hy1 = _box_px(hold, width, height)
    hx0, hy0, hx1, hy1 = max(hx0, rx0), max(hy0, ry0), min(hx1, rx1), min(hy1, ry1)
    if hx1 - hx0 < 3 or hy1 - hy0 < 3:
        raise SuggestionError("Drag the second box around one hold inside the climb's region.")
    if (hx1 - hx0) * (hy1 - hy0) > 0.5 * (rx1 - rx0) * (ry1 - ry0):
        raise SuggestionError("The hold box covers most of the climb's region. Drag it around just one hold.")
    scale = float(np.clip(BOX_TARGET_PX / max(min(hx1 - hx0, hy1 - hy0), 1.0), 1.0, BOX_MAX_UPSCALE))
    crop = np.ascontiguousarray(image_bgr[ry0:ry1, rx0:rx1])
    if scale > 1:
        crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    to_picture = lambda cx, cy, radius: (float((cx / scale + rx0) / width), float((cy / scale + ry0) / height), float(radius / scale / width))
    data = _pixels(crop)
    sample = _separate_hold(crop, ((hx0 - rx0) * scale, (hy0 - ry0) * scale, (hx1 - rx0) * scale, (hy1 - ry0) * scale))
    seed = _sample_seed(data, sample, tolerance)
    likely = _likelihood(data, sample, seed.colored)
    mask = (likely >= LIKELIHOOD[tolerance]).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    if seed.colored:
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (CREASE_WIDTH, CREASE_WIDTH))
        mask[cv2.morphologyEx(data[1], cv2.MORPH_BLACKHAT, kernel) > CREASE] = 0
    _, labels, stats = _regions(mask, seed.colored)

    sample_area = float(sample.sum())
    low = max(np.pi * (MIN_RADIUS_FRACTION * width * scale) ** 2, BOX_SIZE_RANGE[0] * sample_area)
    high = min(BOX_SIZE_RANGE[1] * sample_area, 0.5 * crop.shape[0] * crop.shape[1])
    (sx, sy), s_radius = cv2.minEnclosingCircle(cv2.findNonZero(sample.astype(np.uint8)))
    x, y, radius = to_picture(sx, sy, s_radius)
    boxed = {"x": round(x, 5), "y": round(y, 5), "radius": round(float(np.clip(radius, *RADIUS_LIMITS)), 4), "area_px": int(sample_area / scale ** 2),
             "likelihood": None, "sample": True}
    found = []
    for label in range(1, len(stats)):
        left, top, box_w, box_h, area = (int(v) for v in stats[label])
        if not low <= area <= high:
            continue
        region = labels[top: top + box_h, left: left + box_w] == label
        if (region & sample[top: top + box_h, left: left + box_w]).sum() > 0.3 * area:
            continue                  # the boxed hold, already outlined from its separated pixels
        (cx, cy), r = cv2.minEnclosingCircle(cv2.findNonZero(region.astype(np.uint8)))
        if area < MIN_FILL * np.pi * max(r, 1.0) ** 2:
            continue                  # a streak or scattered texture
        typical = float(np.median(likely[top: top + box_h, left: left + box_w][region]))
        if typical < REGION_LIKELIHOOD[tolerance] * LIKELIHOOD[tolerance]:
            continue
        x, y, radius = to_picture(cx + left, cy + top, r)
        found.append({"x": round(x, 5), "y": round(y, 5), "radius": round(float(np.clip(radius, *RADIUS_LIMITS)), 4), "area_px": int(area / scale ** 2),
                      "likelihood": round(min(typical, 999.0), 1), "sample": False})
    inside = lambda item, other: np.hypot((item["x"] - other["x"]) * width, (item["y"] - other["y"]) * height) <= other["radius"] * width
    kept: list[dict[str, Any]] = []
    for item in [boxed, *sorted(found, key=lambda item: -item["area_px"])]:
        if any(inside(item, hold) for hold in existing) or any(inside(item, other) or inside(other, item) for other in kept):
            continue
        kept.append(item)
    kept = kept[:1] + sorted(kept[1:], key=lambda item: -item["likelihood"])[:MAX_SUGGESTIONS - 1] if kept and kept[0]["sample"] else sorted(kept, key=lambda item: -item["likelihood"])[:MAX_SUGGESTIONS]
    return {"method": BOX_VERSION, "tolerance": tolerance, "colored": seed.colored, "suggestions": kept,
            "note": "Outlines are regions inside the climb's box whose color is much more like the hold you boxed than like the rest of the box. "
                    "They are color matches, not recognized holds: check each one. Holds the same color as the wall, or split by heavy chalk, can be missed."}


CLIMBER_MARGIN = cc.TransformLimits(climber_margin_fraction=0.2)
MIN_CLEAR_SAMPLES = 3


def climber_mask(shape: tuple[int, int], joints: dict[str, Sequence[float]] | None) -> np.ndarray | None:
    """True where the tracked climber may be. None when no body was tracked in this frame."""
    if not joints:
        return None
    background = cc.climber_mask(shape, [{"landmarks": [{"x": x, "y": y} for x, y in joints.values()]}], CLIMBER_MARGIN)
    return None if background is None else background == 0


REGISTER_MIN_INLIERS = 60
REGISTER_MIN_INLIER_RATIO = 0.5
REGISTER_MAX_RESIDUAL_PX = 1.5        # median, at the analysis size
REGISTER_MAX_CORNER_SHIFT = 0.15      # of image width; larger means a different view, not a small shift
MOVED_PX = 2.0                        # frames shifted more than this count as lined up, not as still


def register_to_reference(reference_gray: np.ndarray, frame_gray: np.ndarray, scale: float, width: int, height: int,
                          climber: np.ndarray | None) -> tuple[np.ndarray, float] | None:
    """Homography taking full-size frame pixels to reference pixels, with its largest corner shift. None when unreliable."""
    allowed = np.full(reference_gray.shape, 255, np.uint8)
    if climber is not None:
        allowed[cv2.resize(climber.astype(np.uint8), reference_gray.shape[::-1], interpolation=cv2.INTER_NEAREST) > 0] = 0
    corners = cv2.goodFeaturesToTrack(frame_gray, maxCorners=600, qualityLevel=0.01, minDistance=7, mask=allowed)
    if corners is None or len(corners) < REGISTER_MIN_INLIERS:
        return None
    tracked, status, _ = cv2.calcOpticalFlowPyrLK(frame_gray, reference_gray, corners, None, winSize=(31, 31), maxLevel=4)
    good = status.ravel() == 1
    if good.sum() < REGISTER_MIN_INLIERS:
        return None
    source, target = corners[good].reshape(-1, 2), tracked[good].reshape(-1, 2)
    matrix, inliers = cv2.findHomography(source, target, cv2.RANSAC, 2.0)
    if matrix is None or inliers is None:
        return None
    kept = inliers.ravel() == 1
    if kept.sum() < REGISTER_MIN_INLIERS or kept.mean() < REGISTER_MIN_INLIER_RATIO:
        return None
    projected = cv2.perspectiveTransform(source[kept].reshape(-1, 1, 2), matrix).reshape(-1, 2)
    if float(np.median(np.linalg.norm(projected - target[kept], axis=1))) > REGISTER_MAX_RESIDUAL_PX:
        return None
    shrink = np.diag([scale, scale, 1.0])
    full = np.linalg.inv(shrink) @ matrix @ shrink
    box = np.float32([[0, 0], [width, 0], [0, height], [width, height]]).reshape(-1, 1, 2)
    shift = float(np.max(np.linalg.norm(cv2.perspectiveTransform(box, full).reshape(-1, 2) - box.reshape(-1, 2), axis=1)))
    return (full, shift) if shift <= REGISTER_MAX_CORNER_SHIFT * width else None


def clean_wall(reference_bgr: np.ndarray, frames_bgr: Sequence[np.ndarray],
               climber_masks: Sequence[np.ndarray | None] | None = None) -> tuple[np.ndarray, dict[str, Any]]:
    """Stitch frames into one picture of the wall, in the reference frame's coordinates, without the climber.

    Each frame is lined up with the reference using background features, so a small camera shift is corrected
    and a frame that cannot be lined up reliably is left out. With `climber_masks` (True where the tracked climber
    is), each pixel takes the median of the frames where it was clear, so a climber who stays in one place is
    still removed. Pixels that were never clear keep the reference frame's own content and are reported. With too few
    usable frames the reference frame is returned unchanged.
    """
    height, width = reference_bgr.shape[:2]
    reference, scale = cc.frame_gray(cv2.cvtColor(reference_bgr, cv2.COLOR_BGR2RGB))
    aligned, hidden, shifted = [], [], 0
    used: list[dict[str, Any]] = []       # which frames went in, and how each maps onto the reference frame
    for index, frame in enumerate(frames_bgr):
        if frame is None or frame.shape != reference_bgr.shape:
            continue
        climber = None if climber_masks is None else climber_masks[index]
        current, _ = cc.frame_gray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        registered = register_to_reference(reference, current, scale, width, height, climber)
        if registered is None:
            continue
        matrix, shift = registered
        blocked = np.zeros((height, width), np.uint8) if climber is None else climber.astype(np.uint8)
        if shift > MOVED_PX:
            shifted += 1
            frame = cv2.warpPerspective(frame, matrix, (width, height), flags=cv2.INTER_LINEAR)
            inside = cv2.warpPerspective(np.full((height, width), 255, np.uint8), matrix, (width, height), flags=cv2.INTER_NEAREST)
            blocked = cv2.warpPerspective(blocked * 255, matrix, (width, height), flags=cv2.INTER_NEAREST) // 255
            blocked[inside == 0] = 1                 # nothing was seen outside the shifted frame
        aligned.append(frame)
        hidden.append(blocked.astype(bool))
        used.append({"index": index, "matrix": np.asarray(matrix, float).round(6).tolist()})
    if len(aligned) < CLEAN_MIN_FRAMES:
        return reference_bgr, {"basis": "reference_frame", "frames_used": 1, "frames_realigned": 0, "never_clear_fraction": None,
                               "detail": "This is a single video frame, because too few frames could be lined up with it. Holds behind the climber stay hidden."}
    stack = np.stack(aligned).astype(np.float32)
    masks = np.stack(hidden)
    stack[masks] = np.nan
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        combined = np.nanmedian(stack, axis=0)
    unclear = (~masks).sum(axis=0) < MIN_CLEAR_SAMPLES
    combined[unclear] = reference_bgr[unclear]          # shown as the original frame, and reported below
    moved = f" {shifted} of them were shifted to line up, because the camera moved slightly." if shifted else ""
    if climber_masks is None:
        return combined.astype(np.uint8), {"basis": "clean_wall_median", "frames_used": len(aligned), "frames_realigned": shifted, "never_clear_fraction": None, "registered": used,
                                           "detail": f"Combined from {len(aligned)} video frames.{moved} Without body tracking, a climber who stays in one place may still show."}
    fraction = float(unclear.mean())
    detail = f"Combined from {len(aligned)} video frames, with the tracked climber cut out of each one.{moved}"
    if fraction > 0.001:
        detail += f" About {fraction * 100:.1f}% of the picture was never clear of the climber or was outside the lined-up frames. Those parts show the original frame, so the climber may still appear there."
    return combined.astype(np.uint8), {"basis": "clean_wall_pose_masked", "frames_used": len(aligned), "frames_realigned": shifted,
                                       "never_clear_fraction": round(fraction, 4), "registered": used, "detail": detail}
