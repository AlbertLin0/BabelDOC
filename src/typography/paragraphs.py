"""Translate a paragraph once and distribute its translation over its original line slots."""

import re
import unicodedata
from PIL import Image, ImageDraw, ImageStat
from src.schemas.bbox import BBox
from src.schemas.document import BlockType, TextLine


def prepare_paragraphs(page):
    specs = {}
    for block in page.blocks:
        if block.type != BlockType.TEXT or len(block.lines) < 2:
            continue
        lines = block.lines
        if any(re.search(r"\d", line.text) for line in lines):
            continue
        if any(
            b.bbox.y0 < a.bbox.y1
            or b.bbox.y0 - a.bbox.y1 > 1.5 * a.bbox.height
            or abs(b.bbox.x0 - a.bbox.x0) > 2 * a.bbox.height
            for a, b in zip(lines, lines[1:])
        ):
            continue
        region = lines[0].bbox
        for line in lines[1:]:
            region = region.union(line.bbox)
        if any(region.intersects(b.bbox) for b in page.blocks if b is not block):
            continue
        key = block.id + "_paragraph"
        specs[key] = [line.bbox for line in lines]
        block.lines = [
            TextLine(id=key, text=" ".join(line.text for line in lines), bbox=region)
        ]
    return specs


def tokens(text):
    # Keep combining marks on their base; non-spaced scripts can use glyph boundaries.
    for word in re.findall(r"\s+|\S+", text):
        if any("\u0e00" <= c <= "\u0e7f" or "\u3000" <= c <= "\ud7ff" for c in word):
            cluster = ""
            for c in word:
                if cluster and not unicodedata.category(c).startswith("M"):
                    yield cluster
                    cluster = ""
                cluster += c
            if cluster:
                yield cluster
        else:
            yield word


def paragraph_patch(image, boxes, text, fonts, cjk, minimum):
    import numpy as np
    from src.inpainting.inpainter import Inpainter
    from src.typography.style_matcher import (
        estimate_scan_blur_sigma,
        extract_ink_color,
        render_blended_lines,
    )

    units = list(tokens(text))
    bounds = boxes[0]
    for box in boxes[1:]:
        bounds = bounds.union(box)
    left, top, right, bottom = bounds.as_int_tuple()
    for size in range(min(64, round(min(b.height for b in boxes))), minimum - 1, -1):
        font = fonts.get_font(size, is_cjk=cjk)
        rows = []
        i = 0
        for box in boxes:
            line = ""
            while i < len(units):
                candidate = (line + units[i]).lstrip()
                l, t, r, b = font.getbbox(candidate)
                if r - l > box.width or b - t > box.height:
                    break
                line = candidate
                i += 1
            rows.append(line.rstrip())
        if i < len(units):
            continue
        inpainter = Inpainter()
        patch = image.crop((left, top, right, bottom)).convert("RGB")
        # 提取整段统一的真实文字颜色与扫描柔和度，避免逐行颜色/质感跳变
        first_crop_np = np.asarray(image.crop(boxes[0].as_int_tuple()).convert("RGB"))
        blur_sigma = estimate_scan_blur_sigma(first_crop_np)
        for box, line in zip(boxes, rows):
            a, b, c, d = box.as_int_tuple()
            orig_crop_np = np.asarray(image.crop((a, b, c, d)).convert("RGB"))
            clean_crop, stroke_mask, bg_color = inpainter.clean_crop(image, (a, b, c, d), extra_pad=6)
            if line:
                ink_color = extract_ink_color(orig_crop_np, stroke_mask, bg_color)
                l, t, r, h = font.getbbox(line)
                clean_crop = render_blended_lines(
                    clean_crop,
                    [(-l, (d - b - h + t) // 2 - t, line, size)],
                    color=ink_color,
                    fonts=fonts,
                    is_cjk=cjk,
                    blur_sigma=blur_sigma,
                    supersample=2,
                )
            patch.paste(clean_crop, (a - left, b - top))
        return patch
    return None


def locate_prose_around_values(page, image, source_lang):
    """Give text beside a printed number its own anchor. Keep the numeric ink as an obstacle."""
    from src.services.borderless import words_in_region, extent
    from src.services.table_location import normalized

    sx, sy = image.width / page.width, image.height / page.height
    for block in page.blocks:
        if block.type not in (
            BlockType.TEXT,
            BlockType.TITLE,
            BlockType.HEADER,
            BlockType.FOOTER,
        ):
            continue
        updated = []
        for line in block.lines:
            if (
                not re.search(r"\d", line.text)
                or len(re.findall(r"[^\W\d_]", line.text)) < 12
            ):
                updated.append(line)
                continue
            rect = line.bbox.scale(sx, sy)
            groups = words_in_region(
                image, rect.dilate(2, image.width, image.height), source_lang
            )
            parts = []
            for row in groups:
                runs = []
                for word in row:
                    if not (
                        rect.x0 <= word.box.center_x <= rect.x1
                        and rect.y0 <= word.box.center_y <= rect.y1
                    ):
                        continue
                    number = any(c.isdigit() for c in word.text)
                    if not runs or runs[-1][0] != number:
                        runs.append((number, []))
                    runs[-1][1].append(word)
                for number, words in runs:
                    raw = " ".join(w.text for w in words)
                    # A number-bearing original can have several separately positioned labels.
                    if number or (
                        len(normalized(raw)) >= 8
                        and normalized(raw) in normalized(line.text)
                    ):
                        parts.append(
                            TextLine(
                                id=f"{line.id}_run{len(parts)}",
                                text=raw,
                                bbox=extent(words).scale(1 / sx, 1 / sy),
                            )
                        )
            if any(re.search(r"\d", r.text) for r in parts) and any(
                not re.search(r"\d", r.text) for r in parts
            ):
                updated.extend(parts)
            else:
                updated.append(line)
        block.lines = updated
