"""已落库 trace 的只读适配器。页面只认识这一种形状，加模式只注册适配器。"""
from __future__ import annotations
from agent.types.observability import ObservabilityConfig

import json
from pathlib import Path
from typing import Mapping

from agent.types.perception.trace import perception_summary

from ..storage.sqlite.catalog import CatalogError, open_readonly
from ..storage.sqlite.perception_trace_store import SUMMARY_COLUMNS
from .memory_trace_queries import read_traces, TRACE_COLUMNS, TRACE_GROUPS, status_options
from .trace_contract import COMMON_TRACE_COLUMNS
from ..storage.sqlite.catalog_metadata import field_description

_PERCEPTION_NOTE = "列表展示质量摘要与 API 真实用量；构建、调用及完整输入保存在同一条轨迹中，点击详情后按需读取。"



def list_modules() -> dict:
    return {
        "modules": [
            {
                "module": spec["module"],
                "label": spec["label"],
                "persisted": spec["persisted"],
                "note": spec["note"],
            }
            for spec in _MODULES
        ]
    }


def list_traces(
    databases: Mapping[str, Path],
    module: str,
    *,
    session_id: str | None,
    limit: int,
    offset: int,
    filters: Mapping[str, object] | None = None,
    config: ObservabilityConfig | None = None,
) -> dict:
    config = config or ObservabilityConfig()
    spec = next((item for item in _MODULES if item["module"] == module), None)
    if spec is None:
        raise CatalogError("unknown module")
    bounded = max(1, min(int(limit), config.max_page_size))
    start = max(0, int(offset))
    options = _trace_filter_options(databases, module, session_id)
    selected = dict(filters or {})
    free_filters = {"turn_id", "session_id"} if module == "memory" else set()
    if any(name not in options and name not in free_filters for name in selected):
        raise CatalogError("unknown filter column")
    if any(not isinstance(value, (str, int, float, bool, type(None))) for value in selected.values()):
        raise CatalogError("invalid filter value")
    if any(value not in options[name] for name, value in selected.items() if name in options):
        raise CatalogError("unknown filter value")
    columns, rows, total = spec["read"](
        databases, session_id=session_id or None, limit=bounded, offset=start,
        filters=selected, config=config,
    )
    return {
        "module": spec["module"],
        "persisted": spec["persisted"],
        "note": spec["note"],
        "columns": [{"name": name, "group": _trace_column_group(name) if module == "perception" else TRACE_GROUPS.get(name, "Memory operations"), "description": field_description(name, table="memory_traces") if module == "memory" else name} for name in columns],
        "filter_options": options,
        "rows": rows,
        "total": total,
        "limit": bounded,
        "offset": start,
    }


_PERCEPTION_COLUMNS = (
    *COMMON_TRACE_COLUMNS, "build_count",
    "build_duration_ms", "protected_error_missing_count", "admission_projected_count", "admission_missed_count",
    "readback_miss_rate", "admission_candidates", "admission_judged_count", "admission_judge_failures",
    "admission_judge_latency_ms", "admission_rule_count", "admission_trimmed_count", "admission_deferred_count",
    "anchor_status", "anchor_covered_turns", "anchor_builder_attempts", "anchor_error_code",
    "input_token_count", "output_token_count", "cache_hit_rate", "anchor_input_tokens", "anchor_output_tokens",
)

_MEMORY_COLUMNS = TRACE_COLUMNS


def _trace_filter_options(
    databases: Mapping[str, Path], module: str, session_id: str | None
) -> dict[str, list[object]]:
    path = _memory_file(databases)
    if path is None:
        return {}
    conn = open_readonly(path)
    try:
        if module == "memory":
            if not _has_table(conn, "memory_traces"):
                return {}
            return {"status": status_options(path,session_id)}
        if not _has_table(conn, "perception_traces"):
            return {}
        values = [row[0] for row in conn.execute(
            "SELECT DISTINCT anchor_status FROM perception_traces "
            "WHERE (? IS NULL OR session_id=?) AND session_id IS NOT NULL AND build_count>0 "
            "AND anchor_status IS NOT NULL ORDER BY anchor_status LIMIT 41",
            (session_id, session_id),
        )]
        return {"anchor_status": values} if 0 < len(values) <= 40 else {}
    finally:
        conn.close()


def _read_perception(
    databases: Mapping[str, Path], *, session_id: str | None, limit: int, offset: int,
    filters: Mapping[str, object], config=None,
) -> tuple[list[str], list[dict], int]:
    path = _memory_file(databases)
    if path is None:
        return list(_PERCEPTION_COLUMNS), [], 0
    conn = open_readonly(path)
    try:
        if not _has_table(conn, "perception_traces"):
            return list(_PERCEPTION_COLUMNS), [], 0
        conn.execute("BEGIN")
        where = " WHERE (? IS NULL OR session_id=?) AND session_id IS NOT NULL AND build_count>0"
        params: tuple[object, ...] = (session_id, session_id)
        if "anchor_status" in filters:
            where += " AND anchor_status IS ?"
            params += (filters["anchor_status"],)
        total = conn.execute("SELECT COUNT(*) FROM perception_traces" + where, params).fetchone()[0]
        names = ("trace_id", "session_id", "turn_id", "created_at", *SUMMARY_COLUMNS)
        stored = conn.execute(
            "SELECT " + ",".join(names) + " FROM perception_traces" + where
            + " ORDER BY created_at DESC,turn_id DESC LIMIT ? OFFSET ?", (*params, limit, offset),
        ).fetchall()
        rows = [dict(zip(names, row), details="查看质量摘要") for row in stored]
        for row in rows:
            row["created_at"] = str(row["created_at"]) if row["created_at"] is not None else None
    finally:
        conn.close()
    return _columns(_PERCEPTION_COLUMNS, rows), rows, total


def _read_memory(
    databases: Mapping[str, Path], *, session_id: str | None, limit: int, offset: int,
    filters: Mapping[str, object], config=None,
) -> tuple[list[str], list[dict], int]:
    path = _memory_file(databases)
    if path is None:
        return list(_MEMORY_COLUMNS), [], 0
    rows, total = read_traces(path, session_id=session_id, limit=limit, offset=offset, filters=filters, config=config)
    return list(_MEMORY_COLUMNS), rows, total


def _trace_column_group(name):
    if name in {"input_token_count", "output_token_count", "cache_hit_rate", "anchor_input_tokens", "anchor_output_tokens"}:
        return "API usage"
    if name.startswith("anchor_"):
        return "History compaction"
    if name.startswith("admission_") or name == "readback_miss_rate":
        return "Admission feedback"
    return "Build quality"


def _columns(preferred: tuple[str, ...], rows: list[dict]) -> list[str]:
    extra = sorted({key for row in rows for key in row} - set(preferred))
    return [*preferred, *extra]


def _json_cell(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return json.dumps(value, ensure_ascii=False)


def _memory_file(databases: Mapping[str, Path]) -> Path | None:
    path = databases.get("agent")
    if path is None or not Path(path).is_file():
        return None
    return Path(path)


def _has_table(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


_MODULES = (
    {
        "module": "perception",
        "label": "Perception",
        "persisted": True,
        "note": _PERCEPTION_NOTE,
        "read": _read_perception,
    },
    {
        "module": "memory",
        "label": "Memory",
        "persisted": True,
        "note": None,
        "read": _read_memory,
    },
)
