"""Geriye uyumlu isteğe bağlı TARGET_GROUP_ID yapılandırma testleri."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from config import ConfigurationError, Settings


class SettingsTests(unittest.TestCase):
    """Eski hedef grubun isteğe bağlı fakat verildiyse geçerli olmasını doğrular."""

    @staticmethod
    def _base_environment() -> dict[str, str]:
        return {
            "BOT_TOKEN": "123:test",
            "ADMIN_ID": "101",
            "MEMBERSHIP_DAYS": "30",
        }

    def test_target_group_id_can_be_omitted(self) -> None:
        """Yeni kurulum yalnızca /setgroup ile başlayabilir."""
        with (
            patch.dict(os.environ, self._base_environment(), clear=True),
            patch("config.load_dotenv"),
        ):
            settings = Settings.from_env()

        self.assertIsNone(settings.target_group_id)

    def test_configured_target_group_id_must_be_valid(self) -> None:
        """Geriye uyumlu değer verilmişse hatalı tam sayı sessizce kabul edilmez."""
        environment = self._base_environment()
        environment["TARGET_GROUP_ID"] = "yanlis"
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("config.load_dotenv"),
            self.assertRaisesRegex(
                ConfigurationError,
                "TARGET_GROUP_ID geçerli bir tam sayı",
            ),
        ):
            Settings.from_env()

    def test_membership_days_has_safe_upper_bound(self) -> None:
        """Migration varsayılanı 3650 günden büyük olamaz."""
        environment = self._base_environment()
        environment["MEMBERSHIP_DAYS"] = "3651"
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("config.load_dotenv"),
            self.assertRaisesRegex(
                ConfigurationError,
                "MEMBERSHIP_DAYS en fazla 3650",
            ),
        ):
            Settings.from_env()


if __name__ == "__main__":
    unittest.main()
