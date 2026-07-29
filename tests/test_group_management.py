"""Çoklu Telegram grubu yönetici komutlarının testleri."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from config import Settings
from database import Database
from group_management import (
    DEPRECATED_ACTIVE_GROUP_MESSAGE,
    SETGROUP_PRIVATE_MESSAGE,
    active_group_command,
    group_duration_command,
    groups_command,
    remove_group_command,
    set_group_command,
    use_group_command,
)

ADMIN_ID = 101
FIRST_GROUP_ID = -1001000000001
SECOND_GROUP_ID = -1001000000002


class GroupManagementCommandTests(unittest.IsolatedAsyncioTestCase):
    """Yönetici, Telegram yetkisi ve grup seçimi kurallarını doğrular."""

    async def asyncSetUp(self) -> None:
        """Gerçek SQLite ve taklit Telegram bağımlılıklarını hazırlar."""
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.database = Database(Path(self._temporary_directory.name) / "members.db")
        await self.database.initialize()
        self.settings = Settings(
            bot_token="123:test",
            admin_id=ADMIN_ID,
            target_group_id=None,
            membership_days=30,
            test_minutes=0,
            database_path=Path(self._temporary_directory.name) / "members.db",
            log_path=Path(self._temporary_directory.name) / "bot.log",
            healthcheck_path=Path(self._temporary_directory.name) / "health.json",
            timezone=ZoneInfo("Europe/Istanbul"),
            expiration_check_seconds=20,
            healthcheck_interval_seconds=30,
        )

        async def get_chat(chat_id: int) -> SimpleNamespace:
            return SimpleNamespace(
                id=chat_id,
                title=("Birinci Grup" if chat_id == FIRST_GROUP_ID else "İkinci Grup"),
                type="supergroup",
            )

        self.bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id=909)),
            get_chat=AsyncMock(side_effect=get_chat),
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(
                    status="administrator",
                    can_invite_users=True,
                    can_restrict_members=True,
                )
            ),
        )

    async def asyncTearDown(self) -> None:
        """Geçici dosyaları temizler."""
        self._temporary_directory.cleanup()

    def _context(self, *args: str) -> SimpleNamespace:
        return SimpleNamespace(
            bot=self.bot,
            args=list(args),
            application=SimpleNamespace(
                bot_data={
                    "settings": self.settings,
                    "database": self.database,
                }
            ),
        )

    @staticmethod
    def _update(
        *,
        chat_id: int = FIRST_GROUP_ID,
        chat_type: str = "supergroup",
        user_id: int = ADMIN_ID,
        title: str = "Birinci Grup",
    ) -> SimpleNamespace:
        return SimpleNamespace(
            effective_user=SimpleNamespace(id=user_id),
            effective_chat=SimpleNamespace(
                id=chat_id,
                type=chat_type,
                title=title,
            ),
            message=SimpleNamespace(reply_text=AsyncMock()),
        )

    async def test_first_group_is_saved_without_active_state(self) -> None:
        """İlk /setgroup kaydı diğer gruplarla eşit kullanılabilir olur."""
        update = self._update()

        await set_group_command(update, self._context())

        groups = await self.database.list_telegram_groups()
        self.assertEqual(groups[0]["chat_id"], FIRST_GROUP_ID)
        self.assertFalse(groups[0]["is_active"])
        self.assertEqual(groups[0]["membership_mode"], "fixed")
        self.assertEqual(groups[0]["default_membership_days"], 30)
        self.assertNotIn("aktif hedef", update.message.reply_text.await_args.args[0])

    async def test_duplicate_setgroup_updates_without_duplicate(self) -> None:
        """Aynı grup tekrar kaydedilince tek satır kalır ve adı güncellenir."""
        await set_group_command(self._update(), self._context())
        renamed = self._update(title="Yeni Grup Adı")
        self.bot.get_chat.return_value = SimpleNamespace(
            id=FIRST_GROUP_ID,
            title="Yeni Grup Adı",
            type="supergroup",
        )
        self.bot.get_chat.side_effect = None

        await set_group_command(renamed, self._context())

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["title"], "Yeni Grup Adı")
        self.assertIn("güncellendi", renamed.message.reply_text.await_args.args[0])

    async def test_second_group_is_also_available(self) -> None:
        """İkinci /setgroup kaydı pasif/aktif ayrımı olmadan eklenir."""
        await set_group_command(self._update(), self._context())
        second = self._update(
            chat_id=SECOND_GROUP_ID,
            title="İkinci Grup",
        )

        await set_group_command(second, self._context())

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(not bool(group["is_active"]) for group in groups))

    async def test_setgroup_active_option_shows_backward_compatibility_message(
        self,
    ) -> None:
        """`/setgroup aktif` kaydeder fakat eski aktif semantiğini uygulamaz."""
        await set_group_command(self._update(), self._context())
        second = self._update(
            chat_id=SECOND_GROUP_ID,
            title="İkinci Grup",
        )

        await set_group_command(second, self._context("aktif"))

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(not bool(group["is_active"]) for group in groups))
        self.assertIn(
            DEPRECATED_ACTIVE_GROUP_MESSAGE,
            second.message.reply_text.await_args.args[0],
        )

    async def test_groups_lists_all_permission_fields(self) -> None:
        """Liste komutu ad, kimlik ve üç ayrı canlı yetki alanını gösterir."""
        await set_group_command(self._update(), self._context())
        await set_group_command(
            self._update(chat_id=SECOND_GROUP_ID, title="İkinci Grup"),
            self._context(),
        )
        update = self._update(chat_type="private", chat_id=ADMIN_ID)

        await groups_command(update, self._context())

        text = update.message.reply_text.await_args.args[0]
        self.assertIn("1. Birinci Grup", text)
        self.assertIn("2. İkinci Grup", text)
        self.assertIn("Bot yönetici: Evet", text)
        self.assertIn("Davet izni: Evet", text)
        self.assertIn("Yasaklama izni: Evet", text)
        self.assertIn("Üyelik modu: Sabit", text)
        self.assertIn("Varsayılan süre: 30 gün", text)
        self.assertNotIn("AKTİF", text)

    async def test_setgroup_can_define_initial_duration_policy(self) -> None:
        """Yeni grup /setgroup argümanıyla güvenli politika alabilir."""
        update = self._update()

        await set_group_command(update, self._context("90"))

        group = (await self.database.list_telegram_groups())[0]
        self.assertEqual(group["membership_mode"], "fixed")
        self.assertEqual(group["default_membership_days"], 90)
        self.assertIn("90 gün", update.message.reply_text.await_args.args[0])

    async def test_groupduration_supports_all_policy_modes(self) -> None:
        """Unlimited, sabit gün ve admin_select ayarları kaydedilir."""
        await set_group_command(self._update(), self._context())
        for value, expected_mode, expected_days in (
            ("unlimited", "unlimited", None),
            ("30", "fixed", 30),
            ("admin_select", "admin_select", None),
        ):
            with self.subTest(value=value):
                update = self._update()
                await group_duration_command(update, self._context(value))
                group = await self.database.get_telegram_group_by_chat_id(
                    FIRST_GROUP_ID
                )
                self.assertEqual(group["membership_mode"], expected_mode)
                self.assertEqual(
                    group["default_membership_days"],
                    expected_days,
                )

    async def test_groupduration_private_explicit_chat_id(self) -> None:
        """Özel sohbette açık chat ID ile grup politikası güncellenir."""
        await set_group_command(self._update(), self._context())
        update = self._update(chat_id=ADMIN_ID, chat_type="private")

        await group_duration_command(
            update,
            self._context(str(FIRST_GROUP_ID), "30"),
        )

        group = await self.database.get_telegram_group_by_chat_id(FIRST_GROUP_ID)
        self.assertEqual(group["default_membership_days"], 30)
        self.assertIn("güncellendi", update.message.reply_text.await_args.args[0])

    async def test_setgroup_refresh_preserves_existing_duration_policy(self) -> None:
        """Yetki/ad yenilemesi önceden ayarlanan süre politikasını sıfırlamaz."""
        await set_group_command(self._update(), self._context())
        await group_duration_command(self._update(), self._context("admin_select"))

        await set_group_command(
            self._update(title="Yenilenen Grup"),
            self._context(),
        )

        group = await self.database.get_telegram_group_by_chat_id(FIRST_GROUP_ID)
        self.assertEqual(group["membership_mode"], "admin_select")
        self.assertIsNone(group["default_membership_days"])

    async def test_groupduration_rejects_unauthorized_and_invalid_days(self) -> None:
        """Yalnız ADMIN_ID politika değiştirebilir; sınırlar uygulanır."""
        await set_group_command(self._update(), self._context())
        unauthorized = self._update(user_id=999)
        await group_duration_command(unauthorized, self._context("unlimited"))
        unauthorized.message.reply_text.assert_awaited_once_with(
            "Bu komutu yalnızca yönetici kullanabilir."
        )

        for value in ("0", "-1", "3651"):
            with self.subTest(value=value):
                update = self._update()
                await group_duration_command(update, self._context(value))
                self.assertIn(
                    "1-3650",
                    update.message.reply_text.await_args.args[0],
                )
        group = await self.database.get_telegram_group_by_chat_id(FIRST_GROUP_ID)
        self.assertEqual(group["membership_mode"], "fixed")
        self.assertEqual(group["default_membership_days"], 30)

    async def test_usegroup_is_deprecated(self) -> None:
        """Eski /usegroup komutu yeni onay akışına yönlendirir."""
        await set_group_command(self._update(), self._context())
        await set_group_command(
            self._update(chat_id=SECOND_GROUP_ID, title="İkinci Grup"),
            self._context(),
        )
        update = self._update(chat_type="private", chat_id=ADMIN_ID)

        await use_group_command(update, self._context("2"))

        update.message.reply_text.assert_awaited_once_with(
            DEPRECATED_ACTIVE_GROUP_MESSAGE
        )

    async def test_setgroup_in_private_chat_uses_exact_message(self) -> None:
        """Özel sohbette /setgroup hedef grup yönlendirmesini verir."""
        update = self._update(chat_id=ADMIN_ID, chat_type="private")

        await set_group_command(update, self._context())

        update.message.reply_text.assert_awaited_once_with(SETGROUP_PRIVATE_MESSAGE)
        self.assertEqual(await self.database.count_telegram_groups(), 0)

    async def test_unauthorized_user_cannot_manage_groups(self) -> None:
        """Telegram grup yöneticisi olsa bile yapılandırılmış admin olmayanı reddeder."""
        update = self._update(user_id=999)

        await set_group_command(update, self._context())

        update.message.reply_text.assert_awaited_once_with(
            "Bu komutu yalnızca yönetici kullanabilir."
        )
        self.bot.get_me.assert_not_awaited()
        self.assertEqual(await self.database.count_telegram_groups(), 0)

    async def test_bot_must_be_group_administrator(self) -> None:
        """Bot yönetici değilse grup kaydı yapılmaz."""
        self.bot.get_chat_member.return_value = SimpleNamespace(status="member")
        update = self._update()

        await set_group_command(update, self._context())

        self.assertIn(
            "Bot bu grupta yönetici değil",
            update.message.reply_text.await_args.args[0],
        )
        self.assertEqual(await self.database.count_telegram_groups(), 0)

    async def test_invite_permission_is_required(self) -> None:
        """Davet yetkisi eksikse açık Türkçe hata verir."""
        self.bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator",
            can_invite_users=False,
            can_restrict_members=True,
        )
        update = self._update()

        await set_group_command(update, self._context())

        self.assertIn(
            "davet bağlantısı oluşturma yetkisi eksik",
            update.message.reply_text.await_args.args[0],
        )
        self.assertEqual(await self.database.count_telegram_groups(), 0)

    async def test_restrict_permission_is_required(self) -> None:
        """Üyelik bitiminde çıkarma için yasaklama yetkisini zorunlu tutar."""
        self.bot.get_chat_member.return_value = SimpleNamespace(
            status="administrator",
            can_invite_users=True,
            can_restrict_members=False,
        )
        update = self._update()

        await set_group_command(update, self._context())

        self.assertIn(
            "kullanıcı kaldırma/yasaklama yetkisi eksik",
            update.message.reply_text.await_args.args[0],
        )
        self.assertEqual(await self.database.count_telegram_groups(), 0)

    async def test_removegroup_keeps_other_registered_group(self) -> None:
        """Bir kayıt kaldırılınca diğer grup ve geçmiş odaklı mesaj korunur."""
        await set_group_command(self._update(), self._context())
        await set_group_command(
            self._update(chat_id=SECOND_GROUP_ID, title="İkinci Grup"),
            self._context(),
        )
        update = self._update(chat_type="private", chat_id=ADMIN_ID)

        await remove_group_command(update, self._context("1"))

        groups = await self.database.list_telegram_groups()
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["chat_id"], SECOND_GROUP_ID)
        self.assertIn(
            "eski üyelik ve davet geçmişi korundu",
            update.message.reply_text.await_args.args[0],
        )

    async def test_activegroup_is_deprecated(self) -> None:
        """Eski /activegroup komutu yeni onay akışını açıklar."""
        await set_group_command(self._update(), self._context())
        update = self._update(chat_type="private", chat_id=ADMIN_ID)

        await active_group_command(update, self._context())

        update.message.reply_text.assert_awaited_once_with(
            DEPRECATED_ACTIVE_GROUP_MESSAGE
        )


if __name__ == "__main__":
    unittest.main()
