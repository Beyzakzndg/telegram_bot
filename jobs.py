"""JobQueue ile çalışan periyodik üyelik görevlerini içerir."""

from __future__ import annotations

import logging

from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import Settings
from database import Database
from utils import (
    LOGGER_NAME,
    remove_user_from_group,
    utc_now,
    write_health_status,
)

logger = logging.getLogger(LOGGER_NAME)


def _dependencies(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[Settings, Database]:
    """Bağlamdaki uygulama bağımlılıklarını döndürür."""
    settings = context.application.bot_data["settings"]
    database = context.application.bot_data["database"]
    if not isinstance(settings, Settings) or not isinstance(database, Database):
        raise TypeError("Uygulama bağımlılıkları başlatılmamış.")
    return settings, database


async def update_healthcheck(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Container healthcheck dosyasını canlılık bilgisiyle günceller."""
    try:
        settings, _ = _dependencies(context)
        await write_health_status(settings.healthcheck_path, "healthy")
        logger.debug("Healthcheck durumu güncellendi.")
    except Exception:
        logger.exception("Healthcheck dosyası güncellenemedi.")


async def check_expired_members(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Süresi dolan üyeleri çıkarır ve iki tarafı bilgilendirir."""
    try:
        settings, database = _dependencies(context)
        now = utc_now()
        recovered_count = await database.recover_expiring_members(now)
        if recovered_count:
            logger.warning(
                "Yarım kalan süre işlemleri yeniden kuyruğa alındı | count=%s",
                recovered_count,
            )
        expired_members = await database.claim_expired_members(now)
        logger.debug(
            "Süre kontrol edildi | expired_count=%s",
            len(expired_members),
        )
        for member in expired_members:
            membership_id = int(member["id"])
            user_id = int(member["user_id"])
            invite_chat_id = member.get("invite_chat_id")
            if invite_chat_id is None:
                await database.set_membership_status_by_id(
                    membership_id,
                    "active",
                    utc_now(),
                    None,
                )
                logger.error(
                    "Süresi dolan üyelikte grup kimliği yok; yanlış gruptan "
                    "çıkarma yapılmadı | user_id=%s",
                    user_id,
                )
                try:
                    await context.bot.send_message(
                        chat_id=settings.admin_id,
                        text=(
                            "⚠️ Süresi dolan kullanıcı çıkarılamadı\n\n"
                            f"👤 Ad Soyad: {member['full_name']}\n"
                            f"🆔 Telegram ID: {user_id}\n"
                            "Ayrıntı: Üyelik kaydında grup kimliği bulunmuyor."
                        ),
                    )
                except TelegramError:
                    logger.exception(
                        "Eksik grup kimliği yöneticiye bildirilemedi | user_id=%s",
                        user_id,
                    )
                continue

            membership_chat_id = int(invite_chat_id)
            removed, detail = await remove_user_from_group(
                context.bot,
                membership_chat_id,
                user_id,
            )
            if not removed:
                await database.set_membership_status_by_id(
                    membership_id,
                    "active",
                    utc_now(),
                    None,
                )
                logger.error(
                    "Süresi dolan kullanıcı çıkarılamadı; sonraki kontrolde "
                    "yeniden denenecek | user_id=%s chat_id=%s detail=%s",
                    user_id,
                    membership_chat_id,
                    detail,
                )
                try:
                    await context.bot.send_message(
                        chat_id=settings.admin_id,
                        text=(
                            "⚠️ Süresi dolan kullanıcı çıkarılamadı\n\n"
                            f"👤 Ad Soyad: {member['full_name']}\n"
                            f"🆔 Telegram ID: {user_id}\n"
                            f"🏷 Grup ID: {membership_chat_id}\n"
                            f"Ayrıntı: {detail}"
                        ),
                    )
                except TelegramError:
                    logger.exception(
                        "Çıkarma hatası yöneticiye gönderilemedi | user_id=%s",
                        user_id,
                    )
                continue

            await database.set_membership_status_by_id(
                membership_id,
                "expired",
                utc_now(),
                "membership_expired",
            )
            logger.debug(
                "Kullanıcı çıkarıldı | user_id=%s chat_id=%s",
                user_id,
                membership_chat_id,
            )

            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=(
                        "Üyelik süren sona erdiği için özel Telegram "
                        "grubundan çıkarıldın.\n\n"
                        "Yeniden katılmak için yöneticiyle iletişime "
                        "geçebilirsin."
                    ),
                )
            except TelegramError:
                logger.exception(
                    "Üyelik bitiş mesajı kullanıcıya gönderilemedi | user_id=%s",
                    user_id,
                )
            try:
                await context.bot.send_message(
                    chat_id=settings.admin_id,
                    text=(
                        "⏳ Üyelik süresi doldu\n\n"
                        f"👤 Ad Soyad: {member['full_name']}\n"
                        f"🆔 Telegram ID: {user_id}\n"
                        "🚪 Kullanıcı gruptan çıkarıldı."
                    ),
                )
            except TelegramError:
                logger.exception(
                    "Üyelik bitiş bilgisi yöneticiye gönderilemedi | user_id=%s",
                    user_id,
                )
    except Exception:
        logger.exception("Periyodik üyelik süresi kontrolünde hata oluştu.")
