"""Mailbox presentation and polling policies; credentials stay in environment/account files."""
from pydantic import Field
from agent.types.media import MediaConfig
from agent.types.config import PolicyConfig, PositiveInt


class MailConfig(PolicyConfig):
    body_chars: PositiveInt = 4000
    mails_per_poll: PositiveInt = 20
    every_minutes: PositiveInt = 30
    media: MediaConfig = Field(default_factory=MediaConfig)
