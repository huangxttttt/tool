# app/pipeline.py
import os
from typing import Any, Dict

import requests

from app.tool.kb_creation.cleanup import cleanup_paths
from app.tool.kb_creation.doc_converter import convert_doc_to_docx
from app.tool.kb_creation.dify_client import DifyClient
from app.tool.kb_creation.file_path import upload_dir
from app.tool.kb_creation.ocr import OCRClient
from app.tool.kb_creation.translate import DocxTranslator, TxtTranslator


async def process_single_file(
    filename: str,
    file_bytes: bytes,
    ocr_client: OCRClient,
    txt_translator: TxtTranslator,
    docx_translator: DocxTranslator,
    dify_client: DifyClient,
    dataset_id: str,
    translate_enabled: bool = True,
) -> Dict[str, Any]:
    ext = os.path.splitext(filename)[1].lower()
    image_exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
    upload_path = os.path.join(upload_dir, filename)
    original_upload_path = upload_path
    with open(upload_path, "wb") as f:
        f.write(file_bytes)

    txt_path = None
    translated_path = None
    converted_docx_path = None

    try:
        if ext == ".doc":
            print("[ROUTE] DOC detected -> Convert to DOCX")
            converted_docx_path = convert_doc_to_docx(upload_path)
            upload_path = converted_docx_path
            filename = os.path.basename(upload_path)
            ext = ".docx"

        if ext == ".pdf":
            print("[ROUTE] PDF detected -> OCR -> TXT -> Translate")
            txt_path = ocr_client.run_ocr(filename, file_bytes)
            if translate_enabled:
                translated_path = await txt_translator.translate_txt(txt_path)
        elif ext in image_exts:
            print("[ROUTE] Image detected -> OCR -> TXT -> Translate")
            txt_path = ocr_client.run_ocr(filename, file_bytes)
            if translate_enabled:
                translated_path = await txt_translator.translate_txt(txt_path)
        elif ext == ".docx":
            print("[ROUTE] Word detected -> Direct Word Translate")
            if translate_enabled:
                translated_path = await docx_translator.translate_docx(upload_path)
        elif ext == ".txt":
            print("[ROUTE] TXT detected -> Direct TXT Translate")
            if translate_enabled:
                translated_path = await txt_translator.translate_txt(upload_path)
        else:
            print("[ROUTE] OTHER detected -> Direct upload")

        upload_path_final = translated_path or txt_path or upload_path

        try:
            dify_response = dify_client.upload_file(dataset_id, upload_path_final)
        except requests.exceptions.HTTPError as e:
            status_code = e.response.status_code if e.response is not None else "unknown"
            error_text = e.response.text if e.response is not None else str(e)
            print(f"[DIFY] Failed: {upload_path_final}, status={status_code}, error={error_text}")
            raise RuntimeError(f"Dify upload failed, status={status_code}, error={error_text}") from e

        return {
            "dify_response": dify_response,
        }
    finally:
        cleanup_paths(original_upload_path, upload_path, txt_path, translated_path, converted_docx_path)
