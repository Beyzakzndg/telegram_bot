"""Profesyonel çekiliş veri ve yönetici akışı testleri."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from telegram.ext import ConversationHandler

from config import Settings
from database import Database
from raffle import (
    RAFFLE_DATE_FILTER,
    RAFFLE_GROUP,
    RAFFLE_MEMBER_TYPES,
    RAFFLE_PREVIOUS_WINNERS,
    RAFFLE_RESERVE_COUNT,
    RAFFLE_TITLE,
    RAFFLE_WINNER_COUNT,
    delete_raffle_command,
    invalid_raffle_callback,
    raffle_action_callback,
    raffle_date_filter_callback,
    raffle_group_callback,
    raffle_member_type_callback,
    raffle_previous_winner_callback,
    raffle_reserve_callback,
    raffle_start,
    raffle_title_input,
    raffle_winner_callback,
    raffles_command,
    rerun_raffle_command,
)
from utils import utc_now

ADMIN_ID = 101
GROUP_A = -1001000000001
GROUP_B = -1001000000002
GROUP_C = -1001000000003


class FirstItemsRandom:
    """Testlerde aday sırasının ilk elemanlarını seçer."""

    @staticmethod
    def sample(
        population: list[dict[str, object]], count: int
    ) -> list[dict[str, object]]:
        return list(population[:count])


class RaffleTests(unittest.IsolatedAsyncioTestCase):
    """Çekiliş transaction, filtre ve Telegram arayüzünü doğrular."""

    async def asyncSetUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(self.database_path)
        await self.database.initialize()
        self.settings = Settings(
            bot_token="123:test",
            admin_id=ADMIN_ID,
            target_group_id=None,
            membership_days=30,
            test_minutes=0,
            database_path=self.database_path,
            log_path=Path(self._temporary_directory.name) / "bot.log",
            healthcheck_path=Path(self._temporary_directory.name) / "health.json",
            timezone=ZoneInfo("Europe/Istanbul"),
            expiration_check_seconds=20,
            healthcheck_interval_seconds=30,
        )
        now = utc_now()
        self.group_a = await self.database.upsert_telegram_group(
            chat_id=GROUP_A,
            title="Python",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=now,
        )
        self.group_b = await self.database.upsert_telegram_group(
            chat_id=GROUP_B,
            title="Robotik",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=now,
        )

        async def get_chat(chat_id: int) -> SimpleNamespace:
            return SimpleNamespace(
                id=chat_id,
                title=("Python" if chat_id == GROUP_A else "Robotik"),
                type="supergroup",
                permissions=SimpleNamespace(can_send_messages=True),
            )

        self.bot = SimpleNamespace(
            send_message=AsyncMock(),
            get_me=AsyncMock(return_value=SimpleNamespace(id=9999)),
            get_chat=AsyncMock(side_effect=get_chat),
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(
                    status="administrator",
                    can_send_messages=True,
                )
            ),
        )
        self.context = SimpleNamespace(
            bot=self.bot,
            args=[],
            user_data={},
            application=SimpleNamespace(
                bot_data={
                    "settings": self.settings,
                    "database": self.database,
                }
            ),
        )

    async def asyncTearDown(self) -> None:
        self._temporary_directory.cleanup()

    def _insert_members(
        self,
        count: int,
        *,
        group_chat_id: int = GROUP_A,
        first_user_id: int = 1,
        unlimited: bool = False,
        joined_at: datetime | None = None,
    ) -> None:
        now = joined_at or utc_now()
        end_date = None if unlimited else (now + timedelta(days=30)).isoformat()
        rows = [
            (
                first_user_id + index,
                f"Üye {first_user_id + index}",
                f"user{first_user_id + index}",
                now.isoformat(),
                end_date,
                "active",
                now.isoformat(),
                now.isoformat(),
                group_chat_id,
                now.isoformat(),
            )
            for index in range(count)
        ]
        connection = sqlite3.connect(self.database_path)
        connection.executemany(
            """
            INSERT INTO memberships (
                user_id, full_name, username, start_date, end_date,
                status, approved_at, joined_at, invite_chat_id, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        connection.commit()
        connection.close()

    async def _create_raffle(
        self,
        *,
        group_chat_id: int = GROUP_A,
        group_name: str = "Python",
        winner_count: int = 1,
        reserve_count: int = 0,
        allow_previous_winners: bool = True,
        include_timed: bool = True,
        include_unlimited: bool = True,
        joined_after: datetime | None = None,
        joined_before: datetime | None = None,
    ) -> dict[str, object]:
        return await self.database.create_raffle(
            title="Test Çekilişi",
            group_chat_id=group_chat_id,
            group_name=group_name,
            winner_count=winner_count,
            reserve_count=reserve_count,
            allow_previous_winners=allow_previous_winners,
            include_timed=include_timed,
            include_unlimited=include_unlimited,
            eligibility_filter="valid",
            joined_after=joined_after,
            joined_before=joined_before,
            created_by=ADMIN_ID,
            created_at=utc_now(),
        )

    @staticmethod
    def _query(data: str, *, user_id: int = ADMIN_ID) -> SimpleNamespace:
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=user_id),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            edit_message_reply_markup=AsyncMock(),
        )

    @staticmethod
    def _message_update(
        *,
        text: str = "",
        user_id: int = ADMIN_ID,
        chat_type: str = "private",
        chat_id: int | None = None,
    ) -> SimpleNamespace:
        resolved_chat_id = user_id if chat_id is None else chat_id
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(id=resolved_chat_id, type=chat_type),
            message=SimpleNamespace(text=text, reply_text=AsyncMock()),
        )

    @staticmethod
    def _callback_update(
        query: SimpleNamespace,
        *,
        chat_id: int,
        chat_type: str = "supergroup",
    ) -> SimpleNamespace:
        return SimpleNamespace(
            callback_query=query,
            effective_user=query.from_user,
            effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        )

    async def test_zero_participants_cancels_raffle_once(self) -> None:
        raffle = await self._create_raffle()

        result = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        self.assertEqual(result["status"], "no_participants")
        stored = await self.database.get_raffle(int(raffle["id"]))
        self.assertEqual(stored["status"], "cancelled")
        self.assertEqual(await self.database.get_raffle_winners(int(raffle["id"])), [])
        second = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )
        self.assertEqual(second["status"], "not_runnable")

    async def test_one_participant_is_selected_once(self) -> None:
        self._insert_members(1)
        raffle = await self._create_raffle(winner_count=3, reserve_count=2)

        result = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        self.assertEqual(result["status"], "finished")
        self.assertEqual(len(result["winners"]), 1)
        self.assertEqual(len(result["reserves"]), 0)
        self.assertEqual(result["participant_count"], 1)

    async def test_hundred_participants_have_unique_winners_and_reserves(self) -> None:
        self._insert_members(100)
        raffle = await self._create_raffle(winner_count=10, reserve_count=5)

        result = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        selected_ids = {
            int(member["user_id"]) for member in result["winners"] + result["reserves"]
        }
        self.assertEqual(result["participant_count"], 100)
        self.assertEqual(len(result["winners"]), 10)
        self.assertEqual(len(result["reserves"]), 5)
        self.assertEqual(len(selected_ids), 15)

    async def test_timed_and_unlimited_filters(self) -> None:
        self._insert_members(1, first_user_id=1, unlimited=False)
        self._insert_members(1, first_user_id=2, unlimited=True)
        timed = await self._create_raffle(
            include_timed=True,
            include_unlimited=False,
        )
        unlimited = await self._create_raffle(
            include_timed=False,
            include_unlimited=True,
        )

        timed_result = await self.database.execute_raffle(
            int(timed["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )
        unlimited_result = await self.database.execute_raffle(
            int(unlimited["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        self.assertEqual(timed_result["winners"][0]["user_id"], 1)
        self.assertEqual(unlimited_result["winners"][0]["user_id"], 2)

    async def test_previous_winner_can_be_excluded(self) -> None:
        self._insert_members(2)
        first = await self._create_raffle()
        first_result = await self.database.execute_raffle(
            int(first["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )
        previous_user_id = int(first_result["winners"][0]["user_id"])
        second = await self._create_raffle(allow_previous_winners=False)

        second_result = await self.database.execute_raffle(
            int(second["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        self.assertNotEqual(
            second_result["winners"][0]["user_id"],
            previous_user_id,
        )

    async def test_candidates_are_limited_to_selected_group(self) -> None:
        self._insert_members(2, group_chat_id=GROUP_A, first_user_id=1)
        self._insert_members(3, group_chat_id=GROUP_B, first_user_id=20)
        raffle = await self._create_raffle(
            group_chat_id=GROUP_B,
            group_name="Robotik",
            winner_count=3,
        )

        result = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        self.assertEqual(result["participant_count"], 3)
        self.assertEqual(
            {member["user_id"] for member in result["winners"]},
            {20, 21, 22},
        )

    async def test_joined_date_boundaries_filter_candidates(self) -> None:
        now = utc_now()
        self._insert_members(
            1,
            first_user_id=1,
            joined_at=now - timedelta(days=40),
        )
        self._insert_members(
            1,
            first_user_id=2,
            joined_at=now - timedelta(days=2),
        )
        raffle = await self._create_raffle(
            joined_after=now - timedelta(days=30),
        )

        result = await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=now,
            random_source=FirstItemsRandom(),
        )

        self.assertEqual(result["participant_count"], 1)
        self.assertEqual(result["winners"][0]["user_id"], 2)

    async def test_concurrent_execution_finishes_only_once(self) -> None:
        self._insert_members(10)
        raffle = await self._create_raffle(winner_count=3, reserve_count=2)

        results = await asyncio.gather(
            self.database.execute_raffle(
                int(raffle["id"]),
                finished_at=utc_now(),
                random_source=FirstItemsRandom(),
            ),
            self.database.execute_raffle(
                int(raffle["id"]),
                finished_at=utc_now(),
                random_source=FirstItemsRandom(),
            ),
        )

        self.assertEqual(
            {result["status"] for result in results},
            {"finished", "not_runnable"},
        )
        rows = await self.database.get_raffle_winners(int(raffle["id"]))
        self.assertEqual(len(rows), 5)
        self.assertEqual(len({row["user_id"] for row in rows}), 5)

    async def test_clone_creates_independent_draft_with_same_settings(self) -> None:
        raffle = await self._create_raffle(
            winner_count=3,
            reserve_count=2,
            allow_previous_winners=False,
        )

        clone = await self.database.clone_raffle(
            int(raffle["id"]),
            created_by=ADMIN_ID,
            created_at=utc_now(),
        )

        self.assertIsNotNone(clone)
        self.assertNotEqual(clone["id"], raffle["id"])
        self.assertEqual(clone["winner_count"], 3)
        self.assertEqual(clone["reserve_count"], 2)
        self.assertEqual(clone["allow_previous_winners"], 0)
        self.assertEqual(clone["status"], "draft")

    async def test_soft_delete_preserves_winner_history(self) -> None:
        self._insert_members(1)
        raffle = await self._create_raffle()
        await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )

        deleted = await self.database.soft_delete_raffle(int(raffle["id"]))

        self.assertTrue(deleted)
        self.assertEqual(
            (await self.database.get_raffle(int(raffle["id"])))["status"],
            "deleted",
        )
        self.assertEqual(
            len(await self.database.get_raffle_winners(int(raffle["id"]))),
            1,
        )

    async def test_full_wizard_creates_draft_confirmation(self) -> None:
        self._insert_members(1)
        update = self._message_update()
        state = await raffle_start(update, self.context)
        self.assertEqual(state, RAFFLE_GROUP)

        query = self._query(f"rw:g:{self.group_a['id']}")
        state = await raffle_group_callback(
            SimpleNamespace(
                callback_query=query,
                effective_user=query.from_user,
            ),
            self.context,
        )
        self.assertEqual(state, RAFFLE_WINNER_COUNT)

        query = self._query("rw:w:1")
        state = await raffle_winner_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user),
            self.context,
        )
        self.assertEqual(state, RAFFLE_RESERVE_COUNT)

        query = self._query("rw:r:1")
        state = await raffle_reserve_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user),
            self.context,
        )
        self.assertEqual(state, RAFFLE_MEMBER_TYPES)

        query = self._query("rw:t:n")
        state = await raffle_member_type_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user),
            self.context,
        )
        self.assertEqual(state, RAFFLE_DATE_FILTER)

        query = self._query("rw:f:valid")
        state = await raffle_date_filter_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user),
            self.context,
        )
        self.assertEqual(state, RAFFLE_PREVIOUS_WINNERS)

        query = self._query("rw:p:1")
        state = await raffle_previous_winner_callback(
            SimpleNamespace(callback_query=query, effective_user=query.from_user),
            self.context,
        )
        self.assertEqual(state, RAFFLE_TITLE)

        title_update = self._message_update(text="Temmuz Kitap Çekilişi")
        state = await raffle_title_input(title_update, self.context)

        self.assertEqual(state, ConversationHandler.END)
        raffle = (await self.database.list_raffles())[0]
        self.assertEqual(raffle["title"], "Temmuz Kitap Çekilişi")
        self.assertEqual(raffle["group_chat_id"], GROUP_A)
        confirmation = title_update.message.reply_text.await_args.args[0]
        self.assertIn("Katılımcı sayısı: 1", confirmation)
        markup = title_update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            f"rr:{raffle['id']}",
        )

    async def test_invalid_callback_and_unauthorized_admin_are_rejected(self) -> None:
        unauthorized = self._message_update(user_id=999)
        result = await raffle_start(unauthorized, self.context)
        self.assertEqual(result, ConversationHandler.END)
        unauthorized.message.reply_text.assert_awaited_once_with(
            "Bu komutu yalnızca yönetici kullanabilir."
        )

        query = self._query("rw:tampered")
        await invalid_raffle_callback(
            SimpleNamespace(
                callback_query=query,
                effective_user=query.from_user,
            ),
            self.context,
        )
        query.answer.assert_awaited_once_with(
            "Bu çekiliş butonu geçersiz veya artık kullanılamıyor.",
            show_alert=True,
        )

    async def test_group_share_uses_selected_group_and_saved_result(self) -> None:
        self._insert_members(3, group_chat_id=GROUP_B, first_user_id=20)
        raffle = await self._create_raffle(
            group_chat_id=GROUP_B,
            group_name="Robotik",
            winner_count=3,
        )
        await self.database.execute_raffle(
            int(raffle["id"]),
            finished_at=utc_now(),
            random_source=FirstItemsRandom(),
        )
        query = self._query(f"rs:{raffle['id']}")

        await raffle_action_callback(
            SimpleNamespace(
                callback_query=query,
                effective_user=query.from_user,
            ),
            self.context,
        )

        self.bot.send_message.assert_awaited_once()
        sent = self.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], GROUP_B)
        self.assertIn("ÇEKİLİŞ SONUCU", sent["text"])
        self.assertIn("@user20", sent["text"])

    async def test_start_callback_formats_result_and_cannot_run_twice(self) -> None:
        """Başlat callback'i admin sonucunu üretir ve ikinci çalıştırmayı reddeder."""
        self._insert_members(4)
        raffle = await self._create_raffle(winner_count=3, reserve_count=1)
        query = self._query(f"rr:{raffle['id']}")

        await raffle_action_callback(
            SimpleNamespace(
                callback_query=query,
                effective_user=query.from_user,
            ),
            self.context,
        )

        text = query.edit_message_text.await_args.args[0]
        self.assertIn("🎉 Çekiliş Tamamlandı", text)
        self.assertIn("Kazananlar", text)
        self.assertIn("Yedekler", text)
        markup = query.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            f"rs:{raffle['id']}",
        )

        second_query = self._query(f"rr:{raffle['id']}")
        await raffle_action_callback(
            SimpleNamespace(
                callback_query=second_query,
                effective_user=second_query.from_user,
            ),
            self.context,
        )
        self.assertIn(
            "daha önce çalıştırılmış",
            second_query.edit_message_text.await_args.args[0],
        )

    async def test_rerun_command_creates_new_confirmation(self) -> None:
        raffle = await self._create_raffle(winner_count=2, reserve_count=1)
        update = self._message_update()
        self.context.args = [str(raffle["id"])]

        await rerun_raffle_command(update, self.context)

        raffles = await self.database.list_raffles()
        self.assertEqual(len(raffles), 2)
        self.assertIn(
            "Aynı ayarlarla yeni çekiliş oluşturuldu",
            update.message.reply_text.await_args.args[0],
        )

    async def test_history_detail_and_delete_commands(self) -> None:
        """Geçmiş, ID detayı ve soft-delete komutları birlikte çalışır."""
        raffle = await self._create_raffle()
        history_update = self._message_update()
        self.context.args = []
        await raffles_command(history_update, self.context)
        self.assertIn(
            f"#{raffle['id']}",
            history_update.message.reply_text.await_args.args[0],
        )

        detail_update = self._message_update()
        self.context.args = [str(raffle["id"])]
        result = await raffle_start(detail_update, self.context)
        self.assertEqual(result, ConversationHandler.END)
        self.assertIn(
            f"Çekiliş #{raffle['id']}",
            detail_update.message.reply_text.await_args.args[0],
        )

        delete_update = self._message_update()
        await delete_raffle_command(delete_update, self.context)
        self.assertEqual(
            (await self.database.get_raffle(int(raffle["id"])))["status"],
            "deleted",
        )
        self.assertIn(
            "kazanan geçmişi korundu",
            delete_update.message.reply_text.await_args.args[0],
        )

    async def test_group_command_auto_selects_registered_group(self) -> None:
        """Grup içindeki komut kayıtlı grubu seçip kazanan adımını açar."""
        update = self._message_update(
            chat_type="supergroup",
            chat_id=GROUP_B,
        )

        state = await raffle_start(update, self.context)

        self.assertEqual(state, RAFFLE_WINNER_COUNT)
        text = update.message.reply_text.await_args.args[0]
        self.assertIn("Hedef grup: Robotik", text)
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertTrue(
            all(
                not button.callback_data.startswith("rw:g:")
                for row in markup.inline_keyboard
                for button in row
            )
        )
        self.bot.get_chat_member.assert_awaited_once()

    async def test_private_command_still_opens_group_selection(self) -> None:
        """Özel sohbet kullanımında mevcut grup seçme adımı korunur."""
        update = self._message_update()

        state = await raffle_start(update, self.context)

        self.assertEqual(state, RAFFLE_GROUP)
        markup = update.message.reply_text.await_args.kwargs["reply_markup"]
        callbacks = [
            button.callback_data for row in markup.inline_keyboard for button in row
        ]
        self.assertTrue(any(value.startswith("rw:g:") for value in callbacks))
        self.bot.get_chat_member.assert_not_awaited()

    async def test_unauthorized_user_cannot_start_group_raffle(self) -> None:
        """Normal kullanıcı grup içinde çekiliş sihirbazını başlatamaz."""
        update = self._message_update(
            user_id=999,
            chat_type="supergroup",
            chat_id=GROUP_A,
        )

        state = await raffle_start(update, self.context)

        self.assertEqual(state, ConversationHandler.END)
        update.message.reply_text.assert_awaited_once_with(
            "❌ Bu komutu kullanma yetkiniz yok."
        )
        self.bot.get_chat.assert_not_awaited()

    async def test_unregistered_group_is_rejected_without_fallback(self) -> None:
        """Başka kayıtlı gruplar olsa da komutun sohbeti kayıtlı değilse reddedilir."""
        update = self._message_update(
            chat_type="supergroup",
            chat_id=GROUP_C,
        )

        state = await raffle_start(update, self.context)

        self.assertEqual(state, ConversationHandler.END)
        update.message.reply_text.assert_awaited_once_with(
            "❌ Bu grup sistemde kayıtlı değil.\nÖnce /setgroup kullanın."
        )
        self.bot.get_chat.assert_not_awaited()

    async def test_group_without_send_permission_is_rejected(self) -> None:
        """Mesaj gönderemeyen bot grup sihirbazını açmaz."""
        self.bot.get_chat_member.return_value = SimpleNamespace(
            status="restricted",
            can_send_messages=False,
        )
        update = self._message_update(
            chat_type="supergroup",
            chat_id=GROUP_A,
        )

        state = await raffle_start(update, self.context)

        self.assertEqual(state, ConversationHandler.END)
        self.assertIn(
            "mesaj gönderme yetkisi yok",
            update.message.reply_text.await_args.args[0],
        )

    async def test_raffle_action_from_wrong_group_is_rejected(self) -> None:
        """Başka gruba ait başlat callback'i yanlış sohbetten çalıştırılamaz."""
        raffle = await self._create_raffle(group_chat_id=GROUP_A)
        query = self._query(f"rr:{raffle['id']}")

        await raffle_action_callback(
            self._callback_update(query, chat_id=GROUP_B),
            self.context,
        )

        query.answer.assert_awaited_once_with(
            "Bu çekiliş başka bir gruba ait.",
            show_alert=True,
        )
        stored = await self.database.get_raffle(int(raffle["id"]))
        self.assertEqual(stored["status"], "draft")
        self.bot.send_message.assert_not_awaited()

    async def test_group_raffle_selects_only_members_of_that_group(self) -> None:
        """Grup-originli çalıştırma yalnızca aynı invite_chat_id adaylarını seçer."""
        self._insert_members(3, group_chat_id=GROUP_A, first_user_id=1)
        self._insert_members(3, group_chat_id=GROUP_B, first_user_id=20)
        raffle = await self._create_raffle(
            group_chat_id=GROUP_A,
            group_name="Python",
            winner_count=3,
        )
        query = self._query(f"rr:{raffle['id']}")

        await raffle_action_callback(
            self._callback_update(query, chat_id=GROUP_A),
            self.context,
        )

        selected = await self.database.get_raffle_winners(int(raffle["id"]))
        self.assertEqual({row["user_id"] for row in selected}, {1, 2, 3})

    async def test_group_origin_result_is_published_to_target_group(self) -> None:
        """Grup içinde başlatılan çekilişin şık sonucu aynı gruba gönderilir."""
        self._insert_members(2, group_chat_id=GROUP_A)
        raffle = await self._create_raffle(
            group_chat_id=GROUP_A,
            winner_count=1,
            reserve_count=1,
        )
        query = self._query(f"rr:{raffle['id']}")

        await raffle_action_callback(
            self._callback_update(query, chat_id=GROUP_A),
            self.context,
        )

        group_messages = [
            call.kwargs["text"]
            for call in self.bot.send_message.await_args_list
            if call.kwargs["chat_id"] == GROUP_A
        ]
        self.assertEqual(len(group_messages), 1)
        self.assertIn("ÇEKİLİŞ SONUCU", group_messages[0])
        self.assertIn("Katılımcı: 2", group_messages[0])
        self.assertIn("Yedekler", group_messages[0])

    async def test_group_origin_result_is_sent_to_admin_private_chat(self) -> None:
        """Grup sonucu ayrıca yapılandırılmış adminin özel sohbetine gider."""
        self._insert_members(1, group_chat_id=GROUP_B, first_user_id=20)
        raffle = await self._create_raffle(
            group_chat_id=GROUP_B,
            group_name="Robotik",
        )
        query = self._query(f"rr:{raffle['id']}")

        await raffle_action_callback(
            self._callback_update(query, chat_id=GROUP_B),
            self.context,
        )

        admin_messages = [
            call.kwargs["text"]
            for call in self.bot.send_message.await_args_list
            if call.kwargs["chat_id"] == ADMIN_ID
        ]
        self.assertEqual(len(admin_messages), 1)
        self.assertIn("Çekiliş Tamamlandı", admin_messages[0])
        self.assertIn("Grup: Robotik", admin_messages[0])
        self.assertIn("@user20", admin_messages[0])

    async def test_group_origin_raffles_remain_isolated_across_groups(self) -> None:
        """İki grubun çekilişleri ve sonuç hedefleri birbirine karışmaz."""
        self._insert_members(2, group_chat_id=GROUP_A, first_user_id=1)
        self._insert_members(3, group_chat_id=GROUP_B, first_user_id=20)
        raffle_a = await self._create_raffle(
            group_chat_id=GROUP_A,
            group_name="Python",
            winner_count=2,
        )
        raffle_b = await self._create_raffle(
            group_chat_id=GROUP_B,
            group_name="Robotik",
            winner_count=3,
        )

        for raffle, chat_id in ((raffle_a, GROUP_A), (raffle_b, GROUP_B)):
            query = self._query(f"rr:{raffle['id']}")
            await raffle_action_callback(
                self._callback_update(query, chat_id=chat_id),
                self.context,
            )

        winners_a = await self.database.get_raffle_winners(int(raffle_a["id"]))
        winners_b = await self.database.get_raffle_winners(int(raffle_b["id"]))
        self.assertEqual({row["user_id"] for row in winners_a}, {1, 2})
        self.assertEqual({row["user_id"] for row in winners_b}, {20, 21, 22})
        group_targets = [
            call.kwargs["chat_id"]
            for call in self.bot.send_message.await_args_list
            if call.kwargs["chat_id"] in {GROUP_A, GROUP_B}
        ]
        self.assertEqual(group_targets, [GROUP_A, GROUP_B])

    async def test_raffle_migration_preserves_existing_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            connection = sqlite3.connect(path)
            connection.execute(
                """
                CREATE TABLE raffles (
                    id INTEGER PRIMARY KEY,
                    title TEXT,
                    group_chat_id INTEGER,
                    group_name TEXT,
                    winner_count INTEGER,
                    reserve_count INTEGER,
                    participant_count INTEGER,
                    allow_previous_winners INTEGER,
                    created_by INTEGER,
                    created_at TEXT,
                    finished_at TEXT,
                    status TEXT
                )
                """
            )
            connection.execute(
                """
                INSERT INTO raffles
                VALUES (
                    12, 'Eski Çekiliş', -1001, 'Eski Grup',
                    1, 0, 5, 1, 101,
                    '2026-01-01T00:00:00+00:00',
                    '2026-01-02T00:00:00+00:00', 'finished'
                )
                """
            )
            connection.commit()
            connection.close()

            database = Database(path)
            await database.initialize()
            stored = await database.get_raffle(12)

            self.assertEqual(stored["title"], "Eski Çekiliş")
            self.assertEqual(stored["participant_count"], 5)
            self.assertIn("include_timed", stored)
            self.assertIn("eligibility_filter", stored)
            connection = sqlite3.connect(path)
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            connection.close()
            self.assertIn("raffle_winners", tables)


if __name__ == "__main__":
    unittest.main()
