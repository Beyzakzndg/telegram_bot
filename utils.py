"""Uygulamanın ortak yardımcı fonksiyonlarını içerir."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import Bot
from telegram.error import BadRequest, Forbidden, TelegramError

from config import Settings

LOGGER_NAME = "telegram_membership_bot"


def configure_logging(log_path: Path) -> None:
    """Konsol ve dönen dosya loglayıcılarını yapılandırır."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(funcName)s:%(lineno)d | %(message)s"
    )
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.setLevel(logging.DEBUG)
    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.INFO)


def utc_now() -> datetime:
    """Saat dilimi bilgili güncel UTC zamanını döndürür."""
    return datetime.now(timezone.utc)


def calculate_membership_end(
    start_date: datetime,
    settings: Settings,
) -> datetime:
    """Test veya üretim ayarına göre üyelik bitişini hesaplar."""
    if settings.test_minutes > 0:
        return start_date + timedelta(minutes=settings.test_minutes)
    return start_date + timedelta(days=settings.membership_days)


def format_datetime(value: datetime | str, timezone_info: ZoneInfo) -> str:
    """ISO veya datetime değerini Türkiye saatinde biçimlendirir."""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed.astimezone(timezone_info).strftime("%d.%m.%Y %H:%M")


def display_username(username: str | None) -> str:
    """Kullanıcı adını Telegram gösterimine uygun biçimler."""
    return f"@{username}" if username else "Kullanıcı adı bulunmuyor"


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Uzun metni Telegram sınırını aşmayacak parçalara böler."""
    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(block) > limit:
            chunks.append(block[:limit])
            block = block[limit:]
        current = block
    if current:
        chunks.append(current)
    return chunks


async def write_health_status(
    healthcheck_path: Path,
    status: str,
    detail: str = "",
) -> None:
    """Healthcheck durumunu atomik biçimde JSON dosyasına yazar."""

    def _write() -> None:
        healthcheck_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = healthcheck_path.with_suffix(".tmp")
        payload = {
            "status": status,
            "updated_at": utc_now().isoformat(),
            "detail": detail,
        }
        temporary_path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        temporary_path.replace(healthcheck_path)

    await asyncio.to_thread(_write)


async def remove_user_from_group(
    bot: Bot,
    group_id: int,
    user_id: int,
) -> tuple[bool, str]:
    """Kullanıcıyı ban/unban yöntemiyle gruptan çıkarır."""
    logger = logging.getLogger(LOGGER_NAME)
    try:
        await bot.ban_chat_member(chat_id=group_id, user_id=user_id)
        await bot.unban_chat_member(
            chat_id=group_id,
            user_id=user_id,
            only_if_banned=True,
        )
        logger.debug("Kullanıcı çıkarıldı | user_id=%s", user_id)
        return True, "Kullanıcı gruptan çıkarıldı."
    except Forbidden:
        logger.exception(
            "Kullanıcı çıkarılamadı: Bot grupta yönetici değil veya "
            "kullanıcıları yasaklama yetkisi yok | user_id=%s",
            user_id,
        )
        return (
            False,
            (
                "Bot grupta yönetici değil veya kullanıcıları yasaklama "
                "yetkisine sahip değil."
            ),
        )
    except BadRequest as exc:
        logger.exception(
            "Telegram kullanıcı çıkarma isteğini reddetti | user_id=%s",
            user_id,
        )
        return False, f"Telegram isteği reddetti: {exc}"
    except TelegramError as exc:
        logger.exception(
            "Kullanıcı çıkarılırken Telegram hatası | user_id=%s",
            user_id,
        )
        return False, f"Telegram hatası: {exc}"
