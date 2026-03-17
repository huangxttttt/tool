# app/main.py
import os
from typing import List
from fastapi import UploadFile, File, Request
from fastapi.responses import JSONResponse
from fastapi import APIRouter
import asyncio

from app.tool.kb_creation.ocr import OCRClient
from app.tool.kb_creation.translate import TxtTranslator, DocxTranslator
from app.tool.kb_creation.dify_client import DifyClient
from app.tool.kb_creation.pipeline import process_single_file
from app.tool.kb_creation.file_path import download_dir
from app.core.config import settings

router = APIRouter(prefix="/upload", tags=["知识库文件上传"])

# 全局 client 实例
ocr_client = OCRClient(base_url=settings.ocr_url, download_dir=download_dir)
txt_translator = TxtTranslator(
    base_url=settings.translate_url,
    api_key=settings.translate_api_key,
    model_id=settings.translate_model_id,
    to_lang=settings.language,
)
docx_translator = DocxTranslator(
    base_url=settings.translate_url,
    api_key=settings.translate_api_key,
    model_id=settings.translate_model_id,
    to_lang=settings.language,
)
dify_client = DifyClient()
dataset_id = dify_client.ensure_dataset(settings.dataset_id)
os.environ["dataset_id"] = dataset_id

MAX_CONCURRENCY = 10
semaphore = asyncio.Semaphore(MAX_CONCURRENCY)

@router.post("/process_file")
async def process_file(file: UploadFile = File(...)):
    """
    单文件流水线：
    上传文件 → OCR → 翻译 → 推送 Dify → 返回信息
    """
    file_bytes = await file.read()
    try:
        result = await process_single_file(
            filename=file.filename,
            file_bytes=file_bytes,
            ocr_client=ocr_client,
            txt_translator=txt_translator,
            docx_translator=docx_translator,
            dify_client=dify_client,
            dataset_id=dataset_id,
            translate_enabled=settings.translate_enabled
        )
        return JSONResponse(
            {
                "filename": file.filename,
                "dify_response": result["dify_response"],
            }
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

@router.post("/process_file_batch")
async def process_file(files: List[UploadFile] = File(...)):
    """
    并发处理多个文件：
    所有文件同时执行 OCR → 翻译 → 推送 Dify
    """
    async def handle_one(file: UploadFile):
        """内部封装：处理单个文件"""
        async with semaphore:
            filename = file.filename
            try:
                file_bytes = await file.read()

                result = await process_single_file(
                    filename=filename,
                    file_bytes=file_bytes,
                    ocr_client=ocr_client,
                    txt_translator=txt_translator,
                    docx_translator=docx_translator,
                    dify_client=dify_client,
                    dataset_id=dataset_id,
                    translate_enabled=settings.translate_enabled
                )

                return {
                    "filename": filename,
                    "status": "success",
                    "dify_response": result["dify_response"]
                }

            except Exception as e:
                return {
                    "filename": filename,
                    "status": "failed",
                    "error": str(e)
                }
    tasks = [handle_one(file) for file in files]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    return JSONResponse({"results": results})
