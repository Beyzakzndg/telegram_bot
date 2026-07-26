#!/usr/bin/env bash

set -Eeuo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${PROJECT_DIR}"

echo "Dağıtım dizini: ${PROJECT_DIR}"

if command -v python3 >/dev/null 2>&1; then
    echo "Python bulundu: $(python3 --version)"
else
    echo "Bilgi: Sistem Python'ı bulunamadı; Docker image kendi Python'ını kullanacak."
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "HATA: Docker bulunamadı. Önce README'deki Docker kurulumunu tamamla." >&2
    exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
    echo "HATA: Docker Compose eklentisi bulunamadı." >&2
    exit 1
fi

mkdir -p data logs backups
chmod u+rwX data logs backups

if [[ ! -f .env ]]; then
    echo "HATA: .env bulunamadı." >&2
    echo "Önce 'cp .env.example .env' çalıştır ve gerçek değerleri gir." >&2
    exit 1
fi

echo "Compose yapılandırması doğrulanıyor..."
docker compose config --quiet

echo "Docker image oluşturuluyor..."
docker compose build --pull

echo "Container başlatılıyor..."
docker compose up -d

echo "Container durumu:"
docker compose ps
