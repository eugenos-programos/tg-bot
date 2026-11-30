import argparse
import asyncio
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from logging import Logger, getLogger
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient as MTProtoClient
from telethon import errors, functions, types, utils
from telethon.sessions import StringSession

from .message_filters import MessageFilters, TimeWindow
from .models import Channel, DialogKind, Post, PostImage


_DialogEntity = types.Channel | types.Chat | types.User
_Peer = types.PeerChannel | types.PeerChat | types.PeerUser
_PEER_TYPES = {
    "channel": types.PeerChannel,
    "supergroup": types.PeerChannel,
    "group": types.PeerChat,
    "private": types.PeerUser,
}


def dialog_peer(dialog: Channel) -> _Peer:
    raw_id, id_type = utils.resolve_id(dialog.id)
    peer_type = _PEER_TYPES[dialog.kind]
    legacy_channel = dialog.kind == "channel" and dialog.id > 0
    if raw_id <= 0 or (id_type is not peer_type and not legacy_channel):
        raise ValueError(f"Telegram ID {dialog.id} does not match dialog kind {dialog.kind}.")
    return peer_type(raw_id)


def _dialog_kind(entity: object) -> DialogKind | None:
    if isinstance(entity, types.Channel) and not entity.left:
        if entity.broadcast:
            return "channel"
        if entity.megagroup:
            return "supergroup"
    if isinstance(entity, types.Chat) and not entity.left and not entity.deactivated:
        return "group"
    if isinstance(entity, types.User):
        return "private"
    return None


def _has_image(message: types.Message) -> bool:
    media = message.media
    if isinstance(media, types.MessageMediaPhoto):
        return isinstance(media.photo, types.Photo)
    if isinstance(media, types.MessageMediaDocument) and isinstance(media.document, types.Document):
        return media.document.mime_type.lower().startswith("image/")
    return False


def _image_mime_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class TelegramClient:
    def __init__(
        self,
        allowed_channels: list[Channel],
        logger: Logger,
        *,
        api_id: int,
        api_hash: str,
        session_path: Path | None = None,
        session_string: str | None = None,
    ) -> None:
        self._logger = logger
        self._allowed_channels: dict[int, Channel] = {}
        for channel in allowed_channels:
            dialog_peer(channel)
            existing = self._allowed_channels.get(channel.id)
            if existing is not None and existing.kind != channel.kind:
                raise ValueError(f"Telegram ID {channel.id} is ambiguous. Use the signed ID for the channel.")
            self._allowed_channels[channel.id] = channel.model_copy()
        if (session_path is None) == (session_string is None):
            raise ValueError("Specify exactly one Telegram session.")
        if session_path is not None:
            session = session_path.expanduser()
            session.parent.mkdir(parents=True, exist_ok=True)
        else:
            session = StringSession(session_string)
        self._client = MTProtoClient(session, api_id, api_hash, receive_updates=False)

    async def run(self, *, cache_dialogs: bool = False) -> None:
        """Create the local user session interactively before running the app."""
        try:
            await self._client.start()
            account = await self._client.get_me()
            if account is None or account.bot:
                raise RuntimeError("The session must belong to a Telegram user account.")
            if cache_dialogs:
                async for _ in self._client.iter_dialogs():
                    pass
        finally:
            await self._client.disconnect()

    async def __aenter__(self) -> "TelegramClient":
        try:
            await self._client.connect()
            account = await self._client.get_me()
            if account is None or account.bot:
                raise RuntimeError("A Telegram user session is required. Run add_channels.py --login first.")
            if isinstance(self._client.session, StringSession):
                # StringSession restores authentication but starts with an empty entity cache.
                async for _ in self._client.iter_dialogs():
                    pass
        except BaseException:
            await self._client.disconnect()
            raise
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await self._client.disconnect()

    def list_allowed_channels(self) -> list[Channel]:
        return [channel.model_copy() for channel in self._allowed_channels.values()]

    async def find_dialogs(self, query: str) -> list[Channel]:
        """Look up cloud dialog IDs for local configuration."""
        term = query.strip().casefold()
        if not term:
            raise ValueError("Enter part of a dialog title.")
        matches = []
        async for dialog in self._client.iter_dialogs():
            entity = dialog.entity
            kind = _dialog_kind(entity)
            if kind is None:
                continue
            title = utils.get_display_name(entity)
            if term in title.casefold():
                matches.append(Channel(id=utils.get_peer_id(entity), title=title, kind=kind))
        return matches

    def _require_allowed_channel(self, channel_id: int) -> Channel:
        channel = self._allowed_channels.get(channel_id)
        if channel is None:
            message = f"Dialog ID {channel_id} is not allowed. Use list_channels to see allowed dialogs."
            self._logger.warning(message)
            raise PermissionError(message)
        return channel

    async def extract_channel_messages(
        self,
        channel: Channel,
        n_messages: int | None = None,
        unread_only: bool = False,
        n_last_hours: int | None = None,
        *,
        as_of: datetime | None = None,
        offset_id: int = 0,
        offset_date: datetime | None = None,
        filters: MessageFilters | None = None,
        page_limit: int | None = None,
        include_images: bool = True,
    ) -> list[Post]:
        configured = self._require_allowed_channel(channel.id)
        if filters is None:
            filters = MessageFilters(window=TimeWindow(n_last_hours), last_n=n_messages, unread_only=unread_only)
        if page_limit is not None and page_limit <= 0:
            raise ValueError("The page limit must be greater than zero.")
        limit = page_limit if page_limit is not None else filters.last_n
        entity = await self._resolve_dialog(configured)
        base_url = None
        if isinstance(entity, types.Channel):
            base_url = f"https://t.me/{entity.username}" if entity.username else f"https://t.me/c/{entity.id}"
        posts = []
        async for message in self._iter_posts(
            entity, filters.unread_only, filters.window.hours,
            as_of=as_of, offset_id=offset_id, offset_date=offset_date,
        ):
            has_image = _has_image(message)
            image = await self._download_image(message, channel.id) if has_image and include_images else None
            posts.append(Post(
                channel_id=channel.id,
                id=message.id,
                published_at=message.date.astimezone(UTC),
                text=message.message or "",
                url=f"{base_url}/{message.id}" if base_url else None,
                has_image=has_image,
                image=image,
            ))
            if len(posts) == limit:
                break
        return posts

    async def _download_image(self, message: types.Message, channel_id: int) -> PostImage | None:
        try:
            data = await self._client.download_media(message, file=bytes)
        except (OSError, errors.RPCError) as exc:
            self._logger.warning(
                "Image download failed for dialog %s message %s (%s).",
                channel_id, message.id, type(exc).__name__,
            )
            return None

        if isinstance(data, bytes) and (mime_type := _image_mime_type(data)) is not None:
            return PostImage(data=data, mime_type=mime_type)
        return None

    async def count_channel_messages(
        self,
        channel: Channel,
        unread_only: bool = False,
        n_last_hours: int | None = None,
        *,
        as_of: datetime | None = None,
        window: TimeWindow | None = None,
    ) -> int:
        configured = self._require_allowed_channel(channel.id)
        if window is None:
            window = TimeWindow(n_last_hours)
        entity = await self._resolve_dialog(configured)
        if window.hours is None:
            if unread_only:
                return (await self._get_dialog_state(entity)).unread_count
            return (await self._client.get_messages(entity, limit=0)).total

        count = 0
        async for _ in self._iter_posts(entity, unread_only, window.hours, as_of=as_of):
            count += 1
        return count

    async def mark_read(self, channel_id: int, max_id: int) -> None:
        configured = self._require_allowed_channel(channel_id)
        if type(max_id) is not int or not 0 < max_id <= 2**31 - 1:
            raise ValueError("max_id must be a positive Telegram message ID.")

        entity = await self._resolve_dialog(configured)
        acknowledged = await self._client.send_read_acknowledge(entity, max_id=max_id)
        if acknowledged is False:
            raise ValueError(f"Telegram did not confirm the read acknowledgement for dialog {channel_id}.")

    async def _resolve_dialog(self, dialog: Channel) -> _DialogEntity:
        expected = dialog_peer(dialog)
        expected_id = utils.get_peer_id(expected)
        try:
            peer = await self._client.get_input_entity(expected)
        except ValueError as exc:
            raise ValueError(
                f"Telegram could not resolve dialog ID {dialog.id}. Check that you have access "
                "and run add_channels.py to cache your dialogs."
            ) from exc
        if isinstance(peer, types.InputPeerSelf) and isinstance(expected, types.PeerUser):
            entity = await self._client.get_me()
        elif isinstance(peer, (types.InputPeerChannel, types.InputPeerChat, types.InputPeerUser)) and utils.get_peer_id(peer) == expected_id:
            entity = await self._client.get_entity(peer)
        else:
            raise ValueError(f"Telegram did not resolve dialog ID {dialog.id} to the expected peer.")

        if not isinstance(entity, (types.Channel, types.Chat, types.User)) or (
            _dialog_kind(entity) != dialog.kind or utils.get_peer_id(entity) != expected_id
        ):
            raise ValueError(f"Telegram ID {dialog.id} is not an accessible {dialog.kind} dialog.")
        return entity

    async def _get_dialog_state(self, entity: _DialogEntity) -> types.Dialog:
        expected_id = utils.get_peer_id(entity)
        peer = types.InputDialogPeer(utils.get_input_peer(entity))
        result = await self._client(functions.messages.GetPeerDialogsRequest([peer]))
        for dialog in result.dialogs:
            if isinstance(dialog, types.Dialog) and utils.get_peer_id(dialog.peer) == expected_id:
                return dialog
        raise ValueError(f"Telegram returned no read state for dialog ID {expected_id}.")

    async def _iter_posts(
        self,
        entity: _DialogEntity,
        unread_only: bool,
        n_last_hours: int | None,
        *,
        as_of: datetime | None = None,
        offset_id: int = 0,
        offset_date: datetime | None = None,
    ) -> AsyncIterator[types.Message]:
        since = None
        if n_last_hours is not None:
            until = as_of if as_of is not None else datetime.now(UTC)
            hours_since_epoch = int(until.timestamp() // 3600) + 1
            since = until - timedelta(hours=min(n_last_hours, hours_since_epoch))

        min_id = 0
        if unread_only:
            dialog = await self._get_dialog_state(entity)
            if dialog.unread_count == 0:
                return
            min_id = dialog.read_inbox_max_id

        async for message in self._client.iter_messages(
            entity, min_id=min_id, offset_id=offset_id, offset_date=offset_date,
        ):
            if as_of is not None and message.date > as_of:
                continue
            if since is not None and message.date < since:
                break
            if isinstance(message, types.Message) and (not unread_only or not message.out):
                yield message
