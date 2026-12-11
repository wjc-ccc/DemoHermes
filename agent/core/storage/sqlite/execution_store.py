"""Turn、消息、工具和感知轨迹。字段与列同名，时间是 UTC 毫秒。"""
from agent.types.conversation import Message, MessageAttachment, ToolCall
import json
from agent.types.memory.source import TurnRecord
from .errors import IntegrityError, AuditConflictError
from .perception_trace_store import insert_perception, load_perception, load_perception_map

TOOL_CALL_COLUMNS = (
    "tool_call_id", "session_id", "turn_id", "tool_name", "status", "created_at",
    "provider_tool_call_id", "readback_reference", "error_text", "effect_state",
    "finished_at", "duration_ms", "arguments_json", "result_json",
)
MESSAGE_COLUMNS = (
    "message_id", "session_id", "turn_id", "seq_id", "role", "author_id", "status",
    "source_type", "content_text", "created_at", "iteration", "finish_reason", "tool_call_id",
)
ATTACHMENT_COLUMNS = ("ordinal", "type", "path", "file_name", "mime_type", "size_bytes")
TURN_COLUMNS = (
    "turn_id", "session_id", "status", "started_at", "finished_at",
    "input_token_count", "output_token_count", "error_text", "user_message_id",
)


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def tool_call_values(call):
    effect = call.effect_state or (call.action_evidence.effect_state if call.action_evidence else None)
    return (
        call.tool_call_id, call.session_id, call.turn_id, call.tool_name, call.status, call.created_at,
        call.provider_tool_call_id, call.readback_reference, call.error_text, effect,
        call.finished_at, call.duration_ms,
        _canonical_json(call.arguments_json if isinstance(call.arguments_json, dict) else {}),
        None if call.result_json is None else _canonical_json(call.result_json),
    )


def load_stored_tool_call(row):
    """按 TOOL_CALL_COLUMNS 的顺序把一行还原成工具事实。"""
    arguments = json.loads(row[12] or "{}")
    result = json.loads(row[13]) if row[13] else None
    return ToolCall(
        tool_call_id=row[0], session_id=row[1] or "", turn_id=row[2], tool_name=row[3] or "",
        status=row[4], created_at=row[5], provider_tool_call_id=row[6], readback_reference=row[7],
        error_text=row[8], effect_state=row[9],
        finished_at=row[10] if row[10] is not None else row[5], duration_ms=row[11] or 0,
        arguments_json=arguments if isinstance(arguments, dict) else {},
        result_json=result if isinstance(result, dict) else None,
    )


def insert_tool_call(conn, call):
    values = tool_call_values(call)
    columns = ",".join(TOOL_CALL_COLUMNS)
    row = conn.execute(
        f"SELECT {columns} FROM tool_calls WHERE tool_call_id=?", (call.tool_call_id,)
    ).fetchone()
    if row:
        stored = list(row)
        # JSON 的键顺序、空白和 Unicode 转义不改变工具事实。
        for column in ("arguments_json", "result_json"):
            index = TOOL_CALL_COLUMNS.index(column)
            if stored[index] is not None:
                stored[index] = _canonical_json(json.loads(stored[index]))
        current = list(values)
        # 之后的轮次会再次提交旧调用，但不再带本轮 turn_id。
        if current[2] is None:
            current[2] = row[2]
        if tuple(stored) != tuple(current):
            raise AuditConflictError(f"tool_calls.tool_call_id={call.tool_call_id} 已存在且内容不同")
        return
    marks = ",".join("?" for _ in TOOL_CALL_COLUMNS)
    conn.execute(f"INSERT INTO tool_calls ({columns}) VALUES ({marks})", values)


def message_values(message):
    return (
        message.message_id, message.session_id, message.turn_id, message.seq_id, message.role,
        message.author_id, message.status, message.source_type, message.content_text, message.created_at,
        message.iteration, message.finish_reason, message.tool_call_id if message.role == "tool" else None,
    )


def _attachment_rows(message):
    return tuple(
        (index, item.type, item.path, item.file_name, item.mime_type, item.size_bytes)
        for index, item in enumerate(message.attachments)
    )


def _stored_attachments(conn, message_id):
    return tuple(conn.execute(
        f"SELECT {','.join(ATTACHMENT_COLUMNS)} FROM message_attachments WHERE message_id=? ORDER BY ordinal",
        (message_id,),
    ).fetchall())


def insert_message(conn, message):
    values = message_values(message)
    columns = ",".join(MESSAGE_COLUMNS)
    row = conn.execute(f"SELECT {columns} FROM messages WHERE message_id=?", (message.message_id,)).fetchone()
    attachments = _attachment_rows(message)
    if row:
        if tuple(row) != values or _stored_attachments(conn, message.message_id) != attachments:
            raise AuditConflictError(f"messages.message_id={message.message_id} 已存在且内容不同")
        return
    marks = ",".join("?" for _ in MESSAGE_COLUMNS)
    conn.execute(f"INSERT INTO messages ({columns}) VALUES ({marks})", values)
    if attachments:
        conn.executemany(
            "INSERT INTO message_attachments (message_id,ordinal,type,path,file_name,mime_type,size_bytes) "
            "VALUES (?,?,?,?,?,?,?)",
            ((message.message_id, *item) for item in attachments),
        )


def load_messages(conn, *, session_id=None, turn_id=None):
    where, identity = ("session_id", session_id) if session_id is not None else ("turn_id", turn_id)
    columns = ",".join(MESSAGE_COLUMNS)
    rows = conn.execute(
        f"SELECT {columns} FROM messages WHERE {where}=? ORDER BY seq_id", (identity,)
    ).fetchall()
    attachments = {}
    if rows:
        marks = ",".join("?" for _ in rows)
        for item in conn.execute(
            "SELECT message_id,ordinal,type,path,file_name,mime_type,size_bytes FROM message_attachments "
            f"WHERE message_id IN ({marks}) ORDER BY ordinal",
            tuple(row[0] for row in rows),
        ):
            attachments.setdefault(item[0], []).append(MessageAttachment(
                message_id=item[0], ordinal=item[1], type=item[2], path=item[3],
                file_name=item[4], mime_type=item[5], size_bytes=item[6],
            ))
    return [Message(**dict(zip(MESSAGE_COLUMNS, row)), attachments=attachments.get(row[0], [])) for row in rows]


def insert_turn(conn, turn, *, scope_key):
    if turn.memory_run and (turn.memory_run.scope_key != scope_key
            or turn.memory_run.inputs.get("turn_id") != turn.turn_id):
        raise IntegrityError("Memory run 属于其他轮次")
    current = (
        turn.turn_id, turn.session_id, turn.status, turn.started_at, turn.finished_at,
        turn.input_token_count, turn.output_token_count, turn.error_text, turn.user_message_id,
    )
    row = conn.execute(
        f"SELECT {','.join(TURN_COLUMNS)},sequence_no FROM turns WHERE turn_id=?", (turn.turn_id,)
    ).fetchone()
    if row:
        if tuple(row[:-1]) != current:
            raise AuditConflictError("Turn 内容冲突")
        return row[-1]
    sequence = conn.execute(
        "SELECT COALESCE(MAX(sequence_no),-1)+1 FROM turns WHERE session_id=?", (turn.session_id,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO turns (turn_id,session_id,sequence_no,status,started_at,finished_at,"
        "input_token_count,output_token_count,error_text,user_message_id,memory_pending) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (*current[:2], sequence, *current[2:], int(turn.status == "completed")),
    )
    return sequence


def insert_session_facts(conn, session):
    for message in session.messages:
        if message.session_id != session.session_id:
            raise IntegrityError("message 属于其他会话")
        insert_message(conn, message)
    for call in session.tool_calls:
        if call.session_id and call.session_id != session.session_id:
            raise IntegrityError("tool call 属于其他会话")
        if not call.session_id:
            call.session_id = session.session_id
        insert_tool_call(conn, call)


def _turn_from_row(row):
    data = dict(zip((*TURN_COLUMNS, "sequence_no", "memory_pending"), row))
    data["memory_pending"] = bool(data["memory_pending"])
    return TurnRecord(**data)


class SqliteExecutionStore:
    def __init__(self, database):
        self.db = database

    def get_record(self, turn_id):
        with self.db.read() as conn:
            row = conn.execute(
                f"SELECT {','.join(TURN_COLUMNS)},sequence_no,memory_pending FROM turns WHERE turn_id=?",
                (turn_id,),
            ).fetchone()
            return _turn_from_row(row) if row else None

    def list_turns(self, session_id, *, limit=100, offset=0):
        """轮次摘要。时间是毫秒；感知明细在 get_turn。"""
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT t.turn_id,t.sequence_no,t.status,t.started_at,t.finished_at,t.error_text,"
                "(SELECT COUNT(*) FROM messages m WHERE m.turn_id=t.turn_id),"
                "(SELECT COUNT(*) FROM tool_calls c WHERE c.turn_id=t.turn_id),"
                "EXISTS(SELECT 1 FROM perception_traces p WHERE p.turn_id=t.turn_id AND p.build_count>0) "
                "FROM turns t WHERE t.session_id=? ORDER BY t.sequence_no DESC LIMIT ? OFFSET ?",
                (session_id, min(self.db.config.list_limit, max(1, limit)), max(0, offset)),
            ).fetchall()
        return [dict(
            turn_id=row[0], sequence_no=row[1], status=row[2], started_at=row[3], finished_at=row[4],
            error_text=row[5], message_count=row[6], tool_call_count=row[7], has_perception_trace=bool(row[8]),
        ) for row in rows]

    def get_turn(self, turn_id):
        """一轮的列、该轮消息和工具，以及由两张感知表装回的轨迹。"""
        with self.db.read() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                f"SELECT {','.join(TURN_COLUMNS)},sequence_no,memory_pending,environment_json "
                "FROM turns WHERE turn_id=?", (turn_id,),
            ).fetchone()
            if not row:
                return None
            messages = [message.model_dump(mode="json") for message in load_messages(conn, turn_id=turn_id)]
            columns = ",".join(TOOL_CALL_COLUMNS)
            calls = [load_stored_tool_call(item).model_dump(mode="json") for item in conn.execute(
                f"SELECT {columns} FROM tool_calls WHERE turn_id=? ORDER BY created_at,tool_call_id", (turn_id,),
            )]
            trace = load_perception(conn, turn_id)
        record = _turn_from_row(row[:-1])
        return {
            **record.model_dump(mode="json"),
            "messages": messages,
            "tool_calls": calls,
            "perception_trace": trace.model_dump(mode="json") if trace else None,
            "environment": json.loads(row[-1]) if row[-1] else None,
        }

    def put_environment(self, snapshot):
        payload = snapshot.model_dump_json()
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT session_id,environment_json FROM turns WHERE turn_id=?", (snapshot.turn_id,),
            ).fetchone()
            if not row or row[0] != snapshot.session_id:
                raise IntegrityError("环境快照必须属于已提交的轮次")
            if row[1] is not None and row[1] != payload:
                raise AuditConflictError("此轮环境快照已存在")
            conn.execute("UPDATE turns SET environment_json=? WHERE turn_id=?", (payload, snapshot.turn_id))

    def get_environment(self, snapshot_id):
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT environment_json FROM turns WHERE json_extract(environment_json,'$.snapshot_id')=?",
                (snapshot_id,),
            ).fetchone()
            return json.loads(row[0]) if row else None
