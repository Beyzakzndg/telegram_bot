"""İki aşamalı yönetici onayı ve grup bazlı davet akışı testleri."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from telegram.error import BadRequest, Forbidden
from telegram.ext import ConversationHandler

from admin import (
    CUSTOM_DURATION_INPUT,
    GROUPS_PER_PAGE,
    _approve_application,
    _parse_custom_duration_message,
    application_action,
    application_review_keyboard,
    application_review_text,
    cancel_custom_duration_input,
    list_members,
    receive_custom_duration_input,
    start_custom_duration_input,
)
from config import Settings
from database import Database
from group_management import GroupAccess
from utils import utc_now

ADMIN_ID = 101
USER_ID = 123456789
FIRST_CHAT_ID = -1001000000001
SECOND_CHAT_ID = -1001000000002
OLD_INVITE_LINK = "https://t.me/+old-invite-link"


class ApprovalFlowTests(unittest.IsolatedAsyncioTestCase):
    """Grup seçimi, callback güvenliği ve davet teslimini doğrular."""

    async def asyncSetUp(self) -> None:
        """Gerçek SQLite ile iki grup ve bekleyen başvuru oluşturur."""
        self._temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(database_path)
        await self.database.initialize()
        self.settings = Settings(
            bot_token="123:test",
            admin_id=ADMIN_ID,
            target_group_id=None,
            membership_days=30,
            test_minutes=0,
            database_path=database_path,
            log_path=Path(self._temporary_directory.name) / "bot.log",
            healthcheck_path=Path(self._temporary_directory.name) / "health.json",
            timezone=ZoneInfo("Europe/Istanbul"),
            expiration_check_seconds=20,
            healthcheck_interval_seconds=30,
        )
        now = utc_now()
        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            "test_user",
            now,
        )
        self.first_group = await self._add_group(
            FIRST_CHAT_ID,
            "Birinci Grup",
        )
        self.second_group = await self._add_group(
            SECOND_CHAT_ID,
            "İkinci Grup",
        )
        self.created_invites: list[dict[str, object]] = []
        self.invite_sequence = 0

        async def create_invite(**kwargs: object) -> SimpleNamespace:
            self.created_invites.append(kwargs)
            self.invite_sequence += 1
            expire_timestamp = int(kwargs["expire_date"])
            chat_id = int(kwargs["chat_id"])
            return SimpleNamespace(
                invite_link=(
                    f"https://t.me/+invite-{abs(chat_id)}-{self.invite_sequence}"
                ),
                expire_date=datetime.fromtimestamp(
                    expire_timestamp,
                    timezone.utc,
                ),
                is_revoked=False,
                creates_join_request=False,
                member_limit=None,
            )

        async def get_chat(chat_id: int) -> SimpleNamespace:
            return SimpleNamespace(
                id=chat_id,
                type="supergroup",
                title=("Birinci Grup" if chat_id == FIRST_CHAT_ID else "İkinci Grup"),
            )

        self.bot = SimpleNamespace(
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(status="left"),
            ),
            unban_chat_member=AsyncMock(),
            create_chat_invite_link=AsyncMock(side_effect=create_invite),
            get_chat=AsyncMock(side_effect=get_chat),
            send_message=AsyncMock(),
            revoke_chat_invite_link=AsyncMock(),
        )
        self.context = SimpleNamespace(
            bot=self.bot,
            user_data={},
            application=SimpleNamespace(
                bot_data={
                    "settings": self.settings,
                    "database": self.database,
                }
            ),
        )
        self.application = await self.database.get_application(USER_ID)

    async def asyncTearDown(self) -> None:
        """Geçici veritabanını temizler."""
        self._temporary_directory.cleanup()

    async def _add_group(self, chat_id: int, title: str) -> dict[str, object]:
        return await self.database.upsert_telegram_group(
            chat_id=chat_id,
            title=title,
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=utc_now(),
        )

    async def _set_policy(
        self,
        group: dict[str, object],
        mode: str,
        days: int | None,
    ) -> dict[str, object]:
        updated = await self.database.set_telegram_group_duration(
            chat_id=int(group["chat_id"]),
            membership_mode=mode,
            default_membership_days=days,
            changed_at=utc_now(),
        )
        self.assertIsNotNone(updated)
        return updated

    @staticmethod
    def _ready_access(title: str = "Seçilen Grup") -> GroupAccess:
        return GroupAccess(
            accessible=True,
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            title=title,
            chat_type="supergroup",
        )

    @staticmethod
    def _query(data: str, *, user_id: int = ADMIN_ID) -> SimpleNamespace:
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=user_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )

    async def _run_callback(
        self,
        data: str,
        *,
        query_user_id: int = ADMIN_ID,
        access: GroupAccess | None = None,
    ) -> SimpleNamespace:
        query = self._query(data, user_id=query_user_id)
        update = SimpleNamespace(callback_query=query)
        with patch(
            "admin.inspect_bot_group",
            new=AsyncMock(return_value=access or self._ready_access()),
        ):
            await application_action(update, self.context)
        return query

    async def _approve(
        self,
        group: dict[str, object],
        *,
        access: GroupAccess | None = None,
        query: SimpleNamespace | None = None,
    ) -> SimpleNamespace:
        selected_query = query or self._query(f"ag:{USER_ID}:{group['id']}")
        selected_access = access or self._ready_access(str(group["title"]))
        with patch(
            "admin.inspect_bot_group",
            new=AsyncMock(return_value=selected_access),
        ):
            await _approve_application(
                query=selected_query,
                context=self.context,
                settings=self.settings,
                database=self.database,
                application=self.application,
                selected_group_id=int(group["id"]),
            )
        return selected_query

    async def test_approve_button_opens_group_selection_without_approval(self) -> None:
        """İlk Onayla tıklaması yalnızca grup seçme ekranını açar."""
        query = await self._run_callback(f"ap:{USER_ID}")

        text = query.edit_message_text.await_args.args[0]
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertIn("Hedef grubu seçin", text)
        self.assertEqual(len(markup.inline_keyboard), 3)
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )
        self.bot.create_chat_invite_link.assert_not_awaited()

    async def test_initial_review_message_and_callbacks_are_stable(self) -> None:
        """İlk yönetici mesajı istenen alanları ve kısa Onay/Ret verisini taşır."""
        text = application_review_text(self.application)
        markup = application_review_keyboard(USER_ID)

        self.assertEqual(
            text,
            "Yeni Başvuru\n\n"
            "Ad Soyad: Test Kullanıcı\n"
            f"Telegram ID: {USER_ID}\n"
            "Kullanıcı adı: @test_user",
        )
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            f"ap:{USER_ID}",
        )
        self.assertEqual(
            markup.inline_keyboard[0][1].callback_data,
            f"rj:{USER_ID}",
        )

    async def test_first_and_second_group_can_each_be_selected(self) -> None:
        """Aynı akış seçilen birinci veya ikinci gruba göre link üretir."""
        for group, expected_chat_id in (
            (self.first_group, FIRST_CHAT_ID),
            (self.second_group, SECOND_CHAT_ID),
        ):
            with self.subTest(chat_id=expected_chat_id):
                await self.database.save_application(
                    USER_ID,
                    "Test Kullanıcı",
                    "test_user",
                    utc_now(),
                )
                self.application = await self.database.get_application(USER_ID)
                query = await self._approve(group)
                self.assertEqual(
                    self.created_invites[-1]["chat_id"],
                    expected_chat_id,
                )
                membership = await self.database.get_membership(
                    USER_ID,
                    expected_chat_id,
                )
                self.assertEqual(
                    membership["invite_chat_id"],
                    expected_chat_id,
                )
                sent_text = self.bot.send_message.await_args.kwargs["text"]
                self.assertIn(
                    f"invite-{abs(expected_chat_id)}",
                    sent_text,
                )
                admin_text = query.edit_message_text.await_args.args[0]
                self.assertIn(str(expected_chat_id), admin_text)
                self.assertIn(str(group["title"]), admin_text)

    async def test_group_order_change_does_not_change_old_selection_callback(
        self,
    ) -> None:
        """Callback DB kimliği sıra değişse de aynı hedef grubu gösterir."""
        selected_group_id = int(self.second_group["id"])
        await self.database.remove_telegram_group(FIRST_CHAT_ID, utc_now())
        await self._add_group(-1001000000099, "Sonradan Eklenen Grup")

        duration_query = await self._run_callback(f"ag:{USER_ID}:{selected_group_id}")
        self.assertIn(
            "Üyelik süresini seçin",
            duration_query.edit_message_text.await_args.args[0],
        )
        await self._run_callback(f"du:{USER_ID}:{selected_group_id}:def")

        self.assertEqual(self.created_invites[-1]["chat_id"], SECOND_CHAT_ID)

    async def test_group_selection_opens_duration_screen_without_approval(
        self,
    ) -> None:
        """Grup seçimi başvuruyu sonuçlandırmadan süre ekranını açar."""
        query = await self._run_callback(f"ag:{USER_ID}:{self.first_group['id']}")

        self.assertIn(
            "Üyelik süresini seçin",
            query.edit_message_text.await_args.args[0],
        )
        callbacks = [
            button.callback_data
            for row in query.edit_message_text.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            for button in row
        ]
        self.assertIn(
            f"du:{USER_ID}:{self.first_group['id']}:def",
            callbacks,
        )
        for code in (
            "1",
            "7",
            "15",
            "30",
            "90",
            "180",
            "365",
            "inf",
            "custom",
            "days",
        ):
            self.assertIn(
                f"du:{USER_ID}:{self.first_group['id']}:{code}",
                callbacks,
            )
        self.assertTrue(
            all(len(callback.encode("utf-8")) <= 64 for callback in callbacks)
        )
        self.bot.create_chat_invite_link.assert_not_awaited()
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )

    async def test_fixed_group_defaults_are_saved_for_30_and_90_days(self) -> None:
        """Sabit grup varsayılanları üyeliğe göreli gün olarak kaydedilir."""
        for days in (30, 90):
            with self.subTest(days=days):
                await self._set_policy(self.first_group, "fixed", days)
                await self.database.save_application(
                    USER_ID,
                    "Test Kullanıcı",
                    "test_user",
                    utc_now(),
                )
                await self._run_callback(f"du:{USER_ID}:{self.first_group['id']}:def")
                membership = await self.database.get_membership(
                    USER_ID,
                    FIRST_CHAT_ID,
                )
                self.assertEqual(membership["duration_days"], days)
                self.assertIsNotNone(membership["end_date"])

    async def test_admin_select_requires_and_accepts_explicit_durations(
        self,
    ) -> None:
        """Yönetici seçimli grupta 7/365 gün seçilmeden link üretilmez."""
        await self._set_policy(self.first_group, "admin_select", None)
        await self._run_callback(f"ag:{USER_ID}:{self.first_group['id']}")
        self.bot.create_chat_invite_link.assert_not_awaited()

        for days in (7, 365):
            with self.subTest(days=days):
                await self.database.save_application(
                    USER_ID,
                    "Test Kullanıcı",
                    "test_user",
                    utc_now(),
                )
                await self._run_callback(
                    f"du:{USER_ID}:{self.first_group['id']}:{days}"
                )
                membership = await self.database.get_membership(
                    USER_ID,
                    FIRST_CHAT_ID,
                )
                self.assertEqual(membership["duration_days"], days)

    async def test_unlimited_group_and_admin_choice_store_null_end(self) -> None:
        """Süresiz grup ve yönetici süresiz seçimi NULL bitiş kaydeder."""
        await self._set_policy(self.first_group, "unlimited", None)
        query = await self._run_callback(f"du:{USER_ID}:{self.first_group['id']}:inf")
        membership = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        self.assertIsNone(membership["end_date"])
        self.assertIsNone(membership["duration_days"])
        self.assertIn(
            "Üyelik süresi: Süresiz", query.edit_message_text.await_args.args[0]
        )

        await self._set_policy(self.second_group, "admin_select", None)
        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            "test_user",
            utc_now(),
        )
        await self._run_callback(f"du:{USER_ID}:{self.second_group['id']}:inf")
        second = await self.database.get_membership(USER_ID, SECOND_CHAT_ID)
        self.assertIsNone(second["end_date"])
        self.assertIsNone(second["duration_days"])

    def test_custom_duration_validation(self) -> None:
        """Özel tarih ve gün girdileri sınırlarıyla doğrulanır."""
        now = datetime(2026, 7, 29, 12, 0, tzinfo=timezone.utc)
        custom = _parse_custom_duration_message(
            "31.12.2026",
            kind="custom",
            settings=self.settings,
            now=now,
        )
        self.assertEqual(
            custom.absolute_end,
            datetime(2026, 12, 31, 20, 59, 59, tzinfo=timezone.utc),
        )
        for value, expected in (
            ("28.07.2026", "Geçmiş"),
            ("2026-12-31", "biçimi"),
            ("31.02.2027", "Geçersiz"),
        ):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, expected),
            ):
                _parse_custom_duration_message(
                    value,
                    kind="custom",
                    settings=self.settings,
                    now=now,
                )
        for value in ("0", "-1", str(3651)):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(ValueError, "1-3650"),
            ):
                _parse_custom_duration_message(
                    value,
                    kind="days",
                    settings=self.settings,
                    now=now,
                )

    async def test_custom_date_conversation_and_cancel_are_safe(self) -> None:
        """Özel tarih state'i onayı tamamlar; /iptal başvuruyu bekletir."""
        query = self._query(f"du:{USER_ID}:{self.first_group['id']}:custom")
        state = await start_custom_duration_input(
            SimpleNamespace(callback_query=query),
            self.context,
        )
        self.assertEqual(state, CUSTOM_DURATION_INPUT)
        self.assertIn("GG.AA.YYYY", query.edit_message_text.await_args.args[0])

        message = SimpleNamespace(text="31.12.2035", reply_text=AsyncMock())
        update = SimpleNamespace(
            message=message,
            effective_user=SimpleNamespace(id=ADMIN_ID),
        )
        with patch(
            "admin.inspect_bot_group",
            new=AsyncMock(return_value=self._ready_access()),
        ):
            result = await receive_custom_duration_input(update, self.context)
        self.assertEqual(result, ConversationHandler.END)
        membership = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        self.assertEqual(
            membership["end_date"],
            datetime(2035, 12, 31, 20, 59, 59, tzinfo=timezone.utc).isoformat(),
        )

        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            "test_user",
            utc_now(),
        )
        query = self._query(f"du:{USER_ID}:{self.first_group['id']}:days")
        await start_custom_duration_input(
            SimpleNamespace(callback_query=query),
            self.context,
        )
        days_message = SimpleNamespace(text="45", reply_text=AsyncMock())
        with patch(
            "admin.inspect_bot_group",
            new=AsyncMock(return_value=self._ready_access()),
        ):
            result = await receive_custom_duration_input(
                SimpleNamespace(
                    message=days_message,
                    effective_user=SimpleNamespace(id=ADMIN_ID),
                ),
                self.context,
            )
        self.assertEqual(result, ConversationHandler.END)
        membership = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        self.assertEqual(membership["duration_days"], 45)

        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            "test_user",
            utc_now(),
        )
        query = self._query(f"du:{USER_ID}:{self.first_group['id']}:days")
        await start_custom_duration_input(
            SimpleNamespace(callback_query=query),
            self.context,
        )
        cancel_message = SimpleNamespace(reply_text=AsyncMock())
        result = await cancel_custom_duration_input(
            SimpleNamespace(message=cancel_message),
            self.context,
        )
        self.assertEqual(result, ConversationHandler.END)
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )
        self.assertEqual(self.context.user_data, {})

    async def test_missing_custom_state_after_restart_is_safe(self) -> None:
        """Bellek state'i yoksa eski yönetici mesajı onay başlatamaz."""
        message = SimpleNamespace(text="31.12.2035", reply_text=AsyncMock())
        result = await receive_custom_duration_input(
            SimpleNamespace(
                message=message,
                effective_user=SimpleNamespace(id=ADMIN_ID),
            ),
            self.context,
        )
        self.assertEqual(result, ConversationHandler.END)
        self.assertIn(
            "Bekleyen özel süre işlemi bulunamadı",
            message.reply_text.await_args.args[0],
        )
        self.bot.create_chat_invite_link.assert_not_awaited()

    async def test_member_list_shows_timed_and_unlimited_group_details(
        self,
    ) -> None:
        """Liste çıktısı grup adı, başlangıç ve süresiz/süreli bitişi ayırır."""
        now = utc_now()
        for chat_id, end_date, duration_days in (
            (FIRST_CHAT_ID, None, None),
            (SECOND_CHAT_ID, now + timedelta(days=30), 30),
        ):
            await self.database.create_pending_membership(
                user_id=USER_ID,
                full_name="Liste Üyesi",
                username="liste",
                approved_at=now,
                provisional_end=end_date,
                duration_days=duration_days,
                invite_link=f"https://t.me/+{abs(chat_id)}",
                invite_chat_id=chat_id,
                invite_expires_at=now + timedelta(hours=24),
            )
            await self.database.activate_membership(
                USER_ID,
                chat_id,
                now,
                end_date,
            )
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=ADMIN_ID),
            message=message,
        )

        await list_members(update, self.context)

        text = "\n".join(call.args[0] for call in message.reply_text.await_args_list)
        self.assertIn("Grup: Birinci Grup", text)
        self.assertIn("Grup: İkinci Grup", text)
        self.assertIn("Başlangıç:", text)
        self.assertIn("Bitiş: Süresiz", text)
        self.assertIn("Kalan:", text)

    async def test_member_of_first_group_can_be_approved_for_second(self) -> None:
        """Birinci gruptaki aktif üyelik ikinci grup onayını engellemez veya ezmez."""
        now = utc_now()
        await self.database.create_pending_membership(
            user_id=USER_ID,
            full_name="Test Kullanıcı",
            username="test_user",
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+first",
            invite_chat_id=FIRST_CHAT_ID,
            invite_expires_at=now + timedelta(hours=24),
        )
        await self.database.activate_membership(
            USER_ID,
            FIRST_CHAT_ID,
            now,
            now + timedelta(days=30),
        )

        await self._approve(self.second_group)

        first = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        second = await self.database.get_membership(USER_ID, SECOND_CHAT_ID)
        self.assertEqual(first["status"], "active")
        self.assertEqual(second["status"], "pending_join")

    async def test_selected_group_existing_member_receives_no_link(self) -> None:
        """Kullanıcı yalnızca seçilen grupta üyeyse onay durdurulur."""
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")

        query = await self._approve(self.second_group)

        self.bot.create_chat_invite_link.assert_not_awaited()
        self.assertIn(
            "zaten hedef grubun üyesi",
            query.edit_message_text.await_args.args[0],
        )
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )

    async def test_banned_user_is_unbanned_only_in_selected_group(self) -> None:
        """Ban kaldırma çağrısı seçilen chat ID dışına çıkmaz."""
        self.bot.get_chat_member.return_value = SimpleNamespace(status="kicked")

        await self._approve(self.second_group)

        self.bot.unban_chat_member.assert_awaited_once_with(
            chat_id=SECOND_CHAT_ID,
            user_id=USER_ID,
            only_if_banned=True,
        )

    async def test_old_link_is_revoked_only_for_same_user_and_group(self) -> None:
        """Seçilen gruptaki eski link iptal edilir, diğer grubunki korunur."""
        now = utc_now()
        for chat_id, link in (
            (FIRST_CHAT_ID, "https://t.me/+first-old"),
            (SECOND_CHAT_ID, OLD_INVITE_LINK),
        ):
            await self.database.create_pending_membership(
                user_id=USER_ID,
                full_name="Test Kullanıcı",
                username=None,
                approved_at=now,
                provisional_end=now + timedelta(days=30),
                invite_link=link,
                invite_chat_id=chat_id,
                invite_expires_at=now + timedelta(hours=1),
            )

        await self._approve(self.second_group)

        self.bot.revoke_chat_invite_link.assert_any_await(
            chat_id=SECOND_CHAT_ID,
            invite_link=OLD_INVITE_LINK,
        )
        revoked_chat_ids = {
            call.kwargs["chat_id"]
            for call in self.bot.revoke_chat_invite_link.await_args_list
        }
        self.assertNotIn(FIRST_CHAT_ID, revoked_chat_ids)
        first = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        self.assertEqual(first["invite_link"], "https://t.me/+first-old")

    async def test_deleted_or_unusable_group_is_rejected(self) -> None:
        """Silinmiş, erişilemeyen veya davet izni olmayan grup seçilemez."""
        removed = await self.database.remove_telegram_group(
            SECOND_CHAT_ID,
            utc_now(),
        )
        self.assertIsNotNone(removed)
        query = await self._approve(self.second_group)
        self.assertIn("artık kayıtlı değil", query.edit_message_text.await_args.args[0])
        self.bot.create_chat_invite_link.assert_not_awaited()

        for access, expected in (
            (
                GroupAccess(False, False, False, False),
                "erişemiyor",
            ),
            (
                GroupAccess(True, True, False, True),
                "davet bağlantısı oluşturma yetkisi eksik",
            ),
        ):
            with self.subTest(expected=expected):
                await self.database.save_application(
                    USER_ID,
                    "Test Kullanıcı",
                    None,
                    utc_now(),
                )
                self.application = await self.database.get_application(USER_ID)
                query = await self._approve(self.first_group, access=access)
                self.assertIn(expected, query.edit_message_text.await_args.args[0])
                self.bot.create_chat_invite_link.assert_not_awaited()

    async def test_unauthorized_callback_is_rejected(self) -> None:
        """Callback'te ADMIN_ID yeniden doğrulanır."""
        query = await self._run_callback(
            f"ag:{USER_ID}:{self.first_group['id']}",
            query_user_id=999,
        )

        query.answer.assert_awaited_once_with(
            "Bu işlem için yetkin yok.",
            show_alert=True,
        )
        self.bot.create_chat_invite_link.assert_not_awaited()

    async def test_same_callback_twice_and_concurrent_approval_create_one_link(
        self,
    ) -> None:
        """Tekrarlanan veya eşzamanlı seçim yalnızca bir kez claim edilir."""
        data = f"du:{USER_ID}:{self.first_group['id']}:def"
        await self._run_callback(data)
        await self._run_callback(data)
        self.assertEqual(self.bot.create_chat_invite_link.await_count, 1)

        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            None,
            utc_now(),
        )
        self.application = await self.database.get_application(USER_ID)
        self.bot.create_chat_invite_link.reset_mock()
        self.created_invites.clear()
        with patch(
            "admin.inspect_bot_group",
            new=AsyncMock(return_value=self._ready_access()),
        ):
            await asyncio.gather(
                self._approve_without_patch(self._query(data), self.first_group),
                self._approve_without_patch(self._query(data), self.first_group),
            )
        self.assertEqual(self.bot.create_chat_invite_link.await_count, 1)
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "approved",
        )

    async def _approve_without_patch(
        self,
        query: SimpleNamespace,
        group: dict[str, object],
    ) -> None:
        await _approve_application(
            query=query,
            context=self.context,
            settings=self.settings,
            database=self.database,
            application=self.application,
            selected_group_id=int(group["id"]),
        )

    async def test_pagination_back_cancel_and_callback_size(self) -> None:
        """Altışarlı sayfalama ile Geri/İptal durumu korur ve callback kısa kalır."""
        for number in range(3, GROUPS_PER_PAGE + 3):
            await self._add_group(
                -1001000000000 - number,
                f"Çok Uzun Grup Adı {number} " + ("X" * 80),
            )

        first_page = await self._run_callback(f"ap:{USER_ID}")
        first_markup = first_page.edit_message_text.await_args.kwargs["reply_markup"]
        group_buttons = first_markup.inline_keyboard[:GROUPS_PER_PAGE]
        self.assertEqual(len(group_buttons), GROUPS_PER_PAGE)
        callbacks = [
            button.callback_data
            for row in first_markup.inline_keyboard
            for button in row
            if button.callback_data
        ]
        self.assertTrue(all(len(value.encode("utf-8")) <= 64 for value in callbacks))
        self.assertTrue(all("Çok Uzun" not in value for value in callbacks))
        self.assertTrue(any(value.startswith("pg:") for value in callbacks))

        second_page = await self._run_callback(f"pg:{USER_ID}:1")
        second_markup = second_page.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertTrue(
            any(
                button.callback_data == f"pg:{USER_ID}:0"
                for row in second_markup.inline_keyboard
                for button in row
            )
        )

        back = await self._run_callback(f"bk:{USER_ID}")
        self.assertIn("Yeni Başvuru", back.edit_message_text.await_args.args[0])
        back_markup = back.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            back_markup.inline_keyboard[0][0].callback_data,
            f"ap:{USER_ID}",
        )

        cancel = await self._run_callback(f"cx:{USER_ID}")
        self.assertIn(
            "beklemede bırakıldı", cancel.edit_message_text.await_args.args[0]
        )
        self.assertIsNone(cancel.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )

    async def test_delivery_failure_rolls_back_but_admin_ui_failure_does_not(
        self,
    ) -> None:
        """Teslim hatası linki iptal eder; teslim sonrası UI hatası linki korur."""
        self.bot.send_message.side_effect = Forbidden("user blocked bot")
        query = await self._approve(self.first_group)
        self.assertIn("beklemede bırakıldı", query.edit_message_text.await_args.args[0])
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )
        membership = await self.database.get_membership(USER_ID, FIRST_CHAT_ID)
        self.assertEqual(membership["status"], "delivery_failed")
        self.bot.revoke_chat_invite_link.assert_awaited()

        await self.database.save_application(
            USER_ID,
            "Test Kullanıcı",
            None,
            utc_now(),
        )
        self.application = await self.database.get_application(USER_ID)
        self.bot.send_message.side_effect = None
        self.bot.revoke_chat_invite_link.reset_mock()
        failing_query = self._query(f"ag:{USER_ID}:{self.first_group['id']}")
        failing_query.edit_message_text.side_effect = BadRequest(
            "Message is not modified"
        )
        await self._approve(self.first_group, query=failing_query)
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "approved",
        )
        # Eski delivery_failed linki iptal edilir; teslim edilmiş yeni link
        # yönetici arayüz hatası nedeniyle ayrıca iptal edilmez.
        self.assertEqual(self.bot.revoke_chat_invite_link.await_count, 1)

    async def test_database_failure_revokes_new_link_and_keeps_pending(self) -> None:
        """Üyelik kaydı yazılamazsa yalnızca yeni link geri alınır."""
        with patch.object(
            self.database,
            "create_pending_membership",
            new=AsyncMock(side_effect=RuntimeError("database write failed")),
        ):
            await self._approve(self.first_group)

        self.bot.send_message.assert_not_awaited()
        self.bot.revoke_chat_invite_link.assert_awaited_once()
        self.assertEqual(
            (await self.database.get_application(USER_ID))["status"],
            "pending",
        )


if __name__ == "__main__":
    unittest.main()
