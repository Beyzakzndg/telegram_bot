"""Botun tüm SQLite sorgularını asenkron olarak yönetir."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from random import SystemRandom
from typing import Any

import aiosqlite

DEFAULT_MEMBERSHIP_DAYS = 30
MAX_MEMBERSHIP_DAYS = 3650
MEMBERSHIP_MODES = {"unlimited", "fixed", "admin_select"}


class Database:
    """SQLite veritabanına yönelik tek erişim katmanıdır."""

    def __init__(self, path: Path) -> None:
        """Veritabanı dosyasının yolunu saklar."""
        self._path = path

    async def initialize(
        self,
        default_membership_days: int = DEFAULT_MEMBERSHIP_DAYS,
    ) -> None:
        """Tabloları oluşturur ve eski şemayı veri kaybetmeden günceller."""
        if not 1 <= default_membership_days <= MAX_MEMBERSHIP_DAYS:
            raise ValueError(
                f"Varsayılan üyelik süresi 1-{MAX_MEMBERSHIP_DAYS} gün olmalıdır."
            )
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
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    start_date TEXT NOT NULL,
                    end_date TEXT,
                    duration_days INTEGER
                        CHECK (
                            duration_days IS NULL
                            OR duration_days BETWEEN 1 AND 3650
                        ),
                    status TEXT NOT NULL DEFAULT 'pending_join',
                    approved_at TEXT,
                    joined_at TEXT,
                    invite_link TEXT,
                    invite_chat_id INTEGER,
                    invite_expires_at TEXT,
                    removal_reason TEXT,
                    updated_at TEXT,
                    UNIQUE(user_id, invite_chat_id)
                );

                CREATE TABLE IF NOT EXISTS telegram_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL UNIQUE,
                    title TEXT NOT NULL,
                    chat_type TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0
                        CHECK (is_active IN (0, 1)),
                    bot_is_admin INTEGER NOT NULL DEFAULT 0
                        CHECK (bot_is_admin IN (0, 1)),
                    can_invite_users INTEGER NOT NULL DEFAULT 0
                        CHECK (can_invite_users IN (0, 1)),
                    can_restrict_members INTEGER NOT NULL DEFAULT 0
                        CHECK (can_restrict_members IN (0, 1)),
                    membership_mode TEXT NOT NULL DEFAULT 'fixed'
                        CHECK (
                            membership_mode IN (
                                'unlimited', 'fixed', 'admin_select'
                            )
                        ),
                    default_membership_days INTEGER
                        CHECK (
                            default_membership_days IS NULL
                            OR default_membership_days BETWEEN 1 AND 3650
                        ),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS raffles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    group_chat_id INTEGER NOT NULL,
                    group_name TEXT NOT NULL,
                    winner_count INTEGER NOT NULL CHECK (winner_count > 0),
                    reserve_count INTEGER NOT NULL DEFAULT 0
                        CHECK (reserve_count >= 0),
                    participant_count INTEGER NOT NULL DEFAULT 0
                        CHECK (participant_count >= 0),
                    allow_previous_winners INTEGER NOT NULL DEFAULT 1
                        CHECK (allow_previous_winners IN (0, 1)),
                    include_timed INTEGER NOT NULL DEFAULT 1
                        CHECK (include_timed IN (0, 1)),
                    include_unlimited INTEGER NOT NULL DEFAULT 1
                        CHECK (include_unlimited IN (0, 1)),
                    eligibility_filter TEXT NOT NULL DEFAULT 'valid',
                    joined_after TEXT,
                    joined_before TEXT,
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL DEFAULT 'draft'
                        CHECK (
                            status IN (
                                'draft', 'running', 'finished',
                                'cancelled', 'deleted'
                            )
                        )
                );

                CREATE TABLE IF NOT EXISTS raffle_winners (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raffle_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    telegram_username TEXT,
                    full_name TEXT NOT NULL,
                    rank INTEGER NOT NULL CHECK (rank > 0),
                    is_reserve INTEGER NOT NULL DEFAULT 0
                        CHECK (is_reserve IN (0, 1)),
                    created_at TEXT NOT NULL,
                    UNIQUE(raffle_id, user_id),
                    UNIQUE(raffle_id, is_reserve, rank),
                    FOREIGN KEY (raffle_id) REFERENCES raffles(id)
                        ON DELETE RESTRICT
                );
                """
            )
            await self._migrate_legacy_schema(connection)
            await self._migrate_telegram_groups_schema(
                connection,
                default_membership_days,
            )
            await self._migrate_raffle_schema(connection)
            await connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_applications_status
                    ON applications(status);
                CREATE INDEX IF NOT EXISTS idx_memberships_status_end
                    ON memberships(status, end_date);
                DROP INDEX IF EXISTS idx_telegram_groups_one_active;
                CREATE INDEX IF NOT EXISTS idx_raffles_status_created
                    ON raffles(status, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_raffles_group
                    ON raffles(group_chat_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_raffle_winners_user
                    ON raffle_winners(user_id, is_reserve);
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
            "duration_days": "INTEGER",
            "approved_at": "TEXT",
            "joined_at": "TEXT",
            "invite_link": "TEXT",
            "invite_chat_id": "INTEGER",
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
        await self._migrate_memberships_for_multiple_groups(connection)

    async def _migrate_memberships_for_multiple_groups(
        self,
        connection: aiosqlite.Connection,
    ) -> None:
        """Üyelikleri grup bazlı ve NULL bitiş tarihli şemaya dönüştürür."""
        cursor = await connection.execute("PRAGMA table_info(memberships)")
        table_info = await cursor.fetchall()
        columns = {str(row[1]) for row in table_info}
        end_date_info = next(
            (row for row in table_info if str(row[1]) == "end_date"),
            None,
        )
        end_date_is_required = bool(end_date_info and int(end_date_info[3]))
        if "id" in columns and "duration_days" in columns and not end_date_is_required:
            return

        await connection.commit()
        await connection.execute("BEGIN IMMEDIATE")
        try:
            await connection.execute(
                "ALTER TABLE memberships RENAME TO memberships_duration_legacy"
            )
            await connection.execute(
                """
                CREATE TABLE memberships (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    full_name TEXT NOT NULL,
                    username TEXT,
                    start_date TEXT NOT NULL,
                    end_date TEXT,
                    duration_days INTEGER
                        CHECK (
                            duration_days IS NULL
                            OR duration_days BETWEEN 1 AND 3650
                        ),
                    status TEXT NOT NULL DEFAULT 'pending_join',
                    approved_at TEXT,
                    joined_at TEXT,
                    invite_link TEXT,
                    invite_chat_id INTEGER,
                    invite_expires_at TEXT,
                    removal_reason TEXT,
                    updated_at TEXT,
                    UNIQUE(user_id, invite_chat_id)
                )
                """
            )
            id_target = "id, " if "id" in columns else ""
            id_source = "id, " if "id" in columns else ""
            duration_source = "duration_days" if "duration_days" in columns else "NULL"
            await connection.execute(
                f"""
                INSERT INTO memberships (
                    {id_target}
                    user_id, full_name, username, start_date, end_date,
                    duration_days, status, approved_at, joined_at, invite_link,
                    invite_chat_id, invite_expires_at, removal_reason, updated_at
                )
                SELECT
                    {id_source}
                    user_id, full_name, username, start_date, end_date,
                    {duration_source}, status, approved_at, joined_at, invite_link,
                    invite_chat_id, invite_expires_at, removal_reason, updated_at
                FROM memberships_duration_legacy
                """
            )
            await connection.execute("DROP TABLE memberships_duration_legacy")
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def _migrate_telegram_groups_schema(
        self,
        connection: aiosqlite.Connection,
        default_membership_days: int,
    ) -> None:
        """Çoklu grup tablosunu yeni sütunlarla güvenli biçimde tamamlar."""
        columns = await self._column_names(connection, "telegram_groups")
        additions = {
            "bot_is_admin": "INTEGER NOT NULL DEFAULT 0",
            "can_invite_users": "INTEGER NOT NULL DEFAULT 0",
            "can_restrict_members": "INTEGER NOT NULL DEFAULT 0",
            "membership_mode": "TEXT NOT NULL DEFAULT 'fixed'",
            "default_membership_days": "INTEGER",
            "created_at": "TEXT",
            "updated_at": "TEXT",
        }
        for name, sql_type in additions.items():
            if name not in columns:
                await connection.execute(
                    f"ALTER TABLE telegram_groups ADD COLUMN {name} {sql_type}"
                )

        await connection.execute(
            """
            UPDATE telegram_groups
            SET created_at = COALESCE(created_at, CURRENT_TIMESTAMP),
                updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP),
                membership_mode = CASE
                    WHEN membership_mode IN ('unlimited', 'fixed', 'admin_select')
                    THEN membership_mode
                    ELSE 'fixed'
                END
            """
        )
        await connection.execute(
            """
            UPDATE telegram_groups
            SET default_membership_days = ?
            WHERE membership_mode = 'fixed'
              AND (
                  default_membership_days IS NULL
                  OR default_membership_days < 1
                  OR default_membership_days > ?
              )
            """,
            (default_membership_days, MAX_MEMBERSHIP_DAYS),
        )
        await connection.execute(
            """
            UPDATE telegram_groups
            SET default_membership_days = NULL
            WHERE membership_mode IN ('unlimited', 'admin_select')
            """
        )
        # `is_active` eski kurulumlarla şema uyumluluğu için kalır; yeni
        # onay akışı bütün kayıtlı grupları eşit kullanılabilir kabul eder.
        await connection.execute("UPDATE telegram_groups SET is_active = 0")
        await connection.execute("DROP INDEX IF EXISTS idx_telegram_groups_one_active")

    async def _migrate_raffle_schema(
        self,
        connection: aiosqlite.Connection,
    ) -> None:
        """Çekiliş tablolarını eski kurulumlarda veri kaybetmeden tamamlar."""
        raffle_columns = await self._column_names(connection, "raffles")
        raffle_additions = {
            "group_name": "TEXT",
            "winner_count": "INTEGER NOT NULL DEFAULT 1",
            "reserve_count": "INTEGER NOT NULL DEFAULT 0",
            "participant_count": "INTEGER NOT NULL DEFAULT 0",
            "allow_previous_winners": "INTEGER NOT NULL DEFAULT 1",
            "include_timed": "INTEGER NOT NULL DEFAULT 1",
            "include_unlimited": "INTEGER NOT NULL DEFAULT 1",
            "eligibility_filter": "TEXT NOT NULL DEFAULT 'valid'",
            "joined_after": "TEXT",
            "joined_before": "TEXT",
            "created_by": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "TEXT",
            "finished_at": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'draft'",
        }
        for name, sql_type in raffle_additions.items():
            if name not in raffle_columns:
                await connection.execute(
                    f"ALTER TABLE raffles ADD COLUMN {name} {sql_type}"
                )
        await connection.execute(
            """
            UPDATE raffles
            SET group_name = COALESCE(group_name, CAST(group_chat_id AS TEXT)),
                created_at = COALESCE(created_at, CURRENT_TIMESTAMP),
                status = COALESCE(status, 'draft'),
                eligibility_filter = COALESCE(eligibility_filter, 'valid')
            """
        )

        winner_columns = await self._column_names(connection, "raffle_winners")
        winner_additions = {
            "telegram_username": "TEXT",
            "full_name": "TEXT",
            "rank": "INTEGER NOT NULL DEFAULT 1",
            "is_reserve": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "TEXT",
        }
        for name, sql_type in winner_additions.items():
            if name not in winner_columns:
                await connection.execute(
                    f"ALTER TABLE raffle_winners ADD COLUMN {name} {sql_type}"
                )
        await connection.execute(
            """
            UPDATE raffle_winners
            SET full_name = COALESCE(full_name, CAST(user_id AS TEXT)),
                created_at = COALESCE(created_at, CURRENT_TIMESTAMP)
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
        provisional_end: datetime | None,
        invite_link: str,
        invite_chat_id: int,
        invite_expires_at: datetime,
        duration_days: int | None = None,
    ) -> None:
        """Onaylanan kullanıcı için katılım bekleyen üyelik kaydı oluşturur."""
        if duration_days is not None and not 1 <= duration_days <= MAX_MEMBERSHIP_DAYS:
            raise ValueError(f"Üyelik süresi 1-{MAX_MEMBERSHIP_DAYS} gün olmalıdır.")
        start_value = approved_at.isoformat()
        end_value = provisional_end.isoformat() if provisional_end else None
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                INSERT INTO memberships (
                    user_id, full_name, username, start_date, end_date,
                    duration_days, status, approved_at, joined_at, invite_link,
                    invite_chat_id, invite_expires_at, removal_reason, updated_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, 'pending_join', ?, NULL, ?, ?, ?, NULL, ?
                )
                ON CONFLICT(user_id, invite_chat_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = excluded.username,
                    start_date = excluded.start_date,
                    end_date = excluded.end_date,
                    duration_days = excluded.duration_days,
                    status = 'pending_join',
                    approved_at = excluded.approved_at,
                    joined_at = NULL,
                    invite_link = excluded.invite_link,
                    invite_chat_id = excluded.invite_chat_id,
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
                    duration_days,
                    start_value,
                    invite_link,
                    invite_chat_id,
                    invite_expires_at.isoformat(),
                    start_value,
                ),
            )
            await connection.commit()

    async def activate_membership(
        self,
        user_id: int,
        invite_chat_id: int,
        start_date: datetime,
        end_date: datetime | None,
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
                WHERE user_id = ?
                  AND invite_chat_id = ?
                  AND status = 'pending_join'
                """,
                (
                    start_date.isoformat(),
                    end_date.isoformat() if end_date else None,
                    start_date.isoformat(),
                    start_date.isoformat(),
                    user_id,
                    invite_chat_id,
                ),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def get_membership(
        self,
        user_id: int,
        invite_chat_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Kullanıcının belirli grup veya en son üyelik kaydını döndürür."""
        if invite_chat_id is not None:
            return await self._fetch_one(
                """
                SELECT *
                FROM memberships
                WHERE user_id = ? AND invite_chat_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (user_id, invite_chat_id),
            )
        return await self._fetch_one(
            """
            SELECT *
            FROM memberships
            WHERE user_id = ?
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (user_id,),
        )

    async def get_memberships_for_user(
        self,
        user_id: int,
        *,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Kullanıcının grup bazlı üyeliklerini döndürür."""
        if status is None:
            return await self._fetch_all(
                """
                SELECT *
                FROM memberships
                WHERE user_id = ?
                ORDER BY updated_at DESC, id DESC
                """,
                (user_id,),
            )
        return await self._fetch_all(
            """
            SELECT *
            FROM memberships
            WHERE user_id = ? AND status = ?
            ORDER BY updated_at DESC, id DESC
            """,
            (user_id, status),
        )

    async def get_active_members(self) -> list[dict[str, Any]]:
        """Aktif üyeleri bitiş tarihine göre sıralı döndürür."""
        return await self._fetch_all(
            """
            SELECT
                memberships.*,
                telegram_groups.title AS group_title
            FROM memberships
            LEFT JOIN telegram_groups
              ON telegram_groups.chat_id = memberships.invite_chat_id
            WHERE memberships.status = 'active'
            ORDER BY memberships.end_date IS NULL,
                     memberships.end_date ASC,
                     memberships.id ASC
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
                WHERE status = 'active'
                  AND end_date IS NOT NULL
                  AND end_date <= ?
                """,
                (timestamp,),
            )
            rows = [dict(row) for row in await cursor.fetchall()]
            if rows:
                membership_ids = [int(row["id"]) for row in rows]
                placeholders = ",".join("?" for _ in membership_ids)
                await connection.execute(
                    f"""
                    UPDATE memberships
                    SET status = 'expiring', updated_at = ?
                    WHERE id IN ({placeholders}) AND status = 'active'
                    """,
                    (timestamp, *membership_ids),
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
        *,
        invite_chat_id: int | None = None,
    ) -> None:
        """Üyelik durumunu ve isteğe bağlı çıkarma nedenini günceller."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            if invite_chat_id is None:
                await connection.execute(
                    """
                    UPDATE memberships
                    SET status = ?,
                        removal_reason = ?,
                        updated_at = ?
                    WHERE id = (
                        SELECT id
                        FROM memberships
                        WHERE user_id = ?
                        ORDER BY updated_at DESC, id DESC
                        LIMIT 1
                    )
                    """,
                    (status, reason, changed_at.isoformat(), user_id),
                )
            else:
                await connection.execute(
                    """
                    UPDATE memberships
                    SET status = ?,
                        removal_reason = ?,
                        updated_at = ?
                    WHERE user_id = ? AND invite_chat_id = ?
                    """,
                    (
                        status,
                        reason,
                        changed_at.isoformat(),
                        user_id,
                        invite_chat_id,
                    ),
                )
            await connection.commit()

    async def set_membership_status_by_id(
        self,
        membership_id: int,
        status: str,
        changed_at: datetime,
        reason: str | None = None,
    ) -> None:
        """Job tarafından sahiplenilmiş tek üyelik satırını günceller."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            await connection.execute(
                """
                UPDATE memberships
                SET status = ?, removal_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, reason, changed_at.isoformat(), membership_id),
            )
            await connection.commit()

    async def extend_membership(
        self,
        user_id: int,
        days: int,
        now: datetime,
        invite_chat_id: int | None = None,
    ) -> datetime | None:
        """Aktif üyeliği belirtilen gün kadar uzatır."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            if invite_chat_id is None:
                cursor = await connection.execute(
                    """
                    SELECT id, end_date
                    FROM memberships
                    WHERE user_id = ? AND status = 'active'
                    ORDER BY id ASC
                    """,
                    (user_id,),
                )
            else:
                cursor = await connection.execute(
                    """
                    SELECT id, end_date
                    FROM memberships
                    WHERE user_id = ?
                      AND invite_chat_id = ?
                      AND status = 'active'
                    """,
                    (user_id, invite_chat_id),
                )
            rows = await cursor.fetchall()
            if len(rows) != 1:
                await connection.rollback()
                return None

            row = rows[0]
            if row["end_date"] is None:
                await connection.rollback()
                return None
            current_end = datetime.fromisoformat(str(row["end_date"]))
            base_date = max(current_end, now)
            new_end = base_date + timedelta(days=days)
            await connection.execute(
                """
                UPDATE memberships
                SET end_date = ?, updated_at = ?
                WHERE id = ? AND status = 'active'
                """,
                (new_end.isoformat(), now.isoformat(), int(row["id"])),
            )
            await connection.commit()
            return new_end

    async def count_telegram_groups(self) -> int:
        """Kayıtlı Telegram grubu sayısını döndürür."""
        row = await self._fetch_one("SELECT COUNT(*) AS count FROM telegram_groups", ())
        return int(row["count"]) if row is not None else 0

    async def list_telegram_groups(self) -> list[dict[str, Any]]:
        """Kayıtlı grupları yönetici panelindeki sıra numarasıyla döndürür."""
        return await self._fetch_all(
            """
            SELECT *
            FROM telegram_groups
            ORDER BY id ASC
            """
        )

    async def list_telegram_groups_page(
        self,
        *,
        offset: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Kayıtlı grupların bir sayfasını kararlı ID sırasıyla döndürür."""
        return await self._fetch_all(
            """
            SELECT *
            FROM telegram_groups
            ORDER BY id ASC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        )

    async def get_telegram_group_by_id(
        self,
        group_id: int,
    ) -> dict[str, Any] | None:
        """Bir grubu kısa callback veritabanı kimliğiyle döndürür."""
        return await self._fetch_one(
            """
            SELECT *
            FROM telegram_groups
            WHERE id = ?
            """,
            (group_id,),
        )

    async def get_telegram_group_by_chat_id(
        self,
        chat_id: int,
    ) -> dict[str, Any] | None:
        """Bir grubu Telegram sohbet kimliğiyle döndürür."""
        return await self._fetch_one(
            "SELECT * FROM telegram_groups WHERE chat_id = ?",
            (chat_id,),
        )

    async def resolve_telegram_group(
        self,
        selector: int,
    ) -> dict[str, Any] | None:
        """Pozitif sıra numarası veya negatif chat ID ile grup bulur."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            row = await self._resolve_telegram_group(connection, selector)
            return dict(row) if row is not None else None

    @staticmethod
    async def _resolve_telegram_group(
        connection: aiosqlite.Connection,
        selector: int,
    ) -> aiosqlite.Row | None:
        """Açık bağlantı içinde grup seçicisini çözümler."""
        if selector > 0:
            cursor = await connection.execute(
                """
                SELECT *
                FROM telegram_groups
                ORDER BY id ASC
                LIMIT 1 OFFSET ?
                """,
                (selector - 1,),
            )
        else:
            cursor = await connection.execute(
                "SELECT * FROM telegram_groups WHERE chat_id = ?",
                (selector,),
            )
        return await cursor.fetchone()

    async def upsert_telegram_group(
        self,
        *,
        chat_id: int,
        title: str,
        chat_type: str,
        bot_is_admin: bool,
        can_invite_users: bool,
        can_restrict_members: bool,
        changed_at: datetime,
        membership_mode: str = "fixed",
        default_membership_days: int | None = DEFAULT_MEMBERSHIP_DAYS,
    ) -> dict[str, Any]:
        """Grubu etkin/pasif ayrımı yapmadan ekler veya günceller."""
        self._validate_group_duration_policy(
            membership_mode,
            default_membership_days,
        )
        timestamp = changed_at.isoformat()
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                """
                INSERT INTO telegram_groups (
                    chat_id, title, chat_type, is_active,
                    bot_is_admin, can_invite_users, can_restrict_members,
                    membership_mode, default_membership_days,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title = excluded.title,
                    chat_type = excluded.chat_type,
                    is_active = 0,
                    bot_is_admin = excluded.bot_is_admin,
                    can_invite_users = excluded.can_invite_users,
                    can_restrict_members = excluded.can_restrict_members,
                    membership_mode = excluded.membership_mode,
                    default_membership_days = excluded.default_membership_days,
                    updated_at = excluded.updated_at
                """,
                (
                    chat_id,
                    title,
                    chat_type,
                    0,
                    int(bot_is_admin),
                    int(can_invite_users),
                    int(can_restrict_members),
                    membership_mode,
                    default_membership_days,
                    timestamp,
                    timestamp,
                ),
            )
            cursor = await connection.execute(
                "SELECT * FROM telegram_groups WHERE chat_id = ?",
                (chat_id,),
            )
            row = await cursor.fetchone()
            await connection.commit()
            if row is None:
                raise RuntimeError("Kaydedilen Telegram grubu yeniden okunamadı.")
            return dict(row)

    @staticmethod
    def _validate_group_duration_policy(
        membership_mode: str,
        default_membership_days: int | None,
    ) -> None:
        """Grup üyelik politikasının tutarlı olduğunu doğrular."""
        if membership_mode not in MEMBERSHIP_MODES:
            raise ValueError("Geçersiz grup üyelik modu.")
        if membership_mode == "fixed":
            if (
                default_membership_days is None
                or not 1 <= default_membership_days <= MAX_MEMBERSHIP_DAYS
            ):
                raise ValueError(
                    f"Sabit grup üyelik süresi 1-{MAX_MEMBERSHIP_DAYS} gün olmalıdır."
                )
        elif default_membership_days is not None:
            raise ValueError(
                "Süresiz veya yönetici seçimli modda varsayılan gün olmamalıdır."
            )

    async def set_telegram_group_duration(
        self,
        *,
        chat_id: int,
        membership_mode: str,
        default_membership_days: int | None,
        changed_at: datetime,
    ) -> dict[str, Any] | None:
        """Bir grubun süre politikasını transaction içinde günceller."""
        self._validate_group_duration_policy(
            membership_mode,
            default_membership_days,
        )
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                UPDATE telegram_groups
                SET membership_mode = ?,
                    default_membership_days = ?,
                    updated_at = ?
                WHERE chat_id = ?
                """,
                (
                    membership_mode,
                    default_membership_days,
                    changed_at.isoformat(),
                    chat_id,
                ),
            )
            if cursor.rowcount != 1:
                await connection.rollback()
                return None
            result_cursor = await connection.execute(
                "SELECT * FROM telegram_groups WHERE chat_id = ?",
                (chat_id,),
            )
            row = await result_cursor.fetchone()
            await connection.commit()
            return dict(row) if row is not None else None

    async def update_telegram_group_access(
        self,
        *,
        chat_id: int,
        bot_is_admin: bool,
        can_invite_users: bool,
        can_restrict_members: bool,
        changed_at: datetime,
        title: str | None = None,
        chat_type: str | None = None,
    ) -> bool:
        """Grubun canlı erişim/yetki bilgisini ve varsa başlığını günceller."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE telegram_groups
                SET bot_is_admin = ?,
                    can_invite_users = ?,
                    can_restrict_members = ?,
                    title = COALESCE(?, title),
                    chat_type = COALESCE(?, chat_type),
                    updated_at = ?
                WHERE chat_id = ?
                """,
                (
                    int(bot_is_admin),
                    int(can_invite_users),
                    int(can_restrict_members),
                    title,
                    chat_type,
                    changed_at.isoformat(),
                    chat_id,
                ),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def remove_telegram_group(
        self,
        selector: int,
        changed_at: datetime,
    ) -> dict[str, Any] | None:
        """Grubu geçmiş üyelik ve davet satırlarına dokunmadan siler."""
        del changed_at
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            row = await self._resolve_telegram_group(connection, selector)
            if row is None:
                await connection.rollback()
                return None

            removed = dict(row)
            await connection.execute(
                "DELETE FROM telegram_groups WHERE id = ?",
                (int(row["id"]),),
            )
            await connection.commit()
            return removed

    async def backfill_missing_invite_chat_id(self, chat_id: int) -> int:
        """Eski üyelikleri yalnızca bilinen eski hedef grup kimliğiyle tamamlar."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE memberships
                SET invite_chat_id = ?
                WHERE invite_chat_id IS NULL
                """,
                (chat_id,),
            )
            await connection.commit()
            return cursor.rowcount

    async def create_raffle(
        self,
        *,
        title: str,
        group_chat_id: int,
        group_name: str,
        winner_count: int,
        reserve_count: int,
        allow_previous_winners: bool,
        include_timed: bool,
        include_unlimited: bool,
        eligibility_filter: str,
        joined_after: datetime | None,
        joined_before: datetime | None,
        created_by: int,
        created_at: datetime,
    ) -> dict[str, Any]:
        """Doğrulanmış sihirbaz ayarlarıyla draft çekiliş oluşturur."""
        if not title.strip():
            raise ValueError("Çekiliş adı boş olamaz.")
        if winner_count < 1 or reserve_count < 0:
            raise ValueError("Kazanan ve yedek sayıları geçersiz.")
        if not include_timed and not include_unlimited:
            raise ValueError("En az bir üyelik türü seçilmelidir.")
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            group_cursor = await connection.execute(
                "SELECT id FROM telegram_groups WHERE chat_id = ?",
                (group_chat_id,),
            )
            if await group_cursor.fetchone() is None:
                await connection.rollback()
                raise ValueError("Seçilen grup artık kayıtlı değil.")
            cursor = await connection.execute(
                """
                INSERT INTO raffles (
                    title, group_chat_id, group_name, winner_count,
                    reserve_count, participant_count,
                    allow_previous_winners, include_timed,
                    include_unlimited, eligibility_filter,
                    joined_after, joined_before, created_by,
                    created_at, finished_at, status
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'draft')
                """,
                (
                    title.strip(),
                    group_chat_id,
                    group_name,
                    winner_count,
                    reserve_count,
                    int(allow_previous_winners),
                    int(include_timed),
                    int(include_unlimited),
                    eligibility_filter,
                    joined_after.isoformat() if joined_after else None,
                    joined_before.isoformat() if joined_before else None,
                    created_by,
                    created_at.isoformat(),
                ),
            )
            raffle_id = int(cursor.lastrowid)
            result_cursor = await connection.execute(
                "SELECT * FROM raffles WHERE id = ?",
                (raffle_id,),
            )
            row = await result_cursor.fetchone()
            await connection.commit()
            if row is None:
                raise RuntimeError("Oluşturulan çekiliş yeniden okunamadı.")
            return dict(row)

    async def get_raffle(self, raffle_id: int) -> dict[str, Any] | None:
        """Çekiliş ayar ve durumunu kimliğiyle döndürür."""
        return await self._fetch_one(
            "SELECT * FROM raffles WHERE id = ?",
            (raffle_id,),
        )

    async def list_raffles(self, limit: int = 20) -> list[dict[str, Any]]:
        """En yeni çekilişleri durumlarıyla listeler."""
        return await self._fetch_all(
            """
            SELECT *
            FROM raffles
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )

    async def get_raffle_winners(
        self,
        raffle_id: int,
    ) -> list[dict[str, Any]]:
        """Kazanan ve yedekleri kendi sıralarıyla döndürür."""
        return await self._fetch_all(
            """
            SELECT *
            FROM raffle_winners
            WHERE raffle_id = ?
            ORDER BY is_reserve ASC, rank ASC
            """,
            (raffle_id,),
        )

    @staticmethod
    async def _raffle_candidates(
        connection: aiosqlite.Connection,
        raffle: dict[str, Any],
        now: datetime,
    ) -> list[dict[str, Any]]:
        """Tek bağlantı snapshot'ında uygun kayıtlı üyeleri üretir."""
        conditions = [
            "memberships.invite_chat_id = ?",
            "memberships.status = 'active'",
            "(memberships.end_date IS NULL OR memberships.end_date > ?)",
        ]
        parameters: list[Any] = [
            int(raffle["group_chat_id"]),
            now.isoformat(),
        ]
        include_timed = bool(raffle["include_timed"])
        include_unlimited = bool(raffle["include_unlimited"])
        if include_timed and not include_unlimited:
            conditions.append("memberships.end_date IS NOT NULL")
        elif include_unlimited and not include_timed:
            conditions.append("memberships.end_date IS NULL")
        elif not include_timed and not include_unlimited:
            return []

        joined_expression = "COALESCE(memberships.joined_at, memberships.start_date)"
        if raffle.get("joined_after"):
            conditions.append(f"{joined_expression} >= ?")
            parameters.append(str(raffle["joined_after"]))
        if raffle.get("joined_before"):
            conditions.append(f"{joined_expression} < ?")
            parameters.append(str(raffle["joined_before"]))
        if not bool(raffle["allow_previous_winners"]):
            conditions.append(
                """
                NOT EXISTS (
                    SELECT 1
                    FROM raffle_winners previous_winner
                    JOIN raffles previous_raffle
                      ON previous_raffle.id = previous_winner.raffle_id
                    WHERE previous_winner.user_id = memberships.user_id
                      AND previous_winner.is_reserve = 0
                      AND previous_raffle.status IN ('finished', 'deleted')
                )
                """
            )

        cursor = await connection.execute(
            f"""
            SELECT
                memberships.user_id,
                memberships.username AS telegram_username,
                memberships.full_name
            FROM memberships
            WHERE {" AND ".join(conditions)}
            ORDER BY memberships.user_id ASC
            """,
            tuple(parameters),
        )
        return [dict(row) for row in await cursor.fetchall()]

    async def count_raffle_candidates(
        self,
        raffle_id: int,
        now: datetime,
    ) -> int | None:
        """Draft veya bitmiş çekiliş ayarları için güncel aday sayısını döndürür."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            cursor = await connection.execute(
                "SELECT * FROM raffles WHERE id = ?",
                (raffle_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            candidates = await self._raffle_candidates(
                connection,
                dict(row),
                now,
            )
            return len(candidates)

    async def execute_raffle(
        self,
        raffle_id: int,
        *,
        finished_at: datetime,
        random_source: SystemRandom | None = None,
    ) -> dict[str, Any]:
        """Çekilişi tek transaction içinde bir kez çalıştırıp sonuçları kaydeder."""
        generator = random_source or SystemRandom()
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = await connection.execute(
                    "SELECT * FROM raffles WHERE id = ?",
                    (raffle_id,),
                )
                row = await cursor.fetchone()
                if row is None:
                    await connection.rollback()
                    return {"status": "not_found"}
                raffle = dict(row)
                if raffle["status"] != "draft":
                    await connection.rollback()
                    return {
                        "status": "not_runnable",
                        "raffle": raffle,
                    }
                claim_cursor = await connection.execute(
                    """
                    UPDATE raffles
                    SET status = 'running'
                    WHERE id = ? AND status = 'draft'
                    """,
                    (raffle_id,),
                )
                if claim_cursor.rowcount != 1:
                    await connection.rollback()
                    return {"status": "not_runnable", "raffle": raffle}

                candidates = await self._raffle_candidates(
                    connection,
                    raffle,
                    finished_at,
                )
                participant_count = len(candidates)
                if participant_count == 0:
                    await connection.execute(
                        """
                        UPDATE raffles
                        SET status = 'cancelled', participant_count = 0
                        WHERE id = ? AND status = 'running'
                        """,
                        (raffle_id,),
                    )
                    await connection.commit()
                    return {
                        "status": "no_participants",
                        "raffle": {**raffle, "status": "cancelled"},
                        "participant_count": 0,
                    }

                requested_count = int(raffle["winner_count"]) + int(
                    raffle["reserve_count"]
                )
                selected = generator.sample(
                    candidates,
                    min(requested_count, participant_count),
                )
                actual_winner_count = min(
                    int(raffle["winner_count"]),
                    len(selected),
                )
                winner_rows = selected[:actual_winner_count]
                reserve_rows = selected[
                    actual_winner_count : actual_winner_count
                    + int(raffle["reserve_count"])
                ]
                for is_reserve, selected_rows in (
                    (False, winner_rows),
                    (True, reserve_rows),
                ):
                    for rank, member in enumerate(selected_rows, start=1):
                        await connection.execute(
                            """
                            INSERT INTO raffle_winners (
                                raffle_id, user_id, telegram_username,
                                full_name, rank, is_reserve, created_at
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                raffle_id,
                                int(member["user_id"]),
                                member.get("telegram_username"),
                                str(member["full_name"]),
                                rank,
                                int(is_reserve),
                                finished_at.isoformat(),
                            ),
                        )
                await connection.execute(
                    """
                    UPDATE raffles
                    SET status = 'finished',
                        participant_count = ?,
                        finished_at = ?
                    WHERE id = ? AND status = 'running'
                    """,
                    (
                        participant_count,
                        finished_at.isoformat(),
                        raffle_id,
                    ),
                )
                await connection.commit()
                raffle["status"] = "finished"
                raffle["participant_count"] = participant_count
                raffle["finished_at"] = finished_at.isoformat()
                return {
                    "status": "finished",
                    "raffle": raffle,
                    "participant_count": participant_count,
                    "winners": winner_rows,
                    "reserves": reserve_rows,
                }
            except Exception:
                await connection.rollback()
                raise

    async def cancel_raffle(self, raffle_id: int) -> bool:
        """Yalnızca draft çekilişi geçmişi koruyarak iptal eder."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE raffles
                SET status = 'cancelled'
                WHERE id = ? AND status = 'draft'
                """,
                (raffle_id,),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def soft_delete_raffle(self, raffle_id: int) -> bool:
        """Çekilişi ve kazanan geçmişini fiziksel olarak silmeden gizler."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            cursor = await connection.execute(
                """
                UPDATE raffles
                SET status = 'deleted'
                WHERE id = ?
                  AND status IN ('draft', 'finished', 'cancelled')
                """,
                (raffle_id,),
            )
            await connection.commit()
            return cursor.rowcount == 1

    async def clone_raffle(
        self,
        raffle_id: int,
        *,
        created_by: int,
        created_at: datetime,
    ) -> dict[str, Any] | None:
        """Eski çekiliş ayarlarını yeni ve bağımsız draft kayda kopyalar."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                """
                SELECT raffles.*
                FROM raffles
                JOIN telegram_groups
                  ON telegram_groups.chat_id = raffles.group_chat_id
                WHERE raffles.id = ?
                """,
                (raffle_id,),
            )
            source = await cursor.fetchone()
            if source is None:
                await connection.rollback()
                return None
            source_row = dict(source)
            insert_cursor = await connection.execute(
                """
                INSERT INTO raffles (
                    title, group_chat_id, group_name, winner_count,
                    reserve_count, participant_count,
                    allow_previous_winners, include_timed,
                    include_unlimited, eligibility_filter,
                    joined_after, joined_before, created_by,
                    created_at, finished_at, status
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'draft')
                """,
                (
                    source_row["title"],
                    source_row["group_chat_id"],
                    source_row["group_name"],
                    source_row["winner_count"],
                    source_row["reserve_count"],
                    source_row["allow_previous_winners"],
                    source_row["include_timed"],
                    source_row["include_unlimited"],
                    source_row["eligibility_filter"],
                    source_row["joined_after"],
                    source_row["joined_before"],
                    created_by,
                    created_at.isoformat(),
                ),
            )
            new_id = int(insert_cursor.lastrowid)
            result_cursor = await connection.execute(
                "SELECT * FROM raffles WHERE id = ?",
                (new_id,),
            )
            row = await result_cursor.fetchone()
            await connection.commit()
            return dict(row) if row is not None else None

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

    async def _fetch_all(
        self,
        query: str,
        parameters: tuple[Any, ...] = (),
    ) -> list[dict[str, Any]]:
        """Çok satırlı sorguyu sözlük listesi olarak döndürür."""
        async with aiosqlite.connect(self._path, timeout=10.0) as connection:
            connection.row_factory = aiosqlite.Row
            cursor = await connection.execute(query, parameters)
            return [dict(row) for row in await cursor.fetchall()]
