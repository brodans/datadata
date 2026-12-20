#!/usr/bin/env bash
set -euo pipefail

# Jalankan sync aslinmas + (opsional arsip) + upload Telegram.
# Aman dijalankan berkali-kali (idempotent/resume-friendly).
#
# Env:
#   OUTPUT_DIR    : folder output backup (default: ./backup_aslinmas)
#   UPLOAD_DIR    : folder arsip upload (default: ./upload)
#   TG_TO         : target telegram-upload (default: me)
#   DO_ARCHIVE    : 1 buat arsip 7z (default: 0)
#   DO_UPLOAD     : 1 upload ke Telegram (default: 0)
#   UPLOAD_MODE   : files | archives (default: files)
#   SPLIT_SIZE    : ukuran pecah 7z (default: 1900m)
#   JATIM_ARGS    : argumen jatim.py (default: --sync --all)
#   MAX_UPLOADS   : batasi jumlah file/arsip per run, 0=semua (default: 0)
#   SKIP_SYNC     : 1 untuk lewati scraping, hanya arsip/upload (default: 0)
#   DELETE_AFTER_UPLOAD : 1 hapus file lokal setelah upload sukses (hemat disk) (default: 0)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OUTPUT_DIR="${OUTPUT_DIR:-$ROOT_DIR/backup_aslinmas}"
UPLOAD_DIR="${UPLOAD_DIR:-$ROOT_DIR/upload}"
TG_TO="${TG_TO:-me}"
DO_ARCHIVE="${DO_ARCHIVE:-0}"
DO_UPLOAD="${DO_UPLOAD:-0}"
UPLOAD_MODE="${UPLOAD_MODE:-files}"
SPLIT_SIZE="${SPLIT_SIZE:-1900m}"
JATIM_ARGS="${JATIM_ARGS:---sync --all}"
MAX_UPLOADS="${MAX_UPLOADS:-0}"
SKIP_SYNC="${SKIP_SYNC:-0}"
DELETE_AFTER_UPLOAD="${DELETE_AFTER_UPLOAD:-0}"
MANIFEST="$ROOT_DIR/state/manifest.json"

mkdir -p "$OUTPUT_DIR" "$UPLOAD_DIR" "$ROOT_DIR/state"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

mark_run() {
  local status="$1"
  local note="${2:-}"
  python3 - <<'PY' "$MANIFEST" "$status" "$note" "$OUTPUT_DIR" "$UPLOAD_DIR" "$TG_TO" "$DO_ARCHIVE" "$DO_UPLOAD" "$UPLOAD_MODE" "$JATIM_ARGS"
import json, sys, datetime, pathlib
p = pathlib.Path(sys.argv[1])
status, note, output_dir, upload_dir, tg_to, do_archive, do_upload, upload_mode, jatim_args = sys.argv[2:11]
try:
    data = json.loads(p.read_text(encoding='utf-8'))
except Exception:
    data = {"version": 2, "runs": [], "archives": {}, "files": {}}
data.setdefault('runs', [])
data.setdefault('archives', {})
data.setdefault('files', {})
data['updated_at'] = datetime.datetime.utcnow().replace(microsecond=0).isoformat() + 'Z'
data['runs'].append({
    'time': data['updated_at'],
    'status': status,
    'note': note,
    'output_dir': output_dir,
    'upload_dir': upload_dir,
    'tg_to': tg_to,
    'do_archive': do_archive,
    'do_upload': do_upload,
    'upload_mode': upload_mode,
    'jatim_args': jatim_args,
})
data['runs'] = data['runs'][-100:]
tmp = p.with_suffix('.tmp')
tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
tmp.replace(p)
print('manifest updated')
PY
}

trap 'mark_run "failed" "script exited with error"' ERR

log "Mulai"
log "OUTPUT_DIR=$OUTPUT_DIR"
log "UPLOAD_DIR=$UPLOAD_DIR"
log "JATIM_ARGS=$JATIM_ARGS"
log "DO_ARCHIVE=$DO_ARCHIVE DO_UPLOAD=$DO_UPLOAD UPLOAD_MODE=$UPLOAD_MODE MAX_UPLOADS=$MAX_UPLOADS SKIP_SYNC=$SKIP_SYNC DELETE_AFTER_UPLOAD=$DELETE_AFTER_UPLOAD"

if [ "$SKIP_SYNC" = "1" ]; then
  log "Lewati sync (SKIP_SYNC=1)"
else
  log "Mulai sync"
  if [ "$DELETE_AFTER_UPLOAD" = "1" ] && [ "$DO_UPLOAD" = "1" ] && [ "$UPLOAD_MODE" = "files" ]; then
    log "Streaming aktif: file akan diupload ke Telegram lalu dihapus lokal saat scraping (hemat disk)"
    export TG_STREAM_TO="$TG_TO"
    export TG_STREAM_DELETE=1
    export TG_STREAM_MANIFEST="$MANIFEST"
  fi
  python3 "$ROOT_DIR/jatim.py" $JATIM_ARGS --output "$OUTPUT_DIR"
  log "Sync selesai"
fi

if [ "$DO_ARCHIVE" = "1" ]; then
  log "Mulai arsip per kabupaten ke $UPLOAD_DIR"
  shopt -s nullglob
  for d in "$OUTPUT_DIR"/*/; do
    [ -d "$d" ] || continue
    name="$(basename "$d")"
    archive_base="$UPLOAD_DIR/${name}.7z"
    if ls "${archive_base}".* >/dev/null 2>&1 || [ -f "$archive_base" ]; then
      log "Lewati arsip (sudah ada): $name"
      continue
    fi
    log "Arsip: $name"
    7z a -v"$SPLIT_SIZE" -mx=1 "$archive_base" "$d" >/dev/null
  done
  log "Arsip selesai"
fi

UPLOAD_STATUS=0
if [ "$DO_UPLOAD" = "1" ]; then
  if ! command -v telegram-upload >/dev/null 2>&1; then
    log "ERROR: telegram-upload tidak ditemukan. Install: pip install telegram-upload"
    exit 1
  fi

  if [ "$UPLOAD_MODE" = "files" ]; then
    log "Mulai upload FILE ASLI (tanpa arsip) ke Telegram: $TG_TO"
    DEL_FLAG=()
    if [ "$DELETE_AFTER_UPLOAD" = "1" ]; then
      DEL_FLAG=(--delete-after-upload)
      log "Mode hemat disk aktif: file lokal akan dihapus setelah upload sukses"
    fi
    set +e
    python3 "$ROOT_DIR/upload_files.py" --output-dir "$OUTPUT_DIR" --manifest "$MANIFEST" --to "$TG_TO" --max-files "$MAX_UPLOADS" "${DEL_FLAG[@]}"
    UPLOAD_STATUS=$?
    set -e
  else
    log "Mulai upload ARSIP ke Telegram: $TG_TO"
    set +e
    python3 "$ROOT_DIR/upload_archives.py" --upload-dir "$UPLOAD_DIR" --manifest "$MANIFEST" --to "$TG_TO" --max-files "$MAX_UPLOADS"
    UPLOAD_STATUS=$?
    set -e
  fi

  if [ "$UPLOAD_STATUS" -eq 0 ]; then
    log "Upload selesai (semua beres/skip)"
  elif [ "$UPLOAD_STATUS" -eq 3 ]; then
    log "Upload berhenti karena MAX_UPLOADS tercapai; masih ada sisa (aman untuk dilanjutkan run berikutnya)"
    mark_run "partial_remaining" "max uploads reached; rerun to continue"
    exit 75
  else
    log "Upload gagal (exit=$UPLOAD_STATUS). Jalankan lagi; manifest akan melewati file yang sudah sukses."
    mark_run "partial_upload_failed" "upload exit=$UPLOAD_STATUS"
    exit "$UPLOAD_STATUS"
  fi
fi

mark_run "ok" "completed"
log "Selesai"
