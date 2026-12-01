"""Recover closed rectangles from observed scan rules, in source pixel coordinates."""

from dataclasses import dataclass
import math
import cv2
import numpy as np


@dataclass
class PhysicalCell:
    row: int
    col: int
    polygon: list
    interior: tuple


def clusters(values, tolerance):
    centers = []
    for value in sorted(values):
        if centers and value - np.median(centers[-1]) <= tolerance:
            centers[-1].append(value)
        else:
            centers.append([value])
    return [np.median(group) for group in centers]


def closed_cells(image, region):
    gray = np.asarray(image.convert("L"))
    height, width = gray.shape
    left, top, right, bottom = region.as_int_tuple()
    roi = gray[max(0, top) : min(height, bottom), max(0, left) : min(width, right)]
    if min(roi.shape, default=0) < 30:
        return []
    bw = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 5
    )
    # Estimate deskew from long horizontal strokes inside this table.
    sample = bw[max(0, top) : min(height, bottom), max(0, left) : min(width, right)]
    length = max(30, roi.shape[1] // 5)
    segments = cv2.HoughLinesP(
        sample, 1, np.pi / 720, 40, minLineLength=length, maxLineGap=8
    )
    slopes = (
        []
        if segments is None
        else [
            math.degrees(math.atan2(y2 - y1, x2 - x1))
            for x1, y1, x2, y2 in segments.reshape(-1, 4)
            if x2 > x1 and abs(y2 - y1) < 0.13 * (x2 - x1)
        ]
    )
    if len(slopes) < 3:
        return []
    rotation = cv2.getRotationMatrix2D(
        (width / 2, height / 2), float(np.median(slopes)), 1
    )
    straight = cv2.warpAffine(bw, rotation, (width, height), flags=cv2.INTER_NEAREST)
    scanner = scanner_mask(image, region)
    cleaned = cv2.warpAffine(
        bw & ~scanner, rotation, (width, height), flags=cv2.INTER_NEAREST
    )

    def strokes(mask, kernel, bridge):
        joined = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones(bridge, np.uint8))
        return cv2.morphologyEx(joined, cv2.MORPH_OPEN, np.ones(kernel, np.uint8))

    h = strokes(straight, (1, max(25, roi.shape[1] // 27)), (1, 3))
    v = strokes(cleaned, (max(24, roi.shape[0] // 32), 1), (5, 1))
    # Bridge faded scan runs along their observed direction. A small orthogonal
    # dilation aligns fragments that differ by one or two pixels after deskew.
    h = cv2.dilate(h, np.ones((3, 1), np.uint8))
    v = cv2.dilate(v, np.ones((1, 3), np.uint8))
    h = cv2.morphologyEx(
        h, cv2.MORPH_CLOSE, np.ones((1, max(17, roi.shape[1] // 9)), np.uint8)
    )
    v = cv2.morphologyEx(
        v, cv2.MORPH_CLOSE, np.ones((max(13, roi.shape[0] // 55), 1), np.uint8)
    )
    # Snap a measured endpoint to a nearby crossing, without extending whole rows.
    near_v = cv2.dilate(v, np.ones((1, 31), np.uint8))
    near_h = cv2.dilate(h, np.ones((19, 1), np.uint8))
    h |= near_v & cv2.dilate(h, np.ones((1, 31), np.uint8))
    v |= near_h & cv2.dilate(v, np.ones((19, 1), np.uint8))
    grid = cv2.dilate(h | v, np.ones((3, 3), np.uint8))
    contours, hierarchy = cv2.findContours(
        grid, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
    )
    if hierarchy is None:
        return []
    inverse = cv2.invertAffineTransform(rotation)
    rectangles = []
    for contour, tree in zip(contours, hierarchy.reshape(-1, 4)):
        if tree[3] < 0:
            continue
        x, y, w, hgt = cv2.boundingRect(contour)
        if w < 18 or hgt < 10 or cv2.contourArea(contour) < 0.77 * w * hgt:
            continue
        corners = np.array(
            [[x, y], [x + w - 1, y], [x + w - 1, y + hgt - 1], [x, y + hgt - 1]],
            np.float32,
        )
        poly = cv2.transform(corners[None], inverse)[0]
        cx, cy = poly.mean(axis=0)
        if not (left <= cx <= right and top <= cy <= bottom):
            continue
        # Inscribed axis-aligned rectangle avoids slanting borders even at the far end.
        box = (
            math.ceil(max(poly[0, 0], poly[3, 0])) + 2,
            math.ceil(max(poly[:2, 1])) + 2,
            math.floor(min(poly[1:3, 0])) - 2,
            math.floor(min(poly[2:, 1])) - 2,
        )
        if (
            box[2] - box[0] >= 8
            and box[3] - box[1] >= 8
            and min(box[:2]) >= 0
            and box[2] <= width
            and box[3] <= height
        ):
            rectangles.append((x, y, poly.round().astype(int).tolist(), box))
    covered = sum((b[2] - b[0]) * (b[3] - b[1]) for _, _, _, b in rectangles)
    if len(rectangles) < 4 or covered < 0.10 * roi.size:
        return []
    xs = clusters([r[0] for r in rectangles], max(5, roi.shape[1] * 0.009))
    ys = clusters([r[1] for r in rectangles], max(5, roi.shape[0] * 0.007))
    cells = [
        PhysicalCell(
            int(np.argmin(np.abs(np.array(ys) - y))) + 1,
            int(np.argmin(np.abs(np.array(xs) - x))) + 1,
            p,
            b,
        )
        for x, y, p, b in rectangles
    ]
    return sorted(cells, key=lambda c: (c.row, c.col))


def scanner_mask(image, region):
    """Ink streaks that pass through the table and its exterior upper margin."""
    gray = np.asarray(image.convert("L"))
    height = gray.shape[0]
    bw = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 5
    )
    mask = np.zeros_like(gray)
    lines = cv2.HoughLinesP(
        bw, 1, np.pi / 1440, 70, minLineLength=int(height * 0.65), maxLineGap=28
    )
    if lines is not None:
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            if (
                abs(x1 - x2) < height * 0.015
                and min(y1, y2) < region.y0 - 15
                and max(y1, y2) > region.y1 - 25
            ):
                cv2.line(mask, (x1, y1), (x2, y2), 255, 7)
    return mask
