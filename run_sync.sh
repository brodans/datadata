#!/usr/bin/env bash
set -euo pipefail

# Sync Aslinmas -> upload file asli ke Telegram -> hapus lokal (opsional).
# Aman dijalankan berulang kali. Manifest mencegah upload ulang.

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

OUTPUT_DIR="${OUTPUT_DIR:-$ROOT_DIR/backup_aslinmas}"
TG_TO="${TG_TO:-@aslinm4s}"
DO_UPLOAD="${DO_UPLOAD:-1}"
UPLOAD_MODE="${UPLOAD_MODE:-files}"
JATIM_ARGS="${JATIM_ARGS:---sync}"
MAX_UPLOADS="${MAX_UPLOADS:-0}"
SKIP_SYNC="${SKIP_SYNC:-0}"
DELETE_AFTER_UPLOAD="${DELETE_AFTER_UPLOAD:-1}"
MANIFEST="${MANIFEST:-$ROOT_DIR/state/manifest.json}"

mkdir -p "$OUTPUT_DIR" "$ROOT_DIR/state"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

mark_run() {
  local status="$1"
  local note="${2:-}"
  python3 - "$MANIFEST" "$status" "$note" "$OUTPUT_DIR" "$TG_TO" "$DO_UPLOAD" "$UPLOAD_MODE" "$JATIM_ARGS" "$MAX_UPLOADS" "$SKIP_SYNC" "$DELETE_AFTER_UPLOAD" <<'PY'
import json, sys, datetime, pathlib
p = pathlib.Path(sys.argv[1])
status, note, output_dir, tg_to, do_upload, upload_mode, jatim_args, max_uploads, skip_sync, delete_after_upload = sys.argv[2:12]
try:
    data = json.loads(p.read_text(encoding='utf-8'))
except Exception:
    data = {"version": 2, "runs": [], "files": {}}
data.setdefault('runs', [])
data.setdefault('files', {})
data['updated_at'] = datetime.datetime.utcnow().replace(microsecond=0).isoformat() + 'Z'
data['last_run'] = {
    'time': data['updated_at'],
    'status': status,
    'note': note,
    'output_dir': output_dir,
    'tg_to': tg_to,
    'do_upload': do_upload,
    'upload_mode': upload_mode,
    'jatim_args': jatim_args,
    'max_uploads': max_uploads,
    'skip_sync': skip_sync,
    'delete_after_upload': delete_after_upload,
}
data['runs'].append(data['last_run'])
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
log "TG_TO=$TG_TO"
log "JATIM_ARGS=$JATIM_ARGS"
log "DO_UPLOAD=$DO_UPLOAD UPLOAD_MODE=$UPLOAD_MODE MAX_UPLOADS=$MAX_UPLOADS SKIP_SYNC=$SKIP_SYNC DELETE_AFTER_UPLOAD=$DELETE_AFTER_UPLOAD"

if [ "$SKIP_SYNC" = "1" ]; then
  log "Lewati sync (SKIP_SYNC=1)"
else
  log "Mulai sync"
  if [ "$DELETE_AFTER_UPLOAD" = "1" ] && [ "$DO_UPLOAD" = "1" ]; then
    log "Streaming aktif: tiap anggota langsung diupload ke Telegram (album+caption) lalu dihapus lokal"
    export TG_STREAM_TO="$TG_TO"
    export TG_STREAM_DELETE=1
    export TG_STREAM_MANIFEST="$MANIFEST"
  fi
  python3 "$ROOT_DIR/jatim.py" $JATIM_ARGS --output "$OUTPUT_DIR"
  log "Sync selesai"
fi

UPLOAD_STATUS=0
if [ "$DO_UPLOAD" = "1" ]; then
  # Kalau streaming saat sync sudah aktif, upload per-anggota sudah dilakukan langsung.
  if [ "$SKIP_SYNC" != "1" ] && [ "$DELETE_AFTER_UPLOAD" = "1" ] && [ "$UPLOAD_MODE" = "files" ]; then
    log "Upload sudah dilakukan langsung saat sync (mode streaming). Lewati tahap upload ulang."
  else
    if ! command -v telegram-upload >/dev/null 2>&1; then
      log "ERROR: telegram-upload tidak ditemukan. Install: pip install telegram-upload"
      mark_run "failed" "telegram-upload not found"
      exit 1
    fi

    log "Mulai upload file asli ke Telegram: $TG_TO"
    DEL_FLAG=()
    if [ "$DELETE_AFTER_UPLOAD" = "1" ]; then
      DEL_FLAG=(--delete-after-upload --delete-json-too)
      log "Mode hemat disk aktif: file lokal dihapus setelah upload sukses"
    fi

    set +e
    python3 "$ROOT_DIR/upload_files.py" --output-dir "$OUTPUT_DIR" --manifest "$MANIFEST" --to "$TG_TO" --max-files "$MAX_UPLOADS" "${DEL_FLAG[@]}"
    UPLOAD_STATUS=$?
    set -e
  fi

  if [ "$UPLOAD_STATUS" -eq 0 ]; then
    log "Upload selesai (semua beres/skip)"
  elif [ "$UPLOAD_STATUS" -eq 3 ]; then
    log "Masih ada sisa upload (MAX_UPLOADS tercapai). Aman dilanjutkan run berikutnya."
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
