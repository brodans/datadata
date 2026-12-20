#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_EXT = {'.json', '.jpg', '.jpeg', '.png', '.webp', '.gif', '.pdf'}


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def load_manifest(path: Path):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"version": 2, "updated_at": None, "runs": [], "archives": {}, "files": {}}


def save_manifest(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def file_key(p: Path):
    st = p.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output-dir', required=True, help='Folder backup_aslinmas')
    ap.add_argument('--manifest', required=True)
    ap.add_argument('--to', default=os.environ.get('TG_TO', 'me'))
    ap.add_argument('--max-files', type=int, default=0, help='0 = no limit')
    ap.add_argument('--as-photo', action='store_true', help='Kirim gambar sebagai photo (bisa terkompres). Default: kirim sebagai document (file asli).')
    ap.add_argument('--delete-after-upload', action='store_true', help='Hapus file lokal setelah upload sukses (hemat disk).')
    args = ap.parse_args()

    output_dir = Path(args.output_dir)
    manifest_path = Path(args.manifest)
    manifest = load_manifest(manifest_path)
    manifest.setdefault('files', {})
    manifest.setdefault('runs', [])
    manifest.setdefault('archives', {})

    files = [p for p in output_dir.rglob('*') if p.is_file() and p.suffix.lower() in ALLOWED_EXT]
    files.sort(key=lambda p: str(p.relative_to(output_dir)).lower())

    if not files:
        print('NO_FILES')
        return 0

    uploaded = 0
    skipped = 0
    failed = 0
    remaining = 0

    for p in files:
        rel = str(p.relative_to(output_dir)).replace('\\', '/')
        key = file_key(p)
        rec = manifest['files'].get(rel)
        if isinstance(rec, dict) and rec.get('key') == key and rec.get('status') == 'uploaded':
            skipped += 1
            continue

        if args.max_files and uploaded >= args.max_files:
            remaining = len(files) - skipped - uploaded - failed
            print(f'STOP_MAX_FILES uploaded={uploaded} skipped={skipped} failed={failed} remaining={remaining}')
            manifest['updated_at'] = now_iso()
            save_manifest(manifest_path, manifest)
            return 3

        caption = rel
        # Kirim file asli (tanpa arsip). Caption berisi path relatif agar mudah dilacak.
        cmd = ['telegram-upload', '--to', args.to, '--caption', caption, str(p)]

        print(f'UPLOAD_START {rel} size={p.stat().st_size}')
        try:
            subprocess.run(cmd, check=True)
        except Exception as e:
            failed += 1
            manifest['files'][rel] = {
                'key': key,
                'size': p.stat().st_size,
                'status': 'failed',
                'error': str(e),
                'updated_at': now_iso(),
            }
            manifest['updated_at'] = now_iso()
            save_manifest(manifest_path, manifest)
            print(f'UPLOAD_FAIL {rel}: {e}')
            return 2

        manifest['files'][rel] = {
            'key': key,
            'size': p.stat().st_size,
            'status': 'uploaded',
            'uploaded_at': now_iso(),
            'to': args.to,
        }
        manifest['updated_at'] = now_iso()
        save_manifest(manifest_path, manifest)
        uploaded += 1
        print(f'UPLOAD_OK {rel}')

        if args.delete_after_upload:
            try:
                p.unlink()
                # hapus folder kosong ke atas (rapi, hemat inode)
                parent = p.parent
                while parent != output_dir and parent.exists():
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
            except Exception as e:
                print(f'DELETE_WARN {rel}: {e}')

    manifest['updated_at'] = now_iso()
    save_manifest(manifest_path, manifest)
    print(f'DONE uploaded={uploaded} skipped={skipped} failed={failed}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
