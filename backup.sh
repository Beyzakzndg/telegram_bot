#!/usr/bin/env bash

set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${PROJECT_DIR}"

mkdir -p backups

TIMESTAMP="$(date -u +'%Y%m%d_%H%M%S_UTC')"
BACKUP_NAME="members_${TIMESTAMP}.db"
HOST_BACKUP_PATH="${PROJECT_DIR}/backups/${BACKUP_NAME}"

if [[ ! -f data/members.db ]]; then
    echo "HATA: data/members.db bulunamadı." >&2
    exit 1
fi

if command -v docker >/dev/null 2>&1 \
    && docker compose ps --status running --services 2>/dev/null \
        | grep -qx "bot"; then
    echo "Çalışan container üzerinden tutarlı SQLite yedeği alınıyor..."
    docker compose exec -T bot python - "${BACKUP_NAME}" <<'PYTHON'
import sqlite3
import sys
from pathlib import Path

source = Path("/app/data/members.db")
destination = Path("/app/backups") / sys.argv[1]
with sqlite3.connect(source) as source_connection:
    with sqlite3.connect(destination) as destination_connection:
        source_connection.backup(destination_connection)
PYTHON
elif command -v python3 >/dev/null 2>&1 \
    || command -v python >/dev/null 2>&1; then
    echo "Yerel Python üzerinden tutarlı SQLite yedeği alınıyor..."
    if command -v python3 >/dev/null 2>&1; then
        PYTHON_BIN="python3"
    else
        PYTHON_BIN="python"
    fi
    "${PYTHON_BIN}" - "${HOST_BACKUP_PATH}" <<'PYTHON'
import sqlite3
import sys
from pathlib import Path

source = Path("data/members.db")
destination = Path(sys.argv[1])
with sqlite3.connect(source) as source_connection:
    with sqlite3.connect(destination) as destination_connection:
        source_connection.backup(destination_connection)
PYTHON
else
    echo "HATA: Güvenli yedek için çalışan container veya python3 gerekli." >&2
    exit 1
fi

find "${PROJECT_DIR}/backups" -type f -name 'members_*.db' \
    -mtime +30 -delete

echo "Yedek oluşturuldu: ${HOST_BACKUP_PATH}"
echo "30 günden eski yedekler temizlendi."
