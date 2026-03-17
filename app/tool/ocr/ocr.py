from fastapi import APIRouter, File, UploadFile, HTTPException, Form, Body
from fastapi.responses import JSONResponse
import asyncio
import os
import io
from pathlib import Path
import time
import threading
from datetime import datetime
from typing import Optional, Literal, Any, Callable
import shutil
import uuid
from PIL import Image
from pdf2image import convert_from_path
from app.core.config import settings
from app.core.logger import logger
from app.tool.ocr.match_fields_logic import (
    _build_match_table_fields_prompt,
    _collect_match_field_candidates,
    _format_match_field_result,
    _match_extract_candidate_fields,
    _merge_match_field_candidates,
    _select_match_field_candidates_global,
    _split_source_tables_into_batches,
    _estimate_match_prompt_tokens,
)
import json
import re
import html
import httpx
from json import JSONDecodeError
try:
    import redis.asyncio as redis_asyncio
except Exception:
    redis_asyncio = None
router = APIRouter(prefix='/ocr', tags=['ocr'])
EXTRACT_ALL_TABLES_JOB_TTL_SECONDS = 24 * 60 * 60
EXTRACT_ALL_TABLES_MAX_JOBS = 200
EXTRACT_ALL_TABLES_JOBS: dict[str, dict[str, Any]] = {}
EXTRACT_ALL_TABLES_BATCH_JOB_TTL_SECONDS = 24 * 60 * 60
EXTRACT_ALL_TABLES_BATCH_MAX_JOBS = 100
EXTRACT_ALL_TABLES_BATCH_JOBS: dict[str, dict[str, Any]] = {}
MATCH_TABLE_FIELDS_JOB_TTL_SECONDS = 24 * 60 * 60
MATCH_TABLE_FIELDS_MAX_JOBS = 200
MATCH_TABLE_FIELDS_JOBS: dict[str, dict[str, Any]] = {}
EXTRACT_ALL_TABLES_REDIS_COMPLETED_TOPIC_DEFAULT = 'aiExtractTopic'
_REDIS_CLIENT: Optional[Any] = None
_GLOBAL_SCAN_SEMAPHORE: Optional[asyncio.Semaphore] = None
_GLOBAL_SCAN_SEMAPHORE_LIMIT: Optional[int] = None
_PADDLE_OCR_INSTANCE: Optional[Any] = None
_PADDLE_TABLE_ENGINE: Optional[Any] = None
_PADDLE_INIT_LOCK = threading.Lock()
_PADDLE_RUN_LOCK = threading.Lock()

@router.on_event('startup')
async def startup_event():
    """Initialize OCR API directories."""
    logger.info(f'Iniciando OCR API (backend={_ocr_backend()})...')
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    os.makedirs(settings.OUTPUT_DIR, exist_ok=True)
    _configure_paddlex_environment()
    logger.info(f'API lista. OCR backend={_ocr_backend()}')

@router.on_event('shutdown')
async def shutdown_event():
    global _REDIS_CLIENT
    client = _REDIS_CLIENT
    _REDIS_CLIENT = None
    if client is None:
        return
    try:
        close_fn = getattr(client, 'aclose', None)
        if callable(close_fn):
            await close_fn()
        else:
            close_sync = getattr(client, 'close', None)
            if callable(close_sync):
                close_sync()
    except Exception as e:
        logger.warning(f'Redis client close failed: {type(e).__name__}: {str(e)}')

@router.get('/')
async def root():
    """Root endpoint."""
    return {'message': 'OCR API', 'version': '1.0.0', 'mode': _ocr_backend(), 'endpoints': {'health': '/health', 'ocr': '/api/ocr', 'extract': '/api/extract', 'extract_all_tables_submit': '/api/extract-all-tables', 'extract_all_tables_job': '/api/extract-all-tables/jobs/{job_id}', 'extract_all_tables_batch_submit': '/api/extract-all-tables/batch', 'extract_all_tables_batch_job': '/api/extract-all-tables/batch/{batch_job_id}', 'match_table_fields_submit': '/api/match-table-fields', 'match_table_fields_job': '/api/match-table-fields/jobs/{job_id}', 'match_table_fields_sync': '/api/match-table-fields/sync', 'docs': '/docs'}}

@router.get('/health')
async def health_check():
    """Health check endpoint"""
    backend = _ocr_backend()
    backend_status = _backend_dependency_status()
    payload = {
        'status': 'healthy' if backend_status.get('ready') else 'degraded',
        'mode': backend,
        'backend_status': backend_status,
        'llm_enabled': settings.llm_enabled,
        'llm_configured': len(_llm_config_missing_fields()) == 0,
        'timestamp': datetime.now().isoformat(),
    }
    if backend == 'remote_api' and 'scan_api_url' not in payload:
        payload['scan_api_url'] = _scan_api_url()
    return payload
SCAN_API_PATH = '/api/v1/ocr/scan'

def _ocr_backend() -> str:
    raw = str(getattr(settings, 'ocr_backend', 'remote_api') or '').strip().lower()
    if raw in {'paddle', 'paddleocr'}:
        return 'paddleocr'
    return 'remote_api'

def _scan_api_url() -> str:
    raw = (settings.ocr_url or '').strip()
    if not raw:
        raise RuntimeError('ocr_url is not configured')
    normalized = raw.rstrip('/')
    lowered = normalized.lower()
    if lowered.endswith('/api/v1/ocr/scan') or lowered.endswith('/testapi/ocrscan/scan') or lowered.endswith('/ocrscan'):
        return f'{normalized}'
    return f'{normalized}{SCAN_API_PATH}'

def _paddleocr_lang() -> str:
    return str(getattr(settings, 'paddleocr_lang', 'ch') or 'ch').strip() or 'ch'

def _paddleocr_use_angle_cls() -> bool:
    return bool(getattr(settings, 'paddleocr_use_angle_cls', True))

def _paddleocr_use_gpu() -> bool:
    return bool(getattr(settings, 'paddleocr_use_gpu', False))

def _paddleocr_device() -> str:
    configured = str(getattr(settings, 'paddleocr_device', '') or '').strip()
    if configured:
        return configured
    return 'gpu:0' if _paddleocr_use_gpu() else 'cpu'

def _paddleocr_show_log() -> bool:
    return bool(getattr(settings, 'paddleocr_show_log', False))

def _paddleocr_table_only() -> bool:
    return bool(getattr(settings, 'paddleocr_table_only', False))

def _ocr_debug_dump_enabled() -> bool:
    return bool(getattr(settings, 'ocr_debug_dump_enabled', False))

def _ocr_scan_result_dump_enabled() -> bool:
    return bool(getattr(settings, 'ocr_scan_result_dump_enabled', False))

def _configure_paddlex_environment() -> None:
    cache_home = str(getattr(settings, 'paddlex_cache_home', '') or '').strip()
    if cache_home:
        os.environ['PADDLE_PDX_CACHE_HOME'] = cache_home
    os.environ['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True' if bool(getattr(settings, 'paddlex_disable_model_source_check', True)) else 'False'
    os.environ['PADDLE_PDX_ENABLE_MKLDNN_BYDEFAULT'] = 'True' if bool(getattr(settings, 'paddlex_enable_mkldnn_bydefault', False)) else 'False'

def _backend_dependency_status() -> dict[str, Any]:
    backend = _ocr_backend()
    status: dict[str, Any] = {'backend': backend, 'ready': True}
    if backend == 'remote_api':
        try:
            status['scan_api_url'] = _scan_api_url()
        except Exception as e:
            status['ready'] = False
            status['error'] = str(e)
        return status
    try:
        import importlib.util

        paddleocr_ok = importlib.util.find_spec('paddleocr') is not None
        numpy_ok = importlib.util.find_spec('numpy') is not None
        paddle_ok = importlib.util.find_spec('paddle') is not None
        status['packages'] = {'paddleocr': paddleocr_ok, 'numpy': numpy_ok, 'paddle': paddle_ok}
        status['runtime_flags'] = {
            'paddlex_cache_home': str(getattr(settings, 'paddlex_cache_home', '') or '').strip(),
            'paddlex_disable_model_source_check': bool(getattr(settings, 'paddlex_disable_model_source_check', True)),
            'paddlex_enable_mkldnn_bydefault': bool(getattr(settings, 'paddlex_enable_mkldnn_bydefault', False)),
            'paddleocr_device': _paddleocr_device(),
            'paddleocr_table_only': bool(getattr(settings, 'paddleocr_table_only', False)),
            'ocr_scan_result_dump_enabled': bool(getattr(settings, 'ocr_scan_result_dump_enabled', False)),
        }
        status['ready'] = paddleocr_ok and numpy_ok and paddle_ok
        if not status['ready']:
            status['error'] = 'Missing PaddleOCR runtime dependencies'
    except Exception as e:
        status['ready'] = False
        status['error'] = str(e)
    return status

def _ocr_debug_dump_dir() -> Path:
    dump_dir = Path(settings.OUTPUT_DIR) / 'ocr_debug'
    dump_dir.mkdir(parents=True, exist_ok=True)
    return dump_dir

def _ocr_scan_result_dump_dir() -> Path:
    raw = str(getattr(settings, 'ocr_scan_result_dump_dir', '') or '').strip()
    dump_dir = Path(raw) if raw else Path(settings.OUTPUT_DIR) / 'ocr_scan_results'
    dump_dir.mkdir(parents=True, exist_ok=True)
    return dump_dir

def _write_ocr_debug_dump(filename: str, *, file_bytes: bytes, text: str) -> None:
    if not _ocr_debug_dump_enabled():
        return
    safe_stem = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(filename or 'ocr_debug').stem).strip('._') or 'ocr_debug'
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    base = _ocr_debug_dump_dir() / f'{timestamp}_{safe_stem}'
    image_path = base.with_suffix('.png')
    text_path = base.with_suffix('.txt')
    try:
        image_path.write_bytes(file_bytes)
        text_path.write_text(text or '', encoding='utf-8')
    except Exception as e:
        logger.warning(f'OCR debug dump failed for {filename}: {type(e).__name__}: {str(e)}')

def _write_scan_result_dump(filename: str, text: str) -> None:
    if not _ocr_scan_result_dump_enabled():
        return
    safe_stem = re.sub(r'[^A-Za-z0-9._-]+', '_', Path(filename or 'ocr_scan').stem).strip('._') or 'ocr_scan'
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    text_path = _ocr_scan_result_dump_dir() / f'{timestamp}_{safe_stem}.txt'
    try:
        text_path.write_text(text or '', encoding='utf-8')
    except Exception as e:
        logger.warning(f'OCR scan result dump failed for {filename}: {type(e).__name__}: {str(e)}')

def _get_paddle_components() -> tuple[Any, Any]:
    global _PADDLE_OCR_INSTANCE, _PADDLE_TABLE_ENGINE
    with _PADDLE_INIT_LOCK:
        if _PADDLE_OCR_INSTANCE is None or _PADDLE_TABLE_ENGINE is None:
            _configure_paddlex_environment()
            try:
                import paddle  # noqa: F401
            except Exception as e:
                raise RuntimeError(
                    'PaddleOCR backend requires paddlepaddle runtime, but `import paddle` failed.'
                ) from e
            try:
                from paddleocr import PaddleOCR
            except Exception as e:
                raise RuntimeError(
                    'PaddleOCR backend is enabled but `import paddleocr` failed.'
                ) from e
            try:
                from paddleocr import PPStructure  # type: ignore[attr-defined]
                ppstructure_cls = PPStructure
            except Exception:
                try:
                    from paddleocr import PPStructureV3  # type: ignore[attr-defined]
                    ppstructure_cls = PPStructureV3
                except Exception as e:
                    raise RuntimeError(
                        'Installed paddleocr package does not expose PPStructure or PPStructureV3.'
                    ) from e
            common_kwargs = {'lang': _paddleocr_lang(), 'device': _paddleocr_device()}
            try:
                _PADDLE_OCR_INSTANCE = PaddleOCR(
                    use_textline_orientation=_paddleocr_use_angle_cls(),
                    **common_kwargs,
                )
            except TypeError:
                # Compatibility fallback for older paddleocr versions.
                fallback_kwargs = {'lang': _paddleocr_lang()}
                _PADDLE_OCR_INSTANCE = PaddleOCR(
                    use_textline_orientation=_paddleocr_use_angle_cls(),
                    **fallback_kwargs,
                )
            try:
                _PADDLE_TABLE_ENGINE = ppstructure_cls(
                    lang=_paddleocr_lang(),
                    device=_paddleocr_device(),
                )
            except TypeError:
                _PADDLE_TABLE_ENGINE = ppstructure_cls(
                    lang=_paddleocr_lang(),
                )
    return _PADDLE_OCR_INSTANCE, _PADDLE_TABLE_ENGINE

def _redis_extract_completed_channel() -> str:
    try:
        redis_db = int(getattr(settings, 'redis_db', 0))
    except Exception:
        redis_db = 0
    if redis_db < 0:
        redis_db = 0
    topic = str(getattr(settings, 'redis_extract_completed_topic', EXTRACT_ALL_TABLES_REDIS_COMPLETED_TOPIC_DEFAULT) or '').strip()
    if not topic:
        topic = EXTRACT_ALL_TABLES_REDIS_COMPLETED_TOPIC_DEFAULT
    return f'db_{redis_db}_channel_{topic}'

async def _get_redis_client() -> Optional[Any]:
    global _REDIS_CLIENT
    if _REDIS_CLIENT is not None:
        return _REDIS_CLIENT
    if redis_asyncio is None:
        logger.warning('redis package is unavailable; skip OCR job event publish')
        return None
    redis_host = str(getattr(settings, 'redis_host', '') or '').strip()
    if not redis_host:
        logger.warning('redis_host is empty; skip OCR job event publish')
        return None
    redis_port = int(getattr(settings, 'redis_port', 6379))
    redis_db = int(getattr(settings, 'redis_db', 0))
    redis_username = str(getattr(settings, 'redis_username', '') or '').strip() or None
    redis_password = str(getattr(settings, 'redis_password', '') or '').strip() or None
    redis_ssl = bool(getattr(settings, 'redis_ssl', False))
    redis_connect_timeout = float(getattr(settings, 'redis_connect_timeout', 3.0))
    redis_socket_timeout = float(getattr(settings, 'redis_socket_timeout', 3.0))
    _REDIS_CLIENT = redis_asyncio.Redis(
        host=redis_host,
        port=redis_port,
        db=redis_db,
        username=redis_username,
        password=redis_password,
        ssl=redis_ssl,
        socket_connect_timeout=redis_connect_timeout,
        socket_timeout=redis_socket_timeout,
        decode_responses=True,
    )
    return _REDIS_CLIENT

async def _publish_ocr_job_event(job_type: str, job_id: str, status: str, *, message: Optional[str]=None, extra: Optional[dict[str, Any]]=None) -> None:
    channel = _redis_extract_completed_channel()
    client = await _get_redis_client()
    if client is None:
        return
    try:
        normalized_job_type = str(job_type or '').strip().lower() or 'ocr_job'
        normalized_status = str(status or '').strip().lower() or 'unknown'
        payload = {
            'event': f'{normalized_job_type}_{normalized_status}',
            'job_type': normalized_job_type,
            'job_id': job_id,
            'status': normalized_status,
            'timestamp': datetime.now().isoformat(),
        }
        if message:
            payload['message'] = message
        if isinstance(extra, dict):
            for key, value in extra.items():
                if key in {'event', 'job_type', 'job_id', 'status', 'timestamp', 'message'}:
                    continue
                payload[key] = value
        subscribers = await client.publish(channel, json.dumps(payload, ensure_ascii=False))
        logger.info(
            f'[ocr-job-event][type={normalized_job_type}][job={job_id}] '
            f'Redis publish channel={channel} subscribers={subscribers}'
        )
    except Exception as e:
        logger.warning(
            f'[ocr-job-event][type={job_type}][job={job_id}] '
            f'Redis publish failed: {type(e).__name__}: {str(e)}'
        )

async def _publish_extract_all_tables_job_event(job_id: str, status: str, *, message: Optional[str]=None) -> None:
    await _publish_ocr_job_event('ocr_scan', job_id, status, message=message)

async def _publish_extract_all_tables_batch_job_event(batch_job_id: str, status: str, *, message: Optional[str]=None) -> None:
    await _publish_ocr_job_event('ocr_scan_batch', batch_job_id, status, message=message, extra={'batch_job_id': batch_job_id})

async def _publish_extract_all_tables_batch_file_job_event(batch_job_id: str, file_job_id: str, status: str, *, filename: Optional[str]=None, message: Optional[str]=None) -> None:
    extra = {'batch_job_id': batch_job_id, 'file_job_id': file_job_id}
    if filename:
        extra['filename'] = filename
    await _publish_ocr_job_event('ocr_scan', file_job_id, status, message=message, extra=extra)

async def _publish_match_table_fields_job_event(job_id: str, status: str, *, message: Optional[str]=None) -> None:
    await _publish_ocr_job_event('field_match', job_id, status, message=message)

def _llm_api_url() -> str:
    raw = (settings.llm_base_url or '').strip()
    if not raw:
        raise RuntimeError('llm_base_url is not configured')
    normalized = raw.rstrip('/')
    if normalized.lower().endswith('/chat/completions'):
        return normalized
    return f'{normalized}/'

def _convert_pdf_to_images_via_pymupdf(pdf_path: str, dpi: int=300) -> list[Image.Image]:
    import fitz
    doc = fitz.open(pdf_path)
    images: list[Image.Image] = []
    try:
        zoom = dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        for page in doc:
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            with Image.open(io.BytesIO(pix.tobytes('png'))) as img:
                images.append(img.convert('RGB'))
    finally:
        doc.close()
    return images

def _convert_pdf_to_images(pdf_path: str, dpi: int=300) -> list[Image.Image]:
    poppler_path = (settings.poppler_path or '').strip() or None
    try:
        return convert_from_path(pdf_path, dpi=dpi, poppler_path=poppler_path)
    except Exception as pdf2image_error:
        try:
            return _convert_pdf_to_images_via_pymupdf(pdf_path, dpi=dpi)
        except Exception as pymupdf_error:
            pdfinfo_path = shutil.which('pdfinfo')
            hint = 'Install Poppler (pdfinfo/pdftoppm) and ensure it is in PATH'
            if poppler_path:
                hint += f" or verify poppler_path='{poppler_path}'"
            hint += ', or install PyMuPDF.'
            raise RuntimeError(f'Unable to get page count. {hint} (pdf2image_error={pdf2image_error}; pymupdf_error={pymupdf_error}; pdfinfo_in_path={bool(pdfinfo_path)})') from pdf2image_error

def _ocr_pdf_dpi() -> int:
    try:
        dpi = int(getattr(settings, 'ocr_pdf_dpi', 200))
    except Exception:
        dpi = 200
    return max(72, min(600, dpi))

def _ocr_page_concurrency() -> int:
    try:
        concurrency = int(getattr(settings, 'ocr_page_concurrency', 4))
    except Exception:
        concurrency = 4
    return max(1, min(16, concurrency))

def _ocr_global_scan_concurrency() -> int:
    try:
        concurrency = int(getattr(settings, 'ocr_global_scan_concurrency', 8))
    except Exception:
        concurrency = 8
    return max(1, min(128, concurrency))

def _ocr_scan_timeout_seconds() -> float:
    try:
        timeout_s = float(getattr(settings, 'ocr_scan_timeout', 120))
    except Exception:
        timeout_s = 120.0
    return max(5.0, min(600.0, timeout_s))

def _ocr_scan_retries() -> int:
    try:
        retries = int(getattr(settings, 'ocr_scan_retries', 1))
    except Exception:
        retries = 1
    return max(0, min(5, retries))

def _ocr_scan_retry_backoff_seconds() -> float:
    try:
        backoff_s = float(getattr(settings, 'ocr_scan_retry_backoff_seconds', 1.0))
    except Exception:
        backoff_s = 1.0
    return max(0.1, min(10.0, backoff_s))

def _llm_timeout_seconds() -> float:
    try:
        timeout_s = float(getattr(settings, 'llm_timeout', 60))
    except Exception:
        timeout_s = 60.0
    return max(5.0, min(600.0, timeout_s))

def _llm_retries() -> int:
    try:
        retries = int(getattr(settings, 'llm_retries', 1))
    except Exception:
        retries = 1
    return max(0, min(5, retries))

def _llm_retry_backoff_seconds() -> float:
    try:
        backoff_s = float(getattr(settings, 'llm_retry_backoff_seconds', 1.0))
    except Exception:
        backoff_s = 1.0
    return max(0.1, min(10.0, backoff_s))

def _match_source_batch_size() -> int:
    try:
        batch_size = int(getattr(settings, 'match_source_batch_size', 5))
    except Exception:
        batch_size = 5
    return max(1, min(200, batch_size))

def _match_source_batch_max_prompt_tokens() -> int:
    try:
        max_tokens = int(getattr(settings, 'match_source_batch_max_prompt_tokens', 12000))
    except Exception:
        max_tokens = 12000
    return max(1000, min(100000, max_tokens))

def _page_image_to_png_bytes(page_img: Image.Image) -> bytes:
    with io.BytesIO() as buffer:
        page_img.save(buffer, format='PNG')
        return buffer.getvalue()

def _is_retryable_scan_error(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status_code = error.response.status_code if error.response is not None else None
        return status_code in {408, 429, 500, 502, 503, 504}
    return isinstance(error, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.PoolTimeout, httpx.NetworkError, httpx.RemoteProtocolError))

def _is_retryable_llm_error(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status_code = error.response.status_code if error.response is not None else None
        return status_code in {408, 429, 500, 502, 503, 504}
    return isinstance(error, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.PoolTimeout, httpx.NetworkError, httpx.RemoteProtocolError))

def _llm_config_missing_fields() -> list[str]:
    missing = []
    if not settings.llm_base_url:
        missing.append('llm_base_url')
    if not settings.llm_api_key:
        missing.append('llm_api_key')
    if not settings.llm_model:
        missing.append('llm_model')
    return missing

def _ensure_llm_enabled_for_extract() -> None:
    if not settings.llm_enabled:
        raise HTTPException(status_code=503, detail='LLM extraction is disabled. Set llm_enabled=true to enable this endpoint.')
    missing = _llm_config_missing_fields()
    if missing:
        raise HTTPException(status_code=500, detail=f"LLM is enabled but missing config: {', '.join(missing)}")

def _normalize_scan_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise RuntimeError(f'Scan API response should be JSON object, got: {type(payload).__name__}')
    if 'text' not in payload:
        raise RuntimeError(f"Scan API response missing 'text': {payload}")
    text = payload.get('text')
    if isinstance(text, list):
        return '\n'.join(('' if x is None else str(x) for x in text))
    return '' if text is None else str(text)

def _scan_result_preview(text: Any, limit: int=120) -> tuple[int, str]:
    value = '' if text is None else str(text)
    compact = re.sub(r'\s+', ' ', value).strip()
    if len(compact) <= limit:
        return len(value), compact
    return len(value), f'{compact[:limit]}...'

def _paddle_extract_line_texts(ocr_result: Any) -> list[str]:
    lines: list[str] = []
    seen: set[str] = set()

    def _append_text(value: Any) -> None:
        if value is None:
            return
        text = str(value).strip()
        if not text or text in seen:
            return
        seen.add(text)
        lines.append(text)

    def _walk(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, str):
            _append_text(node)
            return
        if isinstance(node, dict):
            # PaddleOCR v3-style keys and common text fields.
            for key in ('rec_text', 'rec_texts', 'text', 'texts', 'transcription', 'label'):
                if key in node:
                    value = node.get(key)
                    if isinstance(value, (list, tuple)):
                        for item in value:
                            _append_text(item)
                    else:
                        _append_text(value)
            for value in node.values():
                _walk(value)
            return
        if isinstance(node, (list, tuple)):
            # Legacy PaddleOCR format: [box, [text, score]]
            if len(node) >= 2 and isinstance(node[1], (list, tuple)) and node[1]:
                _append_text(node[1][0])
            for item in node:
                _walk(item)

    _walk(ocr_result)
    return lines

def _paddle_extract_table_htmls(structure_result: Any) -> list[str]:
    tables: list[str] = []
    seen: set[str] = set()

    def _add_table_html(value: Any) -> None:
        if not isinstance(value, str):
            return
        html_text = value.strip()
        if not html_text or '<table' not in html_text.lower():
            return
        if html_text in seen:
            return
        seen.add(html_text)
        tables.append(html_text)

    def _visit(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, dict):
            # Legacy PPStructure block format: {"type":"table","res":{"html":"..."}}
            if str(node.get('type') or '').strip().lower() == 'table':
                block_res = node.get('res')
                if isinstance(block_res, dict):
                    _add_table_html(block_res.get('html'))
            # PaddleX table recognition json format: {"pred_html":"..."}
            _add_table_html(node.get('pred_html'))
            html_obj = node.get('html')
            if isinstance(html_obj, dict):
                _add_table_html(html_obj.get('pred'))
            # PPStructure/TableRecognition list container
            table_res_list = node.get('table_res_list')
            if isinstance(table_res_list, list):
                for table_res in table_res_list:
                    _visit(table_res)
            # Markdown fallback (some structure pipelines expose markdown text)
            markdown_obj = node.get('markdown')
            if isinstance(markdown_obj, dict):
                markdown_text = markdown_obj.get('markdown_texts')
                if isinstance(markdown_text, str):
                    for block in _extract_markdown_table_blocks(markdown_text):
                        _add_table_html(_markdown_table_to_html(block))
            for value in node.values():
                _visit(value)
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _visit(item)
            return
        # PaddleX/PaddleOCR result objects expose json/str/html helpers.
        for attr in ('json', 'str'):
            maybe = getattr(node, attr, None)
            if isinstance(maybe, dict):
                payload = maybe.get('res')
                if payload is not None:
                    _visit(payload)
        html_obj = getattr(node, 'html', None)
        if isinstance(html_obj, dict):
            for value in html_obj.values():
                _add_table_html(value)

    _visit(structure_result)
    return tables

def _scan_file_via_paddleocr_sync(filename: str, file_bytes: bytes) -> str:
    try:
        import numpy as np
    except Exception as e:
        raise RuntimeError('PaddleOCR backend requires numpy to be installed') from e
    ocr_engine, table_engine = _get_paddle_components()
    try:
        with Image.open(io.BytesIO(file_bytes)) as image:
            image_array = np.array(image.convert('RGB'))
    except Exception as e:
        raise RuntimeError(f'Unable to decode image for PaddleOCR: {filename}') from e
    with _PADDLE_RUN_LOCK:
        try:
            if hasattr(table_engine, 'predict'):
                try:
                    structure_result = list(table_engine.predict(
                        image_array,
                        use_table_recognition=True,
                        use_wired_table_cells_trans_to_html=True,
                        use_wireless_table_cells_trans_to_html=True,
                    ))
                except TypeError:
                    structure_result = list(table_engine.predict(image_array, use_table_recognition=True))
            else:
                structure_result = table_engine(image_array)
        except Exception as e:
            raise RuntimeError(f'PaddleOCR table extraction failed for {filename}: {str(e)}') from e
        try:
            # PaddleOCR 3.x no longer accepts legacy `cls` kwargs in this path.
            ocr_result = ocr_engine.ocr(image_array)
        except Exception as e:
            raise RuntimeError(f'PaddleOCR text OCR failed for {filename}: {str(e)}') from e
    parts: list[str] = []
    table_htmls = _paddle_extract_table_htmls(structure_result)
    parts.extend(table_htmls)
    text_lines = _paddle_extract_line_texts(ocr_result)
    if text_lines and not _paddleocr_table_only():
        parts.append('\n'.join(text_lines))
    logger.info(
        f'Paddle page parse summary file={filename} '
        f'table_htmls={len(table_htmls)} text_lines={len(text_lines)}'
    )
    text = '\n\n'.join((part for part in parts if isinstance(part, str) and part.strip()))
    _write_ocr_debug_dump(filename, file_bytes=file_bytes, text=text)
    _write_scan_result_dump(filename, text)
    return text

def _get_global_scan_semaphore() -> asyncio.Semaphore:
    global _GLOBAL_SCAN_SEMAPHORE, _GLOBAL_SCAN_SEMAPHORE_LIMIT
    limit = _ocr_global_scan_concurrency()
    if _GLOBAL_SCAN_SEMAPHORE is None or _GLOBAL_SCAN_SEMAPHORE_LIMIT != limit:
        _GLOBAL_SCAN_SEMAPHORE = asyncio.Semaphore(limit)
        _GLOBAL_SCAN_SEMAPHORE_LIMIT = limit
    return _GLOBAL_SCAN_SEMAPHORE

async def _scan_file(
    filename: str,
    file_bytes: bytes,
    timeout_s: Optional[float]=None,
    client: Optional[httpx.AsyncClient]=None,
    scan_api_url: Optional[str]=None,
    headers: Optional[dict[str, str]]=None,
    retries: Optional[int]=None,
) -> str:
    backend = _ocr_backend()
    if backend == 'remote_api':
        return await _scan_file_via_api(
            filename=filename,
            file_bytes=file_bytes,
            timeout_s=timeout_s,
            client=client,
            scan_api_url=scan_api_url,
            headers=headers,
            retries=retries,
        )
    global_semaphore = _get_global_scan_semaphore()
    async with global_semaphore:
        return await asyncio.to_thread(_scan_file_via_paddleocr_sync, filename, file_bytes)

async def _scan_file_via_api(
    filename: str,
    file_bytes: bytes,
    timeout_s: Optional[float]=None,
    client: Optional[httpx.AsyncClient]=None,
    scan_api_url: Optional[str]=None,
    headers: Optional[dict[str, str]]=None,
    retries: Optional[int]=None,
) -> str:
    files = {'file': (filename or 'upload.bin', file_bytes, 'application/octet-stream')}
    request_headers = headers or {'Accept': 'application/json'}
    request_url = scan_api_url or _scan_api_url()
    request_timeout = _ocr_scan_timeout_seconds() if timeout_s is None else max(5.0, float(timeout_s))
    max_retries = _ocr_scan_retries() if retries is None else max(0, int(retries))
    retry_backoff_s = _ocr_scan_retry_backoff_seconds()
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=request_timeout, follow_redirects=True)
    try:
        assert client is not None
        last_error: Optional[Exception] = None
        global_semaphore = _get_global_scan_semaphore()
        async with global_semaphore:
            for attempt in range(max_retries + 1):
                try:
                    resp = await client.post(request_url, files=files, headers=request_headers)
                    resp.raise_for_status()
                    try:
                        payload = resp.json()
                    except ValueError as e:
                        preview = (resp.text or '')[:200]
                        raise RuntimeError(f'Scan API response is not valid JSON: {preview}') from e
                    return _normalize_scan_text(payload)
                except httpx.HTTPError as e:
                    last_error = e
                    detail = ''
                    status_code = None
                    if isinstance(e, httpx.HTTPStatusError) and e.response is not None:
                        status_code = e.response.status_code
                        detail = (e.response.text or '')[:500]
                    err_type = type(e).__name__
                    err_text = str(e).strip() or repr(e)
                    is_retryable = _is_retryable_scan_error(e)
                    can_retry = is_retryable and attempt < max_retries
                    if can_retry:
                        wait_s = retry_backoff_s * (2 ** attempt)
                        logger.warning(f'OCR scan retry {attempt + 1}/{max_retries} for {filename} after {err_type} status={status_code} wait={wait_s:.2f}s')
                        await asyncio.sleep(wait_s)
                        continue
                    status_msg = f' status={status_code}' if status_code is not None else ''
                    raise RuntimeError(f'Scan API request failed [{err_type}]{status_msg}: {err_text} {detail}'.strip()) from e
        if last_error is not None:
            raise RuntimeError(f'Scan API request failed after retries: {type(last_error).__name__}: {str(last_error).strip() or repr(last_error)}') from last_error
        raise RuntimeError('Scan API request failed: unknown error')
    finally:
        if owns_client and client is not None:
            await client.aclose()

async def _scan_pages_via_api(
    images: list[Image.Image],
    filename_stem: str,
    timeout_s: Optional[float]=None,
    concurrency: Optional[int]=None,
) -> list[str]:
    if not images:
        return []
    request_timeout = _ocr_scan_timeout_seconds() if timeout_s is None else max(5.0, float(timeout_s))
    page_results: list[str] = ['' for _ in images]
    limit = _ocr_page_concurrency() if concurrency is None else max(1, int(concurrency))
    semaphore = asyncio.Semaphore(limit)
    scan_api_url = _scan_api_url() if _ocr_backend() == 'remote_api' else None
    headers = {'Accept': 'application/json'} if _ocr_backend() == 'remote_api' else None
    async with httpx.AsyncClient(timeout=request_timeout, follow_redirects=True) as client:
        async def _scan_one_page(idx: int, page_img: Image.Image) -> None:
            page_no = idx + 1
            page_filename = f'{filename_stem}_page_{page_no}.png'
            async with semaphore:
                page_bytes = await asyncio.to_thread(_page_image_to_png_bytes, page_img)
                page_results[idx] = await _scan_file(
                    filename=page_filename,
                    file_bytes=page_bytes,
                    timeout_s=request_timeout,
                    client=client,
                    scan_api_url=scan_api_url,
                    headers=headers,
                )
                if _ocr_backend() == 'remote_api':
                    _write_scan_result_dump(page_filename, page_results[idx] or '')
        await asyncio.gather(*(_scan_one_page(idx, page_img) for idx, page_img in enumerate(images)))
    return page_results

async def _scan_pages_via_api_best_effort(
    images: list[Image.Image],
    filename_stem: str,
    timeout_s: Optional[float]=None,
    concurrency: Optional[int]=None,
    cancel_check: Optional[Callable[[], bool]]=None,
    on_page_done: Optional[Callable[[int], None]]=None,
    log_prefix: str='',
) -> tuple[list[Optional[str]], list[dict[str, Any]]]:
    if not images:
        return [], []
    request_timeout = _ocr_scan_timeout_seconds() if timeout_s is None else max(5.0, float(timeout_s))
    page_results: list[Optional[str]] = [None for _ in images]
    errors: list[dict[str, Any]] = []
    limit = _ocr_page_concurrency() if concurrency is None else max(1, int(concurrency))
    semaphore = asyncio.Semaphore(limit)
    scan_api_url = _scan_api_url() if _ocr_backend() == 'remote_api' else None
    headers = {'Accept': 'application/json'} if _ocr_backend() == 'remote_api' else None
    async with httpx.AsyncClient(timeout=request_timeout, follow_redirects=True) as client:
        async def _scan_one_page(idx: int, page_img: Image.Image) -> None:
            page_no = idx + 1
            try:
                if cancel_check is not None and cancel_check():
                    raise asyncio.CancelledError('extract-all-tables job cancelling')
                logger.info(f'{log_prefix} Scan page {page_no}/{len(images)} start')
                async with semaphore:
                    if cancel_check is not None and cancel_check():
                        raise asyncio.CancelledError('extract-all-tables job cancelling')
                    page_bytes = await asyncio.to_thread(_page_image_to_png_bytes, page_img)
                    page_filename = f'{filename_stem}_page_{page_no}.png'
                    page_results[idx] = await _scan_file(
                        filename=page_filename,
                        file_bytes=page_bytes,
                        timeout_s=request_timeout,
                        client=client,
                        scan_api_url=scan_api_url,
                        headers=headers,
                    )
                if _ocr_backend() == 'remote_api':
                    _write_scan_result_dump(page_filename, page_results[idx] or '')
                chars, preview = _scan_result_preview(page_results[idx], limit=120)
                logger.info(
                    f'{log_prefix} Scan page {page_no}/{len(images)} OCR done '
                    f'chars={chars} preview={preview!r}'
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                errors.append({'page': page_no, 'stage': 'ocr', 'error': str(e)})
                logger.warning(f'{log_prefix} Scan page {page_no}/{len(images)} OCR failed: {type(e).__name__}: {str(e).strip() or repr(e)}')
            finally:
                if on_page_done is not None:
                    on_page_done(page_no)
        await asyncio.gather(*(_scan_one_page(idx, page_img) for idx, page_img in enumerate(images)))
    errors.sort(key=lambda item: int(item.get('page') or 0))
    return page_results, errors

def _now_iso() -> str:
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def _extract_all_tables_log_prefix(job: Optional[dict[str, Any]]) -> str:
    if not isinstance(job, dict):
        return '[extract-all-tables]'
    job_id = str(job.get('job_id') or job.get('file_job_id') or '-')
    batch_job_id = str(job.get('batch_job_id') or '').strip()
    filename = str(job.get('filename') or '-')
    if batch_job_id:
        return f'[extract-all-tables][batch={batch_job_id}][job={job_id}][file={filename}]'
    return f'[extract-all-tables][job={job_id}][file={filename}]'

def _is_terminal_job_status(status: str) -> bool:
    return status in {'completed', 'failed', 'cancelled'}

def _is_batch_terminal_job_status(status: str) -> bool:
    return status in {'completed', 'completed_with_errors', 'failed', 'cancelled'}

def _touch_extract_all_tables_job(job: dict[str, Any]) -> None:
    job['updated_ts'] = time.time()
    job['updated_at'] = _now_iso()

def _serialize_extract_all_tables_job(job: dict[str, Any], *, include_result: bool=True) -> dict[str, Any]:
    payload = {
        'job_id': job.get('job_id'),
        'status': job.get('status'),
        'filename': job.get('filename'),
        'created_at': job.get('created_at'),
        'updated_at': job.get('updated_at'),
        'progress': job.get('progress', {}),
    }
    error = job.get('error')
    if error:
        payload['error'] = error
    if include_result and job.get('status') == 'completed':
        payload['result'] = job.get('result')
    return payload

def _prune_extract_all_tables_jobs() -> None:
    now_ts = time.time()
    expired_job_ids: list[str] = []
    for job_id, job in EXTRACT_ALL_TABLES_JOBS.items():
        if not _is_terminal_job_status(str(job.get('status', ''))):
            continue
        updated_ts = float(job.get('updated_ts') or 0)
        if now_ts - updated_ts > EXTRACT_ALL_TABLES_JOB_TTL_SECONDS:
            expired_job_ids.append(job_id)
    for job_id in expired_job_ids:
        EXTRACT_ALL_TABLES_JOBS.pop(job_id, None)
    if len(EXTRACT_ALL_TABLES_JOBS) <= EXTRACT_ALL_TABLES_MAX_JOBS:
        return
    terminal_jobs = sorted(
        (
            (float(job.get('updated_ts') or 0), job_id)
            for job_id, job in EXTRACT_ALL_TABLES_JOBS.items()
            if _is_terminal_job_status(str(job.get('status', '')))
        ),
        key=lambda x: x[0],
    )
    for _, job_id in terminal_jobs:
        if len(EXTRACT_ALL_TABLES_JOBS) <= EXTRACT_ALL_TABLES_MAX_JOBS:
            break
        EXTRACT_ALL_TABLES_JOBS.pop(job_id, None)

def _touch_extract_all_tables_batch_job(job: dict[str, Any]) -> None:
    job['updated_ts'] = time.time()
    job['updated_at'] = _now_iso()

def _summarize_extract_all_tables_batch_progress(job: dict[str, Any]) -> dict[str, Any]:
    files = job.get('files')
    if not isinstance(files, list):
        files = []
    total_files = len(files)
    queued_files = 0
    running_files = 0
    completed_files = 0
    failed_files = 0
    cancelled_files = 0
    pages_total = 0
    pages_total_known = False
    pages_scanned = 0
    table_segments_found = 0
    tables_merged = 0
    tables_parsed = 0
    processing_time = 0.0
    for file_job in files:
        if not isinstance(file_job, dict):
            continue
        status = str(file_job.get('status') or 'queued')
        if status == 'queued':
            queued_files += 1
        elif status in {'running', 'cancelling'}:
            running_files += 1
        elif status == 'completed':
            completed_files += 1
        elif status == 'failed':
            failed_files += 1
        elif status == 'cancelled':
            cancelled_files += 1
        progress = file_job.get('progress')
        if not isinstance(progress, dict):
            continue
        file_pages_total = progress.get('pages_total')
        if isinstance(file_pages_total, int):
            pages_total += file_pages_total
            pages_total_known = True
        pages_scanned += int(progress.get('pages_scanned') or 0)
        table_segments_found += int(progress.get('table_segments_found') or 0)
        tables_merged += int(progress.get('tables_merged') or 0)
        tables_parsed += int(progress.get('tables_parsed') or 0)
        processing_time += float(progress.get('processing_time') or 0)
    return {
        'files_total': total_files,
        'files_queued': queued_files,
        'files_running': running_files,
        'files_completed': completed_files,
        'files_failed': failed_files,
        'files_cancelled': cancelled_files,
        'pages_total': pages_total if pages_total_known else None,
        'pages_scanned': pages_scanned,
        'table_segments_found': table_segments_found,
        'tables_merged': tables_merged,
        'tables_parsed': tables_parsed,
        'processing_time': round(processing_time, 2),
    }

def _serialize_extract_all_tables_batch_file_job(file_job: dict[str, Any], *, include_result: bool=False) -> dict[str, Any]:
    payload = {
        'batch_job_id': file_job.get('batch_job_id'),
        'file_job_id': file_job.get('file_job_id'),
        'status': file_job.get('status'),
        'filename': file_job.get('filename'),
        'created_at': file_job.get('created_at'),
        'updated_at': file_job.get('updated_at'),
        'progress': file_job.get('progress', {}),
    }
    error = file_job.get('error')
    if error:
        payload['error'] = error
    if include_result and file_job.get('status') == 'completed':
        payload['result'] = file_job.get('result')
    return payload

def _serialize_extract_all_tables_batch_job(job: dict[str, Any], *, include_results: bool=False) -> dict[str, Any]:
    payload = {
        'batch_job_id': job.get('batch_job_id'),
        'status': job.get('status'),
        'created_at': job.get('created_at'),
        'updated_at': job.get('updated_at'),
        'batch_options': job.get('batch_options', {}),
        'progress': _summarize_extract_all_tables_batch_progress(job),
        'files': [
            _serialize_extract_all_tables_batch_file_job(file_job, include_result=include_results)
            for file_job in (job.get('files') or [])
            if isinstance(file_job, dict)
        ],
    }
    error = job.get('error')
    if error:
        payload['error'] = error
    return payload

def _prune_extract_all_tables_batch_jobs() -> None:
    now_ts = time.time()
    expired_job_ids: list[str] = []
    for job_id, job in EXTRACT_ALL_TABLES_BATCH_JOBS.items():
        if not _is_batch_terminal_job_status(str(job.get('status', ''))):
            continue
        updated_ts = float(job.get('updated_ts') or 0)
        if now_ts - updated_ts > EXTRACT_ALL_TABLES_BATCH_JOB_TTL_SECONDS:
            expired_job_ids.append(job_id)
    for job_id in expired_job_ids:
        EXTRACT_ALL_TABLES_BATCH_JOBS.pop(job_id, None)
    if len(EXTRACT_ALL_TABLES_BATCH_JOBS) <= EXTRACT_ALL_TABLES_BATCH_MAX_JOBS:
        return
    terminal_jobs = sorted(
        (
            (float(job.get('updated_ts') or 0), job_id)
            for job_id, job in EXTRACT_ALL_TABLES_BATCH_JOBS.items()
            if _is_batch_terminal_job_status(str(job.get('status', '')))
        ),
        key=lambda x: x[0],
    )
    for _, job_id in terminal_jobs:
        if len(EXTRACT_ALL_TABLES_BATCH_JOBS) <= EXTRACT_ALL_TABLES_BATCH_MAX_JOBS:
            break
        EXTRACT_ALL_TABLES_BATCH_JOBS.pop(job_id, None)

def _find_extract_all_tables_batch_file_job(file_job_id: str) -> Optional[dict[str, Any]]:
    normalized_id = str(file_job_id or '').strip()
    if not normalized_id:
        return None
    for batch_job in EXTRACT_ALL_TABLES_BATCH_JOBS.values():
        files = batch_job.get('files')
        if not isinstance(files, list):
            continue
        for file_job in files:
            if not isinstance(file_job, dict):
                continue
            if str(file_job.get('file_job_id') or '').strip() == normalized_id:
                return file_job
    return None

def _extract_all_tables_batch_file_concurrency() -> int:
    raw_value = getattr(settings, 'extract_all_tables_batch_file_concurrency', 2)
    try:
        value = int(raw_value)
    except Exception:
        value = 2
    return max(1, value)

def _match_table_fields_log_prefix(job: Optional[dict[str, Any]]=None) -> str:
    if not isinstance(job, dict):
        return '[match-table-fields]'
    job_id = str(job.get('job_id') or '-')
    return f'[match-table-fields][job={job_id}]'

def _touch_match_table_fields_job(job: dict[str, Any]) -> None:
    job['updated_ts'] = time.time()
    job['updated_at'] = _now_iso()

def _serialize_match_table_fields_job(job: dict[str, Any], *, include_result: bool=True) -> dict[str, Any]:
    payload = {
        'job_id': job.get('job_id'),
        'status': job.get('status'),
        'created_at': job.get('created_at'),
        'updated_at': job.get('updated_at'),
        'progress': job.get('progress', {}),
    }
    error = job.get('error')
    if error:
        payload['error'] = error
    if include_result and job.get('status') == 'completed':
        payload['result'] = job.get('result')
    return payload

def _prune_match_table_fields_jobs() -> None:
    now_ts = time.time()
    expired_job_ids: list[str] = []
    for job_id, job in MATCH_TABLE_FIELDS_JOBS.items():
        if not _is_terminal_job_status(str(job.get('status', ''))):
            continue
        updated_ts = float(job.get('updated_ts') or 0)
        if now_ts - updated_ts > MATCH_TABLE_FIELDS_JOB_TTL_SECONDS:
            expired_job_ids.append(job_id)
    for job_id in expired_job_ids:
        MATCH_TABLE_FIELDS_JOBS.pop(job_id, None)
    if len(MATCH_TABLE_FIELDS_JOBS) <= MATCH_TABLE_FIELDS_MAX_JOBS:
        return
    terminal_jobs = sorted(
        (
            (float(job.get('updated_ts') or 0), job_id)
            for job_id, job in MATCH_TABLE_FIELDS_JOBS.items()
            if _is_terminal_job_status(str(job.get('status', '')))
        ),
        key=lambda x: x[0],
    )
    for _, job_id in terminal_jobs:
        if len(MATCH_TABLE_FIELDS_JOBS) <= MATCH_TABLE_FIELDS_MAX_JOBS:
            break
        MATCH_TABLE_FIELDS_JOBS.pop(job_id, None)

@router.post('/api/ocr')
async def process_ocr(file: UploadFile=File(...), mode: Literal['free_ocr', 'markdown', 'grounding', 'parse_figure', 'detailed']=Form('markdown'), custom_prompt: Optional[str]=Form(None)):
    """Process image/pdf OCR via the configured backend."""
    _ = mode
    _ = custom_prompt
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in settings.ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f'Tipo de archivo no permitido. Usar: {settings.ALLOWED_EXTENSIONS}')
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    unique_id = f'{timestamp}_{file.filename}'
    upload_path = os.path.join(settings.UPLOAD_DIR, unique_id)
    try:
        with open(upload_path, 'wb') as buffer:
            shutil.copyfileobj(file.file, buffer)
        file_size = os.path.getsize(upload_path)
        if file_size > settings.MAX_FILE_SIZE:
            os.remove(upload_path)
            raise HTTPException(status_code=400, detail=f'Archivo muy grande. Maximo: {settings.MAX_FILE_SIZE / 1024 / 1024}MB')
        images = []
        if file_ext == '.pdf':
            try:
                images = await asyncio.to_thread(_convert_pdf_to_images, upload_path, _ocr_pdf_dpi())
                if not images:
                    raise Exception('PDF sin paginas')
            except Exception as e:
                os.remove(upload_path)
                raise HTTPException(status_code=400, detail=f'Error procesando PDF: {str(e)}')
        else:
            try:
                img = Image.open(upload_path)
                images = [img]
            except Exception as e:
                os.remove(upload_path)
                raise HTTPException(status_code=400, detail=f'Archivo no es una imagen valida: {str(e)}')
        logger.info(f'Procesando {unique_id} via backend={_ocr_backend()} (dpi={_ocr_pdf_dpi()}, concurrency={_ocr_page_concurrency()})')
        filename_stem = Path(file.filename or 'upload').stem
        scan_timeout_s = _ocr_scan_timeout_seconds()
        page_results = await _scan_pages_via_api(
            images=images,
            filename_stem=filename_stem,
            timeout_s=scan_timeout_s,
            concurrency=_ocr_page_concurrency(),
        )
        text = page_results[0] if len(page_results) == 1 else '\n\n'.join(page_results)
        return JSONResponse(content={'text': text})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'Error procesando imagen: {str(e)}')
        raise HTTPException(status_code=500, detail=f'Error procesando imagen: {str(e)}')
    finally:
        if os.path.exists(upload_path):
            os.remove(upload_path)

@router.get('/api/modes')
async def get_modes():
    """Return available OCR modes."""
    return {'modes': {'free_ocr': {'description': 'OCR rapido sin estructura', 'speed': 'fast', 'use_case': 'Extraccion de texto general'}, 'markdown': {'description': 'Convierte documento a Markdown con estructura', 'speed': 'medium', 'use_case': 'Documentos con formato'}, 'grounding': {'description': 'OCR con coordenadas de bounding boxes', 'speed': 'slow', 'use_case': 'Analisis detallado con ubicaciones'}, 'parse_figure': {'description': 'Extrae informacion de figuras y diagramas', 'speed': 'medium', 'use_case': 'Graficos, tablas, diagramas'}, 'detailed': {'description': 'Descripcion detallada de la imagen', 'speed': 'very_fast', 'use_case': 'Analisis de contenido visual'}}}

@router.delete('/api/cleanup')
async def cleanup_old_files(days: int=7):
    """Limpia archivos antiguos"""
    try:
        import time
        current_time = time.time()
        days_in_seconds = days * 24 * 60 * 60
        cleaned = {'uploads': 0, 'outputs': 0}
        for file in Path(settings.UPLOAD_DIR).iterdir():
            if current_time - file.stat().st_mtime > days_in_seconds:
                file.unlink()
                cleaned['uploads'] += 1
        for folder in Path(settings.OUTPUT_DIR).iterdir():
            if folder.is_dir() and current_time - folder.stat().st_mtime > days_in_seconds:
                shutil.rmtree(folder)
                cleaned['outputs'] += 1
        return {'success': True, 'cleaned': cleaned, 'days': days}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@router.post('/api/extract')
async def extract_structured_data(file: UploadFile=File(...), start_page: int=Form(...), schema_json: str=Form(...), mode: Literal['markdown', 'grounding']=Form('markdown')):
    """
    Start from the given page (1-based), run OCR page by page, and use LLM
    to extract structured rows according to schema_json.
    """
    _ensure_llm_enabled_for_extract()
    try:
        schema = json.loads(schema_json)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f'schema_json is not valid JSON: {str(e)}')
    allowed_fields = _schema_field_names(schema)
    allowed_field_set = set(allowed_fields)
    if not allowed_fields:
        raise HTTPException(status_code=400, detail='schema_json.fields is empty or missing field_name')
    if start_page < 1:
        raise HTTPException(status_code=400, detail='start_page must be >= 1')
    file_ext = Path(file.filename).suffix.lower()
    if file_ext not in settings.ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f'Tipo de archivo no permitido. Usar: {settings.ALLOWED_EXTENSIONS}')
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    unique_id = f'{timestamp}_{file.filename}'
    upload_path = os.path.join(settings.UPLOAD_DIR, unique_id)
    try:
        with open(upload_path, 'wb') as buffer:
            shutil.copyfileobj(file.file, buffer)
        file_size = os.path.getsize(upload_path)
        if file_size > settings.MAX_FILE_SIZE:
            os.remove(upload_path)
            raise HTTPException(status_code=400, detail=f'Archivo muy grande. Maximo: {settings.MAX_FILE_SIZE / 1024 / 1024}MB')
        if file_ext != '.pdf':
            raise HTTPException(status_code=400, detail='/api/extract currently supports PDF only')
        try:
            images = await asyncio.to_thread(_convert_pdf_to_images, upload_path, _ocr_pdf_dpi())
            if not images:
                raise Exception('PDF sin paginas')
        except Exception as e:
            os.remove(upload_path)
            raise HTTPException(status_code=400, detail=f'Error procesando PDF: {str(e)}')
        total_pages = len(images)
        if start_page > total_pages:
            raise HTTPException(status_code=400, detail=f'start_page out of range. PDF total pages: {total_pages}')
        _ = mode
        current_batch_active = False
        previous_table_html = None
        end_page = None
        start_time = time.time()
        scan_api_url = _scan_api_url() if _ocr_backend() == 'remote_api' else None
        scan_headers = {'Accept': 'application/json'} if _ocr_backend() == 'remote_api' else None
        scan_timeout_s = _ocr_scan_timeout_seconds()
        async with httpx.AsyncClient(timeout=scan_timeout_s, follow_redirects=True) as scan_client:
            for idx in range(start_page - 1, total_pages):
                page_no = idx + 1
                page_img = images[idx]
                page_bytes = await asyncio.to_thread(_page_image_to_png_bytes, page_img)
                page_filename = f'{Path(file.filename).stem}_page_{page_no}.png'
                page_text = await _scan_file(
                    filename=page_filename,
                    file_bytes=page_bytes,
                    timeout_s=scan_timeout_s,
                    client=scan_client,
                    scan_api_url=scan_api_url,
                    headers=scan_headers,
                )
                tables = _extract_tables_from_text(page_text)
                if current_batch_active and (not tables):
                    end_page = page_no - 1
                    break
                if not current_batch_active and (not tables):
                    continue
                    if not current_batch_active:
                        msg = _build_extract_prompt(schema, table_html)
                        content = await _call_llm(msg)
                        extracted = _try_parse_llm_json(content, context=f'extract page={page_no} table={t_i + 1}')
                        if extracted is None:
                            current_batch_active = False
                            previous_table_html = None
                            continue
                        rows = _normalize_extracted_rows(extracted, allowed_fields)
                        if _all_values_null(rows, allowed_field_set):
                            current_batch_active = False
                            previous_table_html = None
                            continue
                        data_rows.extend(rows)
                        previous_table_html = table_html
                        continue
                    if previous_table_html is not None:
                        msg = _build_same_table_prompt(schema, previous_table_html, table_html)
                        content = await _call_llm(msg)
                        decision = _try_parse_llm_json(content, context=f'same_table page={page_no} table={t_i + 1}')
                        if isinstance(decision, list):
                            decision = decision[0] if decision else {}
                        same_table = _to_bool(decision.get('same_table'), default=False) if isinstance(decision, dict) else False
                        if not same_table:
                            end_page = page_no - 1 if t_i == 0 else page_no
                            break
                    msg = _build_extract_prompt(schema, table_html)
                    content = await _call_llm(msg)
                    extracted = _try_parse_llm_json(content, context=f'extract_cont page={page_no} table={t_i + 1}')
                    if extracted is None:
                        continue
                    rows = _normalize_extracted_rows(extracted, allowed_fields)
                    if rows:
                        data_rows.extend(rows)
                    previous_table_html = table_html
                if end_page is not None:
                    break
        if end_page is None:
            end_page = total_pages
        processing_time = round(time.time() - start_time, 2)
        return JSONResponse(content={'success': True, 'table_id': schema.get('table_id'), 'table_name': schema.get('table_name'), 'data': data_rows, 'meta': {'start_page': start_page, 'end_page': end_page, 'pages_total': total_pages, 'rows': len(data_rows), 'mode': mode, 'processing_time': processing_time}})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f'Error en /api/extract: {str(e)}')
        if os.path.exists(upload_path):
            try:
                os.remove(upload_path)
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=f'Error en extraccion estructurada: {str(e)}')

async def _extract_all_tables_from_pdf(upload_path: str, original_filename: str, job: Optional[dict[str, Any]]=None) -> dict[str, Any]:
    images = await asyncio.to_thread(_convert_pdf_to_images, upload_path, _ocr_pdf_dpi())
    if not images:
        raise RuntimeError('PDF sin paginas')
    total_pages = len(images)
    log_prefix = _extract_all_tables_log_prefix(job)
    logger.info(f'{log_prefix} Start scanning. pages_total={total_pages} dpi={_ocr_pdf_dpi()} concurrency={_ocr_page_concurrency()}')
    start_time = time.time()
    merged_groups: list[dict[str, Any]] = []
    page_stats: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    table_segments_found = 0
    if job is not None:
        progress = job.get('progress', {})
        progress['pages_total'] = total_pages
        progress['pages_scanned'] = 0
        progress['table_segments_found'] = 0
        progress['tables_merged'] = 0
        progress['tables_parsed'] = 0
        progress['processing_time'] = 0
        progress['page_stats'] = page_stats
        progress['errors'] = errors
        _touch_extract_all_tables_job(job)
    base_stem = Path(original_filename or 'upload.pdf').stem
    pages_scanned = 0
    def _cancel_check() -> bool:
        return job is not None and job.get('status') == 'cancelling'
    def _on_scan_page_done(_page_no: int) -> None:
        nonlocal pages_scanned
        pages_scanned += 1
        if job is not None:
            progress = job.get('progress', {})
            progress['pages_scanned'] = pages_scanned
            progress['table_segments_found'] = table_segments_found
            _touch_extract_all_tables_job(job)
    page_texts, scan_errors = await _scan_pages_via_api_best_effort(
        images=images,
        filename_stem=base_stem,
        timeout_s=_ocr_scan_timeout_seconds(),
        concurrency=_ocr_page_concurrency(),
        cancel_check=_cancel_check,
        on_page_done=_on_scan_page_done,
        log_prefix=log_prefix,
    )
    if scan_errors:
        errors.extend(scan_errors)
        if job is not None:
            _touch_extract_all_tables_job(job)
    for idx, page_text in enumerate(page_texts):
        if job is not None and job.get('status') == 'cancelling':
            raise asyncio.CancelledError('extract-all-tables job cancelling')
        page_no = idx + 1
        if page_text is None:
            page_stats.append({'page': page_no, 'tables_found': 0})
            continue
        tables = _extract_tables_from_text(page_text)
        table_segments_found += len(tables)
        page_stats.append({'page': page_no, 'tables_found': len(tables)})
        logger.info(f'{log_prefix} Parse page {page_no}/{total_pages} done. tables_found={len(tables)} table_segments_found={table_segments_found}')
        if job is not None:
            progress = job.get('progress', {})
            progress['table_segments_found'] = table_segments_found
            _touch_extract_all_tables_job(job)
        for idx_in_page, table_html in enumerate(tables, start=1):
            if job is not None and job.get('status') == 'cancelling':
                raise asyncio.CancelledError('extract-all-tables job cancelling')
            scan_headers = _extract_headers_from_table_html(table_html)
            first_row_cells = _preview_table_first_row_cells(table_html)
            logger.info(
                f'{log_prefix} Table scan page={page_no} segment={idx_in_page} '
                f'scan_headers={json.dumps(scan_headers, ensure_ascii=False)} '
                f'first_row={json.dumps(first_row_cells, ensure_ascii=False)}'
            )
            segment = {'page': page_no, 'index_in_page': idx_in_page, 'table_html': table_html, 'scan_headers': scan_headers}
            if not merged_groups:
                merged_groups.append({'segments': [segment]})
                if job is not None:
                    progress = job.get('progress', {})
                    progress['tables_merged'] = len(merged_groups)
                    _touch_extract_all_tables_job(job)
                continue
            prev_segment = merged_groups[-1]['segments'][-1]
            same_table = False
            decision_reason = 'llm'
            prev_scan_headers = prev_segment.get('scan_headers') if isinstance(prev_segment, dict) else None
            cur_scan_headers = segment.get('scan_headers')
            if isinstance(prev_scan_headers, list) and isinstance(cur_scan_headers, list) and _headers_equivalent(prev_scan_headers, cur_scan_headers):
                same_table = True
                decision_reason = 'headers_match'
            else:
                try:
                    same_table = await _is_same_table_by_llm(prev_segment['table_html'], table_html, context=f'merge page={page_no} table={idx_in_page}')
                except Exception as e:
                    errors.append({'page': page_no, 'stage': 'same_table', 'error': str(e)})
                    decision_reason = 'llm_error'
                    logger.warning(f'{log_prefix} Merge decision failed page={page_no} segment={idx_in_page}: {str(e)}')
            if same_table:
                merged_groups[-1]['segments'].append(segment)
            else:
                merged_groups.append({'segments': [segment]})
            logger.info(f'{log_prefix} Merge decision page={page_no} segment={idx_in_page} same_table={same_table} reason={decision_reason} tables_merged={len(merged_groups)}')
            if job is not None:
                progress = job.get('progress', {})
                progress['tables_merged'] = len(merged_groups)
                _touch_extract_all_tables_job(job)
    logger.info(f'{log_prefix} Scan stage complete. merged_groups={len(merged_groups)}')
    tables_out = []
    for table_no, group in enumerate(merged_groups, start=1):
        if job is not None and job.get('status') == 'cancelling':
            raise asyncio.CancelledError('extract-all-tables job cancelling')
        segments = group['segments']
        table_item = {'table_no': table_no, 'pages': sorted({s['page'] for s in segments}), 'segment_count': len(segments), 'segments': [{'page': s['page'], 'index_in_page': s['index_in_page']} for s in segments]}
        parsed = None
        try:
            parsed = _collect_table_info_from_scan_segments(segments)
        except Exception as e:
            errors.append({'table_no': table_no, 'stage': 'collect_from_scan', 'error': str(e)})
        if parsed is None:
            parsed = {'table_name': None, 'headers': _first_scan_headers_from_segments(segments), 'rows': [], 'row_count': 0, 'summary': f'Merged from {len(segments)} segments'}
        scan_headers = _first_scan_headers_from_segments(segments)
        parsed = _enforce_scan_headers_on_table_info(parsed, scan_headers)
        table_item['parse_ok'] = parsed is not None
        table_item['table_info'] = parsed
        tables_out.append(table_item)
        final_headers = parsed.get('headers') if isinstance(parsed, dict) else None
        final_row_count = parsed.get('row_count') if isinstance(parsed, dict) else None
        logger.info(
            f'{log_prefix} Summarize table_no={table_no} parse_ok={table_item["parse_ok"]} '
            f'segment_count={len(segments)} '
            f'scan_headers={json.dumps(scan_headers, ensure_ascii=False)} '
            f'final_headers={json.dumps(final_headers, ensure_ascii=False)} '
            f'row_count={final_row_count}'
        )
        if job is not None:
            progress = job.get('progress', {})
            progress['tables_merged'] = len(tables_out)
            progress['tables_parsed'] = sum((1 for item in tables_out if item.get('parse_ok')))
            _touch_extract_all_tables_job(job)
    processing_time = round(time.time() - start_time, 2)
    parsed_count = sum((1 for item in tables_out if item.get('parse_ok')))
    logger.info(f'{log_prefix} Job compute done. processing_time={processing_time}s table_segments_found={table_segments_found} tables_merged={len(tables_out)} tables_parsed={parsed_count}')
    return {'success': True, 'tables': tables_out, 'meta': {'pages_total': total_pages, 'pages_scanned': total_pages, 'table_segments_found': table_segments_found, 'tables_merged': len(tables_out), 'tables_parsed': parsed_count, 'processing_time': processing_time, 'page_stats': page_stats, 'errors': errors}}

async def _run_extract_all_tables_job(job_id: str) -> None:
    job = EXTRACT_ALL_TABLES_JOBS.get(job_id)
    if job is None:
        return
    log_prefix = _extract_all_tables_log_prefix(job)
    job['status'] = 'running'
    _touch_extract_all_tables_job(job)
    logger.info(f'{log_prefix} Job status -> running')
    upload_path = str(job.get('upload_path') or '')
    try:
        result = await _extract_all_tables_from_pdf(upload_path=upload_path, original_filename=str(job.get('filename') or 'upload.pdf'), job=job)
        job['status'] = 'completed'
        job['result'] = result
        job['error'] = None
        progress = job.get('progress', {})
        meta = result.get('meta', {}) if isinstance(result, dict) else {}
        progress['pages_total'] = meta.get('pages_total')
        progress['pages_scanned'] = meta.get('pages_scanned')
        progress['table_segments_found'] = meta.get('table_segments_found')
        progress['tables_merged'] = meta.get('tables_merged')
        progress['tables_parsed'] = meta.get('tables_parsed')
        progress['processing_time'] = meta.get('processing_time')
        _touch_extract_all_tables_job(job)
        await _publish_extract_all_tables_job_event(job_id, 'completed')
        logger.info(f'{log_prefix} Job status -> completed')
    except asyncio.CancelledError:
        job['status'] = 'cancelled'
        job['error'] = 'Job cancelled'
        _touch_extract_all_tables_job(job)
        await _publish_extract_all_tables_job_event(job_id, 'cancelled', message='Job cancelled')
        logger.warning(f'{log_prefix} Job status -> cancelled')
        raise
    except Exception as e:
        job['status'] = 'failed'
        job['error'] = str(e)
        progress = job.get('progress', {})
        progress_errors = progress.get('errors')
        if isinstance(progress_errors, list):
            progress_errors.append({'stage': 'job', 'error': str(e)})
        _touch_extract_all_tables_job(job)
        logger.error(f'{log_prefix} Job status -> failed: {str(e)}')
    finally:
        if upload_path and os.path.exists(upload_path):
            try:
                os.remove(upload_path)
            except Exception:
                pass
        job['upload_path'] = None
        _prune_extract_all_tables_jobs()

async def _run_extract_all_tables_batch_file_job(batch_job: dict[str, Any], file_job: dict[str, Any]) -> None:
    batch_job_id = str(batch_job.get('batch_job_id') or '-')
    file_job_id = str(file_job.get('file_job_id') or '-')
    filename = str(file_job.get('filename') or 'upload.pdf')
    log_prefix = f'[extract-all-tables-batch][batch={batch_job_id}][file_job={file_job_id}][file={filename}]'
    upload_path = str(file_job.get('upload_path') or '')
    try:
        if str(batch_job.get('status') or '') == 'cancelling':
            raise asyncio.CancelledError('batch cancelling before file starts')
        file_job['status'] = 'running'
        _touch_extract_all_tables_job(file_job)
        _touch_extract_all_tables_batch_job(batch_job)
        logger.info(f'{log_prefix} File job status -> running')
        result = await _extract_all_tables_from_pdf(upload_path=upload_path, original_filename=filename, job=file_job)
        file_job['status'] = 'completed'
        file_job['result'] = result
        file_job['error'] = None
        progress = file_job.get('progress', {})
        meta = result.get('meta', {}) if isinstance(result, dict) else {}
        progress['pages_total'] = meta.get('pages_total')
        progress['pages_scanned'] = meta.get('pages_scanned')
        progress['table_segments_found'] = meta.get('table_segments_found')
        progress['tables_merged'] = meta.get('tables_merged')
        progress['tables_parsed'] = meta.get('tables_parsed')
        progress['processing_time'] = meta.get('processing_time')
        _touch_extract_all_tables_job(file_job)
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_file_job_event(
            batch_job_id,
            file_job_id,
            'completed',
            filename=filename,
        )
        logger.info(
            f'{log_prefix} File job status -> completed '
            f"pages_scanned={progress.get('pages_scanned')} "
            f"tables_merged={progress.get('tables_merged')} "
            f"tables_parsed={progress.get('tables_parsed')}"
        )
    except asyncio.CancelledError:
        file_job['status'] = 'cancelled'
        file_job['error'] = 'Job cancelled'
        _touch_extract_all_tables_job(file_job)
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_file_job_event(
            batch_job_id,
            file_job_id,
            'cancelled',
            filename=filename,
            message='Job cancelled',
        )
        logger.warning(f'{log_prefix} File job status -> cancelled')
        raise
    except Exception as e:
        file_job['status'] = 'failed'
        file_job['error'] = str(e)
        progress = file_job.get('progress', {})
        progress_errors = progress.get('errors')
        if isinstance(progress_errors, list):
            progress_errors.append({'stage': 'job', 'error': str(e)})
        _touch_extract_all_tables_job(file_job)
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_file_job_event(
            batch_job_id,
            file_job_id,
            'failed',
            filename=filename,
            message=str(e),
        )
        logger.error(f'{log_prefix} File job status -> failed: {str(e)}')
    finally:
        if upload_path and os.path.exists(upload_path):
            try:
                os.remove(upload_path)
            except Exception:
                pass
        file_job['upload_path'] = None

async def _run_extract_all_tables_batch_job(batch_job_id: str) -> None:
    batch_job = EXTRACT_ALL_TABLES_BATCH_JOBS.get(batch_job_id)
    if batch_job is None:
        return
    files = batch_job.get('files')
    if not isinstance(files, list):
        files = []
    log_prefix = f'[extract-all-tables-batch][batch={batch_job_id}]'
    batch_job['status'] = 'running'
    _touch_extract_all_tables_batch_job(batch_job)
    logger.info(f'{log_prefix} Batch status -> running files_total={len(files)} concurrency={_extract_all_tables_batch_file_concurrency()}')
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for file_job in files:
        if isinstance(file_job, dict):
            queue.put_nowait(file_job)
    concurrency = min(_extract_all_tables_batch_file_concurrency(), max(1, len(files)))

    async def _worker(worker_index: int) -> None:
        while True:
            if str(batch_job.get('status') or '') == 'cancelling':
                raise asyncio.CancelledError(f'batch cancelling worker={worker_index}')
            try:
                file_job = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                await _run_extract_all_tables_batch_file_job(batch_job, file_job)
            finally:
                queue.task_done()

    workers = [asyncio.create_task(_worker(idx + 1)) for idx in range(concurrency)]
    batch_job['worker_tasks'] = workers
    try:
        if workers:
            await asyncio.gather(*workers)
        file_statuses = [str(file_job.get('status') or '') for file_job in files if isinstance(file_job, dict)]
        failed_count = sum((1 for status in file_statuses if status == 'failed'))
        completed_count = sum((1 for status in file_statuses if status == 'completed'))
        cancelled_count = sum((1 for status in file_statuses if status == 'cancelled'))
        if str(batch_job.get('status') or '') == 'cancelling':
            batch_job['status'] = 'cancelled'
            batch_job['error'] = 'Batch job cancelled'
        elif completed_count == 0 and failed_count > 0 and failed_count == len(file_statuses):
            batch_job['status'] = 'failed'
            batch_job['error'] = 'All files failed'
        elif failed_count > 0 or cancelled_count > 0:
            batch_job['status'] = 'completed_with_errors'
            batch_job['error'] = None
        else:
            batch_job['status'] = 'completed'
            batch_job['error'] = None
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_job_event(batch_job_id, str(batch_job['status']))
        logger.info(f'{log_prefix} Batch status -> {batch_job["status"]}')
    except asyncio.CancelledError:
        batch_job['status'] = 'cancelled'
        batch_job['error'] = 'Batch job cancelled'
        for worker in workers:
            if not worker.done():
                worker.cancel()
        for file_job in files:
            if not isinstance(file_job, dict):
                continue
            status = str(file_job.get('status') or '')
            if status in {'queued', 'running', 'cancelling'}:
                file_job['status'] = 'cancelled'
                file_job['error'] = 'Batch job cancelled'
                _touch_extract_all_tables_job(file_job)
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_job_event(batch_job_id, 'cancelled', message='Batch job cancelled')
        logger.warning(f'{log_prefix} Batch status -> cancelled')
        raise
    except Exception as e:
        batch_job['status'] = 'failed'
        batch_job['error'] = str(e)
        _touch_extract_all_tables_batch_job(batch_job)
        await _publish_extract_all_tables_batch_job_event(batch_job_id, 'failed', message=str(e))
        logger.error(f'{log_prefix} Batch status -> failed: {str(e)}')
    finally:
        batch_job['task'] = None
        batch_job['worker_tasks'] = []
        _prune_extract_all_tables_batch_jobs()

@router.post('/api/extract-all-tables')
async def extract_all_tables(file: UploadFile=File(...)):
    """
    Async mode: submit a full-PDF table extraction job and return immediately.
    Use GET /api/extract-all-tables/jobs/{job_id} to poll result.
    """
    _ensure_llm_enabled_for_extract()
    safe_filename = Path(file.filename or 'upload.pdf').name or 'upload.pdf'
    file_ext = Path(safe_filename).suffix.lower()
    if file_ext != '.pdf':
        raise HTTPException(status_code=400, detail='/api/extract-all-tables currently supports PDF only')
    job_id = uuid.uuid4().hex
    upload_path = os.path.join(settings.UPLOAD_DIR, f'{job_id}_{safe_filename}')
    try:
        with open(upload_path, 'wb') as buffer:
            shutil.copyfileobj(file.file, buffer)
        file_size = os.path.getsize(upload_path)
        if file_size > settings.MAX_FILE_SIZE:
            os.remove(upload_path)
            raise HTTPException(status_code=400, detail=f'Archivo muy grande. Maximo: {settings.MAX_FILE_SIZE / 1024 / 1024}MB')
    except HTTPException:
        raise
    except Exception as e:
        if os.path.exists(upload_path):
            try:
                os.remove(upload_path)
            except Exception:
                pass
        raise HTTPException(status_code=500, detail=f'Error preparing upload: {str(e)}')
    _prune_extract_all_tables_jobs()
    now_iso = _now_iso()
    now_ts = time.time()
    job: dict[str, Any] = {
        'job_id': job_id,
        'status': 'queued',
        'filename': safe_filename,
        'created_at': now_iso,
        'updated_at': now_iso,
        'created_ts': now_ts,
        'updated_ts': now_ts,
        'upload_path': upload_path,
        'task': None,
        'error': None,
        'result': None,
        'progress': {
            'pages_total': None,
            'pages_scanned': 0,
            'table_segments_found': 0,
            'tables_merged': 0,
            'tables_parsed': 0,
            'processing_time': 0,
            'page_stats': [],
            'errors': [],
        },
    }
    EXTRACT_ALL_TABLES_JOBS[job_id] = job
    task = asyncio.create_task(_run_extract_all_tables_job(job_id))
    job['task'] = task
    _touch_extract_all_tables_job(job)
    logger.info(f'[extract-all-tables][job={job_id}][file={safe_filename}] Job accepted and queued')
    return JSONResponse(status_code=202, content={'success': True, 'message': 'Job accepted', 'job': _serialize_extract_all_tables_job(job, include_result=False)})

@router.get('/api/extract-all-tables/jobs/{job_id}')
async def get_extract_all_tables_job(job_id: str):
    _prune_extract_all_tables_jobs()
    _prune_extract_all_tables_batch_jobs()
    job = EXTRACT_ALL_TABLES_JOBS.get(job_id)
    if job is None:
        file_job = _find_extract_all_tables_batch_file_job(job_id)
        if file_job is None:
            raise HTTPException(status_code=404, detail=f'Job not found: {job_id}')
        status = str(file_job.get('status') or '')
        if status == 'completed':
            result = file_job.get('result')
            if isinstance(result, dict):
                payload = dict(result)
                payload['success'] = True
                payload['status'] = 'completed'
                payload['batch_job_id'] = file_job.get('batch_job_id')
                payload['file_job_id'] = file_job.get('file_job_id')
                return JSONResponse(status_code=200, content=payload)
        if status in {'queued', 'running', 'cancelling'}:
            return JSONResponse(status_code=200, content={
                'success': True,
                'status': status,
                'job': _serialize_extract_all_tables_batch_file_job(file_job, include_result=False),
            })
        success = status != 'failed'
        body: dict[str, Any] = {
            'success': success,
            'status': status,
            'job': _serialize_extract_all_tables_batch_file_job(file_job, include_result=False),
        }
        if file_job.get('error'):
            body['error'] = file_job.get('error')
        return JSONResponse(status_code=200, content=body)
    status = str(job.get('status') or '')
    if status == 'completed':
        result = job.get('result')
        if isinstance(result, dict):
            payload = dict(result)
            payload['success'] = True
            payload['status'] = 'completed'
            return JSONResponse(status_code=200, content=payload)
    if status in {'queued', 'running', 'cancelling'}:
        return JSONResponse(status_code=200, content={'success': True, 'status': status, 'job': _serialize_extract_all_tables_job(job, include_result=False)})
    success = status != 'failed'
    body: dict[str, Any] = {'success': success, 'status': status, 'job': _serialize_extract_all_tables_job(job, include_result=False)}
    if job.get('error'):
        body['error'] = job.get('error')
    return JSONResponse(status_code=200, content=body)

@router.delete('/api/extract-all-tables/jobs/{job_id}')
async def cancel_extract_all_tables_job(job_id: str):
    job = EXTRACT_ALL_TABLES_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f'Job not found: {job_id}')
    status = str(job.get('status') or '')
    if _is_terminal_job_status(status):
        return JSONResponse(status_code=200, content={'success': True, 'status': status, 'message': f'Job already {status}', 'job': _serialize_extract_all_tables_job(job, include_result=False)})
    task = job.get('task')
    if isinstance(task, asyncio.Task) and task.done():
        latest_status = str(job.get('status') or '')
        if _is_terminal_job_status(latest_status):
            return JSONResponse(status_code=200, content={'success': True, 'status': latest_status, 'message': f'Job already {latest_status}', 'job': _serialize_extract_all_tables_job(job, include_result=False)})
        if task.cancelled():
            job['status'] = 'cancelled'
        elif job.get('result') is not None:
            job['status'] = 'completed'
        elif task.exception() is not None:
            job['status'] = 'failed'
        else:
            job['status'] = 'failed'
        _touch_extract_all_tables_job(job)
        return JSONResponse(status_code=200, content={'success': True, 'status': str(job.get('status') or ''), 'message': f"Job already finished with status={job.get('status')}", 'job': _serialize_extract_all_tables_job(job, include_result=False)})
    job['status'] = 'cancelling'
    _touch_extract_all_tables_job(job)
    if isinstance(task, asyncio.Task):
        task.cancel()
    return JSONResponse(status_code=200, content={'success': True, 'status': 'cancelling', 'message': 'Cancellation requested', 'job': _serialize_extract_all_tables_job(job, include_result=False)})

@router.post('/api/extract-all-tables/batch')
async def extract_all_tables_batch(files: list[UploadFile]=File(...)):
    _ensure_llm_enabled_for_extract()
    if not isinstance(files, list) or not files:
        raise HTTPException(status_code=400, detail='files must be a non-empty multipart file array')
    _prune_extract_all_tables_batch_jobs()
    batch_job_id = uuid.uuid4().hex
    now_iso = _now_iso()
    now_ts = time.time()
    file_jobs: list[dict[str, Any]] = []
    saved_paths: list[str] = []
    try:
        for file in files:
            safe_filename = Path(file.filename or 'upload.pdf').name or 'upload.pdf'
            file_ext = Path(safe_filename).suffix.lower()
            if file_ext != '.pdf':
                raise HTTPException(status_code=400, detail=f'Batch only supports PDF files: {safe_filename}')
            file_job_id = uuid.uuid4().hex
            upload_path = os.path.join(settings.UPLOAD_DIR, f'{batch_job_id}_{file_job_id}_{safe_filename}')
            with open(upload_path, 'wb') as buffer:
                shutil.copyfileobj(file.file, buffer)
            saved_paths.append(upload_path)
            file_size = os.path.getsize(upload_path)
            if file_size > settings.MAX_FILE_SIZE:
                raise HTTPException(status_code=400, detail=f'Archivo muy grande. Maximo: {settings.MAX_FILE_SIZE / 1024 / 1024}MB. file={safe_filename}')
            file_jobs.append({
                'batch_job_id': batch_job_id,
                'file_job_id': file_job_id,
                'status': 'queued',
                'filename': safe_filename,
                'created_at': now_iso,
                'updated_at': now_iso,
                'created_ts': now_ts,
                'updated_ts': now_ts,
                'upload_path': upload_path,
                'error': None,
                'result': None,
                'progress': {
                    'pages_total': None,
                    'pages_scanned': 0,
                    'table_segments_found': 0,
                    'tables_merged': 0,
                    'tables_parsed': 0,
                    'processing_time': 0,
                    'page_stats': [],
                    'errors': [],
                },
            })
    except HTTPException:
        for saved_path in saved_paths:
            if os.path.exists(saved_path):
                try:
                    os.remove(saved_path)
                except Exception:
                    pass
        raise
    except Exception as e:
        for saved_path in saved_paths:
            if os.path.exists(saved_path):
                try:
                    os.remove(saved_path)
                except Exception:
                    pass
        raise HTTPException(status_code=500, detail=f'Error preparing batch upload: {str(e)}')
    batch_job: dict[str, Any] = {
        'batch_job_id': batch_job_id,
        'status': 'queued',
        'created_at': now_iso,
        'updated_at': now_iso,
        'created_ts': now_ts,
        'updated_ts': now_ts,
        'task': None,
        'worker_tasks': [],
        'error': None,
        'batch_options': {
            'file_concurrency': _extract_all_tables_batch_file_concurrency(),
        },
        'files': file_jobs,
    }
    EXTRACT_ALL_TABLES_BATCH_JOBS[batch_job_id] = batch_job
    task = asyncio.create_task(_run_extract_all_tables_batch_job(batch_job_id))
    batch_job['task'] = task
    _touch_extract_all_tables_batch_job(batch_job)
    logger.info(f'[extract-all-tables-batch][batch={batch_job_id}] Batch accepted and queued files_total={len(file_jobs)}')
    return JSONResponse(status_code=202, content={
        'success': True,
        'message': 'Batch job accepted',
        'batch_job': _serialize_extract_all_tables_batch_job(batch_job, include_results=False),
    })

@router.get('/api/extract-all-tables/batch/{batch_job_id}')
async def get_extract_all_tables_batch_job(batch_job_id: str):
    _prune_extract_all_tables_batch_jobs()
    batch_job = EXTRACT_ALL_TABLES_BATCH_JOBS.get(batch_job_id)
    if batch_job is None:
        raise HTTPException(status_code=404, detail=f'Batch job not found: {batch_job_id}')
    status = str(batch_job.get('status') or '')
    success = status not in {'failed'}
    return JSONResponse(status_code=200, content={
        'success': success,
        'status': status,
        'batch_job': _serialize_extract_all_tables_batch_job(batch_job, include_results=status in {'completed', 'completed_with_errors'}),
    })

@router.delete('/api/extract-all-tables/batch/{batch_job_id}')
async def cancel_extract_all_tables_batch_job(batch_job_id: str):
    batch_job = EXTRACT_ALL_TABLES_BATCH_JOBS.get(batch_job_id)
    if batch_job is None:
        raise HTTPException(status_code=404, detail=f'Batch job not found: {batch_job_id}')
    status = str(batch_job.get('status') or '')
    if _is_batch_terminal_job_status(status):
        return JSONResponse(status_code=200, content={
            'success': True,
            'status': status,
            'message': f'Batch job already {status}',
            'batch_job': _serialize_extract_all_tables_batch_job(batch_job, include_results=False),
        })
    batch_job['status'] = 'cancelling'
    _touch_extract_all_tables_batch_job(batch_job)
    for file_job in (batch_job.get('files') or []):
        if not isinstance(file_job, dict):
            continue
        file_status = str(file_job.get('status') or '')
        if file_status in {'queued', 'running'}:
            file_job['status'] = 'cancelling'
            _touch_extract_all_tables_job(file_job)
    task = batch_job.get('task')
    if isinstance(task, asyncio.Task):
        task.cancel()
    for worker in (batch_job.get('worker_tasks') or []):
        if isinstance(worker, asyncio.Task) and not worker.done():
            worker.cancel()
    return JSONResponse(status_code=200, content={
        'success': True,
        'status': 'cancelling',
        'message': 'Batch cancellation requested',
        'batch_job': _serialize_extract_all_tables_batch_job(batch_job, include_results=False),
    })

@router.post('/api/match-table-fields/sync')
async def match_table_fields(payload: dict=Body(...)):
    _ensure_llm_enabled_for_extract()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='Request body must be a JSON object')
    target_tables_raw = payload.get('target_tables')
    if not isinstance(target_tables_raw, list) or not target_tables_raw:
        raise HTTPException(status_code=400, detail='target_tables must be a non-empty array')
    source_tables_raw = payload.get('selected_source_tables')
    if not isinstance(source_tables_raw, list) or not source_tables_raw:
        raise HTTPException(status_code=400, detail='selected_source_tables must be a non-empty array')
    request_id = uuid.uuid4().hex[:8]
    log_prefix = f'[match-table-fields][req={request_id}]'
    logger.info(f'{log_prefix} Request start. target_tables={len(target_tables_raw)} source_tables={len(source_tables_raw)}')
    prepared_source_tables: list[dict[str, Any]] = []
    source_fields_by_uuid: dict[str, list[str]] = {}
    seen_source_uuid: set[str] = set()
    for index, source_table in enumerate(source_tables_raw):
        if not isinstance(source_table, dict):
            raise HTTPException(status_code=400, detail=f'selected_source_tables[{index}] must be an object')
        table_uuid = source_table.get('table_uuid')
        if not isinstance(table_uuid, str) or not table_uuid.strip():
            raise HTTPException(status_code=400, detail=f'selected_source_tables[{index}].table_uuid must be a non-empty string')
        table_uuid = table_uuid.strip()
        if table_uuid in seen_source_uuid:
            raise HTTPException(status_code=400, detail=f'Duplicate table_uuid in selected_source_tables: {table_uuid}')
        seen_source_uuid.add(table_uuid)
        headers = source_table.get('headers')
        if not isinstance(headers, list) or not headers:
            raise HTTPException(status_code=400, detail=f'selected_source_tables[{index}].headers must be a non-empty array')
        sample_rows_raw = source_table.get('sample_rows', [])
        if sample_rows_raw is None:
            sample_rows_raw = []
        if not isinstance(sample_rows_raw, list):
            raise HTTPException(status_code=400, detail=f'selected_source_tables[{index}].sample_rows must be an array')
        sample_rows: list[dict[str, Any]] = []
        for row in sample_rows_raw[:2]:
            if isinstance(row, dict):
                sample_rows.append(row)
        available_fields = _match_extract_candidate_fields(headers=headers, sample_rows=sample_rows)
        if not available_fields:
            raise HTTPException(status_code=400, detail=f'selected_source_tables[{index}] has no valid fields from headers/sample_rows')
        source_fields_by_uuid[table_uuid] = available_fields
        prepared_source_tables.append({'table_uuid': table_uuid, 'headers': available_fields, 'available_fields': available_fields, 'sample_rows': sample_rows})
    prepared_target_tables: list[dict[str, Any]] = []
    seen_target_table_id: set[str] = set()
    for index, target_table in enumerate(target_tables_raw):
        if not isinstance(target_table, dict):
            raise HTTPException(status_code=400, detail=f'target_tables[{index}] must be an object')
        table_id = target_table.get('table_id')
        if not isinstance(table_id, str) or not table_id.strip():
            raise HTTPException(status_code=400, detail=f'target_tables[{index}].table_id must be a non-empty string')
        table_id = table_id.strip()
        if table_id in seen_target_table_id:
            raise HTTPException(status_code=400, detail=f'Duplicate target table_id: {table_id}')
        seen_target_table_id.add(table_id)
        table_name = target_table.get('table_name')
        if not isinstance(table_name, str) or not table_name.strip():
            raise HTTPException(status_code=400, detail=f'target_tables[{index}].table_name must be a non-empty string')
        table_name = table_name.strip()
        fields_raw = target_table.get('fields')
        if not isinstance(fields_raw, list) or not fields_raw:
            raise HTTPException(status_code=400, detail=f'target_tables[{index}].fields must be a non-empty array')
        fields: list[dict[str, str]] = []
        seen_field_ids: set[str] = set()
        for field_index, field in enumerate(fields_raw):
            if not isinstance(field, dict):
                raise HTTPException(status_code=400, detail=f'target_tables[{index}].fields[{field_index}] must be an object')
            field_id = field.get('field_id')
            if not isinstance(field_id, str) or not field_id.strip():
                raise HTTPException(status_code=400, detail=f'target_tables[{index}].fields[{field_index}].field_id must be a non-empty string')
            field_id = field_id.strip()
            if field_id in seen_field_ids:
                raise HTTPException(status_code=400, detail=f'Duplicate field_id in target_tables[{index}]: {field_id}')
            seen_field_ids.add(field_id)
            field_name = field.get('field_name')
            if not isinstance(field_name, str) or not field_name.strip():
                raise HTTPException(status_code=400, detail=f'target_tables[{index}].fields[{field_index}].field_name must be a non-empty string')
            field_name = field_name.strip()
            description = field.get('description')
            if description is None:
                description = ''
            elif not isinstance(description, str):
                description = str(description)
            fields.append({'field_id': field_id, 'field_name': field_name, 'description': description})
        prepared_target_tables.append({'table_id': table_id, 'table_name': table_name, 'fields': fields})
    effective_batch_size = min(_match_source_batch_size(), len(prepared_source_tables))
    max_prompt_tokens = _match_source_batch_max_prompt_tokens()
    logger.info(
        f'{log_prefix} Validation complete. prepared_target_tables={len(prepared_target_tables)} '
        f'prepared_source_tables={len(prepared_source_tables)} batch_size={effective_batch_size} '
        f'max_prompt_tokens={max_prompt_tokens}'
    )
    matches_by_target_table: list[dict[str, Any]] = []
    batch_errors: list[dict[str, Any]] = []
    total_batches = 0
    success_batches = 0
    for target_idx, target_table in enumerate(prepared_target_tables, start=1):
        target_table_id = str(target_table.get('table_id') or '')
        target_fields_total = len(target_table.get('fields') or [])
        logger.info(
            f'{log_prefix} Target start. target_index={target_idx}/{len(prepared_target_tables)} '
            f'table_id={target_table_id} fields={target_fields_total}'
        )
        source_batches = _split_source_tables_into_batches(
            target_table=target_table,
            source_tables=prepared_source_tables,
            batch_size=effective_batch_size,
            max_prompt_tokens=max_prompt_tokens,
        )
        total_batches += len(source_batches)
        batch_sizes = [len(batch) for batch in source_batches]
        if batch_sizes:
            logger.info(
                f'{log_prefix} Target batches ready. table_id={target_table_id} '
                f'batches={len(source_batches)} batch_size_min={min(batch_sizes)} batch_size_max={max(batch_sizes)}'
            )
        candidate_pool: dict[str, list[dict[str, Any]]] = {field['field_id']: [] for field in target_table['fields']}
        target_failed_batches = 0
        for batch_idx, source_batch in enumerate(source_batches, start=1):
            estimated_prompt_tokens = _estimate_match_prompt_tokens(target_table, source_batch)
            logger.info(
                f'{log_prefix} Batch start. table_id={target_table_id} '
                f'batch={batch_idx}/{len(source_batches)} source_tables={len(source_batch)} '
                f'estimated_prompt_tokens={estimated_prompt_tokens}'
            )
            messages = _build_match_table_fields_prompt(target_table=target_table, source_tables=source_batch)
            try:
                content = await _call_llm(messages)
            except Exception as e:
                batch_errors.append({
                    'target_table_id': target_table['table_id'],
                    'batch_index': batch_idx,
                    'batch_total': len(source_batches),
                    'stage': 'request',
                    'error': str(e),
                })
                target_failed_batches += 1
                logger.warning(
                    f'{log_prefix} LLM request failed target_table={target_table_id} '
                    f"batch={batch_idx}/{len(source_batches)}: {str(e)}"
                )
                continue
            parsed = _try_parse_llm_json(content, context=f"match_fields target_table={target_table['table_id']} batch={batch_idx}")
            if parsed is None:
                batch_errors.append({
                    'target_table_id': target_table['table_id'],
                    'batch_index': batch_idx,
                    'batch_total': len(source_batches),
                    'stage': 'parse',
                    'error': 'LLM response is not valid JSON',
                })
                target_failed_batches += 1
                logger.warning(
                    f'{log_prefix} LLM JSON parse failed target_table={target_table_id} '
                    f"batch={batch_idx}/{len(source_batches)}"
                )
                continue
            batch_source_fields_by_uuid = {item['table_uuid']: source_fields_by_uuid[item['table_uuid']] for item in source_batch}
            batch_candidates = _collect_match_field_candidates(
                parsed=parsed,
                target_table=target_table,
                source_fields_by_uuid=batch_source_fields_by_uuid,
            )
            candidate_pool = _merge_match_field_candidates(
                target_table=target_table,
                base_candidates=candidate_pool,
                incoming_candidates=batch_candidates,
            )
            candidate_links = sum((len(items) for items in batch_candidates.values()))
            success_batches += 1
            logger.info(
                f'{log_prefix} Batch done. table_id={target_table_id} '
                f'batch={batch_idx}/{len(source_batches)} candidate_links={candidate_links}'
            )
        selected_candidates = _select_match_field_candidates_global(target_table=target_table, candidate_pool=candidate_pool)
        field_matches = _format_match_field_result(target_table=target_table, selected_by_field=selected_candidates)
        selected_sources = sum((len(item.get('sources') or []) for item in field_matches))
        matched_fields = sum((1 for item in field_matches if item.get('sources')))
        logger.info(
            f'{log_prefix} Target done. target_index={target_idx}/{len(prepared_target_tables)} '
            f'table_id={target_table_id} matched_fields={matched_fields}/{target_fields_total} '
            f'selected_sources={selected_sources} failed_batches={target_failed_batches}'
        )
        matches_by_target_table.append({'target_table_id': target_table['table_id'], 'target_table_name': target_table['table_name'], 'field_matches': field_matches})
    response_body: dict[str, Any] = {'matches_by_target_table': matches_by_target_table}
    if batch_errors:
        response_body['partial'] = True
        response_body['errors'] = batch_errors
    response_body['meta'] = {
        'source_tables_total': len(prepared_source_tables),
        'target_tables_total': len(prepared_target_tables),
        'source_batch_size': effective_batch_size,
        'source_batch_max_prompt_tokens': max_prompt_tokens,
        'batches_total': total_batches,
        'batches_failed': len(batch_errors),
    }
    logger.info(
        f'{log_prefix} Request done. partial={bool(batch_errors)} '
        f'target_tables={len(prepared_target_tables)} batches_total={total_batches} '
        f'batches_success={success_batches} batches_failed={len(batch_errors)}'
    )
    return JSONResponse(content=response_body)

async def _run_match_table_fields_job(job_id: str) -> None:
    job = MATCH_TABLE_FIELDS_JOBS.get(job_id)
    if job is None:
        return
    log_prefix = _match_table_fields_log_prefix(job)
    job['status'] = 'running'
    _touch_match_table_fields_job(job)
    logger.info(f'{log_prefix} Job status -> running')
    payload = job.get('payload')
    try:
        response = await match_table_fields(payload=payload if isinstance(payload, dict) else {})
        body = response.body.decode('utf-8') if hasattr(response, 'body') else '{}'
        result = json.loads(body) if body else {}
        progress = job.get('progress', {})
        if isinstance(progress, dict) and isinstance(result, dict):
            meta = result.get('meta', {})
            if isinstance(meta, dict):
                progress['target_tables_total'] = meta.get('target_tables_total')
                progress['target_tables_done'] = meta.get('target_tables_total')
                progress['source_tables_total'] = meta.get('source_tables_total')
                progress['batches_total'] = meta.get('batches_total')
                progress['batches_failed'] = meta.get('batches_failed')
                try:
                    batches_total = int(meta.get('batches_total') or 0)
                except Exception:
                    batches_total = 0
                try:
                    batches_failed = int(meta.get('batches_failed') or 0)
                except Exception:
                    batches_failed = 0
                progress['batches_done'] = max(0, batches_total - batches_failed)
                progress['processing_time'] = meta.get('processing_time') or 0
            errors = result.get('errors')
            if isinstance(errors, list):
                progress['errors'] = errors
            progress['current_target_table_id'] = None
        job['status'] = 'completed'
        job['result'] = result
        job['error'] = None
        _touch_match_table_fields_job(job)
        await _publish_match_table_fields_job_event(job_id, 'completed')
        logger.info(f'{log_prefix} Job status -> completed')
    except asyncio.CancelledError:
        job['status'] = 'cancelled'
        job['error'] = 'Job cancelled'
        _touch_match_table_fields_job(job)
        await _publish_match_table_fields_job_event(job_id, 'cancelled', message='Job cancelled')
        logger.warning(f'{log_prefix} Job status -> cancelled')
        raise
    except HTTPException as e:
        job['status'] = 'failed'
        job['error'] = str(e.detail)
        progress = job.get('progress', {})
        progress_errors = progress.get('errors')
        if isinstance(progress_errors, list):
            progress_errors.append({'stage': 'job', 'error': str(e.detail)})
        _touch_match_table_fields_job(job)
        await _publish_match_table_fields_job_event(job_id, 'failed', message=str(e.detail))
        logger.error(f'{log_prefix} Job status -> failed: {str(e.detail)}')
    except Exception as e:
        job['status'] = 'failed'
        job['error'] = str(e)
        progress = job.get('progress', {})
        progress_errors = progress.get('errors')
        if isinstance(progress_errors, list):
            progress_errors.append({'stage': 'job', 'error': str(e)})
        _touch_match_table_fields_job(job)
        await _publish_match_table_fields_job_event(job_id, 'failed', message=str(e))
        logger.error(f'{log_prefix} Job status -> failed: {str(e)}')
    finally:
        job['payload'] = None
        _prune_match_table_fields_jobs()

@router.post('/api/match-table-fields')
async def submit_match_table_fields_job(payload: dict=Body(...)):
    """Async mode: submit a field-match job and return immediately."""
    _ensure_llm_enabled_for_extract()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='Request body must be a JSON object')
    target_tables_raw = payload.get('target_tables')
    if not isinstance(target_tables_raw, list) or not target_tables_raw:
        raise HTTPException(status_code=400, detail='target_tables must be a non-empty array')
    source_tables_raw = payload.get('selected_source_tables')
    if not isinstance(source_tables_raw, list) or not source_tables_raw:
        raise HTTPException(status_code=400, detail='selected_source_tables must be a non-empty array')
    _prune_match_table_fields_jobs()
    job_id = uuid.uuid4().hex
    now_iso = _now_iso()
    now_ts = time.time()
    job: dict[str, Any] = {
        'job_id': job_id,
        'status': 'queued',
        'created_at': now_iso,
        'updated_at': now_iso,
        'created_ts': now_ts,
        'updated_ts': now_ts,
        'payload': payload,
        'task': None,
        'error': None,
        'result': None,
        'progress': {
            'target_tables_total': len(target_tables_raw),
            'target_tables_done': 0,
            'source_tables_total': len(source_tables_raw),
            'batches_total': 0,
            'batches_done': 0,
            'batches_failed': 0,
            'current_target_table_id': None,
            'processing_time': 0,
            'errors': [],
        },
    }
    MATCH_TABLE_FIELDS_JOBS[job_id] = job
    task = asyncio.create_task(_run_match_table_fields_job(job_id))
    job['task'] = task
    _touch_match_table_fields_job(job)
    logger.info(f'[match-table-fields][job={job_id}] Job accepted and queued')
    return JSONResponse(status_code=202, content={'success': True, 'message': 'Job accepted', 'job': _serialize_match_table_fields_job(job, include_result=False)})

@router.get('/api/match-table-fields/jobs/{job_id}')
async def get_match_table_fields_job(job_id: str):
    _prune_match_table_fields_jobs()
    job = MATCH_TABLE_FIELDS_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f'Job not found: {job_id}')
    status = str(job.get('status') or '')
    if status == 'completed':
        result = job.get('result')
        if isinstance(result, dict):
            payload = dict(result)
            payload['success'] = True
            payload['status'] = 'completed'
            return JSONResponse(status_code=200, content=payload)
    if status in {'queued', 'running', 'cancelling'}:
        return JSONResponse(status_code=200, content={'success': True, 'status': status, 'job': _serialize_match_table_fields_job(job, include_result=False)})
    success = status != 'failed'
    body: dict[str, Any] = {'success': success, 'status': status, 'job': _serialize_match_table_fields_job(job, include_result=False)}
    if job.get('error'):
        body['error'] = job.get('error')
    return JSONResponse(status_code=200, content=body)

@router.delete('/api/match-table-fields/jobs/{job_id}')
async def cancel_match_table_fields_job(job_id: str):
    job = MATCH_TABLE_FIELDS_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f'Job not found: {job_id}')
    status = str(job.get('status') or '')
    if _is_terminal_job_status(status):
        return JSONResponse(status_code=200, content={'success': True, 'status': status, 'message': f'Job already {status}', 'job': _serialize_match_table_fields_job(job, include_result=False)})
    task = job.get('task')
    if isinstance(task, asyncio.Task) and task.done():
        latest_status = str(job.get('status') or '')
        if _is_terminal_job_status(latest_status):
            return JSONResponse(status_code=200, content={'success': True, 'status': latest_status, 'message': f'Job already {latest_status}', 'job': _serialize_match_table_fields_job(job, include_result=False)})
        if task.cancelled():
            job['status'] = 'cancelled'
        elif job.get('result') is not None:
            job['status'] = 'completed'
        elif task.exception() is not None:
            job['status'] = 'failed'
        else:
            job['status'] = 'failed'
        _touch_match_table_fields_job(job)
        return JSONResponse(status_code=200, content={'success': True, 'status': str(job.get('status') or ''), 'message': f"Job already finished with status={job.get('status')}", 'job': _serialize_match_table_fields_job(job, include_result=False)})
    job['status'] = 'cancelling'
    _touch_match_table_fields_job(job)
    if isinstance(task, asyncio.Task):
        task.cancel()
    return JSONResponse(status_code=200, content={'success': True, 'status': 'cancelling', 'message': 'Cancellation requested', 'job': _serialize_match_table_fields_job(job, include_result=False)})

def _split_md_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith('|'):
        row = row[1:]
    if row.endswith('|'):
        row = row[:-1]
    return [cell.strip() for cell in row.split('|')]

def _is_md_separator(line: str) -> bool:
    cells = _split_md_row(line)
    if not cells:
        return False
    for cell in cells:
        compact = cell.replace(' ', '')
        if not compact:
            return False
        if not re.fullmatch(':?-{3,}:?', compact):
            return False
    return True

def _extract_markdown_table_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines) - 1:
        if '|' not in lines[i] or '|' not in lines[i + 1]:
            i += 1
            continue
        if not _is_md_separator(lines[i + 1]):
            i += 1
            continue
        start = i
        i += 2
        while i < len(lines) and lines[i].strip() and ('|' in lines[i]):
            i += 1
        block = '\n'.join(lines[start:i]).strip()
        if block:
            blocks.append(block)
    return blocks

def _markdown_table_to_html(markdown_table: str) -> str:
    lines = [line.strip() for line in markdown_table.splitlines() if line.strip()]
    if len(lines) < 2:
        return ''
    if not _is_md_separator(lines[1]):
        return ''
    headers = _split_md_row(lines[0])
    if not headers:
        return ''
    col_count = len(headers)
    html_parts = ['<table>', '<thead><tr>']
    for header_cell in headers:
        html_parts.append(f'<th>{html.escape(header_cell)}</th>')
    html_parts.append('</tr></thead><tbody>')
    for row_line in lines[2:]:
        row_cells = _split_md_row(row_line)
        if not row_cells:
            continue
        if len(row_cells) < col_count:
            row_cells.extend([''] * (col_count - len(row_cells)))
        row_cells = row_cells[:col_count]
        html_parts.append('<tr>')
        for cell in row_cells:
            html_parts.append(f'<td>{html.escape(cell)}</td>')
        html_parts.append('</tr>')
    html_parts.append('</tbody></table>')
    return ''.join(html_parts)

def _extract_tables_from_text(text: str) -> list[str]:
    """Extract table blocks from OCR text (prefer HTML, fallback to Markdown)."""
    if not text:
        return []
    tables = re.findall('<table\\b.*?>.*?</table>', text, flags=re.IGNORECASE | re.DOTALL)
    if tables:
        return tables
    md_blocks = _extract_markdown_table_blocks(text)
    if not md_blocks:
        return []
    converted = []
    for block in md_blocks:
        html_table = _markdown_table_to_html(block)
        if html_table:
            converted.append(html_table)
    return converted

def _strip_html_tags(raw_html: str) -> str:
    return re.sub('<[^>]+>', '', raw_html or '')

def _extract_headers_from_table_html(table_html: str) -> list[str]:
    if not table_html:
        return []
    thead_match = re.search('<thead\\b.*?>.*?</thead>', table_html, flags=re.IGNORECASE | re.DOTALL)
    header_scope = thead_match.group(0) if thead_match else table_html
    first_row_match = re.search('<tr\\b.*?>.*?</tr>', header_scope, flags=re.IGNORECASE | re.DOTALL)
    if not first_row_match:
        return []
    row_html = first_row_match.group(0)
    cells = re.findall('<t[hd]\\b.*?>.*?</t[hd]>', row_html, flags=re.IGNORECASE | re.DOTALL)
    headers: list[str] = []
    for cell_html in cells:
        text = html.unescape(_strip_html_tags(cell_html))
        text = re.sub('\\s+', ' ', text).strip()
        if text:
            headers.append(text)
    return headers

def _normalize_header_token(value: str) -> str:
    return re.sub('[\\W_]+', '', (value or '').strip().lower())

def _headers_equivalent(left_headers: list[str], right_headers: list[str]) -> bool:
    left = [_normalize_header_token(h) for h in left_headers if isinstance(h, str) and h.strip()]
    right = [_normalize_header_token(h) for h in right_headers if isinstance(h, str) and h.strip()]
    if not left or not right:
        return False
    if len(left) != len(right):
        return False
    return left == right

def _first_scan_headers_from_segments(segments: list[dict]) -> list[str]:
    for seg in segments:
        raw_headers = seg.get('scan_headers')
        if not isinstance(raw_headers, list):
            continue
        cleaned = []
        for item in raw_headers:
            text = str(item).strip()
            if text:
                cleaned.append(text)
        if cleaned:
            return cleaned
    return []

def _pick_best_header_for_row_key(row_key: str, scan_headers: list[str]) -> Optional[str]:
    key_token = _normalize_header_token(row_key)
    if not key_token:
        return None
    for header in scan_headers:
        header_token = _normalize_header_token(header)
        if not header_token:
            continue
        if key_token == header_token:
            return header
    return None

def _normalize_rows_keys_by_scan_headers(rows: Any, scan_headers: list[str]) -> list[dict]:
    if not isinstance(rows, list):
        return []
    result: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        normalized_row: dict[str, Any] = {header: None for header in scan_headers}
        for raw_key, value in row.items():
            mapped_header = _pick_best_header_for_row_key(str(raw_key), scan_headers)
            if not mapped_header:
                continue
            existing = normalized_row.get(mapped_header)
            if existing is None or str(existing).strip() == '':
                normalized_row[mapped_header] = value
        result.append(normalized_row)
    return result

def _extract_table_rows_from_html(table_html: str) -> list[list[str]]:
    if not table_html:
        return []
    rows: list[list[str]] = []
    for tr_html in re.findall('<tr\\b.*?>.*?</tr>', table_html, flags=re.IGNORECASE | re.DOTALL):
        cells = re.findall('<t[hd]\\b.*?>.*?</t[hd]>', tr_html, flags=re.IGNORECASE | re.DOTALL)
        if not cells:
            continue
        row_values: list[str] = []
        for cell_html in cells:
            text = html.unescape(_strip_html_tags(cell_html))
            text = re.sub('\\s+', ' ', text).strip()
            row_values.append(text)
        if row_values:
            rows.append(row_values)
    return rows

def _row_cells_match_headers(row_cells: list[str], headers: list[str]) -> bool:
    if not headers or not row_cells:
        return False
    padded = row_cells + [''] * max(0, len(headers) - len(row_cells))
    padded = padded[:len(headers)]
    row_tokens = [_normalize_header_token(x) for x in padded]
    header_tokens = [_normalize_header_token(x) for x in headers]
    if row_tokens == header_tokens:
        return True
    hits = 0
    for idx, token in enumerate(row_tokens):
        if not token:
            continue
        if idx < len(header_tokens) and token == header_tokens[idx]:
            hits += 1
    return hits >= max(1, len(header_tokens) // 2)

def _rows_to_objects_by_headers(row_cells_list: list[list[str]], headers: list[str]) -> list[dict]:
    result: list[dict] = []
    for row_cells in row_cells_list:
        padded = row_cells + [''] * max(0, len(headers) - len(row_cells))
        padded = padded[:len(headers)]
        row_obj: dict[str, Any] = {}
        for idx, header in enumerate(headers):
            value = padded[idx].strip() if idx < len(padded) else ''
            row_obj[header] = value if value != '' else None
        result.append(row_obj)
    return result

def _preview_table_first_row_cells(table_html: str) -> list[str]:
    rows = _extract_table_rows_from_html(table_html)
    if not rows:
        return []
    return rows[0]

def _collect_table_info_from_scan_segments(segments: list[dict]) -> Optional[dict]:
    headers = _first_scan_headers_from_segments(segments)
    collected_rows: list[list[str]] = []
    for seg in segments:
        table_html = seg.get('table_html')
        if not isinstance(table_html, str) or not table_html.strip():
            continue
        if not headers:
            headers = _extract_headers_from_table_html(table_html)
        for row_cells in _extract_table_rows_from_html(table_html):
            if headers and _row_cells_match_headers(row_cells, headers):
                continue
            collected_rows.append(row_cells)
    if not headers and not collected_rows:
        return None
    if not headers:
        return {
            'table_name': None,
            'headers': [],
            'rows': [],
            'row_count': 0,
            'summary': f'Merged from {len(segments)} segments',
        }
    rows = _rows_to_objects_by_headers(collected_rows, headers)
    return {'table_name': None, 'headers': headers, 'rows': rows, 'row_count': len(rows), 'summary': f'Merged from {len(segments)} segments'}

def _enforce_scan_headers_on_table_info(parsed: Optional[dict], scan_headers: list[str]) -> Optional[dict]:
    if not isinstance(parsed, dict):
        return parsed
    if not scan_headers:
        return parsed
    normalized = dict(parsed)
    normalized['headers'] = scan_headers
    rows = normalized.get('rows')
    normalized_rows = _normalize_rows_keys_by_scan_headers(rows, scan_headers)
    if isinstance(rows, list):
        # Final output must strictly follow scan-derived headers only.
        normalized['rows'] = normalized_rows
        normalized['row_count'] = len(normalized_rows)
    return normalized

def _strip_code_fences(s: str) -> str:
    """Strip surrounding ```json ... ``` code fences."""
    if not s:
        return s
    s = s.strip()
    if s.startswith('```'):
        s = re.sub('^```[a-zA-Z0-9_-]*\\s*', '', s)
        s = re.sub('\\s*```$', '', s)
    return s.strip()

def _safe_json_loads(maybe_json: str):
    """Best-effort JSON parsing for LLM output (supports fenced/wrapped content)."""
    if not maybe_json:
        raise JSONDecodeError('Empty', '', 0)
    s = _strip_code_fences(maybe_json)
    try:
        return json.loads(s)
    except Exception:
        pass
    m_obj = re.search('\\{.*\\}', s, flags=re.DOTALL)
    if m_obj:
        return json.loads(m_obj.group(0))
    m_arr = re.search('\\[.*\\]', s, flags=re.DOTALL)
    if m_arr:
        return json.loads(m_arr.group(0))
    raise JSONDecodeError('No JSON found', s, 0)

def _try_parse_llm_json(content: str, *, context: str):
    """Parse JSON from LLM output; return None instead of raising on malformed output."""
    try:
        return _safe_json_loads(content)
    except JSONDecodeError as e:
        logger.warning(f'LLM JSON parse failed ({context}): {str(e)}')
        return None
    except Exception as e:
        logger.warning(f'Unexpected LLM JSON parse error ({context}): {str(e)}')
        return None

def _to_bool(value, default: bool=False) -> bool:
    """Convert common LLM boolean-like values to bool with a safe default."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {'true', '1', 'yes', 'y'}:
            return True
        if normalized in {'false', '0', 'no', 'n', ''}:
            return False
    return default

def _schema_field_names(schema: dict) -> list[str]:
    fields = schema.get('fields', [])
    result = []
    seen = set()
    for f in fields:
        if not isinstance(f, dict):
            continue
        name = f.get('field_name')
        if not name or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return result

def _normalize_extracted_rows(extracted, allowed_fields: list[str]) -> list[dict]:
    """

    Normalize LLM output to list[dict] and keep only schema fields.

    Supports:

    - [{...}, {...}]

    - {...}

    - {"data": [{...}]}

    """
    rows = extracted
    if isinstance(rows, dict) and isinstance(rows.get('data'), list):
        rows = rows.get('data')
    elif isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return []
    normalized = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = {}
        for field_name in allowed_fields:
            value = row.get(field_name)
            if isinstance(value, str):
                value = value.strip()
                if value == '':
                    value = None
            item[field_name] = value
        normalized.append(item)
    return normalized

def _all_values_null(extracted, allowed_fields: set[str]) -> bool:
    """
    Determine whether extraction result has no effective data.
    - For list: all rows have no effective values -> True
    - For dict: all configured fields have no effective values -> True
    """
    if extracted is None:
        return True
    if isinstance(extracted, list):
        if not extracted:
            return True
        for row in extracted:
            if not isinstance(row, dict):
                continue
            for k in allowed_fields:
                v = row.get(k)
                if v is not None and str(v).strip() != '':
                    return False
        return True
    if isinstance(extracted, dict):
        for k in allowed_fields:
            v = extracted.get(k)
            if v is not None and str(v).strip() != '':
                return False
        return True
    return True

def _build_same_table_merge_prompt(prev_table_html: str, cur_table_html: str) -> list[dict]:
    """Build messages to decide whether two table segments are continuation pages."""
    system = 'You are a document analysis assistant.\nTask: decide whether two HTML tables belong to the same logical table across pages.\nFocus on headers, column semantics, and continuation patterns.\nOutput JSON only: {"same_table": true|false}.'
    user = {'previous_table_html': prev_table_html, 'current_table_html': cur_table_html}
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

async def _is_same_table_by_llm(prev_table_html: str, cur_table_html: str, *, context: str) -> bool:
    content = await _call_llm(_build_same_table_merge_prompt(prev_table_html, cur_table_html))
    decision = _try_parse_llm_json(content, context=context)
    if isinstance(decision, list):
        decision = decision[0] if decision else {}
    if isinstance(decision, dict):
        return _to_bool(decision.get('same_table'), default=False)
    return False

def _build_collect_merged_table_info_prompt(table_segments_html: list[str]) -> list[dict]:
    """Build messages to collect merged table information from continuation segments."""
    system = 'You are a table extraction assistant.\nTask: merge continuation table segments and output one merged table JSON.\nOutput keys:\n1) table_name: string or null\n2) headers: array of strings\n3) rows: array of objects (use header names as keys)\n4) row_count: integer\n5) summary: short string or null\nRules:\n- Segments may come from multiple pages of the same table.\n- Remove duplicated header rows in continuation pages.\n- Keep original values; do not invent values.\n- Do not add, rename, normalize, translate, or supplement headers.\n- Row object keys must use only headers present in the table HTML; do not output extra fields.\n- Output valid JSON only, no markdown/code fences.'
    user = {'table_segments_html': table_segments_html}
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

def _normalize_headers_from_table_info(info: dict) -> list[str]:
    headers = info.get('headers') if isinstance(info, dict) else None
    if not isinstance(headers, list):
        return []
    result = []
    for h in headers:
        if h is None:
            continue
        text = str(h).strip()
        if text:
            result.append(text)
    return result

def _normalize_rows_from_table_info(info: dict) -> list[dict]:
    rows = info.get('rows') if isinstance(info, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]

def _looks_like_header_row(row: dict, headers: list[str]) -> bool:
    if not isinstance(row, dict) or not headers:
        return False
    header_set = {h.strip().lower() for h in headers if isinstance(h, str) and h.strip()}
    if not header_set:
        return False
    values = []
    for v in row.values():
        if v is None:
            continue
        text = str(v).strip().lower()
        if text:
            values.append(text)
    if not values:
        return False
    hits = sum((1 for v in values if v in header_set))
    return hits >= max(1, len(header_set) // 2)

def _merge_segment_table_infos(segment_infos: list[dict]) -> Optional[dict]:
    if not segment_infos:
        return None
    table_name = None
    headers: list[str] = []
    rows: list[dict] = []
    summary = None
    for info in segment_infos:
        if not isinstance(info, dict):
            continue
        if table_name is None:
            raw_name = info.get('table_name')
            if isinstance(raw_name, str) and raw_name.strip():
                table_name = raw_name.strip()
        if summary is None:
            raw_summary = info.get('summary')
            if isinstance(raw_summary, str) and raw_summary.strip():
                summary = raw_summary.strip()
        seg_headers = _normalize_headers_from_table_info(info)
        if not headers and seg_headers:
            headers = seg_headers
        seg_rows = _normalize_rows_from_table_info(info)
        for row in seg_rows:
            if _looks_like_header_row(row, headers or seg_headers):
                continue
            rows.append(row)
    if table_name is None and headers:
        table_name = ' / '.join(headers[:3])
    if summary is None:
        summary = f'Merged from {len(segment_infos)} segments'
    return {'table_name': table_name, 'headers': headers, 'rows': rows, 'row_count': len(rows), 'summary': summary}

async def _collect_and_merge_by_segments(segments: list[dict], table_no: int, errors: list[dict]) -> Optional[dict]:
    segment_infos: list[dict] = []
    for seg_idx, seg in enumerate(segments, start=1):
        try:
            msg = _build_collect_table_info_prompt(seg['table_html'])
            content = await _call_llm(msg)
            parsed = _try_parse_llm_json(content, context=f'collect_segment table={table_no} segment={seg_idx}')
            if isinstance(parsed, dict):
                segment_infos.append(parsed)
        except Exception as e:
            errors.append({'table_no': table_no, 'page': seg.get('page'), 'stage': 'collect_segment', 'error': str(e)})
    return _merge_segment_table_infos(segment_infos)

def _build_collect_table_info_prompt(table_html: str) -> list[dict]:
    """Build messages to collect one table's full information without schema constraints."""
    system = 'You are a table extraction assistant.\nTask: analyze one HTML table and output JSON only.\nOutput keys:\n1) table_name: string or null\n2) headers: array of strings\n3) rows: array of objects (prefer header names as keys)\n4) row_count: integer\n5) summary: short string or null\nRules:\n- Keep original values.\n- Do not invent rows or values.\n- Do not add, rename, normalize, translate, or supplement headers.\n- Row object keys must use only headers present in the table HTML; do not output extra fields.\n- Output valid JSON only, no markdown/code fences.'
    user = {'table_html': table_html}
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

def _build_extract_prompt(schema: dict, table_html: str) -> list[dict]:
    """Build messages to extract structured rows from one HTML table."""
    system = 'You are a structured data extraction assistant.\nTask: extract all data rows from the given HTML table according to schema fields.\n\nRules:\n1) Output a JSON array; each element is one row object.\n2) Keep only field_name keys defined in schema.fields.\n3) If a field is missing in a row, set it to null.\n4) Do not merge rows and do not drop rows.\n5) Output JSON only, no explanations.'
    user = {'schema': schema, 'table_html': table_html}
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

def _build_same_table_prompt(schema: dict, prev_table_html: str, cur_table_html: str) -> list[dict]:
    """Build messages to decide whether two HTML tables are continuation pages."""
    system = 'You are a document analysis assistant.\nTask: decide whether two HTML tables belong to the same logical table across pages.\nOutput JSON only: {"same_table": true|false}.'
    user = {'schema': schema, 'previous_table_html': prev_table_html, 'current_table_html': cur_table_html}
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

async def _call_llm(messages: list[dict], timeout_s: Optional[float]=None) -> str:
    """Call OpenAI-compatible chat completions endpoint."""
    missing = _llm_config_missing_fields()
    if missing:
        raise RuntimeError(f"LLM config missing: {', '.join(missing)}")
    request_timeout = _llm_timeout_seconds() if timeout_s is None else max(5.0, float(timeout_s))
    max_retries = _llm_retries()
    retry_backoff_s = _llm_retry_backoff_seconds()
    headers = {'Authorization': f'Bearer {settings.llm_api_key}', 'api-key': settings.llm_api_key, 'Content-Type': 'application/json'}
    payload = {'model': settings.llm_model, 'messages': messages, 'temperature': 0}
    url = _llm_api_url()
    last_error: Optional[Exception] = None
    async with httpx.AsyncClient(timeout=request_timeout, follow_redirects=True) as client:
        for attempt in range(max_retries + 1):
            try:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code == 404 and not url.lower().endswith('/chat/completions'):
                    fallback_url = f"{url.rstrip('/')}/chat/completions"
                    resp = await client.post(fallback_url, headers=headers, json=payload)
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError as e:
                    preview = (resp.text or '')[:300]
                    raise RuntimeError(f'LLM response is not valid JSON: {preview}') from e
                break
            except httpx.HTTPError as e:
                last_error = e
                detail = ''
                status_code = None
                if isinstance(e, httpx.HTTPStatusError) and e.response is not None:
                    status_code = e.response.status_code
                    detail = (e.response.text or '')[:500]
                err_type = type(e).__name__
                err_text = str(e).strip() or repr(e)
                is_retryable = _is_retryable_llm_error(e)
                can_retry = is_retryable and attempt < max_retries
                if can_retry:
                    wait_s = retry_backoff_s * (2 ** attempt)
                    logger.warning(f'LLM request retry {attempt + 1}/{max_retries} after {err_type} status={status_code} wait={wait_s:.2f}s')
                    await asyncio.sleep(wait_s)
                    continue
                status_msg = f' status={status_code}' if status_code is not None else ''
                raise RuntimeError(f'LLM request failed [{err_type}]{status_msg}: {err_text} {detail}'.strip()) from e
        else:
            data = None
    if data is None:
        if last_error is not None:
            raise RuntimeError(f'LLM request failed after retries: {type(last_error).__name__}: {str(last_error).strip() or repr(last_error)}') from last_error
        raise RuntimeError('LLM request failed: unknown error')
    try:
        return data['choices'][0]['message']['content']
    except Exception:
        return json.dumps(data, ensure_ascii=False)
