"""命令行 CLI 交互入口。"""
from __future__ import annotations
import argparse
import sys
from pathlib import Path

from src.config.settings import settings
from src.pipeline.orchestrator import TranslationReconstructPipeline
from src.utils.logger import logger


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="doc-translate",
        description="合同、发票、小票扫描件翻译及版面原位重建工具 (纯本地化方案)"
    )
    parser.add_argument(
        "--input", "-i",
        type=str,
        required=True,
        help="待翻译的输入文件路径 (支持 PDF、JPG、PNG 等)"
    )
    parser.add_argument(
        "--output", "-o",
        type=str,
        default=None,
        help="翻译后重建输出文件路径 (默认为 output/<name>_translated.<ext>)"
    )
    parser.add_argument(
        "--target-lang", "-t",
        type=str,
        default="zh",
        help="目标语言代码 (例如: zh, en, ja, es 等，默认: zh)"
    )
    parser.add_argument(
        "--source-lang", "-s",
        type=str,
        default="auto",
        help="源语言代码 (默认: auto 自动识别)"
    )
    parser.add_argument(
        "--doc-type",
        type=str,
        choices=["invoice", "receipt", "contract", "general"],
        default="auto",
        help="可选文档领域提示，默认 auto（流水线全自动适配，无需手动分类）"
    )
    parser.add_argument(
        "--mode",
        type=str,
        default=None,
        choices=["direct", "mineru_original", "legacy"],
        help="重建路线: direct(路线2A:原图直映+整表重绘,默认) / mineru_original(路线1:白纸原坐标重建) / legacy(旧逐格OCR反查)"
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="启用内置离线 Mock 模式（用于无远程 MinerU / LLM 时的脱机自测）"
    )
    parser.add_argument(
        "--no-debug",
        action="store_true",
        help="不保存中间调试图像 (掩膜、去字底图等)"
    )
    parser.add_argument(
        "--mineru-url",
        type=str,
        default=None,
        help="临时覆盖 MinerU 服务基础地址"
    )
    parser.add_argument(
        "--llm-url",
        type=str,
        default=None,
        help="临时覆盖 LLM 翻译服务接口地址"
    )
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.exists():
        logger.error("指定的输入文件不存在: %s", input_path)
        sys.exit(1)

    # 动态覆盖运行时配置
    if args.mineru_url:
        settings.MINERU_BASE_URL = args.mineru_url
    if args.llm_url:
        settings.LLM_BASE_URL = args.llm_url
    if args.mock:
        settings.MOCK_MODE = True

    try:
        pipeline = TranslationReconstructPipeline(mock_mode=args.mock)
        res = pipeline.process(
            input_file=input_path,
            output_path=args.output,
            target_lang=args.target_lang,
            source_lang=args.source_lang,
            doc_type=args.doc_type,
            debug=not args.no_debug,
            mode=args.mode,
        )
        print("\n" + "=" * 60)
        print("【翻译及原位重建执行成功】")
        print(f"输出文档路径 : {res.output_path}")
        print(f"处理页面总数 : {res.page_count} 页")
        print(f"翻译文本行数 : {res.line_count} 行")
        print(f"全流程总耗时 : {res.elapsed_time_sec:.2f} 秒")
        if res.debug_dir:
            print(f"中间过程归档 : {res.debug_dir}")
        print("=" * 60 + "\n")
    except Exception as e:
        logger.exception("处理过程发生异常: %s", e)
        sys.exit(2)


if __name__ == "__main__":
    main()
