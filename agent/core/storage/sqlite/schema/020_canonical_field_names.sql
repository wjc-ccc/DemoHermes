-- Keep primary keys and references in the same domain-qualified snake_case.
ALTER TABLE memory_cards RENAME COLUMN id TO card_id;
ALTER TABLE memory_jobs RENAME COLUMN id TO job_id;
ALTER TABLE memory_documents RENAME COLUMN id TO document_id;
ALTER TABLE memory_trace_events RENAME COLUMN id TO event_id;
ALTER TABLE memory_trace_events RENAME COLUMN parent_id TO parent_event_id;
ALTER TABLE audit_events RENAME COLUMN id TO audit_id;
