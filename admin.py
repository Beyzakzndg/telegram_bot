"""Yönetici butonlarını ve komutlarını yönetir."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from math import ceil
from typing import Any, Protocol

from telegram import (
    Bot,
    CallbackQuery,
    ChatMember,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from config import Settings
from database import MAX_MEMBERSHIP_DAYS, Database
from group_management import inspect_bot_group
from utils import (
    LOGGER_NAME,
    display_username,
    format_datetime,
    remove_user_from_group,
    split_message,
    utc_now,
)

logger = logging.getLogger(LOGGER_NAME)
GROUPS_PER_PAGE = 6
CUSTOM_DURATION_INPUT = 2
CUSTOM_DURATION_STATE_KEY = "pending_membership_duration"
PRESET_DURATION_DAYS = (1, 7, 15, 30, 90, 180, 365)


class ApprovalResponse(Protocol):
    """Onay sonucunu callback veya mesaj üzerinden gösterebilen hedef."""

    async def edit_message_text(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        """Onay sonucunu yöneticiye gönderir."""


class _MessageApprovalResponse:
    """Özel süre mesajını normal onay yanıtı arayüzüne uyarlar."""

    def __init__(self, message: Any) -> None:
        self._message = message

    async def edit_message_text(
        self,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        return await self._message.reply_text(text, reply_markup=reply_markup)


@dataclass(frozen=True, slots=True)
class MembershipDuration:
    """Tek başvuru için doğrulanmış süre seçimini taşır."""

    duration_days: int | None
    absolute_end: datetime | None
    label: str

    def provisional_end(self, approved_at: datetime) -> datetime | None:
        """Onay ekranı ve pending kayıt için geçici bitişi döndürür."""
        if self.duration_days is not None:
            return approved_at + timedelta(days=self.duration_days)
        return self.absolute_end


def application_review_text(application: dict[str, object]) -> str:
    """Başvurunun ilk yönetici inceleme metnini üretir."""
    return (
        "Yeni Başvuru\n\n"
        f"Ad Soyad: {application['full_name']}\n"
        f"Telegram ID: {application['user_id']}\n"
        f"Kullanıcı adı: {display_username(application.get('username'))}"
    )


def application_review_keyboard(application_id: int) -> InlineKeyboardMarkup:
    """Onay ve ret işlemlerinin kısa callback klavyesini üretir."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Onayla",
                    callback_data=f"ap:{application_id}",
                ),
                InlineKeyboardButton(
                    "❌ Reddet",
                    callback_data=f"rj:{application_id}",
                ),
            ]
        ]
    )


def _group_selection_keyboard(
    groups: list[dict[str, object]],
    *,
    application_id: int,
    page: int,
    page_count: int,
) -> InlineKeyboardMarkup:
    """Bir grup sayfasını kısa ve manipülasyona dayanıklı callback'lerle üretir."""
    rows = [
        [
            InlineKeyboardButton(
                str(group["title"])[:60],
                callback_data=f"ag:{application_id}:{group['id']}",
            )
        ]
        for group in groups
    ]
    navigation: list[InlineKeyboardButton] = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                "⬅️ Önceki",
                callback_data=f"pg:{application_id}:{page - 1}",
            )
        )
    if page + 1 < page_count:
        navigation.append(
            InlineKeyboardButton(
                "Sonraki ➡️",
                callback_data=f"pg:{application_id}:{page + 1}",
            )
        )
    if navigation:
        rows.append(navigation)
    rows.append(
        [
            InlineKeyboardButton(
                "⬅️ Geri",
                callback_data=f"bk:{application_id}",
            ),
            InlineKeyboardButton(
                "❌ İptal",
                callback_data=f"cx:{application_id}",
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _show_group_selection(
    query: CallbackQuery,
    database: Database,
    *,
    application_id: int,
    requested_page: int,
) -> None:
    """Kayıtlı grupları altışarlı ve sınırlandırılmış sayfalarla gösterir."""
    group_count = await database.count_telegram_groups()
    page_count = max(1, ceil(group_count / GROUPS_PER_PAGE))
    page = min(max(0, requested_page), page_count - 1)
    groups = await database.list_telegram_groups_page(
        offset=page * GROUPS_PER_PAGE,
        limit=GROUPS_PER_PAGE,
    )
    detail = (
        "\n\nKayıtlı grup bulunmuyor. Önce hedef grupta /setgroup kullanın."
        if not groups
        else f"\n\nSayfa {page + 1}/{page_count}"
    )
    await query.edit_message_text(
        f"Hedef grubu seçin:{detail}",
        reply_markup=_group_selection_keyboard(
            groups,
            application_id=application_id,
            page=page,
            page_count=page_count,
        ),
    )


def _group_policy_text(group: dict[str, object], settings: Settings) -> str:
    """Grubun üyelik politikasını yöneticiye Türkçe gösterir."""
    mode = str(group.get("membership_mode") or "fixed")
    if mode == "unlimited":
        return "Süresiz"
    if mode == "admin_select":
        return "Her başvuruda yönetici seçer"
    days = int(group.get("default_membership_days") or settings.membership_days)
    return f"{days} gün"


def _default_duration(
    group: dict[str, object],
    settings: Settings,
) -> MembershipDuration | None:
    """Grup politikasının doğrudan onaylanabilir varsayılanını döndürür."""
    mode = str(group.get("membership_mode") or "fixed")
    if mode == "unlimited":
        return MembershipDuration(None, None, "Süresiz")
    if mode == "fixed":
        days = int(group.get("default_membership_days") or settings.membership_days)
        if not 1 <= days <= MAX_MEMBERSHIP_DAYS:
            raise ValueError("Grubun varsayılan üyelik süresi geçersiz.")
        return MembershipDuration(days, None, f"{days} gün")
    if mode == "admin_select":
        return None
    raise ValueError("Grubun üyelik modu geçersiz.")


def _duration_selection_keyboard(
    *,
    application_id: int,
    group: dict[str, object],
    settings: Settings,
) -> InlineKeyboardMarkup:
    """Grup politikasına uygun kısa süre callback klavyesini üretir."""
    group_id = int(group["id"])
    mode = str(group.get("membership_mode") or "fixed")
    rows: list[list[InlineKeyboardButton]] = []
    default_duration = _default_duration(group, settings)
    if mode == "unlimited":
        rows.append(
            [
                InlineKeyboardButton(
                    "✅ Süresiz onayla",
                    callback_data=f"du:{application_id}:{group_id}:inf",
                )
            ]
        )
    else:
        if mode == "fixed" and default_duration is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✅ Varsayılanı kullan ({default_duration.label})",
                        callback_data=f"du:{application_id}:{group_id}:def",
                    )
                ]
            )
        for index in range(0, len(PRESET_DURATION_DAYS), 2):
            buttons = [
                InlineKeyboardButton(
                    f"{days} gün",
                    callback_data=f"du:{application_id}:{group_id}:{days}",
                )
                for days in PRESET_DURATION_DAYS[index : index + 2]
            ]
            rows.append(buttons)
        rows.append(
            [
                InlineKeyboardButton(
                    "♾ Süresiz",
                    callback_data=f"du:{application_id}:{group_id}:inf",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "📅 Özel tarih",
                    callback_data=f"du:{application_id}:{group_id}:custom",
                ),
                InlineKeyboardButton(
                    "🔢 Özel gün",
                    callback_data=f"du:{application_id}:{group_id}:days",
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                "⬅️ Geri",
                callback_data=f"gb:{application_id}",
            ),
            InlineKeyboardButton(
                "❌ İptal",
                callback_data=f"cx:{application_id}",
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


async def _show_duration_selection(
    query: ApprovalResponse,
    database: Database,
    settings: Settings,
    *,
    application_id: int,
    selected_group_id: int,
) -> None:
    """Seçilen grubun politikasına göre süre seçim ekranını gösterir."""
    group = await database.get_telegram_group_by_id(selected_group_id)
    if group is None:
        await query.edit_message_text(
            "Seçilen grup artık kayıtlı değil. Lütfen yeniden grup seçin.",
            reply_markup=application_review_keyboard(application_id),
        )
        return
    await query.edit_message_text(
        f"Hedef grup:\n{group['title']}\n\n"
        f"Grup politikası: {_group_policy_text(group, settings)}\n\n"
        "Üyelik süresini seçin:",
        reply_markup=_duration_selection_keyboard(
            application_id=application_id,
            group=group,
            settings=settings,
        ),
    )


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


def _is_current_chat_member(chat_member: object) -> bool:
    """Telegram üye durumunun kullanıcının halen grupta olduğunu belirtir."""
    status = getattr(chat_member, "status", "")
    if status in {"member", "administrator", "creator"}:
        return True
    return status == "restricted" and bool(getattr(chat_member, "is_member", False))


def _invite_fingerprint(invite_link: str) -> str:
    """Davet bağlantısını loga yazmadan aynı linki izlemeyi sağlar."""
    return hashlib.sha256(invite_link.encode("utf-8")).hexdigest()[:12]


async def _revoke_previous_invite(
    bot: Bot,
    *,
    chat_id: int,
    application_id: int,
    selected_group_id: int,
    user_id: int,
    invite_link: str,
) -> None:
    """Yeniden başvuruda önceki linki güvenli biçimde döndürür."""
    try:
        await bot.revoke_chat_invite_link(
            chat_id=chat_id,
            invite_link=invite_link,
        )
        logger.info(
            "Önceki davet linki iptal edildi | application_id=%s user_id=%s "
            "selected_group_id=%s selected_chat_id=%s invite_ref=%s",
            application_id,
            user_id,
            selected_group_id,
            chat_id,
            _invite_fingerprint(invite_link),
        )
    except BadRequest as exc:
        logger.warning(
            "Önceki davet linki zaten geçersiz veya iptal edilmiş | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s invite_ref=%s telegram_error=%s",
            application_id,
            user_id,
            selected_group_id,
            chat_id,
            _invite_fingerprint(invite_link),
            exc,
        )
    except TelegramError:
        logger.exception(
            "Önceki davet linki iptal edilemedi; yeni link üretilecek | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s invite_ref=%s",
            application_id,
            user_id,
            selected_group_id,
            chat_id,
            _invite_fingerprint(invite_link),
        )


async def _revoke_failed_invite(
    bot: Bot,
    *,
    chat_id: int,
    application_id: int,
    selected_group_id: int,
    user_id: int,
    invite_link: str,
) -> None:
    """Tamamlanamayan onay işleminde yalnızca yeni linki geri alır."""
    try:
        await bot.revoke_chat_invite_link(
            chat_id=chat_id,
            invite_link=invite_link,
        )
        logger.info(
            "Başarısız işlem sonrası yeni davet linki iptal edildi | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s invite_ref=%s",
            application_id,
            user_id,
            selected_group_id,
            chat_id,
            _invite_fingerprint(invite_link),
        )
    except TelegramError:
        logger.exception(
            "Başarısız işlem sonrası yeni davet linki iptal edilemedi | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s invite_ref=%s",
            application_id,
            user_id,
            selected_group_id,
            chat_id,
            _invite_fingerprint(invite_link),
        )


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


def _parse_application_callback(
    data: str,
) -> tuple[str, int, int | None, str | None]:
    """Yeni ve önceki sürüm callback verilerini sayısal alanlarla çözümler."""
    parts = data.split(":")
    if len(parts) == 2 and parts[0] in {
        "ap",
        "rj",
        "bk",
        "gb",
        "cx",
        "approve",
        "reject",
    }:
        action = {"approve": "ap", "reject": "rj"}.get(parts[0], parts[0])
        return action, int(parts[1]), None, None
    if len(parts) == 3 and parts[0] in {"ag", "pg"}:
        return parts[0], int(parts[1]), int(parts[2]), None
    if len(parts) == 4 and parts[0] == "du":
        return parts[0], int(parts[1]), int(parts[2]), parts[3]
    raise ValueError("Desteklenmeyen başvuru callback verisi.")


def _duration_from_callback(
    code: str,
    group: dict[str, object],
    settings: Settings,
) -> MembershipDuration:
    """Kısa süre kodunu doğrulanmış süre seçimine dönüştürür."""
    if code == "def":
        default_duration = _default_duration(group, settings)
        if (
            str(group.get("membership_mode") or "fixed") != "fixed"
            or default_duration is None
        ):
            raise ValueError("Bu grup için varsayılan süre seçilemez.")
        return default_duration
    if code == "inf":
        return MembershipDuration(None, None, "Süresiz")
    try:
        days = int(code)
    except ValueError as exc:
        raise ValueError("Geçersiz üyelik süresi seçimi.") from exc
    if not 1 <= days <= MAX_MEMBERSHIP_DAYS:
        raise ValueError(f"Üyelik süresi 1-{MAX_MEMBERSHIP_DAYS} gün olmalıdır.")
    return MembershipDuration(days, None, f"{days} gün")


async def application_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Yöneticinin başvuruyu onaylama veya reddetme seçimini işler."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    application_id: int | None = None
    user_id: int | None = None
    selected_group_id: int | None = None
    try:
        settings, database = _dependencies(context)
        if not _is_admin(query.from_user.id, settings):
            logger.warning(
                "Yetkisiz başvuru callback denemesi | application_id=None "
                "user_id=None selected_group_id=None selected_chat_id=None "
                "actor_user_id=%s",
                query.from_user.id,
            )
            await query.answer("Bu işlem için yetkin yok.", show_alert=True)
            return
        await query.answer()

        action, application_id, value, duration_code = _parse_application_callback(
            query.data
        )
        user_id = application_id
        selected_group_id = value if action in {"ag", "du"} else None
        application = await database.get_application(application_id)
        if application is None:
            await query.edit_message_text("Bu başvuru bulunamadı.")
            return
        if application["status"] != "pending":
            await query.edit_message_text("Bu başvuru daha önce sonuçlandırılmış.")
            return

        if action == "rj":
            await _reject_application(
                query=query,
                context=context,
                database=database,
                application=application,
            )
            return
        if action == "ap":
            await _show_group_selection(
                query,
                database,
                application_id=application_id,
                requested_page=0,
            )
            return
        if action == "pg":
            if value is None:
                raise ValueError("Sayfa numarası eksik.")
            await _show_group_selection(
                query,
                database,
                application_id=application_id,
                requested_page=value,
            )
            return
        if action == "gb":
            await _show_group_selection(
                query,
                database,
                application_id=application_id,
                requested_page=0,
            )
            return
        if action == "bk":
            await query.edit_message_text(
                application_review_text(application),
                reply_markup=application_review_keyboard(application_id),
            )
            return
        if action == "cx":
            await query.edit_message_text(
                f"{application_review_text(application)}\n\n"
                "Grup seçimi iptal edildi. Başvuru beklemede bırakıldı.",
                reply_markup=None,
            )
            return
        if action == "ag" and value is not None:
            await _show_duration_selection(
                query,
                database,
                settings,
                application_id=application_id,
                selected_group_id=value,
            )
            return
        if action != "du" or value is None or duration_code is None:
            raise ValueError("Hedef grup seçimi eksik.")
        selected_group = await database.get_telegram_group_by_id(value)
        if selected_group is None:
            await query.edit_message_text(
                "Seçilen grup artık kayıtlı değil. Lütfen yeniden grup seçin.",
                reply_markup=application_review_keyboard(application_id),
            )
            return
        duration = _duration_from_callback(
            duration_code,
            selected_group,
            settings,
        )
        await _approve_application(
            query=query,
            context=context,
            settings=settings,
            database=database,
            application=application,
            selected_group_id=value,
            duration=duration,
        )
    except (ValueError, KeyError):
        logger.exception(
            "Geçersiz başvuru butonu verisi alındı | application_id=%s "
            "user_id=%s selected_group_id=%s selected_chat_id=None",
            application_id,
            user_id,
            selected_group_id,
        )
        await query.edit_message_text("Başvuru verisi geçersiz.")
    except Exception:
        logger.exception(
            "Başvuru işlemi sırasında beklenmeyen hata oluştu | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=None",
            application_id,
            user_id,
            selected_group_id,
        )
        await query.edit_message_text(
            "Başvuru işlenirken beklenmeyen bir hata oluştu. "
            "Ayrıntılar log dosyasına yazıldı."
        )


async def start_custom_duration_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Özel tarih veya gün girişi için yönetici diyaloğunu başlatır."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    try:
        settings, database = _dependencies(context)
        if not _is_admin(query.from_user.id, settings):
            await query.answer("Bu işlem için yetkin yok.", show_alert=True)
            return ConversationHandler.END
        await query.answer()
        action, application_id, selected_group_id, duration_code = (
            _parse_application_callback(query.data)
        )
        if (
            action != "du"
            or selected_group_id is None
            or duration_code not in {"custom", "days"}
        ):
            raise ValueError("Geçersiz özel süre callback verisi.")

        application = await database.get_application(application_id)
        group = await database.get_telegram_group_by_id(selected_group_id)
        if application is None or application["status"] != "pending":
            await query.edit_message_text(
                "Bu başvuru artık beklemede değil; süre girişi başlatılmadı."
            )
            return ConversationHandler.END
        if group is None:
            await query.edit_message_text(
                "Seçilen grup artık kayıtlı değil. Lütfen yeniden grup seçin."
            )
            return ConversationHandler.END
        if str(group.get("membership_mode") or "fixed") == "unlimited":
            await query.edit_message_text(
                "Bu grubun politikası süresizdir; özel süre girilemez."
            )
            return ConversationHandler.END

        context.user_data[CUSTOM_DURATION_STATE_KEY] = {
            "application_id": application_id,
            "selected_group_id": selected_group_id,
            "kind": duration_code,
        }
        if duration_code == "custom":
            prompt = (
                "Üyelik bitiş tarihini GG.AA.YYYY biçiminde gönderin. Örnek: 31.12.2026"
            )
        else:
            prompt = (
                "Üyelik süresini gün olarak gönderin "
                f"(1-{MAX_MEMBERSHIP_DAYS}). Örnek: 45"
            )
        await query.edit_message_text(f"{prompt}\n\nİptal etmek için /iptal yazın.")
        return CUSTOM_DURATION_INPUT
    except Exception:
        context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
        logger.exception(
            "Özel süre girişi başlatılamadı | application_id=None user_id=None "
            "selected_group_id=None selected_chat_id=None"
        )
        await query.edit_message_text("Özel süre girişi başlatılamadı.")
        return ConversationHandler.END


def _parse_custom_duration_message(
    text: str,
    *,
    kind: str,
    settings: Settings,
    now: datetime,
) -> MembershipDuration:
    """Yönetici metnini gün veya Türkiye saatinde özel tarihe dönüştürür."""
    cleaned = text.strip()
    if kind == "days":
        try:
            days = int(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Gün sayısı 1-{MAX_MEMBERSHIP_DAYS} arasında tam sayı olmalıdır."
            ) from exc
        if not 1 <= days <= MAX_MEMBERSHIP_DAYS:
            raise ValueError(f"Gün sayısı 1-{MAX_MEMBERSHIP_DAYS} arasında olmalıdır.")
        return MembershipDuration(days, None, f"{days} gün")

    if kind != "custom":
        raise ValueError("Özel süre türü geçersiz.")
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", cleaned) is None:
        raise ValueError(
            "Tarih biçimi geçersiz. GG.AA.YYYY biçimini kullanın. Örnek: 31.12.2026"
        )
    try:
        day, month, year = (int(part) for part in cleaned.split("."))
        parsed_date = date(year, month, day)
    except ValueError as exc:
        raise ValueError("Geçersiz bir tarih girdiniz. Örnek: 31.12.2026") from exc
    local_end = datetime.combine(
        parsed_date,
        time(23, 59, 59),
        tzinfo=settings.timezone,
    )
    absolute_end = local_end.astimezone(timezone.utc)
    if absolute_end <= now:
        raise ValueError("Geçmiş bir üyelik bitiş tarihi seçilemez.")
    return MembershipDuration(
        None,
        absolute_end,
        f"{parsed_date.strftime('%d.%m.%Y')} tarihine kadar",
    )


async def receive_custom_duration_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Yönetici metnini doğrulayıp gerçek onay işlemini başlatır."""
    if (
        update.message is None
        or update.message.text is None
        or update.effective_user is None
    ):
        return CUSTOM_DURATION_INPUT
    try:
        settings, database = _dependencies(context)
        if not _is_admin(update.effective_user.id, settings):
            await update.message.reply_text(
                "Bu süre girişini yalnızca yapılandırılmış yönetici tamamlayabilir."
            )
            return ConversationHandler.END
        state = context.user_data.get(CUSTOM_DURATION_STATE_KEY)
        if not isinstance(state, dict):
            await update.message.reply_text(
                "Bekleyen özel süre işlemi bulunamadı. Başvuruyu yeniden açın."
            )
            return ConversationHandler.END
        application_id = int(state["application_id"])
        selected_group_id = int(state["selected_group_id"])
        kind = str(state["kind"])
        application = await database.get_application(application_id)
        group = await database.get_telegram_group_by_id(selected_group_id)
        if application is None or application["status"] != "pending":
            context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
            await update.message.reply_text(
                "Başvuru artık beklemede değil; süre girişi iptal edildi."
            )
            return ConversationHandler.END
        if group is None:
            context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
            await update.message.reply_text(
                "Seçilen grup artık kayıtlı değil; süre girişi iptal edildi."
            )
            return ConversationHandler.END

        duration = _parse_custom_duration_message(
            update.message.text,
            kind=kind,
            settings=settings,
            now=utc_now(),
        )
        context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
        await _approve_application(
            query=_MessageApprovalResponse(update.message),
            context=context,
            settings=settings,
            database=database,
            application=application,
            selected_group_id=selected_group_id,
            duration=duration,
        )
        return ConversationHandler.END
    except ValueError as exc:
        await update.message.reply_text(f"⚠️ {exc}\n\nLütfen tekrar deneyin.")
        return CUSTOM_DURATION_INPUT
    except Exception:
        context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
        logger.exception("Özel üyelik süresi işlenirken hata oluştu.")
        await update.message.reply_text(
            "Özel süre işlenemedi. Başvuru beklemede bırakıldı."
        )
        return ConversationHandler.END


async def cancel_custom_duration_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Yarım kalan özel süre girişini başvuruyu silmeden kapatır."""
    context.user_data.pop(CUSTOM_DURATION_STATE_KEY, None)
    if update.message is not None:
        await update.message.reply_text(
            "Süre seçimi iptal edildi. Başvuru beklemede bırakıldı."
        )
    return ConversationHandler.END


async def _reject_application(
    *,
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    database: Database,
    application: dict[str, object],
) -> None:
    """Başvuruyu reddeder ve kullanıcıyı bilgilendirir."""
    user_id = int(application["user_id"])
    rejected = await database.transition_application_status(
        user_id,
        "pending",
        "rejected",
        utc_now(),
    )
    if not rejected:
        await query.edit_message_text("Bu başvuru başka bir işlemde sonuçlandırıldı.")
        return
    logger.info(
        "Başvuru reddedildi | application_id=%s user_id=%s "
        "selected_group_id=None selected_chat_id=None",
        user_id,
        user_id,
    )
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=("Başvurun değerlendirildi ancak şu anda onaylanmadı."),
        )
    except TelegramError:
        logger.exception(
            "Ret mesajı kullanıcıya gönderilemedi | application_id=%s "
            "user_id=%s selected_group_id=None selected_chat_id=None",
            user_id,
            user_id,
        )
    await query.edit_message_text(
        "❌ Başvuru reddedildi.\n\n"
        f"Ad Soyad: {application['full_name']}\n"
        f"Telegram ID: {user_id}"
    )


async def _approve_application(
    *,
    query: ApprovalResponse,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
    database: Database,
    application: dict[str, object],
    selected_group_id: int,
    duration: MembershipDuration | None = None,
) -> None:
    """Seçilen gruba doğrulanmış davet üretip başvuruyu atomik sonuçlandırır."""
    user_id = int(application["user_id"])
    application_id = user_id
    selected_group = await database.get_telegram_group_by_id(selected_group_id)
    if selected_group is None:
        logger.warning(
            "Seçilen grup artık kayıtlı değil | application_id=%s user_id=%s "
            "selected_group_id=%s selected_chat_id=None",
            application_id,
            user_id,
            selected_group_id,
        )
        await query.edit_message_text(
            "Seçilen grup artık kayıtlı değil. Lütfen yeniden grup seçin.",
            reply_markup=application_review_keyboard(application_id),
        )
        return
    target_group_id = int(selected_group["chat_id"])
    target_group_title = str(selected_group["title"])
    group_mode = str(selected_group.get("membership_mode") or "fixed")
    if duration is None:
        duration = _default_duration(selected_group, settings)
        if duration is None:
            await _show_duration_selection(
                query,
                database,
                settings,
                application_id=application_id,
                selected_group_id=selected_group_id,
            )
            return
    if group_mode == "unlimited" and (
        duration.duration_days is not None or duration.absolute_end is not None
    ):
        await query.edit_message_text(
            "Bu grubun üyelik politikası süresizdir. Süre seçimini yeniden yapın."
        )
        return
    if (
        duration.duration_days is not None
        and not 1 <= duration.duration_days <= MAX_MEMBERSHIP_DAYS
    ):
        await query.edit_message_text("Seçilen üyelik süresi geçersiz.")
        return
    if duration.absolute_end is not None:
        if duration.absolute_end.tzinfo is None:
            await query.edit_message_text("Özel üyelik bitiş tarihi saat dilimsiz.")
            return
        if duration.absolute_end <= utc_now():
            await query.edit_message_text("Geçmiş üyelik bitiş tarihi kullanılamaz.")
            return

    access = await inspect_bot_group(context.bot, target_group_id)
    group_still_registered = await database.update_telegram_group_access(
        chat_id=target_group_id,
        bot_is_admin=access.bot_is_admin,
        can_invite_users=access.can_invite_users,
        can_restrict_members=access.can_restrict_members,
        title=access.title,
        chat_type=access.chat_type,
        changed_at=utc_now(),
    )
    if not group_still_registered:
        logger.warning(
            "Seçilen grup doğrulama sırasında silindi | application_id=%s "
            "user_id=%s selected_group_id=%s selected_chat_id=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
        )
        await query.edit_message_text(
            "Seçilen grup artık kayıtlı değil. Lütfen yeniden grup seçin.",
            reply_markup=application_review_keyboard(application_id),
        )
        return
    if not access.ready:
        logger.warning(
            "Seçilen grup onaya uygun değil | application_id=%s user_id=%s "
            "selected_group_id=%s selected_chat_id=%s reason=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
            access.user_message(),
        )
        await query.edit_message_text(
            "⚠️ Başvuru onaylanamadı.\n\n"
            f"{access.user_message()}\n"
            "Botu gruba yönetici yapıp davet bağlantısı oluşturma ve "
            "kullanıcıları yasaklama izinlerini ver."
        )
        return

    claimed = await database.transition_application_status(
        user_id,
        "pending",
        "processing",
        utc_now(),
    )
    if not claimed:
        logger.warning(
            "Başvuru eşzamanlı işlem tarafından sahiplenildi | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
        )
        await query.edit_message_text("Başvuru başka bir işlemde güncellendi.")
        return

    invite_link_value: str | None = None
    approval_persisted = False
    try:
        applicant_member = await context.bot.get_chat_member(
            chat_id=target_group_id,
            user_id=user_id,
        )
        if _is_current_chat_member(applicant_member):
            logger.warning(
                "Başvuran kullanıcı zaten hedef grupta; davet linki "
                "oluşturulmadı | application_id=%s user_id=%s "
                "selected_group_id=%s selected_chat_id=%s member_status=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
                applicant_member.status,
            )
            await database.set_application_status(user_id, "pending", utc_now())
            await query.edit_message_text(
                "⚠️ Kullanıcı zaten hedef grubun üyesi.\n\n"
                "Yeni davet bağlantısı oluşturulmadı. Kullanıcı gruptan "
                "ayrıldıktan sonra başvuruyu yeniden onaylayabilirsiniz."
            )
            return

        if applicant_member.status == ChatMember.BANNED:
            await context.bot.unban_chat_member(
                chat_id=target_group_id,
                user_id=user_id,
                only_if_banned=True,
            )
            logger.info(
                "Başvuran kullanıcının önceki yasağı kaldırıldı | "
                "application_id=%s user_id=%s selected_group_id=%s "
                "selected_chat_id=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
            )

        previous_membership = await database.get_membership(
            user_id,
            target_group_id,
        )
        previous_invite_link = (
            str(previous_membership["invite_link"])
            if previous_membership and previous_membership.get("invite_link")
            else None
        )
        if previous_invite_link is not None:
            await _revoke_previous_invite(
                context.bot,
                chat_id=target_group_id,
                application_id=application_id,
                selected_group_id=selected_group_id,
                user_id=user_id,
                invite_link=previous_invite_link,
            )

        approved_at = utc_now()
        invite_expires_at = approved_at + timedelta(hours=24)
        invite_expire_timestamp = int(invite_expires_at.timestamp())
        provisional_end = duration.provisional_end(approved_at)
        invite = await context.bot.create_chat_invite_link(
            chat_id=target_group_id,
            name=f"Başvuru-{user_id}",
            expire_date=invite_expire_timestamp,
            creates_join_request=False,
        )
        invite_link_value = invite.invite_link
        if (
            previous_invite_link is not None
            and invite_link_value == previous_invite_link
        ):
            raise RuntimeError("Telegram önceki davet bağlantısını yeniden döndürdü.")

        target_chat = await context.bot.get_chat(target_group_id)
        if target_chat.id != target_group_id:
            raise RuntimeError(
                "Davet bağlantısı beklenmeyen hedef grup için oluşturuldu."
            )
        if invite.is_revoked:
            raise RuntimeError(
                "Telegram yeni davet bağlantısını iptal edilmiş döndürdü."
            )
        if invite.creates_join_request:
            raise RuntimeError(
                "Davet bağlantısı beklenmeden katılım isteği gerektiriyor."
            )
        if invite.member_limit not in (None, 0):
            raise RuntimeError("Davet bağlantısında beklenmeyen üye limiti bulunuyor.")
        if invite.expire_date is None:
            raise RuntimeError(
                "Telegram davet bağlantısı için bitiş zamanı döndürmedi."
            )

        confirmed_expires_at = invite.expire_date
        if confirmed_expires_at.tzinfo is None:
            confirmed_expires_at = confirmed_expires_at.replace(tzinfo=timezone.utc)
        else:
            confirmed_expires_at = confirmed_expires_at.astimezone(timezone.utc)
        if abs(int(confirmed_expires_at.timestamp()) - invite_expire_timestamp) > 1:
            raise RuntimeError(
                "Telegram'ın döndürdüğü davet bitiş zamanı istenen zamanla uyuşmuyor."
            )
        invite_expires_at = confirmed_expires_at
        invite_reference = _invite_fingerprint(invite_link_value)
        logger.info(
            "Davet linki Telegram yanıtıyla doğrulandı | application_id=%s "
            "user_id=%s selected_group_id=%s selected_chat_id=%s "
            "group_type=%s invite_ref=%s expires_at=%s "
            "is_revoked=%s creates_join_request=%s member_limit=%s",
            application_id,
            user_id,
            selected_group_id,
            target_chat.id,
            target_chat.type,
            invite_reference,
            invite_expires_at.isoformat(),
            invite.is_revoked,
            invite.creates_join_request,
            invite.member_limit,
        )

        await database.create_pending_membership(
            user_id=user_id,
            full_name=str(application["full_name"]),
            username=(
                str(application["username"]) if application.get("username") else None
            ),
            approved_at=approved_at,
            provisional_end=provisional_end,
            duration_days=duration.duration_days,
            invite_link=invite_link_value,
            invite_chat_id=target_group_id,
            invite_expires_at=invite_expires_at,
        )
        stored_membership = await database.get_membership(
            user_id,
            target_group_id,
        )
        if (
            stored_membership is None
            or stored_membership.get("invite_link") != invite_link_value
            or stored_membership.get("invite_chat_id") != target_group_id
            or stored_membership.get("status") != "pending_join"
            or stored_membership.get("duration_days") != duration.duration_days
            or (
                provisional_end is None
                and stored_membership.get("end_date") is not None
            )
            or (
                provisional_end is not None
                and stored_membership.get("end_date") != provisional_end.isoformat()
            )
        ):
            raise RuntimeError("Yeni davet bağlantısı üyelik kaydına doğru yazılamadı.")
        stored_invite_link = str(stored_membership["invite_link"])

        await database.set_application_status(user_id, "approved", utc_now())
        approval_persisted = True
        logger.info(
            "Başvuru onaylandı ve yeni davet linki kaydedildi | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s invite_ref=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
            invite_reference,
        )

        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "Başvurun onaylandı! 🎉\n\n"
                    "Aşağıdaki bağlantıdan özel Telegram grubuna "
                    "katılabilirsin:\n\n"
                    f"{stored_invite_link}\n\n"
                    "Bu bağlantı 24 saat geçerlidir.\n"
                    "Üyelik süren gruba katıldığın anda başlar.\n"
                    f"Üyelik süresi: {duration.label}"
                ),
            )
            logger.info(
                "Davet linki kullanıcıya gönderildi | application_id=%s "
                "user_id=%s selected_group_id=%s selected_chat_id=%s "
                "invite_ref=%s stored_link_match=true",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
                _invite_fingerprint(stored_invite_link),
            )
        except TelegramError as exc:
            logger.exception(
                "Onay ve davet mesajı kullanıcıya gönderilemedi; işlem geri "
                "alınacak | application_id=%s user_id=%s selected_group_id=%s "
                "selected_chat_id=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
            )
            approval_persisted = False
            await _revoke_failed_invite(
                context.bot,
                chat_id=target_group_id,
                application_id=application_id,
                selected_group_id=selected_group_id,
                user_id=user_id,
                invite_link=invite_link_value,
            )
            await database.set_membership_status(
                user_id,
                "delivery_failed",
                utc_now(),
                "invite_delivery_failed",
                invite_chat_id=target_group_id,
            )
            await database.set_application_status(user_id, "pending", utc_now())
            await query.edit_message_text(
                "⚠️ Davet bağlantısı kullanıcıya gönderilemedi.\n\n"
                "Yeni bağlantı iptal edildi ve başvuru beklemede bırakıldı.\n"
                f"Ayrıntı: {escape(str(exc))}"
            )
            return

        try:
            membership_end_text = (
                "\nÜyelik bitişi: "
                f"{format_datetime(provisional_end, settings.timezone)}"
                if provisional_end is not None
                else ""
            )
            await query.edit_message_text(
                "✅ Başvuru onaylandı\n\n"
                f"Kullanıcı: {application['full_name']}\n"
                f"Hedef grup: {access.title or target_group_title}\n"
                f"Grup ID: {target_group_id}\n"
                f"Üyelik süresi: {duration.label}\n"
                "Davet geçerliliği: "
                f"{format_datetime(invite_expires_at, settings.timezone)}"
                f"{membership_end_text}"
            )
        except Exception:
            logger.exception(
                "Yönetici onay mesajı güncellenemedi; kaydedilmiş davet "
                "linki geçerli bırakıldı | application_id=%s user_id=%s "
                "selected_group_id=%s selected_chat_id=%s invite_ref=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
                invite_reference,
            )
    except TelegramError as exc:
        logger.exception(
            "Davet bağlantısı işlemi Telegram tarafından reddedildi | "
            "application_id=%s user_id=%s selected_group_id=%s "
            "selected_chat_id=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
        )
        if approval_persisted:
            return
        if invite_link_value is not None:
            await _revoke_failed_invite(
                context.bot,
                chat_id=target_group_id,
                application_id=application_id,
                selected_group_id=selected_group_id,
                user_id=user_id,
                invite_link=invite_link_value,
            )
        await database.set_application_status(user_id, "pending", utc_now())
        try:
            await query.edit_message_text(
                "⚠️ Davet bağlantısı oluşturulamadı.\n\n"
                f"Ayrıntı: {escape(str(exc))}\n\n"
                "Botun grupta yönetici olduğunu ve davet bağlantısı "
                "oluşturma yetkisini kontrol et."
            )
        except TelegramError:
            logger.exception(
                "Davet bağlantısı hata mesajı yöneticiye gönderilemedi | "
                "application_id=%s user_id=%s selected_group_id=%s "
                "selected_chat_id=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
            )
    except Exception as exc:
        logger.exception(
            "Onay işlemi tamamlanamadı | application_id=%s user_id=%s "
            "selected_group_id=%s selected_chat_id=%s",
            application_id,
            user_id,
            selected_group_id,
            target_group_id,
        )
        if approval_persisted:
            return
        if invite_link_value is not None:
            await _revoke_failed_invite(
                context.bot,
                chat_id=target_group_id,
                application_id=application_id,
                selected_group_id=selected_group_id,
                user_id=user_id,
                invite_link=invite_link_value,
            )
        await database.set_application_status(user_id, "pending", utc_now())
        try:
            await query.edit_message_text(
                "⚠️ Başvuru onaylanamadı.\n\n"
                f"Ayrıntı: {escape(str(exc))}\n"
                "Tam hata izi log dosyasına kaydedildi."
            )
        except TelegramError:
            logger.exception(
                "Onay hatası yönetici mesajına yazılamadı | application_id=%s "
                "user_id=%s selected_group_id=%s selected_chat_id=%s",
                application_id,
                user_id,
                selected_group_id,
                target_group_id,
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
            start_date = datetime.fromisoformat(str(member["start_date"]))
            group_title = member.get("group_title") or (
                f"Silinmiş grup ({member.get('invite_chat_id')})"
            )
            base = (
                f"👤 {member['full_name']}\n"
                f"🆔 {member['user_id']}\n"
                f"🔗 {display_username(member.get('username'))}\n"
                f"🏷 Grup: {group_title}\n"
                f"🏷 Grup ID: {member.get('invite_chat_id')}\n"
                "📅 Başlangıç: "
                f"{format_datetime(start_date, settings.timezone)}\n"
            )
            if member["end_date"] is None:
                blocks.append(f"{base}📅 Bitiş: Süresiz")
                continue
            end_date = datetime.fromisoformat(str(member["end_date"]))
            remaining = max(0, int((end_date - now).total_seconds()))
            days, remainder = divmod(remaining, 86400)
            hours, remainder = divmod(remainder, 3600)
            minutes = remainder // 60
            blocks.append(
                f"{base}📅 Bitiş: "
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
    """`/uzat ID GÜN [CHAT_ID]` ile tek grup üyeliğini uzatır."""
    try:
        settings, database = _dependencies(context)
        if not await _require_admin(update, settings) or update.message is None:
            return
        if len(context.args) not in {2, 3}:
            await update.message.reply_text(
                "Kullanım: /uzat KULLANICI_ID GÜN [CHAT_ID]\n"
                "Örnek: /uzat 123456789 30 -1001234567890"
            )
            return
        user_id = int(context.args[0])
        days = int(context.args[1])
        invite_chat_id = int(context.args[2]) if len(context.args) == 3 else None
        if user_id <= 0 or days <= 0:
            raise ValueError

        new_end = await database.extend_membership(
            user_id,
            days,
            utc_now(),
            invite_chat_id,
        )
        if new_end is None:
            await update.message.reply_text(
                "Aktif üyelik bulunamadı veya kullanıcının birden fazla grup "
                "üyeliği var. Bu durumda CHAT_ID belirtin."
            )
            return
        await update.message.reply_text(
            "✅ Üyelik uzatıldı.\n\n"
            f"🆔 Telegram ID: {user_id}\n"
            f"🏷 Grup ID: {invite_chat_id or 'tek aktif üyelik'}\n"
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
    """`/kaldir ID [CHAT_ID]` ile kullanıcıyı doğru gruptan çıkarır."""
    try:
        settings, database = _dependencies(context)
        if not await _require_admin(update, settings) or update.message is None:
            return
        if len(context.args) not in {1, 2}:
            await update.message.reply_text(
                "Kullanım: /kaldir KULLANICI_ID [CHAT_ID]\n"
                "Örnek: /kaldir 123456789 -1001234567890"
            )
            return
        user_id = int(context.args[0])
        requested_chat_id = int(context.args[1]) if len(context.args) == 2 else None
        if user_id <= 0:
            raise ValueError

        if requested_chat_id is None:
            active_memberships = await database.get_memberships_for_user(
                user_id,
                status="active",
            )
            if len(active_memberships) != 1:
                await update.message.reply_text(
                    "Aktif üyelik bulunamadı veya kullanıcı birden fazla grupta "
                    "aktif. Bu durumda CHAT_ID belirtin."
                )
                return
            membership = active_memberships[0]
        else:
            membership = await database.get_membership(
                user_id,
                requested_chat_id,
            )
            if membership is None or membership["status"] != "active":
                await update.message.reply_text(
                    "Belirtilen kullanıcı ve grup için aktif üyelik bulunamadı."
                )
                return
        membership_chat_id = int(membership["invite_chat_id"])

        removed, detail = await remove_user_from_group(
            context.bot,
            membership_chat_id,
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
            invite_chat_id=membership_chat_id,
        )
        await update.message.reply_text(
            f"✅ Kullanıcı gruptan çıkarıldı.\nGrup ID: {membership_chat_id}"
        )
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
            "/uzat ID GÜN [CHAT_ID] — Aktif üyeliği uzatır.\n"
            "/kaldir ID [CHAT_ID] — Kullanıcıyı doğru gruptan çıkarır.\n"
            "/setgroup — İçinde bulunulan grubu kaydeder.\n"
            "/groups — Kayıtlı grupları ve bot yetkilerini gösterir.\n"
            "/groupduration [CHAT_ID] unlimited|admin_select|GÜN — "
            "Grup üyelik politikasını ayarlar.\n"
            "/cekilis [ID] — Özel sohbetten veya kayıtlı gruptan çekiliş "
            "oluşturur; ID verilirse detayı gösterir.\n"
            "/cekilisler — Çekiliş geçmişini listeler.\n"
            "/cekilissil ID — Çekilişi geçmişi koruyarak siler.\n"
            "/yenidencekilis ID — Aynı ayarlarla yeni taslak oluşturur.\n"
            "/removegroup NO|CHAT_ID — Grup kaydını kaldırır.\n"
            "/usegroup ve /activegroup — Artık gerekli değildir.\n"
            "/id — Kullanıcı ve sohbet/grup ID bilgisini gösterir.\n"
            "/yardim — Bu mesajı gösterir."
        )
    except Exception:
        logger.exception("/yardim komutu işlenirken hata oluştu.")
