"""Yönetici butonlarını ve komutlarını yönetir."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from html import escape

from telegram import CallbackQuery, ChatMember, Update
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from config import Settings
from database import Database
from utils import (
    LOGGER_NAME,
    calculate_membership_end,
    display_username,
    format_datetime,
    remove_user_from_group,
    split_message,
    utc_now,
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


def _is_admin(user_id: int, settings: Settings) -> bool:
    """Kullanıcının yapılandırılmış yönetici olup olmadığını belirtir."""
    return user_id == settings.admin_id


async def _require_admin(
    update: Update,
    settings: Settings,
) -> bool:
    """Komut kullanıcısını doğrular ve yetkisiz isteğe Türkçe yanıt verir."""
    if update.effective_user is not None and _is_admin(
        update.effective_user.id,
        settings,
    ):
        return True
    if update.message is not None:
        await update.message.reply_text("Bu komutu yalnızca yönetici kullanabilir.")
    return False


async def _check_bot_permissions(
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
) -> tuple[bool, str]:
    """Botun gruptaki temel yönetici izinlerini doğrular."""
    if settings.target_group_id == 0:
        return False, "TARGET_GROUP_ID yapılandırılmamış."
    try:
        bot_user = await context.bot.get_me()
        member = await context.bot.get_chat_member(
            chat_id=settings.target_group_id,
            user_id=bot_user.id,
        )
        if member.status != ChatMember.ADMINISTRATOR:
            return False, "Bot hedef grupta yönetici değil."
        can_invite = getattr(member, "can_invite_users", False)
        if not can_invite:
            return False, "Botun davet bağlantısı oluşturma yetkisi yok."
        can_restrict = getattr(member, "can_restrict_members", False)
        if not can_restrict:
            return False, "Botun kullanıcıları yasaklama yetkisi yok."
        return True, ""
    except Forbidden:
        logger.exception("Bot grup bilgisine erişemedi.")
        return False, "Bot gruba erişemiyor veya grupta yönetici değil."
    except TelegramError as exc:
        logger.exception("Botun grup izinleri denetlenemedi.")
        return False, f"Grup izinleri denetlenemedi: {exc}"


async def application_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Yöneticinin başvuruyu onaylama veya reddetme seçimini işler."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    try:
        settings, database = _dependencies(context)
        if not _is_admin(query.from_user.id, settings):
            await query.answer("Bu işlem için yetkin yok.", show_alert=True)
            return
        await query.answer()

        action, user_id_text = query.data.split(":", maxsplit=1)
        user_id = int(user_id_text)
        application = await database.get_application(user_id)
        if application is None:
            await query.edit_message_text("Bu başvuru bulunamadı.")
            return
        if application["status"] != "pending":
            await query.edit_message_text("Bu başvuru daha önce sonuçlandırılmış.")
            return

        if action == "reject":
            await _reject_application(
                query=query,
                context=context,
                database=database,
                application=application,
            )
            return
        await _approve_application(
            query=query,
            context=context,
            settings=settings,
            database=database,
            application=application,
        )
    except (ValueError, KeyError):
        logger.exception("Geçersiz başvuru butonu verisi alındı.")
        await query.edit_message_text("Başvuru verisi geçersiz.")
    except Exception:
        logger.exception("Başvuru işlemi sırasında beklenmeyen hata oluştu.")
        await query.edit_message_text(
            "Başvuru işlenirken beklenmeyen bir hata oluştu. "
            "Ayrıntılar log dosyasına yazıldı."
        )


async def _reject_application(
    *,
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    database: Database,
    application: dict[str, object],
) -> None:
    """Başvuruyu reddeder ve kullanıcıyı bilgilendirir."""
    user_id = int(application["user_id"])
    await database.set_application_status(user_id, "rejected", utc_now())
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=("Başvurun değerlendirildi ancak şu anda onaylanmadı."),
        )
    except TelegramError:
        logger.exception(
            "Ret mesajı kullanıcıya gönderilemedi | user_id=%s",
            user_id,
        )
    await query.edit_message_text(
        "❌ Başvuru reddedildi.\n\n"
        f"Ad Soyad: {application['full_name']}\n"
        f"Telegram ID: {user_id}"
    )


async def _approve_application(
    *,
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    database: Database,
    application: dict[str, object],
) -> None:
    """Başvuruyu onaylar, tek kullanımlık bağlantı üretir ve kaydeder."""
    user_id = int(application["user_id"])
    claimed = await database.transition_application_status(
        user_id,
        "pending",
        "processing",
        utc_now(),
    )
    if not claimed:
        await query.edit_message_text("Başvuru başka bir işlemde güncellendi.")
        return

    permission_ok, permission_error = await _check_bot_permissions(
        context,
        settings,
    )
    if not permission_ok:
        await database.set_application_status(user_id, "pending", utc_now())
        await query.edit_message_text(
            "⚠️ Başvuru onaylanamadı.\n\n"
            f"{permission_error}\n"
            "Botu gruba yönetici yapıp davet bağlantısı oluşturma ve "
            "kullanıcıları yasaklama izinlerini ver."
        )
        return

    invite_link_value: str | None = None
    try:
        approved_at = utc_now()
        invite_expires_at = approved_at + timedelta(hours=24)
        provisional_end = calculate_membership_end(approved_at, settings)
        invite = await context.bot.create_chat_invite_link(
            chat_id=settings.target_group_id,
            name=f"Başvuru-{user_id}",
            expire_date=invite_expires_at,
            member_limit=1,
        )
        invite_link_value = invite.invite_link
        logger.debug(
            "Davet linki oluşturuldu | user_id=%s expires_at=%s",
            user_id,
            invite_expires_at.isoformat(),
        )
        await database.create_pending_membership(
            user_id=user_id,
            full_name=str(application["full_name"]),
            username=(
                str(application["username"]) if application.get("username") else None
            ),
            approved_at=approved_at,
            provisional_end=provisional_end,
            invite_link=invite_link_value,
            invite_expires_at=invite_expires_at,
        )
        await database.set_application_status(user_id, "approved", utc_now())
        logger.debug("Başvuru onaylandı | user_id=%s", user_id)

        delivery_note = ""
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "Başvurun onaylandı! 🎉\n\n"
                    "Aşağıdaki bağlantıdan özel Telegram grubuna "
                    "katılabilirsin:\n\n"
                    f"{invite_link_value}\n\n"
                    "Bu bağlantı tek kullanımlıktır ve 24 saat geçerlidir.\n"
                    "Üyelik süren gruba katıldığın anda başlar ve "
                    f"{settings.membership_duration_text()} sürer."
                ),
            )
        except TelegramError as exc:
            logger.exception(
                "Onay ve davet mesajı kullanıcıya gönderilemedi | user_id=%s",
                user_id,
            )
            delivery_note = f"\n\n⚠️ Kullanıcıya mesaj gönderilemedi: {escape(str(exc))}"

        await query.edit_message_text(
            "✅ Başvuru onaylandı.\n\n"
            f"👤 Ad Soyad: {application['full_name']}\n"
            f"🆔 Telegram ID: {user_id}\n"
            f"🔗 Kullanıcı adı: "
            f"{display_username(application.get('username'))}\n"
            f"⏰ Davet geçerliliği: "
            f"{format_datetime(invite_expires_at, settings.timezone)}"
            f"{delivery_note}"
        )
    except (Forbidden, BadRequest, TelegramError) as exc:
        logger.exception(
            "Davet bağlantısı oluşturulamadı | group_id=%s user_id=%s",
            settings.target_group_id,
            user_id,
        )
        await database.set_application_status(user_id, "pending", utc_now())
        await query.edit_message_text(
            "⚠️ Davet bağlantısı oluşturulamadı.\n\n"
            f"Ayrıntı: {escape(str(exc))}\n\n"
            "Botun grupta yönetici olduğunu ve davet bağlantısı "
            "oluşturma yetkisini kontrol et."
        )
    except Exception as exc:
        logger.exception(
            "Onay işlemi tamamlanamadı | user_id=%s",
            user_id,
        )
        if invite_link_value is not None:
            try:
                await context.bot.revoke_chat_invite_link(
                    chat_id=settings.target_group_id,
                    invite_link=invite_link_value,
                )
            except TelegramError:
                logger.exception(
                    "Başarısız işlem sonrası davet bağlantısı iptal "
                    "edilemedi | user_id=%s",
                    user_id,
                )
        await database.set_application_status(user_id, "pending", utc_now())
        await query.edit_message_text(
            "⚠️ Başvuru onaylanamadı.\n\n"
            f"Ayrıntı: {escape(str(exc))}\n"
            "Tam hata izi log dosyasına kaydedildi."
        )


async def list_members(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Aktif üyeleri bitiş ve kalan süre bilgisiyle listeler."""
    try:
        settings, database = _dependencies(context)
        if not await _require_admin(update, settings):
            return
        members = await database.get_active_members()
        if update.message is None:
            return
        if not members:
            await update.message.reply_text("Aktif üyelik kaydı bulunmuyor.")
            return

        now = utc_now()
        blocks = ["📋 Aktif üyeler"]
        for member in members:
            end_date = datetime.fromisoformat(str(member["end_date"]))
            remaining = max(0, int((end_date - now).total_seconds()))
            days, remainder = divmod(remaining, 86400)
            hours, remainder = divmod(remainder, 3600)
            minutes = remainder // 60
            blocks.append(
                f"👤 {member['full_name']}\n"
                f"🆔 {member['user_id']}\n"
                f"🔗 {display_username(member.get('username'))}\n"
                f"📅 Bitiş: "
                f"{format_datetime(end_date, settings.timezone)}\n"
                f"⏳ Kalan: {days} gün {hours} saat {minutes} dakika"
            )
        for chunk in split_message("\n\n".join(blocks)):
            await update.message.reply_text(chunk)
    except Exception:
        logger.exception("/liste komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Üye listesi alınamadı. Ayrıntılar log dosyasına yazıldı."
            )


async def extend_member(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """`/uzat ID GÜN` komutuyla aktif üyeliği uzatır."""
    try:
        settings, database = _dependencies(context)
        if not await _require_admin(update, settings) or update.message is None:
            return
        if len(context.args) != 2:
            await update.message.reply_text(
                "Kullanım: /uzat KULLANICI_ID GÜN\nÖrnek: /uzat 123456789 30"
            )
            return
        user_id = int(context.args[0])
        days = int(context.args[1])
        if user_id <= 0 or days <= 0:
            raise ValueError

        new_end = await database.extend_membership(user_id, days, utc_now())
        if new_end is None:
            await update.message.reply_text(
                "Bu kullanıcıya ait aktif üyelik kaydı bulunamadı."
            )
            return
        await update.message.reply_text(
            "✅ Üyelik uzatıldı.\n\n"
            f"🆔 Telegram ID: {user_id}\n"
            f"➕ Eklenen süre: {days} gün\n"
            f"📅 Yeni bitiş: "
            f"{format_datetime(new_end, settings.timezone)}"
        )
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "Üyelik süren uzatıldı. ✅\n\n"
                    f"Yeni bitiş tarihi: "
                    f"{format_datetime(new_end, settings.timezone)}"
                ),
            )
        except TelegramError:
            logger.exception(
                "Uzatma mesajı kullanıcıya gönderilemedi | user_id=%s",
                user_id,
            )
    except ValueError:
        if update.message is not None:
            await update.message.reply_text(
                "Kullanıcı ID ve gün sayısı pozitif tam sayı olmalıdır."
            )
    except Exception:
        logger.exception("/uzat komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Üyelik uzatılamadı. Ayrıntılar log dosyasına yazıldı."
            )


async def remove_member_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """`/kaldir ID` komutuyla kullanıcıyı hemen gruptan çıkarır."""
    try:
        settings, database = _dependencies(context)
        if not await _require_admin(update, settings) or update.message is None:
            return
        if len(context.args) != 1:
            await update.message.reply_text(
                "Kullanım: /kaldir KULLANICI_ID\nÖrnek: /kaldir 123456789"
            )
            return
        user_id = int(context.args[0])
        if user_id <= 0:
            raise ValueError

        removed, detail = await remove_user_from_group(
            context.bot,
            settings.target_group_id,
            user_id,
        )
        if not removed:
            await update.message.reply_text(f"⚠️ Kullanıcı çıkarılamadı.\n{detail}")
            return
        await database.set_membership_status(
            user_id,
            "removed",
            utc_now(),
            "admin_removed",
        )
        await update.message.reply_text("✅ Kullanıcı gruptan çıkarıldı.")
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text="Yönetici tarafından gruptan çıkarıldın.",
            )
        except TelegramError:
            logger.exception(
                "Çıkarma mesajı kullanıcıya gönderilemedi | user_id=%s",
                user_id,
            )
    except ValueError:
        if update.message is not None:
            await update.message.reply_text(
                "Kullanıcı ID pozitif bir tam sayı olmalıdır."
            )
    except Exception:
        logger.exception("/kaldir komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Kullanıcı çıkarılamadı. Ayrıntılar log dosyasına yazıldı."
            )


async def admin_help(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Yönetici komutlarının Türkçe yardım metnini gösterir."""
    try:
        settings, _ = _dependencies(context)
        if not await _require_admin(update, settings) or update.message is None:
            return
        await update.message.reply_text(
            "🛠 Yönetici komutları\n\n"
            "/liste — Aktif üyeleri gösterir.\n"
            "/uzat ID GÜN — Aktif üyeliği uzatır.\n"
            "/kaldir ID — Kullanıcıyı hemen gruptan çıkarır.\n"
            "/id — Kullanıcı ve sohbet/grup ID bilgisini gösterir.\n"
            "/yardim — Bu mesajı gösterir."
        )
    except Exception:
        logger.exception("/yardim komutu işlenirken hata oluştu.")
