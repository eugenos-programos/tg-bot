import os
from logging import getLogger
from pathlib import Path

from dotenv import load_dotenv

from .client import TelegramClient
from .models import Channel


PROJECT_DIR = Path(__file__).resolve().parent.parent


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
