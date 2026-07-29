"""Telegram komut işleyicisi testleri."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from config import Settings
from database import Database
from handlers import groupid_command, track_group_membership
from utils import utc_now


class GroupIdCommandTests(unittest.IsolatedAsyncioTestCase):
    """Geçici /grupid komutunun sohbet türü davranışını doğrular."""

    async def _run_command(
        self,
        chat_type: str,
        chat_id: int,
        title: str | None,
    ) -> AsyncMock:
        message = SimpleNamespace(reply_text=AsyncMock())
        update = SimpleNamespace(
            message=message,
            effective_chat=SimpleNamespace(
                type=chat_type,
                id=chat_id,
                title=title,
            ),
        )

        await groupid_command(update, SimpleNamespace())
        return message.reply_text

    async def test_group_information_is_returned(self) -> None:
        """Normal grup bilgilerini istenen biçimde döndürür."""
        reply_text = await self._run_command(
            chat_type="group",
            chat_id=-123456789,
            title="Test Grubu",
        )

        reply_text.assert_awaited_once_with(
            "Grup adı: Test Grubu\nChat ID: -123456789\nTür: group"
        )

    async def test_supergroup_information_is_returned(self) -> None:
        """Süper grup bilgilerini negatif chat ID ile döndürür."""
        reply_text = await self._run_command(
            chat_type="supergroup",
            chat_id=-1001234567890,
            title="İKİKAFABİKONU EĞİTİM",
        )

        reply_text.assert_awaited_once_with(
            "Grup adı: İKİKAFABİKONU EĞİTİM\nChat ID: -1001234567890\nTür: supergroup"
        )

    async def test_private_chat_receives_group_only_message(self) -> None:
        """Özel sohbette kullanıcıyı grup içinde komut vermeye yönlendirir."""
        reply_text = await self._run_command(
            chat_type="private",
            chat_id=123456789,
            title=None,
        )

        reply_text.assert_awaited_once_with("Bu komutu grup içinde kullanmalısınız.")


class MultiGroupJoinTests(unittest.IsolatedAsyncioTestCase):
    """Katılım olayının yalnızca olayın geldiği grup üyeliğini başlattığını doğrular."""

    async def asyncSetUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(database_path)
        await self.database.initialize()
        self.settings = Settings(
            bot_token="123:test",
            admin_id=101,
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
        for chat_id in (-1001000000001, -1001000000002):
            await self.database.create_pending_membership(
                user_id=500,
                full_name="Çoklu Grup Üyesi",
                username=None,
                approved_at=now,
                provisional_end=now + timedelta(days=30),
                duration_days=30,
                invite_link=f"https://t.me/+{abs(chat_id)}",
                invite_chat_id=chat_id,
                invite_expires_at=now + timedelta(hours=24),
            )
        self.bot = SimpleNamespace(send_message=AsyncMock())
        self.context = SimpleNamespace(
            bot=self.bot,
            application=SimpleNamespace(
                bot_data={
                    "settings": self.settings,
                    "database": self.database,
                }
            ),
        )

    async def asyncTearDown(self) -> None:
        self._temporary_directory.cleanup()

    async def test_join_activates_only_matching_group_membership(self) -> None:
        second_chat_id = -1001000000002
        update = SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=second_chat_id),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(
                    status="member",
                    user=SimpleNamespace(id=500),
                ),
                invite_link=SimpleNamespace(
                    invite_link=f"https://t.me/+{abs(second_chat_id)}"
                ),
            )
        )

        await track_group_membership(update, self.context)

        first = await self.database.get_membership(500, -1001000000001)
        second = await self.database.get_membership(500, second_chat_id)
        self.assertEqual(first["status"], "pending_join")
        self.assertEqual(second["status"], "active")
        start = datetime.fromisoformat(second["start_date"])
        end = datetime.fromisoformat(second["end_date"])
        self.assertAlmostEqual((end - start).total_seconds(), 30 * 86400, delta=2)

    async def test_unlimited_join_keeps_null_end_date(self) -> None:
        """Süresiz üyelik katılımda bugünün tarihine dönüştürülmez."""
        now = utc_now()
        chat_id = -1001000000001
        await self.database.create_pending_membership(
            user_id=501,
            full_name="Süresiz Üye",
            username=None,
            approved_at=now,
            provisional_end=None,
            duration_days=None,
            invite_link="https://t.me/+unlimited",
            invite_chat_id=chat_id,
            invite_expires_at=now + timedelta(hours=24),
        )
        update = SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=chat_id),
                old_chat_member=SimpleNamespace(status="left"),
                new_chat_member=SimpleNamespace(
                    status="member",
                    user=SimpleNamespace(id=501),
                ),
                invite_link=SimpleNamespace(invite_link="https://t.me/+unlimited"),
            )
        )

        await track_group_membership(update, self.context)

        membership = await self.database.get_membership(501, chat_id)
        self.assertEqual(membership["status"], "active")
        self.assertIsNone(membership["end_date"])
        sent_texts = [
            call.kwargs["text"] for call in self.bot.send_message.await_args_list
        ]
        self.assertTrue(any("Süresiz" in text for text in sent_texts))


if __name__ == "__main__":
    unittest.main()
