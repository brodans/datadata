# Aslinmas -> Telegram (GitHub Actions)

Folder ini khusus untuk menjalankan backup `jatim.py` lewat **GitHub Actions** dan mengirim hasilnya **langsung ke Telegram** sebagai file asli (bukan arsip).

## Yang sudah disiapkan

- `jatim.py` — scraper/sync ASLINMAS (logika asli).
- `upload_files.py` — upload file asli ke Telegram + manifest anti-duplikat + opsi hapus lokal setelah upload.
- `run_sync.sh` — runner utama (sync -> upload -> update manifest), aman dijalankan berulang.
- `state/manifest.json` — manifest status upload/run (di-commit ke repo).
- `.github/workflows/backup.yml` — workflow GitHub Actions (auto-run + auto-lanjut).

## Cara kerja (hemat disk, anti duplikat)

- Upload ke Telegram **per orang** (1 anggota = 1 kiriman album): **Foto Profil + KTP** jadi satu grup.
- Caption kiriman memuat data anggota (Nama, NIK, Kab/Kota, Kecamatan, Desa/Kel, Status, Jabatan, No HP, Alamat, dll) agar enak dilihat di Telegram.
- Setelah upload sukses, file lokal dihapus (`DELETE_AFTER_UPLOAD=1`) supaya disk tidak penuh.
- `state/manifest.json` menyimpan anggota/file yang sudah sukses diupload. Yang sudah tercatat **tidak akan diupload/download ulang**.
- Workflow selalu commit `state/manifest.json` ke repo (bahkan saat gagal), jadi run berikutnya lanjut dari state terakhir.
- Jika gagal/kena batas waktu/flood wait, jalankan lagi; proses lanjut otomatis.

## GitHub Secrets (wajib untuk upload)

Set di **Settings > Secrets and variables > Actions**:

- `TG_API_ID` — API ID Telegram (my.telegram.org)
- `TG_API_HASH` — API hash Telegram
- `TG_PHONE` — nomor Telegram (`+62...`)
- `TG_TO` — target channel/chat (contoh: `@aslinm4s`)
- `TG_SESSION_B64` — session telegram-upload (base64) dari login sekali di mesin lokal

### Cara buat `TG_SESSION_B64`

Login sekali di mesin lokal:

```bash
cd /data/DATA/ASLINMAS/aslinmas-cloud
python3 -m venv .venv
source .venv/bin/activate   # fish: source .venv/bin/activate.fish
pip install -r requirements.txt
echo tes > /tmp/tes.txt
telegram-upload --to @aslinm4s /tmp/tes.txt
```

Lalu encode session:

```bash
base64 -w0 ~/.config/telegram-upload.session
```

Tempel hasilnya ke secret `TG_SESSION_B64`.

> Catatan: API ID/hash saja tidak cukup tanpa session karena login Telegram butuh OTP/2FA.

## Secret opsional (kalau pakai `--all`)

- `ASLINMAS_ACCOUNTS_JSON` atau `ASLINMAS_ACCOUNTS_B64` — isi file akun `login aslinmas.txt`

Kalau secret ini tidak ada, workflow default pakai `--sync` (akun default di `jatim.py`).

## Jadwal otomatis

Workflow berjalan otomatis:
- **00:00 WIB** tiap hari (`17:00 UTC`)
- **tiap 6 jam** sebagai retry/lanjutan otomatis

Bisa juga dijalankan manual dari tab **Actions** (`workflow_dispatch`).

## Mode yang dipakai workflow

- Upload: file asli ke Telegram (`UPLOAD_MODE=files`)
- Hapus lokal setelah upload: `DELETE_AFTER_UPLOAD=1`
- Manifest: `state/manifest.json` (di-commit ke repo)
- Lanjut otomatis: jika batch belum selesai/gagal, workflow memicu run lanjutan

## Catatan penting

- GitHub-hosted runner punya batas **6 jam per job** dan disk terbatas. Mode upload-then-delete + manifest + retry dipakai untuk mengatasi ini, tapi proses total 100GB+ bisa butuh banyak run.
- Jangan simpan credential/session di repo.
- Jangan commit data backup (`backup_aslinmas/`), arsip, atau file `.session`.
