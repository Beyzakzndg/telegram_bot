"""Kayıtlı ve eşit biçimde kullanılabilir Telegram gruplarını yönetir."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from telegram import Bot, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config import Settings
from database import MAX_MEMBERSHIP_DAYS, Database
from utils import LOGGER_NAME, split_message, utc_now

logger = logging.getLogger(LOGGER_NAME)

SETGROUP_PRIVATE_MESSAGE = "Bu komutu hedef Telegram grubunun içinde kullanmalısınız."
DEPRECATED_ACTIVE_GROUP_MESSAGE = (
    "Artık aktif grup seçmeye gerek yok. Başvuruyu onaylarken hedef grubu "
    "butondan seçebilirsiniz."
)


def _parse_membership_policy(value: str) -> tuple[str, int | None]:
    """Komut değerini doğrulanmış grup üyelik politikasına dönüştürür."""
    normalized = value.strip().casefold()
    if normalized == "unlimited":
        return "unlimited", None
    if normalized == "admin_select":
        return "admin_select", None
    try:
        days = int(normalized)
    except ValueError as exc:
        raise ValueError(
            "Süre `unlimited`, `admin_select` veya gün sayısı olmalıdır."
        ) from exc
    if not 1 <= days <= MAX_MEMBERSHIP_DAYS:
        raise ValueError(f"Gün sayısı 1-{MAX_MEMBERSHIP_DAYS} arasında olmalıdır.")
    return "fixed", days


def _membership_policy_text(group: dict[str, object]) -> tuple[str, str]:
    """Veritabanı politikasını liste görünümü için Türkçeleştirir."""
    mode = str(group.get("membership_mode") or "fixed")
    if mode == "unlimited":
        return "Süresiz", "Süresiz"
    if mode == "admin_select":
        return "Yönetici seçer", "Her başvuruda seçilir"
    days = group.get("default_membership_days")
    return "Sabit", f"{days} gün" if days is not None else "Ayarlanmamış"


@dataclass(frozen=True, slots=True)
class GroupAccess:
    """Botun bir hedef gruptaki canlı erişim ve yetki durumudur."""

    accessible: bool
    bot_is_admin: bool
    can_invite_users: bool
    can_restrict_members: bool
    title: str | None = None
    chat_type: str | None = None
    error: str | None = None

    @property
    def ready(self) -> bool:
        """Davet ve üyelik yönetimi için gereken tüm izinleri belirtir."""
        return (
            self.accessible
            and self.bot_is_admin
            and self.can_invite_users
            and self.can_restrict_members
        )

    def user_message(self) -> str:
        """Eksik erişim veya yetkiyi anlaşılır Türkçe metne dönüştürür."""
        if not self.accessible:
            return (
                "Bot bu gruba erişemiyor. Botun gruba ekli olduğunu ve grubun "
                "doğru grup olduğunu kontrol edin."
            )
        if not self.bot_is_admin:
            return "Bot bu grupta yönetici değil."
        if not self.can_invite_users:
            return (
                "Botun davet bağlantısı oluşturma yetkisi eksik. "
                "“Kullanıcıları davet et” iznini etkinleştirin."
            )
        if not self.can_restrict_members:
            return (
                "Botun kullanıcı kaldırma/yasaklama yetkisi eksik. "
                "“Kullanıcıları yasakla” iznini etkinleştirin."
            )
        return "Botun gerekli grup yetkileri mevcut."

    def short_status(self) -> str:
        """Liste görünümü için kısa yetki özetini döndürür."""
        if self.ready:
            return "✅ Uygun"
        if not self.accessible:
            return "❌ Erişilemiyor"
        if not self.bot_is_admin:
            return "❌ Yönetici değil"
        missing: list[str] = []
        if not self.can_invite_users:
            missing.append("davet")
        if not self.can_restrict_members:
            missing.append("yasaklama")
        return f"⚠️ Eksik: {', '.join(missing)}"


def _dependencies(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[Settings, Database]:
    """Bağlamdaki tiplenmiş uygulama bağımlılıklarını döndürür."""
    settings = context.application.bot_data["settings"]
    database = context.application.bot_data["database"]
    if not isinstance(settings, Settings) or not isinstance(database, Database):
        raise TypeError("Uygulama bağımlılıkları başlatılmamış.")
    return settings, database


async def _require_configured_admin(
    update: Update,
    settings: Settings,
) -> bool:
    """Telegram rolünden bağımsız olarak yapılandırılmış bot adminini doğrular."""
    if (
        update.effective_user is not None
        and update.effective_user.id == settings.admin_id
    ):
        return True
    if update.message is not None:
        await update.message.reply_text("Bu komutu yalnızca yönetici kullanabilir.")
    return False


async def inspect_bot_group(
    bot: Bot,
    chat_id: int,
    *,
    bot_user_id: int | None = None,
) -> GroupAccess:
    """Grup ve bot üyeliğini Telegram'dan canlı olarak doğrular."""
    try:
        resolved_bot_user_id = bot_user_id
        if resolved_bot_user_id is None:
            bot_user = await bot.get_me()
            resolved_bot_user_id = bot_user.id
        chat = await bot.get_chat(chat_id)
        member = await bot.get_chat_member(
            chat_id=chat_id,
            user_id=resolved_bot_user_id,
        )
        is_admin = member.status in {"administrator", "creator"}
        return GroupAccess(
            accessible=True,
            bot_is_admin=is_admin,
            can_invite_users=(
                is_admin and bool(getattr(member, "can_invite_users", False))
            ),
            can_restrict_members=(
                is_admin and bool(getattr(member, "can_restrict_members", False))
            ),
            title=chat.title or str(chat_id),
            chat_type=chat.type,
        )
    except TelegramError as exc:
        logger.warning(
            "Telegram grubu doğrulanamadı | chat_id=%s telegram_error=%s",
            chat_id,
            exc,
        )
        return GroupAccess(
            accessible=False,
            bot_is_admin=False,
            can_invite_users=False,
            can_restrict_members=False,
            error=str(exc),
        )


async def _store_access(
    database: Database,
    chat_id: int,
    access: GroupAccess,
) -> None:
    """Canlı yetki sonucunu mevcut grup kaydına yazar."""
    await database.update_telegram_group_access(
        chat_id=chat_id,
        bot_is_admin=access.bot_is_admin,
        can_invite_users=access.can_invite_users,
        can_restrict_members=access.can_restrict_members,
        title=access.title,
        chat_type=access.chat_type,
        changed_at=utc_now(),
    )


def _parse_selector(args: list[str]) -> int | None:
    """Komut argümanını sıra numarası veya chat ID olarak çözümler."""
    if len(args) != 1:
        return None
    try:
        selector = int(args[0])
    except ValueError:
        return None
    return selector if selector != 0 else None


async def set_group_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Komutun yazıldığı grubu etkinlik ayrımı olmadan kaydeder."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None or update.effective_chat is None:
            return
        chat = update.effective_chat
        if chat.type not in {"group", "supergroup"}:
            await update.message.reply_text(SETGROUP_PRIVATE_MESSAGE)
            return

        args = [argument.casefold() for argument in context.args]
        legacy_active_argument = args in (["aktif"], ["active"])
        requested_policy: tuple[str, int | None] | None = None
        if args and not legacy_active_argument:
            if len(args) != 1:
                await update.message.reply_text(
                    "Kullanım: /setgroup [unlimited|admin_select|GÜN]"
                )
                return
            try:
                requested_policy = _parse_membership_policy(args[0])
            except ValueError as exc:
                await update.message.reply_text(str(exc))
                return

        access = await inspect_bot_group(context.bot, chat.id)
        if not access.ready:
            await update.message.reply_text(
                f"Grup kaydedilmedi.\n\n{access.user_message()}"
            )
            return

        existing = await database.get_telegram_group_by_chat_id(chat.id)
        if requested_policy is not None:
            membership_mode, default_membership_days = requested_policy
        elif existing is not None:
            membership_mode = str(existing.get("membership_mode") or "fixed")
            default_membership_days = existing.get("default_membership_days")
            if membership_mode == "fixed" and default_membership_days is None:
                default_membership_days = settings.membership_days
        else:
            membership_mode = "fixed"
            default_membership_days = settings.membership_days
        group = await database.upsert_telegram_group(
            chat_id=chat.id,
            title=chat.title or access.title or str(chat.id),
            chat_type=chat.type,
            bot_is_admin=access.bot_is_admin,
            can_invite_users=access.can_invite_users,
            can_restrict_members=access.can_restrict_members,
            changed_at=utc_now(),
            membership_mode=membership_mode,
            default_membership_days=(
                int(default_membership_days)
                if default_membership_days is not None
                else None
            ),
        )
        action = "güncellendi" if existing is not None else "kaydedildi"
        legacy_note = (
            f"\n\n{DEPRECATED_ACTIVE_GROUP_MESSAGE}" if legacy_active_argument else ""
        )
        _, duration_text = _membership_policy_text(group)
        await update.message.reply_text(
            f"Grup başarıyla {action}.\n\n"
            f"Grup adı: {group['title']}\n"
            f"Chat ID: {group['chat_id']}\n"
            f"Tür: {group['chat_type']}\n"
            "Bot yetkileri: ✅ Uygun\n"
            f"Üyelik politikası: {duration_text}"
            f"{legacy_note}"
        )
    except Exception:
        logger.exception("/setgroup komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Grup kaydedilirken beklenmeyen bir hata oluştu."
            )


async def groups_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Kayıtlı tüm grupları canlı yetki durumlarıyla listeler."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None:
            return

        groups = await database.list_telegram_groups()
        if not groups:
            await update.message.reply_text(
                "Kayıtlı grup bulunmuyor. Bir hedef grupta /setgroup kullanın."
            )
            return

        bot_user = await context.bot.get_me()
        lines = ["Kayıtlı Telegram grupları:"]
        for number, group in enumerate(groups, start=1):
            chat_id = int(group["chat_id"])
            access = await inspect_bot_group(
                context.bot,
                chat_id,
                bot_user_id=bot_user.id,
            )
            await _store_access(database, chat_id, access)
            title = access.title or str(group["title"])
            membership_mode, default_duration = _membership_policy_text(group)
            lines.append(
                "\n"
                f"{number}. {title}\n"
                f"Chat ID: {chat_id}\n"
                f"Bot yönetici: {'Evet' if access.bot_is_admin else 'Hayır'}\n"
                "Davet izni: "
                f"{'Evet' if access.can_invite_users else 'Hayır'}\n"
                "Yasaklama izni: "
                f"{'Evet' if access.can_restrict_members else 'Hayır'}\n"
                f"Üyelik modu: {membership_mode}\n"
                f"Varsayılan süre: {default_duration}"
            )
        for chunk in split_message("\n".join(lines)):
            await update.message.reply_text(chunk)
    except TelegramError:
        logger.exception("/groups için Telegram erişim kontrolü başarısız.")
        if update.message is not None:
            await update.message.reply_text(
                "Grup yetkileri Telegram üzerinden doğrulanamadı."
            )
    except Exception:
        logger.exception("/groups komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Grup listesi hazırlanırken beklenmeyen bir hata oluştu."
            )


async def group_duration_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Kayıtlı grubun varsayılan üyelik süresi politikasını değiştirir."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None or update.effective_chat is None:
            return

        chat = update.effective_chat
        if chat.type in {"group", "supergroup"} and len(context.args) == 1:
            target_chat_id = chat.id
            policy_value = context.args[0]
        elif len(context.args) == 2:
            try:
                target_chat_id = int(context.args[0])
            except ValueError:
                await update.message.reply_text(
                    "Chat ID geçerli bir tam sayı olmalıdır."
                )
                return
            policy_value = context.args[1]
        else:
            await update.message.reply_text(
                "Kullanım:\n"
                "/groupduration unlimited|admin_select|GÜN\n"
                "/groupduration CHAT_ID unlimited|admin_select|GÜN"
            )
            return

        try:
            membership_mode, default_membership_days = _parse_membership_policy(
                policy_value
            )
        except ValueError as exc:
            await update.message.reply_text(str(exc))
            return

        group = await database.get_telegram_group_by_chat_id(target_chat_id)
        if group is None:
            await update.message.reply_text(
                "Bu chat ID ile kayıtlı grup bulunamadı. Önce /setgroup kullanın."
            )
            return
        updated = await database.set_telegram_group_duration(
            chat_id=target_chat_id,
            membership_mode=membership_mode,
            default_membership_days=default_membership_days,
            changed_at=utc_now(),
        )
        if updated is None:
            await update.message.reply_text(
                "Grup ayarı eşzamanlı başka bir işlemde değişti. Tekrar deneyin."
            )
            return
        mode_text, duration_text = _membership_policy_text(updated)
        await update.message.reply_text(
            "✅ Grup üyelik politikası güncellendi.\n\n"
            f"Grup: {updated['title']}\n"
            f"Chat ID: {updated['chat_id']}\n"
            f"Üyelik modu: {mode_text}\n"
            f"Varsayılan süre: {duration_text}"
        )
    except Exception:
        logger.exception("/groupduration komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Grup üyelik politikası güncellenirken beklenmeyen hata oluştu."
            )


async def use_group_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Eski aktif grup komutunun kaldırıldığını bildirir."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None:
            return
        del database
        await update.message.reply_text(DEPRECATED_ACTIVE_GROUP_MESSAGE)
    except Exception:
        logger.exception("/usegroup komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Aktif grup değiştirilirken beklenmeyen bir hata oluştu."
            )


async def remove_group_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Kayıtlı grubu üyelik geçmişine dokunmadan kaldırır."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None:
            return
        selector = _parse_selector(context.args)
        if selector is None:
            await update.message.reply_text(
                "Kullanım: /removegroup <numara veya chat_id>"
            )
            return

        selected = await database.resolve_telegram_group(selector)
        if selected is None:
            await update.message.reply_text(
                "Belirtilen sıra numarası veya chat ID ile kayıtlı grup bulunamadı."
            )
            return

        # Sıra numarası eşzamanlı bir işlemde kayarsa farklı grup silinmesin.
        removed = await database.remove_telegram_group(
            int(selected["chat_id"]),
            utc_now(),
        )
        if removed is None:
            await update.message.reply_text(
                "Grup başka bir yönetici işlemi sırasında değişti. Tekrar deneyin."
            )
            return

        result = (
            "Grup kaydı kaldırıldı; eski üyelik ve davet geçmişi korundu.\n\n"
            f"Kaldırılan grup: {removed['title']} ({removed['chat_id']})"
        )
        await update.message.reply_text(result)
    except Exception:
        logger.exception("/removegroup komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Grup kaldırılırken beklenmeyen bir hata oluştu."
            )


async def active_group_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Eski aktif grup komutunun kaldırıldığını bildirir."""
    try:
        settings, database = _dependencies(context)
        if not await _require_configured_admin(update, settings):
            return
        if update.message is None:
            return

        del database
        await update.message.reply_text(DEPRECATED_ACTIVE_GROUP_MESSAGE)
    except Exception:
        logger.exception("/activegroup komutu işlenirken hata oluştu.")
        if update.message is not None:
            await update.message.reply_text(
                "Aktif grup bilgisi alınırken beklenmeyen bir hata oluştu."
            )
