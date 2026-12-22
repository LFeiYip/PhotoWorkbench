#!/usr/bin/env python3
"""
iPhoneAutoArchive — iPhone USB / DCIM 照片自动提取与智能归档工具
----------------------------------------------------------------
解决痛点：iPhone 接数据线到 Windows 时会生成几十个按月/编号拆散的日期文件夹
（如 202501__、202502__、100APPLE），手动拷贝极易漏拷或重复。

核心能力：
1. 自动识别通过 USB 接入的 Apple iPhone（Windows MTP/WPD 协议）或本地 DCIM 目录；
2. 自动穿透所有日期子文件夹，支持增量扫描（跳过已导入旧图，只拷新拍增量）；
3. 零依赖精准识别拍摄年份（支持 JPG EXIF、HEIC/DNG 二进制 EXIF、MOV/MP4 原子时间、目录名提示）；
4. 自动智能分流到你的现有目录架构：
   - 真实拍照 & 普通视频 -> 02_手机照片/<YYYY>/
   - iPhone 截屏 (PNG/Screenshot) -> 02_手机照片/手机截图与聊天保存/手机截图/
   - Live Photo 实况短片 (.mov) -> 02_手机照片/原况视频_LivePhotos/（可配置）
   - .aae 苹果编辑描述文件 -> 自动跳过（可配置）
5. 双重防重（传输前按历史+目标名大小预跳过，传输后 SHA-256 精确校验，绝不覆盖，永不删手机原图）。
"""

import argparse
import asyncio
import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from PIL import Image

try:
    import av as pyav
    HAS_PYAV = True
except Exception:
    HAS_PYAV = False

try:
    from pymobiledevice3 import usbmux as pmd_usbmux
    from pymobiledevice3.lockdown import create_using_usbmux as pmd_create_lockdown
    from pymobiledevice3.services.afc import AfcService as PmdAfcService
    HAS_AFC = True
except Exception:
    HAS_AFC = False

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
STAGING_DIR = DATA_DIR / "staging"
WEB_DIR = APP_DIR / "web"
DB_PATH = DATA_DIR / "import_history.db"
CONFIG_PATH = DATA_DIR / "config.json"
LOG_PATH = DATA_DIR / "import_log.jsonl"
MTP_PS1 = APP_DIR / "mtp_bridge.ps1"

DEFAULT_CONFIG = {
    "photo_root": r"C:\Users\10508\OneDrive\圖片\02_手机照片",
    "screenshot_dir": r"C:\Users\10508\OneDrive\圖片\02_手机照片\手机截图与APP保存\手机截图",
    "livephoto_dir": r"C:\Users\10508\OneDrive\圖片\02_手机照片\原况视频_LivePhotos",
    "separate_screenshots": True,
    "livephoto_mode": "dedicated",  # dedicated | with_photo | skip
    "skip_aae": True,
    "dedup_target": True,
    "delete_source_after_import": False,
}

PHOTO_EXTS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".dng", ".webp", ".gif", ".tif", ".tiff"}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".3gp"}
SKIP_EXTS_DEFAULT = {".aae", ".thm", ".ini", ".db", ".ds_store"}
NAME_SS_RE = re.compile(r"(screenshot|截屏|螢幕擷取|screen_shot)", re.IGNORECASE)


def load_config() -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    merged = load_config()
    merged.update(cfg)
    CONFIG_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    return merged


def init_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS imports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            device_name TEXT NOT NULL,
            rel_folder TEXT NOT NULL,
            orig_name TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            category TEXT NOT NULL,
            capture_year TEXT NOT NULL,
            dest_path TEXT NOT NULL,
            imported_at TEXT NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_imp_dev ON imports(device_name, orig_name, size_bytes);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_imp_sha ON imports(sha256);")
    conn.commit()
    return conn


def append_log(entry: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.datetime.now().isoformat(timespec="seconds"), **entry}
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(2 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def send_local_files_to_recycle_bin(paths: List[str]) -> List[str]:
    """Safely send verified local source files to Windows Recycle Bin."""
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return []
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    ps_tmp = DATA_DIR / f"_tmp_src_recycle_{ts}.ps1"
    lines = ["Add-Type -AssemblyName Microsoft.VisualBasic"]
    for p in existing:
        esc = p.replace("'", "''")
        lines.append(
            f"if (Test-Path -LiteralPath '{esc}') {{ "
            f"[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile('{esc}', 'OnlyErrorDialogs', 'SendToRecycleBin') }}"
        )
    ps_tmp.write_text("\n".join(lines), encoding="utf-8-sig")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_tmp)],
            check=True,
        )
    finally:
        ps_tmp.unlink(missing_ok=True)
    return [p for p in existing if not os.path.exists(p)]


# ----------------------------
# Zero-Dependency Metadata & Date Extraction (JPG / HEIC / DNG / MOV / MP4 / PNG)
# ----------------------------
def extract_year_from_jpeg_or_png(path: Path) -> Tuple[Optional[str], bool, bool]:
    """Returns (year_or_None, has_camera_exif, is_ios_screenshot_tag)."""
    has_camera = False
    is_ss_tag = False
    year = None
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            if exif:
                make = str(exif.get(271, "") or "").strip()
                model = str(exif.get(272, "") or "").strip()
                dt_str = None
                try:
                    ifd = exif.get_ifd(0x8769)
                    if ifd:
                        if any(k in ifd for k in (33434, 33437, 34855, 37386)):
                            has_camera = True
                        dt_str = ifd.get(36867) or ifd.get(36868)
                        uc = str(ifd.get(37510, "") or "")
                        if "screenshot" in uc.lower():
                            is_ss_tag = True
                except Exception:
                    pass
                if not dt_str:
                    dt_str = exif.get(36867) or exif.get(306)
                if make or model:
                    if not is_ss_tag and path.suffix.lower() != ".png":
                        has_camera = True
                if dt_str and isinstance(dt_str, str):
                    m = re.match(r"(\d{4}):(\d{2}):(\d{2})", dt_str.strip())
                    if m and 2000 <= int(m.group(1)) <= 2030:
                        year = m.group(1)
    except Exception:
        pass
    return year, has_camera, is_ss_tag


def extract_year_from_heic_bytes(path: Path) -> Optional[str]:
    """Read standard ASCII EXIF timestamp YYYY:MM:DD HH:MM:SS embedded in HEIC/DNG."""
    try:
        with open(path, "rb") as f:
            head = f.read(512 * 1024)
        matches = re.findall(rb"(20[0-2]\d):([01]\d):([0-3]\d) [0-2]\d:[0-5]\d:[0-5]\d", head)
        for yr_b, mo_b, dy_b in matches:
            yr, mo, dy = int(yr_b), int(mo_b), int(dy_b)
            if 2005 <= yr <= 2030 and 1 <= mo <= 12 and 1 <= dy <= 31:
                return str(yr)
    except Exception:
        pass
    return None


def parse_iso_datetime(val: str) -> Optional[datetime.datetime]:
    s = str(val or "").strip()
    if not s:
        return None
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            if dt.utcoffset() == datetime.timedelta(0):
                dt = dt.astimezone()
            dt = dt.replace(tzinfo=None)
        if 2005 <= dt.year <= 2030:
            return dt
    except Exception:
        pass
    m = re.match(r"(\d{4})[-:](\d{2})[-:](\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?", s)
    if m and 2005 <= int(m.group(1)) <= 2030:
        return datetime.datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)),
            int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0),
        )
    return None


def extract_true_datetime(path: Path) -> Tuple[Optional[datetime.datetime], Optional[str]]:
    """
    Extract TRUE capture / media creation datetime from embedded metadata (never falls back to file mtime).
    Supports: MOV/MP4/M4V/3GP/MKV/AVI (PyAV + binary), JPG/TIFF/PNG/WEBP (EXIF), HEIC/DNG (EXIF bytes), LIVP (inner zip), filename timestamp.
    """
    ext = path.suffix.lower()

    # 1. Video containers via PyAV (FFmpeg) — exact match to Windows "创建媒体日期"
    if ext in (VIDEO_EXTS | {".mkv", ".avi", ".wmv"}):
        if HAS_PYAV:
            try:
                with pyav.open(str(path)) as c:
                    meta = dict(c.metadata or {})
                    for key in ("com.apple.quicktime.creationdate", "creation_time", "date"):
                        if meta.get(key):
                            dt = parse_iso_datetime(meta[key])
                            if dt:
                                return dt, key
                    for s in c.streams:
                        smeta = s.metadata or {}
                        if smeta.get("creation_time"):
                            dt = parse_iso_datetime(smeta["creation_time"])
                            if dt:
                                return dt, "stream.creation_time"
            except Exception:
                pass
        # Binary MOV/MP4 fallback
        yr_bin = extract_year_from_mov_mp4(path)
        if yr_bin:
            return datetime.datetime(int(yr_bin), 1, 1), "atom.mvhd"

    # 2. Standard image EXIF via Pillow
    elif ext in {".jpg", ".jpeg", ".tif", ".tiff", ".png", ".webp"}:
        try:
            with Image.open(path) as im:
                exif = im.getexif()
                if exif:
                    dt_str = None
                    try:
                        ifd = exif.get_ifd(0x8769)
                        if ifd:
                            dt_str = ifd.get(36867) or ifd.get(36868)
                    except Exception:
                        pass
                    if not dt_str:
                        dt_str = exif.get(36867) or exif.get(306)
                    if dt_str and isinstance(dt_str, str):
                        dt = parse_iso_datetime(dt_str)
                        if dt:
                            return dt, "exif.DateTimeOriginal"
        except Exception:
            pass

    # 3. HEIC / HEIF / DNG embedded ASCII EXIF timestamp (check head + tail 512KB)
    elif ext in {".heic", ".heif", ".dng"}:
        try:
            sz = path.stat().st_size
            with open(path, "rb") as f:
                blob = f.read(min(sz, 512 * 1024))
                if sz > 512 * 1024:
                    f.seek(max(0, sz - 512 * 1024))
                    blob += f.read(512 * 1024)
            matches = re.findall(rb"(20[0-2]\d):([01]\d):([0-3]\d) ([0-2]\d):([0-5]\d):([0-5]\d)", blob)
            for parts in matches:
                yr, mo, dy, hh, mm, ss = (int(x) for x in parts)
                if 2005 <= yr <= 2030 and 1 <= mo <= 12 and 1 <= dy <= 31:
                    return datetime.datetime(yr, mo, dy, min(hh, 23), min(mm, 59), min(ss, 59)), "heic.exif"
        except Exception:
            pass

    # 4. LIVP (Live Photo zip container)
    elif ext == ".livp":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                for zi in zf.infolist():
                    if zi.filename.lower().endswith((".heic", ".jpg", ".jpeg")):
                        data = zf.read(zi.filename)[:512 * 1024]
                        m = re.search(rb"(20[0-2]\d):([01]\d):([0-3]\d) ([0-2]\d):([0-5]\d):([0-5]\d)", data)
                        if m:
                            yr, mo, dy, hh, mm, ss = (int(x) for x in m.groups())
                            if 2005 <= yr <= 2030 and 1 <= mo <= 12 and 1 <= dy <= 31:
                                return datetime.datetime(yr, mo, dy, min(hh, 23), min(mm, 59), min(ss, 59)), "livp.exif"
        except Exception:
            pass

    # 5. Filename explicit timestamp (YYYYMMDDHHMMSS, YYYY-MM-DD, or 13-digit epoch ms)
    nm = path.name
    m14 = re.search(r"(?<!\d)(20[0-2]\d)(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])([01]\d|2[0-3])([0-5]\d)([0-5]\d)(?!\d)", nm)
    if m14:
        return datetime.datetime(*(int(x) for x in m14.groups())), "filename.ymd14"
    m8 = re.search(r"(?<!\d)(20[0-2]\d)[-_]?(0[1-9]|1[0-2])[-_]?(0[1-9]|[12]\d|3[01])(?!\d)", nm)
    if m8:
        return datetime.datetime(int(m8.group(1)), int(m8.group(2)), int(m8.group(3))), "filename.ymd"
    m_ms = re.search(r"(?<!\d)(1[4-8]\d{11})(?!\d)", nm)
    if m_ms:
        dt = datetime.datetime.fromtimestamp(int(m_ms.group(1)) / 1000.0)
        if 2012 <= dt.year <= 2030:
            return dt, "filename.epoch_ms"

    return None, None


def extract_year_from_mov_mp4(path: Path) -> Optional[str]:
    """Read QuickTime creationdate string or ISO BMFF mvhd creation_time atom."""
    try:
        sz = path.stat().st_size
        chunks = []
        with open(path, "rb") as f:
            chunks.append(f.read(min(sz, 512 * 1024)))
            if sz > 512 * 1024:
                f.seek(max(0, sz - 512 * 1024))
                chunks.append(f.read(512 * 1024))
        blob = b"".join(chunks)

        # 1. QuickTime ISO creationdate text e.g. 2025-08-04T16:23:19+0800
        m = re.search(rb"(20[0-2]\d)-([01]\d)-([0-3]\d)T[0-2]\d:[0-5]\d:[0-5]\d", blob)
        if m:
            yr = int(m.group(1))
            if 2005 <= yr <= 2030:
                return str(yr)

        # 2. ISO BMFF 'mvhd' box creation_time (seconds since 1904-01-01)
        idx = blob.find(b"mvhd")
        if idx != -1 and idx + 16 <= len(blob):
            version = blob[idx + 4]
            if version == 0 and idx + 12 <= len(blob):
                ctime = struct.unpack(">I", blob[idx + 8 : idx + 12])[0]
            elif version == 1 and idx + 16 <= len(blob):
                ctime = struct.unpack(">Q", blob[idx + 8 : idx + 16])[0]
            else:
                ctime = 0
            # Unix epoch offset from 1904-01-01 is 2082844800 seconds
            if ctime > 2082844800 + 946684800:  # > year 2000
                dt = datetime.datetime.fromtimestamp(ctime - 2082844800, tz=datetime.timezone.utc)
                if 2005 <= dt.year <= 2030:
                    return str(dt.year)
    except Exception:
        pass
    return None


def extract_year_from_folder_or_name(rel_folder: str, filename: str, modified_hint: str = "") -> Optional[str]:
    # Check iPhone folder like 202501__, 202612__, 2024-08
    for text in (filename, rel_folder, modified_hint):
        if not text:
            continue
        m = re.search(r"(?<!\d)(20[0-2]\d)(0[1-9]|1[0-2])", text)
        if m:
            yr = int(m.group(1))
            if 2005 <= yr <= 2030:
                return str(yr)
        m2 = re.search(r"(?<!\d)(20[0-2]\d)-(0[1-9]|1[0-2])", text)
        if m2:
            yr = int(m2.group(1))
            if 2005 <= yr <= 2030:
                return str(yr)
    return None


def classify_and_detect_year(
    file_path: Path,
    rel_folder: str,
    modified_hint: str,
    is_live_photo_mov: bool,
    cfg: Dict[str, Any],
) -> Tuple[str, str]:
    """Returns (category: 'photo'|'video'|'screenshot'|'live_photo', year_str)."""
    ext = file_path.suffix.lower()
    year: Optional[str] = None
    is_screenshot = False

    if is_live_photo_mov:
        dt_true, _ = extract_true_datetime(file_path)
        year = (
            (str(dt_true.year) if dt_true else None)
            or extract_year_from_folder_or_name(rel_folder, file_path.name, modified_hint)
            or str(datetime.datetime.fromtimestamp(file_path.stat().st_mtime).year)
        )
        return "live_photo", year

    dt_true, _ = extract_true_datetime(file_path)
    year = str(dt_true.year) if dt_true else None

    if ext in {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}:
        yr_exif, has_cam, is_ss_tag = extract_year_from_jpeg_or_png(file_path)
        if not year:
            year = yr_exif
        if cfg.get("separate_screenshots", True):
            if is_ss_tag or NAME_SS_RE.search(file_path.name) or (ext == ".png" and not has_cam):
                is_screenshot = True

    if not year:
        year = extract_year_from_folder_or_name(rel_folder, file_path.name, modified_hint)
    if not year:
        try:
            yr = datetime.datetime.fromtimestamp(file_path.stat().st_mtime).year
            year = str(yr if 2005 <= yr <= 2030 else datetime.datetime.now().year)
        except Exception:
            year = str(datetime.datetime.now().year)

    if is_screenshot:
        return "screenshot", year
    if ext in VIDEO_EXTS:
        return "video", year
    return "photo", year


# ----------------------------
# Target Directory Quick Index (for pre-transfer dedup)
# ----------------------------
def build_existing_target_index(cfg: Dict[str, Any]) -> Set[Tuple[str, int]]:
    """Collect (lower_filename, size_bytes) already present in photo_root, screenshot_dir, livephoto_dir."""
    idx: Set[Tuple[str, int]] = set()
    roots = {
        Path(cfg["photo_root"]),
        Path(cfg["screenshot_dir"]),
        Path(cfg["livephoto_dir"]),
    }
    visited: Set[Path] = set()
    for r in roots:
        if not r.exists():
            continue
        rp = r.resolve()
        # Avoid re-walking subdirectories if photo_root already covers screenshot_dir/livephoto_dir
        if any(str(rp).startswith(str(v)) for v in visited):
            continue
        visited.add(rp)
        for dp, _, fn in os.walk(rp):
            for f in fn:
                fp = Path(dp) / f
                try:
                    idx.add((f.lower(), fp.stat().st_size))
                except OSError:
                    pass
    return idx


def detect_live_photo_keys(file_list: List[Dict[str, Any]]) -> Set[Tuple[str, str]]:
    """Detect (rel_folder, name) pairs that are iPhone Live Photo companion .mov clips."""
    image_stems_by_folder: Dict[str, Set[str]] = {}
    for f in file_list:
        ext = str(f.get("ext", "")).lower()
        if ext in {".heic", ".heif", ".jpg", ".jpeg"}:
            rf = str(f.get("rel_folder", ""))
            stem = Path(f["name"]).stem.lower()
            image_stems_by_folder.setdefault(rf, set()).add(stem)

    live_keys: Set[Tuple[str, str]] = set()
    for f in file_list:
        ext = str(f.get("ext", "")).lower()
        if ext == ".mov":
            rf = str(f.get("rel_folder", ""))
            stem = Path(f["name"]).stem.lower()
            sz = int(f.get("size", 0) or 0)
            # iPhone Live Photo .mov shares exact stem with sibling HEIC/JPG and is short (< 18MB)
            if stem in image_stems_by_folder.get(rf, set()) and (sz == 0 or sz < 18 * 1024 * 1024):
                live_keys.add((rf, f["name"]))
    return live_keys


# ----------------------------
# Native Apple AFC (pymobiledevice3) Wrappers
# ----------------------------
def afc_list_devices() -> List[Dict[str, Any]]:
    if not HAS_AFC:
        return []

    async def _run() -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            devs = await pmd_usbmux.list_devices()
        except Exception:
            return []
        for d in devs:
            if getattr(d, "connection_type", "USB") != "USB":
                continue
            try:
                ld = await pmd_create_lockdown(serial=d.serial)
                name = getattr(ld, "display_name", None) or "Apple iPhone"
                ios_ver = getattr(ld, "product_version", "") or ""
                dcim_cnt = -1
                try:
                    async with PmdAfcService(ld) as afc:
                        dirs = [x for x in await afc.listdir("/DCIM") if not x.startswith(".")]
                        dcim_cnt = len(dirs)
                except Exception:
                    pass
                out.append(
                    {
                        "mode": "afc",
                        "name": f"{name} (iOS {ios_ver})" if ios_ver else name,
                        "serial": d.serial,
                        "path": d.serial,
                        "has_dcim": True,
                        "dcim_entries": dcim_cnt,
                    }
                )
            except Exception as e:
                out.append(
                    {
                        "mode": "afc",
                        "name": f"iPhone ({d.serial[:8]}…)",
                        "serial": d.serial,
                        "path": d.serial,
                        "has_dcim": False,
                        "dcim_entries": 0,
                        "note": f"请先在手机解锁并点击「信任此电脑」({e})",
                    }
                )
        return out

    return asyncio.run(_run())


# ----------------------------
# MTP Bridge Wrappers
# ----------------------------
def mtp_list_devices() -> List[Dict[str, Any]]:
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(MTP_PS1), "-Action", "list-devices"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25,
    )
    out = (proc.stdout or "").strip()
    if not out:
        return []
    data = json.loads(out)
    return data if isinstance(data, list) else [data]


def mtp_scan_device(device_path: str, device_name: str) -> Dict[str, Any]:
    cmd = [
        "powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
        "-File", str(MTP_PS1), "-Action", "scan-device",
    ]
    if device_path:
        cmd += ["-DevicePath", device_path]
    if device_name:
        cmd += ["-DeviceName", device_name]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    out = (proc.stdout or "").strip()
    if not out:
        return {"ok": False, "error": proc.stderr or "扫描设备无返回"}
    return json.loads(out)


def local_scan_folder(folder_path: str) -> Dict[str, Any]:
    root = Path(folder_path)
    if not root.exists() or not root.is_dir():
        return {"ok": False, "error": f"目录不存在: {folder_path}"}
    folders: List[str] = []
    files: List[Dict[str, Any]] = []
    for dp, dn, fn in os.walk(root):
        rel = os.path.relpath(dp, root)
        rel_norm = "" if rel == "." else rel.replace("\\", "/")
        if rel_norm:
            folders.append(rel_norm)
        for name in fn:
            fp = Path(dp) / name
            try:
                st = fp.stat()
                mod = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S")
                files.append(
                    {
                        "rel_folder": rel_norm,
                        "name": name,
                        "ext": fp.suffix.lower(),
                        "size": st.st_size,
                        "modified": mod,
                        "local_path": str(fp),
                    }
                )
            except OSError:
                pass
    return {
        "ok": True,
        "device_name": f"Local:{root.name}",
        "folder_count": len(folders),
        "folders": folders,
        "files": files,
    }


# ----------------------------
# Import Job Manager
# ----------------------------
class ImportManager:
    def __init__(self, conn: sqlite3.Connection, db_lock: threading.Lock):
        self.conn = conn
        self.db_lock = db_lock
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.last_scan: Optional[Dict[str, Any]] = None
        self.status: Dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "total": 0,
            "done": 0,
            "archived_photo": 0,
            "archived_video": 0,
            "archived_screenshot": 0,
            "archived_livephoto": 0,
            "skipped_dup": 0,
            "skipped_other": 0,
            "deleted_source": 0,
            "delete_failed": 0,
            "errors": 0,
            "current_file": "",
            "message": "就绪：请连接 iPhone（解锁并信任电脑）后点击刷新设备，或选择本地 DCIM 文件夹。",
            "recent_logs": [],
            "scan_plan": None,
        }

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.status)

    def _push_log(self, line: str) -> None:
        with self.lock:
            logs = self.status["recent_logs"]
            logs.append(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {line}")
            if len(logs) > 80:
                del logs[: len(logs) - 80]

    def stop(self) -> None:
        self.stop_event.set()
        self._push_log("收到停止指令，处理完当前文件后将安全停止...")

    def _build_plan_from_scan(self, scan: Dict[str, Any], source_type: str, device_path: str, device_name: str, local_path: str) -> Dict[str, Any]:
        cfg = load_config()
        all_files = scan.get("files") or []
        dev_name = scan.get("device_name") or device_name or "Unknown"
        live_keys = detect_live_photo_keys(all_files)

        with self.db_lock:
            imported_by_folder = {
                (r[0], r[1].lower())
                for r in self.conn.execute(
                    "SELECT rel_folder, orig_name FROM imports WHERE device_name = ?", (dev_name,)
                ).fetchall()
            }
            imported_by_size = {
                (r[0].lower(), int(r[1]))
                for r in self.conn.execute(
                    "SELECT orig_name, size_bytes FROM imports WHERE device_name = ? AND size_bytes > 0", (dev_name,)
                ).fetchall()
            }
        target_index = build_existing_target_index(cfg) if cfg.get("dedup_target", True) else set()
        target_names = {nm for (nm, _) in target_index}

        to_import: List[Dict[str, Any]] = []
        already_imported = 0
        skipped_aae = 0
        skipped_live = 0
        skipped_unsupported = 0
        total_new_bytes = 0

        for f in all_files:
            ext = str(f.get("ext", "")).lower()
            name = str(f["name"])
            rf = str(f.get("rel_folder", ""))
            sz = int(f.get("size", 0) or 0)
            is_live = (rf, name) in live_keys

            if ext == ".aae" and cfg.get("skip_aae", True):
                skipped_aae += 1
                continue
            if ext not in PHOTO_EXTS and ext not in VIDEO_EXTS:
                skipped_unsupported += 1
                continue
            if is_live and cfg.get("livephoto_mode") == "skip":
                skipped_live += 1
                continue

            if (rf, name.lower()) in imported_by_folder:
                already_imported += 1
                continue
            if sz > 0 and ((name.lower(), sz) in imported_by_size or (name.lower(), sz) in target_index):
                already_imported += 1
                continue
            # When MTP reports size==0, skip if exact filename already exists in target library AND is not generic IMG_xxxx collision
            if sz == 0 and cfg.get("dedup_target", True) and name.lower() in target_names and not re.match(r'^img_\d{4}\.', name.lower()):
                already_imported += 1
                continue

            f_copy = dict(f)
            f_copy["is_live_photo"] = is_live
            to_import.append(f_copy)
            total_new_bytes += sz

        plan = {
            "ok": True,
            "source_type": source_type,
            "device_name": dev_name,
            "device_path": device_path,
            "local_path": local_path,
            "folder_count": scan.get("folder_count", 0),
            "sample_folders": (scan.get("folders") or [])[:12],
            "total_files": len(all_files),
            "new_count": len(to_import),
            "new_mb": round(total_new_bytes / 1024 / 1024, 1),
            "already_imported": already_imported,
            "skipped_aae": skipped_aae,
            "skipped_live": skipped_live,
            "skipped_unsupported": skipped_unsupported,
            "to_import": to_import,
        }
        self.last_scan = plan
        return {k: v for k, v in plan.items() if k != "to_import"}

    def start_scan(self, source_type: str, device_path: str, device_name: str, local_path: str) -> Tuple[bool, str]:
        with self.lock:
            if self.status["running"]:
                return False, "已有扫描或导入任务正在运行"
            self.stop_event.clear()
            self.status.update(
                {
                    "running": True,
                    "phase": "scanning",
                    "total": 0,
                    "done": 0,
                    "current_file": "",
                    "message": f"正在连接 {device_name or local_path} 读取文件夹列表（请保持屏幕解锁）...",
                    "recent_logs": [],
                    "scan_plan": None,
                }
            )

        def worker() -> None:
            try:
                if source_type == "local":
                    self._push_log(f"开始扫描本地目录: {local_path}")
                    scan = local_scan_folder(local_path)
                    if not scan.get("ok"):
                        with self.lock:
                            self.status["running"] = False
                            self.status["phase"] = "error"
                            self.status["message"] = scan.get("error", "扫描失败")
                        return
                elif source_type == "afc":
                    async def _afc_scan() -> Dict[str, Any]:
                        ld = await pmd_create_lockdown(serial=device_path)
                        dname = getattr(ld, "display_name", None) or device_name or "iPhone"
                        folders: List[str] = []
                        files: List[Dict[str, Any]] = []
                        async with PmdAfcService(ld) as afc:
                            dcim_dirs = sorted(x for x in await afc.listdir("/DCIM") if not x.startswith("."))
                            tf = max(1, len(dcim_dirs))
                            with self.lock:
                                self.status["total"] = tf
                                self.status["done"] = 0
                                self.status["message"] = f"⚡ 原生 AFC 已连接 {dname}，共 {len(dcim_dirs)} 个 DCIM 目录，极速扫描中..."
                            self._push_log(f"⚡ 原生 AFC 极速扫描：共 {len(dcim_dirs)} 个 DCIM 目录")

                            for idx, d in enumerate(dcim_dirs, 1):
                                if self.stop_event.is_set():
                                    break
                                folders.append(d)
                                try:
                                    entries = await afc.listdir(f"/DCIM/{d}")
                                except Exception:
                                    continue
                                cnt_here = 0
                                for nm in entries:
                                    if nm.startswith("."):
                                        continue
                                    remote_p = f"/DCIM/{d}/{nm}"
                                    sz = 0
                                    mod_iso = ""
                                    try:
                                        st = await afc.stat(remote_p)
                                        if st.get("st_ifmt") == "S_IFDIR":
                                            continue
                                        sz = int(st.get("st_size") or 0)
                                        mt = st.get("st_mtime")
                                        if isinstance(mt, datetime.datetime):
                                            mod_iso = mt.strftime("%Y-%m-%dT%H:%M:%S")
                                    except Exception:
                                        pass
                                    files.append(
                                        {
                                            "rel_folder": d,
                                            "name": nm,
                                            "ext": os.path.splitext(nm)[1].lower(),
                                            "size": sz,
                                            "modified": mod_iso,
                                            "remote_path": remote_p,
                                        }
                                    )
                                    cnt_here += 1
                                with self.lock:
                                    self.status["total"] = tf
                                    self.status["done"] = idx
                                    self.status["current_file"] = d
                                    self.status["message"] = f"⚡ AFC 扫描第 {idx}/{tf} 个目录 [{d}] · 累计 {len(files)} 个文件"
                                self._push_log(f"[{idx}/{tf}] /DCIM/{d}：{cnt_here} 个文件（累计 {len(files)}）")
                        return {
                            "ok": True,
                            "device_name": dname,
                            "folder_count": len(folders),
                            "folders": folders,
                            "files": files,
                        }

                    scan = asyncio.run(_afc_scan())
                    if self.stop_event.is_set():
                        with self.lock:
                            self.status["running"] = False
                            self.status["phase"] = "idle"
                            self.status["message"] = "已取消扫描"
                        return
                else:
                    out_file = DATA_DIR / "_last_scan_files.json"
                    out_file.unlink(missing_ok=True)
                    cmd = [
                        "powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
                        "-File", str(MTP_PS1), "-Action", "scan-device",
                        "-ScanOutputPath", str(out_file),
                    ]
                    if device_path:
                        cmd += ["-DevicePath", device_path]
                    if device_name:
                        cmd += ["-DeviceName", device_name]
                    self._push_log(f"开始穿透扫描 {device_name} 的 DCIM 日期子文件夹...")
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, encoding="utf-8", errors="replace", bufsize=1,
                    )
                    assert proc.stdout is not None
                    err_msg = ""
                    for line in proc.stdout:
                        if self.stop_event.is_set():
                            proc.terminate()
                            break
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        et = ev.get("event")
                        if et == "scan_start":
                            tf = int(ev.get("top_folders", 1))
                            with self.lock:
                                self.status["total"] = tf
                                self.status["done"] = 0
                                self.status["message"] = f"已连上 {ev.get('device_name')}，共 {tf} 个顶层日期文件夹，开始高速扫描..."
                            self._push_log(f"检测到 {tf} 个顶层日期文件夹，开始逐个读取...")
                        elif et == "folder":
                            idx = int(ev.get("folder_index", 0))
                            tf = max(1, int(ev.get("top_folders", 1)))
                            fn = ev.get("folder", "")
                            cnt_here = ev.get("files_in_folder", 0)
                            so_far = ev.get("files_so_far", 0)
                            with self.lock:
                                self.status["total"] = tf
                                self.status["done"] = idx
                                self.status["current_file"] = fn
                                self.status["message"] = f"正在扫描第 {idx}/{tf} 个文件夹 [{fn}] · 累计发现 {so_far} 个文件"
                            self._push_log(f"[{idx}/{tf}] {fn}：{cnt_here} 个文件（累计 {so_far}）")
                        elif et == "tick":
                            idx = int(ev.get("folder_index", 0))
                            tf = max(1, int(ev.get("top_folders", 1)))
                            fn = ev.get("folder", "")
                            so_far = ev.get("files_so_far", 0)
                            with self.lock:
                                self.status["total"] = tf
                                self.status["done"] = idx
                                self.status["current_file"] = fn
                                self.status["message"] = f"正在扫描 [{fn}] · 累计已发现 {so_far} 个文件..."
                        elif et == "error":
                            err_msg = ev.get("message", "设备扫描出错")
                            self._push_log(f"错误：{err_msg}")
                    proc.wait(timeout=15)
                    if self.stop_event.is_set():
                        with self.lock:
                            self.status["running"] = False
                            self.status["phase"] = "idle"
                            self.status["message"] = "已取消扫描"
                        return
                    if err_msg or not out_file.exists():
                        with self.lock:
                            self.status["running"] = False
                            self.status["phase"] = "error"
                            self.status["message"] = err_msg or "扫描未生成结果（请确认手机保持解锁未断开）"
                        return
                    scan = json.loads(out_file.read_text(encoding="utf-8"))

                with self.lock:
                    self.status["phase"] = "deduping"
                    self.status["message"] = f"手机扫描完成（共 {len(scan.get('files', []))} 个文件），正在比对电脑已有归档目录防重..."
                self._push_log("扫描完成，正在比对电脑已有照片库做增量去重...")
                summary = self._build_plan_from_scan(scan, source_type, device_path, device_name, local_path)
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "scan_done"
                    self.status["total"] = max(1, self.status["total"])
                    self.status["done"] = self.status["total"]
                    self.status["scan_plan"] = summary
                    self.status["message"] = (
                        f"扫描完成！共 {summary['folder_count']} 个子文件夹 / {summary['total_files']} 个文件，"
                        f"待导入新文件 {summary['new_count']} 个（{summary['new_mb']} MB），已跳过重复 {summary['already_imported']} 个"
                    )
                self._push_log(self.status["message"])
            except Exception as e:
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "error"
                    self.status["message"] = f"扫描异常：{e}"
                self._push_log(f"扫描异常：{e}")

        threading.Thread(target=worker, daemon=True).start()
        return True, "扫描已启动"

    def plan_scan(self, source_type: str, device_path: str, device_name: str, local_path: str) -> Dict[str, Any]:
        """Synchronous wrapper kept for CLI/tests."""
        if source_type == "local":
            scan = local_scan_folder(local_path)
        else:
            scan = mtp_scan_device(device_path, device_name)
        if not scan.get("ok"):
            return scan
        return self._build_plan_from_scan(scan, source_type, device_path, device_name, local_path)

    def _archive_staged_file(
        self,
        staged_path: Path,
        rel_folder: str,
        orig_name: str,
        modified_hint: str,
        is_live: bool,
        device_name: str,
        cfg: Dict[str, Any],
        is_copy_from_local: bool = False,
    ) -> bool:
        """Archive staged file and return True ONLY when destination is 100% verified on disk."""
        sz = staged_path.stat().st_size
        if sz <= 0:
            raise RuntimeError("复制得到的文件为 0 字节，已拒绝归档与删除")
        sha = compute_sha256(staged_path)

        # Check SHA-256 against import DB
        with self.db_lock:
            existing = self.conn.execute("SELECT dest_path FROM imports WHERE sha256 = ? LIMIT 1", (sha,)).fetchone()
        if existing and cfg.get("dedup_target", True) and os.path.exists(existing["dest_path"]):
            # Verify existing copy on disk still matches size before marking safe
            if Path(existing["dest_path"]).stat().st_size == sz:
                if not is_copy_from_local:
                    staged_path.unlink(missing_ok=True)
                with self.lock:
                    self.status["skipped_dup"] += 1
                self._push_log(f"跳过内容重复 (SHA-256一致): {orig_name}")
                return True

        category, year = classify_and_detect_year(staged_path, rel_folder, modified_hint, is_live, cfg)

        if category == "screenshot":
            dst_dir = Path(cfg["screenshot_dir"])
        elif category == "live_photo" and cfg.get("livephoto_mode") == "dedicated":
            dst_dir = Path(cfg["livephoto_dir"])
        else:
            dst_dir = Path(cfg["photo_root"]) / year

        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / orig_name

        # If target file already exists, verify SHA-256 before renaming!
        if dst.exists():
            if dst.stat().st_size == sz and compute_sha256(dst) == sha:
                if not is_copy_from_local:
                    staged_path.unlink(missing_ok=True)
                with self.db_lock:
                    self.conn.execute(
                        "INSERT INTO imports (device_name, rel_folder, orig_name, size_bytes, sha256, category, capture_year, dest_path, imported_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (device_name, rel_folder, orig_name, sz, sha, category, year, str(dst), datetime.datetime.now().isoformat(timespec="seconds")),
                    )
                    self.conn.commit()
                with self.lock:
                    self.status["skipped_dup"] += 1
                self._push_log(f"目标已存在相同文件，跳过: {orig_name}")
                return True
            # Different content with same filename -> safe unique suffix
            idx = 1
            while True:
                cand = dst_dir / f"{dst.stem}_{year}_{idx}{dst.suffix}"
                if not cand.exists():
                    dst = cand
                    break
                idx += 1

        if is_copy_from_local:
            shutil.copy2(str(staged_path), str(dst))
        else:
            shutil.move(str(staged_path), str(dst))

        # Final post-write verification before ever allowing source deletion!
        if not dst.exists() or dst.stat().st_size != sz:
            raise RuntimeError(f"目标文件落盘校验失败: {dst}")

        # Sync file mtime to true embedded capture/media creation date if available
        try:
            dt_true, _ = extract_true_datetime(dst)
            if dt_true:
                ts_v = dt_true.timestamp()
                os.utime(dst, (ts_v, ts_v))
        except Exception:
            pass

        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
        with self.db_lock:
            self.conn.execute(
                "INSERT INTO imports (device_name, rel_folder, orig_name, size_bytes, sha256, category, capture_year, dest_path, imported_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (device_name, rel_folder, orig_name, sz, sha, category, year, str(dst), now_iso),
            )
            self.conn.commit()

        append_log(
            {
                "action": "archive",
                "device": device_name,
                "src_rel": f"{rel_folder}/{orig_name}" if rel_folder else orig_name,
                "dst": str(dst),
                "category": category,
                "year": year,
                "size_bytes": sz,
                "sha256": sha[:16],
            }
        )

        with self.lock:
            if category == "screenshot":
                self.status["archived_screenshot"] += 1
            elif category == "live_photo":
                self.status["archived_livephoto"] += 1
            elif category == "video":
                self.status["archived_video"] += 1
            else:
                self.status["archived_photo"] += 1
        return True

    def start_import(self) -> Tuple[bool, str]:
        with self.lock:
            if self.status["running"]:
                return False, "已有导入任务正在进行中"
            if not self.last_scan or not self.last_scan.get("to_import"):
                return False, "没有待导入的新文件，请先扫描设备或目录"

            plan = self.last_scan
            todo = list(plan["to_import"])
            self.stop_event.clear()
            self.status.update(
                {
                    "running": True,
                    "phase": "importing",
                    "total": len(todo),
                    "done": 0,
                    "archived_photo": 0,
                    "archived_video": 0,
                    "archived_screenshot": 0,
                    "archived_livephoto": 0,
                    "skipped_dup": 0,
                    "skipped_other": 0,
                    "deleted_source": 0,
                    "delete_failed": 0,
                    "errors": 0,
                    "current_file": "",
                    "message": (
                        f"开始提取并归档 {len(todo)} 个新文件（校验成功后将删除来源原文件）..."
                        if load_config().get("delete_source_after_import", False)
                        else f"开始提取并归档 {len(todo)} 个新文件（绝不删手机原图）..."
                    ),
                    "recent_logs": [],
                }
            )

        cfg = load_config()
        do_delete_source = bool(cfg.get("delete_source_after_import", False))

        def worker() -> None:
            try:
                dev_name = plan["device_name"]
                verified_local_to_delete: List[str] = []
                verified_mtp_to_delete: List[Dict[str, str]] = []

                if plan["source_type"] == "local":
                    for f in todo:
                        if self.stop_event.is_set():
                            break
                        with self.lock:
                            self.status["current_file"] = f"{f['rel_folder']}/{f['name']}" if f["rel_folder"] else f["name"]
                        try:
                            ok = self._archive_staged_file(
                                Path(f["local_path"]),
                                f["rel_folder"],
                                f["name"],
                                f.get("modified", ""),
                                bool(f.get("is_live_photo", False)),
                                dev_name,
                                cfg,
                                is_copy_from_local=True,
                            )
                            if ok and do_delete_source:
                                verified_local_to_delete.append(f["local_path"])
                        except Exception as e:
                            with self.lock:
                                self.status["errors"] += 1
                            self._push_log(f"失败 {f['name']}: {e}")
                        with self.lock:
                            self.status["done"] += 1

                    # Post-verification safe source deletion for local folder -> Windows Recycle Bin
                    if do_delete_source and verified_local_to_delete:
                        with self.lock:
                            self.status["phase"] = "deleting_source"
                            self.status["message"] = f"校验完成，正在将 {len(verified_local_to_delete)} 个源目录原文件安全移入回收站..."
                        self._push_log(f"开始将 {len(verified_local_to_delete)} 个已校验归档的源文件移入 Windows 回收站...")
                        recycled = send_local_files_to_recycle_bin(verified_local_to_delete)
                        recycled_set = set(recycled)
                        for p in verified_local_to_delete:
                            if p in recycled_set:
                                append_log({"action": "delete_source_local_recycle", "device": dev_name, "src": p})
                            else:
                                self._push_log(f"未能移入回收站: {p}")
                        with self.lock:
                            self.status["deleted_source"] = len(recycled)
                            self.status["delete_failed"] = len(verified_local_to_delete) - len(recycled)
                elif plan["source_type"] == "afc":
                    # Lightning-fast native Apple AFC streaming pull + optional verified rm_single
                    if STAGING_DIR.exists():
                        shutil.rmtree(STAGING_DIR, ignore_errors=True)
                    STAGING_DIR.mkdir(parents=True, exist_ok=True)
                    verified_afc_to_delete: List[str] = []

                    async def _afc_import() -> None:
                        ld = await pmd_create_lockdown(serial=plan["device_path"])
                        async with PmdAfcService(ld) as afc:
                            for f in todo:
                                if self.stop_event.is_set():
                                    break
                                rf, nm = f["rel_folder"], f["name"]
                                remote_p = f.get("remote_path") or f"/DCIM/{rf}/{nm}"
                                with self.lock:
                                    self.status["current_file"] = f"{rf}/{nm}"
                                staged = STAGING_DIR / rf / nm
                                staged.parent.mkdir(parents=True, exist_ok=True)
                                try:
                                    handle = await afc.fopen(remote_p, mode="r")
                                    try:
                                        with open(staged, "wb") as out_f:
                                            while True:
                                                chunk = await afc.fread(handle, 4 * 1024 * 1024)
                                                if not chunk:
                                                    break
                                                out_f.write(chunk)
                                    finally:
                                        await afc.fclose(handle)

                                    # Preserve original iPhone mtime on staged file
                                    mod_s = f.get("modified", "")
                                    if mod_s:
                                        try:
                                            ts_val = datetime.datetime.fromisoformat(mod_s).timestamp()
                                            os.utime(staged, (ts_val, ts_val))
                                        except Exception:
                                            pass

                                    ok = self._archive_staged_file(
                                        staged,
                                        rf,
                                        nm,
                                        mod_s,
                                        bool(f.get("is_live_photo", False)),
                                        dev_name,
                                        cfg,
                                        is_copy_from_local=False,
                                    )
                                    if ok and do_delete_source:
                                        verified_afc_to_delete.append(remote_p)
                                except Exception as e:
                                    staged.unlink(missing_ok=True)
                                    with self.lock:
                                        self.status["errors"] += 1
                                    self._push_log(f"AFC 提取失败 {nm}: {e}")
                                with self.lock:
                                    self.status["done"] += 1

                            # Post-verification native AFC deletion (ONLY for files confirmed written to PC!)
                            if do_delete_source and verified_afc_to_delete and not self.stop_event.is_set():
                                with self.lock:
                                    self.status["phase"] = "deleting_source"
                                    self.status["message"] = f"校验通过，正在通过原生 AFC 从手机删除 {len(verified_afc_to_delete)} 个已归档原图..."
                                self._push_log(f"开始通过原生 AFC 删除 {len(verified_afc_to_delete)} 个已校验落盘的手机原文件...")
                                for rp in verified_afc_to_delete:
                                    try:
                                        await afc.rm_single(rp, force=True)
                                        with self.lock:
                                            self.status["deleted_source"] += 1
                                        append_log({"action": "delete_source_afc", "device": dev_name, "src_rel": rp})
                                    except Exception as de:
                                        with self.lock:
                                            self.status["delete_failed"] += 1
                                        self._push_log(f"手机删除失败 {rp}: {de}")

                    asyncio.run(_afc_import())
                    shutil.rmtree(STAGING_DIR, ignore_errors=True)
                else:
                    # MTP extraction via streaming PowerShell bridge
                    if STAGING_DIR.exists():
                        shutil.rmtree(STAGING_DIR, ignore_errors=True)
                    STAGING_DIR.mkdir(parents=True, exist_ok=True)
                    manifest_path = DATA_DIR / "_extract_manifest.json"
                    manifest_path.write_text(
                        json.dumps(
                            [{"rel_folder": f["rel_folder"], "name": f["name"], "size": f["size"]} for f in todo],
                            ensure_ascii=False,
                        ),
                        encoding="utf-8",
                    )
                    meta_lookup = {(f["rel_folder"], f["name"]): f for f in todo}
                    cmd = [
                        "powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
                        "-File", str(MTP_PS1),
                        "-Action", "extract",
                        "-DevicePath", plan["device_path"],
                        "-DeviceName", dev_name,
                        "-StagingDir", str(STAGING_DIR),
                        "-ManifestPath", str(manifest_path),
                    ]
                    proc = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, encoding="utf-8", errors="replace", bufsize=1,
                    )
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        if self.stop_event.is_set():
                            proc.terminate()
                            break
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        etype = ev.get("event")
                        if etype == "copied":
                            rf, nm = ev["rel_folder"], ev["name"]
                            info = meta_lookup.get((rf, nm), {})
                            with self.lock:
                                self.status["current_file"] = f"{rf}/{nm}" if rf else nm
                            try:
                                ok = self._archive_staged_file(
                                    Path(ev["staged_path"]),
                                    rf,
                                    nm,
                                    info.get("modified", ""),
                                    bool(info.get("is_live_photo", False)),
                                    dev_name,
                                    cfg,
                                    is_copy_from_local=False,
                                )
                                if ok and do_delete_source:
                                    verified_mtp_to_delete.append({"rel_folder": rf, "name": nm})
                            except Exception as e:
                                with self.lock:
                                    self.status["errors"] += 1
                                self._push_log(f"归档失败 {nm}: {e}")
                            with self.lock:
                                self.status["done"] += 1
                        elif etype == "copy_failed":
                            with self.lock:
                                self.status["errors"] += 1
                                self.status["done"] += 1
                            self._push_log(f"USB 复制失败 {ev.get('name')}: {ev.get('message')}")
                        elif etype == "error":
                            self._push_log(f"设备错误: {ev.get('message')}")
                    proc.wait(timeout=10)
                    shutil.rmtree(STAGING_DIR, ignore_errors=True)
                    manifest_path.unlink(missing_ok=True)

                    # Post-verification MTP source deletion (ONLY for files confirmed written to PC!)
                    if do_delete_source and verified_mtp_to_delete and not self.stop_event.is_set():
                        with self.lock:
                            self.status["phase"] = "deleting_source"
                            self.status["message"] = f"全部归档校验通过，正在从 {dev_name} 删除 {len(verified_mtp_to_delete)} 个已导入原图..."
                        self._push_log(f"开始从手机删除 {len(verified_mtp_to_delete)} 个已校验落盘的原文件...")
                        del_manifest = DATA_DIR / "_delete_manifest.json"
                        del_manifest.write_text(json.dumps(verified_mtp_to_delete, ensure_ascii=False), encoding="utf-8")
                        del_cmd = [
                            "powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass",
                            "-File", str(MTP_PS1),
                            "-Action", "delete-items",
                            "-DevicePath", plan["device_path"],
                            "-DeviceName", dev_name,
                            "-ManifestPath", str(del_manifest),
                        ]
                        dproc = subprocess.Popen(
                            del_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", bufsize=1,
                        )
                        assert dproc.stdout is not None
                        for dline in dproc.stdout:
                            dline = dline.strip()
                            if not dline:
                                continue
                            try:
                                dev_ev = json.loads(dline)
                            except json.JSONDecodeError:
                                continue
                            if dev_ev.get("event") == "deleted":
                                with self.lock:
                                    self.status["deleted_source"] += 1
                                append_log({
                                    "action": "delete_source_mtp",
                                    "device": dev_name,
                                    "src_rel": f"{dev_ev.get('rel_folder')}/{dev_ev.get('name')}",
                                })
                            elif dev_ev.get("event") == "delete_failed":
                                with self.lock:
                                    self.status["delete_failed"] += 1
                                self._push_log(f"手机端删除失败 {dev_ev.get('name')}: {dev_ev.get('message')}")
                            elif dev_ev.get("event") == "error":
                                self._push_log(f"手机端删除中断: {dev_ev.get('message')}")
                        dproc.wait(timeout=15)
                        del_manifest.unlink(missing_ok=True)

                with self.lock:
                    stopped = self.stop_event.is_set()
                    st = self.status
                    st["running"] = False
                    st["phase"] = "done"
                    del_part = f" · 已删源图 {st['deleted_source']}" + (f"(删失败 {st['delete_failed']})" if st["delete_failed"] else "") if do_delete_source else ""
                    st["message"] = (
                        f"已停止（已处理 {st['done']}/{st['total']}）"
                        if stopped
                        else f"归档完成！照片 {st['archived_photo']} · 视频 {st['archived_video']} · 截屏 {st['archived_screenshot']} · 实况 {st['archived_livephoto']} · 跳过重复 {st['skipped_dup']}{del_part} · 失败 {st['errors']}"
                    )
            except Exception as e:
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "error"
                    self.status["message"] = f"导入异常: {e}"
                self._push_log(f"异常: {e}")

        threading.Thread(target=worker, daemon=True).start()
        return True, "导入任务已启动"


# ----------------------------
# Existing Directory Re-Sort by True Creation Date Manager
# ----------------------------
RESORT_EXTS = PHOTO_EXTS | VIDEO_EXTS | {".livp", ".mkv", ".avi", ".wmv"}


class ResortManager:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.plan_items: List[Dict[str, Any]] = []
        self.root_dir: str = ""
        self.status: Dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "total": 0,
            "done": 0,
            "misplaced_count": 0,
            "moved_count": 0,
            "dup_skipped": 0,
            "mtime_synced": 0,
            "errors": 0,
            "message": "就绪：选择包含年份子目录（如 2023/2025）的文件夹进行只读检测。",
            "transitions": {},
            "samples": [],
        }

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.status)

    def stop(self) -> None:
        self.stop_event.set()

    def start_scan(self, root_dir: str) -> Tuple[bool, str]:
        p = Path(root_dir.strip().strip('"'))
        if not p.exists() or not p.is_dir():
            return False, f"目录不存在: {root_dir}"
        with self.lock:
            if self.status["running"]:
                return False, "正在扫描或执行重排中"
            self.stop_event.clear()
            self.root_dir = str(p)
            self.plan_items = []
            self.status.update(
                {
                    "running": True,
                    "phase": "scanning",
                    "total": 0,
                    "done": 0,
                    "misplaced_count": 0,
                    "moved_count": 0,
                    "dup_skipped": 0,
                    "mtime_synced": 0,
                    "errors": 0,
                    "message": f"正在收集 {p} 中年份子目录的文件...",
                    "transitions": {},
                    "samples": [],
                }
            )

        def worker() -> None:
            try:
                candidates: List[Tuple[str, Path]] = []
                # Scan 4-digit year subfolders (e.g. 2014..2026) and direct files in root
                for item in sorted(p.iterdir()):
                    if item.is_dir() and re.fullmatch(r"20\d{2}", item.name):
                        for f in item.iterdir():
                            if f.is_file() and f.suffix.lower() in RESORT_EXTS:
                                candidates.append((item.name, f))
                    elif item.is_file() and item.suffix.lower() in RESORT_EXTS:
                        candidates.append(("根目录", item))

                with self.lock:
                    self.status["total"] = len(candidates)
                    self.status["message"] = f"共发现 {len(candidates)} 个媒体文件，正在读取真实拍摄/创建媒体日期..."

                misplaced: List[Dict[str, Any]] = []
                transitions: Counter = Counter()

                for idx, (cur_yr, fp) in enumerate(candidates, 1):
                    if self.stop_event.is_set():
                        break
                    dt, src_tag = extract_true_datetime(fp)
                    if dt:
                        true_yr = str(dt.year)
                        if true_yr != cur_yr:
                            transitions[f"{cur_yr} → {true_yr}"] += 1
                            misplaced.append(
                                {
                                    "src": str(fp),
                                    "filename": fp.name,
                                    "cur_year": cur_yr,
                                    "true_year": true_yr,
                                    "true_dt": dt.strftime("%Y-%m-%d %H:%M:%S"),
                                    "true_ts": dt.timestamp(),
                                    "source": src_tag or "",
                                }
                            )
                    if idx % 20 == 0 or idx == len(candidates):
                        with self.lock:
                            self.status["done"] = idx
                            self.status["misplaced_count"] = len(misplaced)
                            self.status["message"] = f"已检测 {idx}/{len(candidates)} · 发现年份错位 {len(misplaced)} 个"

                with self.lock:
                    self.plan_items = misplaced
                    self.status["running"] = False
                    self.status["phase"] = "scan_done"
                    self.status["transitions"] = dict(sorted(transitions.items()))
                    self.status["samples"] = misplaced[:60]
                    self.status["misplaced_count"] = len(misplaced)
                    self.status["message"] = (
                        f"扫描完成！共检测 {len(candidates)} 个文件，发现 {len(misplaced)} 个年份错位（仅统计有明确内嵌拍摄/创建媒体日期的文件）"
                    )
            except Exception as e:
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "error"
                    self.status["message"] = f"扫描出错: {e}"

        threading.Thread(target=worker, daemon=True).start()
        return True, "扫描已启动"

    def start_apply(self, sync_mtime: bool = True) -> Tuple[bool, str]:
        with self.lock:
            if self.status["running"]:
                return False, "已有任务正在运行"
            if not self.plan_items:
                return False, "没有待重排的错位文件"
            items = list(self.plan_items)
            root = Path(self.root_dir)
            self.stop_event.clear()
            self.status.update(
                {
                    "running": True,
                    "phase": "applying",
                    "total": len(items),
                    "done": 0,
                    "moved_count": 0,
                    "dup_skipped": 0,
                    "mtime_synced": 0,
                    "errors": 0,
                    "message": f"正在按真实创建日期重新归位 {len(items)} 个文件...",
                }
            )

        def worker() -> None:
            try:
                moved = 0
                dup_skipped = 0
                synced = 0
                errs = 0
                for idx, it in enumerate(items, 1):
                    if self.stop_event.is_set():
                        break
                    src = Path(it["src"])
                    if not src.exists():
                        with self.lock:
                            self.status["done"] = idx
                        continue
                    try:
                        dst_dir = root / it["true_year"]
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        dst = dst_dir / src.name
                        if dst.exists():
                            if dst.stat().st_size == src.stat().st_size and compute_sha256(dst) == compute_sha256(src):
                                # Exact same file already in target year -> safely recycle the misplaced duplicate!
                                send_local_files_to_recycle_bin([str(src)])
                                append_log({"action": "resort_dup_recycle", "src": str(src), "kept": str(dst)})
                                dup_skipped += 1
                                with self.lock:
                                    self.status["done"] = idx
                                    self.status["dup_skipped"] = dup_skipped
                                continue
                            n = 1
                            while True:
                                cand = dst_dir / f"{src.stem}_resort{n}{src.suffix}"
                                if not cand.exists():
                                    dst = cand
                                    break
                                n += 1
                        shutil.move(str(src), str(dst))
                        if sync_mtime and it.get("true_ts"):
                            try:
                                os.utime(dst, (it["true_ts"], it["true_ts"]))
                                synced += 1
                            except Exception:
                                pass
                        append_log(
                            {
                                "action": "resort_by_true_date",
                                "src": str(src),
                                "dst": str(dst),
                                "true_dt": it["true_dt"],
                                "source": it["source"],
                            }
                        )
                        moved += 1
                    except Exception:
                        errs += 1
                    if idx % 5 == 0 or idx == len(items):
                        with self.lock:
                            self.status["done"] = idx
                            self.status["moved_count"] = moved
                            self.status["dup_skipped"] = dup_skipped
                            self.status["mtime_synced"] = synced
                            self.status["errors"] = errs
                            self.status["message"] = f"归位中 {idx}/{len(items)} · 已移动 {moved} · 同内容去重进回收站 {dup_skipped}"

                with self.lock:
                    self.plan_items = []
                    self.status["running"] = False
                    self.status["phase"] = "apply_done"
                    self.status["moved_count"] = moved
                    self.status["dup_skipped"] = dup_skipped
                    self.status["mtime_synced"] = synced
                    self.status["errors"] = errs
                    self.status["message"] = (
                        f"归位完成！已按真实创建日期移动 {moved} 个文件（同步修正 mtime {synced} 个），"
                        f"发现目标年份已有同内容副本并移入回收站 {dup_skipped} 个，失败 {errs} 个（完整日志见 import_log.jsonl）。"
                    )
            except Exception as e:
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "error"
                    self.status["message"] = f"归位异常: {e}"

        threading.Thread(target=worker, daemon=True).start()
        return True, "归位任务已启动"


# ----------------------------
# Local Web Server (Port 8766)
# ----------------------------
def make_handler(conn: sqlite3.Connection, db_lock: threading.Lock, mgr: ImportManager, resort_mgr: ResortManager):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                html = (WEB_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if parsed.path == "/api/config":
                self.send_json(load_config())
                return

            if parsed.path == "/api/devices":
                try:
                    afc_devs = afc_list_devices()
                    mtp_devs = mtp_list_devices()
                    # If an iPhone is connected via fast native AFC, hide duplicate slow MTP entry for Apple iPhone
                    if afc_devs:
                        mtp_devs = [d for d in mtp_devs if "iphone" not in str(d.get("name", "")).lower()]
                    for d in mtp_devs:
                        d["mode"] = "mtp"
                    self.send_json({"ok": True, "devices": afc_devs + mtp_devs, "has_afc": HAS_AFC})
                except Exception as e:
                    self.send_json({"ok": False, "devices": [], "error": str(e)})
                return

            if parsed.path == "/api/status":
                self.send_json(mgr.get_status())
                return

            if parsed.path == "/api/resort/status":
                self.send_json(resort_mgr.get_status())
                return

            if parsed.path == "/api/history":
                with db_lock:
                    total = conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0]
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT device_name, orig_name, category, capture_year, dest_path, size_bytes, imported_at FROM imports ORDER BY id DESC LIMIT 60"
                        ).fetchall()
                    ]
                self.send_json({"total": total, "recent": rows})
                return

            self.send_error(404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            if parsed.path == "/api/config":
                saved = save_config(body)
                self.send_json({"ok": True, "config": saved})
                return

            if parsed.path == "/api/pick_folder":
                initial = (body.get("initial") or r"C:\Users\10508\OneDrive\圖片").replace("'", "''")
                ps_code = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.StartPosition = 'CenterScreen'; "
                    "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    "$dlg.Description = '选择文件夹'; "
                    f"if (Test-Path -LiteralPath '{initial}') {{ $dlg.SelectedPath = '{initial}' }}; "
                    "if ($dlg.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
                )
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-STA", "-Command", ps_code],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                )
                self.send_json({"ok": True, "path": (proc.stdout or "").strip()})
                return

            if parsed.path == "/api/scan":
                ok, msg = mgr.start_scan(
                    source_type=body.get("source_type", "mtp"),
                    device_path=body.get("device_path", ""),
                    device_name=body.get("device_name", ""),
                    local_path=body.get("local_path", ""),
                )
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if parsed.path == "/api/import/start":
                ok, msg = mgr.start_import()
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if parsed.path == "/api/import/stop":
                mgr.stop()
                self.send_json({"ok": True})
                return

            if parsed.path == "/api/resort/scan":
                ok, msg = resort_mgr.start_scan(body.get("root_dir", ""))
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if parsed.path == "/api/resort/apply":
                ok, msg = resort_mgr.start_apply(sync_mtime=bool(body.get("sync_mtime", True)))
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if parsed.path == "/api/resort/stop":
                resort_mgr.stop()
                self.send_json({"ok": True})
                return

            self.send_error(404)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="iPhoneAutoArchive — iPhone 照片自动提取与归档工具")
    parser.add_argument("--port", type=int, default=8766, help="Web 端口（默认 8766）")
    parser.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    conn = init_db()
    db_lock = threading.Lock()
    mgr = ImportManager(conn, db_lock)
    resort_mgr = ResortManager()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(conn, db_lock, mgr, resort_mgr))
    url = f"http://127.0.0.1:{args.port}"
    print(f"[iPhoneAutoArchive] 已启动: {url}")
    print("[SAFE] 全程只从手机复制并归档到电脑，绝不删除手机里的原图。")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        mgr.stop()
        server.server_close()


if __name__ == "__main__":
    main()
