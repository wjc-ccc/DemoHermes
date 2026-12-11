"""memory / scope 数据契约。"""
from __future__ import annotations
import hashlib
import json
from pydantic import BaseModel, ConfigDict


## 用户级别的身份认证   用于 session  turn   memory等等字段的scope认证
class IdentityScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    organization_id: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    project_id: str | None = None

    def identity_payload(self) -> dict[str, str | None]:
        """返回稳定字段顺序的 scope 身份"""

        return {
            "organization_id": self.organization_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "project_id": self.project_id,
        }

    @property
    def storage_key(self) -> str:
        payload = json.dumps(
            self.identity_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @property
    def scope_kind(self) -> str:
        return "personal" if self.user_id is not None else "group"


class ScopeKeyMismatch(ValueError):
    """四列身份的哈希与已保存的 scope_key 不一致。"""


def is_identity_scope(value: object) -> bool:
    return isinstance(value, IdentityScope)


def is_personal_scope(scope: object) -> bool:
    """有 user_id 的个人身份。群聊 scope 合法，但不是个人身份。"""
    return isinstance(scope, IdentityScope) and scope.user_id is not None


def require_scope_key(scope: IdentityScope, storage_key: str) -> IdentityScope:
    """重建后的身份必须对得上库里的 scope_key。"""
    if not is_identity_scope(scope) or scope.storage_key != storage_key:
        raise ScopeKeyMismatch("scope columns do not match scope_key")
    return scope


def scope_of(session) -> IdentityScope:
    """用会话上的四列和 scope_key 还原身份。对不上就拒绝。"""
    return scope_from_columns(
        organization_id=session.organization_id, tenant_id=session.tenant_id,
        user_id=session.user_id, project_id=session.project_id, storage_key=session.scope_key,
    )


def scope_from_columns(
    *,
    organization_id: str | None,
    tenant_id: str | None,
    user_id: str | None,
    project_id: str | None,
    storage_key: str,
) -> IdentityScope:
    scope = IdentityScope(
        organization_id=organization_id,
        tenant_id=tenant_id,
        user_id=user_id,
        project_id=project_id,
    )
    return require_scope_key(scope, storage_key)
