"""视觉风格克隆与扫描质感融合渲染器：还原原字色、对齐方式与扫描光学柔和度。"""
from __future__ import annotations

from typing import List, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from src.config.settings import settings


def extract_ink_color(
    crop_rgb: np.ndarray,
    stroke_mask: np.ndarray,
    bg_color: np.ndarray,
) -> Tuple[int, int, int]:
    """
    提取真实原文字核心墨色：直接取全区域与背景色欧氏距离最大的前 8% 核心笔画像素中位数，
    避免被膨胀/抗锯齿浅灰像素拉浅成淡灰色，同时支持深色字与彩底反白字。
    """
    if crop_rgb.size == 0:
        return (28, 28, 28)

    all_px = crop_rgb.reshape(-1, 3)
    dists = np.linalg.norm(all_px.astype(np.float32) - bg_color.astype(np.float32), axis=1)
    # 仅保留真正远离背景色的墨迹像素
    ink_candidates = all_px[dists >= max(24.0, float(np.percentile(dists, 90)))]
    if len(ink_candidates) < 4:
        return (28, 28, 28)

    # 在墨迹候选中取对比度最强的前 50% 核心中心像素（彻底排除抗锯齿灰边）
    cand_dists = np.linalg.norm(ink_candidates.astype(np.float32) - bg_color.astype(np.float32), axis=1)
    core = ink_candidates[cand_dists >= np.percentile(cand_dists, 50)]
    if len(core) == 0:
        core = ink_candidates
    med = np.median(core, axis=0)
    return (int(np.clip(med[0], 0, 255)), int(np.clip(med[1], 0, 255)), int(np.clip(med[2], 0, 255)))


def infer_alignment(stroke_mask: np.ndarray, default: str = "left") -> str:
    """根据原文墨迹在框内的左右留白比例推断对齐方式（left / center / right）。"""
    h, w = stroke_mask.shape[:2]
    if w < 16 or not np.any(stroke_mask > 0):
        return default
    cols = np.flatnonzero(np.any(stroke_mask > 0, axis=0))
    if len(cols) == 0:
        return default
    left_margin = int(cols[0])
    right_margin = int(w - 1 - cols[-1])
    total_margin = left_margin + right_margin
    if total_margin < max(8, int(w * 0.12)):
        return default
    ratio = left_margin / max(1, total_margin)
    if 0.35 <= ratio <= 0.65:
        return "center"
    if ratio > 0.78:
        return "right"
    return "left"


def estimate_scan_blur_sigma(crop_rgb: np.ndarray) -> float:
    """
    通过局部拉普拉斯方差估算扫描件的光学柔和度：
    - 高清矢量/锐利图返回 0.0
    - 普通扫描件返回 0.25~0.50，使新渲染文字与扫描纸面自然融合
    """
    if not settings.ENABLE_VISUAL_BLENDING or crop_rgb.size == 0:
        return 0.0
    try:
        import cv2

        gray = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2GRAY)
        lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        if lap_var >= 900.0:
            return 0.0
        if lap_var >= 350.0:
            return 0.20
        return 0.30
    except Exception:
        return 0.0


def render_blended_lines(
    clean_bg: Image.Image,
    drawn_lines: List[Tuple[int, int, str, int]],
    color: Tuple[int, int, int],
    fonts,
    is_cjk: bool,
    blur_sigma: float = 0.0,
    supersample: int = 2,
) -> Image.Image:
    """
    使用 2x 超采样抗锯齿 + 扫描柔和度匹配将译文合成到干净底图上。
    drawn_lines: [(x, y, text, font_size), ...]
    """
    w, h = clean_bg.size
    scale = supersample if (settings.ENABLE_VISUAL_BLENDING and supersample > 1 and w * h < 4_000_000) else 1

    overlay = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    rgba_color = (int(color[0]), int(color[1]), int(color[2]), 255)

    for x, y, text, size in drawn_lines:
        if not text:
            continue
        font = fonts.get_font(max(1, int(round(size * scale))), is_cjk=is_cjk)
        draw.text((int(round(x * scale)), int(round(y * scale))), text, fill=rgba_color, font=font)

    if scale > 1:
        overlay = overlay.resize((w, h), Image.Resampling.LANCZOS)

    if blur_sigma > 0.05:
        overlay = overlay.filter(ImageFilter.GaussianBlur(radius=blur_sigma))

    base = clean_bg.convert("RGBA")
    composed = Image.alpha_composite(base, overlay)
    return composed.convert("RGB")
