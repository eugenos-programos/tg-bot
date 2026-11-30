from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema


DialogKind = Literal["channel", "supergroup", "group", "private"]


class Channel(BaseModel):
    id: int
    title: str
    kind: DialogKind = "channel"


class PostImage(BaseModel):
    data: bytes
    mime_type: str


class Post(BaseModel):
    channel_id: int
    id: int
    published_at: datetime
    text: str
    url: str | None
    has_image: bool = False
    image: SkipJsonSchema[PostImage | None] = Field(default=None, exclude=True, repr=False)
