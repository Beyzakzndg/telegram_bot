"""Docker için dosya tabanlı bot canlılık kontrolü."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv


def main() -> int:
    """Healthcheck dosyasının güncel ve sağlıklı olduğunu doğrular."""
    load_dotenv()
    health_path = Path(os.getenv("HEALTHCHECK_PATH", "data/health.json"))
    maximum_age_raw = os.getenv("HEALTHCHECK_MAX_AGE_SECONDS", "120")
    try:
        maximum_age = int(maximum_age_raw)
        payload = json.loads(health_path.read_text(encoding="utf-8"))
        updated_at = datetime.fromisoformat(str(payload["updated_at"]))
        age_seconds = (
            datetime.now(timezone.utc) - updated_at.astimezone(timezone.utc)
        ).total_seconds()
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        print(f"Healthcheck okunamadı: {exc}", file=sys.stderr)
        return 1

    if payload.get("status") != "healthy":
        print(
            f"Bot sağlıklı değil: {payload.get('status', 'bilinmiyor')}",
            file=sys.stderr,
        )
        return 1
    if age_seconds > maximum_age:
        print(
            f"Healthcheck güncel değil: {int(age_seconds)} saniye",
            file=sys.stderr,
        )
        return 1
    print("Bot sağlıklı.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
