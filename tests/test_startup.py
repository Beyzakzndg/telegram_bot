"""Başlangıç doğrulaması ve eski TARGET_GROUP_ID aktarım testleri."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest, InvalidToken, NetworkError

from database import Database
from startup import StartupValidationError, validate_startup
from utils import LOGGER_NAME

LEGACY_GROUP_ID = -1001234567890


class StartupValidationTests(unittest.IsolatedAsyncioTestCase):
    """Token/API hataları ile grup bootstrap davranışını doğrular."""

    async def asyncSetUp(self) -> None:
        """Her test için gerçek geçici SQLite veritabanı hazırlar."""
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(self.database_path)
        self.bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id=987654321)),
            get_chat=AsyncMock(
                return_value=SimpleNamespace(
                    id=LEGACY_GROUP_ID,
                    title="Eski Hedef Grup",
                    type="supergroup",
                )
            ),
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(
                    status="administrator",
                    can_invite_users=True,
                    can_restrict_members=True,
                )
            ),
        )
        self.settings = SimpleNamespace(target_group_id=LEGACY_GROUP_ID)

    async def asyncTearDown(self) -> None:
        """Geçici veritabanını temizler."""
        self._temporary_directory.cleanup()

    async def test_unreachable_legacy_group_logs_warning_and_continues(self) -> None:
        """Yanlış eski hedef grup polling başlangıcını durdurmaz veya kaydolmaz."""
        self.bot.get_chat.side_effect = BadRequest("Chat not found")

        with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
            await validate_startup(self.bot, self.settings, self.database)

        self.assertEqual(await self.database.count_telegram_groups(), 0)
        self.assertTrue(
            any("polling devam edecek" in message for message in logs.output)
        )

    async def test_invalid_token_remains_fatal(self) -> None:
        """Geçersiz bot tokenı başlangıcı durdurmaya devam eder."""
        self.bot.get_me.side_effect = InvalidToken("Invalid token")

        with self.assertRaisesRegex(
            StartupValidationError,
            "BOT_TOKEN geçersiz",
        ):
            await validate_startup(self.bot, self.settings, self.database)

        self.bot.get_chat.assert_not_awaited()

    async def test_api_connection_failure_remains_fatal(self) -> None:
        """Telegram API bağlantı hatası grup toleransına dahil edilmez."""
        self.bot.get_me.side_effect = NetworkError("Timed out")

        with self.assertRaisesRegex(
            StartupValidationError,
            "Telegram API'ye bağlanılamadı",
        ):
            await validate_startup(self.bot, self.settings, self.database)

    async def test_legacy_target_is_migrated_and_old_memberships_backfilled(
        self,
    ) -> None:
        """Eski .env hedefini ilk açılışta kayıtlı gruba ve üyeliklere aktarır."""
        await self.database.initialize()
        now = datetime.now(timezone.utc).isoformat()
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            INSERT INTO memberships (
                user_id, full_name, start_date, end_date, status, updated_at
            )
            VALUES (?, ?, ?, ?, 'active', ?)
            """,
            (42, "Eski Üye", now, now, now),
        )
        connection.commit()
        connection.close()

        await validate_startup(self.bot, self.settings, self.database)

        groups = await self.database.list_telegram_groups()
        membership = await self.database.get_membership(42)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["chat_id"], LEGACY_GROUP_ID)
        self.assertEqual(groups[0]["title"], "Eski Hedef Grup")
        self.assertFalse(groups[0]["is_active"])
        self.assertEqual(membership["invite_chat_id"], LEGACY_GROUP_ID)

    async def test_any_database_group_ignores_legacy_env_value(self) -> None:
        """Veritabanında grup varsa .env hedefi yeniden içe aktarılmaz."""
        database_group_id = -1009999999999
        await self.database.initialize()
        await self.database.upsert_telegram_group(
            chat_id=database_group_id,
            title="Veritabanı Grubu",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=datetime.now(timezone.utc),
        )
        self.bot.get_chat.return_value = SimpleNamespace(
            id=database_group_id,
            title="Veritabanı Grubu",
            type="supergroup",
        )

        await validate_startup(self.bot, self.settings, self.database)

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["chat_id"], database_group_id)
        self.bot.get_chat.assert_awaited_once_with(database_group_id)


if __name__ == "__main__":
    unittest.main()
