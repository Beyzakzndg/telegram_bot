"""Asenkron veritabanı yaşam döngüsü testleri."""

from __future__ import annotations

import asyncio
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
            invite_chat_id=-1001234567890,
            invite_expires_at=now + timedelta(hours=24),
        )
        activated = await self.database.activate_membership(
            123,
            -1001234567890,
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

    async def test_memberships_are_independent_per_user_and_group(self) -> None:
        """Aynı kullanıcının iki grup kaydının birbirini ezmediğini doğrular."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        await self.database.create_pending_membership(
            user_id=789,
            full_name="Tekrar Başvuran",
            username=None,
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+old",
            invite_chat_id=-1001111111111,
            invite_expires_at=now + timedelta(hours=1),
        )

        new_expires_at = now + timedelta(hours=24)
        await self.database.create_pending_membership(
            user_id=789,
            full_name="Tekrar Başvuran",
            username="new_username",
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+new",
            invite_chat_id=-1002222222222,
            invite_expires_at=new_expires_at,
        )

        old_membership = await self.database.get_membership(
            789,
            -1001111111111,
        )
        new_membership = await self.database.get_membership(
            789,
            -1002222222222,
        )
        self.assertEqual(old_membership["invite_link"], "https://t.me/+old")
        self.assertEqual(new_membership["invite_link"], "https://t.me/+new")
        self.assertEqual(len(await self.database.get_memberships_for_user(789)), 2)
        self.assertEqual(
            new_membership["invite_expires_at"],
            new_expires_at.isoformat(),
        )

    async def test_existing_membership_schema_adds_invite_chat_id(self) -> None:
        """Mevcut sunucu veritabanına hedef grup sütununu veri kaybetmeden ekler."""
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            CREATE TABLE memberships (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                username TEXT,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending_join'
            )
            """
        )
        connection.execute(
            """
            INSERT INTO memberships (
                user_id, full_name, username, start_date, end_date, status
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                999,
                "Mevcut Üye",
                None,
                "2026-01-01T00:00:00+00:00",
                "2026-02-01T00:00:00+00:00",
                "pending_join",
            ),
        )
        connection.commit()
        connection.close()

        await self.database.initialize()

        connection = sqlite3.connect(self.database_path)
        table_info = list(connection.execute("PRAGMA table_info(memberships)"))
        columns = {str(row[1]) for row in table_info}
        end_date_column = next(row for row in table_info if row[1] == "end_date")
        row = connection.execute(
            "SELECT full_name, end_date FROM memberships WHERE user_id = ?",
            (999,),
        ).fetchone()
        connection.close()
        self.assertIn("invite_chat_id", columns)
        self.assertIn("id", columns)
        self.assertIn("duration_days", columns)
        self.assertEqual(end_date_column[3], 0)
        self.assertEqual(
            row,
            ("Mevcut Üye", "2026-02-01T00:00:00+00:00"),
        )

    async def test_unlimited_and_timed_memberships_are_independent(self) -> None:
        """Aynı kullanıcının süresiz kaydı süre dolumuna dahil edilmez."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        await self.database.create_pending_membership(
            user_id=1001,
            full_name="Çift Grup Üyesi",
            username=None,
            approved_at=now,
            provisional_end=None,
            duration_days=None,
            invite_link="https://t.me/+unlimited",
            invite_chat_id=-1001000000001,
            invite_expires_at=now + timedelta(hours=24),
        )
        await self.database.activate_membership(
            1001,
            -1001000000001,
            now,
            None,
        )
        await self.database.create_pending_membership(
            user_id=1001,
            full_name="Çift Grup Üyesi",
            username=None,
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            duration_days=30,
            invite_link="https://t.me/+timed",
            invite_chat_id=-1001000000002,
            invite_expires_at=now + timedelta(hours=24),
        )
        await self.database.activate_membership(
            1001,
            -1001000000002,
            now,
            now - timedelta(seconds=1),
        )

        expired = await self.database.claim_expired_members(now)

        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0]["invite_chat_id"], -1001000000002)
        unlimited = await self.database.get_membership(1001, -1001000000001)
        self.assertEqual(unlimited["status"], "active")
        self.assertIsNone(unlimited["end_date"])

    async def test_group_upsert_prevents_duplicates_without_active_state(self) -> None:
        """Aynı chat ID güncellenir ve hiçbir grup aktif yapılmaz."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        first = await self.database.upsert_telegram_group(
            chat_id=-1001000000001,
            title="İlk Grup",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=now,
        )
        updated = await self.database.upsert_telegram_group(
            chat_id=-1001000000001,
            title="İlk Grubun Yeni Adı",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=now + timedelta(seconds=1),
        )

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 1)
        self.assertFalse(first["is_active"])
        self.assertFalse(updated["is_active"])
        self.assertEqual(groups[0]["title"], "İlk Grubun Yeni Adı")
        self.assertEqual(groups[0]["created_at"], first["created_at"])

    async def test_second_group_and_paged_lookup(self) -> None:
        """İkinci grup bağımsız kaydolur ve callback ID ile bulunur."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        for chat_id, title in (
            (-1001000000001, "Birinci"),
            (-1001000000002, "İkinci"),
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

        groups = await self.database.list_telegram_groups()
        page = await self.database.list_telegram_groups_page(offset=1, limit=1)

        self.assertEqual(len(groups), 2)
        self.assertEqual(page[0]["chat_id"], -1001000000002)
        self.assertEqual(
            (await self.database.get_telegram_group_by_id(page[0]["id"]))["chat_id"],
            -1001000000002,
        )

    async def test_invalid_group_number_and_chat_id_return_none(self) -> None:
        """Geçersiz sıra numarası, chat ID ve DB ID bulunamaz."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        await self.database.upsert_telegram_group(
            chat_id=-1001000000001,
            title="Tek Grup",
            chat_type="supergroup",
            bot_is_admin=True,
            can_invite_users=True,
            can_restrict_members=True,
            changed_at=now,
        )

        self.assertIsNone(await self.database.resolve_telegram_group(9))
        self.assertIsNone(await self.database.resolve_telegram_group(-1009999999999))
        self.assertIsNone(await self.database.get_telegram_group_by_id(999))

    async def test_removing_group_keeps_membership_history(
        self,
    ) -> None:
        """Grup kaydı silinirken eski üyelik ve invite_chat_id korunur."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        first_group_id = -1001000000001
        second_group_id = -1001000000002
        for chat_id, title in (
            (first_group_id, "Birinci"),
            (second_group_id, "İkinci"),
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
            user_id=321,
            full_name="Geçmiş Üye",
            username=None,
            approved_at=now,
            provisional_end=now + timedelta(days=30),
            invite_link="https://t.me/+history",
            invite_chat_id=first_group_id,
            invite_expires_at=now + timedelta(hours=24),
        )

        removed = await self.database.remove_telegram_group(1, now)

        self.assertEqual(removed["chat_id"], first_group_id)
        self.assertEqual(await self.database.count_telegram_groups(), 1)
        membership = await self.database.get_membership(321, first_group_id)
        self.assertEqual(membership["invite_chat_id"], first_group_id)

    async def test_telegram_group_migration_preserves_existing_rows(self) -> None:
        """Eski çoklu grup taslağı yeni izin sütunları eklenirken korunur."""
        connection = sqlite3.connect(self.database_path)
        connection.execute(
            """
            CREATE TABLE telegram_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER UNIQUE,
                title TEXT NOT NULL,
                chat_type TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.execute(
            """
            INSERT INTO telegram_groups (chat_id, title, chat_type, is_active)
            VALUES (?, ?, ?, 1)
            """,
            (-1001234000000, "Korunan Grup", "supergroup"),
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX idx_telegram_groups_one_active
            ON telegram_groups(is_active)
            WHERE is_active = 1
            """
        )
        connection.commit()
        connection.close()

        await self.database.initialize(45)

        groups = await self.database.list_telegram_groups()
        group = groups[0]
        self.assertIsNotNone(group)
        self.assertEqual(group["title"], "Korunan Grup")
        self.assertFalse(group["is_active"])
        self.assertIn("can_restrict_members", group)
        self.assertEqual(group["membership_mode"], "fixed")
        self.assertEqual(group["default_membership_days"], 45)
        connection = sqlite3.connect(self.database_path)
        index_names = {
            str(row[1])
            for row in connection.execute("PRAGMA index_list(telegram_groups)")
        }
        connection.close()
        self.assertNotIn("idx_telegram_groups_one_active", index_names)

    async def test_concurrent_group_registration_keeps_both_groups_available(
        self,
    ) -> None:
        """Eşzamanlı kayıtlar tek aktif grup kısıtına takılmadan korunur."""
        await self.database.initialize()
        now = datetime.now(timezone.utc)
        await asyncio.gather(
            self.database.upsert_telegram_group(
                chat_id=-1001000000001,
                title="Birinci",
                chat_type="supergroup",
                bot_is_admin=True,
                can_invite_users=True,
                can_restrict_members=True,
                changed_at=now,
            ),
            self.database.upsert_telegram_group(
                chat_id=-1001000000002,
                title="İkinci",
                chat_type="supergroup",
                bot_is_admin=True,
                can_invite_users=True,
                can_restrict_members=True,
                changed_at=now,
            ),
        )

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(not bool(group["is_active"]) for group in groups))


if __name__ == "__main__":
    unittest.main()
