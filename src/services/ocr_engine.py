"""统一本地 OCR 感知引擎：优先使用 RapidOCR (PP-OCRv4 ONNX 纯CPU)，按语种智能协同 Tesseract。"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np
from PIL import Image

from src.config.languages import base_tag
from src.config.settings import settings
from src.schemas.bbox import BBox
from src.schemas.document import BlockType, DocumentPage, LayoutBlock, TextLine, TextSpan
from src.services.entity_protector import is_non_translatable
from src.utils.logger import logger

# RapidOCR 内置 PP-OCRv4 ch 模型对中/英/数字/常见拉丁语极强；泰文/俄文/阿拉伯文等回退到 Tesseract
_RAPIDOCR_UNSUPPORTED_SCRIPTS = {"th", "ru", "ar", "he", "hi"}

_ENGINE_LOCK = threading.Lock()
_RAPIDOCR_INSTANCE = None
_RAPIDOCR_AVAILABLE: Optional[bool] = None


@dataclass
class OCRLineResult:
    text: str
    confidence: float  # 0.0 ~ 100.0
    bbox: BBox
    polygon: List[Tuple[int, int]]


def _get_rapidocr():
    global _RAPIDOCR_INSTANCE, _RAPIDOCR_AVAILABLE
    if _RAPIDOCR_AVAILABLE is False:
        return None
    if _RAPIDOCR_INSTANCE is not None:
        return _RAPIDOCR_INSTANCE
    with _ENGINE_LOCK:
        if _RAPIDOCR_INSTANCE is not None:
            return _RAPIDOCR_INSTANCE
        try:
            from rapidocr_onnxruntime import RapidOCR

            _RAPIDOCR_INSTANCE = RapidOCR()
            _RAPIDOCR_AVAILABLE = True
            logger.info("已启用 RapidOCR (ONNX Runtime CPU) 本地感知引擎")
            return _RAPIDOCR_INSTANCE
        except Exception as e:
            _RAPIDOCR_AVAILABLE = False
            logger.warning("RapidOCR 初始化失败 (%s)，自动降级至 Tesseract", e)
            return None


def should_use_rapidocr(source_lang: str = "auto") -> bool:
    mode = (settings.OCR_ENGINE or "auto").lower()
    if mode == "tesseract":
        return False
    lang = base_tag(source_lang or "auto")
    if mode == "auto" and lang in _RAPIDOCR_UNSUPPORTED_SCRIPTS:
        return False
    return _get_rapidocr() is not None


def run_rapidocr(image: Image.Image) -> List[OCRLineResult]:
    """使用 RapidOCR ONNX 执行整页检测与识别，返回像素级文本框与多边形。"""
    engine = _get_rapidocr()
    if engine is None:
        return []

    img_np = np.array(image.convert("RGB"))
    # RapidOCR 期望 BGR 或 RGB 均可，转 BGR 与 OpenCV 保持一致
    img_bgr = img_np[:, :, ::-1].copy()
    try:
        result, _ = engine(img_bgr)
    except Exception as e:
        logger.warning("RapidOCR 推理异常: %s", e)
        return []

    if not result:
        return []

    lines: List[OCRLineResult] = []
    for item in result:
        if not item or len(item) < 3:
            continue
        poly_raw, text, score = item[0], str(item[1]).strip(), float(item[2])
        if not text:
            continue
        pts = [(int(round(p[0])), int(round(p[1]))) for p in poly_raw]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        box = BBox(
            x0=max(0.0, float(min(xs))),
            y0=max(0.0, float(min(ys))),
            x1=min(float(image.width), float(max(xs))),
            y1=min(float(image.height), float(max(ys))),
        )
        if box.width < 2 or box.height < 2:
            continue
        lines.append(
            OCRLineResult(
                text=text,
                confidence=score * 100.0 if score <= 1.0 else score,
                bbox=box,
                polygon=pts,
            )
        )
    return lines


def rapidocr_word_groups(image: Image.Image) -> List[List[Tuple[str, BBox]]]:
    """
    将 RapidOCR 行结果拆分为兼容 `table_location.ocr_lines` 格式的词组列表，
    支持按空格切分拉丁词并线性插值估算词级包围盒。
    """
    from src.services.table_location import normalized

    ocr_lines = run_rapidocr(image)
    groups: List[List[Tuple[str, BBox]]] = []
    for item in ocr_lines:
        raw_parts = item.text.split()
        if not raw_parts:
            continue
        if len(raw_parts) == 1:
            tok = normalized(raw_parts[0])
            if tok:
                groups.append([(tok, item.bbox)])
            continue

        total_chars = sum(len(p) for p in raw_parts) + (len(raw_parts) - 1)
        total_chars = max(1, total_chars)
        cursor = 0
        row_tokens: List[Tuple[str, BBox]] = []
        for part in raw_parts:
            tok = normalized(part)
            start_ratio = cursor / total_chars
            end_ratio = (cursor + len(part)) / total_chars
            cursor += len(part) + 1
            if not tok:
                continue
            wx0 = item.bbox.x0 + item.bbox.width * start_ratio
            wx1 = item.bbox.x0 + item.bbox.width * end_ratio
            row_tokens.append((tok, BBox(x0=wx0, y0=item.bbox.y0, x1=max(wx0 + 1.0, wx1), y1=item.bbox.y1)))
        if row_tokens:
            groups.append(row_tokens)
    return groups


def _iou_or_covered(a: BBox, b: BBox) -> float:
    inter = a.intersection(b)
    if inter is None:
        return 0.0
    inter_area = inter.area
    min_area = max(1.0, min(a.area, b.area))
    return inter_area / min_area


def supplement_missing_ocr_lines(
    page: DocumentPage,
    image: Image.Image,
    records: List[dict],
    source_lang: str = "auto",
    min_confidence: float = 72.0,
) -> int:
    """
    使用 RapidOCR 扫描整页，将 MinerU 漏检的高置信度可翻译文本行补充到 page.blocks 中
    （例如被 MinerU 归为 image 块的抬头、页眉、印章旁文字等）。
    返回补充的文本行数量。
    """
    if not should_use_rapidocr(source_lang):
        return 0

    ocr_results = run_rapidocr(image)
    if not ocr_results:
        return 0

    sx = image.width / max(1.0, page.width)
    sy = image.height / max(1.0, page.height)

    # 收集已有全部像素框（MinerU 行 + 已定位表格单元格）
    existing_boxes: List[BBox] = []
    for line in page.get_all_lines():
        existing_boxes.append(line.bbox.scale(sx, sy))
    for rec in records:
        if "box" in rec:
            existing_boxes.append(BBox.from_sequence(rec["box"]))
    for b in page.metadata.get("protected_value_boxes", []):
        existing_boxes.append(BBox.from_sequence(b))

    added = 0
    for idx, item in enumerate(ocr_results):
        if item.confidence < min_confidence:
            continue
        if is_non_translatable(item.text):
            continue
        # 若与已有文本框显著重叠（覆盖度 >= 0.35），视为已识别，跳过
        if any(_iou_or_covered(item.bbox, ex) >= 0.35 for ex in existing_boxes):
            continue

        # 映射回 page 坐标系
        page_box = item.bbox.scale(1.0 / sx, 1.0 / sy)
        line_id = f"p{page.page_idx}_rapid_{idx}"
        span = TextSpan(id=f"{line_id}_s0", text=item.text, bbox=page_box)
        text_line = TextLine(id=line_id, text=item.text, bbox=page_box, spans=[span])
        block = LayoutBlock(
            id=line_id,
            type=BlockType.TEXT,
            bbox=page_box,
            text=item.text,
            lines=[text_line],
            order=len(page.blocks),
        )
        page.blocks.append(block)
        existing_boxes.append(item.bbox)
        added += 1

    if added > 0:
        logger.info("RapidOCR 补全了第 %d 页被 MinerU 漏检的 %d 条文本行", page.page_idx + 1, added)
    return added
