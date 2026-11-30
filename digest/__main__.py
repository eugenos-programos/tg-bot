import argparse
import asyncio
import json
import os
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import TypeAdapter
from telethon.errors import RPCError

from telegram_core.models import Channel
from telegram_core.settings import create_telegram_client


class DigestError(Exception):
    pass


def required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise DigestError(f"Missing {name}.")
    return value


async def collect_posts() -> list[dict]:
    document = tomllib.loads(required_env("TELEGRAM_CHANNELS_TOML"))
    channels = TypeAdapter(list[Channel]).validate_python(document.get("channels", []))
    if not channels or any(channel.kind != "channel" for channel in channels):
        raise DigestError("TELEGRAM_CHANNELS_TOML must contain at least one channel and only channels.")

    as_of = datetime.now(UTC)
    session = required_env("TELEGRAM_SESSION_STRING").strip()
    async with create_telegram_client(channels, session_string=session) as telegram:
        posts = []
        for channel in telegram.list_allowed_channels():
            history = await telegram.extract_channel_messages(
                channel, n_last_hours=24, as_of=as_of, include_images=False,
            )
            posts.extend({
                "channel": channel.title,
                "published_at": post.published_at.isoformat(),
                "text": post.text,
                "url": post.url,
            } for post in history if post.text.strip())
    return sorted(posts, key=lambda post: post["published_at"], reverse=True)


def send_digest(path: Path) -> None:
    token = required_env("TELEGRAM_BOT_TOKEN").strip()
    chat_ids = required_env("TELEGRAM_CHAT_ID").split(",")
    digest = path.read_text(encoding="utf-8").strip()
    if not digest:
        raise DigestError("The digest is empty.")
    if len(digest.encode("utf-16-le")) // 2 > 4096:
        raise DigestError("The digest exceeds Telegram's message limit.")

    for chat_id in chat_ids:
        request = Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({
                "chat_id": chat_id,
                "text": digest,
                "link_preview_options": {"is_disabled": True},
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise DigestError(f"Telegram Bot API returned HTTP {exc.code}.") from None
        except (URLError, OSError) as exc:
            raise DigestError(f"Telegram Bot API request failed ({type(exc).__name__}).") from None
        if not result.get("ok"):
            raise DigestError("Telegram Bot API did not confirm delivery.")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("step", choices=("collect", "send"))
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        if args.step == "collect":
            posts = asyncio.run(collect_posts())
            args.path.write_text(json.dumps(posts, ensure_ascii=False), encoding="utf-8")
            print(f"Collected {len(posts)} posts with text or captions.")
        else:
            send_digest(args.path)
            print("Telegram confirmed delivery.")
    except DigestError as exc:
        parser.exit(1, f"Digest {args.step} failed: {exc}\n")
    except (ValueError, OSError, RPCError, RuntimeError) as exc:
        # Config parsing and network exceptions can contain input data or credentials.
        parser.exit(1, f"Digest {args.step} failed: {type(exc).__name__}.\n")


if __name__ == "__main__":
    main()
