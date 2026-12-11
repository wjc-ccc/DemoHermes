"""记忆领域的轮次写入；调用方持有事务，卡片、曝光、作业和证据一起提交。"""
from agent.types.memory.trace import MemoryStep, trace_identity


class MemoryTurnCommitter:
    def __init__(self, *, jobs, scheduler, card_mutator):
        self.jobs = jobs
        self.scheduler = scheduler
        self.card_mutator = card_mutator

    def apply_turn(self, conn, session, turn, *, scope, on_mutation=None):
        from agent.core.storage.sqlite.memory_store import read_user_memory
        from agent.core.storage.sqlite.memory_trace_store import put_run
        changes = []
        if self.card_mutator is not None and turn.status == "completed":
            for call in session.tool_calls:
                if call.turn_id != turn.turn_id or not call.ok or call.pending_mutation is None:
                    continue
                source_id = turn.user_message_id
                if call.action_evidence is not None:
                    source_id = call.action_evidence.source_message_id
                mutation = call.pending_mutation
                previous = read_user_memory(conn, mutation.card_id, scope_key=scope.storage_key)
                item = self.card_mutator.apply(conn, scope, source_id, mutation)
                changes.append(MemoryStep(step_id=trace_identity("memory-edit", call.tool_call_id),
                    name="memory.edit_commit", started_at=turn.finished_at, finished_at=turn.finished_at,
                    duration_ms=0, status="succeeded",
                    source_refs=("tool:" + call.tool_call_id, "card:" + item.card_id), turn_ids=(turn.turn_id,),
                    inputs=dict(source_ref="card:" + item.card_id, source_version=str(previous.revision),
                                previous=previous.model_dump(mode="json", exclude={"embedding"})),
                    outputs=dict(source_ref="card:" + item.card_id, source_version=str(item.revision),
                                 saved=item.model_dump(mode="json", exclude={"embedding"}))))
                if on_mutation is not None:
                    on_mutation(conn, call, item)
        source = next((message for message in session.messages
                       if message.message_id == turn.user_message_id and message.role == "user"), None)
        for exposure in source.memory_exposures if source is not None else ():
            context = exposure["context"]
            self.jobs.record_exposure(conn, scope=scope, card_id=exposure["card_id"],
                card_revision=exposure["card_revision"], turn_id=turn.turn_id,
                model_key=exposure["model_key"], visible_content=exposure["card_content"],
                first_iteration=context["first_iteration"], after_seq=context["after_seq"])
        if self.scheduler is not None:
            self.scheduler.record_turn(conn, scope.storage_key, status=turn.status)
        if turn.memory_run is not None:
            run = turn.memory_run.model_copy(update={"steps": (*turn.memory_run.steps, *changes)})
            put_run(conn, run, turn_ids=(turn.turn_id,), source_refs=("turn:" + turn.turn_id,))

    def on_session_reset(self, conn, session, *, scope):
        if self.scheduler is not None:
            self.scheduler.flush_scope(conn, scope.storage_key, trigger_type="reset")
