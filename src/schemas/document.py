"""文档结构模型定义：页面、版面区块、行、字块及表格单元格。"""
from __future__ import annotations
from enum import Enum
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
from src.schemas.bbox import BBox


class BlockType(str, Enum):
    """版面区块类型枚举。"""
    TEXT = "text"
    TITLE = "title"
    TABLE = "table"
    IMAGE = "image"
    HEADER = "header"
    FOOTER = "footer"
    CAPTION = "caption"
    EQUATION = "equation"
    SEAL = "seal"  # 印章
    UNKNOWN = "unknown"


class TextSpan(BaseModel):
    """行内的最小文字片段。"""
    id: str = Field(default="", description="片段唯一ID")
    text: str = Field(..., description="原文文本")
    bbox: BBox = Field(..., description="坐标位置")
    font_size: Optional[float] = Field(default=None, description="字体参考大小")
    font_family: Optional[str] = Field(default=None, description="字体族")
    color: Optional[TupleColor] = Field(default=None, description="文字颜色 (R, G, B)")


TupleColor = tuple[int, int, int]


class TextLine(BaseModel):
    """文本单行。"""
    id: str = Field(default="", description="行唯一ID")
    text: str = Field(..., description="行整句文本")
    bbox: BBox = Field(..., description="行外接矩形")
    spans: List[TextSpan] = Field(default_factory=list, description="行内细分片段")
    color: Optional[TupleColor] = Field(default=None, description="提取的文字主颜色")
    bg_color: Optional[TupleColor] = Field(default=None, description="提取的背景主颜色")


class TableCell(BaseModel):
    """表格单元格。"""
    row_idx: int = 0
    col_idx: int = 0
    row_span: int = 1
    col_span: int = 1
    bbox: Optional[BBox] = None
    text: str = ""
    lines: List[TextLine] = Field(default_factory=list)
    embedded_images: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="表格单元格中的内嵌图片元数据；不保存 Base64 或二进制内容",
    )


class LayoutBlock(BaseModel):
    """版面区块（如段落、标题、表格、印章等）。"""
    id: str = Field(..., description="区块ID")
    type: BlockType = Field(default=BlockType.TEXT, description="区块类型")
    bbox: BBox = Field(..., description="区块外接矩形")
    text: str = Field(default="", description="合并后的完整文本")
    lines: List[TextLine] = Field(default_factory=list, description="包含的行列表")
    table_cells: List[TableCell] = Field(default_factory=list, description="若为表格则包含单元格")
    order: int = Field(default=0, description="阅读顺序编号")


class DocumentPage(BaseModel):
    """单页文档模型。"""
    page_idx: int = Field(default=0, description="页码，从0开始")
    width: float = Field(..., description="页面宽度（像素）")
    height: float = Field(..., description="页面高度（像素）")
    blocks: List[LayoutBlock] = Field(default_factory=list, description="该页的所有版面区块")
    metadata: Dict[str, Any] = Field(default_factory=dict, description="额外页面元信息")

    def get_all_lines(self) -> List[TextLine]:
        """获取页面内所有可翻译文本行。"""
        all_lines = []
        for block in self.blocks:
            if block.type in (BlockType.TEXT, BlockType.TITLE, BlockType.HEADER, BlockType.FOOTER, BlockType.CAPTION):
                all_lines.extend(block.lines)
            elif block.type == BlockType.TABLE:
                for cell in block.table_cells:
                    all_lines.extend(cell.lines)
                if not block.table_cells:
                    all_lines.extend(block.lines)
        return all_lines


class DocumentParseResult(BaseModel):
    """完整文档解析结果。"""
    filename: str = Field(..., description="文档名")
    pages: List[DocumentPage] = Field(default_factory=list, description="多页列表")
    metadata: Dict[str, Any] = Field(default_factory=dict)
