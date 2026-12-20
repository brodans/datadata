#!/usr/bin/env python3
"""
ASLINMAS Backup & Sync Tool (powerful / professional)

Fitur utama:
- Auto-login ke https://aslinmas.id/admin (per akun wilayah).
- Ambil SEMUA halaman data anggota (sumber kebenaran dari server).
- Simpan JSON per anggota + JSON gabungan (anggota_all.json).
- Unduh lampiran: foto_profil, foto_ktp (tanpa SK).
- Worker paralel (aman), retry + backoff, resume-able (skip file yang sudah ada).
- Re-login otomatis jika sesi kedaluwarsa.
- Mode SYNC (--sync): scan server lalu unduh HANYA data/lampiran yang baru/berubah/belum ada.
- Mode CEK (--check): cek perbedaan dengan server tanpa mengunduh.
- Mode ALL (--all): proses SEMUA akun admin_wilayah dari file login (default: login aslinmas.txt).
- Laporan ringkas per akun + ringkasan global.

Struktur output (langsung split per kabupaten):
  <output>/<Kabupaten>/<Kategori Status>/<Kecamatan>/<Desa>/<Nama - ID>/
    <Nama - ID> - data.json
    <Nama - ID> - Foto Profil.*
    <Nama - ID> - KTP.*

Contoh pakai:
  # Sync akun DPD Jatim (default script ini) - download hanya yang beda/belum ada
  python3 jatim.py --sync

  # Cek saja (tanpa download)
  python3 jatim.py --check

  # Pakai output folder tertentu
  python3 jatim.py --sync --output backup_aslinmas
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import threading
import time
import unicodedata
import hashlib
import shutil
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urljoin
import subprocess

# Paksa stdout/stderr UTF-8 agar log tidak crash di locale non-UTF8
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE_URL = "https://aslinmas.id"
LIST_PATH = "/wilayah/anggota"
LOGIN_PAGE_PATH = "/admin"
LOGIN_POST_PATH = "/admin/login"

# Default kredensial (akun DPD Jatim)
DEFAULT_ADMIN_EMAIL = "dpd.jatim@aslinmas.id"
DEFAULT_ADMIN_PASSWORD = "Aslinmas2026jatim"

# Akan di-set saat runtime dari argumen
ADMIN_EMAIL = DEFAULT_ADMIN_EMAIL
ADMIN_PASSWORD = DEFAULT_ADMIN_PASSWORD

# Kabupaten yang dikecualikan dari sync/download (nama persis seperti di data server)
# Default kosong: sinkronkan semua.
DEFAULT_EXCLUDE_KABUPATEN = []


USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

ATTACHMENT_FIELDS = [
    ("foto_profil", "Foto Profil"),
    ("foto_ktp", "KTP"),
]

print_lock = threading.Lock()
stats_lock = threading.Lock()
login_lock = threading.Lock()

# Mode streaming ke Telegram: upload file asli lalu hapus lokal (hemat disk).
TG_STREAM_TO = os.environ.get("TG_STREAM_TO", "").strip()
TG_STREAM_DELETE = os.environ.get("TG_STREAM_DELETE", "0") == "1"
TG_STREAM_MANIFEST = os.environ.get("TG_STREAM_MANIFEST", "").strip()
_tg_manifest_lock = threading.RLock()
_tg_manifest_cache = None
_tg_manifest_path = None


def _tg_manifest_load() -> Dict[str, Any]:
    global _tg_manifest_cache, _tg_manifest_path
    if not TG_STREAM_MANIFEST:
        return {"files": {}}
    p = Path(TG_STREAM_MANIFEST)
    with _tg_manifest_lock:
        if _tg_manifest_cache is not None and _tg_manifest_path == p:
            return _tg_manifest_cache
        if p.exists():
            try:
                _tg_manifest_cache = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                _tg_manifest_cache = {"files": {}}
        else:
            _tg_manifest_cache = {"files": {}}
        _tg_manifest_cache.setdefault("files", {})
        _tg_manifest_path = p
        return _tg_manifest_cache


def _tg_manifest_save() -> None:
    if not TG_STREAM_MANIFEST:
        return
    p = Path(TG_STREAM_MANIFEST)
    with _tg_manifest_lock:
        data = _tg_manifest_load()
        data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)


def tg_stream_uploaded(key: str, size: int) -> bool:
    if not TG_STREAM_TO or not TG_STREAM_MANIFEST:
        return False
    data = _tg_manifest_load()
    rec = data.get("files", {}).get(key)
    return isinstance(rec, dict) and rec.get("status") == "uploaded" and int(rec.get("size") or 0) == int(size)


def tg_stream_mark(key: str, size: int, status: str, error: str = "") -> None:
    if not TG_STREAM_MANIFEST:
        return
    with _tg_manifest_lock:
        data = _tg_manifest_load()
        rec = {"status": status, "size": int(size), "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if error:
            rec["error"] = str(error)[:500]
        data.setdefault("files", {})[key] = rec
    _tg_manifest_save()


def tg_stream_upload_file(path: Path, caption: str) -> Tuple[bool, str]:
    if not TG_STREAM_TO:
        return False, "TG_STREAM_TO kosong"
    cmd = ["telegram-upload", "--to", TG_STREAM_TO, "--caption", caption, str(path)]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=300)
        if r.returncode == 0:
            return True, ""
        out = (r.stdout or "").strip()
        return False, out[-1000:] if out else f"exit {r.returncode}"
    except Exception as e:
        return False, str(e)

IS_TTY = sys.stdout.isatty()

def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if IS_TTY else s

def _ts() -> str:
    return time.strftime("%H:%M:%S")

def log(msg: str = "", level: str = "INFO") -> None:
    """Log terminal yang rapi dan mudah dibaca."""
    with print_lock:
        if msg == "":
            print("", flush=True)
            return
        labels = {
            "INFO":  ("INFO", "36"),
            "STEP":  ("STEP", "35;1"),
            "OK":    (" OK ", "32;1"),
            "WARN":  ("WARN", "33;1"),
            "ERROR": ("ERR ", "31;1"),
            "DONE":  ("DONE", "32;1"),
        }
        label, color = labels.get(level, ("INFO", "36"))
        prefix = f"{_ts()} {_c(color, '[' + label + ']')}"
        # jangan dobel-prefix kalau pesan sudah punya prefix manual
        if msg.startswith("  "):
            print(f"{prefix}{msg}", flush=True)
        else:
            print(f"{prefix} {msg}", flush=True)

def log_header(title: str) -> None:
    line = "=" * 68
    with print_lock:
        print("", flush=True)
        print(_c("35;1", line), flush=True)
        print(_c("35;1", f"  {title}"), flush=True)
        print(_c("35;1", line), flush=True)

def log_kv(key: str, value: Any, indent: int = 2) -> None:
    pad = " " * indent
    k = f"{key:<20}"
    log(f"{pad}{k}: {value}", "INFO")

def fmt_dur(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}j {m:02d}m {s:02d}d"
    if m:
        return f"{m}m {s:02d}d"
    return f"{s}d"


def sanitize_name(name: str, max_len: int = 120) -> str:
    if not name:
        return "TANPA_NAMA"
    name = str(name).strip()
    # Normalisasi unicode (hapus aksen/karakter gabungan)
    name = unicodedata.normalize("NFKD", name)
    # Ganti tanda kutip/dash unicode umum
    replacements = {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
        "\u2013": "-", "\u2014": "-", "\u2026": "...", "\u00a0": " ",
        "\u00b7": "-", "\u2215": "/", "\ufeff": "",
    }
    for k, v in replacements.items():
        name = name.replace(k, v)
    # Pastikan aman untuk filesystem dengan encoding terbatas (mis. ascii/POSIX)
    name = name.encode("ascii", "ignore").decode("ascii")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name)
    name = re.sub(r"\s+", " ", name).strip().strip(" .")
    if not name:
        return "TANPA_NAMA"
    return name[:max_len].rstrip() if len(name) > max_len else name


def safe_folder(*parts: str) -> str:
    return os.path.join(*[sanitize_name(p, 100) or "TANPA_DATA" for p in parts])


def build_session() -> requests.Session:
    s = requests.Session()
    # Retry untuk error koneksi/transient di level transport
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "HEAD"]),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "id,en-US;q=0.9,en;q=0.8",
        "Connection": "keep-alive",
    })
    return s


def get_csrf_from_html(html_text: str) -> Optional[str]:
    patterns = [
        r'<meta[^>]+name=["\']csrf-token["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']csrf-token["\']',
        r'name=["\']_token["\']\s+value=["\']([^"\']+)["\']',
        r'value=["\']([^"\']+)["\']\s+name=["\']_token["\']',
    ]
    for pat in patterns:
        m = re.search(pat, html_text, re.I)
        if m:
            return m.group(1)
    return None


def get_xsrf_from_cookies(session: requests.Session) -> Optional[str]:
    for c in session.cookies:
        if c.name.upper() == "XSRF-TOKEN":
            try:
                return unquote(c.value)
            except Exception:
                return c.value
    return None


def is_login_redirect(resp: requests.Response) -> bool:
    url = (resp.url or "").lower().rstrip("/")
    # If ended up on admin login page or generic login page
    if url.endswith("/admin") or url.endswith("/login"):
        return True
    if "/login" in url and "/wilayah/" not in url:
        return True
    return False


def do_login(session: requests.Session, email: str, password: str) -> Dict[str, Any]:
    """Login dan kembalikan props halaman anggota (verifikasi sukses)."""
    log_header("LOGIN")
    log_kv("Server", BASE_URL)
    log_kv("Akun", email)
    log("Membuka halaman login...", "STEP")
    last_err: Optional[Exception] = None
    for attempt in range(1, 4):
        try:
            # fresh cookies for clean login
            session.cookies.clear()
            r = session.get(BASE_URL + LOGIN_PAGE_PATH, timeout=(15, 60), allow_redirects=True)
            r.raise_for_status()

            csrf = get_csrf_from_html(r.text)
            xsrf = get_xsrf_from_cookies(session)

            headers = {
                "Referer": BASE_URL + LOGIN_PAGE_PATH,
                "Origin": BASE_URL,
                "Accept": "application/json, text/html, */*",
                "X-Requested-With": "XMLHttpRequest",
            }
            if xsrf:
                headers["X-XSRF-TOKEN"] = xsrf
            if csrf:
                headers["X-CSRF-TOKEN"] = csrf

            payload = {"email": email, "password": password}
            if csrf:
                payload["_token"] = csrf

            log("Mengirim kredensial login...", "STEP")
            r2 = session.post(
                BASE_URL + LOGIN_POST_PATH,
                data=payload,
                headers=headers,
                timeout=(15, 60),
                allow_redirects=False,
            )
            # Accept redirect (302) or success
            if r2.status_code not in (200, 201, 302, 303):
                # try to read error
                body = r2.text[:300]
                raise RuntimeError(f"Login HTTP {r2.status_code}. Body: {body}")

            # Follow to wilayah/anggota to verify
            log("Memverifikasi sesi & akses wilayah...", "STEP")
            r3 = session.get(BASE_URL + LIST_PATH, timeout=(15, 60), allow_redirects=True)
            if is_login_redirect(r3):
                raise RuntimeError(f"Login gagal, masih diarahkan ke halaman login: {r3.url}")

            props = parse_props_from_response(r3)
            if not props or "anggota" not in props:
                snippet = r3.text[:300].replace("\n", " ")
                raise RuntimeError(f"Login tidak menghasilkan halaman anggota. URL={r3.url} Snippet={snippet}")

            user = (props.get("auth") or {}).get("user") or {}
            nama_user = user.get('nama_lengkap') or user.get('name') or user.get('email')
            wilayah = props.get("wilayah")
            log(f"Login berhasil sebagai: {nama_user}", "OK")
            if wilayah:
                log_kv("Wilayah akses", wilayah)
            return props
        except Exception as e:
            last_err = e
            log(f"Percobaan login {attempt}/3 gagal: {e}", "WARN")
            if attempt < 3:
                time.sleep(attempt * 2)
    raise RuntimeError(
        f"Gagal login setelah 3 percobaan: {last_err}\n"
        f"  Saran cek:\n"
        f"  - Koneksi internet aktif? coba: curl -I https://aslinmas.id\n"
        f"  - Domain aslinmas.id bisa diakses dari jaringan ini? (DNS/firewall/ISP)\n"
        f"  - Jika diblokir, coba pakai VPN/jaringan lain.\n"
        f"  - Pastikan email/password benar."
    )


def parse_props_from_response(resp: requests.Response) -> Optional[Dict[str, Any]]:
    ctype = (resp.headers.get("Content-Type") or "").lower()
    text = resp.text or ""
    # JSON inertia
    if "application/json" in ctype or text.lstrip().startswith("{"):
        try:
            data = resp.json()
            if isinstance(data, dict) and "props" in data:
                return data["props"]
            if isinstance(data, dict) and "anggota" in data:
                return data
        except Exception:
            pass
    # HTML data-page
    m = re.search(r'data-page="([^"]+)"', text)
    if m:
        try:
            data = json.loads(html.unescape(m.group(1)))
            return data.get("props", {})
        except Exception:
            return None
    return None


def ensure_session_alive(session: requests.Session, props_cache: Dict[str, Any]) -> None:
    """Dipanggil saat terdeteksi sesi expired; login ulang dengan lock."""
    with login_lock:
        # cek lagi setelah dapat lock (mungkin thread lain sudah login)
        try:
            r = session.get(BASE_URL + LIST_PATH, timeout=(10, 30), allow_redirects=True)
            if not is_login_redirect(r):
                props = parse_props_from_response(r)
                if props and "anggota" in props:
                    props_cache["last_props"] = props
                    return
        except Exception:
            pass
        email = props_cache.get("email") or ADMIN_EMAIL
        password = props_cache.get("password") or ADMIN_PASSWORD
        props = do_login(session, email, password)
        props_cache["last_props"] = props
        props_cache["cookies"] = requests.utils.dict_from_cookiejar(session.cookies)


def sync_cookies_to(local_session: requests.Session, main_session: requests.Session) -> None:
    with login_lock:
        local_session.cookies.clear()
        local_session.cookies.update(main_session.cookies)


def fetch_member_dokumen(session: requests.Session, member_id: Any, retries: int = 3) -> Dict[str, Optional[str]]:
    """Ambil URL lampiran dari endpoint dokumen (fallback saat field di list kosong)."""
    url = f"{BASE_URL}/wilayah/anggota/{member_id}/dokumen"
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}, timeout=(15, 60), allow_redirects=True)
            if is_login_redirect(r):
                return {}
            if r.status_code == 404:
                return {}
            r.raise_for_status()
            data = r.json() if r.content else {}
            if not isinstance(data, dict):
                return {}
            out = {}
            for k in ("foto_profil", "foto_ktp", "foto_sk"):
                v = data.get(k)
                if isinstance(v, str) and v.strip():
                    out[k] = v.strip()
            return out
        except Exception:
            if attempt < retries:
                time.sleep(attempt)
    return {}


def fetch_page_props(session: requests.Session, page: int, props_cache: Dict[str, Any], retries: int = 5) -> Dict[str, Any]:
    url = BASE_URL + LIST_PATH
    params = {"page": page} if page > 1 else {}
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, params=params, timeout=(15, 60), allow_redirects=True)
            if is_login_redirect(r):
                log(f"Sesi kedaluwarsa saat ambil halaman {page}, mencoba login ulang...", "WARN")
                ensure_session_alive(session, props_cache)
                r = session.get(url, params=params, timeout=(15, 60), allow_redirects=True)

            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "5"))
                log(f"Rate limit (HTTP 429) di halaman {page}, tunggu {wait} detik...", "WARN")
                time.sleep(wait)
                continue
            r.raise_for_status()

            props = parse_props_from_response(r)
            if not props or "anggota" not in props:
                snippet = (r.text or "")[:250].replace("\n", " ")
                raise RuntimeError(f"Response tidak valid (tanpa props anggota). Snippet: {snippet}")
            return props
        except Exception as e:
            last_err = e
            if attempt < retries:
                wait = min(30, attempt * 3)
                log(f"Gagal ambil halaman {page} (percobaan {attempt}/{retries}): {e}", "WARN")
                log(f"Retry dalam {wait} detik...", "WARN")
                time.sleep(wait)
            else:
                break
    raise RuntimeError(f"Gagal ambil halaman {page} setelah {retries} percobaan: {last_err}")


def normalize_file_url(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = str(value).strip()
    if not v:
        return None
    if re.match(r"^https?://", v, re.I):
        return v
    # kadang sudah termasuk 'storage/...'
    v = v.lstrip("/")
    if v.startswith("storage/"):
        return BASE_URL + "/" + v
    return BASE_URL + "/storage/" + v


def guess_ext(url: str, content_type: Optional[str] = None) -> str:
    path = url.split("?", 1)[0].split("#", 1)[0]
    _, ext = os.path.splitext(path)
    ext = ext.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf"}:
        return ".jpg" if ext == ".jpeg" else ext
    ct = (content_type or "").lower().split(";")[0].strip()
    return {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "application/pdf": ".pdf",
    }.get(ct, ".jpg")  # default jpg untuk foto


def member_display_name(m: Dict[str, Any]) -> str:
    return m.get("nama_lengkap") or m.get("name") or f"ANGGOTA_{m.get('id','UNKNOWN')}"


def member_file_stem(m: Dict[str, Any]) -> str:
    return f"{sanitize_name(member_display_name(m))} - {m.get('id','noid')}"


def _norm_name(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().upper())


def canonical_kab_name(kab: str) -> str:
    # Normalisasi nama kabupaten agar konsisten (hindari duplikat folder beda kapital)
    name = sanitize_name(kab or "TANPA_KABUPATEN", 100)
    # pakai uppercase agar stabil lintas variasi server (KAB. NGANJUK / kab. Nganjuk)
    return name.upper()


def resolve_out(base_out: Path, m: Dict[str, Any], split_by_kabupaten: bool) -> Path:
    if split_by_kabupaten:
        kab = m.get("kabupaten") or "TANPA_KABUPATEN"
        return base_out / canonical_kab_name(kab)
    return base_out


def is_excluded_member(m: Dict[str, Any], exclude_kabupaten: set) -> bool:
    if not exclude_kabupaten:
        return False
    kab = _norm_name(str(m.get("kabupaten") or ""))
    return kab in exclude_kabupaten


def cleanup_excluded_kabupaten(out: Path, exclude_kabupaten: set) -> List[str]:
    # Hapus folder kabupaten yang dikecualikan di dalam folder output wilayah.
    removed = []
    if not exclude_kabupaten or not out.exists():
        return removed
    for child in out.iterdir():
        if not child.is_dir():
            continue
        name_norm = _norm_name(child.name)
        name_norm2 = re.sub(r"[^A-Z0-9 ]+", " ", name_norm)
        name_norm2 = re.sub(r"\s+", " ", name_norm2).strip()
        matched = False
        for ex in exclude_kabupaten:
            ex2 = re.sub(r"[^A-Z0-9 ]+", " ", _norm_name(ex))
            ex2 = re.sub(r"\s+", " ", ex2).strip()
            if name_norm == _norm_name(ex) or name_norm2 == ex2:
                matched = True
                break
        if matched:
            shutil.rmtree(child, ignore_errors=False)
            removed.append(str(child))
    return removed


def member_folder(base_out: Path, m: Dict[str, Any]) -> Path:
    kab = canonical_kab_name(m.get("kabupaten") or "TANPA_KABUPATEN")
    status = m.get("kategori_status") or "TANPA_STATUS"
    kec = m.get("kecamatan") or "TANPA_KECAMATAN"
    desa = m.get("kelurahan") or "TANPA_KELURAHAN"
    person = member_file_stem(m)
    # Hindari dobel folder kabupaten (mis. KAB. NGANJUK/KAB. NGANJUK/...)
    parts = []
    if _norm_name(base_out.name) != _norm_name(kab):
        parts.append(safe_folder(kab))
    parts.extend([safe_folder(status), safe_folder(kec), safe_folder(desa), safe_folder(person)])
    return base_out.joinpath(*parts)


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    last_err = None
    for attempt in range(1, 4):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(str(tmp), str(path))
            return
        except FileNotFoundError as e:
            # tmp bisa hilang karena race/cleanup; retry tulis ulang
            last_err = e
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                path.write_text(payload, encoding="utf-8")
                return
            except Exception as e2:
                last_err = e2
        except Exception as e:
            last_err = e
        time.sleep(0.2 * attempt)
    # fallback terakhir
    path.write_text(payload, encoding="utf-8")
    try:
        if tmp.exists():
            tmp.unlink()
    except Exception:
        pass


def save_member_json(base_out: Path, m: Dict[str, Any]) -> Path:
    folder = member_folder(base_out, m)
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / f"{member_file_stem(m)} - data.json"
    atomic_write_json(p, m)
    return p


def is_valid_downloaded_file(path: Path) -> bool:
    try:
        return path.exists() and path.stat().st_size > 100
    except Exception:
        return False


def download_file(session: requests.Session, url: str, dest: Path, retries: int = 4) -> Tuple[bool, Optional[str], Optional[Path]]:
    # skip if already exists (any extension match for same stem)
    if is_valid_downloaded_file(dest):
        return True, None, dest
    # also check other extensions for same base name
    if dest.parent.exists():
        for existing in dest.parent.glob(dest.stem + ".*"):
            if existing.suffix != ".part" and is_valid_downloaded_file(existing):
                return True, None, existing

    # Mode stream: kalau sudah pernah diupload ke Telegram, skip download ulang.
    if TG_STREAM_TO and TG_STREAM_DELETE and TG_STREAM_MANIFEST:
        manifest_key = str(dest)
        data = _tg_manifest_load()
        rec = data.get("files", {}).get(manifest_key)
        if isinstance(rec, dict) and rec.get("status") == "uploaded":
            return True, None, None

    dest.parent.mkdir(parents=True, exist_ok=True)
    last_err: Optional[str] = None
    for attempt in range(1, retries + 1):
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with session.get(url, stream=True, timeout=(15, 120), allow_redirects=True) as r:
                if r.status_code == 404:
                    return False, "HTTP 404 (file tidak ditemukan di server)", None
                if r.status_code == 403:
                    return False, "HTTP 403 (akses ditolak)", None
                r.raise_for_status()
                ct = (r.headers.get("Content-Type") or "").lower()
                # Tolak HTML (biasanya halaman error/login)
                if "text/html" in ct and "image" not in ct and "pdf" not in ct:
                    raise RuntimeError(f"response HTML, bukan file (Content-Type: {ct})")
                size = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(65536):
                        if chunk:
                            f.write(chunk)
                            size += len(chunk)
                if size < 100:
                    raise RuntimeError(f"file terlalu kecil ({size} bytes)")

            final_dest = dest
            if dest.suffix.lower() in (".bin", ""):
                new_ext = guess_ext(url, ct)
                final_dest = dest.with_suffix(new_ext)

            tmp.replace(final_dest)

            return True, None, final_dest
        except Exception as e:
            last_err = str(e)
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            if attempt < retries:
                time.sleep(min(10, attempt * 2))
    return False, last_err, None


def _pick_first(d: Dict[str, Any], keys: List[str], default: str = '-') -> str:
    for k in keys:
        v = d.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in {'null', 'none'}:
            return s
    return default


def build_member_caption(m: Dict[str, Any]) -> str:
    nama = _pick_first(m, ['nama_lengkap', 'name'], member_display_name(m))
    lines = [
        f"Nama: {nama}",
        f"NIK: {_pick_first(m, ['nik', 'no_ktp'])}",
        f"Kab/Kota: {_pick_first(m, ['kabupaten'])}",
        f"Kecamatan: {_pick_first(m, ['kecamatan'])}",
        f"Desa/Kel: {_pick_first(m, ['kelurahan', 'desa'])}",
        f"Status: {_pick_first(m, ['kategori_status', 'status_anggota'])}",
    ]
    jabatan = _pick_first(m, ['jabatan'])
    tingkat = _pick_first(m, ['tingkat_kepengurusan'])
    no_kta = _pick_first(m, ['nomor_kta', 'no_kta'])
    hp = _pick_first(m, ['no_hp', 'no_wa', 'telepon'])
    alamat = _pick_first(m, ['alamat'])
    jk = _pick_first(m, ['jenis_kelamin'])
    tgl = _pick_first(m, ['tanggal_lahir', 'tgl_lahir'])
    tempat = _pick_first(m, ['birth_place', 'tempat_lahir'])
    agama = _pick_first(m, ['agama'])
    if jabatan != '-': lines.append(f"Jabatan: {jabatan}")
    if tingkat != '-': lines.append(f"Tingkat: {tingkat}")
    if no_kta != '-': lines.append(f"No KTA: {no_kta}")
    if jk != '-': lines.append(f"Jenis Kelamin: {jk}")
    if tempat != '-' or tgl != '-': lines.append(f"TTL: {tempat}, {tgl}")
    if agama != '-': lines.append(f"Agama: {agama}")
    if hp != '-': lines.append(f"No HP: {hp}")
    if alamat != '-': lines.append(f"Alamat: {alamat}")
    caption = "\n".join(lines)
    return caption[:1021] + '...' if len(caption) > 1024 else caption


def tg_stream_upload_member(folder: Path, m: Dict[str, Any], base_out: Path) -> Tuple[bool, str]:
    """Upload Foto Profil+KTP sebagai 1 album dengan caption data. Lalu hapus lokal jika diminta."""
    if not TG_STREAM_TO:
        return True, ""
    stem = member_file_stem(m)
    # kumpulkan media (profil dulu, lalu ktp)
    media = []
    for label in ["Foto Profil", "KTP"]:
        for p in sorted(folder.glob(f"{stem} - {label}.*")):
            if p.is_file() and p.suffix.lower() != '.part' and p.stat().st_size > 100:
                media.append(p)
                break
    if not media:
        return True, ""

    member_key = str(folder.relative_to(base_out)).replace('\\', '/')
    # cek manifest per member
    if TG_STREAM_MANIFEST:
        data = _tg_manifest_load()
        rec = data.get('members', {}).get(member_key)
        if isinstance(rec, dict) and rec.get('status') == 'uploaded':
            if TG_STREAM_DELETE:
                for p in media:
                    try: p.unlink()
                    except Exception: pass
            return True, ""

    caption = build_member_caption(m)
    cmd = ["telegram-upload", "--to", TG_STREAM_TO, "--caption", caption] + [str(p) for p in media]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
        if r.returncode != 0:
            out = (r.stdout or '').strip()
            return False, out[-1000:] if out else f'exit {r.returncode}'
    except Exception as e:
        return False, str(e)

    if TG_STREAM_MANIFEST:
        with _tg_manifest_lock:
            data = _tg_manifest_load()
            data.setdefault('members', {})[member_key] = {
                'status': 'uploaded',
                'updated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'files': [p.name for p in media],
            }
            _tg_manifest_cache = data
        _tg_manifest_save()

    if TG_STREAM_DELETE:
        for p in media:
            try: p.unlink()
            except Exception: pass
        # hapus json juga kalau ada
        jp = folder / f"{stem} - data.json"
        try:
            if jp.exists(): jp.unlink()
        except Exception:
            pass
        # coba hapus folder kosong
        parent = folder
        while parent != base_out and parent.exists():
            try: parent.rmdir()
            except OSError: break
            parent = parent.parent
    return True, ""


def download_member_attachments(session: requests.Session, base_out: Path, m: Dict[str, Any], main_session: Optional[requests.Session] = None, props_cache: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    folder = member_folder(base_out, m)
    folder.mkdir(parents=True, exist_ok=True)
    stem = member_file_stem(m)

    # Fallback: beberapa akun/wilayah tidak mengisi field lampiran di list,
    # tapi endpoint dokumen menyediakan URL file (jika ada).
    needs_lookup = any(not m.get(f) for f, _ in ATTACHMENT_FIELDS)
    if needs_lookup and m.get("id") is not None:
        dok = fetch_member_dokumen(session, m.get("id"))
        if dok:
            for k, v in dok.items():
                if v and not m.get(k):
                    m[k] = v

    for field, label in ATTACHMENT_FIELDS:
        value = m.get(field)
        url = normalize_file_url(value)
        if not url:
            results.append({"field": field, "label": label, "status": "no_file", "url": None, "path": None, "error": None})
            continue

        ext = guess_ext(url)
        dest = folder / f"{stem} - {label}{ext}"
        ok, err, saved = download_file(session, url, dest)
        # jika gagal karena sesi expired/html, coba re-login sekali lalu ulang
        if (not ok) and main_session is not None and props_cache is not None and err and ("HTML" in err or "403" in err):
            try:
                ensure_session_alive(main_session, props_cache)
                sync_cookies_to(session, main_session)
                ok, err, saved = download_file(session, url, dest)
            except Exception:
                pass
        rel = str(saved.relative_to(base_out)) if (ok and saved and saved.exists()) else None
        results.append({"field": field, "label": label, "status": "ok" if ok else "failed", "url": url, "path": rel, "error": err})

    # Streaming langsung ke Telegram per anggota (album + caption), lalu hapus lokal jika diminta.
    if TG_STREAM_TO:
        try:
            up_ok, up_err = tg_stream_upload_member(folder, m, base_out)
            if not up_ok:
                log(f"  Upload Telegram gagal ({member_display_name(m)}): {up_err}", "WARN")
                results.append({"field": "telegram", "label": "Telegram", "status": "failed", "url": None, "path": None, "error": up_err})
        except Exception as e:
            log(f"  Upload Telegram error ({member_display_name(m)}): {e}", "WARN")
            results.append({"field": "telegram", "label": "Telegram", "status": "failed", "url": None, "path": None, "error": str(e)})
    return results




def load_accounts_from_file(path: Path) -> List[Dict[str, str]]:
    """Load akun_berhasil_admin_wilayah dari file login (format JSON dengan header teks)."""
    text = path.read_text(encoding="utf-8")
    idx = text.find("{")
    if idx < 0:
        raise RuntimeError(f"File akun tidak berisi JSON: {path}")
    obj = json.loads(text[idx:])
    accounts = obj.get("akun_berhasil_admin_wilayah") or []
    out = []
    seen = set()
    for a in accounts:
        email = (a.get("username") or a.get("email") or "").strip()
        pw = (a.get("password") or "").strip()
        if not email or not pw:
            continue
        key = email.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "email": email,
            "password": pw,
            "wilayah": a.get("admin_wilayah") or "",
            "user_id": a.get("user_id"),
        })
    return out


def member_data_hash(m: Dict[str, Any]) -> str:
    """Hash stabil untuk mendeteksi perubahan data anggota dari server."""
    # exclude nothing critical; use full record as source of truth
    payload = json.dumps(m, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def parse_server_dt(value: Any) -> Optional[datetime]:
    """Parse timestamp dari server (ISO8601, biasanya UTC dengan Z)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        # contoh: 2026-12-11T03:23:11.000000Z
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    # fallback format umum
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt).replace(tzinfo=timezone.utc)
        except Exception:
            continue
    return None


def member_updated_dt(m: Dict[str, Any]) -> Optional[datetime]:
    """Ambil waktu update terbaru member (prioritas updated_at)."""
    for key in ("updated_at", "updatedAt", "created_at", "createdAt"):
        dt = parse_server_dt(m.get(key))
        if dt is not None:
            return dt
    return None


def dt_to_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def load_sync_state(out: Path) -> Dict[str, Any]:
    p = out / "_sync_state.json"
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sync_state(out: Path, state: Dict[str, Any]) -> None:
    p = out / "_sync_state.json"
    atomic_write_json(p, state)


def local_member_json_path(base_out: Path, m: Dict[str, Any]) -> Path:
    folder = member_folder(base_out, m)
    return folder / f"{member_file_stem(m)} - data.json"


def member_attachments_complete(base_out: Path, m: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """Cek apakah semua lampiran yang punya URL sudah ada di lokal."""
    folder = member_folder(base_out, m)
    stem = member_file_stem(m)
    missing = []
    for field, label in ATTACHMENT_FIELDS:
        val = m.get(field)
        if not val:
            continue
        found = False
        for p in folder.glob(f"{stem} - {label}.*"):
            if p.is_file() and p.stat().st_size > 100 and p.suffix != ".part":
                found = True
                break
        if not found:
            missing.append(field)
    return (len(missing) == 0), missing


def load_local_index(out: Path) -> Dict[Any, Dict[str, Any]]:
    """Muat index anggota lokal dari anggota_all.json untuk perbandingan cepat."""
    idx: Dict[Any, Dict[str, Any]] = {}
    p = out / "anggota_all.json"
    if not p.exists():
        return idx
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, list):
            for m in data:
                if isinstance(m, dict) and m.get("id") is not None:
                    idx[m["id"]] = m
    except Exception as e:
        log(f"Gagal memuat index lokal {p}: {e}", "WARN")
    return idx


def collect_and_backup_streaming(
    session: requests.Session,
    out: Path,
    start_page: int,
    end_page: Optional[int],
    delay: float,
    limit: Optional[int],
    workers: int,
    skip_download: bool,
    login_email: str = "",
    login_password: str = "",
    sync_mode: bool = False,
    check_only: bool = False,
    page_workers: int = 6,
    exclude_kabupaten: Optional[set] = None,
    split_by_kabupaten: bool = True,
    full_scan: bool = False,
    check_attachments: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any], Dict[str, int], List[Dict[str, Any]]]:
    """
    Alur streaming per halaman:
    - fetch 1 halaman
    - simpan JSON per anggota langsung
    - download lampiran langsung (worker paralel)
    - update anggota_all.json + _progress.json

    sync_mode:
      - scan semua halaman (tidak resume halaman) untuk deteksi data baru/berubah
      - skip anggota yang datanya sama & lampiran lokal sudah lengkap (lebih cepat)
    check_only:
      - hanya cek perbedaan, tidak menulis/mengunduh
    """
    props_cache: Dict[str, Any] = {"email": login_email or ADMIN_EMAIL, "password": login_password or ADMIN_PASSWORD}
    split_by_kabupaten = True

    props1 = fetch_page_props(session, 1, props_cache)
    anggota1 = props1.get("anggota", {})
    total = anggota1.get("total") or props1.get("total")
    last_page = anggota1.get("last_page") or 1
    per_page = anggota1.get("per_page") or 20

    real_end = min(last_page, end_page) if end_page else last_page
    real_start = max(1, start_page)

    mode_label = "CHECK (cek perbedaan saja)" if check_only else ("SYNC (hanya yang beda/belum ada)" if sync_mode else "Streaming (langsung download per halaman)")
    log_header("PEMETAAN + SINKRONISASI DATA")
    log_kv("Total anggota (server)", total)
    log_kv("Data per halaman", per_page)
    log_kv("Total halaman", last_page)
    log_kv("Range halaman diproses", f"{real_start} s/d {real_end}")
    log_kv("Worker scan halaman", page_workers)
    log_kv("Worker download", workers if not (skip_download or check_only) else "0 (skip download)")
    log_kv("Mode", mode_label)
    if exclude_kabupaten:
        log_kv("Exclude kabupaten", ", ".join(sorted(exclude_kabupaten)))

    all_members: List[Dict[str, Any]] = []
    seen_ids: set = set()
    member_by_id: Dict[Any, Dict[str, Any]] = {}

    all_json_path = out / "anggota_all.json"
    progress_path = out / "_progress.json"

    # Watermark sync (biar cepat): ambil hanya data yang lebih baru dari terakhir sync sukses
    sync_state = load_sync_state(out)
    last_sync_at = parse_server_dt(sync_state.get("last_sync_at"))
    last_max_updated_at = parse_server_dt(sync_state.get("last_max_updated_at"))
    watermark_dt = last_max_updated_at or last_sync_at
    fast_mode = bool(sync_mode and (not check_only) and (not full_scan) and watermark_dt is not None)
    if watermark_dt:
        log_kv("Watermark update", dt_to_iso(watermark_dt))
    if fast_mode:
        log("Mode cepat aktif: scan berhenti saat ketemu data yang lebih lama dari watermark (aman karena data server urut terbaru).", "INFO")
    elif sync_mode and (not check_only) and watermark_dt is None:
        log("Belum ada watermark sync sebelumnya: scan penuh sekali ini, berikutnya akan cepat.", "INFO")

    # Muat data lokal existing (untuk resume & perbandingan sync)
    local_index: Dict[Any, Dict[str, Any]] = {}
    if split_by_kabupaten:
        # gabungkan index dari semua subfolder kabupaten
        if out.exists():
            for child in sorted(out.iterdir()):
                if not child.is_dir():
                    continue
                sub = load_local_index(child)
                if sub:
                    local_index.update(sub)
        # juga muat root jika ada
        root_idx = load_local_index(out)
        for k,v in root_idx.items():
            local_index.setdefault(k,v)
        log(f"Mode split-by-kabupaten: index lokal dimuat dari folder kabupaten ({len(local_index)} anggota)", "INFO")
    else:
        local_index = load_local_index(out)

    if exclude_kabupaten:
        local_index = {mid: m for mid, m in local_index.items() if not is_excluded_member(m, exclude_kabupaten)}
    local_hash_by_id: Dict[Any, str] = {mid: member_data_hash(m) for mid, m in local_index.items()}

    # preload all_members dari local_index agar anggota_all.json hasil merge tetap lengkap
    if local_index:
        for mid, m in local_index.items():
            if mid in seen_ids:
                continue
            seen_ids.add(mid)
            all_members.append(m)
            member_by_id[mid] = m
        log(f"Data lokal dimuat: {len(all_members)} anggota", "INFO")
    elif all_json_path.exists():
        try:
            existing = json.loads(all_json_path.read_text(encoding="utf-8"))
            if isinstance(existing, list):
                for m in existing:
                    if not isinstance(m, dict):
                        continue
                    if exclude_kabupaten and is_excluded_member(m, exclude_kabupaten):
                        continue
                    mid = m.get("id")
                    if mid in seen_ids:
                        continue
                    seen_ids.add(mid)
                    all_members.append(m)
                    if mid is not None:
                        member_by_id[mid] = m
                if all_members:
                    log(f"Data lokal dimuat: {len(all_members)} anggota (dari anggota_all.json)", "INFO")
        except Exception as e:
            log(f"Tidak bisa baca anggota_all.json existing: {e}", "WARN")

    # Resume halaman: mode normal selalu resume; mode sync juga resume jika belum ada watermark (scan penuh pertama)
    resume_start = real_start
    if progress_path.exists():
        try:
            prog = json.loads(progress_path.read_text(encoding="utf-8"))
            done_page = int(prog.get("last_page_done") or 0)
            can_resume = False
            if (not sync_mode) and (not check_only) and prog.get("phase") in ("streaming", "fetch_list"):
                can_resume = True
            elif sync_mode and (not check_only) and (watermark_dt is None) and prog.get("phase") in ("sync", "sync-full"):
                can_resume = True
            if can_resume and done_page >= real_start:
                resume_start = max(real_start, done_page + 1)
                if resume_start > real_start:
                    log(f"Resume: lanjut dari halaman {resume_start} (halaman terakhir selesai: {done_page})", "INFO")
        except Exception:
            pass

    stats = {
        "ok": 0, "fail": 0, "none": 0, "members_processed": 0,
        "new": 0, "updated": 0, "unchanged": 0, "missing_attachments": 0,
        "checked": 0,
        "pages_scanned": 0,
        "skipped_excluded": 0,
    }
    failures: List[Dict[str, Any]] = []
    started = time.time()
    max_updated_dt_seen: Optional[datetime] = None
    fast_stopped = False

    thread_local = threading.local()

    def get_thread_session() -> requests.Session:
        s = getattr(thread_local, "session", None)
        if s is None:
            s = build_session()
            with login_lock:
                s.cookies.update(session.cookies)
            thread_local.session = s
        return s

    def process_member(member: Dict[str, Any]) -> Tuple[int, int, int, List[Dict[str, Any]]]:
        mout = resolve_out(out, member, split_by_kabupaten)
        save_member_json(mout, member)
        if skip_download:
            return (0, 0, 0, [])
        local_session = get_thread_session()
        res = download_member_attachments(local_session, mout, member, main_session=session, props_cache=props_cache)
        save_member_json(mout, member)  # simpan ulang (bisa terisi URL lampiran dari endpoint /dokumen)

        lok = lfail = lnone = 0
        ff: List[Dict[str, Any]] = []
        for item in res:
            if item["status"] == "ok":
                lok += 1
            elif item["status"] == "failed":
                lfail += 1
                ff.append({
                    "id": member.get("id"),
                    "nama": member_display_name(member),
                    "field": item["field"],
                    "label": item["label"],
                    "url": item["url"],
                    "error": item["error"],
                })
            else:
                lnone += 1
        return lok, lfail, lnone, ff

    def process_page_members(page_members: List[Dict[str, Any]], page_no: int, total_pages: int) -> None:
        if not page_members:
            return
        if skip_download:
            for m in page_members:
                save_member_json(out, m)
            with stats_lock:
                stats["members_processed"] += len(page_members)
            return

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(process_member, m): m for m in page_members}
            for fut in as_completed(futs):
                m = futs[fut]
                try:
                    lok, lfail, lnone, ff = fut.result()
                except Exception as e:
                    lok, lfail, lnone, ff = 0, 1, 0, [{
                        "id": m.get("id"), "nama": member_display_name(m),
                        "field": "_process", "label": "_process", "url": None, "error": str(e)
                    }]
                with stats_lock:
                    stats["ok"] += lok
                    stats["fail"] += lfail
                    stats["none"] += lnone
                    stats["members_processed"] += 1
                    failures.extend(ff)
                    done_now = stats["members_processed"]

                # log berkala (tidak terlalu spam)
                if done_now % 200 == 0:
                    elapsed = time.time() - started
                    rate = done_now / elapsed if elapsed > 0 else 0
                    pct = (len(all_members) / total * 100) if total else 0
                    eta = ((total - len(all_members)) / rate) if (rate > 0 and total and len(all_members) < total) else 0
                    log(f"Progres backup {len(all_members)}/{total} ({pct:.1f}%) | file OK: {stats['ok']} | gagal: {stats['fail']} | kosong: {stats['none']} | {rate:.1f} anggota/detik | ETA {fmt_dur(eta)}", "INFO")

    stop_early = False

    def fetch_one_page(page: int) -> Tuple[int, List[Dict[str, Any]], Optional[str]]:
        try:
            local_s = get_thread_session()
            # sinkronkan cookie sesi utama (jaga-jaga kalau baru re-login)
            try:
                sync_cookies_to(local_s, session)
            except Exception:
                pass
            props = props1 if page == 1 else fetch_page_props(local_s, page, props_cache)
            rows = ((props.get("anggota") or {}).get("data")) or []
            return page, rows, None
        except Exception as e:
            return page, [], str(e)

    def handle_page(page: int, rows: List[Dict[str, Any]]) -> bool:
        nonlocal stop_early, max_updated_dt_seen, fast_stopped
        if limit and len(all_members) >= limit:
            stop_early = True
            return False
        if not rows and page > 1:
            log(f"Halaman {page}/{real_end} kosong, proses fetch dihentikan.", "WARN")
            return False

        # Deteksi halaman "lama" untuk mode cepat (watermark updated_at)
        page_has_newer = False
        page_has_unknown_ts = False
        page_max_dt: Optional[datetime] = None
        for _m in rows:
            _dt = member_updated_dt(_m)
            if _dt is None:
                page_has_unknown_ts = True
            else:
                if page_max_dt is None or _dt > page_max_dt:
                    page_max_dt = _dt
                if max_updated_dt_seen is None or _dt > max_updated_dt_seen:
                    max_updated_dt_seen = _dt
                if (watermark_dt is None) or (_dt > watermark_dt):
                    page_has_newer = True
        page_all_old = bool(fast_mode and watermark_dt is not None and rows and (not page_has_newer) and (not page_has_unknown_ts))

        page_members: List[Dict[str, Any]] = []

        if page_all_old:
            stats["pages_scanned"] += 1
            log(f"Halaman {page}/{real_end} sudah lebih lama dari watermark ({dt_to_iso(watermark_dt)}). Stop cepat (data berikutnya lebih lama).", "OK")
            # simpan state watermark progresif
            if not check_only:
                state = {
                    "last_sync_at": dt_to_iso(datetime.now(timezone.utc)),
                    "last_max_updated_at": dt_to_iso(max_updated_dt_seen or watermark_dt),
                    "last_page_scanned": page,
                    "mode": "sync-fast",
                    "updated_at_local": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                save_sync_state(out, state)
            fast_stopped = True
            stop_early = True
            return False
        for m in rows:
            mid = m.get("id")
            if exclude_kabupaten and is_excluded_member(m, exclude_kabupaten):
                stats["skipped_excluded"] = stats.get("skipped_excluded", 0) + 1
                continue
            server_hash = member_data_hash(m)
            local_hash = local_hash_by_id.get(mid)
            is_new = mid not in seen_ids
            is_changed = (local_hash is not None and local_hash != server_hash)

            if is_new:
                seen_ids.add(mid)
                all_members.append(m)
                if mid is not None:
                    member_by_id[mid] = m
            else:
                if mid in member_by_id:
                    member_by_id[mid].update(m)
                else:
                    member_by_id[mid] = m

            need_process = False
            if check_only:
                stats["checked"] += 1
                if local_hash is None:
                    stats["new"] += 1
                elif is_changed:
                    stats["updated"] += 1
                else:
                    if check_attachments or full_scan:
                        complete, _missing = member_attachments_complete(out, m)
                        if not complete:
                            stats["missing_attachments"] += 1
                        else:
                            stats["unchanged"] += 1
                    else:
                        stats["unchanged"] += 1
            else:
                if local_hash is None:
                    need_process = True
                    stats["new"] += 1
                elif is_changed:
                    need_process = True
                    stats["updated"] += 1
                else:
                    if check_attachments or full_scan:
                        complete, _missing = member_attachments_complete(out, m)
                        if not complete:
                            need_process = True
                            stats["missing_attachments"] += 1
                        else:
                            stats["unchanged"] += 1
                    else:
                        stats["unchanged"] += 1

            if need_process and not check_only:
                page_members.append(m)
                if mid is not None:
                    local_hash_by_id[mid] = server_hash

            if limit and len(all_members) >= limit:
                break

        if not check_only:
            process_page_members(page_members, page, real_end)
            for m in page_members:
                try:
                    save_member_json(out, m)
                except Exception:
                    pass

        stats["pages_scanned"] += 1

        if page == 1 or page % 25 == 0 or page == real_end or (limit and len(all_members) >= limit):
            pct = (len(all_members) / total * 100) if total else 0
            elapsed = time.time() - started
            rate_pages = stats["pages_scanned"] / elapsed if elapsed > 0 else 0
            extra = f" | baru:{stats['new']} ubah:{stats['updated']} tetap:{stats['unchanged']} miss-lamp:{stats['missing_attachments']}" if (sync_mode or check_only) else ""
            log(
                f"Scan hal {page}/{real_end} ({pct:.1f}%) | server:{len(all_members)}/{total} | diproses:{stats['members_processed']} ok:{stats['ok']} gagal:{stats['fail']}{extra} | {rate_pages:.1f} hal/detik",
                "INFO",
            )

        if not check_only and (page == 1 or page % 10 == 0 or page == real_end):
            atomic_write_json(all_json_path, all_members)
            atomic_write_json(progress_path, {
                "phase": "sync" if sync_mode else "streaming",
                "last_page_done": page,
                "last_page": real_end,
                "total_reported": total,
                "collected": len(all_members),
                "members_processed": stats["members_processed"],
                "attachments_ok": stats["ok"],
                "attachments_fail": stats["fail"],
                "attachments_none": stats["none"],
                "new": stats["new"],
                "updated": stats["updated"],
                "unchanged": stats["unchanged"],
                "missing_attachments_detected": stats["missing_attachments"],
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })

        if limit and len(all_members) >= limit:
            log(f"Batas uji tercapai (--limit {limit}), berhenti lebih awal.", "WARN")
            stop_early = True
            return False
        return True

    # Fetch halaman paralel (prefetch), proses berurutan agar konsisten
    pages = list(range(resume_start, real_end + 1))
    if not pages:
        pass
    else:
        # handle page 1 dulu (sudah ada props1) agar cepat
        # lalu prefetch sisanya paralel
        max_page_workers = max(1, min(int(page_workers or 1), 10))
        if max_page_workers == 1 or len(pages) <= 2:
            for page in pages:
                _p, rows, err = fetch_one_page(page)
                if err:
                    log(f"Gagal ambil halaman {page}: {err}", "ERROR")
                    raise RuntimeError(f"Gagal ambil halaman {page}: {err}")
                if not handle_page(page, rows):
                    break
                if page < real_end and delay > 0:
                    time.sleep(delay)
        else:
            # prefetch dengan window
            from collections import deque
            pending = deque(pages)
            in_flight: Dict[Any, int] = {}
            results: Dict[int, Tuple[List[Dict[str, Any]], Optional[str]]] = {}
            next_to_process = pages[0]

            def submit_next(ex):
                while len(in_flight) < max_page_workers and pending:
                    pg = pending.popleft()
                    fut = ex.submit(fetch_one_page, pg)
                    in_flight[fut] = pg

            with ThreadPoolExecutor(max_workers=max_page_workers) as page_ex:
                submit_next(page_ex)
                while in_flight:
                    done_fut = None
                    for fut in as_completed(list(in_flight.keys()), timeout=None):
                        done_fut = fut
                        break
                    if done_fut is None:
                        continue
                    pg = in_flight.pop(done_fut)
                    _p, rows, err = done_fut.result()
                    results[pg] = (rows, err)
                    submit_next(page_ex)

                    # proses berurutan halaman yang sudah siap
                    while next_to_process in results:
                        rows2, err2 = results.pop(next_to_process)
                        if err2:
                            log(f"Gagal ambil halaman {next_to_process}: {err2}", "ERROR")
                            raise RuntimeError(f"Gagal ambil halaman {next_to_process}: {err2}")
                        cont = handle_page(next_to_process, rows2)
                        # cari next page in list
                        try:
                            idx_n = pages.index(next_to_process)
                        except ValueError:
                            idx_n = -1
                        if not cont:
                            # drain
                            for f in list(in_flight.keys()):
                                f.cancel()
                            in_flight.clear()
                            pending.clear()
                            results.clear()
                            stop_early = True
                            break
                        if idx_n >= 0 and idx_n + 1 < len(pages):
                            next_to_process = pages[idx_n + 1]
                        else:
                            next_to_process = None
                            break
                        if delay > 0:
                            time.sleep(min(delay, 0.05))
                    if stop_early or next_to_process is None:
                        break

    # Pastikan semua member yang terkumpul punya JSON tersimpan (skip di mode check)
    if not check_only:
        has_changes = bool(stats.get("new", 0) or stats.get("updated", 0) or stats.get("members_processed", 0) or stats.get("missing_attachments", 0))
        should_write_all = has_changes or (not fast_stopped)

        if should_write_all:
            missing_json_count = 0
            for m in all_members:
                pjson = local_member_json_path(out, m)
                if not pjson.exists():
                    missing_json_count += 1
            if missing_json_count > 0:
                log(f"Menyimpan JSON per-anggota yang belum ada: {missing_json_count} file...", "STEP")
                saved_n = 0
                for i, m in enumerate(all_members, 1):
                    pjson = local_member_json_path(out, m)
                    if not pjson.exists():
                        try:
                            save_member_json(out, m)
                            saved_n += 1
                        except Exception:
                            pass
                    if i % 5000 == 0 or i == len(all_members):
                        log(f"Sinkron JSON: {i}/{len(all_members)} (baru disimpan: {saved_n})", "INFO")
            if split_by_kabupaten:
                by_kab: Dict[str, List[Dict[str, Any]]] = {}
                for mm in all_members:
                    kab = sanitize_name(mm.get('kabupaten') or 'TANPA_KABUPATEN', 100)
                    by_kab.setdefault(kab, []).append(mm)
                for kab, items in by_kab.items():
                    kab_dir = out / kab
                    kab_dir.mkdir(parents=True, exist_ok=True)
                    atomic_write_json(kab_dir / 'anggota_all.json', items)
                log(f"anggota_all.json per-kabupaten disimpan: {len(by_kab)} folder", "INFO")
            else:
                atomic_write_json(all_json_path, all_members)
        else:
            log("Tidak ada perubahan baru (watermark). Skip tulis ulang anggota_all.json.", "INFO")
    # Simpan watermark sync untuk run berikutnya (biar cepat)
    if (not check_only) and (not fast_stopped):
        # full scan / scan selesai normal: pakai max updated_at yang terlihat
        new_watermark = max_updated_dt_seen or watermark_dt
        state = {
            "last_sync_at": dt_to_iso(datetime.now(timezone.utc)),
            "last_max_updated_at": dt_to_iso(new_watermark),
            "last_mode": "sync-full" if (sync_mode and not fast_mode) else ("sync-fast" if sync_mode else "streaming"),
            "total_server_at_sync": total,
            "updated_at_local": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        save_sync_state(out, state)
        if new_watermark:
            log(f"Watermark sync disimpan: {dt_to_iso(new_watermark)} (run berikutnya akan lebih cepat)", "INFO")

    elapsed = time.time() - started
    if check_only:
        log(f"Cek selesai dalam {fmt_dur(elapsed)}. Server: {len(all_members)}/{total} | baru:{stats['new']} berubah:{stats['updated']} lampiran-kurang:{stats['missing_attachments']} tetap:{stats['unchanged']}", "OK")
    else:
        extra = " | mode cepat (watermark)" if fast_stopped else ""
        log(f"Selesai dalam {fmt_dur(elapsed)}{extra}. Terkumpul: {len(all_members)}/{total} | baru:{stats['new']} berubah:{stats['updated']} tetap:{stats['unchanged']} | file ok:{stats['ok']} gagal:{stats['fail']}", "OK")

    return all_members, props1, {"total": total, "last_page": last_page, "per_page": per_page}, stats, failures
def verify_member_files(base_out: Path, m: Dict[str, Any]) -> Dict[str, Any]:
    folder = member_folder(base_out, m)
    stem = member_file_stem(m)
    json_path = folder / f"{stem} - data.json"
    missing = []
    present = []

    if not json_path.exists():
        missing.append("data.json")

    for field, label in ATTACHMENT_FIELDS:
        val = m.get(field)
        if not val:
            continue
        found = False
        for p in folder.glob(f"{stem} - {label}.*"):
            if p.is_file() and p.stat().st_size > 100 and p.suffix != ".part":
                found = True
                present.append(str(p.relative_to(base_out)))
                break
        if not found:
            missing.append(f"lampiran:{field}")

    return {"id": m.get("id"), "nama": member_display_name(m), "missing": missing, "ok": len(missing) == 0}


def main() -> None:
    try:
        _main()
    except KeyboardInterrupt:
        log("Proses dihentikan oleh pengguna (Ctrl+C).", "WARN")
        log("Aman: jalankan ulang perintah yang sama untuk melanjutkan. File yang sudah terunduh akan di-skip.", "INFO")
        sys.exit(130)


def wilayah_slug_from_props(props: Dict[str, Any], email: str) -> str:
    wilayah = props.get("wilayah") or {}
    kab = (wilayah.get("kabupaten") or "").strip()
    prov = (wilayah.get("provinsi") or "").strip()
    nama = ""
    if kab:
        nama = kab
    elif prov:
        nama = prov
    else:
        # fallback ke nama user / email
        user = (props.get("auth") or {}).get("user") or {}
        nama = (user.get("nama_lengkap") or user.get("name") or email.split("@")[0] or "wilayah")
    return sanitize_name(nama, max_len=80) or "wilayah"


def _main() -> None:
    ap = argparse.ArgumentParser(
        description="ASLINMAS Backup & Sync Tool (DPD Jatim) - backup/sinkronisasi data anggota + lampiran.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--output", default="backup_aslinmas", help="Folder output dasar")
    ap.add_argument("--email", default=None, help="Email login admin wilayah (mode single akun)")
    ap.add_argument("--password", default=None, help="Password login admin wilayah (mode single akun)")
    ap.add_argument("--all", action="store_true", help="Proses SEMUA akun admin_wilayah dari --accounts-file")
    ap.add_argument("--accounts-file", default="login aslinmas.txt", help="File sumber akun (JSON) untuk mode --all")
    ap.add_argument("--only", default=None, help="Filter akun (comma-separated email/username), contoh: nganjuk@aslinmas.id,surabaya@aslinmas.id")
    ap.add_argument("--sync", action="store_true", help="Mode sinkronisasi: scan server, unduh hanya data/lampiran yang baru/berubah/belum ada")
    ap.add_argument("--check", action="store_true", help="Cek perbedaan dengan server saja (tanpa download/tulis)")
    ap.add_argument("--full-scan", action="store_true", help="Paksa scan semua halaman (abaikan watermark update terakhir). Berguna jika ingin verifikasi total.")
    ap.add_argument("--check-attachments", action="store_true", help="Cek juga kelengkapan lampiran untuk data yang tidak berubah (lebih lambat).")
    ap.add_argument("--workers", type=int, default=9, help="Jumlah worker download paralel lampiran")
    ap.add_argument("--page-workers", type=int, default=14, help="Jumlah worker paralel untuk scan/fetch halaman (lebih cepat)")
    ap.add_argument("--delay", type=float, default=0.05, help="Jeda antar proses halaman (detik)")
    ap.add_argument("--skip-download", action="store_true", help="Hanya simpan JSON, tanpa unduh lampiran")
    ap.add_argument("--start-page", type=int, default=1)
    ap.add_argument("--end-page", type=int, default=None)
    ap.add_argument("--retry-failed", type=int, default=2, help="Jumlah putaran retry untuk lampiran gagal")
    ap.add_argument("--limit", type=int, default=None, help="Batasi jumlah anggota per akun (uji coba)")
    ap.add_argument("--exclude-kabupaten", default=",".join(DEFAULT_EXCLUDE_KABUPATEN), help="Daftar kabupaten yang dikecualikan (comma-separated, nama persis). Default: kosong (semua disinkronkan)")
    ap.add_argument("--no-default-exclude", action="store_true", help="Jangan pakai exclude kabupaten default")
    args = ap.parse_args()

    # Default: jika --all tidak dipakai dan email tidak diberi, pakai default lama (nganjuk) agar kompatibel
    if not args.all and not args.email:
        args.email = DEFAULT_ADMIN_EMAIL
    if not args.all and args.email and not args.password:
        # jika email diberi tapi password tidak, coba cari dari accounts-file; fallback default kalau nganjuk
        if args.email.lower() == DEFAULT_ADMIN_EMAIL.lower():
            args.password = DEFAULT_ADMIN_PASSWORD
        else:
            args.password = None

    base_out = Path(args.output)
    base_out.mkdir(parents=True, exist_ok=True)

    # Bangun daftar akun yang akan diproses
    accounts: List[Dict[str, str]] = []
    if args.all:
        accounts_path = Path(args.accounts_file)
        if not accounts_path.is_absolute():
            # cari relatif ke cwd, lalu relatif ke lokasi script
            cand = Path.cwd() / accounts_path
            if not cand.exists():
                cand = Path(__file__).resolve().parent / accounts_path
            accounts_path = cand
        if not accounts_path.exists():
            log(f"File akun tidak ditemukan: {accounts_path}", "ERROR")
            sys.exit(1)
        accounts = load_accounts_from_file(accounts_path)
        if not accounts:
            log(f"Tidak ada akun valid di {accounts_path}", "ERROR")
            sys.exit(1)
        log_header("DAFTAR AKUN (MODE --all)")
        log_kv("Sumber akun", accounts_path)
        log_kv("Jumlah akun", len(accounts))
    else:
        if not args.email or not args.password:
            log("Untuk mode single akun, sertakan --email dan --password (atau pakai --all).", "ERROR")
            sys.exit(1)
        accounts = [{"email": args.email, "password": args.password, "wilayah": "", "user_id": None}]

    # Filter --only
    if args.only:
        wanted = {x.strip().lower() for x in args.only.split(",") if x.strip()}
        before = len(accounts)
        accounts = [a for a in accounts if a["email"].lower() in wanted or a["email"].split("@")[0].lower() in wanted]
        log(f"Filter --only: {len(accounts)}/{before} akun dipilih", "INFO")
        if not accounts:
            log("Tidak ada akun yang cocok dengan filter --only.", "ERROR")
            sys.exit(1)

    # Mode default yang aman & cepat: kalau user minta --sync/--check, pakai itu.
    # Kalau tidak disebut, tetap jalankan mode normal (kompatibel) tapi dengan resume yang sudah ada.
    sync_mode = bool(args.sync or args.check)
    check_only = bool(args.check)

    # exclude kabupaten
    exclude_kabupaten = set()
    if not args.no_default_exclude:
        raw_ex = args.exclude_kabupaten or ""
        exclude_kabupaten = {_norm_name(x) for x in raw_ex.split(",") if _norm_name(x)}
    if exclude_kabupaten:
        log_kv("Exclude kabupaten aktif", ", ".join(sorted(exclude_kabupaten)))

    global ADMIN_EMAIL, ADMIN_PASSWORD

    started_all = time.time()
    summary_rows: List[Dict[str, Any]] = []
    had_error = False

    for idx, acc in enumerate(accounts, 1):
        email = acc["email"]
        password = acc["password"]
        ADMIN_EMAIL = email
        ADMIN_PASSWORD = password

        log_header(f"AKUN {idx}/{len(accounts)}: {email}")
        if acc.get("wilayah"):
            log_kv("Wilayah (login file)", acc.get("wilayah"))

        session = build_session()
        try:
            props1 = do_login(session, email, password)
        except Exception as e:
            log(f"Gagal login untuk {email}: {e}", "ERROR")
            summary_rows.append({
                "email": email, "wilayah": acc.get("wilayah") or "", "status": "LOGIN_GAGAL",
                "server": 0, "local": 0, "new": 0, "updated": 0, "missing_att": 0, "ok": 0, "fail": 0, "error": str(e),
            })
            had_error = True
            continue

        wilayah_slug = wilayah_slug_from_props(props1, email)
        out = base_out
        log_kv("Mode output", "SPLIT per-kabupaten (langsung ke folder kabupaten di output)")
        out.mkdir(parents=True, exist_ok=True)
        log_kv("Folder output", out.resolve())
        log_kv("Rekap wilayah", wilayah_slug)

        # Bersihkan folder kabupaten yang dikecualikan (jika ada)
        if exclude_kabupaten:
            # cari folder yang cocok di bawah out
            to_remove = []
            if out.exists():
                for child in out.iterdir():
                    if not child.is_dir():
                        continue
                    if _norm_name(child.name) in exclude_kabupaten:
                        to_remove.append(child)
            if to_remove:
                if check_only:
                    log(f"Mode check: ditemukan {len(to_remove)} folder exclude yang akan dihapus saat sync: {[p.name for p in to_remove]}", "WARN")
                else:
                    for pth in to_remove:
                        log(f"Menghapus folder exclude: {pth}", "WARN")
                        shutil.rmtree(pth)
                    log(f"Folder exclude dibersihkan: {len(to_remove)} folder", "OK")

        try:
            all_members, props1, info, stream_stats, all_failures = collect_and_backup_streaming(
                session=session,
                out=out,
                start_page=args.start_page,
                end_page=args.end_page,
                delay=args.delay,
                limit=args.limit,
                workers=args.workers,
                skip_download=args.skip_download or check_only,
                login_email=email,
                login_password=password,
                sync_mode=sync_mode,
                check_only=check_only,
                page_workers=args.page_workers,
                exclude_kabupaten=exclude_kabupaten,
                split_by_kabupaten=True,
                full_scan=bool(args.full_scan),
                check_attachments=bool(args.check_attachments),
            )
        except Exception as e:
            log(f"Gagal memproses akun {email}: {e}", "ERROR")
            summary_rows.append({
                "email": email, "wilayah": wilayah_slug, "status": "ERROR",
                "server": 0, "local": 0, "new": 0, "updated": 0, "missing_att": 0, "ok": 0, "fail": 0, "error": str(e),
            })
            had_error = True
            continue

        total = info["total"]
        last_page = info["last_page"]
        total_ok = stream_stats.get("ok", 0)
        total_fail = stream_stats.get("fail", 0)
        total_none = stream_stats.get("none", 0)
        all_json_path = out / "anggota_all.json"

        # Retry pass untuk yang gagal (skip saat check_only)
        if (not check_only) and (not args.skip_download) and all_failures:
            thread_local = threading.local()
            def get_thread_session() -> requests.Session:
                s = getattr(thread_local, "session", None)
                if s is None:
                    s = build_session()
                    with login_lock:
                        s.cookies.update(session.cookies)
                    thread_local.session = s
                return s

            retry_round = 0
            remaining_failures = list(all_failures)
            while remaining_failures and retry_round < max(0, args.retry_failed):
                retry_round += 1
                log_header(f"RETRY LAMPIRAN GAGAL (PUTARAN {retry_round}/{args.retry_failed})")
                log(f"Item gagal yang akan dicoba ulang: {len(remaining_failures)}", "WARN")
                seen_fail = set()
                uniq = []
                for f in remaining_failures:
                    k = (f.get("id"), f.get("field"))
                    if k in seen_fail:
                        continue
                    seen_fail.add(k)
                    uniq.append(f)
                remaining_failures = []

                member_by_id = {m.get("id"): m for m in all_members}
                ids_to_retry = []
                for f in uniq:
                    mid = f.get("id")
                    if mid in member_by_id and mid not in ids_to_retry:
                        ids_to_retry.append(mid)

                retry_ok = 0
                retry_fail_count = 0
                for ridx, mid in enumerate(ids_to_retry, 1):
                    m = member_by_id[mid]
                    local_session = get_thread_session()
                    try:
                        sync_cookies_to(local_session, session)
                    except Exception:
                        pass
                    res = download_member_attachments(local_session, out, m, main_session=session, props_cache={"email": email, "password": password, "last_props": props1})
                    save_member_json(out, m)
                    for item in res:
                        if (mid, item["field"]) not in seen_fail:
                            continue
                        if item["status"] == "ok":
                            retry_ok += 1
                            total_fail = max(0, total_fail - 1)
                            total_ok += 1
                        elif item["status"] == "failed":
                            retry_fail_count += 1
                            remaining_failures.append({
                                "id": mid, "nama": member_display_name(m),
                                "field": item["field"], "label": item["label"],
                                "url": item["url"], "error": item["error"],
                            })
                    if ridx % 100 == 0 or ridx == len(ids_to_retry):
                        log(f"Retry progres {ridx}/{len(ids_to_retry)} | pulih: {retry_ok} | masih gagal: {retry_fail_count}", "INFO")
                    time.sleep(0.03)
            all_failures = remaining_failures
            if all_failures:
                log(f"Sisa item lampiran gagal setelah retry: {len(all_failures)}", "WARN")
            else:
                log("Semua item lampiran yang gagal sudah pulih setelah retry.", "OK")

        # Verifikasi akhir
        def run_verification():
            missing_json_local = []
            missing_attachments_local = []
            for m in all_members:
                v = verify_member_files(out, m)
                if not v["ok"]:
                    if "data.json" in v["missing"]:
                        missing_json_local.append({"id": v["id"], "nama": v["nama"]})
                    att_missing = [x for x in v["missing"] if x.startswith("lampiran:")]
                    if att_missing:
                        missing_attachments_local.append({"id": v["id"], "nama": v["nama"], "missing": att_missing})
            return missing_json_local, missing_attachments_local

        if not check_only:
            log_header("VERIFIKASI HASIL")
            missing_json, missing_attachments = run_verification()

            # Auto-retry download untuk attachment yang masih missing (maks 2 putaran)
            if (not args.skip_download) and missing_attachments:
                for fix_round in range(1, 3):
                    log(f"Ditemukan {len(missing_attachments)} anggota dengan lampiran belum lengkap. Auto-download ulang (putaran {fix_round}/2)...", "WARN")
                    member_by_id = {m.get("id"): m for m in all_members}
                    fix_ids = [x["id"] for x in missing_attachments if x.get("id") in member_by_id]
                    local_session = build_session()
                    with login_lock:
                        local_session.cookies.update(session.cookies)
                    for i, mid in enumerate(fix_ids, 1):
                        m = member_by_id[mid]
                        save_member_json(out, m)
                        download_member_attachments(local_session, out, m, main_session=session, props_cache={"email": email, "password": password, "last_props": props1})
                        if i % 200 == 0 or i == len(fix_ids):
                            log(f"Perbaikan progres {i}/{len(fix_ids)}", "INFO")
                        time.sleep(0.02)
                    missing_json, missing_attachments = run_verification()
                    if not missing_attachments:
                        log("Semua lampiran yang sempat kurang sudah berhasil dilengkapi.", "OK")
                        break
                    log(f"Sisa lampiran belum lengkap: {len(missing_attachments)}", "WARN")
        else:
            # check_only: hitung missing dari local
            missing_json, missing_attachments = run_verification()

        report = {
            "base_url": BASE_URL,
            "akun": email,
            "wilayah": (props1.get("wilayah") if isinstance(props1, dict) else None),
            "mode": "check" if check_only else ("sync" if sync_mode else "full"),
            "total_reported_by_server": total,
            "total_collected": len(all_members),
            "total_pages": last_page,
            "json_saved": len(all_members) - len(missing_json),
            "json_missing": missing_json,
            "attachments_ok": total_ok,
            "attachments_failed_items": len(all_failures) if (not args.skip_download) else 0,
            "attachments_missing": missing_attachments,
            "attachments_missing_count": len(missing_attachments),
            "download_skipped": bool(args.skip_download or check_only),
            "workers": args.workers,
            "sync_stats": {
                "new": stream_stats.get("new", 0),
                "updated": stream_stats.get("updated", 0),
                "unchanged": stream_stats.get("unchanged", 0),
                "missing_attachments_detected": stream_stats.get("missing_attachments", 0),
            },
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "output_dir": str(out.resolve()),
        }
        if not check_only:
            atomic_write_json(out / "backup_meta.json", report)
            if missing_attachments:
                atomic_write_json(out / "lampiran_missing.json", missing_attachments)
            elif (out / "lampiran_missing.json").exists():
                try: (out / "lampiran_missing.json").unlink()
                except Exception: pass
            if (not args.skip_download) and all_failures:
                atomic_write_json(out / "gagal_unduh.json", all_failures)
            elif (out / "gagal_unduh.json").exists():
                try: (out / "gagal_unduh.json").unlink()
                except Exception: pass

        # ringkasan akun
        log_header("RINGKASAN AKUN")
        log_kv("Akun", email)
        log_kv("Wilayah", report.get('wilayah'))
        log_kv("Total server", total)
        log_kv("Terkumpul", len(all_members))
        log_kv("Baru (server)", stream_stats.get("new", 0))
        log_kv("Berubah", stream_stats.get("updated", 0))
        log_kv("Tidak berubah", stream_stats.get("unchanged", 0))
        log_kv("Lampiran kurang", len(missing_attachments))
        if stream_stats.get("skipped_excluded", 0):
            log_kv("Dikecualikan (kabupaten)", stream_stats.get("skipped_excluded", 0))
        if not args.skip_download and not check_only:
            log_kv("Lampiran OK (download)", total_ok)
            log_kv("Item gagal (akhir)", len(all_failures))
        log_kv("Folder output", out.resolve())

        status = "OK"
        if (not check_only) and (missing_json or ((not args.skip_download) and missing_attachments)):
            status = "INCOMPLETE"
            had_error = True
        summary_rows.append({
            "email": email,
            "wilayah": wilayah_slug,
            "status": status,
            "server": total,
            "local": len(all_members),
            "new": stream_stats.get("new", 0),
            "updated": stream_stats.get("updated", 0),
            "missing_att": len(missing_attachments),
            "ok": total_ok,
            "fail": len(all_failures),
            "error": "",
        })

        # simpan ringkasan global progresif
        global_report = {
            "mode": "check" if check_only else ("sync" if sync_mode else "full"),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "accounts_total": len(accounts),
            "accounts_processed": len(summary_rows),
            "duration_sec": int(time.time() - started_all),
            "results": summary_rows,
        }
        atomic_write_json(base_out / "_sync_report.json", global_report)

    # Ringkasan global
    elapsed_all = time.time() - started_all
    log_header("RINGKASAN GLOBAL")
    log_kv("Mode", "CHECK" if check_only else ("SYNC" if sync_mode else "FULL"))
    log_kv("Akun diproses", f"{len(summary_rows)}/{len(accounts)}")
    log_kv("Durasi total", fmt_dur(elapsed_all))
    log_kv("Laporan global", (base_out / "_sync_report.json").resolve())

    # tabel ringkas
    if summary_rows:
        log("", "INFO")
        header = f"{'STATUS':<12} {'SERVER':>7} {'LOKAL':>7} {'BARU':>6} {'UBAH':>6} {'MISS':>6}  WILAYAH / AKUN"
        log(header, "INFO")
        log("-" * min(120, len(header) + 30), "INFO")
        for r in summary_rows:
            line = f"{r['status']:<12} {str(r['server']):>7} {str(r['local']):>7} {str(r['new']):>6} {str(r['updated']):>6} {str(r['missing_att']):>6}  {r['wilayah']} ({r['email']})"
            level = "OK" if r["status"] == "OK" else ("WARN" if r["status"] == "INCOMPLETE" else "ERROR")
            log(line, level)
        if any(r.get("error") for r in summary_rows):
            log("Ada akun yang gagal diproses. Cek kolom status/error di _sync_report.json.", "WARN")

    if had_error:
        sys.exit(2)

    if check_only:
        log("CEK SELESAI: tidak ada perubahan yang ditulis (mode --check).", "DONE")
    elif sync_mode:
        log("SYNC SELESAI: semua akun diproses, data/lampiran yang berbeda/belum ada sudah disinkronkan.", "DONE")
    else:
        log("BACKUP SELESAI.", "DONE")


if __name__ == "__main__":
    main()
