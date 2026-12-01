"""字体资源管理与解析器。"""
from __future__ import annotations
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from PIL import ImageFont
from copy import copy
from src.config.languages import LANGUAGES, base_tag

from src.config.settings import settings
from src.utils.logger import logger


class FontManager:
    """负责跨平台加载匹配 TrueType / OpenType 字体。"""

    def __init__(self, font_dir: Optional[str] = None):
        self.font_dir = Path(font_dir or settings.FONT_DIR)
        self._font_cache: Dict[Tuple[str, int], ImageFont.FreeTypeFont] = {}
        self._resolved_cjk_path: Optional[str] = None
        self._resolved_latin_path: Optional[str] = None
        self._detect_system_fonts()

    def _detect_system_fonts(self) -> None:
        """多系统字体自发现机制。"""
        # 1. 查找项目 assets/fonts 目录
        if self.font_dir.exists():
            for f in self.font_dir.glob("*.[tT][tT][fFcC]"):
                if not self._resolved_cjk_path and any(k in f.name.lower() for k in ["cjk", "chinese", "sim", "yahei", "noto", "ping"]):
                    self._resolved_cjk_path = str(f)
                if not self._resolved_latin_path and any(k in f.name.lower() for k in ["arial", "helvetica", "dejavu"]):
                    self._resolved_latin_path = str(f)

        # 2. 查找操作系统常见字体
        cjk_candidates: List[str] = []
        latin_candidates: List[str] = []

        if sys.platform == "darwin":  # macOS
            cjk_candidates = [
                "/Library/Fonts/Arial Unicode.ttf",
                "/System/Library/Fonts/PingFang.ttc",
                "/System/Library/Fonts/Supplemental/Songti.ttc",
                "/System/Library/Fonts/STHeiti Light.ttc",
            ]
            latin_candidates = [
                "/System/Library/Fonts/Supplemental/Arial.ttf",
                "/System/Library/Fonts/Helvetica.ttc",
                "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
            ]
        elif sys.platform.startswith("linux"):
            cjk_candidates = [
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
                "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            ]
            latin_candidates = [
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            ]
        elif sys.platform == "win32":
            cjk_candidates = [
                "C:\\Windows\\Fonts\\msyh.ttc",
                "C:\\Windows\\Fonts\\simsun.ttc",
            ]
            latin_candidates = [
                "C:\\Windows\\Fonts\\arial.ttf",
            ]

        # 验证 CJK 字体可用性
        for p in cjk_candidates:
            if os.path.exists(p) and not self._resolved_cjk_path:
                try:
                    ImageFont.truetype(p, 12)
                    self._resolved_cjk_path = p
                    break
                except Exception:
                    continue

        # 验证西文字体可用性
        for p in latin_candidates:
            if os.path.exists(p) and not self._resolved_latin_path:
                try:
                    ImageFont.truetype(p, 12)
                    self._resolved_latin_path = p
                    break
                except Exception:
                    continue

        if not self._resolved_cjk_path:
            logger.warning("未检测到系统 CJK 中文字体，将使用系统默认字体或备选字体")
        else:
            logger.info("选用中文字体: %s", self._resolved_cjk_path)

        if not self._resolved_latin_path:
            self._resolved_latin_path = self._resolved_cjk_path

    def for_language(self, tag):
        """Pick a local font with actual glyph coverage without changing a shared pipeline."""
        lang = base_tag(tag)
        if lang not in LANGUAGES:
            return self
        candidate = self._resolved_cjk_path if lang == "zh" else self._resolved_latin_path
        paths = [candidate, *sorted(self.font_dir.glob("*")),
                 "/System/Library/Fonts/Supplemental/Thonburi.ttc",
                 "/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf",
                 "/usr/share/fonts/truetype/tlwg/Garuda.ttf",self._resolved_cjk_path]
        probe = LANGUAGES[lang][3]
        for path in paths:
            if not path or not Path(path).is_file():
                continue
            try:
                font = ImageFont.truetype(str(path),24)
            except OSError:
                continue
            missing = bytes(font.getmask(chr(0x10ffff)))
            if all(bytes(font.getmask(c)) != missing for c in probe):
                selected = copy(self)
                if lang == "zh":
                    selected._resolved_cjk_path = str(path)
                else:
                    selected._resolved_latin_path = str(path)
                return selected
        raise RuntimeError(f"缺少可显示 {tag} 的本地字体，请放入 {self.font_dir}")

    def get_font(
        self,
        size: int,
        is_cjk: bool = True
    ) -> ImageFont.FreeTypeFont:
        """获取指定字号的字体对象（带内存缓存）。"""
        font_path = self._resolved_cjk_path if is_cjk else self._resolved_latin_path
        if not font_path:
            # 降级使用 PIL load_default
            return ImageFont.load_default()

        key = (font_path, int(size))
        if key not in self._font_cache:
            try:
                self._font_cache[key] = ImageFont.truetype(font_path, int(size))
            except Exception as e:
                logger.warning("加载字体失败 %s (size=%d): %s，降级至系统默认", font_path, size, e)
                return ImageFont.load_default()
        return self._font_cache[key]
