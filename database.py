"""Botun tüm SQLite sorgularını asenkron olarak yönetir."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite


class Database:
    """SQLite veritabanına yönelik tek erişim katmanıdır."""

    def __init__(self, path: Path) -> None:
        """Veritabanı dosyasının yolunu saklar."""
        self._path = path

    async def initialize(self) -> None:
        """Tabloları oluşturur ve eski şemayı veri kaybetmeden günceller."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute("PRAGMA journal_mode = WAL")
            await connection.execute("PRAGMA foreign_keys = ON")
            await connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    user_id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memberships (
                    user_id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending_join',
                    approved_at TEXT,
                    joined_at TEXT,
                    invite_link TEXT,
                    invite_expires_at TEXT,
                    removal_reason TEXT,
                    updated_at TEXT
                );
                """
            )
            await self._migrate_legacy_schema(connection)
            await connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_applications_status
                    ON applications(status);
                CREATE INDEX IF NOT EXISTS idx_memberships_status_end
                    ON memberships(status, end_date);
                """
            )
            await connection.commit()

    async def _migrate_legacy_schema(
        self,
        connection: aiosqlite.Connection,
    ) -> None:
        """Eski tek dosyalı sürümün eksik sütunlarını tamamlar."""
        application_columns = await self._column_names(
            connection,
            "applications",
        )
        membership_columns = await self._column_names(
            connection,
            "memberships",
        )

        if "application_date" in application_columns:
            created_source = (
                "COALESCE(created_at, application_date)"
                if "created_at" in application_columns
                else "application_date"
            )
            updated_source = (
                f"COALESCE(updated_at, {created_source})"
                if "updated_at" in application_columns
                else created_source
            )
            await connection.executescript(
                """
                ALTER TABLE applications RENAME TO applications_legacy;
                CREATE TABLE applications (
                    user_id INTEGER PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            await connection.execute(
                f"""
                INSERT INTO applications (
                    user_id, full_name, username, status,
                    created_at, updated_at
                )
                SELECT
                    user_id, full_name, username, status,
                    {created_source}, {updated_source}
                FROM applications_legacy
                """
            )
            await connection.execute("DROP TABLE applications_legacy")
        else:
            application_additions = {
                "created_at": "TEXT",
                "updated_at": "TEXT",
            }
            for name, sql_type in application_additions.items():
                if name not in application_columns:
                    await connection.execute(
                        f"ALTER TABLE applications ADD COLUMN {name} {sql_type}"
                    )

        membership_additions = {
            "approved_at": "TEXT",
            "joined_at": "TEXT",
            "invite_link": "TEXT",
            "invite_expires_at": "TEXT",
            "removal_reason": "TEXT",
            "updated_at": "TEXT",
        }
        for name, sql_type in membership_additions.items():
            if name not in membership_columns:
                await connection.execute(
                    f"ALTER TABLE memberships ADD COLUMN {name} {sql_type}"
                )

        await connection.execute(
            """
            UPDATE applications
            SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP),
                updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP)
            """
        )
        await connection.execute(
            """
            UPDATE memberships
            SET approved_at = COALESCE(approved_at, start_date),
                joined_at = CASE
                    WHEN status = 'active' THEN COALESCE(joined_at, start_date)
                    ELSE joined_at
                END,
                updated_at = COALESCE(updated_at, start_date)
            """
        )

    @staticmethod
    async def _column_names(
        connection: aiosqlite.Connection,
        table_name: str,
    ) -> set[str]:
        """Bir tablonun mevcut sütun adlarını döndürür."""
        cursor = await connection.execute(f"PRAGMA table_info({table_name})")
        rows = await cursor.fetchall()
        return {str(row[1]) for row in rows}

    async def save_application(
        self,
        user_id: int,
        full_name: str,
        username: str | None,
        created_at: datetime,
    ) -> None:
        """Başvuruyu ekler veya yeniden başvuru olarak günceller."""
        timestamp = created_at.isoformat()
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                INSERT INTO applications (
                    user_id, full_name, username, status, created_at, updated_at
                )
                VALUES (?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = excluded.username,
                    status = 'pending',
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at
                """,
                (user_id, full_name, username, timestamp, timestamp),
            )
            await connection.commit()

    async def get_application(self, user_id: int) -> dict[str, Any] | None:
        """Kullanıcının başvuru kaydını döndürür."""
        return await self._fetch_one(
            "SELECT * FROM applications WHERE user_id = ?",
            (user_id,),
        )

    async def transition_application_status(
        self,
        user_id: int,
        current_status: str,
        new_status: str,
        changed_at: datetime,
    ) -> bool:
        """Başvuru durumunu yalnızca beklenen mevcut durumdaysa değiştirir."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE applications
                SET status = ?, updated_at = ?
                WHERE user_id = ? AND status = ?
                """,
                (
                    new_status,
                    changed_at.isoformat(),
                    user_id,
                    current_status,
                ),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def set_application_status(
        self,
        user_id: int,
        status: str,
        changed_at: datetime,
    ) -> None:
        """Başvurunun durumunu doğrudan günceller."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                UPDATE applications
                SET status = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (status, changed_at.isoformat(), user_id),
            )
            await connection.commit()

    async def create_pending_membership(
        self,
        *,
        user_id: int,
        full_name: str,
        username: str | None,
        approved_at: datetime,
        provisional_end: datetime,
        invite_link: str,
        invite_expires_at: datetime,
    ) -> None:
        """Onaylanan kullanıcı için katılım bekleyen üyelik kaydı oluşturur."""
        start_value = approved_at.isoformat()
        end_value = provisional_end.isoformat()
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                INSERT INTO memberships (
                    user_id, full_name, username, start_date, end_date, status,
                    approved_at, joined_at, invite_link, invite_expires_at,
                    removal_reason, updated_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, 'pending_join', ?, NULL, ?, ?, NULL, ?
                )
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = excluded.username,
                    start_date = excluded.start_date,
                    end_date = excluded.end_date,
                    status = 'pending_join',
                    approved_at = excluded.approved_at,
                    joined_at = NULL,
                    invite_link = excluded.invite_link,
                    invite_expires_at = excluded.invite_expires_at,
                    removal_reason = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    full_name,
                    username,
                    start_value,
                    end_value,
                    start_value,
                    invite_link,
                    invite_expires_at.isoformat(),
                    start_value,
                ),
            )
            await connection.commit()

    async def activate_membership(
        self,
        user_id: int,
        start_date: datetime,
        end_date: datetime,
    ) -> bool:
        """Katılan kullanıcının üyeliğini gerçek katılım anında başlatır."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE memberships
                SET start_date = ?,
                    end_date = ?,
                    status = 'active',
                    joined_at = ?,
                    updated_at = ?
                WHERE user_id = ? AND status = 'pending_join'
                """,
                (
                    start_date.isoformat(),
                    end_date.isoformat(),
                    start_date.isoformat(),
                    start_date.isoformat(),
                    user_id,
                ),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def get_membership(self, user_id: int) -> dict[str, Any] | None:
        """Kullanıcının üyelik kaydını döndürür."""
        return await self._fetch_one(
            "SELECT * FROM memberships WHERE user_id = ?",
            (user_id,),
        )

    async def get_active_members(self) -> list[dict[str, Any]]:
        """Aktif üyeleri bitiş tarihine göre sıralı döndürür."""
        return await self._fetch_all(
            """
            SELECT * FROM memberships
            WHERE status = 'active'
            ORDER BY end_date ASC
            """
        )

    async def claim_expired_members(
        self,
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Süresi dolan üyeleri atomik biçimde işlem için sahiplenir."""
        timestamp = now.isoformat()
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                SELECT * FROM memberships
                WHERE status = 'active' AND end_date <= ?
                """,
                (timestamp,),
            )
            rows = [dict(row) for row in await cursor.fetchall()]
            if rows:
                user_ids = [int(row["user_id"]) for row in rows]
                placeholders = ",".join("?" for _ in user_ids)
                await connection.execute(
                    f"""
                    UPDATE memberships
                    SET status = 'expiring', updated_at = ?
                    WHERE user_id IN ({placeholders}) AND status = 'active'
                    """,
                    (timestamp, *user_ids),
                )
            await connection.commit()
            return rows

    async def recover_expiring_members(self, changed_at: datetime) -> int:
        """Yarım kalan önceki süre işlemlerini yeniden denemeye açar."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE memberships
                SET status = 'active', updated_at = ?
                WHERE status = 'expiring'
                """,
                (changed_at.isoformat(),),
            )
            await connection.commit()
            return cursor.rowcount

    async def set_membership_status(
        self,
        user_id: int,
        status: str,
        changed_at: datetime,
        reason: str | None = None,
    ) -> None:
        """Üyelik durumunu ve isteğe bağlı çıkarma nedenini günceller."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                UPDATE memberships
                SET status = ?,
                    removal_reason = ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (status, reason, changed_at.isoformat(), user_id),
            )
            await connection.commit()

    async def extend_membership(
        self,
        user_id: int,
        days: int,
        now: datetime,
    ) -> datetime | None:
        """Aktif üyeliği belirtilen gün kadar uzatır."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                SELECT end_date FROM memberships
                WHERE user_id = ? AND status = 'active'
                """,
                (user_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await connection.rollback()
                return None

            current_end = datetime.fromisoformat(str(row["end_date"]))
            base_date = max(current_end, now)
            new_end = base_date + timedelta(days=days)
            await connection.execute(
                """
                UPDATE memberships
                SET end_date = ?, updated_at = ?
                WHERE user_id = ? AND status = 'active'
                """,
                (new_end.isoformat(), now.isoformat(), user_id),
            )
            await connection.commit()
            return new_end

    async def _fetch_one(
        self,
        query: str,
        parameters: tuple[Any, ...],
    ) -> dict[str, Any] | None:
        """Tek satırlık sorguyu sözlük olarak döndürür."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            cursor = await connection.execute(query, parameters)
            row = await cursor.fetchone()
            return dict(row) if row is not None else None

    async def _fetch_all(self, query: str) -> list[dict[str, Any]]:
        """Çok satırlı sorguyu sözlük listesi olarak döndürür."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            cursor = await connection.execute(query)
            return [dict(row) for row in await cursor.fetchall()]
