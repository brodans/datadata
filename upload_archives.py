#!/usr/bin/env python3
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_manifest(path: Path):
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"version": 1, "updated_at": None, "runs": [], "archives": {}}


def save_manifest(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def file_key(p: Path):
    st = p.stat()
    return f"{p.name}:{st.st_size}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--upload-dir", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--to", default=os.environ.get("TG_TO", "me"))
    ap.add_argument("--max-files", type=int, default=0, help="0 = no limit")
    args = ap.parse_args()

    upload_dir = Path(args.upload_dir)
    manifest_path = Path(args.manifest)
    manifest = load_manifest(manifest_path)
    manifest.setdefault("archives", {})
    manifest.setdefault("runs", [])

    files = sorted([p for p in upload_dir.glob("*.7z*") if p.is_file()])
    if not files:
        print("NO_FILES")
        return 0

    uploaded = 0
    skipped = 0
    failed = 0
    for p in files:
        key = file_key(p)
        rec = manifest["archives"].get(p.name)
        if isinstance(rec, dict) and rec.get("key") == key and rec.get("status") == "uploaded":
            skipped += 1
            continue

        if args.max_files and uploaded >= args.max_files:
            print(f"STOP_MAX_FILES uploaded={uploaded} skipped={skipped} failed={failed} remaining={len(files)-uploaded-skipped-failed}")
            manifest["updated_at"] = now_iso()
            save_manifest(manifest_path, manifest)
            return 3  # ada sisa

        print(f"UPLOAD_START {p.name} size={p.stat().st_size}")
        cmd = ["telegram-upload", "--to", args.to, str(p)]
        try:
            subprocess.run(cmd, check=True)
        except Exception as e:
            failed += 1
            manifest["archives"][p.name] = {
                "key": key,
                "size": p.stat().st_size,
                "status": "failed",
                "error": str(e),
                "updated_at": now_iso(),
            }
            manifest["updated_at"] = now_iso()
            save_manifest(manifest_path, manifest)
            print(f"UPLOAD_FAIL {p.name}: {e}")
            return 2

        manifest["archives"][p.name] = {
            "key": key,
            "size": p.stat().st_size,
            "status": "uploaded",
            "uploaded_at": now_iso(),
            "to": args.to,
        }
        manifest["updated_at"] = now_iso()
        save_manifest(manifest_path, manifest)
        uploaded += 1
        print(f"UPLOAD_OK {p.name}")

    manifest["updated_at"] = now_iso()
    save_manifest(manifest_path, manifest)
    print(f"DONE uploaded={uploaded} skipped={skipped} failed={failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
