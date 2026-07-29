# Telegram Süreli Üyelik Botu

## Proje açıklaması

Bu proje, Telegram grubuna ad-soyad başvurusu alan ve başvuruları yönetici
onayına sunan production-ready bir üyelik botudur. Yönetici onay sırasında
kayıtlı hedef grubu ve üyelik süresini butondan seçer; bot seçilen grup için
24 saat geçerli, kişiye özel davet bağlantısı oluşturur. Üyelik gruba katılım
anında başlar; süreli üyeliği dolan kullanıcı otomatik olarak ban/unban
yöntemiyle doğru gruptan çıkarılır. Süresiz üyelikler otomatik çıkarılmaz.

Bot tamamen asenkron çalışır. SQLite verileri `data/`, uygulama logları
`logs/`, yedekler ise `backups/` klasöründe kalıcı olarak tutulur. Docker
Compose yapılandırmasındaki `restart: unless-stopped` sayesinde sunucu veya
container yeniden başladığında bot otomatik olarak tekrar çalışır.

Mevcut özellikler:

- `/start` ve ad-soyad başvurusu
- Yöneticiye **Onayla / Reddet** butonları
- Tek kullanımlık, 24 saatlik davet bağlantısı
- Grup bazlı sabit, yönetici seçimli veya süresiz üyelik politikası
- Başvuru bazında hazır gün, özel gün ve Türkiye saatinde özel tarih seçimi
- `/liste`, `/uzat`, `/kaldir`, `/id`, `/yardim`
- Aynı anda kullanılabilen veritabanı tabanlı çoklu grup yönetimi
- Sayfalı yönetici grup seçim arayüzü
- Kayıtlı üyelerle transaction tabanlı profesyonel çekiliş sistemi
- Süreli/süresiz, katılım tarihi ve önceki kazanan filtreleri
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
# Yalnızca ilk açılışta geriye uyumluluk için isteğe bağlıdır.
TARGET_GROUP_ID=-1001234567890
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

`MEMBERSHIP_DAYS`, eski grupların migration varsayılanı ve yeni grupların
ilk sabit süresi olarak kullanılır. Production ortamında `TEST_MINUTES=0`
kullanın.

`TARGET_GROUP_ID`, veritabanında hiç kayıtlı grup yoksa ilk açılışta geriye
uyumluluk için içe aktarılır. Veritabanında herhangi bir grup bulunduğunda
`.env` değeri yok sayılır; ilk grup `/setgroup` ile kaydedilecekse değişken
boş bırakılabilir.

Botu hedef gruplara yönetici ekleyip kullanıcı davet etme ve kullanıcıları
yasaklama izinlerini verin. Kontrol komutu:

```bash
docker compose run --rm bot python main.py --check
```

## Çoklu grup yönetimi

Bu komutlar yalnızca `.env` içindeki `ADMIN_ID` kullanıcısı tarafından
çalıştırılabilir. Telegram grubunda yönetici olmak tek başına yeterli
değildir.

```text
/setgroup [POLİTİKA] İçinde bulunulan grubu kaydeder veya bilgilerini günceller.
/setgroup aktif    Grubu kaydeder; aktif seçimin kaldırıldığını bildirir.
/groups            Grupları, bot yetkilerini ve üyelik politikalarını gösterir.
/groupduration 30  İçinde bulunulan grubu 30 günlük sabit moda geçirir.
/groupduration unlimited
/groupduration admin_select
/groupduration CHAT_ID 90
/cekilis           Özel sohbette veya kayıtlı grupta çekiliş sihirbazını başlatır.
/cekilis 12        12 numaralı çekilişin ayar ve sonucunu gösterir.
/cekilisler        Çekiliş geçmişini listeler.
/cekilissil 12     Kaydı ve kazanan geçmişini koruyarak soft-delete yapar.
/yenidencekilis 12 Aynı ayarlarla yeni bir taslak oluşturur.
/removegroup 2     Grup kaydını siler; üyelik/davet geçmişini korur.
/usegroup          Eski aktif grup komutunun kaldırıldığını bildirir.
/activegroup       Eski aktif grup komutunun kaldırıldığını bildirir.
```

Yönetici **Onayla** düğmesine bastığında kayıtlı gruplar altışarlı sayfalarla
gösterilir. Grup seçildikten sonra politika uygun süre ekranı açılır. Sabit
grupta varsayılan süre tek düğmeyle kullanılabilir veya başvuruya özel süre
seçilebilir. `admin_select` modunda süre seçimi zorunludur. `unlimited` modunda
süresiz onayı istenir.

Hazır seçenekler 1, 7, 15, 30, 90, 180 ve 365 gündür. Özel gün girişi
1–3650 aralığında doğrulanır. Özel tarih `GG.AA.YYYY` biçiminde alınır,
`Europe/Istanbul` gün sonu olarak yorumlanıp UTC'ye kaydedilir.

Seçilen grup callback sırasında veritabanı ID değeriyle yeniden doğrulanır;
grup adı veya özel tarih callback verisine yazılmaz. Aynı kullanıcı farklı
gruplarda bağımsız süreli veya süresiz üyeliklere sahip olabilir. Süre dolumu
ve manuel çıkarma işlemleri her üyeliğin kayıtlı gerçek `invite_chat_id`
grubunda çalışır.

## Çekiliş sistemi

Çekiliş komutları yalnızca `.env` içindeki `ADMIN_ID` tarafından
kullanılabilir. Yeni çekiliş sihirbazı botla özel sohbette veya kayıtlı bir
grup içinde başlatılır:

```text
/cekilis
```

Sihirbaz sırasıyla hedef grubu, kazanan ve yedek sayısını, süreli/süresiz üye
türlerini, katılım tarihi filtresini, önceki kazanan politikasını ve çekiliş
adını sorar. Grup listesi altışarlı sayfalanır. Kazanan sayısı için 1, 2, 3,
5 ve 10 hazır seçenekleriyle 1–100 arası özel sayı desteklenir.

Komut kayıtlı bir grup veya süper grup içinde kullanılırsa hedef grup seçme
adımı atlanır ve komutun yazıldığı grup otomatik hedef olur. Bot canlı olarak
gruba mesaj ve inline klavye gönderebildiğini doğrular. Grup içinden
tamamlanan çekilişin sonucu otomatik olarak aynı grupta yayımlanır; ayrıntılı
sonuç ayrıca `ADMIN_ID` özel sohbetine gönderilir.

Katılımcı havuzu Telegram API'den üye listesi istemez. Yalnızca
`memberships` tablosunda:

- seçilen `invite_chat_id` grubuna ait,
- `status='active'` olan,
- bitiş tarihi NULL veya henüz dolmamış

kayıtlar kullanılır. Süreli ve süresiz üyeler ayrı ayrı açılıp kapatılabilir.
Bugün katılanlar, son 30 günde katılanlar ve belirli tarihten önce katılanlar
filtreleri UTC sınırlarına dönüştürülür.

Seçim `SystemRandom.sample()` ile yapılır. Çekiliş `BEGIN IMMEDIATE`
transaction içinde `draft → running → finished` olarak yalnızca bir kez
çalışır. Kazanan/yedek çakışması hem tek örneklem hem de
`UNIQUE(raffle_id, user_id)` kısıtıyla engellenir. Sıfır katılımcılı çekiliş
güvenli biçimde iptal edilir ve tekrar çalıştırılamaz.

Tamamlanan sonuç yönetici ekranından `📢 Grupta Paylaş` düğmesiyle seçilen
gruba gönderilebilir. `/cekilissil` fiziksel kayıt silmez; çekilişi
`deleted` durumuna geçirerek kazanan geçmişini korur.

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
ekleyin. Süper grup chat ID değerleri genellikle `-100` ile başlar.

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
├── group_management.py
├── handlers.py
├── healthcheck.py
├── jobs.py
├── logs/
│   └── bot.log
├── main.py
├── raffle.py
├── requirements.txt
├── startup.py
├── telegram-bot.service
├── tests/
│   ├── test_admin.py
│   ├── test_config.py
│   ├── test_database.py
│   ├── test_group_management.py
│   ├── test_handlers.py
│   ├── test_jobs.py
│   ├── test_raffle.py
│   └── test_startup.py
└── utils.py
```
