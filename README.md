# Aslinmas Cloud Backup

Paket ini menyiapkan `jatim.py` agar bisa dijalankan otomatis di mesin cloud/VPS, lalu hasil backup bisa diarsipkan dan diupload ke Telegram.

## Isi folder

- `jatim.py` — script scraper/sync ASLINMAS (sumber asli).
- `run_sync.sh` — wrapper: jalankan sync -> arsip per kabupaten -> upload Telegram -> update manifest.
- `state/manifest.json` — manifest status run (disimpan di repo, bukan data anggota).
- `.github/workflows/backup.yml` — workflow GitHub Actions.
- `requirements.txt` — dependency Python.

## Penting (baca dulu)

- **Telegram bukan tempat menjalankan Python.** Script tetap harus jalan di mesin Linux (VPS / mesin lokal yang selalu online).
- **100GB+ tidak cocok untuk GitHub-hosted runner.** Disk runner hosted terbatas, tidak persisten, dan ada batas waktu job. Untuk data besar, pakai **self-hosted runner** di VPS/mesin sendiri.
- `jatim.py` menyimpan data ke disk lokal dulu. "Langsung ke Telegram" yang realistis = proses otomatis: *scrape ke disk -> arsip -> upload ke Telegram*.
- Jangan commit data backup (`backup_aslinmas/`, `upload/`, arsip `.7z`) ke repo.
- Jangan commit credential/session Telegram/API key.

## Cara paling sederhana (tanpa VPS baru, pakai mesin Linux ini)

```bash
cd /path/aslinmas-cloud
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
sudo apt-get install -y p7zip-full tmux

# jalankan sync
tmux new -s aslinmas
source .venv/bin/activate
./run_sync.sh
# detach: Ctrl+B lalu D
```

Secara default `run_sync.sh` menjalankan:

```bash
python3 jatim.py --sync --all --output ./backup_aslinmas
```

## Upload ke Telegram

`run_sync.sh` memakai `telegram-upload` (MTProto / akun Telegram user), karena lebih cocok untuk file besar.

Setup awal (sekali saja, interaktif):

```bash
source .venv/bin/activate
telegram-upload --to me /path/ke/file-kecil-uji.txt
```

Saat pertama kali, `telegram-upload` akan meminta:
- `api_id` dan `api_hash` dari https://my.telegram.org
- nomor Telegram
- kode login

Session akan tersimpan lokal di mesin runner (jangan di-commit).

Lalu jalankan:

```bash
export TG_TO=me          # atau @channelprivate / chat id
export DO_UPLOAD=1
./run_sync.sh
```

## Arsip otomatis

Script mengarsipkan per folder kabupaten di `backup_aslinmas/` menjadi file `.7z` terpecah (`1900m`) di folder `upload/`.

Kenapa diarsip:
- Telegram punya batas ukuran file (praktis ~2GB per file untuk upload akun user/MTProto).
- Ribuan file kecil (JSON/foto) tidak efisien diupload satu-satu.

## Menjalankan otomatis (cron)

Contoh tiap jam 1 malam:

```bash
crontab -e
```

Isi:

```cron
0 1 * * * cd /path/aslinmas-cloud && /path/aslinmas-cloud/.venv/bin/python -c 'pass' && DO_UPLOAD=1 TG_TO=me /path/aslinmas-cloud/run_sync.sh >> /var/log/aslinmas-backup.log 2>&1
```

Sesuaikan path Python/venv.

## GitHub Actions

Workflow: `.github/workflows/backup.yml`.

- Default `runs-on: self-hosted` (disarankan untuk 100GB+).
- Trigger: manual (`workflow_dispatch`) dan schedule.
- Setelah run, workflow commit `state/manifest.json` ke repo (sebagai status run).

### Cara pakai self-hosted runner

1. Push repo ini ke GitHub.
2. Di GitHub repo: **Settings > Actions > Runners > New self-hosted runner**.
3. Install runner di mesin Linux yang punya disk besar dan selalu online.
4. Pastikan mesin punya `python3`, `p7zip-full`, dan session `telegram-upload` sudah login.
5. Set secret repo (opsional tapi disarankan): `TG_TO` (contoh `me` atau `@channelprivate`).
6. Jalankan workflow dari tab Actions.

### Kenapa bukan GitHub-hosted runner?

Untuk 100GB+:
- disk runner hosted terbatas,
- job hosted kena batas waktu **6 jam** per job (self-hosted tidak),
- state/disk tidak persisten antar run (`--sync` jadi tidak efektif).

GitHub-hosted runner hanya cocok untuk uji kecil.

## Bisa dijalankan berkali-kali / lanjut setelah batas waktu

Paket ini dibuat supaya aman dijalankan berulang:

- `jatim.py --sync` melewati file yang sudah ada (resume).
- `run_sync.sh` melewati arsip yang sudah dibuat.
- `upload_archives.py` menyimpan status upload per arsip di `state/manifest.json`; file arsip yang sudah sukses diupload akan dilewati saat run berikutnya.
- Workflow akan commit `state/manifest.json` ke repo.
- Jika upload dibatasi `max_uploads`, workflow akan memicu run lanjutan otomatis (`skip_sync=1`).

Rekomendasi paling aman untuk 100GB+:
- pakai **self-hosted runner** (disk persisten, tidak kena batas 6 jam),
- jalankan `run_sync.sh` berkali-kali; aman untuk diulang kapan saja,
- jika koneksi putus/flood-wait/error, jalankan lagi saja.

Untuk mode `workflow_dispatch`, kamu bisa set:
- `max_uploads=10` untuk upload bertahap,
- `skip_sync=1` untuk melanjutkan upload tanpa scrape ulang.

## Manifest sync di repo (state JSON)

`state/manifest.json` menyimpan ringkasan run terakhir. Ini berguna untuk jejak status.

Catatan:
- `jatim.py` saat ini melakukan sync berdasarkan **file lokal yang sudah ada** di folder output. Itu cara paling aman.
- Jika ingin mode "upload lalu hapus lokal" (agar hemat disk) dengan runner hosted yang lanjut otomatis per batch, script perlu diubah agar cek manifest eksternal (JSON repo/Firestore) sebelum download. Paket ini belum mengubah logika inti `jatim.py` agar perilaku scrape tetap sama.

## Opsi cloud/VPS

Kalau mesin lokal tidak bisa nyala terus:
- VPS murah disk besar: Contabo (sekitar Rp100rb–Rp170rb/bulan tergantung paket).
- Alternatif: Hetzner/Hostinger.

Spesifikasi aman: 2-4GB RAM, **200-300GB disk**, Ubuntu 22.04/24.04.

## Keamanan

- Jangan commit session Telegram (`*.session`), `.env`, service account, atau credential.
- Jangan bagikan PAT/token di chat/repo.
- Jika token sempat terekspos, revoke lalu buat token baru.
