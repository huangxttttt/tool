import os
import shutil
import subprocess
from pathlib import Path

from app.core.config import settings


COMMON_SOFFICE_PATHS = [
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
]


def _resolve_soffice_path() -> str:
    configured = (settings.soffice_path or "").strip()
    if configured:
        if os.path.exists(configured):
            return configured
        raise RuntimeError(f"Configured soffice_path does not exist: {configured}")

    from_path = shutil.which("soffice")
    if from_path:
        return from_path

    for candidate in COMMON_SOFFICE_PATHS:
        if os.path.exists(candidate):
            return candidate

    raise RuntimeError(
        "LibreOffice soffice is required for .doc conversion but was not found. "
        "Set soffice_path in .env or install LibreOffice."
    )


def convert_doc_to_docx(input_path: str) -> str:
    source = Path(input_path)
    if source.suffix.lower() != ".doc":
        return input_path

    soffice = _resolve_soffice_path()
    output_dir = str(source.parent)
    target_path = source.with_suffix(".docx")

    if target_path.exists():
        target_path.unlink()

    cmd = [
        soffice,
        "--headless",
        "--convert-to",
        "docx",
        "--outdir",
        output_dir,
        str(source),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        detail = stderr or stdout or f"exit code {result.returncode}"
        raise RuntimeError(f"Failed to convert .doc to .docx: {detail}")

    if not target_path.exists():
        raise RuntimeError("Failed to convert .doc to .docx: output file was not created")

    return str(target_path)
