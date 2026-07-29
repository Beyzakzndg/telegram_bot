"""Kayıtlı üyeler üzerinde çalışan yönetici çekiliş sihirbazı."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from math import ceil
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from config import Settings
from database import Database
from utils import LOGGER_NAME, format_datetime, split_message, utc_now

logger = logging.getLogger(LOGGER_NAME)

RAFFLE_GROUP = 20
RAFFLE_WINNER_COUNT = 21
RAFFLE_CUSTOM_WINNER_COUNT = 22
RAFFLE_RESERVE_COUNT = 23
RAFFLE_MEMBER_TYPES = 24
RAFFLE_DATE_FILTER = 25
RAFFLE_BEFORE_DATE = 26
RAFFLE_PREVIOUS_WINNERS = 27
RAFFLE_TITLE = 28

RAFFLE_STATE_KEY = "raffle_wizard"
RAFFLE_GROUPS_PER_PAGE = 6
MAX_RAFFLE_WINNERS = 100
GROUP_CHAT_TYPES = {"group", "supergroup"}


def _dependencies(
    context: ContextTypes.DEFAULT_TYPE,
) -> tuple[Settings, Database]:
    """Uygulama bağımlılıklarını tip güvenli biçimde döndürür."""
    settings = context.application.bot_data["settings"]
    database = context.application.bot_data["database"]
    if not isinstance(settings, Settings) or not isinstance(database, Database):
        raise TypeError("Uygulama bağımlılıkları başlatılmamış.")
    return settings, database


def _is_admin(update: Update, settings: Settings) -> bool:
    """Güncellemeyi gönderen kişinin yapılandırılmış admin olduğunu belirtir."""
    return (
        update.effective_user is not None
        and update.effective_user.id == settings.admin_id
    )


async def _require_admin(
    update: Update,
    settings: Settings,
) -> bool:
    """Komut ve callback için ADMIN_ID kontrolü uygular."""
    if _is_admin(update, settings):
        return True
    callback_query = getattr(update, "callback_query", None)
    message = getattr(update, "message", None)
    if callback_query is not None:
        await callback_query.answer(
            "Bu işlem için yetkin yok.",
            show_alert=True,
        )
    elif message is not None:
        chat = getattr(update, "effective_chat", None)
        if chat is not None and getattr(chat, "type", None) in GROUP_CHAT_TYPES:
            await message.reply_text("❌ Bu komutu kullanma yetkiniz yok.")
        else:
            await message.reply_text("Bu komutu yalnızca yönetici kullanabilir.")
    return False


def _wizard_chat_key(update: Update | None) -> str | None:
    """Sihirbazı aynı adminin farklı sohbetleri arasında izole eder."""
    if update is None:
        return None
    chat = getattr(update, "effective_chat", None)
    if chat is not None and getattr(chat, "id", None) is not None:
        return str(chat.id)
    query = getattr(update, "callback_query", None)
    message = getattr(query, "message", None)
    chat = getattr(message, "chat", None)
    if chat is not None and getattr(chat, "id", None) is not None:
        return str(chat.id)
    return None


def _wizard(
    context: ContextTypes.DEFAULT_TYPE,
    update: Update | None = None,
) -> dict[str, Any]:
    """Mevcut yönetici ve sohbet için geçici sihirbaz state'ini döndürür."""
    states = context.user_data.get(RAFFLE_STATE_KEY)
    if not isinstance(states, dict):
        states = {}
        context.user_data[RAFFLE_STATE_KEY] = states
    key = _wizard_chat_key(update)
    if key is None and len(states) == 1:
        state = next(iter(states.values()))
        if isinstance(state, dict):
            return state
    key = key or "default"
    state = states.get(key)
    if not isinstance(state, dict):
        state = {}
        states[key] = state
    return state


def _clear_wizard(
    context: ContextTypes.DEFAULT_TYPE,
    update: Update | None = None,
) -> None:
    """Yalnızca mevcut sohbetin geçici çekiliş state'ini temizler."""
    states = context.user_data.get(RAFFLE_STATE_KEY)
    if not isinstance(states, dict):
        context.user_data.pop(RAFFLE_STATE_KEY, None)
        return
    key = _wizard_chat_key(update)
    if key is None and len(states) == 1:
        states.clear()
    elif key is not None:
        states.pop(key, None)
    else:
        states.pop("default", None)
    if not states:
        context.user_data.pop(RAFFLE_STATE_KEY, None)


async def _bot_can_send_group_messages(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
) -> tuple[bool, str | None]:
    """Botun gruba inline klavyeli mesaj gönderebildiğini canlı doğrular.

    Telegram'da inline klavye için ayrı bir yönetici izni yoktur; botun gruba
    mesaj gönderebilmesi inline butonları da gönderebilmesi için yeterlidir.
    """
    try:
        bot_user = await context.bot.get_me()
        chat = await context.bot.get_chat(chat_id)
        member = await context.bot.get_chat_member(
            chat_id=chat_id,
            user_id=bot_user.id,
        )
    except TelegramError as exc:
        logger.warning(
            "Grup içi çekiliş için bot erişimi doğrulanamadı | "
            "group_chat_id=%s telegram_error=%s",
            chat_id,
            exc,
        )
        return False, "❌ Bot bu gruba erişemiyor veya mesaj gönderemiyor."

    status = str(getattr(member, "status", ""))
    if status in {"left", "kicked", "banned"}:
        return False, "❌ Bot bu grubun üyesi değil."
    if status == "restricted" and not bool(getattr(member, "can_send_messages", False)):
        return False, "❌ Botun bu gruba mesaj gönderme yetkisi yok."
    if status == "member":
        permissions = getattr(chat, "permissions", None)
        can_send_messages = getattr(permissions, "can_send_messages", None)
        if can_send_messages is False:
            return False, "❌ Botun bu gruba mesaj gönderme yetkisi yok."
    return True, None


def _group_keyboard(
    groups: list[dict[str, Any]],
    *,
    page: int,
    page_count: int,
) -> InlineKeyboardMarkup:
    """Kayıtlı grupları kısa callback verileriyle sayfalar."""
    rows = [
        [
            InlineKeyboardButton(
                str(group["title"])[:60],
                callback_data=f"rw:g:{group['id']}",
            )
        ]
        for group in groups
    ]
    navigation: list[InlineKeyboardButton] = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                "⬅️ Önceki",
                callback_data=f"rw:gp:{page - 1}",
            )
        )
    if page + 1 < page_count:
        navigation.append(
            InlineKeyboardButton(
                "Sonraki ➡️",
                callback_data=f"rw:gp:{page + 1}",
            )
        )
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton("❌ İptal", callback_data="rw:x")])
    return InlineKeyboardMarkup(rows)


async def _show_raffle_groups(
    target: Any,
    database: Database,
    *,
    requested_page: int,
) -> None:
    """Çekiliş hedefi olarak kullanılabilecek kayıtlı grupları gösterir."""
    group_count = await database.count_telegram_groups()
    page_count = max(1, ceil(group_count / RAFFLE_GROUPS_PER_PAGE))
    page = min(max(requested_page, 0), page_count - 1)
    groups = await database.list_telegram_groups_page(
        offset=page * RAFFLE_GROUPS_PER_PAGE,
        limit=RAFFLE_GROUPS_PER_PAGE,
    )
    if groups:
        text = f"🎉 Yeni Çekiliş\n\nHangi grup?\n\nSayfa {page + 1}/{page_count}"
    else:
        text = "Kayıtlı grup bulunmuyor. Önce hedef grupta /setgroup kullanın."
    await target(
        text,
        reply_markup=_group_keyboard(
            groups,
            page=page,
            page_count=page_count,
        ),
    )


def _winner_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    str(value),
                    callback_data=f"rw:w:{value}",
                )
                for value in (1, 2, 3)
            ],
            [
                InlineKeyboardButton("5", callback_data="rw:w:5"),
                InlineKeyboardButton("10", callback_data="rw:w:10"),
                InlineKeyboardButton(
                    "Özel sayı",
                    callback_data="rw:w:c",
                ),
            ],
            [InlineKeyboardButton("❌ İptal", callback_data="rw:x")],
        ]
    )


def _reserve_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    str(value),
                    callback_data=f"rw:r:{value}",
                )
                for value in (0, 1, 2)
            ],
            [
                InlineKeyboardButton("3", callback_data="rw:r:3"),
                InlineKeyboardButton("5", callback_data="rw:r:5"),
            ],
            [InlineKeyboardButton("❌ İptal", callback_data="rw:x")],
        ]
    )


def _member_type_keyboard(state: dict[str, Any]) -> InlineKeyboardMarkup:
    """Süreli/süresiz seçimlerini checkbox görünümüyle üretir."""
    timed = bool(state.get("include_timed", True))
    unlimited = bool(state.get("include_unlimited", True))
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{'☑' if timed else '☐'} Süreli üyeler",
                    callback_data="rw:t:t",
                )
            ],
            [
                InlineKeyboardButton(
                    f"{'☑' if unlimited else '☐'} Süresiz üyeler",
                    callback_data="rw:t:u",
                )
            ],
            [
                InlineKeyboardButton(
                    "☑ Aktif üyeler (zorunlu)",
                    callback_data="rw:t:a",
                )
            ],
            [InlineKeyboardButton("Devam ➡️", callback_data="rw:t:n")],
            [InlineKeyboardButton("❌ İptal", callback_data="rw:x")],
        ]
    )


def _date_filter_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Süresi dolmamış aktif üyeler",
                    callback_data="rw:f:valid",
                )
            ],
            [
                InlineKeyboardButton(
                    "Bugün gruba katılanlar",
                    callback_data="rw:f:today",
                )
            ],
            [
                InlineKeyboardButton(
                    "Son 30 günde katılanlar",
                    callback_data="rw:f:last30",
                )
            ],
            [
                InlineKeyboardButton(
                    "Belirli tarihten önce katılanlar",
                    callback_data="rw:f:before",
                )
            ],
            [InlineKeyboardButton("❌ İptal", callback_data="rw:x")],
        ]
    )


def _previous_winner_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Evet", callback_data="rw:p:1"),
                InlineKeyboardButton("Hayır", callback_data="rw:p:0"),
            ],
            [InlineKeyboardButton("❌ İptal", callback_data="rw:x")],
        ]
    )


def _confirmation_keyboard(raffle_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🎉 Çekilişi Başlat",
                    callback_data=f"rr:{raffle_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "❌ İptal",
                    callback_data=f"rc:{raffle_id}",
                )
            ],
        ]
    )


def _share_keyboard(raffle_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "📢 Grupta Paylaş",
                    callback_data=f"rs:{raffle_id}",
                )
            ]
        ]
    )


def _participant_type_text(raffle: dict[str, Any]) -> str:
    types: list[str] = []
    if bool(raffle["include_timed"]):
        types.append("Süreli")
    if bool(raffle["include_unlimited"]):
        types.append("Süresiz")
    return " + ".join(types)


def _filter_text(filter_code: str) -> str:
    return {
        "valid": "Süresi dolmamış aktif üyeler",
        "today": "Bugün katılanlar",
        "last30": "Son 30 günde katılanlar",
        "before": "Belirli tarihten önce katılanlar",
    }.get(filter_code, filter_code)


def _member_display(member: dict[str, Any]) -> str:
    username = member.get("telegram_username")
    if username:
        return f"@{username}"
    return f"{member['full_name']} (ID: {member['user_id']})"


def _rank_prefix(rank: int, *, reserve: bool) -> str:
    if reserve:
        return {
            1: "1️⃣",
            2: "2️⃣",
            3: "3️⃣",
            4: "4️⃣",
            5: "5️⃣",
        }.get(rank, f"{rank}.")
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, f"{rank}.")


def _result_text(
    raffle: dict[str, Any],
    winners: list[dict[str, Any]],
    reserves: list[dict[str, Any]],
    *,
    for_group: bool,
) -> str:
    """Çekiliş sonucunu admin veya grup paylaşımı için biçimlendirir."""
    if for_group:
        lines = [
            "🎉 ÇEKİLİŞ SONUCU",
            "",
            str(raffle["title"]).upper(),
            "",
            f"Katılımcı: {raffle['participant_count']}",
            "",
            "Kazananlarımız",
            "",
        ]
    else:
        lines = [
            "🎉 Çekiliş Tamamlandı",
            "",
            f"Çekiliş: {raffle['title']}",
            f"Çekiliş ID: {raffle['id']}",
            f"Grup: {raffle['group_name']}",
            f"Katılımcı: {raffle['participant_count']}",
            "",
            "Kazananlar",
            "",
        ]
    for rank, member in enumerate(winners, start=1):
        lines.append(f"{_rank_prefix(rank, reserve=False)} {_member_display(member)}")
    if reserves:
        lines.extend(["", "Yedekler", ""])
        for rank, member in enumerate(reserves, start=1):
            lines.append(
                f"{_rank_prefix(rank, reserve=True)} {_member_display(member)}"
            )
    if for_group:
        lines.extend(["", "Tebrik ederiz 🎊"])
    return "\n".join(lines)


async def raffle_start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """`/cekilis` sihirbazını başlatır veya ID verilirse detayı gösterir."""
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    if update.message is None:
        return ConversationHandler.END
    if context.args:
        if len(context.args) != 1:
            await update.message.reply_text(
                "Kullanım: /cekilis veya /cekilis ÇEKİLİŞ_ID"
            )
            return ConversationHandler.END
        try:
            raffle_id = int(context.args[0])
        except ValueError:
            await update.message.reply_text("Çekiliş ID tam sayı olmalıdır.")
            return ConversationHandler.END
        await _send_raffle_detail(
            update.message.reply_text,
            database,
            settings,
            raffle_id,
        )
        return ConversationHandler.END
    chat = update.effective_chat
    if chat is None:
        return ConversationHandler.END
    if chat.type in GROUP_CHAT_TYPES:
        group = await database.get_telegram_group_by_chat_id(chat.id)
        if group is None:
            await update.message.reply_text(
                "❌ Bu grup sistemde kayıtlı değil.\nÖnce /setgroup kullanın."
            )
            return ConversationHandler.END
        can_send, error_message = await _bot_can_send_group_messages(
            context,
            chat.id,
        )
        if not can_send:
            await update.message.reply_text(
                error_message
                or "❌ Botun bu gruba mesaj ve inline buton gönderme yetkisi yok."
            )
            return ConversationHandler.END

        _clear_wizard(context, update)
        state = _wizard(context, update)
        state.update(
            {
                "group_id": int(group["id"]),
                "group_chat_id": int(group["chat_id"]),
                "group_name": str(group["title"]),
                "started_in_group": True,
            }
        )
        logger.info(
            "Grup içinden çekiliş başlatıldı | group_db_id=%s "
            "group_chat_id=%s admin_id=%s",
            group["id"],
            group["chat_id"],
            settings.admin_id,
        )
        await update.message.reply_text(
            f"Hedef grup: {group['title']}\n\nKaç kazanan?",
            reply_markup=_winner_keyboard(),
        )
        return RAFFLE_WINNER_COUNT
    if chat.type != "private":
        await update.message.reply_text(
            "Bu komutu özel sohbet veya kayıtlı bir Telegram grubu içinde "
            "kullanmalısınız."
        )
        return ConversationHandler.END

    _clear_wizard(context, update)
    _wizard(context, update)
    await _show_raffle_groups(
        update.message.reply_text,
        database,
        requested_page=0,
    )
    return RAFFLE_GROUP


async def raffle_group_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Hedef grup seçimini veya grup sayfalamasını işler."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    await query.answer()
    if query.data == "rw:x":
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    parts = query.data.split(":")
    if len(parts) != 3 or parts[0] != "rw":
        await query.edit_message_text("Geçersiz çekiliş callback verisi.")
        return ConversationHandler.END
    if parts[1] == "gp":
        try:
            page = int(parts[2])
        except ValueError:
            await query.edit_message_text("Geçersiz grup sayfası.")
            return ConversationHandler.END
        await _show_raffle_groups(
            query.edit_message_text,
            database,
            requested_page=page,
        )
        return RAFFLE_GROUP
    if parts[1] != "g":
        await query.edit_message_text("Geçersiz grup seçimi.")
        return ConversationHandler.END
    try:
        group_id = int(parts[2])
    except ValueError:
        await query.edit_message_text("Geçersiz grup kimliği.")
        return ConversationHandler.END
    group = await database.get_telegram_group_by_id(group_id)
    if group is None:
        await query.edit_message_text(
            "Seçilen grup artık kayıtlı değil. /cekilis ile yeniden başlayın."
        )
        return ConversationHandler.END
    state = _wizard(context, update)
    state.update(
        {
            "group_id": group_id,
            "group_chat_id": int(group["chat_id"]),
            "group_name": str(group["title"]),
        }
    )
    await query.edit_message_text(
        f"Hedef grup: {group['title']}\n\nKaç kazanan?",
        reply_markup=_winner_keyboard(),
    )
    return RAFFLE_WINNER_COUNT


async def raffle_winner_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Hazır veya özel kazanan sayısı seçimini işler."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    await query.answer()
    if query.data == "rw:x":
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    match = re.fullmatch(r"rw:w:(1|2|3|5|10|c)", query.data)
    if match is None:
        await query.edit_message_text("Geçersiz kazanan sayısı.")
        return ConversationHandler.END
    value = match.group(1)
    if value == "c":
        await query.edit_message_text(
            f"Kazanan sayısını 1-{MAX_RAFFLE_WINNERS} arasında gönderin.\n\n"
            "İptal etmek için /iptal yazın."
        )
        return RAFFLE_CUSTOM_WINNER_COUNT
    _wizard(context, update)["winner_count"] = int(value)
    await query.edit_message_text(
        "Kaç yedek kazanan?",
        reply_markup=_reserve_keyboard(),
    )
    return RAFFLE_RESERVE_COUNT


async def raffle_custom_winner_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Yöneticinin yazdığı özel kazanan sayısını doğrular."""
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    if update.message is None or update.message.text is None:
        return RAFFLE_CUSTOM_WINNER_COUNT
    try:
        winner_count = int(update.message.text.strip())
    except ValueError:
        winner_count = 0
    if not 1 <= winner_count <= MAX_RAFFLE_WINNERS:
        await update.message.reply_text(
            f"Kazanan sayısı 1-{MAX_RAFFLE_WINNERS} arasında olmalıdır."
        )
        return RAFFLE_CUSTOM_WINNER_COUNT
    _wizard(context, update)["winner_count"] = winner_count
    await update.message.reply_text(
        "Kaç yedek kazanan?",
        reply_markup=_reserve_keyboard(),
    )
    return RAFFLE_RESERVE_COUNT


async def raffle_reserve_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Yedek kazanan sayısını kaydedip üye türü ekranını açar."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    await query.answer()
    if query.data == "rw:x":
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    match = re.fullmatch(r"rw:r:(0|1|2|3|5)", query.data)
    if match is None:
        await query.edit_message_text("Geçersiz yedek sayısı.")
        return ConversationHandler.END
    state = _wizard(context, update)
    state["reserve_count"] = int(match.group(1))
    state["include_timed"] = True
    state["include_unlimited"] = True
    await query.edit_message_text(
        "Kimler katılsın?\n\n"
        "Bot yalnızca seçilen gruptaki kendi aktif üyelik kayıtlarını kullanır.",
        reply_markup=_member_type_keyboard(state),
    )
    return RAFFLE_MEMBER_TYPES


async def raffle_member_type_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Süreli ve süresiz üye checkbox seçimlerini yönetir."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    if query.data == "rw:x":
        await query.answer()
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    state = _wizard(context, update)
    if query.data == "rw:t:a":
        await query.answer(
            "Çekilişler yalnızca aktif üyelik kayıtlarıyla çalışır.",
            show_alert=True,
        )
        return RAFFLE_MEMBER_TYPES
    if query.data == "rw:t:t":
        state["include_timed"] = not bool(state.get("include_timed", True))
    elif query.data == "rw:t:u":
        state["include_unlimited"] = not bool(state.get("include_unlimited", True))
    elif query.data == "rw:t:n":
        if not state.get("include_timed") and not state.get("include_unlimited"):
            await query.answer(
                "En az bir üyelik türü seçmelisiniz.",
                show_alert=True,
            )
            return RAFFLE_MEMBER_TYPES
        await query.answer()
        await query.edit_message_text(
            "Üyelik/tarih filtresini seçin:",
            reply_markup=_date_filter_keyboard(),
        )
        return RAFFLE_DATE_FILTER
    else:
        await query.answer("Geçersiz üye türü seçimi.", show_alert=True)
        return RAFFLE_MEMBER_TYPES
    await query.answer()
    await query.edit_message_reply_markup(reply_markup=_member_type_keyboard(state))
    return RAFFLE_MEMBER_TYPES


def _set_relative_filter(
    state: dict[str, Any],
    filter_code: str,
    settings: Settings,
    now: datetime,
) -> None:
    """Bugün/son 30 gün filtrelerini sabit UTC sınırlarına dönüştürür."""
    state["eligibility_filter"] = filter_code
    state["joined_after"] = None
    state["joined_before"] = None
    if filter_code == "today":
        local_now = now.astimezone(settings.timezone)
        local_start = datetime.combine(
            local_now.date(),
            time.min,
            tzinfo=settings.timezone,
        )
        state["joined_after"] = local_start.astimezone(timezone.utc).isoformat()
        state["joined_before"] = (
            (local_start + timedelta(days=1)).astimezone(timezone.utc).isoformat()
        )
    elif filter_code == "last30":
        state["joined_after"] = (now - timedelta(days=30)).isoformat()


async def _show_previous_winner_question(target: Any) -> None:
    await target(
        "Daha önce kazananlar tekrar katılabilsin mi?",
        reply_markup=_previous_winner_keyboard(),
    )


async def raffle_date_filter_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Aktif üyeler için isteğe bağlı katılım tarihi filtresini seçer."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    await query.answer()
    if query.data == "rw:x":
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    match = re.fullmatch(
        r"rw:f:(valid|today|last30|before)",
        query.data,
    )
    if match is None:
        await query.edit_message_text("Geçersiz tarih filtresi.")
        return ConversationHandler.END
    filter_code = match.group(1)
    state = _wizard(context, update)
    if filter_code == "before":
        state["eligibility_filter"] = "before"
        await query.edit_message_text(
            "Üyelerin hangi tarihten önce katılmış olması gerektiğini "
            "GG.AA.YYYY biçiminde gönderin.\n"
            "Örnek: 01.07.2026\n\n"
            "İptal etmek için /iptal yazın."
        )
        return RAFFLE_BEFORE_DATE
    _set_relative_filter(state, filter_code, settings, utc_now())
    await _show_previous_winner_question(query.edit_message_text)
    return RAFFLE_PREVIOUS_WINNERS


async def raffle_before_date_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Belirli tarihten önce katılanlar filtresinin tarihini doğrular."""
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    if update.message is None or update.message.text is None:
        return RAFFLE_BEFORE_DATE
    cleaned = update.message.text.strip()
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", cleaned) is None:
        await update.message.reply_text(
            "Tarih biçimi geçersiz. GG.AA.YYYY biçimini kullanın."
        )
        return RAFFLE_BEFORE_DATE
    try:
        day, month, year = (int(part) for part in cleaned.split("."))
        parsed = date(year, month, day)
    except ValueError:
        await update.message.reply_text("Geçersiz bir tarih girdiniz.")
        return RAFFLE_BEFORE_DATE
    local_boundary = datetime.combine(
        parsed,
        time.min,
        tzinfo=settings.timezone,
    )
    state = _wizard(context, update)
    state["eligibility_filter"] = "before"
    state["joined_after"] = None
    state["joined_before"] = local_boundary.astimezone(timezone.utc).isoformat()
    await _show_previous_winner_question(update.message.reply_text)
    return RAFFLE_PREVIOUS_WINNERS


async def raffle_previous_winner_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Önceki gerçek kazananların aday havuzuna alınıp alınmayacağını kaydeder."""
    query = update.callback_query
    if query is None or query.data is None:
        return ConversationHandler.END
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    await query.answer()
    if query.data == "rw:x":
        _clear_wizard(context, update)
        await query.edit_message_text("Çekiliş oluşturma işlemi iptal edildi.")
        return ConversationHandler.END
    match = re.fullmatch(r"rw:p:(0|1)", query.data)
    if match is None:
        await query.edit_message_text("Geçersiz önceki kazanan seçimi.")
        return ConversationHandler.END
    _wizard(context, update)["allow_previous_winners"] = bool(int(match.group(1)))
    await query.edit_message_text(
        "Çekiliş adını gönderin.\n\n"
        "Örnek: Temmuz Kitap Çekilişi\n\n"
        "İptal etmek için /iptal yazın."
    )
    return RAFFLE_TITLE


async def raffle_title_input(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Sihirbaz ayarlarını kalıcı draft çekilişe dönüştürür."""
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    if (
        update.message is None
        or update.message.text is None
        or update.effective_user is None
    ):
        return RAFFLE_TITLE
    title = " ".join(update.message.text.split())
    if not 3 <= len(title) <= 100:
        await update.message.reply_text(
            "Çekiliş adı 3–100 karakter arasında olmalıdır."
        )
        return RAFFLE_TITLE
    state = _wizard(context, update)
    required = {
        "group_id",
        "group_chat_id",
        "group_name",
        "winner_count",
        "reserve_count",
        "include_timed",
        "include_unlimited",
        "eligibility_filter",
        "allow_previous_winners",
    }
    if not required.issubset(state):
        _clear_wizard(context, update)
        await update.message.reply_text(
            "Çekiliş sihirbazı state'i eksik. /cekilis ile yeniden başlayın."
        )
        return ConversationHandler.END
    group = await database.get_telegram_group_by_id(int(state["group_id"]))
    if group is None or int(group["chat_id"]) != int(state["group_chat_id"]):
        _clear_wizard(context, update)
        await update.message.reply_text(
            "Seçilen grup artık kayıtlı değil. /cekilis ile yeniden başlayın."
        )
        return ConversationHandler.END
    now = utc_now()
    raffle = await database.create_raffle(
        title=title,
        group_chat_id=int(state["group_chat_id"]),
        group_name=str(group["title"]),
        winner_count=int(state["winner_count"]),
        reserve_count=int(state["reserve_count"]),
        allow_previous_winners=bool(state["allow_previous_winners"]),
        include_timed=bool(state["include_timed"]),
        include_unlimited=bool(state["include_unlimited"]),
        eligibility_filter=str(state["eligibility_filter"]),
        joined_after=(
            datetime.fromisoformat(str(state["joined_after"]))
            if state.get("joined_after")
            else None
        ),
        joined_before=(
            datetime.fromisoformat(str(state["joined_before"]))
            if state.get("joined_before")
            else None
        ),
        created_by=update.effective_user.id,
        created_at=now,
    )
    participant_count = await database.count_raffle_candidates(
        int(raffle["id"]),
        now,
    )
    logger.info(
        "Çekiliş taslağı oluşturuldu | raffle_id=%s group_chat_id=%s "
        "created_by=%s participant_count=%s",
        raffle["id"],
        raffle["group_chat_id"],
        update.effective_user.id,
        participant_count or 0,
    )
    started_in_group = bool(state.get("started_in_group"))
    _clear_wizard(context, update)
    await update.message.reply_text(
        f"{'🎉 Çekiliş Hazır' if started_in_group else '🎉 Çekiliş Onayı'}\n\n"
        f"Çekiliş ID: {raffle['id']}\n"
        f"Çekiliş: {raffle['title']}\n"
        f"Grup: {raffle['group_name']}\n"
        f"{'Katılımcı' if started_in_group else 'Katılımcı sayısı'}: "
        f"{participant_count or 0}\n"
        f"Kazanan: {raffle['winner_count']}\n"
        f"Yedek: {raffle['reserve_count']}\n"
        f"Üye türü: {_participant_type_text(raffle)}\n"
        f"Filtre: {_filter_text(str(raffle['eligibility_filter']))}\n"
        "Önceki kazananlar: "
        f"{'Katılabilir' if raffle['allow_previous_winners'] else 'Hariç'}",
        reply_markup=_confirmation_keyboard(int(raffle["id"])),
    )
    return ConversationHandler.END


async def raffle_cancel(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> int:
    """Açık sihirbazı kalıcı çekiliş oluşturmadan kapatır."""
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return ConversationHandler.END
    _clear_wizard(context, update)
    if update.message is not None:
        await update.message.reply_text("Çekiliş oluşturma işlemi iptal edildi.")
    return ConversationHandler.END


async def raffle_action_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Draft çalıştırma, iptal ve grup paylaşımı callbacklerini işler."""
    query = update.callback_query
    if query is None or query.data is None:
        return
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings):
        return
    match = re.fullmatch(r"(rr|rc|rs):(\d+)", query.data)
    if match is None:
        await query.answer("Geçersiz çekiliş callback verisi.", show_alert=True)
        return
    action, raw_raffle_id = match.groups()
    raffle_id = int(raw_raffle_id)
    callback_chat = getattr(update, "effective_chat", None)
    callback_from_group = (
        callback_chat is not None
        and getattr(callback_chat, "type", None) in GROUP_CHAT_TYPES
    )
    callback_raffle: dict[str, Any] | None = None
    if callback_from_group:
        callback_raffle = await database.get_raffle(raffle_id)
        if callback_raffle is None:
            await query.answer("Çekiliş bulunamadı.", show_alert=True)
            return
        if int(callback_raffle["group_chat_id"]) != int(callback_chat.id):
            logger.warning(
                "Çekiliş callback'i yanlış gruptan reddedildi | "
                "raffle_id=%s expected_chat_id=%s callback_chat_id=%s",
                raffle_id,
                callback_raffle["group_chat_id"],
                callback_chat.id,
            )
            await query.answer(
                "Bu çekiliş başka bir gruba ait.",
                show_alert=True,
            )
            return
        if action == "rr":
            registered_group = await database.get_telegram_group_by_chat_id(
                int(callback_chat.id)
            )
            if registered_group is None:
                await query.answer(
                    "Bu grup artık sistemde kayıtlı değil.",
                    show_alert=True,
                )
                return
            can_send, error_message = await _bot_can_send_group_messages(
                context,
                int(callback_chat.id),
            )
            if not can_send:
                await query.answer(
                    error_message or "Bot bu gruba mesaj ve inline buton gönderemiyor.",
                    show_alert=True,
                )
                return
    if action == "rs":
        raffle = callback_raffle or await database.get_raffle(raffle_id)
        if raffle is None or raffle["status"] != "finished":
            await query.answer(
                "Paylaşılabilir tamamlanmış çekiliş bulunamadı.",
                show_alert=True,
            )
            return
        rows = await database.get_raffle_winners(raffle_id)
        winners = [row for row in rows if not bool(row["is_reserve"])]
        reserves = [row for row in rows if bool(row["is_reserve"])]
        try:
            group_result = _result_text(
                raffle,
                winners,
                reserves,
                for_group=True,
            )
            for chunk in split_message(group_result):
                await context.bot.send_message(
                    chat_id=int(raffle["group_chat_id"]),
                    text=chunk,
                )
        except TelegramError as exc:
            logger.exception(
                "Çekiliş sonucu grupta paylaşılamadı | raffle_id=%s chat_id=%s",
                raffle_id,
                raffle["group_chat_id"],
            )
            await query.answer(
                f"Sonuç gruba gönderilemedi: {exc}",
                show_alert=True,
            )
            return
        logger.info(
            "Çekiliş sonucu grupta paylaşıldı | raffle_id=%s group_chat_id=%s",
            raffle_id,
            raffle["group_chat_id"],
        )
        await query.answer("Sonuç grupta paylaşıldı.", show_alert=True)
        return

    await query.answer()
    if action == "rc":
        cancelled = await database.cancel_raffle(raffle_id)
        if cancelled:
            await query.edit_message_text(
                f"Çekiliş #{raffle_id} iptal edildi; geçmiş kaydı korundu."
            )
        else:
            await query.edit_message_text(
                "Çekiliş iptal edilemedi; daha önce çalıştırılmış olabilir."
            )
        return

    result = await database.execute_raffle(
        raffle_id,
        finished_at=utc_now(),
    )
    status = result["status"]
    if status == "not_found":
        await query.edit_message_text("Çekiliş bulunamadı.")
        return
    if status == "not_runnable":
        await query.edit_message_text(
            "Bu çekiliş daha önce çalıştırılmış veya iptal edilmiş."
        )
        return
    if status == "no_participants":
        await query.edit_message_text(
            "⚠️ Uygun katılımcı bulunamadı.\n\n"
            "Çekiliş güvenli biçimde iptal edildi ve tekrar çalıştırılamaz. "
            "Aynı ayarlarla yeni taslak için /yenidencekilis kullanabilirsiniz."
        )
        return
    raffle = result["raffle"]
    logger.info(
        "Çekiliş tamamlandı | raffle_id=%s group_chat_id=%s "
        "participant_count=%s winner_count=%s reserve_count=%s group_origin=%s",
        raffle_id,
        raffle["group_chat_id"],
        result["participant_count"],
        len(result["winners"]),
        len(result["reserves"]),
        callback_from_group,
    )
    if callback_from_group:
        group_result = _result_text(
            raffle,
            result["winners"],
            result["reserves"],
            for_group=True,
        )
        admin_result = _result_text(
            raffle,
            result["winners"],
            result["reserves"],
            for_group=False,
        )
        group_delivered = True
        admin_delivered = True
        try:
            for chunk in split_message(group_result):
                await context.bot.send_message(
                    chat_id=int(raffle["group_chat_id"]),
                    text=chunk,
                )
        except TelegramError:
            group_delivered = False
            logger.exception(
                "Grup içi çekiliş sonucu hedef gruba gönderilemedi | "
                "raffle_id=%s group_chat_id=%s",
                raffle_id,
                raffle["group_chat_id"],
            )
        try:
            for chunk in split_message(admin_result):
                await context.bot.send_message(
                    chat_id=settings.admin_id,
                    text=chunk,
                )
        except TelegramError:
            admin_delivered = False
            logger.exception(
                "Grup içi çekiliş sonucu admin özel sohbetine gönderilemedi | "
                "raffle_id=%s admin_id=%s",
                raffle_id,
                settings.admin_id,
            )
        delivery_lines = [f"✅ Çekiliş #{raffle_id} tamamlandı."]
        if group_delivered:
            delivery_lines.append("Sonuçlar bu grupta yayımlandı.")
        else:
            delivery_lines.append(
                "⚠️ Sonuç kaydedildi ancak gruba yeni mesaj olarak gönderilemedi."
            )
        if admin_delivered:
            delivery_lines.append("Yönetici özel sohbetine de gönderildi.")
        else:
            delivery_lines.append(
                "⚠️ Yönetici özel sohbetine teslim edilemedi; veritabanı kaydı korundu."
            )
        await query.edit_message_text("\n".join(delivery_lines))
        return
    await query.edit_message_text(
        _result_text(
            raffle,
            result["winners"],
            result["reserves"],
            for_group=False,
        ),
        reply_markup=_share_keyboard(raffle_id),
    )


async def invalid_raffle_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Manipüle edilmiş veya eski sihirbaz callbacklerini güvenle reddeder."""
    query = update.callback_query
    if query is None:
        return
    settings, _ = _dependencies(context)
    if not await _require_admin(update, settings):
        return
    await query.answer(
        "Bu çekiliş butonu geçersiz veya artık kullanılamıyor.",
        show_alert=True,
    )


async def _send_raffle_detail(
    sender: Any,
    database: Database,
    settings: Settings,
    raffle_id: int,
) -> None:
    """Tek çekilişin ayar ve sonuç detayını gönderir."""
    raffle = await database.get_raffle(raffle_id)
    if raffle is None:
        await sender("Çekiliş bulunamadı.")
        return
    rows = await database.get_raffle_winners(raffle_id)
    winners = [row for row in rows if not bool(row["is_reserve"])]
    reserves = [row for row in rows if bool(row["is_reserve"])]
    if raffle["status"] in {"finished", "deleted"} and winners:
        text = _result_text(
            raffle,
            winners,
            reserves,
            for_group=False,
        )
        if raffle["status"] == "deleted":
            text = f"🗑 Silinmiş kayıt\n\n{text}"
        markup = _share_keyboard(raffle_id) if raffle["status"] == "finished" else None
        await sender(text, reply_markup=markup)
        return
    created = format_datetime(str(raffle["created_at"]), settings.timezone)
    text = (
        f"🎟 Çekiliş #{raffle['id']}\n\n"
        f"Ad: {raffle['title']}\n"
        f"Grup: {raffle['group_name']} ({raffle['group_chat_id']})\n"
        f"Durum: {raffle['status']}\n"
        f"Kazanan/Yedek: {raffle['winner_count']}/{raffle['reserve_count']}\n"
        f"Katılımcı: {raffle['participant_count']}\n"
        f"Üye türü: {_participant_type_text(raffle)}\n"
        f"Filtre: {_filter_text(str(raffle['eligibility_filter']))}\n"
        f"Oluşturma: {created}"
    )
    markup = _confirmation_keyboard(raffle_id) if raffle["status"] == "draft" else None
    await sender(text, reply_markup=markup)


async def raffles_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """`/cekilisler` ile en yeni çekiliş geçmişini listeler."""
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings) or update.message is None:
        return
    raffles = await database.list_raffles()
    if not raffles:
        await update.message.reply_text("Henüz çekiliş kaydı bulunmuyor.")
        return
    status_text = {
        "draft": "Taslak",
        "running": "Çalışıyor",
        "finished": "Tamamlandı",
        "cancelled": "İptal",
        "deleted": "Silindi",
    }
    blocks = ["🎟 Çekiliş Geçmişi"]
    for raffle in raffles:
        blocks.append(
            f"#{raffle['id']} — {raffle['title']}\n"
            f"Grup: {raffle['group_name']}\n"
            f"Durum: {status_text.get(raffle['status'], raffle['status'])}\n"
            f"Katılımcı: {raffle['participant_count']}\n"
            f"Kazanan/Yedek: "
            f"{raffle['winner_count']}/{raffle['reserve_count']}"
        )
    for chunk in split_message("\n\n".join(blocks)):
        await update.message.reply_text(chunk)


async def delete_raffle_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """`/cekilissil ID` ile çekilişi geçmişi koruyarak soft-delete eder."""
    settings, database = _dependencies(context)
    if not await _require_admin(update, settings) or update.message is None:
        return
    if len(context.args) != 1:
        await update.message.reply_text("Kullanım: /cekilissil ÇEKİLİŞ_ID")
        return
    try:
        raffle_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Çekiliş ID tam sayı olmalıdır.")
        return
    deleted = await database.soft_delete_raffle(raffle_id)
    if deleted:
        await update.message.reply_text(
            f"Çekiliş #{raffle_id} silindi olarak işaretlendi; kazanan geçmişi korundu."
        )
    else:
        await update.message.reply_text(
            "Çekiliş bulunamadı, zaten silinmiş veya şu anda çalışıyor."
        )


async def rerun_raffle_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """`/yenidencekilis ID` ile aynı ayarlardan yeni draft oluşturur."""
    settings, database = _dependencies(context)
    if (
        not await _require_admin(update, settings)
        or update.message is None
        or update.effective_user is None
    ):
        return
    if len(context.args) != 1:
        await update.message.reply_text("Kullanım: /yenidencekilis ÇEKİLİŞ_ID")
        return
    try:
        source_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("Çekiliş ID tam sayı olmalıdır.")
        return
    raffle = await database.clone_raffle(
        source_id,
        created_by=update.effective_user.id,
        created_at=utc_now(),
    )
    if raffle is None:
        await update.message.reply_text(
            "Kaynak çekiliş veya kayıtlı hedef grup bulunamadı."
        )
        return
    logger.info(
        "Çekiliş yeniden oluşturuldu | source_raffle_id=%s raffle_id=%s "
        "group_chat_id=%s created_by=%s",
        source_id,
        raffle["id"],
        raffle["group_chat_id"],
        update.effective_user.id,
    )
    participant_count = await database.count_raffle_candidates(
        int(raffle["id"]),
        utc_now(),
    )
    await update.message.reply_text(
        "🔁 Aynı ayarlarla yeni çekiliş oluşturuldu.\n\n"
        f"Yeni çekiliş ID: {raffle['id']}\n"
        f"Kaynak çekiliş ID: {source_id}\n"
        f"Çekiliş: {raffle['title']}\n"
        f"Grup: {raffle['group_name']}\n"
        f"Güncel katılımcı: {participant_count or 0}\n"
        f"Kazanan/Yedek: "
        f"{raffle['winner_count']}/{raffle['reserve_count']}",
        reply_markup=_confirmation_keyboard(int(raffle["id"])),
    )
