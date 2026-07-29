"""Uygulama başlangıcındaki production kontrollerini yürütür."""

from __future__ import annotations

import logging

from telegram import Bot
from telegram.error import InvalidToken, NetworkError, TelegramError

from config import Settings
from database import DEFAULT_MEMBERSHIP_DAYS, Database
from group_management import inspect_bot_group
from utils import LOGGER_NAME, utc_now

logger = logging.getLogger(LOGGER_NAME)


class StartupValidationError(RuntimeError):
    """Botun güvenli biçimde başlatılamayacağını bildirir."""


async def _bootstrap_legacy_target_group(
    bot: Bot,
    settings: Settings,
    database: Database,
    bot_user_id: int,
) -> None:
    """Boş grup tablosunu eski TARGET_GROUP_ID ile bir kez doldurur."""
    if await database.count_telegram_groups() != 0:
        return
    if settings.target_group_id is None:
        logger.warning(
            "Kayıtlı veya eski TARGET_GROUP_ID hedef grubu yok; "
            "yönetici /setgroup kullanana kadar onaylar durdurulacak."
        )
        return

    access = await inspect_bot_group(
        bot,
        settings.target_group_id,
        bot_user_id=bot_user_id,
    )
    if not access.accessible:
        logger.warning(
            "Eski TARGET_GROUP_ID doğrulanamadığı için veritabanına aktarılmadı | "
            "chat_id=%s. Polling devam edecek; hedef grupta /setgroup kullanın.",
            settings.target_group_id,
        )
        return

    group = await database.upsert_telegram_group(
        chat_id=settings.target_group_id,
        title=access.title or str(settings.target_group_id),
        chat_type=access.chat_type or "unknown",
        bot_is_admin=access.bot_is_admin,
        can_invite_users=access.can_invite_users,
        can_restrict_members=access.can_restrict_members,
        changed_at=utc_now(),
        membership_mode="fixed",
        default_membership_days=int(
            getattr(settings, "membership_days", DEFAULT_MEMBERSHIP_DAYS)
        ),
    )
    backfilled = await database.backfill_missing_invite_chat_id(
        settings.target_group_id
    )
    logger.info(
        "Eski TARGET_GROUP_ID çoklu grup veritabanına aktarıldı | "
        "chat_id=%s legacy_memberships_backfilled=%s",
        group["chat_id"],
        backfilled,
    )


async def validate_startup(
    bot: Bot,
    settings: Settings,
    database: Database,
) -> None:
    """Veritabanını, Telegram bağlantısını ve kayıtlı grupları doğrular."""
    try:
        await database.initialize(
            int(getattr(settings, "membership_days", DEFAULT_MEMBERSHIP_DAYS))
        )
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

    await _bootstrap_legacy_target_group(
        bot,
        settings,
        database,
        bot_user.id,
    )
    groups = await database.list_telegram_groups()
    if not groups:
        logger.warning(
            "Kayıtlı hedef grup bulunmuyor; polling devam edecek. "
            "Yönetici bir grupta /setgroup kullanmalı."
        )
        return

    ready_count = 0
    for group in groups:
        chat_id = int(group["chat_id"])
        access = await inspect_bot_group(bot, chat_id, bot_user_id=bot_user.id)
        await database.update_telegram_group_access(
            chat_id=chat_id,
            bot_is_admin=access.bot_is_admin,
            can_invite_users=access.can_invite_users,
            can_restrict_members=access.can_restrict_members,
            title=access.title,
            chat_type=access.chat_type,
            changed_at=utc_now(),
        )
        if access.ready:
            ready_count += 1
        else:
            logger.warning(
                "Kayıtlı grup kullanıma hazır değil; polling devam edecek | "
                "group_id=%s chat_id=%s reason=%s",
                group["id"],
                chat_id,
                access.user_message(),
            )

    logger.info(
        "Başlangıç kontrolleri tamamlandı | registered_groups=%s ready_groups=%s",
        len(groups),
        ready_count,
    )
