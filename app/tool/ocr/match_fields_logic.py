import json
import re
from typing import Any

from app.core.logger import logger


def _match_normalize_key(value: str) -> str:
    return re.sub(r'\s+', '', value.strip()).lower()


def _match_extract_candidate_fields(headers: list[Any], sample_rows: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for header in headers:
        if not isinstance(header, str):
            continue
        text = header.strip()
        if not text:
            continue
        key = _match_normalize_key(text)
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    for row in sample_rows:
        if not isinstance(row, dict):
            continue
        for key_name in row.keys():
            if not isinstance(key_name, str):
                continue
            text = key_name.strip()
            if not text:
                continue
            key = _match_normalize_key(text)
            if key in seen:
                continue
            seen.add(key)
            result.append(text)
    return result


MATCH_TABLE_FIELDS_SYSTEM_PROMPT = """You are a schema field matching assistant.
Task: For ONE target table, match each target field to source table fields.

Rules:
1) A target field can match multiple source tables.
2) Within this target table, each (table_uuid, source_field) pair can appear at most once across all target fields.
3) Only choose source_field from source_tables.available_fields.
4) Do not invent table_uuid or field names.
5) Return one field_matches item for every target field.
6) If a target field has no match, return sources as [].
7) Optional: include per-source numeric score in [0,1] as "score".
8) Output JSON only.

Output schema:
{
  "field_matches": [
    {
      "target_field_id": "string",
      "target_field_name": "string",
      "sources": [
        {"table_uuid": "string", "source_field": "string", "score": 0.0}
      ]
    }
  ]
}
"""


def _build_match_table_fields_prompt(target_table: dict[str, Any], source_tables: list[dict[str, Any]]) -> list[dict]:
    user = {'target_table': target_table, 'source_tables': source_tables}
    return [
        {'role': 'system', 'content': MATCH_TABLE_FIELDS_SYSTEM_PROMPT},
        {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)},
    ]


def _estimate_token_count(text: str) -> int:
    if not isinstance(text, str) or not text:
        return 0
    # Rough estimate for GPT-style tokenization.
    return max(1, (len(text) + 3) // 4)


def _estimate_json_token_count(value: Any) -> int:
    try:
        text = json.dumps(value, ensure_ascii=False)
    except Exception:
        text = str(value)
    return _estimate_token_count(text)


def _extract_raw_match_field_items(parsed: Any) -> list[Any]:
    if isinstance(parsed, dict):
        if isinstance(parsed.get('field_matches'), list):
            return parsed.get('field_matches')
        if isinstance(parsed.get('matches'), list):
            return parsed.get('matches')
    if isinstance(parsed, list):
        return parsed
    return []


def _extract_match_source_score(source_item: dict[str, Any], rank_idx: int) -> float:
    for key in ('score', 'confidence', 'match_score', 'relevance'):
        raw = source_item.get(key)
        if isinstance(raw, (int, float)):
            value = float(raw)
            if value > 1.0 and value <= 100.0:
                value = value / 100.0
            return max(0.0, min(1.0, value))
        if isinstance(raw, str):
            try:
                value = float(raw.strip())
            except Exception:
                continue
            if value > 1.0 and value <= 100.0:
                value = value / 100.0
            return max(0.0, min(1.0, value))
    return max(0.01, 1.0 - (rank_idx * 0.02))


def _collect_match_field_candidates(
    parsed: Any,
    target_table: dict[str, Any],
    source_fields_by_uuid: dict[str, list[str]],
) -> dict[str, list[dict[str, Any]]]:
    target_fields = target_table['fields']
    target_by_id = {field['field_id']: field for field in target_fields}
    target_id_by_name = {_match_normalize_key(field['field_name']): field['field_id'] for field in target_fields}
    canonical_source_fields = {
        table_uuid: {_match_normalize_key(field_name): field_name for field_name in field_names}
        for table_uuid, field_names in source_fields_by_uuid.items()
    }
    per_field_by_source_key: dict[str, dict[str, dict[str, Any]]] = {field['field_id']: {} for field in target_fields}
    for item in _extract_raw_match_field_items(parsed):
        if not isinstance(item, dict):
            continue
        target_field_id = item.get('target_field_id')
        if not isinstance(target_field_id, str) or target_field_id not in target_by_id:
            target_field_name = item.get('target_field_name')
            if isinstance(target_field_name, str):
                target_field_id = target_id_by_name.get(_match_normalize_key(target_field_name))
        if not isinstance(target_field_id, str) or target_field_id not in target_by_id:
            continue
        raw_sources = item.get('sources')
        if isinstance(raw_sources, dict):
            raw_sources = [raw_sources]
        if not isinstance(raw_sources, list):
            continue
        for rank_idx, source_item in enumerate(raw_sources):
            if not isinstance(source_item, dict):
                continue
            table_uuid = source_item.get('table_uuid')
            source_field = source_item.get('source_field')
            if not isinstance(table_uuid, str) or not table_uuid.strip():
                continue
            if not isinstance(source_field, str) or not source_field.strip():
                continue
            table_uuid = table_uuid.strip()
            if table_uuid not in source_fields_by_uuid:
                continue
            canonical_field = canonical_source_fields[table_uuid].get(_match_normalize_key(source_field))
            if not canonical_field:
                continue
            score = _extract_match_source_score(source_item, rank_idx)
            source_key = f'{table_uuid}\n{_match_normalize_key(canonical_field)}'
            prev = per_field_by_source_key[target_field_id].get(source_key)
            if prev is None or score > float(prev.get('score', 0.0)):
                per_field_by_source_key[target_field_id][source_key] = {
                    'table_uuid': table_uuid,
                    'source_field': canonical_field,
                    'score': score,
                }
    return {field_id: list(by_key.values()) for field_id, by_key in per_field_by_source_key.items()}


def _merge_match_field_candidates(
    target_table: dict[str, Any],
    base_candidates: dict[str, list[dict[str, Any]]],
    incoming_candidates: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    field_ids = [field['field_id'] for field in target_table['fields']]
    merged_by_field_source_key: dict[str, dict[str, dict[str, Any]]] = {field_id: {} for field_id in field_ids}
    for field_id in field_ids:
        for source_item in base_candidates.get(field_id, []):
            if not isinstance(source_item, dict):
                continue
            table_uuid = source_item.get('table_uuid')
            source_field = source_item.get('source_field')
            score = source_item.get('score')
            if not isinstance(table_uuid, str) or not table_uuid.strip():
                continue
            if not isinstance(source_field, str) or not source_field.strip():
                continue
            if not isinstance(score, (int, float)):
                score = 0.0
            table_uuid = table_uuid.strip()
            source_field = source_field.strip()
            source_key = f'{table_uuid}\n{_match_normalize_key(source_field)}'
            merged_by_field_source_key[field_id][source_key] = {
                'table_uuid': table_uuid,
                'source_field': source_field.strip(),
                'score': float(score),
            }
        for source_item in incoming_candidates.get(field_id, []):
            if not isinstance(source_item, dict):
                continue
            table_uuid = source_item.get('table_uuid')
            source_field = source_item.get('source_field')
            score = source_item.get('score')
            if not isinstance(table_uuid, str) or not table_uuid.strip():
                continue
            if not isinstance(source_field, str) or not source_field.strip():
                continue
            if not isinstance(score, (int, float)):
                score = 0.0
            table_uuid = table_uuid.strip()
            source_field = source_field.strip()
            source_key = f'{table_uuid}\n{_match_normalize_key(source_field)}'
            prev = merged_by_field_source_key[field_id].get(source_key)
            if prev is None or float(score) > float(prev.get('score', 0.0)):
                merged_by_field_source_key[field_id][source_key] = {
                    'table_uuid': table_uuid,
                    'source_field': source_field,
                    'score': float(score),
                }
    return {field_id: list(by_key.values()) for field_id, by_key in merged_by_field_source_key.items()}


def _select_match_field_candidates_global(
    target_table: dict[str, Any],
    candidate_pool: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    field_ids = [field['field_id'] for field in target_table['fields']]
    field_order = {field_id: idx for idx, field_id in enumerate(field_ids)}
    selected_by_field: dict[str, list[dict[str, Any]]] = {field_id: [] for field_id in field_ids}
    flattened: list[dict[str, Any]] = []
    for field_id in field_ids:
        for source_item in candidate_pool.get(field_id, []):
            if not isinstance(source_item, dict):
                continue
            table_uuid = source_item.get('table_uuid')
            source_field = source_item.get('source_field')
            score = source_item.get('score')
            if not isinstance(table_uuid, str) or not table_uuid.strip():
                continue
            if not isinstance(source_field, str) or not source_field.strip():
                continue
            if not isinstance(score, (int, float)):
                score = 0.0
            flattened.append({
                'target_field_id': field_id,
                'table_uuid': table_uuid.strip(),
                'source_field': source_field.strip(),
                'score': float(score),
            })
    flattened.sort(key=lambda item: (-float(item.get('score', 0.0)), field_order[item['target_field_id']], item['table_uuid'], item['source_field']))
    used_source_keys: set[str] = set()
    for item in flattened:
        source_key = f"{item['table_uuid']}\n{_match_normalize_key(item['source_field'])}"
        if source_key in used_source_keys:
            continue
        selected_by_field[item['target_field_id']].append({
            'table_uuid': item['table_uuid'],
            'source_field': item['source_field'],
            'score': float(item.get('score', 0.0)),
        })
        used_source_keys.add(source_key)
    for field_id in field_ids:
        selected_by_field[field_id].sort(key=lambda item: (-float(item.get('score', 0.0)), item['table_uuid']))
    return selected_by_field


def _format_match_field_result(
    target_table: dict[str, Any],
    selected_by_field: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for field in target_table['fields']:
        field_id = field['field_id']
        sources = selected_by_field.get(field_id, [])
        result.append({
            'target_field_id': field_id,
            'target_field_name': field['field_name'],
            'sources': [
                {'table_uuid': str(item['table_uuid']), 'source_field': str(item['source_field'])}
                for item in sources
            ],
        })
    return result


def _estimate_match_source_table_prompt_tokens(source_table: dict[str, Any]) -> int:
    compact = {
        'table_uuid': source_table.get('table_uuid'),
        'available_fields': source_table.get('available_fields', []),
        'sample_rows': source_table.get('sample_rows', []),
    }
    return _estimate_json_token_count(compact) + 32


def _split_source_tables_into_batches(
    target_table: dict[str, Any],
    source_tables: list[dict[str, Any]],
    batch_size: int,
    max_prompt_tokens: int,
) -> list[list[dict[str, Any]]]:
    if not source_tables:
        return []
    safe_batch_size = max(1, int(batch_size))
    safe_max_prompt_tokens = max(1000, int(max_prompt_tokens))
    base_prompt_tokens = (
        _estimate_token_count(MATCH_TABLE_FIELDS_SYSTEM_PROMPT)
        + _estimate_json_token_count({'target_table': target_table})
        + 200
    )
    batches: list[list[dict[str, Any]]] = []
    current_batch: list[dict[str, Any]] = []
    current_tokens = base_prompt_tokens
    for source_table in source_tables:
        source_tokens = _estimate_match_source_table_prompt_tokens(source_table)
        if not current_batch and (current_tokens + source_tokens > safe_max_prompt_tokens):
            logger.warning(
                f"[match-table-fields] single source table exceeds token cap "
                f"table_uuid={source_table.get('table_uuid')} estimated_tokens={current_tokens + source_tokens} "
                f"cap={safe_max_prompt_tokens}"
            )
        exceeds_count = bool(current_batch) and len(current_batch) >= safe_batch_size
        exceeds_tokens = bool(current_batch) and (current_tokens + source_tokens > safe_max_prompt_tokens)
        if exceeds_count or exceeds_tokens:
            batches.append(current_batch)
            current_batch = []
            current_tokens = base_prompt_tokens
        current_batch.append(source_table)
        current_tokens += source_tokens
    if current_batch:
        batches.append(current_batch)
    return batches


def _estimate_match_prompt_tokens(target_table: dict[str, Any], source_tables: list[dict[str, Any]]) -> int:
    return (
        _estimate_token_count(MATCH_TABLE_FIELDS_SYSTEM_PROMPT)
        + _estimate_json_token_count({'target_table': target_table, 'source_tables': source_tables})
        + 200
    )
