"""Telegram komut işleyicisi testleri."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from handlers import groupid_command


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
            "Grup adı: Test Grubu\n"
            "Chat ID: -123456789\n"
            "Tür: group"
        )

    async def test_supergroup_information_is_returned(self) -> None:
        """Süper grup bilgilerini negatif chat ID ile döndürür."""
        reply_text = await self._run_command(
            chat_type="supergroup",
            chat_id=-1001234567890,
            title="İKİKAFABİKONU EĞİTİM",
        )

        reply_text.assert_awaited_once_with(
            "Grup adı: İKİKAFABİKONU EĞİTİM\n"
            "Chat ID: -1001234567890\n"
            "Tür: supergroup"
        )

    async def test_private_chat_receives_group_only_message(self) -> None:
        """Özel sohbette kullanıcıyı grup içinde komut vermeye yönlendirir."""
        reply_text = await self._run_command(
            chat_type="private",
            chat_id=123456789,
            title=None,
        )

        reply_text.assert_awaited_once_with(
            "Bu komutu grup içinde kullanmalısınız."
        )


if __name__ == "__main__":
    unittest.main()
