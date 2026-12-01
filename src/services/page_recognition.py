"""Choose a reading orientation and reconcile script-specific local OCR with layout."""

import csv
import io
import re
import subprocess
from collections import defaultdict
from statistics import mean

import numpy as np

from src.config.languages import ocr_environment, ocr_language
from src.schemas.bbox import BBox
from src.schemas.document import BlockType, LayoutBlock, TableCell, TextLine
from src.services.borderless import detect_source

SCRIPTS = {
    "th": re.compile("[ก-๙]"),
    "zh": re.compile("[一-鿿]"),
    "ru": re.compile("[А-яЁё]"),
}


def scan(image, packs, mode=6):
    data = io.BytesIO()
    image.save(data, "PNG")
    run = subprocess.run(
        ["tesseract", "stdin", "stdout", "-l", packs, "--psm", str(mode), "tsv"],
        input=data.getvalue(),
        capture_output=True,
        check=True,
        timeout=120,
        env=ocr_environment(),
    )
    groups = defaultdict(list)
    for w in csv.DictReader(
        io.StringIO(run.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        if w["level"] == "5" and w["text"].strip():
            x, y, width, height = (
                int(w[k]) for k in ("left", "top", "width", "height")
            )
            groups[w["block_num"], w["par_num"], w["line_num"]].append(
                (w["text"], float(w["conf"]), BBox.from_xywh(x, y, width, height))
            )
    return list(groups.values())


def baseline_tilt(image):
    """Estimate shallow skew only when several long strokes agree."""
    import cv2

    gray = np.asarray(image.convert("L"))
    edges = cv2.Canny(gray, 70, 160)
    span = max(26, round(image.width * 0.12))
    lines = cv2.HoughLinesP(edges, 1, np.pi / 360, 24, minLineLength=span, maxLineGap=5)
    if lines is None:
        return 0.0
    angles = []
    for x, y, r, b in lines.reshape(-1, 4):
        angle = np.degrees(np.arctan2(b - y, r - x))
        if abs(angle) <= 7:
            angles.append(angle)
    if len(angles) < 4:
        return 0.0
    tilt = float(np.median(angles))
    if abs(tilt) < 0.8 or np.mean(np.abs(np.array(angles) - tilt) < 1.0) < 0.75:
        return 0.0
    return tilt


def probe(image):
    thumb = image.copy()
    thumb.thumbnail((1800, 1800))
    buf = io.BytesIO()
    thumb.save(buf, "PNG")
    osd = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "0"],
        input=buf.getvalue(),
        capture_output=True,
        check=False,
        timeout=90,
    ).stdout.decode()
    angle = re.search(r"Rotate: (\d+)", osd)
    confidence = re.search(r"Orientation confidence: ([\d.]+)", osd)
    angles = (
        [(-int(angle[1])) % 360]
        if angle and confidence and float(confidence[1]) >= 6
        else [0, 90, 180, 270]
    )
    best = None
    for turn in angles:
        oriented = thumb.rotate(turn, expand=True)
        tilt = baseline_tilt(oriented)
        if tilt:
            oriented = oriented.rotate(tilt, expand=True, fillcolor="white")
        words = [w for line in scan(oriented, "eng+tha+chi_sim+rus") for w in line]
        text = " ".join(t for t, c, _ in words if c >= 55)
        score = sum(
            min(20, len(t)) * (c / 100) ** 3
            for t, c, _ in words
            if c >= 55 and any(ch.isalpha() for ch in t)
        )
        if best is None or score > best[0]:
            best = score, turn, text
    score, turn, text = best
    scripts = {tag: len(rx.findall(text)) for tag, rx in SCRIPTS.items()}
    lang = max(scripts, key=scripts.get)
    latin_words = " ".join(re.findall(r"[A-Za-zÀ-ž]+", text))
    if len(latin_words.replace(" ", "")) > 3 * scripts[lang] or scripts[lang] < max(
        5, len(text) * 0.035
    ):
        lang = detect_source(latin_words)
    return (turn if score >= 5 else 0), lang


def supplement(page, image, records, lang, target):
    """通用全语种 OCR 漏检补全：不设定制脚本门槛，直接补齐 MinerU/表格未定位到的所有可翻译文本行。"""
    from src.services.entity_protector import is_non_translatable

    if target.lower().split("-")[0] == lang:
        return

    sx, sy = image.width / max(1.0, page.width), image.height / max(1.0, page.height)

    # 收集已被成功定位的框（仅避开真正已定位的区域和纯数值/金额，不再用整个大表格框封死空白区）
    covered = [BBox.from_sequence(r["box"]) for r in records if "box" in r]
    for b in page.blocks:
        if b.type == BlockType.TABLE:
            continue
        for line in b.lines:
            covered.append(line.bbox.scale(sx, sy))

    def _is_covered(box: BBox) -> bool:
        for other in covered:
            inter = box.intersection(other)
            if inter is not None and inter.area / max(1.0, min(box.area, other.area)) >= 0.35:
                return True
        return False

    # 扫描整页（PSM 6 主扫描 + PSM 11 稀疏补充），统一支持泰文/英文/中文/西文/俄文混排
    packs = ocr_language(lang)
    all_lines = [*scan(image, packs, 6), *scan(image, packs, 11)]

    protected_values = []
    count = 0
    for line in all_lines:
        # 按水平间距切分为自然短语（不再因英文或数字切断短语）
        runs = []
        last_box = None
        for t, c, b in line:
            if c < 40 or not t.strip():
                continue
            if last_box is None or b.x0 - last_box.x1 > max(18.0, b.height * 1.8):
                runs.append([])
            runs[-1].append((t, c, b))
            last_box = b

        for run in runs:
            if mean(c for _, c, _ in run) < 50:
                continue
            source = " ".join(t for t, _, _ in run).strip()
            box = run[0][2]
            for _, _, b in run[1:]:
                box = box.union(b)
            if box.width < 4 or box.height < 4:
                continue
            if is_non_translatable(source):
                if any(ch.isdigit() for ch in source):
                    protected_values.append(box.dilate(1))
                continue
            if _is_covered(box):
                continue

            count += 1
            key = f"p{page.page_idx}_ocr_{count}"
            bounds = box.scale(1.0 / sx, 1.0 / sy)
            cell = TableCell(
                text=source,
                bbox=bounds,
                lines=[TextLine(id=key, text=source, bbox=bounds)],
            )
            page.blocks.append(
                LayoutBlock(
                    id=key, type=BlockType.TABLE, bbox=bounds, table_cells=[cell]
                )
            )
            records.append(
                dict(
                    id=key,
                    label=f"T{count}",
                    source=source,
                    observed=source,
                    box=box.as_int_tuple(),
                    method="local_script",
                    status="located",
                    preserve=False,
                )
            )
            covered.append(box)
    page.metadata["protected_value_boxes"] = [b.as_int_tuple() for b in protected_values]


def rotated_regions(page, image, records, lang):
    """Find narrow vertical text bands; require an unambiguous sideways OCR reading."""
    import cv2

    gray = np.asarray(image.convert("L"))
    ink = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    scale = max(4, min(18, round(min(image.size) / 100)))
    # Subtract long rules before joining vertically adjacent glyphs.
    for kernel in ((scale * 6, 1), (1, scale * 6)):
        ink = cv2.subtract(
            ink, cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones(kernel, np.uint8))
        )
    joined = cv2.dilate(ink, np.ones((scale, 3), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    bounds = [BBox.from_sequence(r["box"]) for r in records if "box" in r]
    bounds.extend(
        BBox.from_sequence(b) for b in page.metadata.get("protected_value_boxes", [])
    )
    sx, sy = image.width / page.width, image.height / page.height
    for x, y, w, h, area in sorted(stats[1:], key=lambda a: -int(a[4])):
        if not (
            8 <= w <= 5 * scale
            and h >= 4 * w
            and h >= 5 * scale
            and area / (w * h) > 0.16
        ):
            continue
        box = BBox.from_xywh(int(x), int(y), int(w), int(h))
        if any(box.intersects(other) for other in bounds):
            continue
        faces = [
            BBox.from_sequence(f["cell_box"])
            for f in page.metadata.get("physical_cells", [])
        ]
        if any(
            box.intersects(f)
            and not (f.x0 <= x and f.y0 <= y and x + w <= f.x1 and y + h <= f.y1)
            for f in faces
        ):
            continue
        crop = image.crop(box.as_int_tuple())
        options = []
        for angle in (0, 90, 270):
            oriented = crop.rotate(angle, expand=True)
            tilt = baseline_tilt(oriented)
            if tilt:
                oriented = oriented.rotate(tilt, expand=True, fillcolor="white")
            lines = scan(oriented, ocr_language(lang), 7)
            words = [q for group in lines for q in group]
            text = " ".join(q[0] for q in words)
            score = mean(q[1] for q in words) if words else 0
            options.append((score, angle, text))
        options.sort(reverse=True)
        score, angle, text = options[0]
        if (
            not angle
            or score < 82
            or score - options[1][0] < 12
            or sum(c.isalpha() for c in text) < 4
            or any(c.isdigit() for c in text)
        ):
            continue
        key = f"p{page.page_idx}_side_{int(x)}_{int(y)}"
        bbox = box.scale(1 / sx, 1 / sy)
        cell = TableCell(
            text=text, bbox=bbox, lines=[TextLine(id=key, text=text, bbox=bbox)]
        )
        page.blocks.append(
            LayoutBlock(id=key, type=BlockType.TABLE, bbox=bbox, table_cells=[cell])
        )
        records.append(
            dict(
                id=key,
                label="↻",
                source=text,
                observed=text,
                box=box.as_int_tuple(),
                method="sideways",
                rotation=angle,
                status="located",
                preserve=False,
            )
        )
        bounds.append(box)
