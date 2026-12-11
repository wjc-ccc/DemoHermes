"""面向新提取协议的少量纯内存来源夹具。"""
from agent.types.conversation import Session,Message
from agent.types.memory.source import TurnRecord
from agent.types.memory.scope import IdentityScope

class EmptyCards:
    def search(self,*args,**kwargs): return ()


def source_batch(text="以后请用中文回答"):
    scope = IdentityScope(user_id="u1")
    session=Session(
        session_id="s1", scope_key=scope.storage_key,
        organization_id=scope.organization_id, tenant_id=scope.tenant_id,
        user_id=scope.user_id, project_id=scope.project_id,
    )
    session.add_message(Message(message_id="m1",role="user",content_text=text,created_at=1000))
    record=TurnRecord(turn_id="t1",session_id="s1",user_message_id="m1",started_at=1000,finished_at=1001,status="completed")
    return (record,),(session,)
