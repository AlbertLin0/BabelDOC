"""多页文档组装与结果导出引擎。"""
from __future__ import annotations
from pathlib import Path
from typing import List, Union
from PIL import Image

from src.utils.image_utils import save_images_to_pdf, ensure_dir
from src.utils.logger import logger


class DocumentRenderer:
    """负责将多页渲染图像保存为对应格式的目标文档（PDF 或 图片）。"""

    @staticmethod
    def export(
        rendered_pages: List[Image.Image],
        output_path: Union[str, Path],
        original_ext: str = ".jpg"
    ) -> Path:
        """根据输出路径扩展名自动输出单图、多图或多页 PDF。"""
        out = Path(output_path)
        ensure_dir(out.parent)

        if not rendered_pages:
            raise ValueError("没有已渲染的页面图像可供导出")

        suffix = out.suffix.lower()
        if not suffix:
            suffix = original_ext.lower()
            out = out.with_suffix(suffix)

        if suffix == ".pdf":
            save_images_to_pdf(rendered_pages, out)
            logger.info("已生成多页 PDF: %s (共 %d 页)", out, len(rendered_pages))
        elif len(rendered_pages) == 1:
            rendered_pages[0].save(out)
            logger.info("已保存翻译图像: %s", out)
        else:
            # 多页但要求输出图片，自动按页码分段保存
            stem = out.stem
            parent = out.parent
            for idx, page_img in enumerate(rendered_pages):
                page_out = parent / f"{stem}_page_{idx+1}{suffix}"
                page_img.save(page_out)
            logger.info("已保存多页图像至目录: %s (共 %d 页)", parent, len(rendered_pages))

        return out
