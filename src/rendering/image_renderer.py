"""高保真单页图像渲染引擎。"""
from __future__ import annotations
from typing import List, Optional
from PIL import Image, ImageDraw

from src.typography.font_manager import FontManager
from src.typography.layout_solver import SolvedLayout


class ImageRenderer:
    """负责将求解后的排版信息高保真渲染到底图上。"""

    def __init__(self, font_manager: Optional[FontManager] = None):
        self.font_manager = font_manager or FontManager()

    def render(
        self,
        background: Image.Image,
        layouts: List[SolvedLayout],
        is_cjk: bool = True,
        debug_draw_box: bool = False
    ) -> Image.Image:
        """执行图层文本覆写渲染。"""
        canvas = background.copy()
        draw = ImageDraw.Draw(canvas)

        for layout in layouts:
            # 调试模式可选绘制排版几何框
            if debug_draw_box:
                draw.rectangle(layout.bbox.as_int_tuple(), outline="blue", width=1)

            font = self.font_manager.get_font(layout.font_size, is_cjk=is_cjk)
            for line in layout.lines:
                left,top,_,_=font.getbbox(line.text)
                draw.text(
                    (line.x-left, line.y-top),
                    line.text,
                    font=font,
                    fill=layout.color
                )

        return canvas
