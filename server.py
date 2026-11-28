import os
import tomllib
from base64 import b64encode, urlsafe_b64decode, urlsafe_b64encode
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from logging import getLogger
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import AwareDatetime, BaseModel, PositiveInt, StrictInt, TypeAdapter

from TelegramClient import TelegramClient
from message_filters import MessageFilters, TimeWindow
from models import Channel, ChannelStats, MarkReadResult, Post, PostCounts, PostsPage, Stats


PROJECT_DIR = Path(__file__).resolve().parent
POSTS_PAGE_SIZE = 50


class _PostsCursor(BaseModel):
    channel_ids: list[int]
    unread_only: bool
    last_n: int | None
    hours: int | None
    as_of: AwareDatetime
    last_published_at: AwareDatetime
    last_channel_id: int
    last_post_id: PositiveInt
    returned: PositiveInt


def _select_channels(telegram: TelegramClient, channel_ids: list[int] | None) -> list[Channel]:
    channels = telegram.list_allowed_channels()
    if channel_ids is None:
        return channels

    by_id = {channel.id: channel for channel in channels}
    selected = []
    for channel_id in dict.fromkeys(channel_ids):
        if channel_id not in by_id:
            raise PermissionError(f"Dialog ID {channel_id} is not allowed. Use list_channels to see allowed dialogs.")
        selected.append(by_id[channel_id])
    return selected


def _decode_posts_cursor(cursor: str) -> _PostsCursor:
    try:
        return _PostsCursor.model_validate_json(urlsafe_b64decode(cursor))
    except ValueError as exc:
        raise ValueError("Invalid cursor. Start a new list_posts request without a cursor.") from exc


def _post_order(post: Post) -> tuple[datetime, int, int]:
    return post.published_at, post.channel_id, post.id


def _history_offset(channel_id: int, cursor: _PostsCursor | None) -> tuple[int, datetime | None]:
    if cursor is None:
        return 0, None
    if channel_id == cursor.last_channel_id:
        return cursor.last_post_id, None
    if channel_id > cursor.last_channel_id:
        return 0, cursor.last_published_at
    # Telegram's date offset is exclusive and timestamps have second precision.
    return 0, cursor.last_published_at + timedelta(seconds=1)


def create_telegram_client(
    channels: list[Channel], *, session_string: str | None = None,
) -> TelegramClient:
    load_dotenv(PROJECT_DIR / ".env")
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not api_id.isascii() or not api_id.isdecimal() or int(api_id) <= 0 or not api_hash:
        raise ValueError("Set a positive TELEGRAM_API_ID and a TELEGRAM_API_HASH in .env or the environment.")

    session_path = None
    if session_string is None:
        default_session = ".telegram/telegram.session"
        session_path = PROJECT_DIR / Path(os.environ.get("TELEGRAM_SESSION") or default_session).expanduser()
    return TelegramClient(
        channels,
        getLogger(__name__),
        api_id=int(api_id),
        api_hash=api_hash,
        session_path=session_path,
        session_string=session_string,
    )


@asynccontextmanager
async def telegram_lifespan(_server: MCPServer) -> AsyncGenerator[TelegramClient, None]:
    with (PROJECT_DIR / "channels.toml").open("rb") as config:
        channels = TypeAdapter(list[Channel]).validate_python(tomllib.load(config).get("channels", []))

    async with create_telegram_client(channels) as telegram:
        yield telegram


mcp = MCPServer("Telegram Digest", lifespan=telegram_lifespan)


@mcp.tool()
async def list_channels(ctx: Context[TelegramClient]) -> list[Channel]:
    """Return IDs, titles and kinds of allowed channels, groups and private chats."""
    return ctx.request_context.lifespan_context.list_allowed_channels()


@mcp.tool()
async def list_posts(
    ctx: Context[TelegramClient],
    channel_ids: list[int] | None = None,
    unread_only: bool = False,
    last_n: int | None = None,
    hours: int | None = None,
    cursor: str | None = None,
) -> Annotated[CallToolResult, PostsPage]:
    """Return messages from allowed channels, groups and private chats, newest first.

    The response includes UTC dates, text or captions, links when available, and
    attached images labelled with their dialog ID and message ID. Analyze the
    attached images together with their corresponding text.
    Omit channel_ids to use all allowed dialogs. Reject any supplied dialog ID
    outside the allowlist before fetching data. unread_only uses the Telegram
    account's read state without marking messages as read. hours filters by age.
    last_n caps the filtered results across all selected dialogs. Each page
    contains up to 50 posts. Use
    next_cursor with the same filters to fetch the next page.
    Supply last_n, hours, or unread_only=true to bound the selection.
    """
    telegram = ctx.request_context.lifespan_context
    try:
        filters = MessageFilters(window=TimeWindow(hours), last_n=last_n, unread_only=unread_only)
        channels = _select_channels(telegram, channel_ids)
        selected_ids = sorted(channel.id for channel in channels)
        now = datetime.now(UTC)
        position = _decode_posts_cursor(cursor) if cursor is not None else None
        if position is not None and (
            (position.channel_ids, position.unread_only, position.last_n, position.hours)
            != (selected_ids, unread_only, last_n, hours)
            or position.last_channel_id not in selected_ids
            or not position.last_published_at <= position.as_of <= now
            or (last_n is not None and position.returned >= last_n)
        ):
            raise ValueError("The cursor does not match this request. Use the same channels and filters or start a new request.")

        as_of = position.as_of if position is not None else now
        returned = position.returned if position is not None else 0
        remaining = last_n - returned if last_n is not None else None
        page_size = POSTS_PAGE_SIZE if remaining is None else min(POSTS_PAGE_SIZE, remaining)
        can_continue = remaining is None or remaining > page_size
        fetch_limit = page_size + int(can_continue)

        candidates = []
        for channel in channels:
            offset_id, offset_date = _history_offset(channel.id, position)
            candidates.extend(await telegram.extract_channel_messages(
                channel,
                filters=filters,
                page_limit=fetch_limit,
                as_of=as_of,
                offset_id=offset_id,
                offset_date=offset_date,
            ))
    except (ValueError, PermissionError) as exc:
        raise ToolError(str(exc)) from exc

    candidates.sort(key=_post_order, reverse=True)
    posts = candidates[:page_size]
    next_cursor = None
    if can_continue and len(candidates) > page_size:
        last_post = posts[-1]
        next_position = _PostsCursor(
            channel_ids=selected_ids,
            unread_only=unread_only,
            last_n=last_n,
            hours=hours,
            as_of=as_of,
            last_published_at=last_post.published_at,
            last_channel_id=last_post.channel_id,
            last_post_id=last_post.id,
            returned=returned + len(posts),
        )
        next_cursor = urlsafe_b64encode(next_position.model_dump_json().encode()).decode("ascii")
    page = PostsPage(posts=posts, next_cursor=next_cursor)
    content: list[TextContent | ImageContent] = [TextContent(type="text", text=page.model_dump_json())]
    for post in posts:
        if not post.has_image:
            continue
        label = f"Image for dialog {post.channel_id}, message {post.id}"
        if post.image is None:
            content.append(TextContent(type="text", text=f"{label} is unavailable or unsupported."))
            continue
        content.append(TextContent(type="text", text=label))
        content.append(ImageContent(
            type="image",
            data=b64encode(post.image.data).decode("ascii"),
            mime_type=post.image.mime_type,
        ))
    return CallToolResult(content=content, structured_content=page.model_dump(mode="json"))


@mcp.tool()
async def get_stats(
    ctx: Context[TelegramClient],
    channel_ids: list[int] | None = None,
    hours: int | None = None,
) -> Stats:
    """Return per-dialog and total message counts without message content.

    Omit channel_ids to use all allowed dialogs. Reject any supplied dialog ID
    outside the allowlist before fetching data. unread_count covers all unread
    messages according to Telegram. When hours is set, include all messages and
    unread messages in that window. Otherwise, both window counts are null.
    """
    telegram = ctx.request_context.lifespan_context
    channel_stats: list[ChannelStats] = []
    as_of = datetime.now(UTC)
    try:
        all_time = TimeWindow()
        window = all_time if hours is None else TimeWindow(hours)
        for channel in _select_channels(telegram, channel_ids):
            unread = await telegram.count_channel_messages(channel, unread_only=True, window=all_time)
            posts_in_window = unread_in_window = None
            if hours is not None:
                posts_in_window = await telegram.count_channel_messages(channel, window=window, as_of=as_of)
                unread_in_window = await telegram.count_channel_messages(
                    channel, unread_only=True, window=window, as_of=as_of,
                )
            channel_stats.append(ChannelStats(
                channel_id=channel.id,
                unread_count=unread,
                posts_in_window=posts_in_window,
                unread_in_window=unread_in_window,
            ))
    except (ValueError, PermissionError) as exc:
        raise ToolError(str(exc)) from exc

    totals = PostCounts(
        unread_count=sum(channel.unread_count for channel in channel_stats),
        posts_in_window=sum(channel.posts_in_window or 0 for channel in channel_stats) if hours is not None else None,
        unread_in_window=sum(channel.unread_in_window or 0 for channel in channel_stats) if hours is not None else None,
    )
    return Stats(channels=channel_stats, totals=totals)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True))
async def mark_read(ctx: Context[TelegramClient], channel_id: int, max_id: StrictInt) -> MarkReadResult:
    """Mark all messages through max_id, inclusive, as read in an allowed Telegram dialog.

    This changes the account's read status. Call only when the user asks to mark
    messages as read. Use the ID of the most recent message they want to mark.
    Older unread messages in the same dialog are marked even if they were not
    included in a digest. max_id must be a positive Telegram message ID.
    """
    telegram = ctx.request_context.lifespan_context
    try:
        await telegram.mark_read(channel_id, max_id)
    except (ValueError, PermissionError) as exc:
        raise ToolError(str(exc)) from exc
    return MarkReadResult(channel_id=channel_id, max_id=max_id)
