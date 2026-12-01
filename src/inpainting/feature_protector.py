"""特征保护器：保护表格线和红色印章不被文字擦除算法误抹。"""
from __future__ import annotations

from PIL import Image, ImageFilter


class FeatureProtector:
    """提取表格线与印章保护掩膜（255=需保护区域，0=背景）。"""

    @staticmethod
    def detect_table_lines(image: Image.Image) -> Image.Image:
        """
        检测横纵表格线。
        使用自适应阈值 + 形态学开运算，兼顾扫描件浅色线条与阴影背景。
        """
        try:
            import cv2
            import numpy as np

            img_rgb = np.array(image.convert("RGB"))
            gray = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2GRAY)

            # 自适应阈值对扫描件纸张渐变/暗角更鲁棒
            thresh = cv2.adaptiveThreshold(
                gray,
                255,
                cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                cv2.THRESH_BINARY_INV,
                25,
                10,
            )

            h_size = max(18, thresh.shape[1] // 28)
            v_size = max(18, thresh.shape[0] // 28)

            h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_size, 1))
            v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_size))

            h_lines = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, h_kernel)
            v_lines = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, v_kernel)

            table_mask = cv2.bitwise_or(h_lines, v_lines)
            # 微量膨胀 1px 防止擦除边缘啃食细表格线
            table_mask = cv2.dilate(table_mask, np.ones((3, 3), np.uint8), iterations=1)
            return Image.fromarray(table_mask).convert("L")

        except ImportError:
            gray = image.convert("L")
            edges = gray.filter(ImageFilter.FIND_EDGES)
            return edges.point(lambda p: 255 if p > 180 else 0)

    @staticmethod
    def detect_red_stamps(image: Image.Image) -> Image.Image:
        """
        提取红色公章/骑缝章掩膜。
        在 HSV 空间检测高饱和度红色像素并做轻微膨胀以保护印章边缘。
        """
        try:
            import cv2
            import numpy as np

            img_rgb = np.array(image.convert("RGB"))
            hsv = cv2.cvtColor(img_rgb, cv2.COLOR_RGB2HSV)

            mask1 = cv2.inRange(hsv, np.array([0, 55, 50]), np.array([12, 255, 255]))
            mask2 = cv2.inRange(hsv, np.array([168, 55, 50]), np.array([180, 255, 255]))
            stamp_mask = cv2.bitwise_or(mask1, mask2)
            # 去除孤立噪点并轻微外扩保护印章抗锯齿边缘
            kernel = np.ones((3, 3), np.uint8)
            stamp_mask = cv2.morphologyEx(stamp_mask, cv2.MORPH_OPEN, kernel)
            stamp_mask = cv2.dilate(stamp_mask, kernel, iterations=1)
            return Image.fromarray(stamp_mask).convert("L")

        except ImportError:
            r, g, b = image.convert("RGB").split()
            mask = Image.new("L", image.size, 0)
            pixels_r, pixels_g, pixels_b = r.load(), g.load(), b.load()
            mask_px = mask.load()
            w, h = image.size
            for y in range(h):
                for x in range(w):
                    pr, pg, pb = pixels_r[x, y], pixels_g[x, y], pixels_b[x, y]
                    if pr > 140 and (pr - pg) > 40 and (pr - pb) > 40:
                        mask_px[x, y] = 255
            return mask
