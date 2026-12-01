"""Align the logical HTML sequence to physical scan cells, allowing fragmented fields."""

import csv
import io
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
import cv2
import numpy as np
from PIL import Image, ImageOps
from src.config.languages import ocr_language, ocr_environment
from src.services.table_location import normalized


def read_cell(image, cell, source_lang="auto"):
    x, y, right, bottom = cell.interior
    # Rectify the quadrilateral before OCR so slanted small text stays on one line.
    poly = np.asarray(cell.polygon, np.float32)
    w = max(2, round(float(np.linalg.norm(poly[1] - poly[0]))))
    h = max(2, round(float(np.linalg.norm(poly[3] - poly[0]))))
    frame = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], np.float32)
    matrix = cv2.getPerspectiveTransform(poly, frame)
    # The red channel gives strong contrast for blue carbon-copy forms.
    raster = np.asarray(image.convert("RGB"))
    plane = raster[:, :, 0]
    straight = cv2.warpPerspective(plane, matrix, (w, h))
    # Normalize tinted stock before adding white margins, which would otherwise
    # dominate the contrast range and wipe out pale blue print.
    lo, hi = np.percentile(straight, [1, 90])
    if hi > lo + 4:
        straight = np.clip(
            (straight.astype(float) - lo) * 255 / (hi - lo), 0, 255
        ).astype(np.uint8)
    straight[:2, :] = 255
    straight[-2:, :] = 255
    straight[:, :2] = 255
    straight[:, -2:] = 255
    crop = Image.fromarray(straight)
    # Upscale small fonts and supply a white page margin to the local OCR engine.
    scale = 2 if max(crop.size) < 1500 else 1
    crop = ImageOps.expand(
        ImageOps.autocontrast(crop).resize(
            (crop.width * scale, crop.height * scale), Image.Resampling.LANCZOS
        ),
        border=10,
        fill=255,
    )
    data = io.BytesIO()
    crop.save(data, format="PNG")
    result = subprocess.run(
        [
            "tesseract",
            "stdin",
            "stdout",
            "-l",
            ocr_language(source_lang),
            "--psm",
            "6",
            "tsv",
        ],
        input=data.getvalue(),
        capture_output=True,
        check=True,
        timeout=90,
        env={**ocr_environment(), "OMP_THREAD_LIMIT": "1"},
    )
    words, boxes = [], []
    for word in csv.DictReader(
        io.StringIO(result.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        if word["level"] != "5" or not normalized(word["text"]):
            continue
        words.append(word["text"])
        a, b, w, h = [int(word[k]) for k in ("left", "top", "width", "height")]
        corners = (
            np.array([[a, b], [a + w, b], [a + w, b + h], [a, b + h]], np.float32) - 10
        ) / scale
        mapped = cv2.perspectiveTransform(corners[None], np.linalg.inv(matrix))[0]
        boxes.append(
            (
                max(x, int(np.floor(mapped[:, 0].min()))),
                max(y, int(np.floor(mapped[:, 1].min()))),
                min(right, int(np.ceil(mapped[:, 0].max()))),
                min(bottom, int(np.ceil(mapped[:, 1].max()))),
            )
        )
    if not boxes:
        return "", None
    return " ".join(words), (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def match_grid(image, grid, logical, streaks=None, source_lang="auto"):
    """Maximum-score monotone alignment. Skipped HTML/cells remain available for review."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        observations = list(pool.map(lambda c: read_cell(image, c, source_lang), grid))
        alternatives = list(observations)
        if streaks is not None and streaks.any():
            cleaned = Image.fromarray(
                cv2.inpaint(
                    np.array(image.convert("RGB")), streaks, 3, cv2.INPAINT_TELEA
                )
            )
            affected = [
                k
                for k, c in enumerate(grid)
                if streaks[
                    c.interior[1] : c.interior[3], c.interior[0] : c.interior[2]
                ].any()
            ]
            for k, obs in zip(
                affected, pool.map(lambda k: read_cell(cleaned, grid[k], source_lang), affected)
            ):
                alternatives[k] = obs
    observed = [
        (normalized(a[0]), normalized(b[0])) for a, b in zip(observations, alternatives)
    ]
    spans = {}
    for i, cell in enumerate(logical):
        phrase = ""
        for j in range(i, min(i + 6, len(logical))):
            if logical[j].row_idx != cell.row_idx:
                break
            phrase += normalized(logical[j].text)
            spans[i, j + 1] = phrase
    n, m = len(logical), len(grid)
    scores = [[0.0] * (m + 1) for _ in range(n + 1)]
    choices = {}
    variant = {}
    for i in range(n - 1, -1, -1):
        for k in range(m - 1, -1, -1):
            score = scores[i + 1][k]
            step = (i + 1, k)
            if scores[i][k + 1] > score:
                score, step = scores[i][k + 1], (i, k + 1)
            for j in range(i + 1, min(i + 7, n + 1)):
                source = spans.get((i, j))
                if not source:
                    continue
                ratios = [
                    SequenceMatcher(None, source, t, autojunk=False).ratio()
                    for t in observed[k]
                ]
                version = int(ratios[1] > ratios[0])
                target = observed[k][version]
                if not target or min(len(target), len(source)) < 0.48 * max(
                    len(target), len(source)
                ):
                    continue
                ratio = ratios[version]
                if (
                    source.isdigit()
                    and len(source) == 1
                    and logical[i].col_idx == 0
                    and grid[k].col != 1
                ):
                    continue
                if j > i + 1:
                    digits = "".join(re.findall(r"\d", source))
                    seen = "".join(re.findall(r"\d", target))
                    currency = bool(
                        re.match("usd|vef", source) and re.match("usd|vef", target)
                    )
                    if (
                        digits != seen
                        and not currency
                        and (
                            len(digits) < 5
                            or abs(len(digits) - len(seen)) > 1
                            or SequenceMatcher(None, digits, seen).ratio() < 0.90
                        )
                    ):
                        continue
                # A partial numeric OCR such as "52," may align to a printed 52,00.
                # This is read-only and must stay in sequence with adjacent matches.
                short_amount = (
                    source.isdigit()
                    and len(source) >= 2
                    and target.startswith(source)
                    and target.isdigit()
                )
                threshold = 0.65 if short_amount else (1 if len(source) < 4 else 0.62)
                if ratio < threshold:
                    continue
                value = scores[j][k + 1] + 1 + ratio * ratio * min(len(source), 35)
                if value > score:
                    score, step = value, (j, k + 1)
                    variant[i, k] = version
            scores[i][k] = score
            choices[i, k] = step
    matches = []
    i = k = 0
    while i < n and k < m:
        j, z = choices[i, k]
        if i < j and k < z:
            best = alternatives[k] if variant[i, k] else observations[k]
            matches.append((grid[k], best, logical[i:j]))
        i, k = j, z
    # Resolve an internal gap only when both flanks agree on the same physical
    # and logical row, and a unique sequence of whole headings fills every face.
    from itertools import combinations

    inferred = []
    for (a, _, left_group), (b, _, right_group) in zip(matches, matches[1:]):
        if a.row != b.row or left_group[-1].row_idx != right_group[0].row_idx:
            continue
        start = logical.index(left_group[-1]) + 1
        stop = logical.index(right_group[0])
        faces = list(range(grid.index(a) + 1, grid.index(b)))
        if not faces or not 0 < stop - start <= 8 or len(faces) > stop - start:
            continue
        solutions = []
        for cuts in combinations(range(start + 1, stop), len(faces) - 1):
            edges = (start, *cuts, stop)
            partition = [logical[i:j] for i, j in zip(edges, edges[1:])]
            if all(
                "".join(c.text.strip() for c in group) in HEADINGS
                for group in partition
            ):
                solutions.append(partition)
        if len(solutions) == 1 and all(observations[k][1] for k in faces):
            for k, group in zip(faces, solutions[0]):
                inferred.append((grid[k], observations[k], group))
    return matches + inferred, observations


# Conservative recovery when the parser used a different script for a printed
# invoice heading. Never use this dictionary to infer a value or an identifier.
HEADINGS = {
    "รายการ",
    "ลำดับ",
    "หน่วยละ",
    "จำนวนเงิน",
    "จำนวน",
    "เครดิต",
    "พนักงานขาย",
    "วันที่ครบกำหนด",
    "เลขที่ใบสั่งซื้อของลูกค้า",
    "อัตราภาษี",
    "บุคคลติดต่อ",
    "合计",
    "金额",
    "小写",
    "应付金额",
    "代扣所得税",
    "预扣所得税",
    "序号",
    "收款人",
    "所在银行",
    "审批信息",
    "Monto",
    "En Total",
    "Resumen",
    "Autorización",
    "Total",
    "Impuesto IVA",
}


def printed_heading(text):
    value = normalized(text)
    if not value or any(c.isdigit() for c in value):
        return None
    scores = sorted(
        ((SequenceMatcher(None, value, normalized(h)).ratio(), h) for h in HEADINGS),
        reverse=True,
    )
    best, name = scores[0]
    if best >= (0.99 if len(value) < 4 else 0.84) and best - scores[1][0] > 0.10:
        return name
    return None
