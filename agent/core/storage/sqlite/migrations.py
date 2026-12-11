"""新建库迁移；旧数据库必须显式重建，不自动转换或删除。"""
import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from .codec import milliseconds

_SCHEMA_DIR = Path(__file__).with_name('schema')

def migrate(conn, *, extra_schema_dirs=()):
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if existing - {'schema_migrations', 'sqlite_sequence'}:
        if 'schema_migrations' not in existing or not conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version='001_runtime'"
        ).fetchone():
            raise RuntimeError('旧数据库不受支持；请停服后显式重建为 agent.db')
    conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations ('
                 'version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at INTEGER NOT NULL)')
    conn.commit()
    # ACTION-HOOK-05：RuntimeStorage 传入可选模块迁移目录；关闭时仅加载原 schema。
    paths = list(_SCHEMA_DIR.glob('*.sql'))
    for directory in extra_schema_dirs:
        paths.extend(Path(directory).glob('*.sql'))
    if len({path.stem for path in paths}) != len(paths):
        raise ValueError('migration 编号/名称冲突')
    for path in sorted(paths, key=lambda path: path.stem):
        sql = path.read_text(encoding='utf-8')
        migrate_action_identity = path.stem == '010_action_invocation'
        rename_eval = path.stem == '012_perception_eval_naming'
        rebuild_memory = path.stem == '015_memory_minimal'
        replace_memory_trace = path.stem == '017_memory_trace_events'
        rebuild_execution_trace = path.stem == '021_memory_execution_traces'
        split_documents = path.stem == '019_memory_documents'
        merge_perception = path.stem == '027_perception_traces'
        checksum_source = sql.encode()
        if rename_eval:
            checksum_source += Path(__file__).with_name('perception_eval_migration.py').read_bytes()
        if split_documents:
            checksum_source += Path(__file__).with_name('memory_document_migration.py').read_bytes()
        if merge_perception:
            checksum_source += Path(__file__).with_name('perception_trace_migration.py').read_bytes()
        if migrate_action_identity:
            checksum_source += (path.parent.parent / 'invocation_migration.py').read_bytes()
        checksum = hashlib.sha256(checksum_source).hexdigest()
        row = conn.execute('SELECT checksum FROM schema_migrations WHERE version=?', (path.stem,)).fetchone()
        if row:
            if row[0] != checksum:
                raise RuntimeError(f'已应用 migration 被修改: {path.name}')
            continue
        if merge_perception:
            source_name = conn.execute("PRAGMA database_list").fetchone()[2]
            source = Path(source_name) if source_name else None
            if source and conn.execute("SELECT 1 FROM perception_builds UNION ALL SELECT 1 FROM model_request_contexts LIMIT 1").fetchone():
                if "evals" in source.parts:
                    raise RuntimeError("历史测评数据库只读归档，不自动合并 Perception Trace")
                backup_dir = source.parent / "backups"
                backup_dir.mkdir(exist_ok=True)
                backup = backup_dir / (source.stem + ".before-perception-traces." + datetime.now().strftime("%Y%m%dT%H%M%S%f") + source.suffix)
                with sqlite3.connect(backup) as target:
                    conn.backup(target)
        if rebuild_execution_trace:
            source_name = conn.execute("PRAGMA database_list").fetchone()[2]
            source = Path(source_name) if source_name else None
            if source and "evals" in source.parts:
                raise RuntimeError("历史测评数据库只读归档，不自动重建 Memory Trace")
            if source and conn.execute("SELECT 1 FROM memory_trace_events UNION ALL SELECT 1 FROM turns UNION ALL SELECT 1 FROM memory_jobs LIMIT 1").fetchone():
                backup_dir = source.parent / "backups"
                backup_dir.mkdir(exist_ok=True)
                backup = backup_dir / (source.stem + ".before-memory-executions." + datetime.now().strftime("%Y%m%dT%H%M%S%f") + source.suffix)
                with sqlite3.connect(backup) as target:
                    conn.backup(target)
        if replace_memory_trace and conn.execute("SELECT 1 FROM traces UNION ALL SELECT 1 FROM turns UNION ALL SELECT 1 FROM memory_jobs LIMIT 1").fetchone():
            source = Path(conn.execute("PRAGMA database_list").fetchone()[2])
            if "evals" in source.parts:
                raise RuntimeError("历史测评数据库只读归档，不自动替换 trace")
            backup_dir = source.parent / "backups"
            backup_dir.mkdir(exist_ok=True)
            backup = backup_dir / (source.stem + ".before-memory-trace." + datetime.now().strftime("%Y%m%dT%H%M%S%f") + source.suffix)
            with sqlite3.connect(backup) as target:
                conn.backup(target)
        if rebuild_memory:
            if conn.execute("SELECT 1 FROM jobs WHERE job_type NOT IN ('memory.extract','memory.feedback') LIMIT 1").fetchone():
                raise RuntimeError("旧队列存在非记忆任务，不能删除")
            if conn.execute("SELECT 1 FROM memory_cards UNION ALL SELECT 1 FROM turns LIMIT 1").fetchone():
                source=Path(conn.execute("PRAGMA database_list").fetchone()[2])
                if "evals" in source.parts:
                    raise RuntimeError("历史测评数据库只读归档，不自动重建")
                backup=source.with_name(source.stem+".pre_memory_minimal."+datetime.now().strftime("%Y%m%d-%H%M%S")+source.suffix)
                with sqlite3.connect(backup) as target:
                    conn.backup(target)
        # DDL 和版本记录在同一事务提交。
        if rename_eval or rebuild_memory:
            # 重建被引用的表时暂时关闭外键；提交前逐项校验，之后恢复。
            conn.execute('PRAGMA foreign_keys=OFF')
        try:
            conn.executescript('BEGIN IMMEDIATE;\n' + sql)
            if migrate_action_identity:
                from agent.core.action.storage.invocation_migration import migrate_invocation_contexts
                migrate_invocation_contexts(conn)
            if rename_eval:
                from .perception_eval_migration import migrate_eval_names
                migrate_eval_names(conn)
                if conn.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('评测命名迁移造成外键冲突')
            if rebuild_memory and conn.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('记忆重建造成外键冲突')
            if replace_memory_trace and conn.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('Memory Trace 迁移造成外键冲突')
            if rebuild_execution_trace and conn.execute('PRAGMA foreign_key_check').fetchone():
                raise RuntimeError('Memory execution trace migration caused a foreign key conflict')
            if split_documents:
                from .memory_document_migration import migrate_memory_documents
                migrate_memory_documents(conn)
                if conn.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('记忆文档迁移造成外键冲突')
            if merge_perception:
                from .perception_trace_migration import migrate_perception_traces
                migrate_perception_traces(conn)
                if conn.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('Perception Trace 迁移造成外键冲突')
            conn.execute('INSERT INTO schema_migrations VALUES (?,?,?)',
                         (path.stem, checksum, milliseconds()))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            if rename_eval or rebuild_memory:
                conn.execute('PRAGMA foreign_keys=ON')
