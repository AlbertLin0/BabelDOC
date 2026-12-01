"""高保真整表原位重绘渲染器：直接根据 MinerU 表格 HTML 结构与译文在 table.bbox 内重绘整表，0 漏格、0 黑边，并自动回叠原图红章。"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

from src.inpainting.feature_protector import FeatureProtector
from src.schemas.document import TableCell
from src.rendering.table_renderer import _fit_lines_in_box
from src.typography.style_matcher import render_blended_lines


def _estimate_grid_geometry(
    cells: List[TableCell],
    width: int,
    height: int,
) -> Tuple[List[int], List[int]]:
    """
    根据所有单元格的行列跨度与译文长度，计算每列 X 边界和每行 Y 边界（精确填满 width x height）。
    """
    num_rows = max((c.row_idx + max(1, c.row_span) for c in cells), default=1)
    num_cols = max((c.col_idx + max(1, c.col_span) for c in cells), default=1)

    col_weights = np.ones(num_cols, dtype=np.float64) * 4.0
    row_weights = np.ones(num_rows, dtype=np.float64) * 1.0

    for c in cells:
        txt = (c.text or "").strip()
        if not txt:
            continue
        # 计算加权显示长度（CJK 字符按 1.8 宽度计）
        disp_len = sum(1.8 if ord(ch) > 127 else 1.0 for ch in txt)
        cspan = max(1, c.col_span)
        rspan = max(1, c.row_span)
        per_col = min(36.0, max(3.0, disp_len / cspan))
        for col in range(c.col_idx, min(num_cols, c.col_idx + cspan)):
            col_weights[col] = max(col_weights[col], per_col)
        # 长文本单元格所在行适当加高权重
        line_est = max(1.0, min(4.0, disp_len / max(8.0, per_col * 1.1)))
        for row in range(c.row_idx, min(num_rows, c.row_idx + rspan)):
            row_weights[row] = max(row_weights[row], line_est / rspan)

    # 限制列宽极端比例（防止某列被挤成一条缝）
    col_weights = np.clip(col_weights, col_weights.max() * 0.14, col_weights.max())
    row_weights = np.clip(row_weights, row_weights.max() * 0.35, row_weights.max())

    col_edges = [0]
    cum = 0.0
    total_cw = float(col_weights.sum())
    for w_val in col_weights[:-1]:
        cum += w_val
        col_edges.append(int(round(cum / total_cw * width)))
    col_edges.append(width)

    row_edges = [0]
    cum = 0.0
    total_rw = float(row_weights.sum())
    for h_val in row_weights[:-1]:
        cum += h_val
        row_edges.append(int(round(cum / total_rw * height)))
    row_edges.append(height)

    return col_edges, row_edges


def render_translated_table_patch(
    orig_img: Optional[Image.Image],
    table_box: Tuple[int, int, int, int],
    table_cells: List[TableCell],
    cell_texts: Dict[int, str],
    fonts,
    is_cjk: bool,
    min_font_size: int = 8,
    clean_white_bg: bool = False,
    preserve_red_stamps: bool = True,
) -> Image.Image:
    """
    将翻译后的整张表格精确渲染到 table_box 尺寸的图像块中：
    - 支持 rowspan / colspan 合并单元格；
    - 统一下限与表内字号协调，避免字号杂乱；
    - 自动提取原表纸色并绘制清晰细边框；
    - 当 orig_img 提供且 preserve_red_stamps=True 时，将原图红章透明回叠到最顶层。
    """
    x0, y0, x1, y1 = map(int, table_box)
    w = max(4, x1 - x0)
    h = max(4, y1 - y0)

    # 1. 采样原表底色（或白纸模式直接用纯白）
    orig_crop = None
    if orig_img is not None:
        orig_crop = orig_img.crop((x0, y0, x1, y1)).convert("RGB")
    if orig_crop is not None and not clean_white_bg:
        arr = np.asarray(orig_crop)
        # 取 85 分位亮度作为纯净纸张底色
        bg_rgb = tuple(int(v) for v in np.percentile(arr.reshape(-1, 3), 85, axis=0))
        if min(bg_rgb) < 200:
            bg_rgb = (252, 252, 252)
    else:
        bg_rgb = (255, 255, 255)

    canvas = Image.new("RGB", (w, h), bg_rgb)
    draw = ImageDraw.Draw(canvas)

    # 使用译文构造布局用 TableCell 副本以更准确分配列宽/行高
    layout_cells = [
        c.model_copy(update={"text": cell_texts.get(idx, c.text)})
        for idx, c in enumerate(table_cells)
    ]
    col_edges, row_edges = _estimate_grid_geometry(layout_cells, w, h)

    # 2. 统一表内基准字号上限（避免某几个短字格字号巨无霸）
    avg_row_h = h / max(1, len(row_edges) - 1)
    table_font_cap = max(min_font_size + 2, min(26, int(avg_row_h * 0.58)))

    border_color = (110, 110, 110) if not clean_white_bg else (90, 90, 90)
    header_fill = (244, 246, 249) if clean_white_bg else tuple(max(0, c - 8) for c in bg_rgb)
    ink_color = (24, 24, 24)

    drawn_lines: List[Tuple[int, int, str, int]] = []

    for idx, cell in enumerate(layout_cells):
        c0 = max(0, min(len(col_edges) - 2, cell.col_idx))
        c1 = max(c0 + 1, min(len(col_edges) - 1, cell.col_idx + max(1, cell.col_span)))
        r0 = max(0, min(len(row_edges) - 2, cell.row_idx))
        r1 = max(r0 + 1, min(len(row_edges) - 1, cell.row_idx + max(1, cell.row_span)))

        cx0, cx1 = col_edges[c0], col_edges[c1]
        cy0, cy1 = row_edges[r0], row_edges[r1]
        cw, ch = max(2, cx1 - cx0), max(2, cy1 - cy0)

        # 首行表头微浅底色增强层次
        if r0 == 0 and len(row_edges) > 2:
            draw.rectangle((cx0, cy0, cx1 - 1, cy1 - 1), fill=header_fill, outline=border_color, width=1)
        else:
            draw.rectangle((cx0, cy0, cx1 - 1, cy1 - 1), outline=border_color, width=1)

        if cell.embedded_images:
            if orig_crop is not None:
                rendered_original = orig_crop.crop((cx0, cy0, cx1, cy1))
                canvas.paste(rendered_original, (cx0, cy0))
                draw = ImageDraw.Draw(canvas)
            draw.rectangle((cx0, cy0, cx1 - 1, cy1 - 1), outline=border_color, width=1)
            continue

        text = (cell.text or "").strip()
        if not text:
            continue

        pad_x = max(3, min(8, cw // 14))
        pad_y = max(2, min(6, ch // 12))
        inner_w = max(4, cw - 2 * pad_x)
        inner_h = max(4, ch - 2 * pad_y)

        fitted = _fit_lines_in_box(
            text,
            width=inner_w,
            height=inner_h,
            fonts=fonts,
            cjk=is_cjk,
            minimum=max(6, min_font_size),
            max_size=table_font_cap,
        )
        if fitted is None:
            # 保底按最小字号强制单行截断绘制，绝不留空
            size = max(6, min_font_size)
            wrapped_lines = [text]
        else:
            size, wrapped_lines = fitted

        font = fonts.get_font(size, is_cjk=is_cjk)
        metrics = [font.getbbox(ln or "A") for ln in wrapped_lines]
        line_hs = [max(1, b_ - t_) for _, t_, _, b_ in metrics]
        step = max(max(line_hs), int(round(size * 1.15))) if len(wrapped_lines) > 1 else line_hs[0]
        total_h = step * (len(wrapped_lines) - 1) + line_hs[-1]
        start_y = cy0 + pad_y + max(0, (inner_h - total_h) // 2)

        # 表头与纯数字居中/右对齐，正文左对齐
        is_numeric = all(ch_ in "0123456789.,-+%$€£¥฿/ " for ch_ in text)
        align = "center" if r0 == 0 else ("right" if is_numeric else "left")

        for li, (ln, (l_, t_, r_, _)) in enumerate(zip(wrapped_lines, metrics)):
            lw = r_ - l_
            if align == "center":
                ox = cx0 + pad_x + max(0, (inner_w - lw) // 2) - l_
            elif align == "right":
                ox = cx0 + pad_x + max(0, inner_w - lw) - l_
            else:
                ox = cx0 + pad_x - l_
            oy = start_y + li * step - t_
            drawn_lines.append((ox, oy, ln, size))

    # 外框描边清晰收口
    draw.rectangle((0, 0, w - 1, h - 1), outline=border_color, width=1)

    # 3. 2x 超采样抗锯齿绘制所有表内文字
    rendered = render_blended_lines(
        canvas,
        drawn_lines,
        color=ink_color,
        fonts=fonts,
        is_cjk=is_cjk,
        blur_sigma=0.0,
        supersample=2,
    )

    # 4. 顶层透明回叠原图红色公章（保留扫描件签章真迹）
    if orig_crop is not None and preserve_red_stamps:
        stamp_mask = FeatureProtector.detect_red_stamps(orig_crop)
        stamp_arr = np.asarray(stamp_mask)
        if int(np.sum(stamp_arr > 0)) >= 20:
            out_arr = np.array(rendered)
            orig_arr = np.asarray(orig_crop)
            # 正片叠底混合红章，自然透出下方文字与表格线
            mask_bool = stamp_arr > 0
            out_arr[mask_bool] = (
                (out_arr[mask_bool].astype(np.float32) * orig_arr[mask_bool].astype(np.float32)) / 255.0
            ).astype(np.uint8)
            rendered = Image.fromarray(out_arr)

    return rendered
