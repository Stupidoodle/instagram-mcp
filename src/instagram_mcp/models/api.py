"""What the bridge's HTTP routes take and answer, as JSON."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class SentAnswer(BaseModel):
    """A message that went out."""

    success: bool = True
    message_id: str | None = Field(..., description="The new message's id")
    timestamp: datetime | None = Field(
        default=None, description="When Instagram took it, local time with its offset"
    )
