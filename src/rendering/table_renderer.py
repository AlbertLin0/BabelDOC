"""高保真局部单元格与文本框原位替换渲染器：笔画级无痕擦除 + 多行智能折行 + 视觉融合。"""
from __future__ import annotations

import re
import unicodedata
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw

from src.inpainting.inpainter import Inpainter
from src.typography.style_matcher import (
    estimate_scan_blur_sigma,
    extract_ink_color,
    infer_alignment,
    render_blended_lines,
)

_SHARED_INPAINTER: Optional[Inpainter] = None


def _get_inpainter() -> Inpainter:
    global _SHARED_INPAINTER
    if _SHARED_INPAINTER is None:
        _SHARED_INPAINTER = Inpainter()
    return _SHARED_INPAINTER


def rejected(reason, diagnostics):
    if diagnostics is not None:
        diagnostics["render_reason"] = reason
    return None


def _has_red_stamp(rgb_arr: np.ndarray) -> bool:
    """仅检测真正的红色公章/印泥像素，不再误拒蓝底表头、灰底单元格或复写蓝字。"""
    if rgb_arr.size == 0:
        return False
    r = rgb_arr[:, :, 0].astype(np.int16)
    g = rgb_arr[:, :, 1].astype(np.int16)
    b = rgb_arr[:, :, 2].astype(np.int16)
    red_pixels = (r > 145) & ((r - g) > 45) & ((r - b) > 45)
    # 至少形成一定面积（>18像素且占比>1.2%）才判定为公章，防止个别扫描噪点误拦截
    count = int(np.sum(red_pixels))
    return count >= 18 and (count / max(1, rgb_arr.shape[0] * rgb_arr.shape[1])) >= 0.012


def _wrap_tokens(text: str) -> List[str]:
    """区分 CJK/泰文逐字符簇与西文逐单词切分。"""
    result: List[str] = []
    for part in re.findall(r"\s+|\S+", text):
        if any("\u0e00" <= c <= "\u0e7f" or "\u3000" <= c <= "\ud7ff" or "\u4e00" <= c <= "\u9fff" for c in part):
            cluster = ""
            for c in part:
                if cluster and not unicodedata.category(c).startswith("M"):
                    result.append(cluster)
                    cluster = ""
                cluster += c
            if cluster:
                result.append(cluster)
        else:
            result.append(part)
    return result


def _wrap_to_width(text: str, font, max_width: int) -> Optional[List[str]]:
    """按像素宽自动折行；若单个不可拆分词超过宽度则返回 None。"""
    units = _wrap_tokens(text.strip())
    if not units:
        return [""]
    lines: List[str] = []
    curr = ""
    for u in units:
        cand = (curr + u).lstrip()
        l, _, r, _ = font.getbbox(cand)
        if r - l <= max_width:
            curr = cand
        else:
            if curr:
                lines.append(curr.rstrip())
                curr = u.lstrip()
                if curr:
                    l2, _, r2, _ = font.getbbox(curr)
                    if r2 - l2 > max_width:
                        return None
            else:
                return None
    if curr:
        lines.append(curr.rstrip())
    return lines


def _fit_lines_in_box(
    text: str,
    width: int,
    height: int,
    fonts,
    cjk: bool,
    minimum: int,
    max_size: Optional[int] = None,
    line_spacing: float = 1.15,
) -> Optional[Tuple[int, List[str]]]:
    """
    二分/递减求解容器内最佳字号与折行方案：
    1. 优先尝试单行大字号；
    2. 若单行字号过小或装不下，自动尝试多行智能折行以获得更舒适可读的字号。
    """
    cap = min(max_size or 64, max(minimum, height + 2))
    best_single: Optional[Tuple[int, List[str]]] = None
    for size in range(cap, minimum - 1, -1):
        font = fonts.get_font(size, is_cjk=cjk)
        l, t, r, b = font.getbbox(text)
        if r - l <= width and b - t <= height:
            best_single = (size, [text])
            break

    # 若单行已经足够清晰（字号 >= 高度的 50% 且 >= 11px），直接使用单行
    if best_single and best_single[0] >= max(11, int(height * 0.50)):
        return best_single

    # 否则尝试多行折行，看能否获得更大的字号
    best_multi: Optional[Tuple[int, List[str]]] = best_single
    min_multi_size = (best_single[0] + 1) if best_single else minimum
    if height >= 2 * minimum:
        for size in range(min(cap, max(minimum, height // 2 + 2)), min_multi_size - 1, -1):
            font = fonts.get_font(size, is_cjk=cjk)
            wrapped = _wrap_to_width(text, font, width)
            if not wrapped:
                continue
            line_heights = []
            for ln in wrapped:
                _, t, _, b = font.getbbox(ln or "A")
                line_heights.append(max(1, b - t))
            step = max(max(line_heights), int(round(size * line_spacing)))
            total_h = step * (len(wrapped) - 1) + line_heights[-1]
            if total_h <= height:
                best_multi = (size, wrapped)
                break

    return best_multi


def cell_patch(
    original,
    box,
    text,
    fonts,
    cjk,
    minimum,
    ruled=False,
    centered=False,
    draw_band=None,
    diagnostics=None,
    font_size_cap: Optional[int] = None,
):
    crop = original.crop(box).convert("RGB")
    w, h = crop.size
    if w <= 1 or h <= 1:
        return rejected("empty_box", diagnostics)

    offset_y, limit_y = draw_band or (0, h)
    band_height = max(1, limit_y - offset_y)
    crop_np = np.asarray(crop)

    # 仅保护红色公章区域，放开蓝底/灰底表头及彩色文字
    if _has_red_stamp(crop_np):
        return rejected("colored_ink", diagnostics)

    # 1. 求解最佳字号与折行方案（同时支持单行与多行自适应折行）
    fitted = _fit_lines_in_box(
        text,
        width=w,
        height=band_height,
        fonts=fonts,
        cjk=cjk,
        minimum=minimum,
        max_size=font_size_cap,
    )
    if fitted is None:
        return rejected("too_large", diagnostics)

    size, wrapped_lines = fitted
    if len(wrapped_lines) > 1 and diagnostics is not None:
        diagnostics["layout"] = "wrapped"

    # 2. 使用笔画级无痕擦除（带上下文外扩 + 羽化修复，消除毛边与矩形补丁感）
    inpainter = _get_inpainter()
    clean_crop, stroke_mask, bg_color = inpainter.clean_crop(original, box, extra_pad=8)

    # 3. 提取真实原文字颜色、对齐方式与扫描件柔和度
    ink_color = extract_ink_color(crop_np, stroke_mask, bg_color)
    align = "center" if centered else infer_alignment(stroke_mask, default="left")
    blur_sigma = estimate_scan_blur_sigma(crop_np)

    # 4. 计算每行精确绘制坐标
    font = fonts.get_font(size, is_cjk=cjk)
    metrics = [font.getbbox(ln or "A") for ln in wrapped_lines]
    line_hs = [max(1, b - t) for _, t, _, b in metrics]
    step = max(max(line_hs), int(round(size * 1.15))) if len(wrapped_lines) > 1 else line_hs[0]
    total_h = step * (len(wrapped_lines) - 1) + line_hs[-1]
    start_y = offset_y + max(0, (band_height - total_h) // 2)

    drawn_lines = []
    for idx, (ln, (left, top, right, _)) in enumerate(zip(wrapped_lines, metrics)):
        lw = right - left
        if align == "center":
            ox = max(0, (w - lw) // 2) - left
        elif align == "right":
            ox = max(0, w - lw) - left
        else:
            ox = -left
        oy = start_y + idx * step - top
        drawn_lines.append((ox, oy, ln, size))

    return render_blended_lines(
        clean_crop,
        drawn_lines,
        color=ink_color,
        fonts=fonts,
        is_cjk=cjk,
        blur_sigma=blur_sigma,
        supersample=2,
    )


def ruled_patch(original, record, text, fonts, cjk, minimum):
    """Erase ink in the sloping face, then fit the translation near its ink center."""
    import cv2

    polygon = np.array(record["polygon"], np.int32)
    left, top, width, height = cv2.boundingRect(polygon)
    crop = np.array(
        original.crop((left, top, left + width, top + height)).convert("RGB")
    )
    inside = np.zeros((height, width), np.uint8)
    cv2.fillConvexPoly(inside, polygon - (left, top), 255)
    inside = cv2.erode(
        inside, np.ones((3, 3), np.uint8), borderType=cv2.BORDER_CONSTANT, borderValue=0
    )
    x, y, r, b = record["box"]
    inside[:, : max(0, x - left - 4)] = 0
    inside[:, max(0, r - left + 4) :] = 0
    inside[: max(0, y - top - 12), :] = 0
    inside[max(0, b - top + 12) :, :] = 0
    channel = crop[:, :, 0]
    if not inside.any():
        return rejected("outside_face", record)
    paper = np.percentile(channel[inside > 0], 85)
    ink = ((channel < paper - 22) & (inside > 0)).astype(np.uint8) * 255
    if not ink.any():
        return rejected("no_source_ink", record)
    red = crop[:, :, 0].astype(float) - crop[:, :, 1]
    if np.sum((red > 45) & (inside > 0)) >= 18:
        return rejected("colored_ink", record)

    vertical = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, np.ones((max(14, int(height * 0.72)), 1), np.uint8)
    )
    horizontal = cv2.morphologyEx(
        ink, cv2.MORPH_OPEN, np.ones((1, max(36, int(width * 0.65))), np.uint8)
    )
    rules = cv2.dilate(vertical | horizontal, np.ones((1, 3), np.uint8))
    ink[rules > 0] = 0
    _, _, stats, _ = cv2.connectedComponentsWithStats(ink)
    glyphs = [s for s in stats[1:] if s[4] >= 4 and s[3] >= 3 and s[2] <= s[3] * 8]
    if not glyphs:
        return rejected("no_glyphs", record)
    ys, xs = np.nonzero(ink)
    cap = max(minimum, round(np.percentile([s[3] for s in glyphs], 75) * 1.35))
    cx, cy = np.median(xs), np.median(ys)
    ax, ay, ar, ab = record["cell_box"]

    fitted = _fit_lines_in_box(
        text,
        width=max(1, ar - ax),
        height=max(1, ab - ay),
        fonts=fonts,
        cjk=cjk,
        minimum=minimum,
        max_size=min(40, cap),
    )
    if fitted is None:
        return rejected("too_large", record)

    size, wrapped_lines = fitted
    font = fonts.get_font(size, is_cjk=cjk)
    metrics = [font.getbbox(ln or "A") for ln in wrapped_lines]
    line_ws = [r_ - l_ for l_, _, r_, _ in metrics]
    line_hs = [max(1, b_ - t_) for _, t_, _, b_ in metrics]
    block_w = max(line_ws)
    step = max(max(line_hs), int(round(size * 1.15))) if len(wrapped_lines) > 1 else line_hs[0]
    block_h = step * (len(wrapped_lines) - 1) + line_hs[-1]

    ox_base = int(np.clip(cx - block_w / 2, ax - left, max(ax - left, ar - left - block_w)))
    oy_base = int(np.clip(cy - block_h / 2, ay - top, max(ay - top, ab - top - block_h)))

    # 用实心墨迹包围盒直接覆盖为单元格纯净纸色（避开表格线），彻底杜绝空心笔画膨胀黑边
    solid_erase = np.zeros_like(ink)
    ix0, ix1 = max(0, int(xs.min()) - 3), min(width, int(xs.max()) + 4)
    iy0, iy1 = max(0, int(ys.min()) - 3), min(height, int(ys.max()) + 4)
    solid_erase[iy0:iy1, ix0:ix1] = 255
    clean_mask = solid_erase & inside & ~rules
    bg_pixels = crop[(inside > 0) & (clean_mask == 0)]
    bg_med = np.median(bg_pixels, axis=0) if len(bg_pixels) >= 8 else np.array([255, 255, 255])
    bg_std = float(np.mean(np.std(bg_pixels.astype(np.float32), axis=0))) if len(bg_pixels) >= 8 else 0.0
    if bg_std <= 14.0:
        clean = crop.copy()
        clean[clean_mask > 0] = np.clip(np.round(bg_med), 0, 255).astype(np.uint8)
    else:
        clean = Inpainter._telea_feathered_rgb(crop, clean_mask)
    color = extract_ink_color(crop, ink, bg_med)
    blur_sigma = estimate_scan_blur_sigma(crop)

    drawn_lines = []
    for idx, (ln, (l_, t_, r_, _)) in enumerate(zip(wrapped_lines, metrics)):
        lw = r_ - l_
        lx = ox_base + max(0, (block_w - lw) // 2) - l_
        ly = oy_base + idx * step - t_
        drawn_lines.append((lx, ly, ln, size))

    image = render_blended_lines(
        Image.fromarray(clean),
        drawn_lines,
        color=color,
        fonts=fonts,
        is_cjk=cjk,
        blur_sigma=blur_sigma,
        supersample=2,
    )
    output = np.array(image)
    output[rules > 0] = crop[rules > 0]
    changed = np.any(output != crop, axis=2)
    yy, xx = np.nonzero(changed)
    if not len(xx):
        return rejected("no_pixel_change", record)
    rect = (int(xx.min()), int(yy.min()), int(xx.max()) + 1, int(yy.max()) + 1)
    return Image.fromarray(output).crop(rect), (
        left + rect[0],
        top + rect[1],
        left + rect[2],
        top + rect[3],
    )
