"""MinerU 接口客户端适配器（完整适配 MinerU 3.4.5 及向下兼容 2.x）。

双版本协议支持：
1. MinerU 3.4.5 (v3 / Middle JSON Schema 2.0):
   - 路由: POST /v1/file_parse (参数: response_format=json, wait_timeout, tier, ocr_mode, output_formats=["middle_json"])
   - 拉取: GET /v1/files/{file_id}/content 获取 docvortex.middle 2.0 JSON
   - 结构: {"schema": "docvortex.middle", "pages": [{"page_idx", "width", "height", "blocks": [...]}]}
   - 特性: 完整提取 text/title/header/footer、table(table_body HTML + table_caption + table_footnote)、
           以及 image 块中的 image_caption / image_footnote（不再丢失图表标题与脚注）。
2. MinerU 2.x (v2 / 兼容旧接口):
   - 路由: POST /file_parse
   - 结构: {results: {doc_stem: {middle_json(pdf_info -> para_blocks), content_list}}}
"""
from __future__ import annotations

import json
import re
import tempfile
import base64
import hashlib
import io
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import requests
from PIL import Image

from src.config.languages import LANGUAGES, base_tag
from src.config.settings import settings
from src.schemas.bbox import BBox
from src.schemas.document import (
    BlockType,
    DocumentPage,
    DocumentParseResult,
    LayoutBlock,
    TableCell,
    TextLine,
    TextSpan,
)
from src.services.base import BaseParserService
from src.utils.logger import logger

_BASE64_IMG_RE = re.compile(
    r'<img\b[^>]*\bsrc\s*=\s*["\'](?P<src>data:image/(?P<format>[^;"\']+);base64,(?P<data>[A-Za-z0-9+/=\s]+))["\'][^>]*>',
    re.IGNORECASE,
)


def _extract_embedded_image_metadata(html_fragment: str) -> List[Dict[str, Any]]:
    """解码并校验内嵌图片，仅保留不含图片载荷的安全元数据。"""
    metadata: List[Dict[str, Any]] = []
    for match in _BASE64_IMG_RE.finditer(html_fragment):
        payload = re.sub(r"\s+", "", match.group("data"))
        try:
            binary = base64.b64decode(payload, validate=True)
            with Image.open(io.BytesIO(binary)) as image:
                image.load()
                metadata.append(
                    {
                        "mime": f"image/{match.group('format').lower()}",
                        "width": image.width,
                        "height": image.height,
                        "sha256": hashlib.sha256(binary).hexdigest(),
                        "kind": "embedded",
                    }
                )
        except Exception as exc:
            metadata.append(
                {
                    "mime": f"image/{match.group('format').lower()}",
                    "sha256": None,
                    "invalid": True,
                    "error": str(exc)[:120],
                    "kind": "embedded",
                }
            )
    return metadata


class _TableHTMLParser(HTMLParser):
    """轻量级 HTML 表格解析器，提取所有 <td>/<th> 文本及 rowspan/colspan。"""

    def __init__(self):
        super().__init__()
        self._span = (1, 1)
        self._rows: List[List[tuple]] = []
        self._current_row: Optional[List[tuple]] = None
        self._in_cell = False
        self._cell_buf = ""

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._current_row = []
        elif tag in ("td", "th"):
            a = dict(attrs)
            self._span = tuple(
                int(a[k]) if str(a.get(k, "")).isdigit() and 0 < int(a[k]) <= 1000 else 1
                for k in ("rowspan", "colspan")
            )
            self._in_cell = True
            self._cell_buf = ""
        elif tag == "img" and self._in_cell:
            a = dict(attrs)
            src = str(a.get("src") or "")
            if src.lower().startswith("data:image/") and ";base64," in src.lower():
                self._cell_buf += f'<img src="{src}">'

    def handle_endtag(self, tag):
        if tag in ("td", "th"):
            if self._current_row is not None:
                cleaned = _BASE64_IMG_RE.sub("", self._cell_buf).strip()
                embedded = _extract_embedded_image_metadata(self._cell_buf)
                self._current_row.append((cleaned, *self._span, embedded))
            self._in_cell = False
            self._cell_buf = ""
        elif tag == "tr":
            if self._current_row is not None:
                self._rows.append(self._current_row)
                self._current_row = None

    def handle_data(self, data):
        if self._in_cell:
            self._cell_buf += data

    def get_rows(self) -> List[List[tuple]]:
        return self._rows


def _parse_table_html(html: str) -> List[List[tuple]]:
    parser = _TableHTMLParser()
    parser.feed(html)
    return parser.get_rows()


def _map_block_type(type_str: str) -> BlockType:
    t = (type_str or "text").lower()
    if t in ("title", "heading", "section_header"):
        return BlockType.TITLE
    if t in ("table", "table_body"):
        return BlockType.TABLE
    if t in ("header", "page_header"):
        return BlockType.HEADER
    if t in ("footer", "page_footer", "footnote", "table_footnote", "image_footnote"):
        return BlockType.FOOTER
    if t in ("image", "figure", "image_body"):
        return BlockType.IMAGE
    if t in ("equation", "formula"):
        return BlockType.EQUATION
    return BlockType.TEXT


def _extract_inline_texts_v3(node: Any) -> List[Tuple[str, Optional[List[float]]]]:
    """
    递归提取 MinerU 3.4.5 Middle JSON Schema 2.0 中 content / InlineSpan 的文本与可选坐标。
    """
    out: List[Tuple[str, Optional[List[float]]]] = []
    if isinstance(node, str):
        cleaned = _BASE64_IMG_RE.sub("", node).strip()
        if cleaned:
            out.append((cleaned, None))
        return out

    if isinstance(node, list):
        for item in node:
            out.extend(_extract_inline_texts_v3(item))
        return out

    if isinstance(node, dict):
        node_type = str(node.get("type") or "").lower()
        if node_type in ("image_body", "image"):
            return out
        bbox = node.get("bbox")
        content = node.get("content")
        if isinstance(content, str):
            cleaned = _BASE64_IMG_RE.sub("", content).strip()
            if cleaned:
                out.append((cleaned, bbox))
            return out
        if isinstance(content, list):
            for child in content:
                child_items = _extract_inline_texts_v3(child)
                for txt, cb in child_items:
                    out.append((txt, cb or bbox))
            return out
        text_val = node.get("text")
        if isinstance(text_val, str) and text_val.strip():
            out.append((_BASE64_IMG_RE.sub("", text_val).strip(), bbox))
    return out


class MinerUClient(BaseParserService):
    """
    MinerU 解析服务客户端（适配 MinerU 3.4.5 /v1/file_parse 及旧版 /file_parse）。
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: Optional[int] = None,
        api_version: Optional[str] = None,
        tier: Optional[str] = None,
        ocr_mode: Optional[str] = None,
    ):
        self.base_url = (base_url or settings.MINERU_BASE_URL).rstrip("/")
        self.api_key = api_key or settings.MINERU_API_KEY
        self.timeout = timeout or settings.MINERU_TIMEOUT
        self.api_version = (api_version or settings.MINERU_API_VERSION).lower()
        self.tier = tier or settings.MINERU_TIER
        self.ocr_mode = ocr_mode or settings.MINERU_OCR_MODE
        self.session = requests.Session()

    def parse_document(
        self,
        file_path_or_image: Union[str, Path, Image.Image],
        filename: str = "document",
        source_lang: str = "auto",
    ) -> DocumentParseResult:
        """解析输入文件或 PIL 图像，返回统一标准 DocumentParseResult 模型。"""
        temp_pdf_to_clean: Optional[Path] = None
        orig_suffix = ".jpg"

        if isinstance(file_path_or_image, Image.Image):
            temp_file = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
            file_path_or_image.save(temp_file.name, "PDF", resolution=150.0)
            target_path = Path(temp_file.name)
            temp_pdf_to_clean = target_path
            orig_suffix = ".pdf"
            if not filename.endswith(".pdf"):
                filename = f"{filename}.pdf"
        else:
            path = Path(file_path_or_image)
            if not path.is_file():
                raise FileNotFoundError(f"文件不存在: {path}")
            orig_suffix = path.suffix.lower()
            target_path = path
            filename = path.name

        try:
            raw = self._dispatch_parse(target_path, orig_suffix, source_lang)
            return self._convert_to_document_model(raw, filename)
        finally:
            if temp_pdf_to_clean and temp_pdf_to_clean.exists():
                try:
                    temp_pdf_to_clean.unlink()
                except Exception:
                    pass

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _mime_type(suffix: str) -> str:
        return {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".pdf": "application/pdf",
            ".bmp": "image/bmp",
            ".webp": "image/webp",
            ".tiff": "image/tiff",
        }.get(suffix.lower(), "application/octet-stream")

    def _dispatch_parse(self, file_path: Path, orig_suffix: str, source_lang: str) -> Dict[str, Any]:
        """根据配置或自动探测路由至 MinerU 3.4.5 (/v1/file_parse) 或 2.x (/file_parse)。"""
        if self.api_version == "v2":
            return self._call_file_parse_v2(file_path, orig_suffix, source_lang)

        if self.api_version == "v3":
            return self._call_file_parse_v3(file_path, orig_suffix, source_lang)

        # auto 模式：优先调用 MinerU 3.4.5 /v1/file_parse，若 404/405 则自动降级 v2
        try:
            return self._call_file_parse_v3(file_path, orig_suffix, source_lang)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (404, 405):
                logger.info("服务端不支持 /v1/file_parse (HTTP %d)，自动切换至旧版 /file_parse", e.response.status_code)
                return self._call_file_parse_v2(file_path, orig_suffix, source_lang)
            raise

    def _call_file_parse_v3(
        self, file_path: Path, orig_suffix: str = ".pdf", source_lang: str = "auto"
    ) -> Dict[str, Any]:
        """
        MinerU 3.4.5 标准接口调用：
        1. POST /v1/file_parse（支持 tier / ocr_mode / output_formats=["middle_json"]）
        2. GET /v1/files/{file_id}/content 下载 MiddleJson Schema 2.0
        """
        url = f"{self.base_url}/v1/file_parse"
        mime_type = self._mime_type(orig_suffix)
        params: Dict[str, Any] = {
            "response_format": "json",
            "wait_timeout": self.timeout,
            "tier": self.tier,
            "ocr_mode": self.ocr_mode,
            "output_formats": ["middle_json"],
        }
        if base_tag(source_lang) in LANGUAGES:
            params["lang"] = LANGUAGES[base_tag(source_lang)][2]

        logger.info(
            "向 MinerU 3.4.5 发起解析: %s, 文件=%s (tier=%s, ocr_mode=%s)",
            url, file_path.name, self.tier, self.ocr_mode,
        )
        with open(file_path, "rb") as f:
            resp = self.session.post(
                url,
                params=params,
                files={"files": (file_path.name, f, mime_type)},
                headers=self._headers(),
                timeout=self.timeout + 20,
            )

        resp.raise_for_status()
        payload = resp.json()

        # 若响应直接内联了 middle_json (pages / pdf_info)，直接返回
        if isinstance(payload, dict) and ("pages" in payload or "pdf_info" in payload):
            return payload

        # 否则按 MinerU 3.4.5 files -> output_files -> middle_json -> file_id 拉取内容
        for item in payload.get("files", []):
            out_files = item.get("output_files") or {}
            mj_info = out_files.get("middle_json")
            if mj_info and mj_info.get("file_id"):
                file_id = mj_info["file_id"]
                dl_url = f"{self.base_url}/v1/files/{file_id}/content"
                dl_resp = self.session.get(dl_url, headers=self._headers(), timeout=120)
                dl_resp.raise_for_status()
                return dl_resp.json()

        # 兜底：部分代理网关可能仍返回 results 结构
        if "results" in payload:
            return payload

        raise RuntimeError(f"MinerU 3.4.5 响应中未找到 middle_json: {str(payload)[:300]}")

    def _call_file_parse_v2(
        self, file_path: Path, orig_suffix: str = ".jpg", source_lang: str = "auto"
    ) -> Dict[str, Any]:
        """旧版 MinerU 2.x POST /file_parse 接口调用。"""
        url = f"{self.base_url}/file_parse"
        mime_type = self._mime_type(orig_suffix)

        form_data = {
            "backend": settings.MINERU_BACKEND,
            "parse_method": settings.MINERU_PARSE_METHOD,
            "lang_list": [LANGUAGES[base_tag(source_lang)][2]] if base_tag(source_lang) in LANGUAGES else ["ch", "latin"],
            "table_enable": True,
            "formula_enable": False,
            "return_md": False,
            "return_middle_json": True,
            "return_content_list": True,
            "return_model_output": False,
            "response_format_zip": False,
            "return_images": True
        }

        logger.info("向 MinerU 2.x 发起解析: %s, 文件=%s (mime=%s)", url, file_path.name, mime_type)
        with open(file_path, "rb") as f:
            files = [("files", (file_path.name, f, mime_type))]
            resp = self.session.post(
                url, files=files, data=form_data, headers=self._headers(), timeout=self.timeout
            )
        logger.debug("MinerU 2.x 响应: %s", resp.json())
        if resp.status_code != 200:
            raise RuntimeError(
                f"MinerU 服务响应异常: HTTP {resp.status_code} - {resp.text[:500]}"
            )
        return resp.json()

    # ------------------------------------------------------------------
    # 响应解析适配层：统一支持 MinerU 3.4.5 Schema 2.0 与旧版 2.x
    # ------------------------------------------------------------------

    def _convert_to_document_model(
        self, raw_data: Dict[str, Any], filename: str
    ) -> DocumentParseResult:
        """MinerU 响应（3.4.5 Schema 2.0 或 2.x） → DocumentParseResult 标准模型。"""
        if not isinstance(raw_data, dict):
            return DocumentParseResult(filename=filename, pages=[], metadata={"source_engine": "MinerU"})

        # 路径 A：直接是 MinerU 3.4.5 Middle JSON Schema 2.0 ({"pages": [...]})
        if "pages" in raw_data and isinstance(raw_data["pages"], list):
            return self._parse_v3_middle_json(raw_data, filename)

        # 路径 B：直接是旧版 middle_json ({"pdf_info": [...]})
        if "pdf_info" in raw_data and isinstance(raw_data["pdf_info"], list):
            pages = [self._parse_para_blocks_page(p) for p in raw_data["pdf_info"]]
            return DocumentParseResult(filename=filename, pages=pages, metadata={"source_engine": "MinerU-v2"})

        # 路径 C：旧版包装结构 {results: {doc_stem: {middle_json, content_list}}}
        results: Dict[str, Any] = raw_data.get("results") or {}
        if not results:
            logger.warning("MinerU 响应为空，返回空白解析结果")
            return DocumentParseResult(filename=filename, pages=[], metadata={"source_engine": "MinerU"})

        doc_stem = list(results.keys())[0]
        doc_data: Dict[str, Any] = results[doc_stem] or {}

        raw_mj = doc_data.get("middle_json")
        middle_json: Optional[Dict[str, Any]] = None
        if isinstance(raw_mj, str):
            try:
                middle_json = json.loads(raw_mj)
            except Exception:
                middle_json = None
        elif isinstance(raw_mj, dict):
            middle_json = raw_mj

        if middle_json and "pages" in middle_json:
            return self._parse_v3_middle_json(middle_json, filename)

        pages: List[DocumentPage] = []
        if middle_json and "pdf_info" in middle_json:
            for page_info in middle_json["pdf_info"]:
                pages.append(self._parse_para_blocks_page(page_info))
        else:
            raw_cl = doc_data.get("content_list")
            content_list: List[Dict[str, Any]] = []
            if isinstance(raw_cl, str):
                try:
                    content_list = json.loads(raw_cl)
                except Exception:
                    pass
            elif isinstance(raw_cl, list):
                content_list = raw_cl
            pages = self._parse_from_content_list(content_list)

        return DocumentParseResult(
            filename=filename,
            pages=pages,
            metadata={
                "source_engine": "MinerU",
                "doc_stem": doc_stem,
                "backend": raw_data.get("backend", ""),
                "version": raw_data.get("version", ""),
            },
        )

    def _parse_v3_middle_json(
        self, middle_json: Dict[str, Any], filename: str
    ) -> DocumentParseResult:
        """解析 MinerU 3.4.5 Middle JSON Schema 2.0 (docvortex.middle)。"""
        producer = (middle_json.get("metadata") or {}).get("producer") or {}
        ext_mineru = (middle_json.get("extensions") or {}).get("mineru") or {}
        pages: List[DocumentPage] = []

        for idx, page_dict in enumerate(middle_json.get("pages") or []):
            page_idx = int(page_dict.get("page_idx", idx))
            page_size = page_dict.get("page_size")
            if isinstance(page_size, (list, tuple)) and len(page_size) >= 2:
                width, height = float(page_size[0]), float(page_size[1])
            else:
                width = float(page_dict.get("width") or 1000.0)
                height = float(page_dict.get("height") or 1414.0)

            layout_blocks: List[LayoutBlock] = []
            for b_idx, blk in enumerate(page_dict.get("blocks") or []):
                b_type_str = str(blk.get("type") or "text").lower()
                b_bbox_raw = blk.get("bbox") or [0.0, 0.0, width, height]
                b_bbox = BBox.from_sequence(b_bbox_raw)
                block_order = int(blk.get("index", blk.get("id", b_idx)))

                # 1. 表格块：同时提取 table_body HTML 与 table_caption / table_footnote
                if b_type_str == "table":
                    tbl_blocks = self._parse_v3_table_block(blk, b_idx, page_idx, b_bbox, block_order)
                    layout_blocks.extend(tbl_blocks)
                    continue

                # 2. 图片块：跳过 image_body，但保留 image_caption / image_footnote 可翻译文本
                if b_type_str in ("image", "figure"):
                    caption_blocks = self._parse_v3_image_captions(blk, b_idx, page_idx, b_bbox, block_order)
                    layout_blocks.extend(caption_blocks)
                    continue

                # 3. 文本 / 标题 / 页眉 / 页脚 / 列表块
                b_type = _map_block_type(b_type_str)
                lines = self._extract_v3_lines(blk, page_idx, b_idx, b_bbox)
                if not lines:
                    continue
                layout_blocks.append(
                    LayoutBlock(
                        id=f"p{page_idx}_b{b_idx}",
                        type=b_type,
                        bbox=b_bbox,
                        text="\n".join(ln.text for ln in lines),
                        lines=lines,
                        order=block_order,
                    )
                )

            pages.append(
                DocumentPage(
                    page_idx=page_idx,
                    width=width,
                    height=height,
                    blocks=layout_blocks,
                )
            )

        return DocumentParseResult(
            filename=filename,
            pages=pages,
            metadata={
                "source_engine": "MinerU-3.x",
                "schema": middle_json.get("schema", "docvortex.middle"),
                "schema_version": middle_json.get("schema_version", "2.0"),
                "version": producer.get("version", "3.4.5"),
                "tier": ext_mineru.get("tier", self.tier),
                "parse_mode": ext_mineru.get("parse_mode", self.ocr_mode),
            },
        )

    def _extract_v3_lines(
        self, blk: Dict[str, Any], page_idx: int, b_idx: int, default_bbox: BBox
    ) -> List[TextLine]:
        """从 MinerU 3.4.5 block 中提取 TextLine 列表（兼容 lines、content InlineSpan 与平铺 text）。"""
        lines: List[TextLine] = []

        # 情况 1：显式提供 lines 数组
        raw_lines = blk.get("lines")
        if isinstance(raw_lines, list) and raw_lines:
            for l_idx, rl in enumerate(raw_lines):
                l_bbox = BBox.from_sequence(rl.get("bbox") or default_bbox.as_list())
                spans_raw = rl.get("spans") or rl.get("content") or []
                parts: List[str] = []
                spans: List[TextSpan] = []
                if isinstance(spans_raw, list):
                    for s_idx, rs in enumerate(spans_raw):
                        if isinstance(rs, dict):
                            txt = rs.get("content") or rs.get("text") or ""
                            sb = BBox.from_sequence(rs.get("bbox") or l_bbox.as_list())
                        else:
                            txt = str(rs)
                            sb = l_bbox
                        txt = _BASE64_IMG_RE.sub("", txt).strip()
                        if not txt:
                            continue
                        parts.append(txt)
                        spans.append(TextSpan(id=f"p{page_idx}_b{b_idx}_l{l_idx}_s{s_idx}", text=txt, bbox=sb))
                elif isinstance(spans_raw, str) and spans_raw.strip():
                    parts.append(_BASE64_IMG_RE.sub("", spans_raw).strip())
                line_text = "".join(parts) or _BASE64_IMG_RE.sub("", str(rl.get("text") or "")).strip()
                if line_text:
                    lines.append(TextLine(id=f"p{page_idx}_b{b_idx}_l{l_idx}", text=line_text, bbox=l_bbox, spans=spans))
            if lines:
                return lines

        # 情况 2：Schema 2.0 标准 content 数组（InlineSpan 列表）
        extracted = _extract_inline_texts_v3(blk.get("content"))
        if extracted:
            # 若每个 span 有独立 bbox 且在垂直方向分行，则按行分组；否则合并为单块行
            grouped: List[Tuple[List[str], BBox]] = []
            for txt, raw_b in extracted:
                sb = BBox.from_sequence(raw_b) if raw_b and len(raw_b) >= 4 else default_bbox
                if grouped and abs(sb.center_y - grouped[-1][1].center_y) <= max(4.0, min(sb.height, grouped[-1][1].height) * 0.5):
                    grouped[-1][0].append(txt)
                    grouped[-1] = (grouped[-1][0], grouped[-1][1].union(sb))
                else:
                    grouped.append(([txt], sb))
            for l_idx, (parts, l_bbox) in enumerate(grouped):
                line_text = " ".join(parts).strip()
                if line_text:
                    lines.append(
                        TextLine(
                            id=f"p{page_idx}_b{b_idx}_l{l_idx}",
                            text=line_text,
                            bbox=l_bbox,
                            spans=[TextSpan(id=f"p{page_idx}_b{b_idx}_l{l_idx}_s0", text=line_text, bbox=l_bbox)],
                        )
                    )
            return lines

        # 情况 3：纯 text 字段
        plain = _BASE64_IMG_RE.sub("", str(blk.get("text") or "")).strip()
        if plain:
            lines.append(
                TextLine(
                    id=f"p{page_idx}_b{b_idx}_l0",
                    text=plain,
                    bbox=default_bbox,
                    spans=[TextSpan(id=f"p{page_idx}_b{b_idx}_l0_s0", text=plain, bbox=default_bbox)],
                )
            )
        return lines

    def _parse_v3_table_block(
        self, blk: Dict[str, Any], b_idx: int, page_idx: int, b_bbox: BBox, order: int
    ) -> List[LayoutBlock]:
        """解析 MinerU 3.4.5 表格块：拆分 table_body (HTML) 与 table_caption / table_footnote。"""
        out_blocks: List[LayoutBlock] = []
        html_content: Optional[str] = None
        body_bbox = b_bbox

        items = blk.get("content") if isinstance(blk.get("content"), list) else []
        for sub_idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            sub_type = str(item.get("type") or "").lower()
            sub_bbox = BBox.from_sequence(item.get("bbox") or b_bbox.as_list())
            if sub_type == "table_body":
                body_bbox = sub_bbox
                raw_html = item.get("html") or item.get("content")
                if isinstance(raw_html, str) and "<tr" in raw_html.lower():
                    html_content = raw_html
                elif isinstance(raw_html, list):
                    for sp in raw_html:
                        if isinstance(sp, dict) and isinstance(sp.get("html") or sp.get("content"), str):
                            cand = sp.get("html") or sp.get("content")
                            if "<tr" in cand.lower():
                                html_content = cand
                                break
            elif sub_type in ("table_caption", "table_footnote"):
                cap_lines = self._extract_v3_lines(item, page_idx, b_idx * 100 + sub_idx, sub_bbox)
                if cap_lines:
                    out_blocks.append(
                        LayoutBlock(
                            id=f"p{page_idx}_b{b_idx}_{sub_type}_{sub_idx}",
                            type=BlockType.FOOTER if sub_type == "table_footnote" else BlockType.TEXT,
                            bbox=sub_bbox,
                            text="\n".join(ln.text for ln in cap_lines),
                            lines=cap_lines,
                            order=order,
                        )
                    )

        # 兼容直接挂在 blk["html"] 或 blk["blocks"] 上的情况
        if not html_content and isinstance(blk.get("html"), str):
            html_content = blk["html"]

        if html_content:
            rows = _parse_table_html(html_content)
            cells: List[TableCell] = []
            occupied: Dict[int, int] = {}
            for r_idx, row in enumerate(rows):
                c_idx = 0
                for row_data in row:
                    cell_text = row_data[0]
                    row_span = row_data[1]
                    col_span = row_data[2]
                    embedded_images = row_data[3] if len(row_data) > 3 else []
                    while occupied.get(c_idx, 0) > r_idx:
                        c_idx += 1
                    for column in range(c_idx, c_idx + col_span):
                        occupied[column] = r_idx + row_span
                    cells.append(
                        TableCell(
                            row_idx=r_idx,
                            col_idx=c_idx,
                            row_span=row_span,
                            col_span=col_span,
                            text=cell_text,
                            bbox=None,
                            embedded_images=embedded_images,
                        )
                    )
                    c_idx += col_span
            if cells:
                out_blocks.insert(
                    0,
                    LayoutBlock(
                        id=f"p{page_idx}_b{b_idx}",
                        type=BlockType.TABLE,
                        bbox=body_bbox,
                        text="\n".join(c.text for c in cells if c.text),
                        table_cells=cells,
                        order=order,
                    ),
                )
        return out_blocks

    def _parse_v3_image_captions(
        self, blk: Dict[str, Any], b_idx: int, page_idx: int, b_bbox: BBox, order: int
    ) -> List[LayoutBlock]:
        """保留图片块几何坐标（供 mineru_original 模式贴回原图 Logo/插图），并提取 image_caption / image_footnote 文本。"""
        out_blocks: List[LayoutBlock] = [
            LayoutBlock(
                id=f"p{page_idx}_b{b_idx}_img",
                type=BlockType.IMAGE,
                bbox=b_bbox,
                text="",
                lines=[],
                order=order,
            )
        ]
        items = blk.get("content") if isinstance(blk.get("content"), list) else []
        for sub_idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            sub_type = str(item.get("type") or "").lower()
            if sub_type not in ("image_caption", "image_footnote"):
                continue
            sub_bbox = BBox.from_sequence(item.get("bbox") or b_bbox.as_list())
            cap_lines = self._extract_v3_lines(item, page_idx, b_idx * 100 + sub_idx, sub_bbox)
            if cap_lines:
                out_blocks.append(
                    LayoutBlock(
                        id=f"p{page_idx}_b{b_idx}_{sub_type}_{sub_idx}",
                        type=BlockType.FOOTER if sub_type == "image_footnote" else BlockType.TEXT,
                        bbox=sub_bbox,
                        text="\n".join(ln.text for ln in cap_lines),
                        lines=cap_lines,
                        order=order,
                    )
                )
        return out_blocks

    def _parse_para_blocks_page(self, page_dict: Dict[str, Any]) -> DocumentPage:
        """旧版 MinerU 2.x middle_json (pdf_info -> para_blocks) 兼容解析。"""
        page_idx: int = page_dict.get("page_idx", 0)
        page_size: List[float] = page_dict.get("page_size") or [1000.0, 1414.0]
        width, height = float(page_size[0]), float(page_size[1])

        para_blocks: List[Dict[str, Any]] = page_dict.get("para_blocks") or []
        layout_blocks: List[LayoutBlock] = []

        for b_idx, pb in enumerate(para_blocks):
            b_type_str = (pb.get("type") or "text").lower()
            b_bbox_raw = pb.get("bbox") or [0, 0, width, height]
            b_bbox = BBox.from_sequence(b_bbox_raw)

            if b_type_str == "image":
                layout_blocks.append(
                    LayoutBlock(
                        id=f"p{page_idx}_b{b_idx}_img",
                        type=BlockType.IMAGE,
                        bbox=b_bbox,
                        text="",
                        lines=[],
                        order=b_idx,
                    )
                )
                continue

            if b_type_str == "table":
                block = self._parse_table_para_block(pb, b_idx, page_idx, b_bbox)
                if block:
                    layout_blocks.append(block)
                continue

            b_type = _map_block_type(b_type_str)
            lines: List[TextLine] = []
            for l_idx, rl in enumerate(pb.get("lines") or []):
                l_bbox_raw = rl.get("bbox") or b_bbox.as_list()
                l_bbox = BBox.from_sequence(l_bbox_raw)
                spans: List[TextSpan] = []
                parts: List[str] = []

                for s_idx, rs in enumerate(rl.get("spans") or []):
                    text = rs.get("content") or rs.get("text") or ""
                    if not text or not text.strip():
                        continue
                    parts.append(text)
                    s_bbox = BBox.from_sequence(rs.get("bbox") or l_bbox.as_list())
                    spans.append(
                        TextSpan(
                            id=f"p{page_idx}_b{b_idx}_l{l_idx}_s{s_idx}",
                            text=text,
                            bbox=s_bbox,
                        )
                    )

                line_text = "".join(parts)
                if line_text.strip():
                    lines.append(
                        TextLine(
                            id=f"p{page_idx}_b{b_idx}_l{l_idx}",
                            text=line_text,
                            bbox=l_bbox,
                            spans=spans,
                        )
                    )

            if not lines:
                continue

            layout_blocks.append(
                LayoutBlock(
                    id=f"p{page_idx}_b{b_idx}",
                    type=b_type,
                    bbox=b_bbox,
                    text="\n".join(l.text for l in lines),
                    lines=lines,
                    order=b_idx,
                )
            )

        return DocumentPage(page_idx=page_idx, width=width, height=height, blocks=layout_blocks)

    def _parse_table_para_block(
        self, pb: Dict[str, Any], b_idx: int, page_idx: int, b_bbox: BBox
    ) -> Optional[LayoutBlock]:
        html_content: Optional[str] = None
        for sub_blk in pb.get("blocks") or []:
            for line in sub_blk.get("lines") or []:
                for span in line.get("spans") or []:
                    if span.get("html"):
                        html_content = span["html"]
                        break
                if html_content:
                    break
            if html_content:
                break

        if not html_content:
            return None

        rows = _parse_table_html(html_content)
        cells: List[TableCell] = []
        occupied: Dict[int, int] = {}
        for r_idx, row in enumerate(rows):
            c_idx = 0
            for row_data in row:
                cell_text = row_data[0]
                row_span = row_data[1]
                col_span = row_data[2]
                embedded_images = row_data[3] if len(row_data) > 3 else []
                while occupied.get(c_idx, 0) > r_idx:
                    c_idx += 1
                for column in range(c_idx, c_idx + col_span):
                    occupied[column] = r_idx + row_span
                cells.append(
                    TableCell(
                        row_idx=r_idx,
                        col_idx=c_idx,
                        row_span=row_span,
                        col_span=col_span,
                        text=cell_text,
                        bbox=None,
                        embedded_images=embedded_images,
                    )
                )
                c_idx += col_span

        if not cells:
            return None

        return LayoutBlock(
            id=f"p{page_idx}_b{b_idx}",
            type=BlockType.TABLE,
            bbox=b_bbox,
            text="\n".join(c.text for c in cells if c.text),
            table_cells=cells,
            order=b_idx,
        )

    def _parse_from_content_list(
        self, content_list: List[Dict[str, Any]]
    ) -> List[DocumentPage]:
        page_dict: Dict[int, List[LayoutBlock]] = {}

        for idx, item in enumerate(content_list):
            p_idx = item.get("page_idx", 0)
            text = (item.get("text") or "").strip()
            if not text:
                continue

            raw_bbox = item.get("bbox") or [0, 0, 1000, 50]
            bbox = BBox.from_sequence(raw_bbox)
            block_type = _map_block_type(item.get("type") or "text")

            line = TextLine(
                id=f"p{p_idx}_cl{idx}_l0",
                text=text,
                bbox=bbox,
                spans=[TextSpan(id=f"p{p_idx}_cl{idx}_s0", text=text, bbox=bbox)],
            )
            block = LayoutBlock(
                id=f"p{p_idx}_cl{idx}",
                type=block_type,
                bbox=bbox,
                text=text,
                lines=[line],
                order=idx,
            )
            page_dict.setdefault(p_idx, []).append(block)

        pages = [
            DocumentPage(page_idx=p_idx, width=1000.0, height=1414.0, blocks=blks)
            for p_idx, blks in sorted(page_dict.items())
        ]
        return pages or [DocumentPage(page_idx=0, width=1000.0, height=1414.0, blocks=[])]
