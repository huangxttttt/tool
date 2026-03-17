# app/tool/kb_creation/ocr.py
import os
import re
import time
from uuid import uuid4

import httpx

from app.core.config import settings


class OCRClient:
    def __init__(self, base_url: str, download_dir: str = "./ocr_output", timeout: int = 120):
        self.base_url = base_url.rstrip("/")
        self.scan_url = self._build_scan_url(self.base_url)
        self.download_dir = download_dir
        self.timeout = timeout
        self.retries = self._ocr_scan_retries()
        self.retry_backoff_seconds = self._ocr_scan_retry_backoff_seconds()
        os.makedirs(self.download_dir, exist_ok=True)

    def _build_scan_url(self, base_url: str) -> str:
        normalized = (base_url or "").strip().rstrip("/")
        lowered = normalized.lower()
        if (
            lowered.endswith("/api/v1/ocr/scan")
            or lowered.endswith("/testapi/ocrscan")
            or lowered.endswith("/ocrscan")
        ):
            return f"{normalized}/"
        return f"{normalized}/api/v1/ocr/scan"

    def _ocr_scan_retries(self) -> int:
        try:
            retries = int(getattr(settings, "ocr_scan_retries", 1))
        except Exception:
            retries = 1
        return max(0, min(5, retries))

    def _ocr_scan_retry_backoff_seconds(self) -> float:
        try:
            backoff_s = float(getattr(settings, "ocr_scan_retry_backoff_seconds", 1.0))
        except Exception:
            backoff_s = 1.0
        return max(0.1, min(10.0, backoff_s))

    def _build_output_path(self, original_filename: str) -> str:
        stem = os.path.splitext(os.path.basename(original_filename or "ocr_output"))[0]
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "ocr_output"
        unique = uuid4().hex[:8]
        return os.path.join(self.download_dir, f"{safe_stem}_{unique}.txt")

    def _normalize_text(self, payload: dict) -> str:
        if not isinstance(payload, dict):
            raise RuntimeError(f"Scan API response should be JSON object, got: {type(payload).__name__}")
        if "text" not in payload:
            raise RuntimeError(f"Scan API response missing 'text': {payload}")

        text = payload["text"]
        if isinstance(text, list):
            return "\n".join("" if item is None else str(item) for item in text)
        return "" if text is None else str(text)

    def _is_retryable_scan_error(self, error: httpx.HTTPError) -> bool:
        if isinstance(error, httpx.HTTPStatusError):
            status_code = error.response.status_code if error.response is not None else None
            return status_code in {408, 429, 500, 502, 503, 504}
        return isinstance(
            error,
            (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.ReadError,
                httpx.WriteError,
                httpx.PoolTimeout,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
            ),
        )

    def run_ocr(self, original_filename: str, file_bytes: bytes) -> str:
        print(f"[OCR] Start OCR for: {original_filename}")
        files = {
            "file": (
                original_filename or "upload.bin",
                file_bytes,
                "application/octet-stream",
            )
        }
        headers = {"Accept": "application/json"}

        last_error: Exception | None = None
        with httpx.Client(timeout=max(5.0, float(self.timeout)), follow_redirects=True) as client:
            for attempt in range(self.retries + 1):
                try:
                    resp = client.post(self.scan_url, files=files, headers=headers)
                    resp.raise_for_status()
                    try:
                        payload = resp.json()
                    except ValueError as e:
                        preview = (resp.text or "")[:200]
                        raise RuntimeError(f"Scan API response is not valid JSON: {preview}") from e
                    text = self._normalize_text(payload)
                    txt_path = self._build_output_path(original_filename)
                    with open(txt_path, "w", encoding="utf-8") as f:
                        f.write(text)

                    print(f"[OCR] TXT saved to: {txt_path}")
                    return txt_path
                except httpx.HTTPError as e:
                    last_error = e
                    status_code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) and e.response is not None else None
                    detail = (e.response.text or "")[:500] if isinstance(e, httpx.HTTPStatusError) and e.response is not None else ""
                    err_type = type(e).__name__
                    err_text = str(e).strip() or repr(e)
                    can_retry = self._is_retryable_scan_error(e) and attempt < self.retries
                    if can_retry:
                        wait_s = self.retry_backoff_seconds * (2 ** attempt)
                        print(
                            f"[OCR] Retry {attempt + 1}/{self.retries} for {original_filename} "
                            f"after {err_type} status={status_code} wait={wait_s:.2f}s"
                        )
                        time.sleep(wait_s)
                        continue

                    status_msg = f" status={status_code}" if status_code is not None else ""
                    raise RuntimeError(
                        f"Scan API request failed [{err_type}]{status_msg}: {err_text} {detail}".strip()
                    ) from e

        raise RuntimeError(
            f"Scan API request failed after retries: {type(last_error).__name__}: "
            f"{str(last_error).strip() or repr(last_error)}"
        )
