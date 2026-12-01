"""离线 Mock 服务：用于在未启动外部 MinerU 与 LLM 服务时的工程自测与单元测试。"""
from __future__ import annotations
import subprocess
import shutil
from pathlib import Path
from typing import Union, List, Dict
from PIL import Image

from src.schemas.bbox import BBox
from src.schemas.document import (
    BlockType,
    DocumentPage,
    DocumentParseResult,
    LayoutBlock,
    TextLine,
    TextSpan,
)
from src.schemas.translation import (
    TranslationBatchRequest,
    TranslationBatchResponse,
    TranslationItem,
)
from src.services.base import BaseParserService, BaseTranslatorService
from src.utils.logger import logger


class MockParserService(BaseParserService):
    """
    基于本地 Tesseract 或启发式网格规则的离线版面提取器。
    用于本地端到端测试，不依赖远程 MinerU。
    """

    def parse_document(
        self,
        file_path_or_image: Union[str, Path, Image.Image],
        filename: str = "document"
    ) -> DocumentParseResult:
        if isinstance(file_path_or_image, Image.Image):
            img = file_path_or_image
            temp_path = None
        else:
            path = Path(file_path_or_image)
            with Image.open(path) as f_img:
                img = f_img.convert("RGB")
            temp_path = path

        width, height = float(img.width), float(img.height)

        # 检查本地是否可用 tesseract 提取真实 BBox
        tesseract_bin = shutil.which("tesseract")
        blocks: List[LayoutBlock] = []

        if tesseract_bin and temp_path:
            try:
                cmd = [tesseract_bin, str(temp_path), "stdout", "-l", "spa+eng+chi_sim", "tsv"]
                res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
                lines_by_block = self._parse_tsv(res.stdout, width, height)
                for b_idx, (b_bbox, lines) in enumerate(lines_by_block):
                    blocks.append(LayoutBlock(
                        id=f"mock_b{b_idx}",
                        type=BlockType.TEXT,
                        bbox=b_bbox,
                        text="\n".join(l.text for l in lines),
                        lines=lines,
                        order=b_idx
                    ))
            except Exception as e:
                logger.warning("Mock Tesseract 提取失败: %s，使用内置示例块", e)

        if not blocks:
            # 基础模拟块
            b1 = BBox(x0=45, y0=150, x1=400, y1=170)
            l1 = TextLine(id="mock_l1", text="COMPANIA ANONIMA NACIONAL TELEFONOS", bbox=b1)
            blocks.append(LayoutBlock(id="b0", type=BlockType.TEXT, bbox=b1, text=l1.text, lines=[l1]))

        return DocumentParseResult(
            filename=filename,
            pages=[DocumentPage(page_idx=0, width=width, height=height, blocks=blocks)],
            metadata={"source_engine": "MockParser"}
        )

    def _parse_tsv(self, tsv_text: str, max_w: float, max_h: float) -> List[tuple[BBox, List[TextLine]]]:
        """解析 tesseract 的 TSV 输出为行及外接矩形。"""
        results: Dict[tuple[int, int], List[tuple[BBox, str]]] = {}
        for row in tsv_text.strip().split("\n")[1:]:
            parts = row.split("\t")
            if len(parts) < 12:
                continue
            level = parts[0]
            if level != "5":  # level 5 代表 word
                continue
            conf = float(parts[10])
            word = parts[11].strip()
            if not word or conf < 20:
                continue
            block_num = int(parts[2])
            line_num = int(parts[4])
            left, top, w, h = float(parts[6]), float(parts[7]), float(parts[8]), float(parts[9])
            box = BBox.from_xywh(left, top, w, h)
            results.setdefault((block_num, line_num), []).append((box, word))

        lines_by_block: Dict[int, List[TextLine]] = {}
        for (b_num, l_num), word_list in results.items():
            line_text = " ".join(w for _, w in word_list)
            # 计算行外接矩形
            line_box = word_list[0][0]
            for box, _ in word_list[1:]:
                line_box = line_box.union(box)
            lines_by_block.setdefault(b_num, []).append(TextLine(
                id=f"tsv_b{b_num}_l{l_num}",
                text=line_text,
                bbox=line_box
            ))

        output = []
        for b_num, lines in lines_by_block.items():
            block_box = lines[0].bbox
            for l in lines[1:]:
                block_box = block_box.union(l.bbox)
            output.append((block_box, lines))
        return output


class MockTranslatorService(BaseTranslatorService):
    """
    离线模拟翻译服务。
    内置高频发票/账单常见词典，将未录入部分增加翻译标记。
    """
    DICT_SPA_ZH = {
        "COMPANIA ANONIMA NACIONAL TELEFONOS DE VENEZUELA": "委内瑞拉国家电话股份有限公司",
        "Numero de Cuenta:": "账户号码:",
        "Nombre:": "客户名称:",
        "Teléfono:": "联系电话:",
        "Fecha de Emisión:": "开票日期:",
        "Fecha de Vencimiento:": "缴费截止日:",
        "Numero de Factura:": "发票号码:",
        "Serie:": "发票代码:",
        "Pague antes del": "请在此日期前支付",
        "Saldo anterior": "上期余额",
        "Pagos recibidos. Gracias": "已收付款（谢谢）",
        "Ajustes": "账务调整",
        "Saldos transferidos": "结转余额",
        "Total cargos y/o créditos anteriores": "上期费用及冲抵总额",
        "Cargos/Créditos del mes": "本月费用/抵扣项",
        "Monto": "金额",
        "TOTAL A PAGAR": "应付总额",
    }

    def translate_batch(self, request: TranslationBatchRequest) -> TranslationBatchResponse:
        translated_items: List[TranslationItem] = []
        for item in request.items:
            src = item.source_text.strip()
            # 查表匹配
            translated = None
            for k, v in self.DICT_SPA_ZH.items():
                if k.lower() in src.lower():
                    src_mod = src.replace(k, v)
                    translated = src_mod
                    break

            if not translated:
                # 简单规则：保留纯数字与符号，非纯数字加中文标记
                if src.replace(".", "").replace(",", "").replace("-", "").isdigit():
                    translated = src
                else:
                    translated = f"【译】{src}"

            translated_items.append(TranslationItem(
                id=item.id,
                page_idx=item.page_idx,
                source_text=item.source_text,
                target_text=translated,
                bbox=item.bbox,
                block_type=item.block_type
            ))

        return TranslationBatchResponse(
            items=translated_items,
            model="MockTranslator-RuleEngine",
            cost_time_ms=5.0
        )
