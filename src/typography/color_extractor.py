"""颜色提取器：从原始扫描件采样文字与背景的高保真真实色彩。"""
from __future__ import annotations
from typing import Tuple, List
from PIL import Image
from src.schemas.bbox import BBox


class ColorExtractor:
    """提取文字原色与背景色。"""

    @staticmethod
    def extract_colors(
        image: Image.Image,
        bbox: BBox
    ) -> Tuple[Tuple[int, int, int], Tuple[int, int, int]]:
        """
        采样 bbox 内图像，返回 ((text_r, text_g, text_b), (bg_r, bg_g, bg_b))。
        """
        w, h = image.size
        # 裁剪局部区域
        crop_box = (
            max(0, int(bbox.x0)),
            max(0, int(bbox.y0)),
            min(w, int(bbox.x1)),
            min(h, int(bbox.y1))
        )
        if crop_box[2] <= crop_box[0] or crop_box[3] <= crop_box[1]:
            return (0, 0, 0), (255, 255, 255)

        cropped = image.crop(crop_box)
        pixels = list(cropped.getdata())
        if not pixels:
            return (0, 0, 0), (255, 255, 255)

        # 计算各像素亮度: 0.299*R + 0.587*G + 0.114*B
        def get_lum(p: Tuple[int, ...]) -> float:
            return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2]

        sorted_pixels = sorted(pixels, key=get_lum)
        n = len(sorted_pixels)

        # 针对浅色底白纸（绝大多数发票、合同、小票）
        # 文字为亮度最低的 20% 像素；背景为亮度最高的 40% 像素
        dark_sample = sorted_pixels[: max(1, int(n * 0.2))]
        light_sample = sorted_pixels[max(0, int(n * 0.6)) :]

        text_r = int(sum(p[0] for p in dark_sample) / len(dark_sample))
        text_g = int(sum(p[1] for p in dark_sample) / len(dark_sample))
        text_b = int(sum(p[2] for p in dark_sample) / len(dark_sample))

        bg_r = int(sum(p[0] for p in light_sample) / len(light_sample))
        bg_g = int(sum(p[1] for p in light_sample) / len(light_sample))
        bg_b = int(sum(p[2] for p in light_sample) / len(light_sample))

        # 避免对比度极低导致文字不可见
        text_lum = 0.299 * text_r + 0.587 * text_g + 0.114 * text_b
        bg_lum = 0.299 * bg_r + 0.587 * bg_g + 0.114 * bg_b
        if abs(bg_lum - text_lum) < 30:
            # 强化对比度
            text_color = (0, 0, 0)
        else:
            text_color = (text_r, text_g, text_b)

        return text_color, (bg_r, bg_g, bg_b)
