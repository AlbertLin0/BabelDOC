"""FastAPI 微服务接口。"""
from __future__ import annotations
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from src.config.settings import settings
from src.pipeline.orchestrator import TranslationReconstructPipeline
from src.utils.logger import logger
from fastapi.middleware.cors import CORSMiddleware
app = FastAPI(
    title="文档扫描件原位翻译与版面重建服务",
    version="1.0.0",
    description="支持合同、发票、小票等扫描图像与 PDF 的版面保持式原位翻译重建服务。"
)
if settings.DEBUG:
    logger.info(f"Debug Mode")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
_pipeline: Optional[TranslationReconstructPipeline] = None


def get_pipeline() -> TranslationReconstructPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = TranslationReconstructPipeline()
    return _pipeline


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "mock_mode": settings.MOCK_MODE,
        "mineru_url": settings.MINERU_BASE_URL,
        "llm_url": settings.LLM_BASE_URL,
        "llm_model": settings.LLM_MODEL
    }


@app.post("/api/v1/translate")
async def translate_document(
    file: UploadFile = File(..., description="上传待翻译的文档（PDF/图片）"),
    target_lang: str = Form("zh", description="目标语言代码，默认 zh"),
    source_lang: str = Form("auto", description="源语言代码"),
    doc_type: str = Form("auto", description="可选文档领域提示，默认 auto（自动适配）"),
    mode: Optional[str] = Form(None, description="重建路线: direct / mineru_original / legacy"),
    return_file: bool = Form(True, description="是否直接以文件二进制流返回")
):
    """上传文件并执行原位翻译与版面重建。"""
    temp_dir = Path(tempfile.mkdtemp(prefix="trans_api_"))
    in_path = temp_dir / file.filename
    out_path = temp_dir / f"translated_{file.filename}"

    try:
        with open(in_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        pipeline = get_pipeline()
        res = pipeline.process(
            input_file=in_path,
            output_path=out_path,
            target_lang=target_lang,
            source_lang=source_lang,
            doc_type=doc_type,
            debug=settings.DEBUG,
            mode=mode,
        )

        if res.debug_dir:
            logger.info("中间调试产物归档目录: %s", res.debug_dir)
        if hasattr(pipeline.translator, "last_stats"):
            logger.info("翻译统计: %s", pipeline.translator.last_stats)

        if return_file:
            media_type = "application/pdf" if out_path.suffix.lower() == ".pdf" else "image/jpeg"
            return FileResponse(
                path=str(out_path),
                filename=out_path.name,
                media_type=media_type
            )
        else:
            return JSONResponse({
                "code": 200,
                "message": "success",
                "page_count": res.page_count,
                "line_count": res.line_count,
                "elapsed_time_sec": round(res.elapsed_time_sec, 2),
                "output_path": str(out_path)
            })

    except Exception as e:
        logger.exception("API 处理失败: %s", e)
        raise HTTPException(status_code=500, detail=str(e))