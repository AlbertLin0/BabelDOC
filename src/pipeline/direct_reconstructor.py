"""极简高覆盖原位重建器：支持 direct（路线2A：原图直映+整表原位重绘）与 mineru_original（路线1：白纸原坐标重建）。"""
from __future__ import annotations

from typing import Dict, List, Tuple

from PIL import Image

from src.rendering.direct_table_renderer import render_translated_table_patch
from src.rendering.table_renderer import _fit_lines_in_box, cell_patch
from src.schemas.bbox import BBox
from src.schemas.document import BlockType, DocumentPage, DocumentParseResult
from src.schemas.translation import TranslationItem
from src.services.entity_protector import is_non_translatable
from src.typography.style_matcher import render_blended_lines

import re

_BASE64_PAYLOAD_RE = re.compile(
    r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+",
    re.IGNORECASE,
)


def collect_direct_translation_items(
    parse_result: DocumentParseResult,
) -> List[TranslationItem]:
    """
    直接从 MinerU 解析结果全量收集所有待翻译单元（非表格行 + 表格全部单元格），
    不经 Tesseract 二次反查，最大限度避免内容遗漏。
    """
    items: List[TranslationItem] = []
    for page in parse_result.pages:
        for block in page.blocks:
            if block.type == BlockType.TABLE and block.table_cells:
                for idx, cell in enumerate(block.table_cells):
                    if cell.embedded_images:
                        continue
                    txt = (cell.text or "").strip()
                    txt = _BASE64_PAYLOAD_RE.sub("", txt).strip()
                    if not txt or is_non_translatable(txt):
                        continue
                    items.append(
                        TranslationItem(
                            id=f"{block.id}_cell_{idx}",
                            page_idx=page.page_idx,
                            source_text=txt,
                            bbox=cell.bbox or block.bbox,
                            block_type="table",
                        )
                    )
            else:
                for line in block.lines:
                    txt = (line.text or "").strip()
                    if not txt or is_non_translatable(txt):
                        continue
                    items.append(
                        TranslationItem(
                            id=line.id,
                            page_idx=page.page_idx,
                            source_text=txt,
                            bbox=line.bbox,
                            block_type=block.type.value,
                        )
                    )
    return items


def _clamp_box(bbox: BBox, width: int, height: int) -> Tuple[int, int, int, int]:
    x0 = max(0, min(width - 1, int(round(bbox.x0))))
    y0 = max(0, min(height - 1, int(round(bbox.y0))))
    x1 = max(x0 + 1, min(width, int(round(bbox.x1))))
    y1 = max(y0 + 1, min(height, int(round(bbox.y1))))
    return (x0, y0, x1, y1)


def _safe_expanded_box(
    box: Tuple[int, int, int, int],
    blockers: List[Tuple[Tuple[int, int, int, int], str]],
    width: int,
    height: int,
) -> Tuple[Tuple[int, int, int, int], List[str]]:
    """Expand a text box into nearby whitespace without crossing neighboring boxes."""
    x0, y0, x1, y1 = box
    source = BBox.from_sequence(box)
    if source.width <= 0 or source.height <= 0:
        return box, []

    # Limit growth to twice the source dimensions, then tighten against page content.
    bounds = [
        max(0.0, x0 - source.width / 2),
        max(0.0, y0 - source.height / 2),
        min(float(width), x1 + source.width / 2),
        min(float(height), y1 + source.height / 2),
    ]
    conflicts: List[str] = []

    for other_box, other_id in blockers:
        other = BBox.from_sequence(other_box)
        if source.intersects(other):
            conflicts.append(other_id)
            continue

        horizontal_overlap = min(source.x1, other.x1) > max(source.x0, other.x0)
        vertical_overlap = min(source.y1, other.y1) > max(source.y0, other.y0)

        if vertical_overlap:
            axis = "x"
        elif horizontal_overlap:
            axis = "y"
        else:
            x_gap = max(other.x0 - source.x1, source.x0 - other.x1, 0)
            y_gap = max(other.y0 - source.y1, source.y0 - other.y1, 0)
            axis = "x" if x_gap <= y_gap else "y"

        if axis == "x":
            if other.x1 <= source.x0:
                bounds[0] = max(bounds[0], (other.x1 + source.x0) / 2 + 1)
            else:
                bounds[2] = min(bounds[2], (source.x1 + other.x0) / 2 - 1)
        elif other.y1 <= source.y0:
            bounds[1] = max(bounds[1], (other.y1 + source.y0) / 2 + 1)
        else:
            bounds[3] = min(bounds[3], (source.y1 + other.y0) / 2 - 1)

    if conflicts:
        return box, conflicts

    expanded = (
        max(0, min(x0, int(bounds[0]))),
        max(0, min(y0, int(bounds[1]))),
        min(width, max(x1, int(bounds[2]))),
        min(height, max(y1, int(bounds[3]))),
    )
    return expanded, []


def _resize_box_away_from_neighbors(
    box: Tuple[int, int, int, int],
    blockers: List[Tuple[Tuple[int, int, int, int], str]],
) -> Tuple[Tuple[int, int, int, int], List[str]]:
    """Trim overlapping edges to the largest available rectangle outside neighbors."""
    x0, y0, x1, y1 = box
    unresolved: List[str] = []

    for other_box, other_id in blockers:
        other = BBox.from_sequence(other_box)
        current = BBox.from_sequence((x0, y0, x1, y1))
        if not current.intersects(other):
            continue

        candidates = [
            (x0, y0, min(x1, int(other.x0) - 1), y1),
            (max(x0, int(other.x1) + 1), y0, x1, y1),
            (x0, y0, x1, min(y1, int(other.y0) - 1)),
            (x0, max(y0, int(other.y1) + 1), x1, y1),
        ]
        candidates = [
            candidate
            for candidate in candidates
            if candidate[2] - candidate[0] >= 4
            and candidate[3] - candidate[1] >= 4
            and not BBox.from_sequence(candidate).intersects(other)
        ]
        if not candidates:
            unresolved.append(other_id)
            continue

        x0, y0, x1, y1 = max(
            candidates,
            key=lambda candidate: (candidate[2] - candidate[0]) * (candidate[3] - candidate[1]),
        )

    return (x0, y0, x1, y1), unresolved


def _draw_text_on_white(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    text: str,
    fonts,
    is_cjk: bool,
    min_font_size: int = 6,
    centered: bool = False,
) -> Image.Image:
    x0, y0, x1, y1 = box
    w, h = max(4, x1 - x0), max(4, y1 - y0)
    fitted = _fit_lines_in_box(text, width=w, height=h, fonts=fonts, cjk=is_cjk, minimum=max(6, min_font_size))
    if fitted is None:
        size, wrapped_lines = max(6, min_font_size), [text]
    else:
        size, wrapped_lines = fitted

    font = fonts.get_font(size, is_cjk=is_cjk)
    metrics = [font.getbbox(ln or "A") for ln in wrapped_lines]
    line_hs = [max(1, b_ - t_) for _, t_, _, b_ in metrics]
    step = max(max(line_hs), int(round(size * 1.15))) if len(wrapped_lines) > 1 else line_hs[0]
    total_h = step * (len(wrapped_lines) - 1) + line_hs[-1]
    start_y = max(0, (h - total_h) // 2)

    drawn_lines = []
    for idx, (ln, (l_, t_, r_, _)) in enumerate(zip(wrapped_lines, metrics)):
        lw = r_ - l_
        ox = (max(0, (w - lw) // 2) if centered else 0) - l_
        oy = start_y + idx * step - t_
        drawn_lines.append((ox, oy, ln, size))

    crop = canvas.crop(box).convert("RGB")
    rendered = render_blended_lines(
        crop,
        drawn_lines,
        color=(22, 22, 22),
        fonts=fonts,
        is_cjk=is_cjk,
        blur_sigma=0.0,
        supersample=2,
    )
    canvas.paste(rendered, (x0, y0))
    return canvas


def reconstruct_page_direct(
    orig_img: Image.Image,
    doc_page: DocumentPage,
    translation_map: Dict[str, str],
    fonts,
    is_cjk: bool,
    min_font_size: int = 6,
) -> Tuple[Image.Image, List[Tuple[Tuple[int, int, int, int], str]], List[Tuple[int, int, int, int]], List[dict]]:
    """
    路线 2A（direct）：MiddleJson 全量直映原图 + 整表原位高清重绘 + 红章顶层回叠。
    返回 (rendered_image, searchable_entries, write_boxes, status_fields)。
    """
    canvas = orig_img.copy().convert("RGB")
    sx = orig_img.width / max(1.0, doc_page.width)
    sy = orig_img.height / max(1.0, doc_page.height)

    searchable: List[Tuple[Tuple[int, int, int, int], str]] = []
    write_boxes: List[Tuple[int, int, int, int]] = []
    fields: List[dict] = []
    line_boxes = [
        (line, _clamp_box(line.bbox.scale(sx, sy), orig_img.width, orig_img.height))
        for candidate_block in doc_page.blocks
        if candidate_block.type != BlockType.IMAGE
        and not (candidate_block.type == BlockType.TABLE and candidate_block.table_cells)
        for line in candidate_block.lines
        if (line.text or "").strip()
    ]
    fixed_blockers = [
        (_clamp_box(block.bbox.scale(sx, sy), orig_img.width, orig_img.height), block.id)
        for block in doc_page.blocks
        if block.type == BlockType.IMAGE or (block.type == BlockType.TABLE and block.table_cells)
    ]

    for block in doc_page.blocks:
        if block.type == BlockType.IMAGE:
            continue

        if block.type == BlockType.TABLE and block.table_cells:
            tbox = _clamp_box(block.bbox.scale(sx, sy), orig_img.width, orig_img.height)
            cell_texts: Dict[int, str] = {}
            any_translated = False
            for idx, cell in enumerate(block.table_cells):
                cid = f"{block.id}_cell_{idx}"
                src = (cell.text or "").strip()
                tgt = translation_map.get(cid, src)
                cell_texts[idx] = tgt
                if tgt != src:
                    any_translated = True
            if not any_translated:
                fields.append(dict(id=block.id, source=block.text[:60], box=tbox, status="protected", method="direct_table"))
                continue

            table_patch = render_translated_table_patch(
                orig_img=orig_img,
                table_box=tbox,
                table_cells=block.table_cells,
                cell_texts=cell_texts,
                fonts=fonts,
                is_cjk=is_cjk,
                min_font_size=min_font_size,
                clean_white_bg=False,
                preserve_red_stamps=True,
            )
            canvas.paste(table_patch, tbox[:2])
            write_boxes.append(tbox)
            joined = " ".join(v for v in cell_texts.values() if v)
            searchable.append((tbox, joined))
            fields.append(dict(id=block.id, source=block.text[:60], target=joined[:60], box=tbox, status="rendered", method="direct_table"))
            continue

        # 非表格块：直接按 MinerU 自带行坐标 1:1 映射贴回，零二次反查、零误杀
        for line in block.lines:
            src = (line.text or "").strip()
            if not src:
                continue
            lbox = _clamp_box(line.bbox.scale(sx, sy), orig_img.width, orig_img.height)
            if is_non_translatable(src):
                fields.append(dict(id=line.id, source=src, box=lbox, status="protected", method="direct_line"))
                continue
            tgt = translation_map.get(line.id, src)
            if tgt == src:
                fields.append(dict(id=line.id, source=src, box=lbox, status="model_identity", method="direct_line"))
                continue

            neighbor_boxes = [
                (other_box, other_line.id or "neighbor_line")
                for other_line, other_box in line_boxes
                if other_line is not line
            ]
            blockers = [*neighbor_boxes, *fixed_blockers]
            resized_box, remaining_conflicts = _resize_box_away_from_neighbors(lbox, blockers)
            if remaining_conflicts:
                fields.append(
                    dict(
                        id=line.id,
                        source=src,
                        target=tgt,
                        box=lbox,
                        status="neighbor_box_overlap",
                        conflicts=remaining_conflicts,
                        method="direct_line",
                    )
                )
                continue

            expanded_box, _ = _safe_expanded_box(
                resized_box,
                blockers,
                orig_img.width,
                orig_img.height,
            )

            centered = block.type == BlockType.TITLE and abs((lbox[0] + lbox[2]) / 2 - orig_img.width / 2) < orig_img.width * 0.14
            diag: dict = {}
            original_box = lbox
            lbox = resized_box
            patch_box = lbox
            resized_from = original_box if resized_box != original_box else None
            patch = cell_patch(
                orig_img, patch_box, tgt, fonts, is_cjk, min_font_size,
                centered=centered, diagnostics=diag,
            )
            expanded_from = None
            if patch is None and diag.get("render_reason") == "too_large" and expanded_box != patch_box:
                expanded_diag: dict = {}
                patch = cell_patch(
                    orig_img,
                    expanded_box,
                    tgt,
                    fonts,
                    is_cjk,
                    min_font_size,
                    centered=centered,
                    diagnostics=expanded_diag,
                )
                if patch is not None:
                    lbox = expanded_box
                    diag = expanded_diag
                    expanded_from = original_box if lbox != original_box else patch_box

            # 若仅因字略大失败，放宽到 6px 保底，避免内容缺失
            if patch is None and diag.get("render_reason") == "too_large" and min_font_size > 6:
                patch = cell_patch(orig_img, lbox, tgt, fonts, is_cjk, 6, centered=centered, diagnostics=diag)

            if patch is not None:
                canvas.paste(patch, lbox[:2])
                write_boxes.append(lbox)
                searchable.append((lbox, tgt))
                field = dict(id=line.id, source=src, target=tgt, box=lbox, status="rendered", method="direct_line")
                if resized_from is not None:
                    field["resized_from"] = resized_from
                if expanded_from is not None:
                    field["expanded_from"] = expanded_from
                fields.append(field)
            else:
                fields.append(
                    dict(
                        id=line.id,
                        source=src,
                        target=tgt,
                        box=lbox,
                        status=diag.get("render_reason", "layout_review"),
                        method="direct_line",
                    )
                )

    return canvas, searchable, write_boxes, fields


def reconstruct_page_mineru_original(
    orig_img: Image.Image,
    doc_page: DocumentPage,
    translation_map: Dict[str, str],
    fonts,
    is_cjk: bool,
    min_font_size: int = 6,
) -> Tuple[Image.Image, List[Tuple[Tuple[int, int, int, int], str]], List[Tuple[int, int, int, int]], List[dict]]:
    """
    路线 1（mineru_original）：仿 MinerU 3.4.5 PdfLayout.ORIGINAL，在等尺寸纯白画布上按原始 bbox
    精确重建所有翻译块与表格（图片块贴回原图裁片），0 黑边、0 残留、内容 100% 覆盖。
    """
    canvas = Image.new("RGB", orig_img.size, (255, 255, 255))
    sx = orig_img.width / max(1.0, doc_page.width)
    sy = orig_img.height / max(1.0, doc_page.height)

    searchable: List[Tuple[Tuple[int, int, int, int], str]] = []
    fields: List[dict] = []

    for block in doc_page.blocks:
        bbox = _clamp_box(block.bbox.scale(sx, sy), orig_img.width, orig_img.height)

        if block.type == BlockType.IMAGE:
            crop = orig_img.crop(bbox).convert("RGB")
            canvas.paste(crop, bbox[:2])
            fields.append(dict(id=block.id, source="[IMAGE]", box=bbox, status="rendered", method="mineru_original_image"))
            continue

        if block.type == BlockType.TABLE and block.table_cells:
            cell_texts = {
                idx: translation_map.get(f"{block.id}_cell_{idx}", (cell.text or "").strip())
                for idx, cell in enumerate(block.table_cells)
            }
            table_patch = render_translated_table_patch(
                orig_img=orig_img,
                table_box=bbox,
                table_cells=block.table_cells,
                cell_texts=cell_texts,
                fonts=fonts,
                is_cjk=is_cjk,
                min_font_size=min_font_size,
                clean_white_bg=True,
                preserve_red_stamps=False,
            )
            canvas.paste(table_patch, bbox[:2])
            joined = " ".join(v for v in cell_texts.values() if v)
            searchable.append((bbox, joined))
            fields.append(dict(id=block.id, source=block.text[:60], target=joined[:60], box=bbox, status="rendered", method="mineru_original_table"))
            continue

        for line in block.lines:
            src = (line.text or "").strip()
            if not src:
                continue
            lbox = _clamp_box(line.bbox.scale(sx, sy), orig_img.width, orig_img.height)
            tgt = translation_map.get(line.id, src)
            centered = block.type == BlockType.TITLE and abs((lbox[0] + lbox[2]) / 2 - orig_img.width / 2) < orig_img.width * 0.14
            _draw_text_on_white(canvas, lbox, tgt, fonts, is_cjk, min_font_size=min_font_size, centered=centered)
            searchable.append((lbox, tgt))
            fields.append(dict(id=line.id, source=src, target=tgt, box=lbox, status="rendered", method="mineru_original_line"))

    # 整页重建，覆盖整页区域
    write_boxes = [(0, 0, orig_img.width, orig_img.height)]
    return canvas, searchable, write_boxes, fields
