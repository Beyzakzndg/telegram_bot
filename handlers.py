"""Kullanıcı başvurusu ve grup katılım olaylarını yönetir."""

from __future__ import annotations

import logging
from typing import Final

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from config import Settings
from database import Database
from utils import (
    LOGGER_NAME,
    calculate_membership_end,
    display_username,
    format_datetime,
    utc_now,
)

FULL_NAME: Final[int] = 1
logger = logging.getLogger(LOGGER_NAME)


def _is_chat_member(chat_member: object) -> bool:
    """Telegram üye durumunun fiilen grupta olmayı ifade ettiğini belirtir."""
    status = getattr(chat_member, "status", "")
    if status in {"member", "administrator", "creator"}:
        return True
    return status == "restricted" and bool(getattr(chat_member, "is_member", False))


def _dependencies(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[Settings, Database]:
    """Bağlamdaki tiplenmiş uygulama bağımlılıklarını döndürür."""
    settings = context.application.bot_data["settings"]
    database = context.application.bot_data["database"]
    if not isinstance(settings, Settings) or not isinstance(database, Database):
        raise TypeError("Uygulama bağımlılıkları başlatılmamış.")
    return settings, database


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Özel sohbette başvuru akışını başlatır."""
    try:
        if update.message is None or update.effective_user is None:
            return ConversationHandler.END
        if update.effective_chat is None or update.effective_chat.type != "private":
            await update.message.reply_text(
                "Başvuru yapmak için bana özel mesajdan /start yaz."
            )
            return ConversationHandler.END

        await update.message.reply_text(
            "Merhaba! 👋\n\n"
            "Özel Telegram grubumuza katılmak için başvuru "
            "yapabilirsin.\n\n"
            "Lütfen adını ve soyadını yaz:"
        )
        return FULL_NAME
    except Exception:
        logger.exception("/start komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "İşlem sırasında bir hata oluştu. Lütfen daha sonra tekrar dene."
            )
        return ConversationHandler.END


async def receive_full_name(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Ad soyadı doğrular, başvuruyu kaydeder ve yöneticiye yollar."""
    try:
        if (
            update.message is None
            or update.message.text is None
            or update.effective_user is None
            or update.effective_chat is None
        ):
            return FULL_NAME
        if update.effective_chat.type != "private":
            return ConversationHandler.END

        full_name = " ".join(update.message.text.split())
        if len(full_name) < 3 or len(full_name) > 100:
            await update.message.reply_text(
                "Lütfen 3–100 karakter arasında geçerli bir ad ve soyad yaz."
            )
            return FULL_NAME
        if len(full_name.split()) < 2:
            await update.message.reply_text("Lütfen hem adını hem de soyadını yaz.")
            return FULL_NAME

        settings, database = _dependencies(context)
        user = update.effective_user
        now = utc_now()
        logger.debug("Başvuru geldi | user_id=%s", user.id)
        await database.save_application(
            user_id=user.id,
            full_name=full_name,
            username=user.username,
            created_at=now,
        )

        buttons = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Onayla",
                        callback_data=f"approve:{user.id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Reddet",
                        callback_data=f"reject:{user.id}",
                    ),
                ]
            ]
        )
        admin_notified = False
        try:
            logger.debug("Yöneticiye gönderiliyor | user_id=%s", user.id)
            await context.bot.send_message(
                chat_id=settings.admin_id,
                text=(
                    "📥 Yeni grup başvurusu\n\n"
                    f"👤 Ad Soyad: {full_name}\n"
                    f"🔗 Kullanıcı adı: {display_username(user.username)}\n"
                    f"🆔 Telegram ID: {user.id}\n"
                    f"⏳ Üyelik süresi: "
                    f"{settings.membership_duration_text()}"
                ),
                reply_markup=buttons,
            )
            admin_notified = True
            logger.debug("Yöneticiye gönderildi | user_id=%s", user.id)
        except TelegramError:
            logger.exception(
                "Başvuru yöneticiye gönderilemedi | admin_id=%s user_id=%s",
                settings.admin_id,
                user.id,
            )

        if admin_notified:
            await update.message.reply_text(
                "Başvurun alındı. ✅\n\n"
                "Yönetici başvurunu değerlendirdikten sonra sana bilgi "
                "verilecek."
            )
        else:
            await update.message.reply_text(
                "Başvurun kaydedildi; ancak yöneticiye otomatik bildirim "
                "gönderilemedi. Sorun log dosyasına kaydedildi."
            )
        return ConversationHandler.END
    except Exception:
        logger.exception("Başvuru kaydedilirken beklenmeyen hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Başvurun kaydedilemedi. Lütfen biraz sonra /start ile tekrar dene."
            )
        return ConversationHandler.END


async def cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Kullanıcının açık başvuru diyaloğunu iptal eder."""
    del context
    try:
        if update.message is not None:
            await update.message.reply_text("Başvuru işlemi iptal edildi.")
    except Exception:
        logger.exception("Başvuru iptal mesajı gönderilemedi.")
    return ConversationHandler.END


async def id_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Kullanıcı ve sohbet Telegram kimliklerini gösterir."""
    del context
    try:
        if (
            update.message is None
            or update.effective_user is None
            or update.effective_chat is None
        ):
            return
        await update.message.reply_text(
            f"Kullanıcı ID: {update.effective_user.id}\n"
            f"Sohbet/Grup ID: {update.effective_chat.id}"
        )
    except Exception:
        logger.exception("/id komutu işlenirken hata oluştu.")


async def groupid_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Grup adını, Telegram kimliğini ve sohbet türünü gösterir."""
    del context
    try:
        if update.message is None or update.effective_chat is None:
            return

        chat = update.effective_chat
        if chat.type not in {"group", "supergroup"}:
            await update.message.reply_text(
                "Bu komutu grup içinde kullanmalısınız."
            )
            return

        await update.message.reply_text(
            f"Grup adı: {chat.title}\n"
            f"Chat ID: {chat.id}\n"
            f"Tür: {chat.type}"
        )
    except Exception:
        logger.exception("/grupid komutu işlenirken hata oluştu.")


async def track_group_membership(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Onaylı kullanıcının üyeliğini gruba katıldığı anda başlatır."""
    try:
        if update.chat_member is None:
            return
        settings, database = _dependencies(context)
        if update.chat_member.chat.id != settings.target_group_id:
            return

        was_member = _is_chat_member(update.chat_member.old_chat_member)
        is_member = _is_chat_member(update.chat_member.new_chat_member)
        if was_member or not is_member:
            return

        user = update.chat_member.new_chat_member.user
        membership = await database.get_membership(user.id)
        if membership is None or membership["status"] != "pending_join":
            logger.warning(
                "Üyelik kaydı olmayan kullanıcı gruba katıldı | user_id=%s",
                user.id,
            )
            return

        event_link = update.chat_member.invite_link
        stored_link = membership.get("invite_link")
        if (
            event_link is not None
            and stored_link
            and event_link.invite_link != stored_link
        ):
            logger.warning(
                "Kullanıcı beklenmeyen davet bağlantısıyla katıldı | user_id=%s",
                user.id,
            )

        joined_at = utc_now()
        end_date = calculate_membership_end(joined_at, settings)
        activated = await database.activate_membership(
            user.id,
            joined_at,
            end_date,
        )
        if not activated:
            return

        logger.debug("Kullanıcı gruba katıldı | user_id=%s", user.id)
        logger.debug(
            "Üyelik kaydedildi | user_id=%s end_date=%s",
            user.id,
            end_date.isoformat(),
        )
        try:
            await context.bot.send_message(
                chat_id=user.id,
                text=(
                    "Gruba katılımın doğrulandı. ✅\n\n"
                    f"Üyelik bitişin: "
                    f"{format_datetime(end_date, settings.timezone)}"
                ),
            )
        except TelegramError:
            logger.exception(
                "Üyelik başlangıç mesajı kullanıcıya gönderilemedi | user_id=%s",
                user.id,
            )
        try:
            await context.bot.send_message(
                chat_id=settings.admin_id,
                text=(
                    "✅ Kullanıcı gruba katıldı\n\n"
                    f"👤 Ad Soyad: {membership['full_name']}\n"
                    f"🆔 Telegram ID: {user.id}\n"
                    f"📅 Üyelik bitişi: "
                    f"{format_datetime(end_date, settings.timezone)}"
                ),
            )
        except TelegramError:
            logger.exception(
                "Katılım bilgisi yöneticiye gönderilemedi | user_id=%s",
                user.id,
            )
    except Exception:
        logger.exception("Grup üyeliği olayı işlenirken hata oluştu.")
