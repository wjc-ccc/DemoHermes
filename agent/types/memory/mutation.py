"""卡片修改只携带定位、正文变更和关键词。"""
from typing import Literal
from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class MemoryMutationItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: Literal["update", "delete"]
    card_id: str = Field(validation_alias=AliasChoices("card_id", "item_id"))
    expected_revision: int
    payload: dict[str, str] | None = None
    keywords: tuple[str, ...] | None = None

    def command_payload(self):
        return self.model_dump(mode="json", exclude_none=True)
