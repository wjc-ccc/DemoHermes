"""Foreground Memory turn summaries; asynchronous runs have their own queries."""
from __future__ import annotations
from agent.types.observability import ObservabilityConfig
import hashlib
import json
from contextlib import closing
from pathlib import Path
from agent.core.storage.sqlite.catalog import CatalogError, open_readonly
from agent.core.storage.sqlite.memory_trace_store import get_run
from agent.core.storage.sqlite.execution_store import load_perception
from .trace_contract import COMMON_TRACE_COLUMNS

TRACE_COLUMNS = (*COMMON_TRACE_COLUMNS, "duration_ms", "document_count", "candidate_count", "selected_count", "tool_call_count", "tool_error_count")
TRACE_GROUPS = {**dict.fromkeys(COMMON_TRACE_COLUMNS, "Build quality"), "duration_ms": "Memory operations",
    "document_count": "Automatic loading", "candidate_count": "Experience recall", "selected_count": "Experience recall",
    "tool_call_count": "Memory tools", "tool_error_count": "Memory tools"}
_FOREGROUND_SQL = "SELECT 1 FROM memory_trace_run_links l JOIN memory_runs r USING(run_id) WHERE l.trace_id=t.trace_id AND r.name='memory.turn'"
_STATUS_SQL = "CASE WHEN t.status<>'completed' OR EXISTS ("+_FOREGROUND_SQL+" AND (r.status IN ('failed','interrupted') OR json_extract(r.run_json,'$.error') IS NOT NULL)) THEN 'failed' " \
    "WHEN EXISTS (SELECT 1 FROM memory_trace_run_links l JOIN memory_runs r USING(run_id), json_each(r.run_json,'$.steps') step " \
    "WHERE l.trace_id=t.trace_id AND r.name='memory.turn' AND (json_extract(step.value,'$.error') IS NOT NULL " \
    "OR json_extract(step.value,'$.status') IN ('failed','interrupted') OR json_array_length(json_extract(step.value,'$.outputs.diagnostics'))>0 " \
    "OR json_extract(step.value,'$.outputs.fallback') IS NOT NULL)) THEN 'degraded' ELSE 'ok' END"


def _trace_row(conn, trace):
    created_at,status = conn.execute("SELECT turns.finished_at,"+_STATUS_SQL+" FROM memory_traces t JOIN turns USING(turn_id) "
        "WHERE t.trace_id=?", (trace["trace_id"],)).fetchone()
    return dict(trace_id=trace["trace_id"], session_id=trace["session_id"], turn_id=trace["turn_id"],
        created_at=str(created_at) if created_at is not None else None, status=status,
        details="查看本轮操作", duration_ms=max(0,trace["finished_at"]-trace["started_at"]))


def _trace(conn, trace_id):
    cursor = conn.execute("SELECT * FROM memory_traces WHERE trace_id=?", (trace_id,))
    row = cursor.fetchone()
    if row is None:
        raise CatalogError("unknown memory trace")
    return dict(zip((column[0] for column in cursor.description), row))


def _runs(conn, trace_id):
    return [get_run(conn, row[0]) for row in conn.execute("SELECT r.run_id FROM memory_runs r "
        "JOIN memory_trace_run_links l USING(run_id) WHERE l.trace_id=? ORDER BY r.started_at,r.run_id", (trace_id,))]


def _foreground_runs(conn, trace_id):
    return [get_run(conn, row[0]) for row in conn.execute("SELECT r.run_id FROM memory_runs r "
        "JOIN memory_trace_run_links l USING(run_id) WHERE l.trace_id=? AND r.name='memory.turn' "
        "ORDER BY r.started_at,r.run_id", (trace_id,))]


def _jobs(conn, trace):
    rows = conn.execute("SELECT job_id,job_type,status,input_json,result_json,attempt_count,last_error FROM memory_jobs j "
        "WHERE scope_key=? AND (json_extract(input_json,'$.turn_id')=? OR EXISTS "
        "(SELECT 1 FROM json_each(input_json,'$.turn_ids') WHERE value=?)) ORDER BY created_at,job_id",
        (trace["scope_key"], trace["turn_id"], trace["turn_id"])).fetchall()
    return [dict(job_id=r[0], name=r[1], status=r[2], input=json.loads(r[3]), result=json.loads(r[4]) if r[4] else None,
        attempt_count=r[5], error=r[6]) for r in rows]


def _usage(calls):
    calls = list(calls)
    values = [(call.get("input_token_count"), call.get("output_token_count")) for call in calls]
    return dict(call_count=len(calls), input_token_count=sum(v[0] for v in values) if values and all(v[0] is not None for v in values) else None,
        output_token_count=sum(v[1] for v in values) if values and all(v[1] is not None for v in values) else None,
        incomplete=not values or any(v[0] is None or v[1] is None for v in values))


def _summary(conn, trace, runs):
    loaded = load_perception(conn, trace["turn_id"])
    perception = loaded.model_dump(mode="json") if loaded else {}
    main = [call for build in perception.get("builds", []) for call in build.get("calls", []) if call.get("purpose", "main") == "main"]
    outcomes = {(build.get("iteration"),call.get("attempt")): "failed" if call.get("error_text") else "confirmed"
        for build in perception.get("builds", []) for call in build.get("calls", []) if call.get("purpose", "main") == "main"}
    own = [run for run in runs if run.name == "memory.turn"]
    steps = [step for run in own for step in run.steps]
    candidates = [candidate for step in steps if step.name == "memory.recall" for candidate in step.outputs.get("candidates", [])]
    confirmed = [step for step in steps if step.name == "model.request" and outcomes.get(
        (step.inputs.get("iteration"),step.inputs.get("attempt"))) == "confirmed"]
    injections = [item for step in confirmed for item in step.outputs.get("injections", [])]
    request_chars = sum(step.outputs.get("request_chars",0) for step in confirmed)
    memory_chars = sum(item.get("char_count",0) for item in injections)
    tools = [step for step in steps if step.name.startswith("memory_")]
    return dict(document_count=sum(step.name == "markdown.read" and step.status == "loaded" for step in steps),
        tool_call_count=len(tools), tool_error_count=sum(step.status == "failed" for step in tools),
        candidate_count=len(candidates), selected_count=sum(len(step.outputs.get("selected", [])) for step in steps if step.name == "memory.recall"),
        matched_count=sum(bool(c.get("matched_terms") or c.get("matched_keywords")) for c in candidates),
        injected_source_count=len({(i["source_ref"],i.get("source_version")) for i in injections if i.get("source_ref")}),
        request_chars=request_chars, memory_chars=memory_chars, char_ratio=memory_chars/request_chars if request_chars else None,
        main_usage=_usage(main), foreground_available=bool(own))


def read_traces(path, *, session_id=None, limit=None, offset=0, filters=None, config=None):
    config = config or ObservabilityConfig()
    limit = config.default_page_size if limit is None else limit
    with closing(open_readonly(path)) as conn:
        conn.execute("BEGIN")
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_traces'").fetchone():
            return [], 0
        clauses = ["EXISTS ("+_FOREGROUND_SQL+")"]
        args = []
        if session_id:
            clauses.append("t.session_id=?"); args.append(session_id)
        for key, value in (filters or {}).items():
            if key in ("turn_id", "session_id"):
                clauses.append("t." + key + "=?"); args.append(value)
            elif key == "status" and value in ("ok", "degraded", "failed"):
                clauses.append("("+_STATUS_SQL+")=?"); args.append(value)
            else:
                raise CatalogError("unknown filter column")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        total = conn.execute("SELECT count(*) FROM memory_traces t" + where, args).fetchone()[0]
        identities = conn.execute("SELECT trace_id FROM memory_traces t" + where
            + " ORDER BY (SELECT finished_at FROM turns WHERE turn_id=t.turn_id) DESC,trace_id DESC LIMIT ? OFFSET ?",
            (*args,max(1,min(limit,config.max_page_size)),max(0,offset))).fetchall()
        result = []
        for (trace_id,) in identities:
            trace = _trace(conn, trace_id)
            runs = _foreground_runs(conn,trace_id)
            row = _trace_row(conn,trace)
            summary = _summary(conn, trace, runs)
            result.append(dict(row,
                **{key: summary[key] for key in ("document_count", "candidate_count", "selected_count", "tool_call_count", "tool_error_count")}))
        return result, total


def status_options(path, session_id=None):
    with closing(open_readonly(path)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_traces'").fetchone():
            return []
        return [row[0] for row in conn.execute("SELECT DISTINCT "+_STATUS_SQL+" AS status FROM memory_traces t "
            "WHERE (? IS NULL OR session_id=?) AND EXISTS ("+_FOREGROUND_SQL+") ORDER BY status",(session_id,session_id))]


def _run_summary(conn, run):
    turns = [r[0] for r in conn.execute("SELECT t.turn_id FROM memory_trace_run_links l JOIN memory_traces t USING(trace_id) "
        "WHERE l.run_id=? ORDER BY t.started_at,t.turn_id", (run.run_id,))]
    return dict(run_id=run.run_id, name=run.name, status=run.status, started_at=run.started_at, finished_at=run.finished_at,
        duration_ms=max(0,run.finished_at-run.started_at) if run.finished_at is not None else None,
        job_ids=list(run.job_ids), turn_ids=turns, shared=len(turns)>1, error=run.error)


def trace_detail(path, trace_id):
    with closing(open_readonly(path)) as conn:
        conn.execute("BEGIN")
        trace = _trace(conn,trace_id)
        runs = _foreground_runs(conn,trace_id)
        return dict(trace={**_trace_row(conn,trace), "scope_key":trace["scope_key"], "turn_status":trace["status"]}, summary=_summary(conn,trace,runs),
            runs=[_run_summary(conn,run) for run in runs],
            steps=_candidate_steps(conn,trace,runs))


def _candidate_steps(conn, trace, runs):
    from agent.core.storage.sqlite.memory_store import read_user_memory
    from agent.core.memory.experience_rendering import card_text
    steps=[step.model_dump(mode="json") for run in runs for step in run.steps]
    for step in steps:
        selected={item.get("source_ref"):item for item in step["outputs"].get("selected", [])}
        for candidate in step["outputs"].get("candidates", []):
            if "content" in candidate:
                continue
            reference=candidate.get("source_ref") or "card:"+candidate.get("card_id", "")
            version=str(candidate.get("source_version") or candidate.get("revision") or "")
            snapshot=selected.get(reference)
            if snapshot and str(snapshot.get("source_version")) == version:
                candidate.update(content=snapshot.get("content"),content_origin="execution_snapshot")
            elif reference.startswith("card:"):
                card=read_user_memory(conn,reference.partition(":")[2],scope_key=trace["scope_key"])
                if card is not None and str(card.revision)==version:
                    candidate.update(content=card_text(card),content_origin="current_same_revision")
            if "content" not in candidate:
                candidate.update(content=None,content_origin="not_recorded")
    return steps


def list_runs(path, *, card_id=None, job_id=None, run_id=None, limit=None, offset=0, config=None):
    config = config or ObservabilityConfig()
    limit = config.default_page_size if limit is None else limit
    """Also expose maintenance runs which have no provable originating turn."""
    with closing(open_readonly(path)) as conn:
        conn.execute("BEGIN")
        clauses,args = [],[]
        if run_id:
            clauses.append("r.run_id=?"); args.append(run_id)
        if card_id:
            clauses.append("EXISTS (SELECT 1 FROM json_tree(r.run_json) WHERE type='text' AND "
                "((key IN ('source_ref','reference') OR replace(path,char(34),'') LIKE '%.source_refs' OR replace(path,char(34),'') LIKE '%.evidence_refs') AND value=? "
                "OR key='card_id' AND value=?))")
            identity=card_id.removeprefix('card:')
            args.extend(("card:"+identity,identity))
        if job_id:
            clauses.append("EXISTS (SELECT 1 FROM json_each(r.run_json,'$.job_ids') WHERE value=?)")
            args.append(job_id)
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        total=conn.execute("SELECT count(*) FROM memory_runs r"+where,args).fetchone()[0]
        rows=conn.execute("SELECT run_id FROM memory_runs r"+where+" ORDER BY started_at DESC,run_id DESC LIMIT ? OFFSET ?",
            (*args,max(1,min(int(limit),config.max_page_size)),max(0,int(offset)))).fetchall()
        return dict(runs=[_run_summary(conn,get_run(conn,r[0])) for r in rows],total=total,
            limit=max(1,min(int(limit),config.max_page_size)),offset=max(0,int(offset)))


def run_detail(path, run_id, trace_id=None):
    with closing(open_readonly(path)) as conn:
        conn.execute("BEGIN")
        if trace_id:
            _trace(conn,trace_id)
            if not conn.execute("SELECT 1 FROM memory_trace_run_links WHERE trace_id=? AND run_id=?", (trace_id,run_id)).fetchone():
                raise CatalogError("run is not linked to this trace")
        run = get_run(conn,run_id)
        if run is None:
            raise CatalogError("unknown memory run")
        result = dict(_run_summary(conn,run), version=run.version, inputs=run.inputs, outputs=run.outputs,
            steps=[s.model_dump(mode="json") for s in run.steps])
        if trace_id:
            turn_id = _trace(conn,trace_id)["turn_id"]
            for step in result["steps"]:
                if step["name"] == "model.request":
                    # Outcomes remain owned by Perception; no second usage/result copy.
                    step["request_outcome"] = request_outcome(conn,turn_id,step["inputs"])
                decisions = step["outputs"].get("decisions")
                if decisions:
                    step["outputs"] = {**step["outputs"], "decisions": sorted(decisions, key=lambda d: turn_id not in d.get("turn_ids", []))}
        return result


def request_outcome(conn, turn_id, inputs):
    row = conn.execute(
        "SELECT json_extract(c.value,'$.error_text') FROM perception_traces t,json_each(t.builds_json) b,"
        "json_each(b.value,'$.calls') c WHERE t.turn_id=? AND json_extract(b.value,'$.iteration')=? "
        "AND json_extract(c.value,'$.purpose')='main' AND json_extract(c.value,'$.attempt')=?",
        (turn_id, inputs.get("iteration"), inputs.get("attempt")),
    ).fetchone()
    if row is None:
        return "unconfirmed"
    return "failed" if row[0] else "confirmed"


def _references(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("source_ref", "reference") and isinstance(item,str):
                yield item
            elif key in ("source_refs", "evidence_refs") and isinstance(item,(list,tuple)):
                yield from (ref for ref in item if isinstance(ref,str))
            yield from _references(item)
    elif isinstance(value,(list,tuple)):
        for item in value:
            yield from _references(item)


def source_detail(path, trace_id, reference):
    with closing(open_readonly(path)) as conn:
        conn.execute("BEGIN")
        trace = _trace(conn,trace_id)
        runs = _runs(conn,trace_id)
        refs = {"turn:" + trace["turn_id"], *("job:"+job["job_id"] for job in _jobs(conn,trace))}
        refs.update(ref for run in runs for ref in _references(run.model_dump(mode="json")))
        if reference not in refs:
            raise CatalogError("source is not linked to this trace")
        return resolve_source(conn,reference,scope_key=trace["scope_key"])


def resolve_source(conn, reference, *, scope_key):
    prefix, _, identity = reference.partition(":")
    choices = {"card":("memory_cards","card_id"),"document":("memory_documents","document_id"),
        "job":("memory_jobs","job_id"),"message":("messages","message_id"),"tool":("tool_calls","tool_call_id"),"turn":("turns","turn_id")}
    if prefix not in choices:
        return dict(reference=reference,available=False,notice="来源未登记；执行时内容见快照")
    table,column = choices[prefix]
    cursor = conn.execute(f"SELECT * FROM {table} WHERE {column}=?",(identity,))
    row = cursor.fetchone()
    if row is None:
        return dict(reference=reference,available=False,notice="当前来源已不存在；执行时内容见快照")
    record = dict(zip((c[0] for c in cursor.description),row))
    actual_scope = record.get("scope_key")
    if prefix in ("message","tool","turn"):
        actual_scope = conn.execute("SELECT scope_key FROM sessions WHERE session_id=?",(record["session_id"],)).fetchone()[0]
    if actual_scope != scope_key:
        raise CatalogError("source belongs to another identity")
    result = dict(reference=reference,available=True,table=table,record=record,
        current_version=str(record["revision"]) if prefix=="card" else record.get("content_hash"))
    if prefix=="document" and record.get("path"):
        try:
            content=Path(record["path"]).read_bytes().decode("utf-8-sig")
            result.update(content=content,current_version=hashlib.sha256(content.encode()).hexdigest())
        except (OSError,UnicodeError) as exc:
            result["notice"]=str(exc)
    return result
