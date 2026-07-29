"""Uygulama yapılandırmasını ortam değişkenlerinden yükler."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"


class ConfigurationError(ValueError):
    """Eksik veya geçersiz yapılandırma değerini bildirir."""


def _read_int(
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    nonzero: bool = False,
) -> int:
    """Bir ortam değişkenini doğrulanmış tam sayı olarak döndürür."""
    raw_value = os.getenv(name, "").strip()
    if not raw_value:
        raise ConfigurationError(f"{name} .env dosyasında tanımlanmalıdır.")

    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} geçerli bir tam sayı olmalıdır.") from exc

    if minimum is not None and value < minimum:
        raise ConfigurationError(f"{name} en az {minimum} olmalıdır.")
    if maximum is not None and value > maximum:
        raise ConfigurationError(f"{name} en fazla {maximum} olmalıdır.")
    if nonzero and value == 0:
        raise ConfigurationError(f"{name} sıfır olamaz.")
    return value


def _read_path(name: str, default: str) -> Path:
    """Ortam değişkenindeki taşınabilir dosya yolunu çözümler."""
    raw_value = os.getenv(name, default).strip()
    if not raw_value:
        raise ConfigurationError(f"{name} boş olamaz.")
    path = Path(raw_value).expanduser()
    return path if path.is_absolute() else BASE_DIR / path


@dataclass(frozen=True, slots=True)
class Settings:
    """Botun doğrulanmış çalışma ayarlarını taşır."""

    bot_token: str
    admin_id: int
    target_group_id: int | None
    membership_days: int
    test_minutes: int
    database_path: Path
    log_path: Path
    healthcheck_path: Path
    timezone: ZoneInfo
    expiration_check_seconds: int
    healthcheck_interval_seconds: int

    @classmethod
    def from_env(cls) -> Settings:
        """Ayarları proje kökündeki `.env` dosyasından yükler."""
        load_dotenv(ENV_FILE)

        bot_token = os.getenv("BOT_TOKEN", "").strip()
        if not bot_token:
            raise ConfigurationError("BOT_TOKEN .env dosyasında tanımlanmalıdır.")

        membership_days = _read_int(
            "MEMBERSHIP_DAYS",
            minimum=1,
            maximum=3650,
        )
        test_minutes_raw = os.getenv("TEST_MINUTES", "0").strip()
        try:
            test_minutes = int(test_minutes_raw)
        except ValueError as exc:
            raise ConfigurationError(
                "TEST_MINUTES geçerli bir tam sayı olmalıdır."
            ) from exc
        if test_minutes < 0:
            raise ConfigurationError("TEST_MINUTES negatif olamaz.")

        check_interval_raw = os.getenv(
            "EXPIRATION_CHECK_SECONDS",
            "20",
        ).strip()
        try:
            check_interval = int(check_interval_raw)
        except ValueError as exc:
            raise ConfigurationError(
                "EXPIRATION_CHECK_SECONDS geçerli bir tam sayı olmalıdır."
            ) from exc
        if check_interval < 5:
            raise ConfigurationError("EXPIRATION_CHECK_SECONDS en az 5 olmalıdır.")

        health_interval_raw = os.getenv(
            "HEALTHCHECK_INTERVAL_SECONDS",
            "30",
        ).strip()
        try:
            health_interval = int(health_interval_raw)
        except ValueError as exc:
            raise ConfigurationError(
                "HEALTHCHECK_INTERVAL_SECONDS geçerli bir tam sayı olmalıdır."
            ) from exc
        if health_interval < 10:
            raise ConfigurationError("HEALTHCHECK_INTERVAL_SECONDS en az 10 olmalıdır.")

        timezone_name = os.getenv("TIMEZONE", "Europe/Istanbul").strip()
        try:
            timezone_info = ZoneInfo(timezone_name)
        except Exception as exc:
            raise ConfigurationError(f"TIMEZONE geçersiz: {timezone_name}") from exc

        target_group_id_raw = os.getenv("TARGET_GROUP_ID", "").strip()
        target_group_id: int | None = None
        if target_group_id_raw:
            try:
                target_group_id = int(target_group_id_raw)
            except ValueError as exc:
                raise ConfigurationError(
                    "TARGET_GROUP_ID geçerli bir tam sayı olmalıdır."
                ) from exc
            if target_group_id == 0:
                raise ConfigurationError("TARGET_GROUP_ID sıfır olamaz.")

        return cls(
            bot_token=bot_token,
            admin_id=_read_int("ADMIN_ID", minimum=1),
            target_group_id=target_group_id,
            membership_days=membership_days,
            test_minutes=test_minutes,
            database_path=_read_path("DATABASE_PATH", "data/members.db"),
            log_path=_read_path("LOG_PATH", "logs/bot.log"),
            healthcheck_path=_read_path(
                "HEALTHCHECK_PATH",
                "data/health.json",
            ),
            timezone=timezone_info,
            expiration_check_seconds=check_interval,
            healthcheck_interval_seconds=health_interval,
        )

    def membership_duration_text(self) -> str:
        """Yapılandırılmış üyelik süresini Türkçe döndürür."""
        if self.test_minutes > 0:
            return f"{self.test_minutes} dakika"
        return f"{self.membership_days} gün"
