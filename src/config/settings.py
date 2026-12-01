"""全局配置管理模块，支持环境变量与配置文件自动加载。"""
import os
from pathlib import Path
from typing import Optional
from pydantic import Field

try:
    from pydantic_settings import BaseSettings, SettingsConfigDict

    class _BaseConfig(BaseSettings):
        model_config = SettingsConfigDict(
            env_file=(".env", ".env.local"),
            env_file_encoding="utf-8",
            extra="ignore"
        )
except ImportError:
    from pydantic import BaseModel

    class _BaseConfig(BaseModel):
        """当未安装 pydantic-settings 时的纯 BaseModel 降级基类。"""
        def __init__(self, **kwargs):
            # 简易加载 .env
            env_dict = {}
            for env_path in (".env", ".env.local"):
                if os.path.exists(env_path):
                    try:
                        with open(env_path, "r", encoding="utf-8") as f:
                            for line in f:
                                line = line.strip()
                                if line and not line.startswith("#") and "=" in line:
                                    k, v = line.split("=", 1)
                                    env_dict[k.strip()] = v.strip().strip("'\"")
                    except Exception:
                        pass
            # 合并 os.environ
            env_dict.update(os.environ)

            # 字段属性转换
            model_fields = self.model_fields if hasattr(self, "model_fields") else self.__fields__
            for name, f_info in model_fields.items():
                if name in env_dict and name not in kwargs:
                    val = env_dict[name]
                    # 基本类型转换
                    if val.lower() in ("true", "1"):
                        kwargs[name] = True
                    elif val.lower() in ("false", "0"):
                        kwargs[name] = False
                    elif val.isdigit():
                        kwargs[name] = int(val)
                    else:
                        kwargs[name] = val
            super().__init__(**kwargs)


class AppSettings(_BaseConfig):
    # 基础运行配置
    PROJECT_NAME: str = "doc-translate-reconstruct"
    MOCK_MODE: bool = Field(default=False, description="是否启用内置离线 Mock 模式（用于无外部服务连接时的自测）")
    DEBUG: bool = Field(default=True, description="是否保存中间调试图片（掩膜、底图、排版框）")
    OUTPUT_DIR: str = Field(default="output", description="结果默认输出目录")
    RECONSTRUCT_MODE: str = Field(
        default="direct",
        description="重建路线: direct (MiddleJson直映+整表原位重绘) / mineru_original (白纸原坐标重建) / legacy (旧逐格OCR反查)",
    )

    # MinerU 服务配置（兼容 MinerU 3.4.5 /v1/file_parse 与旧版 /file_parse）
    MINERU_BASE_URL: str = Field(default="http://localhost:8011", description="MinerU 解析服务基础地址")
    MINERU_API_VERSION: str = Field(default="auto", description="MinerU API 版本: auto / v3 (3.4.5) / v2 (旧版)")
    MINERU_API_TYPE: str = Field(default="official", description="接口类型: official 或 mineru-api")
    MINERU_API_KEY: Optional[str] = Field(default=None, description="MinerU 鉴权 Key（如有）")
    MINERU_TIER: str = Field(default="standard", description="MinerU 3.4.5 解析档位: standard / fast / pro")
    MINERU_OCR_MODE: str = Field(default="ocr", description="MinerU 3.4.5 OCR模式: auto / ocr / txt")
    MINERU_BACKEND: str = Field(default="pipeline", description="MinerU 2.x 后端: pipeline / vlm-sglang-client")
    MINERU_PARSE_METHOD: str = Field(default="auto", description="解析方式: auto / ocr / txt")
    MINERU_TIMEOUT: int = Field(default=300, description="MinerU 请求超时时间（秒）")

    # LLM 翻译服务配置 (兼容 OpenAI 规范，如 vLLM / Ollama / LiteLLM)
    LLM_BASE_URL: str = Field(default="http://localhost:8000/v1", description="LLM 翻译服务接口地址")
    LLM_API_KEY: str = Field(default="EMPTY", description="LLM API Key")
    LLM_MODEL: str = Field(default="Qwen2.5-7B-Instruct", description="用于翻译的大语言模型名称")
    LLM_TEMPERATURE: float = Field(default=0.1, description="生成随机度，翻译任务需低温保证确定性")
    LLM_MAX_TOKENS: int = Field(default=32768, description="llm max tokens")
    LLM_TIMEOUT: int = Field(default=90, description="翻译请求超时时间（秒）")
    LLM_BATCH_SIZE: int = Field(default=12, description="单次请求翻译的行块批次大小")
    LLM_MAX_QPS: float = Field(default=4.0, description="LLM 请求最大 QPS 限流")
    LLM_CACHE_ENABLED: bool = Field(default=True, description="是否启用本地 SQLite 翻译缓存")
    LLM_CACHE_DB: str = Field(default=".cache/translation_cache.db", description="翻译缓存 SQLite 文件路径")
    LLM_THINKING_MODE: str = Field(default="auto", description="推理开关适配: auto / disabled / chat_template_off / none")

    # OCR 感知引擎配置
    OCR_ENGINE: str = Field(default="auto", description="本地 OCR 引擎: auto / rapidocr / tesseract")

    # 背景擦除修复配置 (Inpainting)
    INPAINT_METHOD: str = Field(default="auto", description="擦除算法: auto / lama_onnx / lama / opencv / patch")
    LAMA_API_URL: Optional[str] = Field(default=None, description="LaMa / IOPaint HTTP 服务地址（如有部署）")
    LAMA_ONNX_MODEL_PATH: str = Field(default="assets/models/lama_fp32.onnx", description="本地 CPU LaMa ONNX 模型路径")
    MASK_DILATION_PX: int = Field(default=4, description="OCR 文字笔画外扩膨胀像素值")
    PRESERVE_TABLE_LINES: bool = Field(default=True, description="是否保护表格边框不被误抹")
    PRESERVE_STAMPS: bool = Field(default=True, description="是否保护红色/蓝色印章不被误抹")

    # 排版与字体配置
    FONT_DIR: str = Field(default="assets/fonts", description="本地字体资源目录")
    DEFAULT_FONT_CJK: str = Field(default="Arial Unicode.ttf", description="中文字体")
    DEFAULT_FONT_LATIN: str = Field(default="Arial.ttf", description="英文字体")
    MIN_FONT_SIZE: int = Field(default=6, description="自适应缩放允许的最小字号（pt）")
    MAX_FONT_SIZE: int = Field(default=64, description="自适应缩放允许的最大字号（pt）")
    LINE_SPACING_RATIO: float = Field(default=1.15, description="默认行间距比例")
    CONDENSED_MIN_RATIO: float = Field(default=0.80, description="横向字形挤压压缩阈值极限")
    ENABLE_VISUAL_BLENDING: bool = Field(default=True, description="是否启用超采样与扫描质感融合")

    # PDF 分流与导出配置
    ENABLE_NATIVE_PDF_ROUTING: bool = Field(default=True, description="是否启用数字原生 PDF 与扫描件自动分流")
    PDF_SEARCHABLE_LAYER: bool = Field(default=True, description="是否在扫描件输出 PDF 中嵌入透明可搜索译文层")

    # 翻译语言默认值
    DEFAULT_TARGET_LANG: str = Field(default="zh", description="默认目标语言代码: zh, en, etc.")


# 单例全局配置
settings = AppSettings()

