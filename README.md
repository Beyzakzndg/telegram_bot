# Telegram Süreli Üyelik Botu

## Proje açıklaması

Bu proje, Telegram grubuna ad-soyad başvurusu alan ve başvuruları yönetici
onayına sunan production-ready bir üyelik botudur. Onaylanan kullanıcı için
24 saat geçerli, tek kullanımlık davet bağlantısı oluşturur. Üyelik gruba
katılım anında başlar; süresi dolan kullanıcı otomatik olarak ban/unban
yöntemiyle gruptan çıkarılır.

Bot tamamen asenkron çalışır. SQLite verileri `data/`, uygulama logları
`logs/`, yedekler ise `backups/` klasöründe kalıcı olarak tutulur. Docker
Compose yapılandırmasındaki `restart: unless-stopped` sayesinde sunucu veya
container yeniden başladığında bot otomatik olarak tekrar çalışır.

Mevcut özellikler:

- `/start` ve ad-soyad başvurusu
- Yöneticiye **Onayla / Reddet** butonları
- Tek kullanımlık, 24 saatlik davet bağlantısı
- `TEST_MINUTES` veya `MEMBERSHIP_DAYS` tabanlı üyelik
- `/liste`, `/uzat`, `/kaldir`, `/id`, `/yardim`
- Süresi dolan üyeyi otomatik çıkarma
- UTC veritabanı tarihleri ve Türkiye saati gösterimi
- Terminal ve `logs/bot.log` logları
- Telegram bağlantı ve yönetici izni başlangıç kontrolleri
- Dosya tabanlı Docker healthcheck
- SIGTERM/SIGINT graceful shutdown

## Gereksinimler

Önerilen production ortamı:

- Ubuntu 24.04 LTS VPS
- Docker Engine ve Docker Compose v2 eklentisi
- En az 1 GB RAM
- Telegram bot tokenı
- Botun yönetici olduğu bir Telegram süper grubu

Docker kullanılmayacaksa Python 3.11 veya daha yeni bir sürüm gerekir.

## Yerel kurulum

Windows PowerShell:

```powershell
cd C:\yol\telegram_bot
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python main.py --check
python main.py
```

Linux:

```bash
cd /opt/telegram-bot
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
nano .env
python main.py --check
python main.py
```

## Docker ile çalıştırma

```bash
cp .env.example .env
nano .env
docker compose up -d --build
docker ps
docker compose ps
docker compose logs -f
```

Container health durumunun `healthy` olması gerekir.

## Sunucuya kurulum

Önerilen dizin `/opt/telegram-bot` dizinidir:

```bash
sudo mkdir -p /opt/telegram-bot
sudo chown "$USER":"$USER" /opt/telegram-bot
cd /opt/telegram-bot
```

Proje dosyalarını yükleyip `.env` dosyasını hazırladıktan sonra:

```bash
chmod +x deploy.sh backup.sh
./deploy.sh
```

## Ubuntu VPS kurulumu

VPS oluştururken Ubuntu 24.04 LTS seçin. İlk bağlantıdan sonra:

```bash
sudo apt update
sudo apt upgrade -y
sudo apt install -y ca-certificates curl openssh-server
sudo timedatectl set-timezone UTC
```

Sunucu saatinin UTC olması önerilir. Bot kullanıcıya gösterilen tarihleri
`Europe/Istanbul` saat dilimine dönüştürür.

## SSH ile bağlanma

Şifre ile:

```bash
ssh root@SUNUCU_IP
```

Özel anahtar ile:

```bash
ssh -i ~/.ssh/vps_ed25519 kullanici@SUNUCU_IP
```

Root yerine sudo yetkili ayrı kullanıcı ve SSH anahtarı kullanılması önerilir.

## Dosyaları sunucuya yükleme

Yerel bilgisayardan `scp` ile:

```bash
scp -r ./telegram_bot kullanici@SUNUCU_IP:/tmp/
ssh kullanici@SUNUCU_IP
sudo mv /tmp/telegram_bot /opt/telegram-bot
sudo chown -R "$USER":"$USER" /opt/telegram-bot
```

Git deposu kullanılıyorsa:

```bash
cd /opt
git clone REPO_ADRESI telegram-bot
cd telegram-bot
```

`.env`, `data/members.db`, `logs/` ve `backups/` dosyalarını Git'e
yüklemeyin.

## .env oluşturma

```bash
cd /opt/telegram-bot
cp .env.example .env
nano .env
chmod 600 .env
```

Örnek:

```dotenv
BOT_TOKEN=123456789:gercek_bot_tokeni
ADMIN_ID=123456789
TARGET_GROUP_ID=-100YENI_GRUP_ID
MEMBERSHIP_DAYS=30
TEST_MINUTES=0
DATABASE_PATH=data/members.db
LOG_PATH=logs/bot.log
TIMEZONE=Europe/Istanbul
EXPIRATION_CHECK_SECONDS=20
HEALTHCHECK_PATH=data/health.json
HEALTHCHECK_INTERVAL_SECONDS=30
HEALTHCHECK_MAX_AGE_SECONDS=120
```

`TEST_MINUTES` sıfırdan büyükse üyelik gün yerine dakika olarak hesaplanır.
Production ortamında `TEST_MINUTES=0` kullanın.

Botu hedef gruba yönetici ekleyip kullanıcı davet etme ve kullanıcıları
yasaklama izinlerini verin. Kontrol komutu:

```bash
docker compose run --rm bot python main.py --check
```

## Docker kurulumu

Ubuntu 24.04 üzerinde Docker'ın resmi apt deposunu kullanın:

```bash
sudo apt update
sudo apt install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
  -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
```

Docker deposunu ekleyin:

```bash
sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}")
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo apt update
```

Docker ve Compose eklentisini kurun:

```bash
sudo apt install -y docker-ce docker-ce-cli containerd.io \
  docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo docker run hello-world
```

Docker'ı sudo olmadan kullanmak isterseniz:

```bash
sudo usermod -aG docker "$USER"
newgrp docker
```

`docker` grubunun root düzeyinde yetki verdiğini unutmayın. Resmî belgeler:

- <https://docs.docker.com/engine/install/ubuntu/>
- <https://docs.docker.com/engine/install/linux-postinstall/>

## Botu başlatma

```bash
chmod +x deploy.sh
./deploy.sh
```

Manuel yöntem:

```bash
docker compose up -d --build
docker ps
```

## Botu durdurma

Bu komut bind volume içindeki verileri silmez:

```bash
docker compose down
```

## Botu yeniden başlatma

```bash
docker compose restart
```

Kod değiştiyse:

```bash
docker compose up -d --build
```

## Logları görüntüleme

```bash
docker compose logs -f
docker compose logs --tail=200 bot
tail -f logs/bot.log
```

Container ve health durumu:

```bash
docker ps
docker inspect --format='{{.State.Health.Status}}' telegram-membership-bot
```

## Veritabanı yedeği alma

Betik SQLite Online Backup API kullanır:

```bash
chmod +x backup.sh
./backup.sh
ls -lh backups/
```

Yedek adı UTC tarih-saat içerir. 30 günden eski `members_*.db` yedekleri
otomatik silinir. Günlük cron örneği:

```cron
15 3 * * * /opt/telegram-bot/backup.sh >> /opt/telegram-bot/logs/backup.log 2>&1
```

Geri yüklemeden önce botu durdurun:

```bash
docker compose down
cp backups/members_YYYYMMDD_HHMMSS_UTC.db data/members.db
docker compose up -d
```

## Güncelleme yapma

```bash
./backup.sh
git pull
docker compose pull
docker compose up -d --build
docker compose logs --tail=100 bot
```

Yerel image kullanıldığı için `docker compose pull` uygulama kodunu tek
başına güncellemez; `git pull` ve `--build` gereklidir.

## systemd alternatifi

Docker kullanılmadan doğrudan Python çalıştırmak için
`telegram-bot.service` sağlanmıştır:

```bash
sudo useradd --system --home /opt/telegram-bot \
  --shell /usr/sbin/nologin telegrambot
sudo chown -R telegrambot:telegrambot /opt/telegram-bot
sudo -u telegrambot python3 -m venv /opt/telegram-bot/.venv
sudo -u telegrambot /opt/telegram-bot/.venv/bin/pip install \
  -r /opt/telegram-bot/requirements.txt
sudo cp telegram-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-bot
sudo systemctl status telegram-bot
sudo journalctl -u telegram-bot -f
```

Docker Compose ve bu systemd servisini aynı anda çalıştırmayın; polling için
yalnızca tek bot örneği açık olmalıdır.

## Güvenlik uyarıları

- `BOT_TOKEN` değerini koda, Dockerfile'a veya Git'e yazmayın.
- `.env` izinlerini `chmod 600 .env` ile sınırlandırın.
- Token sızarsa BotFather üzerinden hemen yenileyin.
- SSH anahtarı ve root olmayan sudo kullanıcısı kullanın.
- `data/` ve `backups/` dizinlerini sunucu dışına da yedekleyin.
- Docker grubunun root düzeyinde yetki verdiğini unutmayın.
- Compose dışarıya ağ portu açmaz.

## Sorun giderme

Başlangıç kontrolü:

```bash
docker compose run --rm bot python main.py --check
```

`Bot hedef grupta yönetici değil` hatasında botu doğru gruba yönetici
ekleyin. `TARGET_GROUP_ID` değeri süper gruplarda genellikle `-100` ile
başlar.

`Davet bağlantısı oluşturma yetkisi yok` hatasında kullanıcı davet etme
iznini açın. `Kullanıcı kaldırma/yasaklama yetkisi yok` hatasında
kullanıcıları yasaklama iznini açın.

Container sürekli yeniden başlıyorsa:

```bash
docker compose ps
docker compose logs --tail=200 bot
```

Healthcheck `unhealthy` ise:

```bash
docker compose exec bot python healthcheck.py
cat data/health.json
```

SQLite yazma izni hatası:

```bash
sudo chown -R 1000:1000 data logs backups
sudo chmod -R u+rwX data logs backups
docker compose restart
```

Telegram API bağlantı hatasında VPS DNS ve internet erişimini kontrol edin.
Aynı token başka bir sunucuda çalışıyorsa eski örneği durdurun.

## Proje yapısı

```text
telegram-bot/
├── .dockerignore
├── .env.example
├── .gitignore
├── Dockerfile
├── README.md
├── admin.py
├── backup.sh
├── bot.py
├── config.py
├── data/
│   └── members.db
├── database.py
├── deploy.sh
├── docker-compose.yml
├── handlers.py
├── healthcheck.py
├── jobs.py
├── logs/
│   └── bot.log
├── main.py
├── requirements.txt
├── startup.py
├── telegram-bot.service
├── tests/
│   └── test_database.py
└── utils.py
```
