"""高精度文本擦除掩膜生成器：支持笔画级分割 + 抗锯齿膨胀 + 表格线/印章保护。"""
from __future__ import annotations

from typing import List, Optional, Tuple

import numpy as np
from PIL import Image, ImageChops, ImageDraw

from src.config.settings import settings
from src.inpainting.feature_protector import FeatureProtector
from src.schemas.bbox import BBox


def estimate_local_bg_color(rgb_arr: np.ndarray, pad: int = 3) -> np.ndarray:
    """从局部区域外圈边缘采样估计背景色（对渐变、彩色底表头均有效）。"""
    h, w = rgb_arr.shape[:2]
    if h <= 2 * pad or w <= 2 * pad:
        return np.median(rgb_arr.reshape(-1, 3), axis=0)
    border = np.concatenate(
        [
            rgb_arr[:pad, :, :].reshape(-1, 3),
            rgb_arr[-pad:, :, :].reshape(-1, 3),
            rgb_arr[pad:-pad, :pad, :].reshape(-1, 3),
            rgb_arr[pad:-pad, -pad:, :].reshape(-1, 3),
        ],
        axis=0,
    )
    return np.median(border, axis=0)


def build_region_stroke_mask(
    crop_rgb: np.ndarray,
    dilation_px: int = 4,
    bg_color: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    在单个文本框裁图内生成笔画级二值掩膜（255=文字笔画及抗锯齿边缘，0=背景）。
    同时支持白底黑字、灰底黑字、彩底白字/深色字。
    返回 (stroke_mask_uint8, estimated_bg_rgb)。
    """
    import cv2

    h, w = crop_rgb.shape[:2]
    if h == 0 or w == 0:
        return np.zeros((h, w), dtype=np.uint8), np.array([255.0, 255.0, 255.0])

    if bg_color is None:
        bg_color = estimate_local_bg_color(crop_rgb)

    # 1. 欧氏色彩距离：同时捕获深色字和彩底反白字
    diff = crop_rgb.astype(np.float32) - bg_color.astype(np.float32)
    color_dist = np.linalg.norm(diff, axis=2)

    # 自适应距离阈值：根据局部噪声底噪动态设定，避免漏掉浅色抗锯齿边缘
    bg_noise = float(np.percentile(color_dist, 35))
    dist_thresh = max(18.0, min(48.0, bg_noise + 16.0))
    dist_mask = (color_dist > dist_thresh).astype(np.uint8) * 255

    # 2. 局部自适应亮度阈值（补充阴影不均时的细笔画）
    gray = cv2.cvtColor(crop_rgb, cv2.COLOR_RGB2GRAY)
    bg_luma = float(0.299 * bg_color[0] + 0.587 * bg_color[1] + 0.114 * bg_color[2])
    block_size = max(11, (min(h, w) // 2) | 1)
    block_size = min(block_size, 31)
    if bg_luma >= 128.0:
        adapt_mask = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, block_size, 9
        )
    else:
        adapt_mask = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block_size, -9
        )

    # 仅保留既符合自适应对比度又与背景色有一定差异的像素，防止纸张纹理误触发
    combined = cv2.bitwise_or(dist_mask, cv2.bitwise_and(adapt_mask, (color_dist > 12.0).astype(np.uint8) * 255))

    # 3. 形态学膨胀：彻底吞噬文字周围抗锯齿虚影（halo）
    k_size = max(3, int(dilation_px) | 1)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_size, k_size))
    stroke_mask = cv2.dilate(combined, kernel, iterations=1)
    return stroke_mask, bg_color


class MaskGenerator:
    """负责根据文字坐标生成高保真 Inpainting 掩膜。"""

    def __init__(
        self,
        dilation_px: Optional[int] = None,
        preserve_tables: Optional[bool] = None,
        preserve_stamps: Optional[bool] = None,
    ):
        self.dilation_px = settings.MASK_DILATION_PX if dilation_px is None else dilation_px
        self.preserve_tables = settings.PRESERVE_TABLE_LINES if preserve_tables is None else preserve_tables
        self.preserve_stamps = settings.PRESERVE_STAMPS if preserve_stamps is None else preserve_stamps

    def generate_mask(
        self,
        image: Image.Image,
        bboxes: List[BBox],
        stroke_level: bool = True,
    ) -> Image.Image:
        """
        生成单通道灰度掩膜 (L模式)：
        - 255: 待擦除的文字笔画及抗锯齿边缘
        - 0: 需保留的背景底色、表格线与印章
        """
        w, h = image.size
        if not bboxes:
            return Image.new("L", (w, h), 0)

        use_stroke = stroke_level
        if use_stroke:
            try:
                import cv2  # noqa: F401
            except ImportError:
                use_stroke = False

        if use_stroke:
            img_rgb = np.array(image.convert("RGB"))
            full_mask = np.zeros((h, w), dtype=np.uint8)
            pad = max(4, self.dilation_px + 2)
            for box in bboxes:
                x0 = max(0, int(box.x0) - 2)
                y0 = max(0, int(box.y0) - 2)
                x1 = min(w, int(box.x1) + 2)
                y1 = min(h, int(box.y1) + 2)
                if x1 <= x0 or y1 <= y0:
                    continue
                px0, py0 = max(0, x0 - pad), max(0, y0 - pad)
                px1, py1 = min(w, x1 + pad), min(h, y1 + pad)
                bg_color = estimate_local_bg_color(img_rgb[py0:py1, px0:px1])
                stroke, _ = build_region_stroke_mask(
                    img_rgb[y0:y1, x0:x1],
                    dilation_px=self.dilation_px,
                    bg_color=bg_color,
                )
                full_mask[y0:y1, x0:x1] = np.maximum(full_mask[y0:y1, x0:x1], stroke)
            mask = Image.fromarray(full_mask).convert("L")
        else:
            mask = Image.new("L", (w, h), 0)
            draw = ImageDraw.Draw(mask)
            for box in bboxes:
                dilated = box.dilate(self.dilation_px, max_w=w, max_h=h)
                draw.rectangle(dilated.as_int_tuple(), fill=255)

        if self.preserve_tables:
            table_mask = FeatureProtector.detect_table_lines(image)
            mask = ImageChops.subtract(mask, table_mask)

        if self.preserve_stamps:
            stamp_mask = FeatureProtector.detect_red_stamps(image)
            mask = ImageChops.subtract(mask, stamp_mask)

        return mask
