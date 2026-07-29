"""Üyelik job'larının kayıtlı gerçek grup kimliğini kullanma testleri."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from config import Settings
from database import Database
from jobs import check_expired_members

OLD_GROUP_ID = -1001000000001
SECOND_GROUP_ID = -1001000000002


class ExpiredMembershipJobTests(unittest.IsolatedAsyncioTestCase):
    """Birden fazla grup varken üyeyi doğru Telegram grubundan çıkarır."""

    async def asyncSetUp(self) -> None:
        """Süresi dolmuş üyelik ve iki kayıtlı grup oluşturur."""
        self._temporary_directory = tempfile.TemporaryDirectory()
        database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(database_path)
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        for chat_id, title in (
            (OLD_GROUP_ID, "Eski Grup"),
            (SECOND_GROUP_ID, "İkinci Grup"),
        ):
            await self.database.upsert_telegram_group(
                chat_id=chat_id,
                title=title,
                chat_type="supergroup",
                bot_is_admin=True,
                can_invite_users=True,
                can_restrict_members=True,
                changed_at=now,
            )
        await self.database.create_pending_membership(
            user_id=404,
            full_name="Eski Grup Üyesi",
            username=None,
            approved_at=now - timedelta(days=2),
            provisional_end=now - timedelta(days=1),
            invite_link="https://t.me/+old-group-link",
            invite_chat_id=OLD_GROUP_ID,
            invite_expires_at=now - timedelta(days=1),
        )
        await self.database.activate_membership(
            404,
            OLD_GROUP_ID,
            now - timedelta(days=2),
            now - timedelta(seconds=1),
        )
        await self.database.create_pending_membership(
            user_id=404,
            full_name="İki Grup Üyesi",
            username=None,
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+second-group-link",
            invite_chat_id=SECOND_GROUP_ID,
            invite_expires_at=now + timedelta(hours=24),
        )
        await self.database.activate_membership(
            404,
            SECOND_GROUP_ID,
            now,
            now + timedelta(days=30),
        )
        self.settings = Settings(
            bot_token="123:test",
            admin_id=101,
            target_group_id=SECOND_GROUP_ID,
            membership_days=30,
            test_minutes=0,
            database_path=database_path,
            log_path=Path(self._temporary_directory.name) / "bot.log",
            healthcheck_path=Path(self._temporary_directory.name) / "health.json",
            timezone=ZoneInfo("Europe/Istanbul"),
            expiration_check_seconds=20,
            healthcheck_interval_seconds=30,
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
        """Geçici veritabanını temizler."""
        self._temporary_directory.cleanup()

    async def test_expired_old_membership_uses_its_invite_chat_id(self) -> None:
        """Job etkin grup yerine üyeliğin eski invite_chat_id değerini kullanır."""
        remove_mock = AsyncMock(return_value=(True, ""))

        with patch("jobs.remove_user_from_group", new=remove_mock):
            await check_expired_members(self.context)

        remove_mock.assert_awaited_once_with(
            self.bot,
            OLD_GROUP_ID,
            404,
        )
        membership = await self.database.get_membership(404, OLD_GROUP_ID)
        self.assertEqual(membership["status"], "expired")
        second_membership = await self.database.get_membership(
            404,
            SECOND_GROUP_ID,
        )
        self.assertEqual(second_membership["status"], "active")

    async def test_unlimited_membership_is_never_removed(self) -> None:
        """NULL bitişli aktif üyelik süre dolumu job'una hiç girmez."""
        now = datetime.now(timezone.utc)
        await self.database.create_pending_membership(
            user_id=405,
            full_name="Süresiz Üye",
            username=None,
            approved_at=now,
            provisional_end=None,
            duration_days=None,
            invite_link="https://t.me/+unlimited",
            invite_chat_id=SECOND_GROUP_ID,
            invite_expires_at=now + timedelta(hours=24),
        )
        await self.database.activate_membership(
            405,
            SECOND_GROUP_ID,
            now,
            None,
        )
        remove_mock = AsyncMock(return_value=(True, ""))

        with patch("jobs.remove_user_from_group", new=remove_mock):
            await check_expired_members(self.context)

        removed_user_ids = [call.args[2] for call in remove_mock.await_args_list]
        self.assertNotIn(405, removed_user_ids)
        membership = await self.database.get_membership(405, SECOND_GROUP_ID)
        self.assertEqual(membership["status"], "active")
        self.assertIsNone(membership["end_date"])


if __name__ == "__main__":
    unittest.main()
