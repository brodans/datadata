#!/usr/bin/env bash
set -euo pipefail

# Jalankan sync aslinmas + arsip + upload Telegram.
# Dipakai manual atau lewat GitHub Actions (self-hosted runner).
#
# Env yang dipakai:
#   OUTPUT_DIR   : folder output backup (default: ./backup_aslinmas)
#   UPLOAD_DIR   : folder arsip upload (default: ./upload)
#   TG_TO        : target telegram-upload (default: me)
#   DO_ARCHIVE   : 1 untuk buat arsip (default: 1)
#   DO_UPLOAD    : 1 untuk upload ke Telegram (default: 1)
#   SPLIT_SIZE   : ukuran pecah 7z (default: 1900m)
#   JATIM_ARGS   : argumen tambahan untuk jatim.py (default: --sync --all)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OUTPUT_DIR="${OUTPUT_DIR:-$ROOT_DIR/backup_aslinmas}"
UPLOAD_DIR="${UPLOAD_DIR:-$ROOT_DIR/upload}"
TG_TO="${TG_TO:-me}"
DO_ARCHIVE="${DO_ARCHIVE:-1}"
DO_UPLOAD="${DO_UPLOAD:-1}"
SPLIT_SIZE="${SPLIT_SIZE:-1900m}"
JATIM_ARGS="${JATIM_ARGS:---sync --all}"

mkdir -p "$OUTPUT_DIR" "$UPLOAD_DIR" "$ROOT_DIR/state"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

log "Mulai sync"
log "OUTPUT_DIR=$OUTPUT_DIR"
log "JATIM_ARGS=$JATIM_ARGS"

python3 "$ROOT_DIR/jatim.py" $JATIM_ARGS --output "$OUTPUT_DIR"

log "Sync selesai"

if [ "$DO_ARCHIVE" = "1" ]; then
  log "Mulai arsip per kabupaten ke $UPLOAD_DIR"
  shopt -s nullglob
  for d in "$OUTPUT_DIR"/*/; do
    name="$(basename "$d")"
    archive_base="$UPLOAD_DIR/${name}.7z"
    # Lewati jika arsip sudah ada (hapus manual jika ingin buat ulang)
    if ls "${archive_base}".* >/dev/null 2>&1 || [ -f "$archive_base" ]; then
      log "Lewati arsip (sudah ada): $name"
      continue
    fi
    log "Arsip: $name"
    7z a -v"$SPLIT_SIZE" -mx=1 "$archive_base" "$d" >/dev/null
  done
  log "Arsip selesai"
fi

if [ "$DO_UPLOAD" = "1" ]; then
  if ! command -v telegram-upload >/dev/null 2>&1; then
    log "ERROR: telegram-upload tidak ditemukan. Install: pip install telegram-upload"
    exit 1
  fi
  shopt -s nullglob
  files=( "$UPLOAD_DIR"/*.7z.* "$UPLOAD_DIR"/*.7z )
  if [ ${#files[@]} -eq 0 ]; then
    log "Tidak ada file arsip untuk diupload"
  else
    log "Upload ${#files[@]} file ke Telegram target: $TG_TO"
    # Upload bertahap agar lebih tahan error/rate-limit.
    for f in "${files[@]}"; do
      log "Upload: $(basename "$f")"
      telegram-upload --to "$TG_TO" "$f"
    done
    log "Upload selesai"
  fi
fi

# Update manifest ringkas (status run, bukan data anggota)
python3 - <<'PY'
import json, os, datetime, pathlib
root = pathlib.Path(os.getcwd())
p = root / 'state' / 'manifest.json'
try:
    data = json.loads(p.read_text(encoding='utf-8'))
except Exception:
    data = {"version": 1, "runs": []}
data.setdefault('runs', [])
data['updated_at'] = datetime.datetime.utcnow().replace(microsecond=0).isoformat() + 'Z'
data['runs'].append({
    'time': data['updated_at'],
    'output_dir': os.environ.get('OUTPUT_DIR', ''),
    'upload_dir': os.environ.get('UPLOAD_DIR', ''),
    'tg_to': os.environ.get('TG_TO', ''),
    'do_archive': os.environ.get('DO_ARCHIVE', ''),
    'do_upload': os.environ.get('DO_UPLOAD', ''),
    'status': 'ok'
})
# simpan 50 run terakhir saja
data['runs'] = data['runs'][-50:]
p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print('manifest updated:', p)
PY

log "Selesai"
