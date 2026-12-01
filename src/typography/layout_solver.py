"""自适应排版与字号几何求解器。"""
from __future__ import annotations
from typing import List, Tuple, Optional
from pydantic import BaseModel
from PIL import ImageFont

from src.config.settings import settings
from src.schemas.bbox import BBox
from src.typography.font_manager import FontManager


class RenderLine(BaseModel):
    """单个可直接渲染的文本行。"""
    text: str
    x: float
    y: float
    font_size: int
    line_width: float
    line_height: float

    class Config:
        arbitrary_types_allowed = True


class SolvedLayout(BaseModel):
    """一个 BBox 内求解完成的完整排版结构。"""
    bbox: BBox
    lines: List[RenderLine]
    font_size: int
    color: Tuple[int, int, int]
    alignment: str

    class Config:
        arbitrary_types_allowed = True


class LayoutSolver:
    """求解原位文本替换排版的核心算法引擎。"""

    def __init__(self, font_manager: Optional[FontManager] = None):
        self.font_manager = font_manager or FontManager()
        self.min_font_size = settings.MIN_FONT_SIZE
        self.max_font_size = settings.MAX_FONT_SIZE
        self.line_spacing_ratio = settings.LINE_SPACING_RATIO

    def solve(
        self,
        text: str,
        bbox: BBox,
        color: Tuple[int, int, int] = (0, 0, 0),
        target_lang: str = "zh",
        alignment: str = "left"
    ) -> SolvedLayout:
        """
        核心自适应拟合求解：
        给定译文与原始 BBox，自动计算折行与最佳字号，使其严丝合缝贴入原区域。
        """
        text = text.strip()
        if not text:
            return SolvedLayout(bbox=bbox, lines=[], font_size=self.min_font_size, color=color, alignment=alignment)

        is_cjk = target_lang.lower().split("-")[0] in ("zh", "ja", "ko")
        bw, bh = bbox.width, bbox.height

        # 初始估计字号上限：通常行高不会超过 bbox 实际高度
        upper_bound = min(self.max_font_size, max(self.min_font_size, int(bh * 0.95)))
        lower_bound = self.min_font_size

        best_size = lower_bound
        best_lines: List[str] = []

        # 二分查找最佳字号
        low = lower_bound
        high = max(lower_bound, upper_bound)

        while low <= high:
            mid = (low + high) // 2
            font = self.font_manager.get_font(mid, is_cjk=is_cjk)
            wrapped = self._wrap_text(text, font, bw, is_cjk)

            line_h = mid * self.line_spacing_ratio
            total_h = len(wrapped) * line_h

            # 判断是否能容纳
            if total_h <= bh and all(self._get_text_width(font, l) <= bw for l in wrapped):
                best_size = mid
                best_lines = wrapped
                low = mid + 1  # 尝试更大更清晰的字号
            else:
                high = mid - 1  # 溢出，缩小字号

        # 若在最小字号下依然溢出高度，做保底折行或截断
        font = self.font_manager.get_font(best_size, is_cjk=is_cjk)
        line_h = best_size * self.line_spacing_ratio
        total_h = len(best_lines) * line_h

        # 计算垂直居中起始 Y 坐标
        start_y = bbox.y0 + max(0.0, (bh - total_h) / 2.0)

        render_lines: List[RenderLine] = []
        for idx, line_text in enumerate(best_lines):
            lw = self._get_text_width(font, line_text)
            curr_y = start_y + idx * line_h

            # 水平对齐
            if alignment == "center":
                curr_x = bbox.x0 + max(0.0, (bw - lw) / 2.0)
            elif alignment == "right":
                curr_x = bbox.x1 - lw
            else:  # left
                curr_x = bbox.x0

            render_lines.append(RenderLine(
                text=line_text,
                x=curr_x,
                y=curr_y,
                font_size=best_size,
                line_width=lw,
                line_height=line_h
            ))

        return SolvedLayout(
            bbox=bbox,
            lines=render_lines,
            font_size=best_size,
            color=color,
            alignment=alignment
        )

    def _wrap_text(
        self,
        text: str,
        font: ImageFont.FreeTypeFont,
        max_width: float,
        is_cjk: bool
    ) -> List[str]:
        """智能文本换行处理，区分 CJK 逐字符与西文逐单词。"""
        if max_width <= 10:
            return [text]

        lines: List[str] = []
        if is_cjk:
            # 中文/日韩逐字断句
            curr = ""
            for char in text:
                if char == "\n":
                    lines.append(curr)
                    curr = ""
                    continue
                test_str = curr + char
                if self._get_text_width(font, test_str) <= max_width:
                    curr = test_str
                else:
                    if curr:
                        lines.append(curr)
                    curr = char
            if curr:
                lines.append(curr)
        else:
            # 西文按空格断词
            words = text.split(" ")
            curr = ""
            for word in words:
                test_str = f"{curr} {word}".strip()
                if self._get_text_width(font, test_str) <= max_width:
                    curr = test_str
                else:
                    if curr:
                        lines.append(curr)
                    # 检查单个超长单词
                    if self._get_text_width(font, word) > max_width:
                        # 强行拆词
                        part = ""
                        for ch in word:
                            if self._get_text_width(font, part + ch) <= max_width:
                                part += ch
                            else:
                                if part:
                                    lines.append(part)
                                part = ch
                        curr = part
                    else:
                        curr = word
            if curr:
                lines.append(curr)

        return lines or [text]

    @staticmethod
    def _get_text_width(font: ImageFont.FreeTypeFont, text: str) -> float:
        """精确测算文本宽度。"""
        try:
            return font.getlength(text)
        except AttributeError:
            # 兼容旧版本 PIL
            bbox = font.getbbox(text)
            return float(bbox[2] - bbox[0])
