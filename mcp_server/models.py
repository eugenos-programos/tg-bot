from pydantic import BaseModel

from telegram_core.models import Post


class PostsPage(BaseModel):
    posts: list[Post]
    next_cursor: str | None


class PostCounts(BaseModel):
    unread_count: int
    posts_in_window: int | None
    unread_in_window: int | None


class ChannelStats(PostCounts):
    channel_id: int


class Stats(BaseModel):
    channels: list[ChannelStats]
    totals: PostCounts


class MarkReadResult(BaseModel):
    channel_id: int
    max_id: int
