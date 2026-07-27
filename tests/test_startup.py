"""Başlangıç doğrulaması hata ayrımı testleri."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError

from startup import StartupValidationError, validate_startup
from utils import LOGGER_NAME


class StartupValidationTests(unittest.IsolatedAsyncioTestCase):
    """Hedef grup toleransının diğer başlangıç hatalarını gizlemediğini doğrular."""

    def setUp(self) -> None:
        """Her test için en küçük başlangıç bağımlılıklarını hazırlar."""
        self.bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id=987654321)),
            get_chat_member=AsyncMock(),
        )
        self.settings = SimpleNamespace(target_group_id=-1001234567890)
        self.database = SimpleNamespace(initialize=AsyncMock())

    async def test_unreachable_target_group_logs_warning_and_continues(self) -> None:
        """Chat not found ve erişim engeli polling başlangıcını durdurmaz."""
        for error in (
            BadRequest("Chat not found"),
            Forbidden("Bot is not a member of the group chat"),
        ):
            with self.subTest(error=type(error).__name__):
                self.bot.get_chat_member.side_effect = error

                with self.assertLogs(LOGGER_NAME, level="WARNING") as logs:
                    await validate_startup(
                        self.bot,
                        self.settings,
                        self.database,
                    )

                self.assertIn("polling devam edecek", logs.output[0])
                self.assertIn(
                    str(self.settings.target_group_id),
                    logs.output[0],
                )

    async def test_strict_validation_can_be_restored_with_single_switch(self) -> None:
        """Geçici anahtar kapatıldığında erişilemeyen grup yeniden ölümcüldür."""
        self.bot.get_chat_member.side_effect = BadRequest("Chat not found")

        with (
            patch("startup.ALLOW_UNREACHABLE_TARGET_GROUP", False),
            self.assertRaisesRegex(
                StartupValidationError,
                "Bot hedef gruba erişemiyor",
            ),
        ):
            await validate_startup(
                self.bot,
                self.settings,
                self.database,
            )

    async def test_invalid_token_remains_fatal(self) -> None:
        """Geçersiz bot tokenı başlangıcı durdurmaya devam eder."""
        self.bot.get_me.side_effect = InvalidToken("Invalid token")

        with self.assertRaisesRegex(
            StartupValidationError,
            "BOT_TOKEN geçersiz",
        ):
            await validate_startup(
                self.bot,
                self.settings,
                self.database,
            )

        self.bot.get_chat_member.assert_not_awaited()

    async def test_api_connection_failure_remains_fatal(self) -> None:
        """Telegram bağlantı hataları grup toleransına dahil edilmez."""
        self.bot.get_chat_member.side_effect = NetworkError("Timed out")

        with self.assertRaisesRegex(
            StartupValidationError,
            "Telegram API'ye bağlanılamadı",
        ):
            await validate_startup(
                self.bot,
                self.settings,
                self.database,
            )


if __name__ == "__main__":
    unittest.main()
