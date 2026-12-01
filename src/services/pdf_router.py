"""PDF 原生矢量层 / 扫描件智能分流路由器（融合自参考代码01）。"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import List, Optional

from src.config.settings import settings
from src.utils.logger import logger


def classify_pdf_pages(pdf_path: Path) -> List[str]:
    """
    逐页检测 PDF 类型，返回每页标签列表：'native'（数字原生矢量页）或 'scanned'（扫描栅格页）。
    判定依据：
    1. 若页面可提取的有效非空字符 >= 40，且不存在覆盖全页 (>85% 面积) 的大幅扫描底图，则判定为 'native'；
    2. 否则判定为 'scanned'，走高保真视觉原位重建流水线。
    """
    import fitz

    labels: List[str] = []
    with fitz.open(str(pdf_path)) as doc:
        for page in doc:
            text = "".join(page.get_text("text").split())
            page_area = max(1.0, float(page.rect.width * page.rect.height))
            has_full_scan_image = False
            for img_info in page.get_image_info():
                bbox = img_info.get("bbox")
                if not bbox:
                    continue
                iw = max(0.0, bbox[2] - bbox[0])
                ih = max(0.0, bbox[3] - bbox[1])
                if (iw * ih) / page_area >= 0.85:
                    has_full_scan_image = True
                    break

            if len(text) >= 40 and not has_full_scan_image:
                labels.append("native")
            else:
                labels.append("scanned")
    return labels


def is_fully_native_pdf(pdf_path: Path) -> bool:
    """判断整份 PDF 是否为纯数字原生 PDF。"""
    try:
        labels = classify_pdf_pages(pdf_path)
        return bool(labels) and all(lbl == "native" for lbl in labels)
    except Exception as e:
        logger.warning("PDF 类型检测失败 (%s)，默认按扫描件处理", e)
        return False


def try_translate_native_pdf_with_babeldoc(
    input_pdf: Path,
    output_pdf: Path,
    source_lang: str,
    target_lang: str,
) -> Optional[Path]:
    """
    当运行环境已安装 BabelDOC 时，对纯数字原生 PDF 走矢量层原位翻译通道（吸收参考代码01），
    保留矢量字体与极高清晰度；若未安装或检测到扫描页则返回 None，无缝回退至本图像原位重建流水线。
    """
    try:
        from babeldoc.docvision.doclayout import DocLayoutModel
        from babeldoc.format.pdf.high_level import async_translate as babeldoc_async_translate
        from babeldoc.format.pdf.translation_config import TranslationConfig, WatermarkOutputMode
        from babeldoc.translator.translator import OpenAITranslator
    except ImportError:
        logger.debug("当前环境未安装 babeldoc，数字原生 PDF 将使用内置原位重建通道")
        return None

    async def _run() -> Optional[Path]:
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        translator = OpenAITranslator(
            lang_in=source_lang if source_lang and source_lang != "auto" else "en",
            lang_out=target_lang,
            model=settings.LLM_MODEL,
            base_url=settings.LLM_BASE_URL,
            api_key=settings.LLM_API_KEY,
            ignore_cache=not settings.LLM_CACHE_ENABLED,
        )
        cfg = TranslationConfig(
            debug=settings.DEBUG,
            input_file=str(input_pdf),
            output_dir=str(output_pdf.parent),
            translator=translator,
            lang_in=source_lang if source_lang and source_lang != "auto" else "en",
            lang_out=target_lang,
            no_dual=True,
            no_mono=False,
            qps=max(1, int(settings.LLM_MAX_QPS)),
            doc_layout_model=DocLayoutModel.load_onnx(),
            min_text_length=2,
            watermark_output_mode=WatermarkOutputMode.NoWatermark,
        )
        async for event in babeldoc_async_translate(cfg):
            if event.get("type") == "detected Scanned File":
                logger.info("BabelDOC 检测到扫描件，自动切回高保真视觉原位重建流水线")
                return None
            if event.get("type") == "finish":
                res = event.get("translate_result")
                mono = Path(res.mono_pdf_path) if res and res.mono_pdf_path else None
                if mono and mono.is_file():
                    if mono.resolve() != output_pdf.resolve():
                        output_pdf.write_bytes(mono.read_bytes())
                    return output_pdf
        return None

    try:
        logger.info("检测到纯数字原生 PDF，优先尝试 BabelDOC 矢量层原位翻译通道")
        return asyncio.run(_run())
    except Exception as e:
        logger.warning("BabelDOC 原生通道执行失败 (%s)，自动降级至视觉原位重建流水线", e)
        return None
