"""Locate HTML cell text on the source raster using local Tesseract word boxes."""

import csv
import io
import os
import re
import shutil
import subprocess
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

from src.config.languages import ocr_language, ocr_environment
from src.schemas.bbox import BBox
from src.schemas.document import BlockType, TextLine, TableCell


def normalized(text):
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in folded if c.isalnum())


def ocr_lines(image, mode, source_lang="auto"):
    from src.services.ocr_engine import rapidocr_word_groups, should_use_rapidocr

    if mode == 6 and should_use_rapidocr(source_lang):
        rapid_groups = rapidocr_word_groups(image)
        if rapid_groups:
            return rapid_groups
    if not shutil.which("tesseract"):
        if should_use_rapidocr(source_lang):
            return rapidocr_word_groups(image)
        raise RuntimeError("表格原位定位需要本地 RapidOCR 或 tesseract 可执行文件")
    data = io.BytesIO()
    image.save(data, format="PNG")
    result = subprocess.run(
        [
            "tesseract",
            "stdin",
            "stdout",
            "-l",
            ocr_language(source_lang),
            "--psm",
            str(mode),
            "tsv",
        ],
        input=data.getvalue(),
        capture_output=True,
        check=True,
        timeout=120,
        env=ocr_environment(),
    )
    groups = defaultdict(list)
    for word in csv.DictReader(
        io.StringIO(result.stdout.decode()), delimiter="\t", quoting=csv.QUOTE_NONE
    ):
        token = normalized(word["text"])
        if word["level"] != "5" or not token:
            continue
        x, y, w, h = (int(word[k]) for k in ("left", "top", "width", "height"))
        groups[tuple(word[k] for k in ("block_num", "par_num", "line_num"))].append(
            (token, BBox(x0=x, y0=y, x1=x + w, y1=y + h))
        )
    return groups.values()


def candidates(source, groups):
    matches = []
    for words in groups:
        for i in range(len(words)):
            phrase = ""
            box = words[i][1]
            for token, part in words[i:]:
                if phrase and part.x0 - box.x1 > max(12, box.height * 2):
                    break
                phrase += token
                box = box.union(part)
                if len(phrase) > len(source) * 1.35:
                    break
                if len(phrase) < len(source) * 0.82:
                    continue
                score = SequenceMatcher(None, source, phrase, autojunk=False).ratio()
                if score >= (1 if len(source) < 5 else 0.84):
                    matches.append((score, box))
    matches.sort(key=lambda item: -item[0])
    if matches:
        score, box = matches[0]
        if all(
            box.intersects(other) or score - alt > 0.08 for alt, other in matches[1:]
        ):
            return box
    return None


def locate_tables(page, image, source_lang="auto"):
    """Keep ambiguous cells unrenderable. Coordinates stored in parser page units."""
    from src.services.grid_matching import match_grid, printed_heading
    from src.services.physical_grid import closed_cells, scanner_mask

    report = []
    sx, sy = image.width / page.width, image.height / page.height
    groups = None
    for block in page.blocks:
        if block.type != BlockType.TABLE or not block.table_cells:
            continue
        region = block.bbox.scale(sx, sy)
        grid = closed_cells(image, region)
        if not grid:
            from src.services.borderless import reconstruct
            rebuilt = reconstruct(block,image,region,sx,sy,source_lang)
            if rebuilt:
                report.extend(rebuilt)
                continue
        if groups is None:
            groups = [*ocr_lines(image, 6, source_lang), *ocr_lines(image, 11, source_lang)]
        region = block.bbox.scale(sx, sy)
        local = [
            [
                (s, b)
                for s, b in words
                if region.x0 <= b.center_x <= region.x1
                and region.y0 <= b.center_y <= region.y1
            ]
            for words in groups
        ]
        start = len(report)
        pending = []
        previous = {}
        for cell in block.table_cells:
            if not cell.text.strip():
                continue
            tag = f"R{cell.row_idx + 1}C{cell.col_idx + 1}"
            key = f"{block.id}_{tag}"
            box = candidates(normalized(cell.text), local)
            context = previous.get(cell.row_idx, "")
            preserve = protected(cell.text) or bool(
                re.search(r"beneficiario|banco|收款人|银行|nombre\s*:", context, re.I)
            )
            previous[cell.row_idx] = cell.text
            record = dict(
                id=key,
                label=tag,
                source=cell.text,
                status="unlocated",
                preserve=preserve,
                row_span=cell.row_span,
                col_span=cell.col_span,
            )
            report.append(record)
            if box:
                pending.append((cell, box, record))
        for cell, box, record in pending:
            # 仅拦截过短无歧义消解能力的单字符或真正框体重叠的冲突项，不再因多栏行序差异误杀
            if len(normalized(cell.text)) < 2:
                record["status"] = "ambiguous"
                continue
            if any(box.intersects(other) for c, other, _ in pending if c is not cell):
                record["status"] = "ambiguous"
                continue
            cell.bbox = box.scale(1 / sx, 1 / sy)
            if not record["preserve"]:
                cell.lines = [TextLine(id=record["id"], text=cell.text, bbox=cell.bbox)]
            record.update(box=box.as_int_tuple(), status="located")
        if not grid:
            continue
        logical = [c for c in block.table_cells if c.text.strip()]
        records = report[start:]
        by_cell = {id(c): r for c, r in zip(logical, records)}
        merged = set()
        owners = []
        matches, observations = match_grid(
            image, grid, logical, scanner_mask(image, region), source_lang=source_lang
        )
        physical_ids = set()
        for physical, (observed, ink), fragments in matches:
            first = fragments[0]
            record = by_cell[id(first)]
            entries = [by_cell[id(c)] for c in fragments]
            for c in fragments:
                c.lines = []
            source = " ".join(c.text for c in fragments)
            x, y, right, bottom = ink
            if x >= right or y >= bottom:
                continue
            tag = f"R{physical.row}C{physical.col}"
            key = f"{block.id}_grid_{tag}"
            preserve = (
                any(e["preserve"] for e in entries)
                or protected(observed)
                or any(mark in source for mark in ("□", "☑", "☒"))
            )
            record.update(
                logical_labels=[e["label"] for e in entries],
                source=source,
                id=key,
                label=tag,
                cell_box=physical.interior,
                polygon=physical.polygon,
                observed=observed,
                box=ink,
                method="physical_grid",
                status="located",
                preserve=preserve,
            )
            physical_ids.add(tag)
            owners.append(BBox.from_sequence(physical.interior))
            merged.update(id(e) for e in entries[1:])
            first.bbox = BBox.from_sequence(physical.interior).scale(1 / sx, 1 / sy)
            if not preserve:
                first.lines = [TextLine(id=key, text=source, bbox=first.bbox)]
        for c, r in zip(logical, records):
            if id(r) in merged or "polygon" in r:
                continue
            if "box" in r:
                if any(b.intersects(BBox.from_sequence(r["box"])) for b in owners):
                    c.lines = []
                    r.pop("box")
                    r["status"] = "ambiguous"
                else:
                    r["method"] = "text_anchor"
                    r["logical_labels"] = [r["label"]]
                    r["label"] = "H" + r["label"]
        report[start:] = [r for r in records if id(r) not in merged]
        grid_records = page.metadata.setdefault("physical_cells", [])
        for physical, (text, ink) in zip(grid, observations):
            tag = f"R{physical.row}C{physical.col}"
            grid_records.append(
                dict(
                    block=block.id,
                    label=tag,
                    polygon=physical.polygon,
                    cell_box=physical.interior,
                )
            )
            if tag in physical_ids or not ink:
                continue
            name = printed_heading(text)
            region = BBox.from_sequence(physical.interior)
            if not name or any(
                region.intersects(BBox.from_sequence(r["box"]))
                for r in report
                if "box" in r
            ):
                continue
            key = f"{block.id}_grid_{tag}"
            cell = TableCell(
                row_idx=physical.row - 1,
                col_idx=physical.col - 1,
                bbox=region.scale(1 / sx, 1 / sy),
                text=name,
            )
            cell.lines = [TextLine(id=key, text=name, bbox=cell.bbox)]
            block.table_cells.append(cell)
            report.append(
                dict(
                    id=key,
                    label=tag,
                    source=name,
                    logical_labels=[],
                    observed=text,
                    box=ink,
                    method="grid_heading",
                    status="located",
                    cell_box=physical.interior,
                    polygon=physical.polygon,
                    preserve=False,
                )
            )
    return report


def protected(text):
    # 仅保护纯数字、纯编号、纯货币金额及大写金额；含可翻译词组的文本交由实体占位符保护后正常翻译。
    from src.services.entity_protector import is_non_translatable

    return is_non_translatable(text)
