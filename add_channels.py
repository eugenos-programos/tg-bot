import argparse
import asyncio
from pathlib import Path
from tempfile import NamedTemporaryFile

import tomlkit
from pydantic import TypeAdapter
from telethon import utils
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT, Array

from telegram_core.client import dialog_peer
from telegram_core.models import Channel
from telegram_core.settings import PROJECT_DIR, create_telegram_client


def _replace_config(path: Path, content: str) -> None:
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def add_new_channels(path: Path, matches: list[Channel]) -> list[Channel]:
    if not matches:
        return []

    lock_path = path.with_suffix(".toml.lock")
    try:
        lock = lock_path.open("x")
    except FileExistsError as exc:
        raise RuntimeError(f"Config update is locked by {lock_path.name}.") from exc

    try:
        with lock:
            document = tomlkit.parse(path.read_bytes().decode("utf-8")) if path.exists() else tomlkit.document()
            if "channels" not in document:
                document["channels"] = tomlkit.aot()
            entries = document["channels"]
            if not isinstance(entries, (AoT, Array)):
                raise ValueError("channels.toml must contain an array named channels.")

            configured = TypeAdapter(list[Channel]).validate_python(entries.unwrap())
            known_ids = {utils.get_peer_id(dialog_peer(channel)) for channel in configured}
            by_id = {channel.id: channel for channel in configured}
            added = []
            for channel in matches:
                key = utils.get_peer_id(dialog_peer(channel))
                if key in known_ids:
                    continue
                existing = by_id.get(channel.id)
                if existing is not None:
                    raise ValueError(
                        f"Telegram ID {channel.id} is already used for {existing.title!r}. "
                        "Use the signed ID for the channel in channels.toml before adding this dialog."
                    )
                entry = tomlkit.table() if isinstance(entries, AoT) else tomlkit.inline_table()
                entry.update(channel.model_dump())
                entries.append(entry)
                known_ids.add(key)
                by_id[channel.id] = channel
                added.append(channel)

            if added:
                _replace_config(path, document.as_string())
            return added
    finally:
        lock_path.unlink()


async def _find_channels(query: str, *, login: bool) -> list[Channel]:
    telegram = create_telegram_client([])
    if login:
        await telegram.run()
    async with telegram:
        return await telegram.find_dialogs(query)


def main() -> None:
    parser = argparse.ArgumentParser(description="Add Telegram dialogs to channels.toml by partial title.")
    parser.add_argument("query", nargs="?", help="Part of a dialog title, ignoring case.")
    parser.add_argument("--login", action="store_true", help="Authorize the Telegram session interactively first.")
    args = parser.parse_args()

    try:
        query = (args.query if args.query is not None else input("Part of a dialog title: ")).strip()
        if not query:
            raise ValueError("Enter part of a dialog title.")
        matches = asyncio.run(_find_channels(query, login=args.login))
        added = add_new_channels(PROJECT_DIR / "channels.toml", matches)
    except (OSError, ValueError, RuntimeError, EOFError, TOMLKitError) as exc:
        parser.error(str(exc))

    if not matches:
        print("No Telegram dialogs matched the title.")
    elif not added:
        print("All matching dialogs are already in channels.toml.")
    else:
        for channel in added:
            print(f"{channel.id}\t{channel.kind}\t{channel.title}")
        print(f"Added {len(added)} of {len(matches)} matching dialogs to channels.toml.")


if __name__ == "__main__":
    main()
