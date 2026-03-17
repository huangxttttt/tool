# OCR Module Split Plan

## Goal
Reduce `ocr.py` size and coupling while keeping existing API paths and behavior stable.

## Current Status (2026-03-06)
- `match-table-fields` pure logic has been extracted to:
  - `app/tool/ocr/match_fields_logic.py`
- `app/tool/ocr/ocr.py` keeps:
  - router declarations
  - endpoint orchestration
  - shared OCR/LLM/runtime helpers

## Target Structure
Keep the current directory and split by domain responsibilities:

1. `ocr.py`
- Keep only `router` and endpoint wiring.
- Minimize to orchestration + dependency composition.

2. `scan_client.py`
- `_scan_api_url`, `_scan_file_via_api`, `_scan_pages_via_api`, retry/backoff policy.

3. `llm_client.py`
- `_llm_api_url`, `_call_llm`, JSON parsing helpers, llm timeout/retry config.

4. `extract_tables.py`
- markdown/html table block extraction and table/header/row normalization.

5. `extract_all_tables_jobs.py`
- in-memory job store, serialization, status transitions, cancel/get polling, Redis publish.

6. `extract_schema.py`
- schema-based extraction prompts and row normalization.

7. `match_fields_logic.py` (already done)
- prompt generation, candidate collection/merge, global dedupe assignment, output formatting.

8. `config_runtime.py`
- `_ocr_pdf_dpi`, `_ocr_page_concurrency`, `_ocr_scan_timeout_seconds`, and other runtime tunables.

## Recommended Split Order
1. `llm_client.py`
- Highest reuse; required by `/api/extract`, `/api/extract-all-tables`, `/api/match-table-fields`.

2. `scan_client.py`
- Isolate OCR scan behavior and retries.

3. `extract_tables.py`
- Move large parsing helpers (`_extract_tables_from_text` and downstream transforms).

4. `extract_all_tables_jobs.py`
- Move job state machine + Redis event publishing.

5. `extract_schema.py`
- Move schema extraction flow helpers.

6. Final pass on `ocr.py`
- Keep only endpoints + imports.

## Refactor Rules
- Preserve existing API routes and payload format.
- Do not rename public endpoints.
- Keep helper function names stable where possible to reduce diff risk.
- After each phase run:
  - `python -m py_compile app/tool/ocr/*.py`
  - endpoint smoke checks (`/ocr/health`, `/ocr/api/match-table-fields`).

## Notes
- `main.py` currently imports `app.tool.ocr.ocr` only; keep this import path unchanged during split.
- Prefer moving pure logic first, then side-effect heavy code (Redis, async jobs).
