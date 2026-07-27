"""Uygulama başlangıcındaki production kontrollerini yürütür."""

from __future__ import annotations

import logging
from typing import Final

from telegram import Bot, ChatMember
from telegram.error import (
    BadRequest,
    Forbidden,
    InvalidToken,
    NetworkError,
    TelegramError,
)

from config import Settings
from database import Database
from utils import LOGGER_NAME

logger = logging.getLogger(LOGGER_NAME)

# GEÇİCİ: Gerçek grup ID'si /grupid ile öğrenildikten ve TARGET_GROUP_ID
# güncellendikten sonra bunu False yaparak sıkı başlangıç doğrulamasına dön.
ALLOW_UNREACHABLE_TARGET_GROUP: Final[bool] = True


class StartupValidationError(RuntimeError):
    """Botun güvenli biçimde başlatılamayacağını bildirir."""


async def validate_startup(
    bot: Bot,
    settings: Settings,
    database: Database,
) -> None:
    """Veritabanı, Telegram bağlantısı ve grup izinlerini doğrular."""
    try:
        await database.initialize()
    except Exception as exc:
        raise StartupValidationError(f"SQLite veritabanı başlatılamadı: {exc}") from exc

    try:
        bot_user = await bot.get_me()
        logger.info("Telegram API bağlantısı başarılı.")
    except InvalidToken as exc:
        raise StartupValidationError(
            "BOT_TOKEN geçersiz. .env dosyasındaki tokenı kontrol et."
        ) from exc
    except NetworkError as exc:
        raise StartupValidationError(
            "Telegram API'ye bağlanılamadı. Sunucunun internet ve DNS "
            "bağlantısını kontrol et."
        ) from exc
    except TelegramError as exc:
        raise StartupValidationError(f"Telegram API kontrolü başarısız: {exc}") from exc

    try:
        member = await bot.get_chat_member(
            chat_id=settings.target_group_id,
            user_id=bot_user.id,
        )
    except (BadRequest, Forbidden) as exc:
        if ALLOW_UNREACHABLE_TARGET_GROUP:
            logger.warning(
                "GEÇİCİ: Hedef gruba erişilemedi; polling devam edecek | "
                "target_group_id=%s telegram_error=%s",
                settings.target_group_id,
                exc,
            )
            return
        raise StartupValidationError(
            "Bot hedef gruba erişemiyor. TARGET_GROUP_ID değerini ve botun gruba "
            "ekli olduğunu kontrol et. "
            f"Telegram ayrıntısı: {exc}"
        ) from exc
    except InvalidToken as exc:
        raise StartupValidationError(
            "BOT_TOKEN geçersiz. .env dosyasındaki tokenı kontrol et."
        ) from exc
    except NetworkError as exc:
        raise StartupValidationError(
            "Hedef grup kontrolü sırasında Telegram API'ye bağlanılamadı. "
            "Sunucunun internet ve DNS bağlantısını kontrol et."
        ) from exc
    except TelegramError as exc:
        raise StartupValidationError(
            f"Hedef grup Telegram API kontrolü başarısız: {exc}"
        ) from exc

    if member.status != ChatMember.ADMINISTRATOR:
        raise StartupValidationError(
            "Bot hedef grupta yönetici değil. Botu gruba yönetici olarak ekle."
        )
    if not bool(getattr(member, "can_invite_users", False)):
        raise StartupValidationError(
            "Botun davet bağlantısı oluşturma yetkisi yok. Grup yönetici "
            "izinlerinden 'Kullanıcıları davet et' iznini etkinleştir."
        )
    if not bool(getattr(member, "can_restrict_members", False)):
        raise StartupValidationError(
            "Botun kullanıcı kaldırma/yasaklama yetkisi yok. Grup yönetici "
            "izinlerinden 'Kullanıcıları yasakla' iznini etkinleştir."
        )

    logger.info(
        "Başlangıç kontrolleri başarılı | grup yöneticisi=true "
        "davet_izni=true yasaklama_izni=true"
    )
