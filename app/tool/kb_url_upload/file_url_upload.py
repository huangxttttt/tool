import os
import re
from urllib.parse import unquote, urlparse

import aiohttp
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.core.config import settings
from app.tool.kb_creation.dify_client import DifyClient
from app.tool.kb_creation.file_path import download_dir
from app.tool.kb_creation.ocr import OCRClient
from app.tool.kb_creation.pipeline import process_single_file
from app.tool.kb_creation.translate import DocxTranslator, TxtTranslator

router = APIRouter(prefix="/url-upload", tags=["url-kb-upload"])
_dataset_id_cache: str | None = None


class FileUrlUploadRequest(BaseModel):
    url: str


CONTENT_TYPE_EXTENSION_MAP = {
    "application/msword": ".doc",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "text/plain": ".txt",
}


def _pick_dataset_name() -> str:
    return (settings.url_dataset_name or settings.dataset_name).strip()


def _pick_dataset_description() -> str:
    return (settings.url_dataset_description or settings.dataset_description).strip()


def _pick_dataset_id() -> str:
    return (settings.url_dataset_id or "").strip()


def _extract_filename(url: str, content_disposition: str | None) -> str:
    if content_disposition:
        filename_star = re.search(r"filename\\*=UTF-8''([^;]+)", content_disposition, flags=re.IGNORECASE)
        if filename_star:
            return unquote(filename_star.group(1))

        filename = re.search(r'filename="?([^";]+)"?', content_disposition, flags=re.IGNORECASE)
        if filename:
            return filename.group(1)

    path = urlparse(url).path
    name = os.path.basename(path)
    if name:
        return unquote(name)
    return "downloaded_file"


def _normalize_filename(filename: str, content_type: str | None) -> str:
    filename = (filename or "").strip() or "downloaded_file"
    ext = os.path.splitext(filename)[1].lower()
    if ext:
        return filename

    normalized_content_type = (content_type or "").split(";", 1)[0].strip().lower()
    inferred_ext = CONTENT_TYPE_EXTENSION_MAP.get(normalized_content_type, "")
    return f"{filename}{inferred_ext}"


async def _download_file_from_url(url: str) -> tuple[str, bytes]:
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=400, detail=f"download failed, status={resp.status}")
                filename = _normalize_filename(
                    _extract_filename(url, resp.headers.get("Content-Disposition")),
                    resp.headers.get("Content-Type"),
                )
                file_bytes = await resp.read()
        except aiohttp.ClientError as exc:
            raise HTTPException(status_code=400, detail=f"download failed: {exc}") from exc

    if not file_bytes:
        raise HTTPException(status_code=400, detail="downloaded file is empty")

    return filename, file_bytes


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
dify_client = DifyClient(
    dataset_name=_pick_dataset_name(),
    dataset_description=_pick_dataset_description(),
)


def _get_dataset_id() -> str:
    global _dataset_id_cache

    if _dataset_id_cache:
        return _dataset_id_cache

    dataset_id = dify_client.ensure_dataset(_pick_dataset_id())
    _dataset_id_cache = dataset_id
    return dataset_id


@router.post("/process_file")
async def process_file_from_url(req: FileUrlUploadRequest):
    filename, file_bytes = await _download_file_from_url(req.url)
    dataset_id = _get_dataset_id()

    try:
        result = await process_single_file(
            filename=filename,
            file_bytes=file_bytes,
            ocr_client=ocr_client,
            txt_translator=txt_translator,
            docx_translator=docx_translator,
            dify_client=dify_client,
            dataset_id=dataset_id,
            translate_enabled=False,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "url": req.url,
        "filename": filename,
        "dataset_id": dataset_id,
        "dify_response": result["dify_response"],
    }
