#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def load_manifest(path: Path):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                data.setdefault('version', 2)
                data.setdefault('runs', [])
                data.setdefault('files', {})
                data.setdefault('members', {})
                return data
        except Exception:
            pass
    return {"version": 2, "updated_at": None, "runs": [], "files": {}, "members": {}}


def save_manifest(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def file_sig(p: Path):
    st = p.stat()
    return f"{st.st_size}:{int(st.st_mtime)}"


def member_key(folder: Path, output_dir: Path):
    return str(folder.relative_to(output_dir)).replace('\\', '/')


def load_member_json(folder: Path):
    for p in sorted(folder.glob('* - data.json')):
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data, p
        except Exception:
            continue
    # fallback: any json
    for p in sorted(folder.glob('*.json')):
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data, p
        except Exception:
            continue
    return None, None


def pick_first(data: dict, keys, default='-'):
    for k in keys:
        v = data.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in {'null', 'none'}:
            return s
    return default


def build_caption(data: dict, folder_name: str):
    nama = pick_first(data, ['nama_lengkap', 'name'], folder_name)
    nik = pick_first(data, ['nik', 'no_ktp'])
    kab = pick_first(data, ['kabupaten'])
    kec = pick_first(data, ['kecamatan'])
    desa = pick_first(data, ['kelurahan', 'desa'])
    status = pick_first(data, ['kategori_status', 'status_anggota'])
    jabatan = pick_first(data, ['jabatan'])
    tingkat = pick_first(data, ['tingkat_kepengurusan'])
    hp = pick_first(data, ['no_hp', 'no_wa', 'telepon'])
    alamat = pick_first(data, ['alamat'])
    tgl_lahir = pick_first(data, ['tanggal_lahir', 'tgl_lahir'])
    tempat_lahir = pick_first(data, ['birth_place', 'tempat_lahir'])
    agama = pick_first(data, ['agama'])
    jk = pick_first(data, ['jenis_kelamin'])
    no_kta = pick_first(data, ['nomor_kta', 'no_kta'])

    lines = [
        f"Nama: {nama}",
        f"NIK: {nik}",
        f"Kab/Kota: {kab}",
        f"Kecamatan: {kec}",
        f"Desa/Kel: {desa}",
        f"Status: {status}",
    ]
    if jabatan != '-':
        lines.append(f"Jabatan: {jabatan}")
    if tingkat != '-':
        lines.append(f"Tingkat: {tingkat}")
    if no_kta != '-':
        lines.append(f"No KTA: {no_kta}")
    if jk != '-':
        lines.append(f"Jenis Kelamin: {jk}")
    if tempat_lahir != '-' or tgl_lahir != '-':
        lines.append(f"TTL: {tempat_lahir}, {tgl_lahir}")
    if agama != '-':
        lines.append(f"Agama: {agama}")
    if hp != '-':
        lines.append(f"No HP: {hp}")
    if alamat != '-':
        lines.append(f"Alamat: {alamat}")

    caption = "\n".join(lines)
    # Telegram caption limit is generous for text messages but media caption limit is 1024 chars.
    if len(caption) > 1024:
        caption = caption[:1021] + '...'
    return caption


def find_member_media(folder: Path):
    files = [p for p in folder.iterdir() if p.is_file()]
    # Prioritas: Foto Profil lalu KTP
    profile = []
    ktp = []
    others = []
    for p in files:
        name = p.name.lower()
        ext = p.suffix.lower()
        if ext not in IMAGE_EXT and ext != '.pdf':
            continue
        if 'foto profil' in name or 'foto_profil' in name:
            profile.append(p)
        elif 'ktp' in name:
            ktp.append(p)
        elif ext in IMAGE_EXT:
            others.append(p)
    # stable order
    result = sorted(profile) + sorted(ktp) + sorted(others)
    return result


def is_member_uploaded(data: dict, mkey: str, media_files: list[Path]):
    rec = data.get('members', {}).get(mkey)
    if not isinstance(rec, dict) or rec.get('status') != 'uploaded':
        return False
    old = rec.get('files') or {}
    if not media_files:
        return True
    # format dari jatim.py: list nama file
    if isinstance(old, list):
        old_names = set(old)
        return all(p.name in old_names for p in media_files)
    # format dari upload_files.py: dict nama->sig
    if isinstance(old, dict):
        for p in media_files:
            sig = old.get(p.name)
            if sig != file_sig(p):
                return False
        return True
    return False


def mark_member(data: dict, mkey: str, media_files: list[Path], status: str, to: str, error: str = ''):
    rec = {
        'status': status,
        'updated_at': now_iso(),
        'to': to,
        'files': {p.name: file_sig(p) for p in media_files},
    }
    if error:
        rec['error'] = str(error)[:1000]
    data.setdefault('members', {})[mkey] = rec
    data['updated_at'] = now_iso()


def delete_member_files(folder: Path, output_dir: Path, delete_json: bool = False):
    for p in list(folder.iterdir()):
        if not p.is_file():
            continue
        if p.suffix.lower() == '.json' and not delete_json:
            continue
        try:
            p.unlink()
        except Exception:
            pass
    # remove empty dirs upward
    parent = folder
    while parent != output_dir and parent.exists():
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output-dir', required=True)
    ap.add_argument('--manifest', required=True)
    ap.add_argument('--to', default=os.environ.get('TG_TO', 'me'))
    ap.add_argument('--max-files', type=int, default=0, help='Batas jumlah anggota (bukan file) per run; 0=semua')
    ap.add_argument('--delete-after-upload', action='store_true')
    ap.add_argument('--delete-json-too', action='store_true', help='Hapus juga data.json setelah upload sukses')
    args = ap.parse_args()

    output_dir = Path(args.output_dir)
    manifest_path = Path(args.manifest)
    data = load_manifest(manifest_path)

    # Kumpulkan folder anggota (folder yang berisi data.json atau file foto/ktp)
    member_dirs = []
    for json_path in output_dir.rglob('* - data.json'):
        member_dirs.append(json_path.parent)
    # fallback: folder dengan file media
    if not member_dirs:
        for p in output_dir.rglob('*'):
            if p.is_file() and p.suffix.lower() in IMAGE_EXT | {'.pdf'}:
                member_dirs.append(p.parent)

    # uniq + sort
    seen = set()
    uniq = []
    for d in sorted(member_dirs, key=lambda x: str(x).lower()):
        rp = str(d.relative_to(output_dir)).replace('\\', '/')
        if rp in seen:
            continue
        seen.add(rp)
        uniq.append(d)

    if not uniq:
        print('NO_MEMBERS')
        return 0

    uploaded = 0
    skipped = 0
    failed = 0

    for folder in uniq:
        mkey = member_key(folder, output_dir)
        media_files = find_member_media(folder)
        if not media_files:
            # tidak ada foto/ktp, skip (atau sudah dihapus)
            continue

        if is_member_uploaded(data, mkey, media_files):
            skipped += 1
            # kalau sudah uploaded tapi file masih ada dan diminta hapus, bersihkan
            if args.delete_after_upload:
                delete_member_files(folder, output_dir, delete_json=args.delete_json_too)
            continue

        if args.max_files and uploaded >= args.max_files:
            remaining = len(uniq) - skipped - uploaded - failed
            print(f'STOP_MAX_MEMBERS uploaded={uploaded} skipped={skipped} failed={failed} remaining~={remaining}')
            save_manifest(manifest_path, data)
            return 3

        member_data, _json_path = load_member_json(folder)
        caption = build_caption(member_data or {}, folder.name)

        cmd = ['telegram-upload', '--to', args.to, '--caption', caption] + [str(p) for p in media_files]
        print(f'UPLOAD_START member={mkey} files={len(media_files)}')
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
            if r.returncode != 0:
                out = (r.stdout or '').strip()
                raise RuntimeError(out[-1000:] if out else f'exit {r.returncode}')
        except Exception as e:
            failed += 1
            mark_member(data, mkey, media_files, 'failed', args.to, str(e))
            save_manifest(manifest_path, data)
            print(f'UPLOAD_FAIL member={mkey}: {e}')
            return 2

        mark_member(data, mkey, media_files, 'uploaded', args.to)
        save_manifest(manifest_path, data)
        uploaded += 1
        print(f'UPLOAD_OK member={mkey}')

        if args.delete_after_upload:
            delete_member_files(folder, output_dir, delete_json=args.delete_json_too)

    save_manifest(manifest_path, data)
    print(f'DONE uploaded={uploaded} skipped={skipped} failed={failed}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
