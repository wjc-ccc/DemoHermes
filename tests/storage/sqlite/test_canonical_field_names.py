"""Actual table names, API keys and links agree after a lossless rename."""
import re
import shutil
import json
from pathlib import Path

from agent.core.gateway.memory_trace_queries import resolve_source
from agent.core.storage.sqlite import migrations
from agent.core.storage.sqlite.catalog import list_catalog
from agent.core.storage.sqlite.runtime_storage import RuntimeStorage
from agent.types.memory.trace import MemoryRun, MemoryStep
from agent.types.memory.items import UserMemoryItem
from agent.types.memory.mutation import MemoryMutationItem


def test_every_table_column_is_english_snake_case_with_explicit_object_ids(tmp_path):
    storage = RuntimeStorage.open(tmp_path / 'agent.db', extra_schema_dirs=(
        Path('agent/core/action/storage/schema').resolve(),))
    catalog = list_catalog({'agent': storage.db.path})
    tables = catalog['databases'][0]['tables']
    for table in tables:
        for column in table['columns']:
            assert re.fullmatch(r'[a-z][a-z0-9]*(?:_[a-z0-9]+)*', column['name']), (table['name'], column['name'])
            assert column['name'] != 'id', table['name']
            assert not re.search(r'[\u3400-\u9fff]', column['group'])
    expected = {'memory_cards':'card_id', 'memory_jobs':'job_id', 'memory_documents':'document_id',
                'memory_traces':'trace_id', 'memory_runs':'run_id', 'audit_events':'audit_id'}
    for table in tables:
        if table['name'] in expected:
            assert next(column['name'] for column in table['columns'] if column['pk']) == expected[table['name']]


def test_legacy_model_inputs_only_serialize_canonical_names():
    run = MemoryRun(run_id='run',scope_key='scope',name='freeze',steps=(MemoryStep(step_id='step',name='read'),))
    payload = run.model_dump()
    assert payload['run_id']=='run' and payload['steps'][0]['step_id']=='step'
    assert not {'id','event_type','parent_id'} & payload.keys()
    card = UserMemoryItem(item_id='old-card', scope_key='scope', kind='ongoing_fact',
        slot_key='ongoing_fact:atlas:deadline', payload=dict(subject='Atlas', attribute='deadline', content='Wednesday'))
    assert card.model_dump()['card_id'] == 'old-card' and 'item_id' not in card.model_dump()
    command = MemoryMutationItem(operation='delete', item_id='old-card', expected_revision=1).command_payload()
    assert command['card_id'] == 'old-card' and 'item_id' not in command


def test_rename_preserves_records_references_and_document_version_foreign_keys(tmp_path, monkeypatch):
    schema = tmp_path / 'pre-rename'; schema.mkdir()
    for path in migrations._SCHEMA_DIR.glob('*.sql'):
        if path.stem < '020_canonical_field_names':
            shutil.copyfile(path, schema / path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrations, '_SCHEMA_DIR', schema)
        old = RuntimeStorage.open(tmp_path / 'agent.db')
    with old.db.write() as conn:
        conn.execute("INSERT INTO memory_cards(id,scope_key,kind,slot_key,payload_json,keywords_json,source_refs_json,status,revision,updated_at) "
            "VALUES ('card','scope','ongoing_fact','ongoing_fact:atlas:deadline',?,'[]','[]','active',1,1)",
            (json.dumps(dict(subject='Atlas',attribute='deadline',content='Wednesday')),))
        conn.execute("INSERT INTO memory_jobs(id,scope_key,job_type,status,input_json,available_at,created_at) VALUES ('job','scope','extract','pending','{}',1,1)")
        conn.execute("INSERT INTO memory_documents(id,scope_key,user_id,type,path,content_hash,last_loaded_at) VALUES ('doc','scope','user','long_term_fact','MEMORY.md','hash',1)")
        conn.execute("INSERT INTO memory_document_versions VALUES ('doc',1,'original body','hash','human','edit',NULL,1)")
        conn.execute("INSERT INTO memory_trace_events(id,job_id,event_type,status,created_at) VALUES ('parent','job','extract','running',1)")
        conn.execute("INSERT INTO memory_trace_events(id,parent_id,job_id,event_type,status,source_ref,created_at) VALUES ('child','parent','job','candidate','selected','card:card',2)")
        conn.execute("INSERT INTO audit_events VALUES ('audit','user','edit','card',NULL,'scope',1,'{}')")
        before = {table:conn.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() for table in (
            'memory_cards','memory_jobs','memory_documents','memory_document_versions','memory_trace_events','audit_events')}
    rename_schema=tmp_path/'rename-only'; rename_schema.mkdir()
    for path in migrations._SCHEMA_DIR.glob('*.sql'):
        if path.stem<'021_memory_execution_traces': shutil.copyfile(path,rename_schema/path.name)
    with monkeypatch.context() as patch:
        patch.setattr(migrations,'_SCHEMA_DIR',rename_schema)
        storage = RuntimeStorage.open(old.db.path)
    with storage.db.read() as conn:
        for table, rows in before.items():
            assert conn.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() == rows
        assert conn.execute('PRAGMA foreign_key_list(memory_document_versions)').fetchone()[4] == 'document_id'
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert resolve_source(conn, 'card:card',scope_key='scope')['record']['card_id'] == 'card'
        assert resolve_source(conn, 'job:job',scope_key='scope')['record']['job_id'] == 'job'
        assert resolve_source(conn, 'document:doc',scope_key='scope')['record']['document_id'] == 'doc'
        assert conn.execute("SELECT parent_event_id FROM memory_trace_events WHERE event_id='child'").fetchone()[0]=='parent'
    assert storage.memory.get('card').card_id == 'card'
    assert storage.memory_jobs.get('job').job_id == 'job'
    RuntimeStorage.open(storage.db.path)
