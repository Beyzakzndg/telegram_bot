"""Telegram üyelik botunun uygulama giriş noktasıdır."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Sequence

from telegram import Bot, BotCommand, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ConversationHandler,
    MessageHandler,
    filters,
)

from admin import (
    admin_help,
    application_action,
    extend_member,
    list_members,
    remove_member_command,
)
from config import ConfigurationError, Settings
from database import Database
from handlers import (
    FULL_NAME,
    cancel,
    groupid_command,
    id_command,
    receive_full_name,
    start,
    track_group_membership,
)
from jobs import check_expired_members, update_healthcheck
from startup import StartupValidationError, validate_startup
from utils import (
    LOGGER_NAME,
    configure_logging,
    write_health_status,
)

logger = logging.getLogger(LOGGER_NAME)


async def post_init(application: Application) -> None:
    """Veritabanını, komutları ve periyodik görevi başlatır."""
    try:
        settings = application.bot_data["settings"]
        database = application.bot_data["database"]
        if not isinstance(settings, Settings) or not isinstance(
            database,
            Database,
        ):
            raise TypeError("Uygulama bağımlılıkları eksik.")

        await validate_startup(application.bot, settings, database)
        await application.bot.set_my_commands(
            [
                BotCommand("start", "Başvuru başlat"),
                BotCommand("id", "Telegram kimliklerini göster"),
                BotCommand("grupid", "Grup kimliğini göster"),
                BotCommand("liste", "Aktif üyeleri listele"),
                BotCommand("uzat", "Üyeliği gün olarak uzat"),
                BotCommand("kaldir", "Kullanıcıyı gruptan çıkar"),
                BotCommand("yardim", "Yönetici yardımını göster"),
            ]
        )
        if application.job_queue is None:
            raise RuntimeError(
                "JobQueue bulunamadı. requirements.txt bağımlılıklarını kur."
            )
        application.job_queue.run_repeating(
            check_expired_members,
            interval=settings.expiration_check_seconds,
            first=5,
            name="membership_expiration_check",
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        application.job_queue.run_repeating(
            update_healthcheck,
            interval=settings.healthcheck_interval_seconds,
            first=settings.healthcheck_interval_seconds,
            name="container_healthcheck_update",
            job_kwargs={"max_instances": 1, "coalesce": True},
        )
        await write_health_status(settings.healthcheck_path, "healthy")
        logger.info(
            "Bot başlatıldı | target_group_id=%s membership_duration=%s "
            "check_interval=%ss",
            settings.target_group_id,
            settings.membership_duration_text(),
            settings.expiration_check_seconds,
        )
    except Exception as exc:
        settings_value = application.bot_data.get("settings")
        if isinstance(settings_value, Settings):
            await write_health_status(
                settings_value.healthcheck_path,
                "unhealthy",
                str(exc),
            )
        logger.exception("Uygulama başlatma işlemi başarısız oldu.")
        raise


async def post_shutdown(application: Application) -> None:
    """Graceful shutdown sonunda healthcheck ve log durumunu günceller."""
    try:
        settings = application.bot_data.get("settings")
        if isinstance(settings, Settings):
            await write_health_status(
                settings.healthcheck_path,
                "stopped",
                "Bot kontrollü biçimde kapatıldı.",
            )
        logger.info("Bot kontrollü biçimde kapatıldı.")
    except Exception:
        logger.exception("Kapanış durumu kaydedilemedi.")


async def error_handler(update: object, context: object) -> None:
    """Yakalanmamış hataları tam traceback ile loglar."""
    error = getattr(context, "error", None)
    if isinstance(error, BaseException):
        logger.error(
            "Yakalanmamış güncelleme hatası | update=%r",
            update,
            exc_info=(type(error), error, error.__traceback__),
        )
    else:
        logger.error("Bilinmeyen güncelleme hatası | update=%r", update)


def build_application(settings: Settings) -> Application:
    """Ayarlarla tam yapılandırılmış Telegram uygulamasını oluşturur."""
    database = Database(settings.database_path)
    application = (
        Application.builder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["settings"] = settings
    application.bot_data["database"] = database

    application.add_handler(
        ConversationHandler(
            entry_points=[CommandHandler("start", start)],
            states={
                FULL_NAME: [
                    MessageHandler(
                        filters.TEXT & ~filters.COMMAND,
                        receive_full_name,
                    )
                ]
            },
            fallbacks=[CommandHandler("iptal", cancel)],
            allow_reentry=True,
        )
    )
    application.add_handler(CommandHandler("id", id_command))
    application.add_handler(CommandHandler("grupid", groupid_command))
    application.add_handler(CommandHandler("liste", list_members))
    application.add_handler(CommandHandler("uzat", extend_member))
    application.add_handler(CommandHandler("kaldir", remove_member_command))
    application.add_handler(CommandHandler("yardim", admin_help))
    application.add_handler(
        CallbackQueryHandler(
            application_action,
            pattern=r"^(approve|reject):\d+$",
        )
    )
    application.add_handler(
        ChatMemberHandler(
            track_group_membership,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )
    application.add_error_handler(error_handler)
    return application


async def run_startup_check(settings: Settings) -> None:
    """Botu çalıştırmadan production başlangıç kontrollerini yürütür."""
    database = Database(settings.database_path)
    bot = Bot(settings.bot_token)
    async with bot:
        await validate_startup(bot, settings, database)


def main(argv: Sequence[str] | None = None) -> int:
    """Yapılandırmayı yükler, kontrol veya polling modunu çalıştırır."""
    arguments = list(argv if argv is not None else sys.argv[1:])
    try:
        settings = Settings.from_env()
        configure_logging(settings.log_path)
        if "--check" in arguments:
            asyncio.run(run_startup_check(settings))
            logger.info("Bot başlatma testi başarıyla tamamlandı.")
            return 0

        application = build_application(settings)
        stop_signals = None if os.name == "nt" else (signal.SIGINT, signal.SIGTERM)
        application.run_polling(
            allowed_updates=Update.ALL_TYPES,
            stop_signals=stop_signals,
            close_loop=True,
        )
        return 0
    except ConfigurationError as exc:
        logging.basicConfig(level=logging.ERROR)
        logging.getLogger(LOGGER_NAME).critical(
            "Yapılandırma hatası: %s",
            exc,
        )
        return 2
    except StartupValidationError as exc:
        logging.getLogger(LOGGER_NAME).critical(
            "Başlangıç kontrolü başarısız: %s",
            exc,
        )
        return 3
    except Exception:
        logging.getLogger(LOGGER_NAME).exception("Bot başlatılamadı.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
