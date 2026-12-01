"""外部服务客户端基类定义。"""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Union, List
from PIL import Image
from src.schemas.document import DocumentParseResult
from src.schemas.translation import TranslationBatchRequest, TranslationBatchResponse


class BaseParserService(ABC):
    """文档/图像版面解析服务抽象基类。"""

    @abstractmethod
    def parse_document(
        self,
        file_path_or_image: Union[str, Path, Image.Image],
        filename: str = "document"
    ) -> DocumentParseResult:
        """解析输入文档，返回统一结构化版面与文字坐标。"""
        pass


class BaseTranslatorService(ABC):
    """文本翻译服务抽象基类。"""

    @abstractmethod
    def translate_batch(
        self,
        request: TranslationBatchRequest
    ) -> TranslationBatchResponse:
        """批量翻译指定文本项列表。"""
        pass
