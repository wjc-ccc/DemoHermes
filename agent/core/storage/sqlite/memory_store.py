"""只保存最小卡片；引用、正文和统计不再拆成多份。"""
from __future__ import annotations
import json
from datetime import datetime, timezone
from agent.types.memory.items import UserMemoryItem
from agent.types.memory.categories import UserCardStatus
from .codec import dumps, milliseconds
from .errors import RevisionConflictError, IntegrityError

_COUNTS = (
    "used_count",
    "judge_count",
    "effective_count",
    "helpful_count",
    "harmful_count",
)
_FIELDS = (
    "card_id,scope_key,kind,slot_key,payload_json,keywords_json,source_refs_json,status,revision,updated_at,"
    + ",".join(_COUNTS)
    + ",embedding_json"
)


def _decode(row):
    return UserMemoryItem(
        card_id=row[0],
        scope_key=row[1],
        kind=row[2],
        slot_key=row[3],
        payload=json.loads(row[4]),
        keywords=json.loads(row[5]),
        source_refs=json.loads(row[6]),
        status=row[7],
        revision=row[8],
        updated_at=datetime.fromtimestamp(row[9] / 1000, timezone.utc),
        **dict(zip(_COUNTS, row[10:15])),
        embedding=json.loads(row[15]) if row[15] else None,
    )


def read_user_memory(conn, card_id, *, scope_key=None):
    where = "card_id=?" + (" AND scope_key=?" if scope_key is not None else "")
    row = conn.execute(
        "SELECT " + _FIELDS + " FROM memory_cards WHERE " + where,
        (card_id, scope_key) if scope_key is not None else (card_id,),
    ).fetchone()
    return _decode(row) if row else None


def query_user_memories(conn, where, args):
    return tuple(
        _decode(row)
        for row in conn.execute(
            "SELECT " + _FIELDS + " FROM memory_cards WHERE " + where, args
        )
    )


def put_user_memory(conn, item, *, expected_revision=0, now=None):
    previous = read_user_memory(conn, item.card_id)
    if previous is not None:
        if previous.scope_key != item.scope_key:
            raise IntegrityError("卡片不能改变身份")
        if previous.revision != expected_revision:
            raise RevisionConflictError("卡片版本已变化")
        changed = (previous.kind, previous.slot_key, previous.payload) != (
            item.kind,
            item.slot_key,
            item.payload,
        )
        if changed:
            item = item.model_copy(
                update={
                    **dict.fromkeys(_COUNTS, 0),
                    "embedding": None,
                    "revision": previous.revision + 1,
                    "status": UserCardStatus.ACTIVE
                    if item.status in {UserCardStatus.ACTIVE, UserCardStatus.DISABLED}
                    else item.status,
                }
            )
        else:
            item = item.model_copy(
                update={
                    "revision": previous.revision,
                    **{key: getattr(previous, key) for key in _COUNTS},
                }
            )
    elif expected_revision:
        raise RevisionConflictError("卡片不存在")
    timestamp = now or datetime.now(timezone.utc)
    timestamp = datetime.fromtimestamp(milliseconds(timestamp) / 1000, timezone.utc)
    item = item.model_copy(update={"updated_at": timestamp})
    item = UserMemoryItem.model_validate(item.model_dump())
    values = (
        item.card_id,
        item.scope_key,
        item.kind.value,
        item.slot_key,
        dumps(item.payload),
        dumps(item.keywords),
        dumps([ref.model_dump() for ref in item.source_refs]),
        item.status.value,
        item.revision,
        milliseconds(timestamp),
        *(getattr(item, name) for name in _COUNTS),
        dumps(item.embedding) if item.embedding else None,
    )
    columns = _FIELDS.split(",")
    conn.execute(
        "INSERT INTO memory_cards ("
        + _FIELDS
        + ") VALUES ("
        + ",".join("?" for _ in columns)
        + ") "
        "ON CONFLICT(card_id) DO UPDATE SET "
        + ",".join(name + "=excluded." + name for name in columns if name != "card_id"),
        values,
    )
    return item


class SqliteMemoryStore:
    def __init__(self, db):
        self.db = db

    def put(self, item, *, expected_revision=0):
        with self.db.write() as conn:
            return put_user_memory(conn, item, expected_revision=expected_revision)

    def get(self, card_id, *, scope_key=None):
        with self.db.read() as conn:
            return read_user_memory(conn, card_id, scope_key=scope_key)

    def search(
        self, scope, query="", *, limit=None, offset=0, kind=None, statuses=("active",)
    ):
        limit = self.db.config.memory_list_limit if limit is None else limit
        if not statuses:
            return ()
        where = "scope_key=? AND status IN (" + ",".join("?" for _ in statuses) + ")"
        args = [scope.storage_key, *statuses]
        if kind is not None:
            where += " AND kind=?"
            args.append(getattr(kind, "value", kind))
        if query:
            where += " AND (instr(py_casefold(payload_json),py_casefold(?))>0 OR instr(py_casefold(keywords_json),py_casefold(?))>0)"
            args.extend((query, query))
        with self.db.read() as conn:
            return query_user_memories(
                conn,
                where + " ORDER BY updated_at DESC,card_id LIMIT ? OFFSET ?",
                (*args, min(self.db.config.list_limit, max(1, limit)), max(0, offset)),
            )

    def soft_delete(self, card_id, *, expected_revision):
        with self.db.write() as conn:
            item = read_user_memory(conn, card_id)
            if item is None:
                raise LookupError(card_id)
            return put_user_memory(
                conn,
                item.model_copy(update={"status": UserCardStatus.DELETED}),
                expected_revision=expected_revision,
            )
