from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from PIL import Image

from app.tool.ocr.ocr import (
    _convert_pdf_to_images,
    _ocr_pdf_dpi,
    _scan_file_via_paddleocr_sync,
)


def _image_to_png_bytes(image: Image.Image) -> bytes:
    import io

    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


async def _scan_path(path: Path, page: int) -> dict:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        images = await asyncio.to_thread(_convert_pdf_to_images, str(path), _ocr_pdf_dpi())
        if not images:
            raise RuntimeError("PDF has no pages")
        page_index = max(0, page - 1)
        if page_index >= len(images):
            raise RuntimeError(f"Page out of range: page={page}, total_pages={len(images)}")
        image = images[page_index]
        file_bytes = await asyncio.to_thread(_image_to_png_bytes, image)
        filename = f"{path.stem}_page_{page}.png"
        text = await asyncio.to_thread(_scan_file_via_paddleocr_sync, filename, file_bytes)
        return {
            "input": str(path),
            "kind": "pdf",
            "page": page,
            "dpi": _ocr_pdf_dpi(),
            "text": text,
        }
    file_bytes = path.read_bytes()
    text = await asyncio.to_thread(_scan_file_via_paddleocr_sync, path.name, file_bytes)
    return {
        "input": str(path),
        "kind": "image",
        "text": text,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Debug PaddleOCR scan output for one image or one PDF page.")
    parser.add_argument("input", help="Image or PDF path")
    parser.add_argument("--page", type=int, default=1, help="1-based PDF page number")
    parser.add_argument("--output", help="Optional output file path")
    args = parser.parse_args()

    target = Path(args.input).expanduser().resolve()
    if not target.exists():
        raise SystemExit(f"Input not found: {target}")

    result = asyncio.run(_scan_path(target, args.page))
    payload = json.dumps(result, ensure_ascii=False, indent=2)

    if args.output:
        output_path = Path(args.output).expanduser().resolve()
        output_path.write_text(payload, encoding="utf-8")
        print(f"written: {output_path}")
        return
    print(payload)


if __name__ == "__main__":
    main()
