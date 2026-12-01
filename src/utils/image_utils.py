"""图像与 PDF 常用处理工具。"""
from __future__ import annotations
import io
import os
from pathlib import Path
from typing import List, Union
from PIL import Image, ImageDraw
from src.schemas.bbox import BBox
from src.utils.logger import logger


def ensure_dir(dir_path: Union[str, Path]) -> Path:
    p = Path(dir_path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_image(image_path: Union[str, Path]) -> Image.Image:
    """安全读取图像并强制转换为 RGB 模式。"""
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"图像文件不存在: {path}")
    with Image.open(path) as img:
        return img.convert("RGB")



def image_to_pdf_bytes(image: Image.Image) -> bytes:
    """将单张 PIL Image 转换为 PDF 格式字节流（用于向只接收 PDF 的接口提交）。"""
    buffer = io.BytesIO()
    if image.mode != "RGB":
        image = image.convert("RGB")
    image.save(buffer, format="PDF", resolution=150.0)
    return buffer.getvalue()


def pdf_to_images(pdf_path: Union[str, Path]) -> List[Image.Image]:
    """
    将 PDF 渲染为图像列表。
    优先尝试 pypdfium2 / fitz，若不可用则通过 pypdf 提取或调用外部渲染。
    """
    path = Path(pdf_path)
    if not path.is_file():
        raise FileNotFoundError(f"PDF 文件不存在: {path}")

    # 尝试 pypdfium2
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(str(path))
        images = []
        for page in pdf:
            pil_image = page.render(scale=2.0).to_pil()
            images.append(pil_image.convert("RGB"))
        return images
    except ImportError:
        pass

    # 尝试 PyMuPDF (fitz)
    try:
        import fitz
        doc = fitz.open(str(path))
        images = []
        for page in doc:
            pix = page.get_pixmap(dpi=200)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            images.append(img)
        return images
    except ImportError:
        pass

    # 尝试 pdf2image
    try:
        from pdf2image import convert_from_path
        return convert_from_path(str(path), dpi=150)
    except Exception as e:
        logger.warning("未能通过系统库直接提取 PDF 图像: %s。若为单页图片PDF，将尝试直接解析。", e)
        raise RuntimeError("请安装 pypdfium2 或 PyMuPDF (fitz) 以支持多页 PDF 渲染为图片。")


def save_images_to_pdf(images: List[Image.Image], output_path: Union[str, Path]) -> None:
    """将多张 PIL 图片合并保存为单个 PDF。"""
    if not images:
        raise ValueError("图像列表为空，无法保存 PDF")
    out = Path(output_path)
    ensure_dir(out.parent)
    first = images[0].convert("RGB")
    rest = [img.convert("RGB") for img in images[1:]]
    first.save(out, format="PDF", save_all=True, append_images=rest)


def draw_debug_bboxes(
    image: Image.Image,
    bboxes: List[BBox],
    color: str = "red",
    width: int = 2
) -> Image.Image:
    """在图像副本上绘制包围盒用于调试展示。"""
    canvas = image.copy()
    draw = ImageDraw.Draw(canvas)
    for box in bboxes:
        draw.rectangle(box.as_int_tuple(), outline=color, width=width)
    return canvas


def overlay_pdf(source, output, originals, rendered, searchable_entries=None, write_boxes=None):
    """Preserve the PDF page tree, boxes, rotation, unmodified pixels, and optional invisible searchable text."""
    import fitz
    import numpy as np
    with fitz.open(source) as doc:
        for idx, (page, before, after) in enumerate(zip(doc, originals, rendered)):
            pixels = np.array(after.convert("RGB"))
            changed = np.any(pixels != np.asarray(before.convert("RGB")), axis=2)
            if not changed.any():
                continue

            # 关键修复：防止“瑞士奶酪”式 alpha=0 透底导致 PDF 底层高分原文黑边透出！
            # 对所有替换区域生成实心不透明掩膜（alpha=255），彻底遮盖底层原文。
            alpha_mask = (changed.astype(np.uint8)) * 255
            if write_boxes and idx < len(write_boxes) and write_boxes[idx]:
                h, w = alpha_mask.shape
                for bx0, by0, bx1, by1 in write_boxes[idx]:
                    x0 = max(0, int(bx0) - 2)
                    y0 = max(0, int(by0) - 2)
                    x1 = min(w, int(bx1) + 2)
                    y1 = min(h, int(by1) + 2)
                    if x1 > x0 and y1 > y0:
                        alpha_mask[y0:y1, x0:x1] = 255
            else:
                try:
                    import cv2
                    # 形态学闭运算填平框内所有“恰好与原白底同色”的透明孔洞，并微扩 2px 盖住高分边缘
                    alpha_mask = cv2.morphologyEx(alpha_mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
                    alpha_mask = cv2.dilate(alpha_mask, np.ones((5, 5), np.uint8), iterations=1)
                except ImportError:
                    pass

            layer = Image.fromarray(pixels)
            layer.putalpha(Image.fromarray(alpha_mask))
            # Work in unrotated crop coordinates, then restore original /Rotate.
            rotation = page.rotation
            layer = layer.rotate(rotation, expand=True)
            page.set_rotation(0)
            stream = io.BytesIO()
            layer.save(stream, format="PNG")
            page.insert_image(page.rect, stream=stream.getvalue(), keep_proportion=False)
            page.set_rotation(rotation)

            # 嵌入透明可搜索译文层（render_mode=3），既保视觉原貌又支持复制与全文检索
            if searchable_entries and idx < len(searchable_entries):
                img_w, img_h = max(1, before.width), max(1, before.height)
                sx = page.rect.width / img_w
                sy = page.rect.height / img_h
                for box, text in searchable_entries[idx]:
                    if not text or not box:
                        continue
                    x0, y0, x1, y1 = box
                    rect = fitz.Rect(x0 * sx, y0 * sy, x1 * sx, y1 * sy)
                    font_size = max(4.0, min(24.0, (y1 - y0) * sy * 0.72))
                    try:
                        page.insert_text(
                            fitz.Point(rect.x0, rect.y1 - max(1.0, rect.height * 0.15)),
                            text,
                            fontsize=font_size,
                            fontname="china-s" if any("\u4e00" <= c <= "\u9fff" for c in text) else "helv",
                            render_mode=3,
                        )
                    except Exception:
                        pass
        doc.save(output, deflate=True)
