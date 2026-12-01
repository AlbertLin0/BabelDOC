"""翻译智能体核心流水线编排器（Orchestrator）。"""
from __future__ import annotations
import json
from src.rendering.page_writes import PageWrites,status_image
from src.services.page_recognition import rotated_regions,scan
from src.config.languages import ocr_language
import tempfile
from src.services.page_recognition import probe, supplement
from src.services.ocr_engine import supplement_missing_ocr_lines
from src.services.pdf_router import is_fully_native_pdf, try_translate_native_pdf_with_babeldoc
from src.pipeline.direct_reconstructor import (
    collect_direct_translation_items,
    reconstruct_page_direct,
    reconstruct_page_mineru_original,
)
from src.utils.image_utils import overlay_pdf, save_images_to_pdf
from src.services.table_location import locate_tables, protected, ocr_lines, candidates, normalized
from src.rendering.row_overlay import row_overlay
from src.rendering.table_renderer import cell_patch, ruled_patch
import time
from pathlib import Path
from typing import Dict, List, Optional, Union
from PIL import Image, ImageDraw

from src.config.settings import settings
from src.schemas.bbox import BBox
from src.schemas.document import DocumentPage, DocumentParseResult, TextLine
from src.schemas.translation import (
    TranslationBatchRequest,
    TranslationBatchResponse,
    TranslationItem,
)
from src.services.base import BaseParserService, BaseTranslatorService
from src.services.mineru_client import MinerUClient
from src.services.llm_client import LLMTranslatorClient
from src.services.mock_service import MockParserService, MockTranslatorService
from src.inpainting.inpainter import Inpainter
from src.typography.color_extractor import ColorExtractor
from src.typography.font_manager import FontManager
from src.typography.paragraphs import prepare_paragraphs, paragraph_patch, locate_prose_around_values
from src.typography.layout_solver import LayoutSolver, SolvedLayout
from src.rendering.image_renderer import ImageRenderer
from src.rendering.document_renderer import DocumentRenderer
from src.utils.image_utils import (
    draw_debug_bboxes,
    ensure_dir,
    load_image,
    pdf_to_images,
)
from src.utils.logger import logger


class TranslationPipelineResult:
    """流水线执行结果汇总。"""
    def __init__(
        self,
        output_path: Path,
        page_count: int,
        line_count: int,
        elapsed_time_sec: float,
        debug_dir: Optional[Path] = None
    ):
        self.output_path = output_path
        self.page_count = page_count
        self.line_count = line_count
        self.elapsed_time_sec = elapsed_time_sec
        self.debug_dir = debug_dir

    def __repr__(self) -> str:
        return (
            f"<TranslationPipelineResult output={self.output_path} "
            f"pages={self.page_count} lines={self.line_count} "
            f"cost={self.elapsed_time_sec:.2f}s>"
        )


class TranslationReconstructPipeline:
    """
    文档翻译与原位重建端到端流水线。
    串联：输入标准化 -> MinerU 解析 -> LLM 结构化翻译 -> 背景擦除 -> 自适应排版求解 -> 渲染导出。
    """

    def __init__(
        self,
        parser_service: Optional[BaseParserService] = None,
        translator_service: Optional[BaseTranslatorService] = None,
        font_manager: Optional[FontManager] = None,
        mock_mode: Optional[bool] = None,
    ):
        use_mock = mock_mode if mock_mode is not None else settings.MOCK_MODE
        self.font_manager = font_manager or FontManager()

        # 初始化解析与翻译服务（支持真实服务与离线 Mock）
        if use_mock:
            logger.info("当前流水线运行于 [MOCK 模式]")
            self.parser = parser_service or MockParserService()
            self.translator = translator_service or MockTranslatorService()
        else:
            self.parser = parser_service or MinerUClient()
            self.translator = translator_service or LLMTranslatorClient()

        self.inpainter = Inpainter()
        self.layout_solver = LayoutSolver(font_manager=self.font_manager)
        self.renderer = ImageRenderer(font_manager=self.font_manager)

    def process(
        self,
        input_file: Union[str, Path],
        output_path: Optional[Union[str, Path]] = None,
        target_lang: Optional[str] = None,
        source_lang: Optional[str] = "auto",
        doc_type: str = "auto",
        debug: Optional[bool] = None,
        mode: Optional[str] = None,
    ) -> TranslationPipelineResult:
        """执行端到端翻译及原位重建。"""
        start_ts = time.time()
        in_path = Path(input_file)
        if not in_path.is_file():
            raise FileNotFoundError(f"输入文件未找到: {in_path}")

        active_mode = (mode or settings.RECONSTRUCT_MODE or "direct").lower()
        target_lang = target_lang or settings.DEFAULT_TARGET_LANG
        fonts = self.font_manager.for_language(target_lang)
        solver = LayoutSolver(font_manager=fonts)
        is_debug = debug if debug is not None else settings.DEBUG
        logger.info(f"Debug: {is_debug}")

        # 确定输出目标路径
        if not output_path:
            out_dir = Path(settings.OUTPUT_DIR)
            out_file = out_dir / f"{in_path.stem}_translated_{target_lang}{in_path.suffix}"
        else:
            out_file = Path(output_path)
        ensure_dir(out_file.parent)

        debug_dir: Optional[Path] = None
        print(is_debug)
        if is_debug:
            debug_dir = out_file.parent / f"debug_{in_path.stem}"
            ensure_dir(debug_dir)

        logger.info(">>> 开始处理文档: %s (类型: %s, 目标语种: %s)", in_path.name, doc_type, target_lang)

        # 0. 数字原生 PDF 智能分流（融合自参考代码01：原生矢量 PDF 优先走 BabelDOC 矢量层原位替换）
        if (
            in_path.suffix.lower() == ".pdf"
            and out_file.suffix.lower() == ".pdf"
            and settings.ENABLE_NATIVE_PDF_ROUTING
            and not isinstance(self.parser, MockParserService)
            and is_fully_native_pdf(in_path)
        ):
            routed = try_translate_native_pdf_with_babeldoc(
                in_path, out_file, source_lang or "auto", target_lang
            )
            if routed is not None:
                elapsed = time.time() - start_ts
                return TranslationPipelineResult(
                    output_path=routed,
                    page_count=len(self._load_input_images(in_path)),
                    line_count=0,
                    elapsed_time_sec=elapsed,
                    debug_dir=debug_dir,
                )

        # 1. 加载输入源的原始栅格页面图像
        original_images = self._load_input_images(in_path)
        logger.info("已加载文档页面，共 %d 页", len(original_images))

        # 2. 调用解析服务（MinerU / Mock）
        logger.info("--- [步骤 1/4] 版面分析与文字识别 ---")
        parser_options = (
            {"source_lang": source_lang}
            if isinstance(self.parser, MinerUClient)
            else {}
        )
        source_images = original_images
        readings = [
            probe(image) if isinstance(self.parser, MinerUClient) else (0, "auto")
            for image in source_images
        ]
        turns = [turn for turn, _ in readings]
        langs = [
            found if source_lang in (None, "auto") else source_lang
            for _, found in readings
        ]
        original_images = [
            im.rotate(turn, expand=True) if turn else im
            for im, turn in zip(source_images, turns)
        ]
        if isinstance(self.parser, MinerUClient) and len(set(langs)) == 1:
            parser_options["source_lang"] = langs[0]
        with tempfile.TemporaryDirectory() as work:
            parser_path = in_path
            if any(turns):
                parser_path = Path(work) / "upright.pdf"
                save_images_to_pdf(original_images, parser_path)
            if len(set(langs)) > 1 and isinstance(self.parser, MinerUClient):
                # MinerU accepts a language hint per input document. On mixed documents
                # send each upright page separately, keeping IDs unique after assembly.
                pages = []
                for idx, (im, lang) in enumerate(zip(original_images, langs)):
                    single = Path(work) / f"page_{idx}.png"
                    im.save(single)
                    parsed = self.parser.parse_document(
                        single, filename=single.name, source_lang=lang
                    )
                    if len(parsed.pages) != 1:
                        raise ValueError("单页解析结果页数不正确")
                    page = parsed.pages[0]
                    page.page_idx = idx
                    for block in page.blocks:
                        block.id = f"p{idx}_{block.id}"
                        for line in block.lines + [
                            ln for c in block.table_cells for ln in c.lines
                        ]:
                            line.id = f"p{idx}_{line.id}"
                    pages.append(page)
                parse_result = DocumentParseResult(filename=in_path.name, pages=pages)
            else:
                parse_result = self.parser.parse_document(
                    parser_path, filename=parser_path.name, **parser_options
                )
        if len(parse_result.pages) != len(source_images):
            raise ValueError("解析页数与原文不一致")

        # ------------------------------------------------------------------
        # 新路线分流：direct (路线2A: 原图直映+整表重绘) / mineru_original (路线1: 白纸原坐标重建)
        # 彻底跳过脆弱的逐格 OCR 反查与过度过滤，优先保证内容 0 遗漏
        # ------------------------------------------------------------------
        if active_mode in ("direct", "mineru_original"):
            logger.info("--- [模式: %s] MiddleJson 全量直映翻译与原位重建 ---", active_mode)
            if active_mode == "direct" and not isinstance(self.parser, MockParserService):
                for page, image, lang in zip(parse_result.pages, original_images, langs):
                    supplement_missing_ocr_lines(page, image, [], lang)

            translation_items = collect_direct_translation_items(parse_result)
            logger.info("共提取到 %d 个待翻译单元（含全部正文行与表格单元格）", len(translation_items))
            request = TranslationBatchRequest(
                doc_type=doc_type,
                source_lang=source_lang or "auto",
                target_lang=target_lang,
                items=translation_items,
            )
            if debug_dir:
                (debug_dir / "translation_input.json").write_text(request.model_dump_json(), encoding="utf-8")
            translation_resp = self.translator.translate_batch(request)
            if debug_dir and hasattr(self.translator, "last_stats"):
                (debug_dir / "translation_metrics.json").write_text(
                    json.dumps(self.translator.last_stats, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            translation_map = {item.id: item.target_text for item in translation_resp.items}

            is_cjk = target_lang.lower().replace("_", "-").split("-")[0] in ("zh", "ja", "ko")
            rendered_pages: List[Image.Image] = []
            searchable_entries: List[List[tuple]] = []
            page_write_boxes: List[List[tuple]] = []

            for page_idx, orig_img in enumerate(original_images):
                doc_page = (
                    parse_result.pages[page_idx]
                    if page_idx < len(parse_result.pages)
                    else DocumentPage(page_idx=page_idx, width=orig_img.width, height=orig_img.height, blocks=[])
                )
                if active_mode == "mineru_original":
                    rendered_page, p_search, p_wboxes, fields = reconstruct_page_mineru_original(
                        orig_img, doc_page, translation_map, fonts, is_cjk, solver.min_font_size
                    )
                else:
                    rendered_page, p_search, p_wboxes, fields = reconstruct_page_direct(
                        orig_img, doc_page, translation_map, fonts, is_cjk, solver.min_font_size
                    )

                searchable_entries.append(p_search)
                page_write_boxes.append([] if turns[page_idx] else p_wboxes)
                final_page = rendered_page.rotate(-turns[page_idx], expand=True) if turns[page_idx] else rendered_page
                rendered_pages.append(final_page)

                if is_debug and debug_dir:
                    (debug_dir / f"p{page_idx}_status.json").write_text(
                        json.dumps(fields, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                    status_image(orig_img, fields).rotate(-turns[page_idx], expand=True).save(
                        debug_dir / f"p{page_idx}_status.png"
                    )
                    rendered_page.save(debug_dir / f"p{page_idx}_04_rendered.png")

            logger.info("--- [步骤 4/4] 组装导出目标文档 ---")
            if in_path.suffix.lower() == ".pdf" and out_file.suffix.lower() == ".pdf":
                if active_mode == "mineru_original":
                    # mineru_original 模式直接输出干净重建页，并保留透明可搜索层
                    overlay_pdf(
                        in_path,
                        out_file,
                        source_images,
                        rendered_pages,
                        searchable_entries=searchable_entries if settings.PDF_SEARCHABLE_LAYER else None,
                        write_boxes=page_write_boxes,
                    )
                else:
                    overlay_pdf(
                        in_path,
                        out_file,
                        source_images,
                        rendered_pages,
                        searchable_entries=searchable_entries if settings.PDF_SEARCHABLE_LAYER else None,
                        write_boxes=page_write_boxes,
                    )
                final_output = out_file
            else:
                final_output = DocumentRenderer.export(rendered_pages, out_file, original_ext=in_path.suffix)

            elapsed = time.time() - start_ts
            logger.info(">>> 文档处理圆满完成! 模式=%s, 耗时=%.2fs, 输出=%s", active_mode, elapsed, final_output)
            return TranslationPipelineResult(
                output_path=final_output,
                page_count=len(rendered_pages),
                line_count=len(translation_items),
                elapsed_time_sec=elapsed,
                debug_dir=debug_dir,
            )

        reports = []
        for page, image, lang in zip(parse_result.pages, original_images, langs):
            if lang == "auto":
                from src.services.borderless import detect_source

                text = " ".join(
                    b.text + " " + " ".join(c.text for c in b.table_cells)
                    for b in page.blocks
                )
                lang = detect_source(text)
                langs[page.page_idx] = lang
            page.metadata["parser_fields"] = sum(
                len([c for c in block.table_cells if c.text.strip()])
                if block.table_cells
                else len([line for line in block.lines if line.text.strip()])
                for block in page.blocks
            )
            records = locate_tables(page, image, lang)
            locate_prose_around_values(page, image, lang)
            supplement(page, image, records, lang, target_lang)
            rotated_regions(page, image, records, lang)
            if not isinstance(self.parser, MockParserService):
                supplement_missing_ocr_lines(page, image, records, lang)
            reports.append(records)
        paragraphs = [prepare_paragraphs(page) for page in parse_result.pages]
        translation_items = self._collect_translation_items(parse_result, doc_type)
        hints = {
            r["id"]: r["observed"]
            for batch in reports
            for r in batch
            if "observed" in r
        }
        for item in translation_items:
            item.cell_ocr = hints.get(item.id)
            item.context = langs[item.page_idx]+"|"+item.id.split("_R")[0].split("_ocr_")[0].split("_grid")[0]
        logger.info("共提取到 %d 个待翻译文本行单元", len(translation_items))

        request=TranslationBatchRequest(doc_type=doc_type,source_lang=source_lang or "auto",
                                        target_lang=target_lang,items=translation_items)
        if debug_dir:
            (debug_dir/"translation_input.json").write_text(request.model_dump_json())
        translation_resp=self.translator.translate_batch(request)
        outcomes={item.id:item.outcome for item in translation_resp.items}
        if debug_dir and hasattr(self.translator,"last_stats"):
            (debug_dir/"translation_metrics.json").write_text(json.dumps(self.translator.last_stats))
        # 建立快速查找映射 id -> target_text
        translation_map = {item.id: item.target_text for item in translation_resp.items}

        # 4. 逐页进行：坐标映射校准 -> 背景擦除 -> 排版求解 -> 像素级覆写
        logger.info("--- [步骤 3/4] 图像无痕擦除与原位自适应排版 ---")
        rendered_pages: List[Image.Image] = []
        searchable_entries: List[List[tuple]] = []
        page_write_boxes: List[List[tuple]] = []
        is_cjk = target_lang.lower().replace("_","-").split("-")[0] in ("zh", "ja", "ko")

        for page_idx, orig_img in enumerate(original_images):
            # 获取当前页对应的解析结构（若解析页数不足则做保底空页）
            doc_page = parse_result.pages[page_idx] if page_idx < len(parse_result.pages) else DocumentPage(page_idx=page_idx, width=orig_img.width, height=orig_img.height, blocks=[])
            
            # 计算原始图像分辨率与解析坐标系的缩放比
            scale_x = orig_img.width / max(1.0, doc_page.width)
            scale_y = orig_img.height / max(1.0, doc_page.height)

            lines_in_page = doc_page.get_all_lines()
            logger.info("正在处理第 %d/%d 页，本页文本行数: %d", page_idx + 1, len(original_images), len(lines_in_page))

            # 缩放坐标并对齐
            scaled_bboxes: List[BBox] = []
            line_tasks: List[tuple[TextLine, BBox]] = []
            records = reports[page_idx] if page_idx < len(reports) else []
            cell_ids = {r["id"] for r in records}
            located_record_boxes = [BBox.from_sequence(r["box"]) for r in records if "box" in r]
            prose={}
            for line in lines_in_page:
                if line.id in cell_ids: continue
                region=line.bbox.scale(scale_x,scale_y)
                field=dict(id=line.id,source=line.text,box=region.as_int_tuple(),status="layout_review")
                prose[line.id]=field
                if protected(line.text):
                    field["status"]="protected"
                elif translation_map.get(line.id,line.text)==line.text:
                    field["status"]=outcomes.get(line.id) or "not_submitted"
                elif any(
                    (inter := region.intersection(rb)) is not None
                    and inter.area / max(1.0, min(region.area, rb.area)) >= 0.35
                    for rb in located_record_boxes
                ):
                    field["status"]="table_owned"
                else:
                    line_tasks.append((line,region))
            # 表格扫描页上的页眉常与相邻行或表顶相贴，同样使用有界贴片。
            block_kinds = {line.id: block.type.value for block in doc_page.blocks for line in block.lines}
            margin_tasks=line_tasks
            clean_bg=orig_img
            fixed=[(r["id"],r["box"]) for r in records if "box" in r and r.get("preserve")]
            fixed.extend((f["id"],f["box"]) for f in prose.values()
                         if f["status"] in ("protected","model_identity","service_error","timeout","missing_id"))
            fixed.extend((r["id"],r["box"]) for r in records if "box" in r and not r.get("preserve")
                         and translation_map.get(r["id"], r["source"])==r["source"])
            fixed.extend(("protected_value",b) for b in doc_page.metadata.get("protected_value_boxes",[]))
            # Give known table anchors priority over intersecting prose proposals.
            writes=PageWrites(orig_img,fixed)
            labels = orig_img.copy() if is_debug else None
            physical_cells = doc_page.metadata.get("physical_cells", [])
            if labels is not None:
                overlay = ImageDraw.Draw(labels)
                for face in physical_cells:
                    poly = [tuple(p) for p in face["polygon"]]
                    overlay.line(poly + poly[:1], fill="#7d8690",width=1)
                    overlay.text(tuple(face["cell_box"][:2]),face["label"],fill="#59636c",
                                 stroke_width=1,stroke_fill="white")
            page_fields = []
            numeric_lines = [other.bbox.scale(scale_x,scale_y) for other in lines_in_page
                             if protected(other.text) and any(c.isdigit() for c in other.text)]
            protected_ink = None
            page_words = None
            for line, region in margin_tasks:
                field=prose[line.id]
                box = region.as_int_tuple()
                if any(region.intersects(other.bbox.scale(scale_x, scale_y))
                       for other in lines_in_page if other.id != line.id):
                    if page_words is None:
                        page_words = [*ocr_lines(orig_img,6,langs[page_idx]), *ocr_lines(orig_img,11,langs[page_idx])]
                    local = [[(word,b) for word,b in group if region.x0<=b.center_x<=region.x1
                              and region.y0<=b.center_y<=region.y1] for group in page_words]
                    anchor = candidates(normalized(line.text),local)
                    if not anchor or any(anchor.intersects(b) for group in page_words for word,b in group
                                         if any(c.isdigit() for c in word)):
                        field["status"]="ambiguous_anchor"
                        continue
                    box = anchor.as_int_tuple()
                if any(BBox.from_sequence(box).intersects(b) for b in numeric_lines):
                    if page_words is None:
                        page_words = [*ocr_lines(orig_img,6,langs[page_idx]), *ocr_lines(orig_img,11,langs[page_idx])]
                    if protected_ink is None:
                        protected_ink = []
                        for bounds in numeric_lines:
                            digits = [b.dilate(2) for group in page_words for word,b in group
                                      if any(c.isdigit() for c in word)
                                      and bounds.x0 <= b.center_x <= bounds.x1
                                      and bounds.y0 <= b.center_y <= bounds.y1]
                            protected_ink.extend(digits or [bounds])
                    if any(BBox.from_sequence(box).intersects(b) for b in protected_ink):
                        field["status"]="protected_neighbor"
                        continue
                if any(BBox.from_sequence(box).intersects(BBox.from_sequence(f["box"])) for f in page_fields):
                    field["status"]="write_conflict"
                    field["conflicts"]=[f["id"] for f in page_fields if BBox.from_sequence(box).intersects(BBox.from_sequence(f["box"]))]
                    continue
                if any(BBox.from_sequence(box).intersects(BBox.from_sequence(b))
                       for b in doc_page.metadata.get("protected_value_boxes",[])):
                    field["status"]="protected_neighbor"
                    continue
                slots = paragraphs[page_idx].get(line.id) if page_idx<len(paragraphs) else None
                if slots:
                    patch=paragraph_patch(orig_img,[b.scale(scale_x,scale_y) for b in slots],
                                          translation_map[line.id],fonts,is_cjk,solver.min_font_size)
                else:
                    patch = cell_patch(orig_img, box, translation_map[line.id], fonts,
                                       is_cjk, solver.min_font_size, ruled=bool(physical_cells),
                                       diagnostics=field,centered=block_kinds.get(line.id)=="title" and abs(region.center_x-orig_img.width/2)<orig_img.width*.12)
                if patch is None: field["status"]=field.get("render_reason","paragraph_does_not_fit")
                field.update(box=box,target=translation_map[line.id])
                if any(BBox.from_sequence(box).intersects(BBox.from_sequence(r["box"])) for r in records if "box" in r):
                    field["status"]="table_owned"
                    continue
                if patch is not None and writes.add(field,patch,box):
                    kind=block_kinds.get(line.id,"text")
                    page_fields.append(dict(id=line.id,box=box,source=line.text,target=translation_map[line.id],
                                            block_type=kind,line_slots=[b.scale(scale_x,scale_y).as_int_tuple() for b in slots] if slots else [box]))
                    if labels is not None:
                        ImageDraw.Draw(labels).rectangle(box,outline="#148465",width=2)
                        ImageDraw.Draw(labels).text(box[:2], f"T{len(page_fields)}", fill="#12634d",
                                                    stroke_width=1,stroke_fill="white")
            for record in records:
                if "box" not in record:
                    continue
                box = tuple(record["box"])
                if labels is not None:
                    if "polygon" in record:
                        points = [tuple(point) for point in record["polygon"]]
                        ImageDraw.Draw(labels).line(points + points[:1],fill="#2478ae",width=2)
                    area = record.get("cell_box", box)
                    badge = Image.new("RGB",(area[2]-area[0],area[3]-area[1]),"white")
                    font = fonts.get_font(min(14,max(6,badge.height-2)),is_cjk=False)
                    draw = ImageDraw.Draw(badge)
                    label = record["label"]
                    size = draw.textbbox((0,0),label,font=font,anchor="lt")
                    draw.text((0,0),label,font=font,anchor="lt",fill="#123e75")
                    badge = badge.crop((0,0,min(badge.width,size[2]+2),min(badge.height,size[3]+2)))
                    labels.paste(badge,tuple(area[:2]))
                    record["label_drawn"] = size[2]<=area[2]-area[0]
                source = record["source"]
                target = translation_map.get(record["id"])
                if record["preserve"]:
                    record["status"] = "review_ocr" if record.get("review_ocr") else "protected"
                elif not target or target == source:
                    record["status"] = outcomes.get(record["id"]) or "model_identity"
                else:
                    if record.get("rotation"):
                        angle=record["rotation"]
                        local=orig_img.crop(box).rotate(angle,expand=True)
                        patch=cell_patch(local,(0,0,*local.size),target,fonts,is_cjk,solver.min_font_size)
                        if patch is not None: patch=patch.rotate(-angle,expand=True)
                    elif "polygon" in record:
                        result = ruled_patch(orig_img,record,target,fonts,is_cjk,
                                             solver.min_font_size)
                        patch = None
                        if result:
                            patch, box = result
                    else:
                        patch = cell_patch(orig_img,box,target,fonts,is_cjk,
                                           solver.min_font_size,draw_band=record.get("draw_band"),diagnostics=record)
                    if patch is None and record.get("fit_box"):
                        wider = record["fit_box"]
                        patch = cell_patch(orig_img,wider,target,fonts,is_cjk,solver.min_font_size,diagnostics=record)
                        if patch is not None:
                            box = wider
                    if patch is not None and any(BBox.from_sequence(box).intersects(BBox.from_sequence(b))
                            for b in doc_page.metadata.get("protected_value_boxes",[])):
                        patch = None
                        record["render_reason"]="protected_neighbor"
                    record["target"] = target
                    record["status"] = "rendered" if patch is not None else record.get("render_reason","layout_review")
                    if patch is not None:
                        record["write_box"] = box
                        if "polygon" in record:
                            clip = Image.new("L",patch.size,0)
                            ImageDraw.Draw(clip).polygon([(x-box[0],y-box[1]) for x,y in record["polygon"]],fill=255)
                            writes.add(record,patch,box,clip)
                        elif "safe_regions" in record:
                            record["write_regions"] = record["safe_regions"]
                            clip=Image.new("L",patch.size,0)
                            for x,y,r,b in record["write_regions"]:
                                ImageDraw.Draw(clip).rectangle((x-box[0],y-box[1],r-box[0]-1,b-box[1]-1),fill=255)
                            writes.add(record,patch,box,clip)
                        else:
                            writes.add(record,patch,box)
            rendered_page=writes.render()
            page_searchable = [(f["box"], f["target"]) for f in page_fields if f.get("target")]
            page_searchable.extend(
                (r.get("write_box", r["box"]), r["target"])
                for r in records
                if r.get("status") == "rendered" and r.get("target") and ("write_box" in r or "box" in r)
            )
            searchable_entries.append(page_searchable)
            # 记录本页所有写入框（旋转回源页面坐标），供 overlay_pdf 生成实心不透明遮罩，杜绝底层原文透出
            if turns[page_idx]:
                page_write_boxes.append([])
            else:
                page_write_boxes.append([box for box, _ in page_searchable])
            rendered_pages.append(rendered_page.rotate(-turns[page_idx],expand=True) if turns[page_idx] else rendered_page)

            # 调试产物归档
            if is_debug and debug_dir:
                (debug_dir / f"p{page_idx}_physical_cells.json").write_text(
                    json.dumps(physical_cells,ensure_ascii=False,indent=2),encoding="utf-8")
                (debug_dir / f"p{page_idx}_page_fields.json").write_text(
                    json.dumps(page_fields,ensure_ascii=False,indent=2),encoding="utf-8")
                (debug_dir/f"p{page_idx}_reading.json").write_text(json.dumps(dict(
                    working_rotation_ccw=turns[page_idx], language=langs[page_idx],
                    coordinate_space="upright_pixels", working_size=orig_img.size,
                    source_size=source_images[page_idx].size,
                    mineru_and_local_lines=len(lines_in_page), mineru_fields=doc_page.metadata["parser_fields"],
                    local_anchors=sum(r.get("method")=="local_script" for r in records), table_candidates=len(records),
                    located_records=sum("box" in r for r in records),
                    written=sum(r.get("status")=="rendered" for r in records)+len(page_fields)),indent=2))
                fields=list(prose.values())+records
                seen=[BBox.from_sequence(f["box"]) for f in fields if "box" in f]
                for group in scan(orig_img,ocr_language(langs[page_idx]),11):
                    for text,confidence,bounds in group:
                        if confidence>=80 and len(text)>=3 and not any(bounds.intersects(b) for b in seen):
                            fields.append(dict(id=f"unclaimed_{len(fields)}",source=text,box=bounds.as_int_tuple(),status="unclaimed_ocr"))
                (debug_dir/f"p{page_idx}_status.json").write_text(json.dumps(fields,ensure_ascii=False,indent=2))
                status_image(orig_img,fields).rotate(-turns[page_idx],expand=True).save(debug_dir/f"p{page_idx}_status.png")
                labels.save(debug_dir / f"p{page_idx}_cell_labels.png")
                if any(r.get("method")=="borderless" for r in records):
                    row_overlay(orig_img,records,page_fields,fonts).save(debug_dir/f"p{page_idx}_row_links.png")
                (debug_dir / f"p{page_idx}_cells.json").write_text(
                    json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
                mask_preview = self.inpainter.mask_generator.generate_mask(orig_img, scaled_bboxes)
                box_preview = draw_debug_bboxes(orig_img, scaled_bboxes, color="red")
                mask_preview.save(debug_dir / f"p{page_idx}_01_mask.png")
                box_preview.save(debug_dir / f"p{page_idx}_02_boxes.png")
                clean_bg.save(debug_dir / f"p{page_idx}_03_clean_bg.png")
                rendered_page.save(debug_dir / f"p{page_idx}_04_rendered.png")

        # 5. 导出最终目标格式文件
        logger.info("--- [步骤 4/4] 组装导出目标文档 ---")
        if in_path.suffix.lower()==".pdf" and out_file.suffix.lower()==".pdf":
            overlay_pdf(
                in_path,
                out_file,
                source_images,
                rendered_pages,
                searchable_entries=searchable_entries if settings.PDF_SEARCHABLE_LAYER else None,
                write_boxes=page_write_boxes,
            )
            final_output=out_file
        else:
            final_output = DocumentRenderer.export(rendered_pages, out_file, original_ext=in_path.suffix)

        elapsed = time.time() - start_ts
        logger.info(">>> 文档处理圆满完成! 耗时: %.2fs, 输出文件: %s", elapsed, final_output)
        logger.debug("test >>>>>")
        return TranslationPipelineResult(
            output_path=final_output,
            page_count=len(rendered_pages),
            line_count=len(translation_items),
            elapsed_time_sec=elapsed,
            debug_dir=debug_dir
        )

    def _load_input_images(self, file_path: Path) -> List[Image.Image]:
        """将 PDF 或单张图片统一读取为 List[Image.Image]。"""
        suffix = file_path.suffix.lower()
        if suffix in (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tiff"):
            return [load_image(file_path)]
        elif suffix == ".pdf":
            return pdf_to_images(file_path)
        else:
            raise ValueError(f"不支持的文件格式: {suffix}，仅支持常见图像及 PDF 文件")

    def _collect_translation_items(self, parse_result: DocumentParseResult, doc_type: str = "auto") -> List[TranslationItem]:
        """汇总提取多页所有行的翻译条目。"""
        items: List[TranslationItem] = []
        for page in parse_result.pages:
            lines = page.get_all_lines()
            kinds={line.id:b.type.value for b in page.blocks for line in b.lines}
            for line in lines:
                if line.text.strip() and not protected(line.text):
                    items.append(TranslationItem(
                        id=line.id,
                        page_idx=page.page_idx,
                        source_text=line.text.strip(),
                        bbox=line.bbox,
                        block_type=kinds.get(line.id,"table")
                    ))
        return items
