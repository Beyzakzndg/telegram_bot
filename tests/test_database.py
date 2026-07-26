"""Asenkron veritabanı yaşam döngüsü testleri."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from database import Database


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    """Yeni ve eski SQLite şemalarını doğrular."""

    async def asyncSetUp(self) -> None:
        """Her test için geçici veritabanı oluşturur."""
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self._temporary_directory.name) / "members.db"
        self.database = Database(self.database_path)

    async def asyncTearDown(self) -> None:
        """Geçici test verilerini temizler."""
        self._temporary_directory.cleanup()

    async def test_membership_lifecycle(self) -> None:
        """Başvuru, aktivasyon, uzatma ve süre dolumunu doğrular."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        await self.database.save_application(
            123,
            "Test Kullanıcı",
            "test_user",
            now,
        )
        application = await self.database.get_application(123)
        self.assertIsNotNone(application)
        self.assertEqual(application["status"], "pending")

        claimed = await self.database.transition_application_status(
            123,
            "pending",
            "processing",
            now,
        )
        self.assertTrue(claimed)
        await self.database.create_pending_membership(
            user_id=123,
            full_name="Test Kullanıcı",
            username="test_user",
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+test",
            invite_expires_at=now + timedelta(hours=24),
        )
        activated = await self.database.activate_membership(
            123,
            now,
            now + timedelta(minutes=1),
        )
        self.assertTrue(activated)
        self.assertEqual(len(await self.database.get_active_members()), 1)
        self.assertIsNotNone(await self.database.extend_membership(123, 2, now))
        expired = await self.database.claim_expired_members(now + timedelta(days=3))
        self.assertEqual(len(expired), 1)
        self.assertEqual(await self.database.recover_expiring_members(now), 1)

    async def test_legacy_application_schema_is_preserved(self) -> None:
        """Eski `application_date` şemasındaki veriyi korur."""
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            CREATE TABLE applications (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                username TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                application_date TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO applications
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                456,
                "Eski Kullanıcı",
                None,
                "pending",
                "2026-01-01T00:00:00+00:00",
            ),
        )
        connection.commit()
        connection.close()

        await self.database.initialize()
        application = await self.database.get_application(456)
        self.assertIsNotNone(application)
        self.assertEqual(application["full_name"], "Eski Kullanıcı")
        self.assertIn("created_at", application)


if __name__ == "__main__":
    unittest.main()
