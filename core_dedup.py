#!/usr/bin/env python3
"""
core_dedup.py — PhotoWorkbench 查重清理核心引擎
-----------------------------------------------
支持两种扫描模式（可单独或同时开启）：
1. exact（100% 字节精确去重）：支持全部照片 + 视频 (.mp4/.mov) + RAW (.nef/.cr2/.orf/.dng) + HEIC/LIVP，
   三段加速：文件大小分组 -> 64KB 头中尾快哈希 -> 全量 SHA-256。
2. visual（视觉相似去重）：基于 64-bit dHash + aHash 感知哈希 + 多段桶索引（O(n) 极速聚类），
   可跨格式、跨分辨率、跨压缩比识别视觉高度相似图片（支持 JPG/PNG/WEBP/RAW 内嵌预览），
   并带 SQLite 持久化哈希缓存（二次调整相似度阈值秒出结果）。
3. 安全保障：
   - 后端强制每组至少保留 1 个文件，绝不允许整组误删；
   - 所有清理操作一律移入 Windows 回收站（绝不硬删），并写入 data/dedup_log.jsonl。
"""

import datetime
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from PIL import Image, ImageOps

try:
    import av as pyav
    HAS_PYAV = True
except Exception:
    HAS_PYAV = False

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
DEDUP_DB = DATA_DIR / "dedup_cache.db"
DEDUP_THUMBS = DATA_DIR / "dedup_thumbs"
DEDUP_LOG = DATA_DIR / "dedup_log.jsonl"

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".heif", ".livp"}
RAW_EXTS = {".nef", ".cr2", ".cr3", ".orf", ".arw", ".dng", ".raf", ".rw2"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".3gp", ".wmv"}
ALL_MEDIA_EXTS = PHOTO_EXTS | RAW_EXTS | VIDEO_EXTS

DUP_SUFFIX_RE = re.compile(r"_(?:s23|findx7|wa|root|loose|merged|merge|dup|resort|vid|yrfix)\d+$|\s*\(\d+\)$", re.IGNORECASE)


def init_dedup_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DEDUP_THUMBS.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DEDUP_DB), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS media_cache (
            path TEXT PRIMARY KEY,
            size_bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            dhash TEXT DEFAULT '',
            ahash TEXT DEFAULT '',
            sha256 TEXT DEFAULT '',
            thumb_name TEXT DEFAULT ''
        );
        """
    )
    conn.commit()
    return conn


def quick_hash(path: Path, size: int) -> str:
    h = hashlib.sha256()
    chunk = 65536
    with open(path, "rb") as f:
        h.update(f.read(chunk))
        if size > chunk * 2:
            f.seek(size // 2)
            h.update(f.read(chunk))
        if size > chunk:
            f.seek(max(0, size - chunk))
            h.update(f.read(chunk))
    return h.hexdigest()


def full_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def _extract_embedded_jpeg(path: Path) -> Optional[Image.Image]:
    """Fast extraction of embedded JPEG preview from Nikon/Canon/Olympus RAW/DNG."""
    try:
        with open(path, "rb") as f:
            blob = f.read(3 * 1024 * 1024)
        # Find largest SOI..EOI JPEG segment
        best = None
        start = 0
        while True:
            soi = blob.find(b"\xff\xd8\xff", start)
            if soi == -1:
                break
            eoi = blob.find(b"\xff\xd9", soi + 3)
            if eoi == -1:
                break
            seg = blob[soi : eoi + 2]
            if len(seg) > 16384 and (best is None or len(seg) > len(best)):
                best = seg
            start = eoi + 2
        if best:
            im = Image.open(io.BytesIO(best))
            im.load()
            return im
    except Exception:
        pass
    return None


def open_preview_image(path: Path) -> Optional[Image.Image]:
    """Open PIL Image for standard photos, RAW embedded preview, or video first frame (PyAV)."""
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff"}:
        try:
            im = Image.open(path)
            im = ImageOps.exif_transpose(im)
            return im
        except Exception:
            return None
    if ext in RAW_EXTS:
        return _extract_embedded_jpeg(path)
    if ext in VIDEO_EXTS and HAS_PYAV:
        try:
            with pyav.open(str(path)) as c:
                for frame in c.decode(video=0):
                    return frame.to_image()
        except Exception:
            return None
    return None


def compute_dhash_ahash(im: Image.Image) -> Tuple[str, str]:
    """Compute 64-bit dHash (gradient) and 64-bit aHash (average) as 16-char hex strings."""
    gray = im.convert("L")
    # dHash: 9x8 horizontal gradient
    small_d = gray.resize((9, 8), Image.Resampling.BILINEAR)
    px_d = list(small_d.getdata())
    dbits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            dbits = (dbits << 1) | (1 if px_d[base + col] > px_d[base + col + 1] else 0)

    # aHash: 8x8 mean comparison
    small_a = gray.resize((8, 8), Image.Resampling.BILINEAR)
    px_a = list(small_a.getdata())
    avg = sum(px_a) / 64.0
    abits = 0
    for v in px_a:
        abits = (abits << 1) | (1 if v >= avg else 0)

    return f"{dbits:016x}", f"{abits:016x}"


def ensure_thumbnail(path: Path, cache_key: str, im: Optional[Image.Image] = None) -> str:
    thumb_name = f"{cache_key[:20]}.jpg"
    tp = DEDUP_THUMBS / thumb_name
    if tp.exists():
        return thumb_name
    try:
        close_after = False
        if im is None:
            im = open_preview_image(path)
            close_after = True
        if im is None:
            return ""
        rgb = im.convert("RGB")
        rgb.thumbnail((280, 280), Image.Resampling.LANCZOS)
        rgb.save(tp, format="JPEG", quality=78, optimize=True)
        if close_after:
            im.close()
        return thumb_name
    except Exception:
        return ""


def hamming64(hex1: str, hex2: str) -> int:
    return (int(hex1, 16) ^ int(hex2, 16)).bit_count()


def send_to_recycle_bin(paths: List[str]) -> List[str]:
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return []
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    ps_tmp = DATA_DIR / f"_tmp_dedup_rec_{ts}.ps1"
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


def append_dedup_log(entries: List[Dict[str, Any]]) -> None:
    if not entries:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with open(DEDUP_LOG, "a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps({"ts": ts, **e}, ensure_ascii=False) + "\n")


class DedupManager:
    def __init__(self) -> None:
        self.conn = init_dedup_db()
        self.db_lock = threading.Lock()
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.groups: List[Dict[str, Any]] = []
        self.scan_root: str = ""
        self.status: Dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "mode": "both",
            "total": 0,
            "done": 0,
            "group_count": 0,
            "extra_files": 0,
            "reclaimable_mb": 0.0,
            "message": "就绪：选择要查重的文件夹（支持精确字节去重 + 视觉相似去重）。",
        }

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.status)

    def get_groups(self, kind: str = "all", offset: int = 0, limit: int = 60) -> Dict[str, Any]:
        with self.lock:
            filtered = self.groups if kind == "all" else [g for g in self.groups if g["kind"] == kind]
            total = len(filtered)
            slice_g = filtered[offset : offset + limit]
        return {"total_groups": total, "offset": offset, "groups": slice_g}

    def stop(self) -> None:
        self.stop_event.set()

    def _collect_targets(self, root: Path, include_videos: bool, include_raw: bool) -> List[Path]:
        allowed = set(PHOTO_EXTS)
        if include_videos:
            allowed |= VIDEO_EXTS
        if include_raw:
            allowed |= RAW_EXTS
        found: List[Path] = []
        for dp, _, fn in os.walk(root):
            for name in fn:
                p = Path(dp) / name
                if p.suffix.lower() in allowed:
                    found.append(p)
        found.sort()
        return found

    def _apply_smart_rule_to_groups(self, groups: List[Dict[str, Any]], rule: str, prefer_keyword: str = "") -> None:
        kw = prefer_keyword.strip().lower()

        def keep_score(it: Dict[str, Any]) -> Tuple:
            name = it["filename"]
            stem = Path(name).stem
            rel = it["rel_path"].lower()
            has_dup_suf = 1 if DUP_SUFFIX_RE.search(stem) else 0
            in_pref = 1 if (kw and kw in rel) else 0
            pixels = int(it.get("width", 0)) * int(it.get("height", 0))
            sz = int(it.get("size_bytes", 0))
            mt = float(it.get("mtime", 0))
            if rule == "clean_name":
                return (in_pref, -has_dup_suf, pixels, sz, -len(rel))
            if rule == "oldest":
                return (in_pref, -mt, -has_dup_suf, pixels, sz)
            if rule == "newest":
                return (in_pref, mt, -has_dup_suf, pixels, sz)
            # Default: best_quality (prefer keyword -> highest resolution -> largest size -> clean filename -> shorter path)
            return (in_pref, pixels, sz, -has_dup_suf, -len(rel))

        for g in groups:
            items = g["items"]
            if len(items) < 2:
                continue
            ranked = sorted(range(len(items)), key=lambda i: keep_score(items[i]), reverse=True)
            keeper_idx = ranked[0]
            for i, it in enumerate(items):
                it["selected_for_trash"] = (i != keeper_idx)

    def apply_rule(self, rule: str, prefer_keyword: str = "") -> Dict[str, Any]:
        with self.lock:
            self._apply_smart_rule_to_groups(self.groups, rule, prefer_keyword)
            sel_cnt = sum(1 for g in self.groups for it in g["items"] if it["selected_for_trash"])
            sel_mb = round(sum(it["size_bytes"] for g in self.groups for it in g["items"] if it["selected_for_trash"]) / 1024 / 1024, 1)
        return {"ok": True, "selected_count": sel_cnt, "selected_mb": sel_mb}

    def toggle_item(self, group_id: int, path: str, selected: bool) -> Dict[str, Any]:
        with self.lock:
            for g in self.groups:
                if g["group_id"] == group_id:
                    items = g["items"]
                    target = next((x for x in items if x["path"] == path), None)
                    if not target:
                        return {"ok": False, "error": "item not found"}
                    if selected:
                        # Safety guard: NEVER allow all items in a group to be selected for trash!
                        other_kept = [x for x in items if x["path"] != path and not x["selected_for_trash"]]
                        if not other_kept:
                            return {"ok": False, "error": "安全保护：每组至少必须保留 1 张原图，不能整组全删！"}
                    target["selected_for_trash"] = bool(selected)
                    return {"ok": True}
        return {"ok": False, "error": "group not found"}

    def recycle_selected(self, dry_run: bool = False) -> Dict[str, Any]:
        to_recycle: List[Tuple[int, Dict[str, Any]]] = []
        with self.lock:
            for g in self.groups:
                items = g["items"]
                kept = [x for x in items if not x["selected_for_trash"]]
                trashed = [x for x in items if x["selected_for_trash"]]
                if not trashed:
                    continue
                # Hard backend safety guard: refuse if group would lose its last copy
                if not kept:
                    trashed = trashed[1:]
                for it in trashed:
                    if os.path.exists(it["path"]):
                        to_recycle.append((g["group_id"], it))

        total_mb = round(sum(it["size_bytes"] for _, it in to_recycle) / 1024 / 1024, 2)
        if dry_run:
            return {"ok": True, "dry_run": True, "count": len(to_recycle), "mb": total_mb}

        recycled_paths = set(send_to_recycle_bin([it["path"] for _, it in to_recycle]))
        log_entries = []
        freed_bytes = 0
        for gid, it in to_recycle:
            if it["path"] in recycled_paths:
                freed_bytes += it["size_bytes"]
                log_entries.append({"action": "dedup_recycle", "group_id": gid, "path": it["path"], "size_bytes": it["size_bytes"]})

        append_dedup_log(log_entries)

        # Update in-memory groups to remove recycled files
        with self.lock:
            new_groups = []
            for g in self.groups:
                rem = [x for x in g["items"] if x["path"] not in recycled_paths]
                if len(rem) >= 2:
                    g["items"] = rem
                    g["waste_bytes"] = sum(x["size_bytes"] for x in rem) - max(x["size_bytes"] for x in rem)
                    new_groups.append(g)
            self.groups = new_groups
            self.status["group_count"] = len(new_groups)
            self.status["extra_files"] = sum(len(g["items"]) - 1 for g in new_groups)
            self.status["reclaimable_mb"] = round(sum(g["waste_bytes"] for g in new_groups) / 1024 / 1024, 1)

        return {
            "ok": True,
            "recycled_count": len(recycled_paths),
            "freed_mb": round(freed_bytes / 1024 / 1024, 2),
            "log_path": str(DEDUP_LOG),
        }

    def start_scan(
        self,
        root_dir: str,
        mode: str = "both",  # exact | visual | both
        similarity: int = 92,  # 85..100 -> max hamming distance
        include_videos: bool = True,
        include_raw: bool = True,
        rule: str = "best_quality",
        prefer_keyword: str = "",
    ) -> Tuple[bool, str]:
        root = Path(root_dir.strip().strip('"'))
        if not root.exists() or not root.is_dir():
            return False, f"目录不存在: {root_dir}"

        with self.lock:
            if self.status["running"]:
                return False, "查重扫描正在运行中"
            self.stop_event.clear()
            self.scan_root = str(root)
            self.groups = []
            self.status.update(
                {
                    "running": True,
                    "phase": "collecting",
                    "mode": mode,
                    "total": 0,
                    "done": 0,
                    "group_count": 0,
                    "extra_files": 0,
                    "reclaimable_mb": 0.0,
                    "message": f"正在扫描 {root} 的文件列表...",
                }
            )

        def worker() -> None:
            t0 = time.time()
            try:
                files = self._collect_targets(root, include_videos=include_videos, include_raw=include_raw)
                with self.lock:
                    self.status["total"] = len(files)
                    self.status["message"] = f"共发现 {len(files)} 个文件，开始分析..."

                # Load SQLite cache
                cache_map: Dict[str, Dict[str, Any]] = {}
                with self.db_lock:
                    for r in self.conn.execute("SELECT * FROM media_cache"):
                        cache_map[r["path"]] = dict(r)

                file_meta: Dict[str, Dict[str, Any]] = {}
                by_size: Dict[int, List[Path]] = defaultdict(list)

                for p in files:
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    sp = str(p)
                    file_meta[sp] = {
                        "path": sp,
                        "rel_path": str(p.relative_to(root)),
                        "filename": p.name,
                        "ext": p.suffix.lower(),
                        "size_bytes": st.st_size,
                        "mtime": st.st_mtime,
                        "width": 0,
                        "height": 0,
                        "thumb_name": "",
                        "dhash": "",
                        "ahash": "",
                        "sha256": "",
                    }
                    c = cache_map.get(sp)
                    if c and c["size_bytes"] == st.st_size and abs(c["mtime"] - st.st_mtime) < 1.0:
                        file_meta[sp]["width"] = c["width"]
                        file_meta[sp]["height"] = c["height"]
                        file_meta[sp]["dhash"] = c["dhash"]
                        file_meta[sp]["ahash"] = c["ahash"]
                        file_meta[sp]["sha256"] = c["sha256"]
                        file_meta[sp]["thumb_name"] = c["thumb_name"]
                    if st.st_size > 0:
                        by_size[st.st_size].append(p)

                groups_out: List[Dict[str, Any]] = []
                exact_grouped_paths: Set[str] = set()
                gid_seq = 1

                # -------- PASS 1: EXACT SHA-256 DEDUP --------
                if mode in ("exact", "both"):
                    size_dups = [ps for ps in by_size.values() if len(ps) >= 2]
                    cand_total = sum(len(ps) for ps in size_dups)
                    with self.lock:
                        self.status["phase"] = "exact"
                        self.status["total"] = max(1, cand_total)
                        self.status["done"] = 0
                        self.status["message"] = f"精确查重中：发现 {cand_total} 个同体积候选文件，正在计算 SHA-256..."

                    done_ex = 0
                    by_q = defaultdict(list)
                    for ps in size_dups:
                        if self.stop_event.is_set():
                            break
                        sz = file_meta[str(ps[0])]["size_bytes"]
                        for p in ps:
                            try:
                                by_q[(sz, quick_hash(p, sz))].append(p)
                            except OSError:
                                pass
                            done_ex += 1
                            if done_ex % 25 == 0 or done_ex == cand_total:
                                with self.lock:
                                    self.status["done"] = done_ex

                    cache_updates = []
                    for (sz, _), qpaths in by_q.items():
                        if self.stop_event.is_set():
                            break
                        if len(qpaths) < 2:
                            continue
                        by_full = defaultdict(list)
                        for p in qpaths:
                            sp = str(p)
                            sha = file_meta[sp]["sha256"]
                            if not sha:
                                try:
                                    sha = full_sha256(p)
                                    file_meta[sp]["sha256"] = sha
                                except OSError:
                                    continue
                            by_full[sha].append(sp)

                        for sha, spaths in by_full.items():
                            if len(spaths) < 2:
                                continue
                            items = []
                            for sp in spaths:
                                exact_grouped_paths.add(sp)
                                m = file_meta[sp]
                                if not m["thumb_name"] or not (DEDUP_THUMBS / m["thumb_name"]).exists():
                                    im = open_preview_image(Path(sp))
                                    if im is not None:
                                        m["width"], m["height"] = im.size
                                        m["thumb_name"] = ensure_thumbnail(Path(sp), sha, im=im)
                                        im.close()
                                cache_updates.append(m)
                                items.append(
                                    {
                                        "path": m["path"],
                                        "rel_path": m["rel_path"],
                                        "filename": m["filename"],
                                        "ext": m["ext"],
                                        "size_bytes": m["size_bytes"],
                                        "mtime": m["mtime"],
                                        "width": m["width"],
                                        "height": m["height"],
                                        "thumb_name": m["thumb_name"],
                                        "selected_for_trash": False,
                                    }
                                )
                            groups_out.append(
                                {
                                    "group_id": gid_seq,
                                    "kind": "exact",
                                    "similarity": 100,
                                    "waste_bytes": sz * (len(items) - 1),
                                    "items": items,
                                }
                            )
                            gid_seq += 1

                    if cache_updates:
                        with self.db_lock:
                            self.conn.executemany(
                                """INSERT INTO media_cache(path,size_bytes,mtime,width,height,dhash,ahash,sha256,thumb_name)
                                   VALUES(:path,:size_bytes,:mtime,:width,:height,:dhash,:ahash,:sha256,:thumb_name)
                                   ON CONFLICT(path) DO UPDATE SET
                                     size_bytes=excluded.size_bytes, mtime=excluded.mtime,
                                     width=excluded.width, height=excluded.height,
                                     sha256=COALESCE(NULLIF(excluded.sha256,''), sha256),
                                     thumb_name=COALESCE(NULLIF(excluded.thumb_name,''), thumb_name)""",
                                cache_updates,
                            )
                            self.conn.commit()

                # -------- PASS 2: VISUAL PERCEPTUAL HASH DEDUP --------
                if mode in ("visual", "both") and not self.stop_event.is_set():
                    visual_exts = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"} | (RAW_EXTS if include_raw else set())
                    vis_paths = [
                        sp for sp, m in file_meta.items()
                        if m["ext"] in visual_exts and sp not in exact_grouped_paths
                    ]
                    with self.lock:
                        self.status["phase"] = "visual_hash"
                        self.status["total"] = max(1, len(vis_paths))
                        self.status["done"] = 0
                        self.status["message"] = f"视觉查重中：正在提取 {len(vis_paths)} 张图片的感知指纹（已缓存的自动跳过）..."

                    new_cache_rows = []
                    hashed_list: List[Dict[str, Any]] = []
                    for idx, sp in enumerate(vis_paths, 1):
                        if self.stop_event.is_set():
                            break
                        m = file_meta[sp]
                        if not m["dhash"]:
                            im = open_preview_image(Path(sp))
                            if im is not None:
                                try:
                                    m["width"], m["height"] = im.size
                                    dh, ah = compute_dhash_ahash(im)
                                    m["dhash"], m["ahash"] = dh, ah
                                    new_cache_rows.append(m)
                                finally:
                                    im.close()
                        if m["dhash"]:
                            hashed_list.append(m)
                        if idx % 40 == 0 or idx == len(vis_paths):
                            if new_cache_rows:
                                with self.db_lock:
                                    self.conn.executemany(
                                        """INSERT INTO media_cache(path,size_bytes,mtime,width,height,dhash,ahash,sha256,thumb_name)
                                           VALUES(:path,:size_bytes,:mtime,:width,:height,:dhash,:ahash,:sha256,:thumb_name)
                                           ON CONFLICT(path) DO UPDATE SET
                                             size_bytes=excluded.size_bytes, mtime=excluded.mtime,
                                             width=excluded.width, height=excluded.height,
                                             dhash=excluded.dhash, ahash=excluded.ahash""",
                                        new_cache_rows,
                                    )
                                    self.conn.commit()
                                new_cache_rows.clear()
                            with self.lock:
                                self.status["done"] = idx
                                self.status["message"] = f"视觉指纹提取 {idx}/{len(vis_paths)}..."

                    if not self.stop_event.is_set() and len(hashed_list) >= 2:
                        with self.lock:
                            self.status["phase"] = "visual_cluster"
                            self.status["message"] = f"正在对 {len(hashed_list)} 张图片做多段哈希极速聚类..."

                        # Map similarity (85..100) to max Hamming distance (0..9)
                        max_dist = max(0, min(10, round((100 - similarity) * 64 / 100.0)))
                        # Multi-index banding: 8 bands of 8 bits (2 hex chars each) guarantees catching any pair with dist <= 7
                        bands = [defaultdict(list) for _ in range(8)]
                        for idx, m in enumerate(hashed_list):
                            dh = m["dhash"]
                            for b in range(8):
                                bands[b][dh[b * 2 : b * 2 + 2]].append(idx)

                        parent = list(range(len(hashed_list)))

                        def find(x: int) -> int:
                            while parent[x] != x:
                                parent[x] = parent[parent[x]]
                                x = parent[x]
                            return x

                        def union(a: int, b: int) -> None:
                            ra, rb = find(a), find(b)
                            if ra != rb:
                                parent[rb] = ra

                        pair_min_dist: Dict[int, int] = {}
                        for idx, m in enumerate(hashed_list):
                            dh = m["dhash"]
                            ah = m["ahash"]
                            cands: Set[int] = set()
                            for b in range(8):
                                bucket = bands[b][dh[b * 2 : b * 2 + 2]]
                                if len(bucket) <= 120:
                                    for j in bucket:
                                        if j > idx:
                                            cands.add(j)
                            for j in cands:
                                mj = hashed_list[j]
                                dd = hamming64(dh, mj["dhash"])
                                if dd <= max_dist:
                                    ad = hamming64(ah, mj["ahash"])
                                    # Cross-verify with aHash to eliminate false positives
                                    if ad <= max_dist + 4:
                                        union(idx, j)
                                        pair_min_dist[idx] = min(pair_min_dist.get(idx, 64), dd)

                        comp_map: Dict[int, List[int]] = defaultdict(list)
                        for idx in range(len(hashed_list)):
                            comp_map[find(idx)].append(idx)

                        thumb_updates = []
                        for comp in comp_map.values():
                            if len(comp) < 2 or len(comp) > 30:
                                continue
                            items = []
                            best_d = 64
                            for idx in comp:
                                m = hashed_list[idx]
                                best_d = min(best_d, pair_min_dist.get(idx, 0))
                                if not m["thumb_name"] or not (DEDUP_THUMBS / m["thumb_name"]).exists():
                                    key_hex = hashlib.md5(m["path"].encode("utf-8")).hexdigest()
                                    m["thumb_name"] = ensure_thumbnail(Path(m["path"]), key_hex)
                                    thumb_updates.append(m)
                                items.append(
                                    {
                                        "path": m["path"],
                                        "rel_path": m["rel_path"],
                                        "filename": m["filename"],
                                        "ext": m["ext"],
                                        "size_bytes": m["size_bytes"],
                                        "mtime": m["mtime"],
                                        "width": m["width"],
                                        "height": m["height"],
                                        "thumb_name": m["thumb_name"],
                                        "selected_for_trash": False,
                                    }
                                )
                            sim_pct = max(similarity, round((1.0 - best_d / 64.0) * 100))
                            waste = sum(x["size_bytes"] for x in items) - max(x["size_bytes"] for x in items)
                            groups_out.append(
                                {
                                    "group_id": gid_seq,
                                    "kind": "visual",
                                    "similarity": sim_pct,
                                    "waste_bytes": waste,
                                    "items": items,
                                }
                            )
                            gid_seq += 1

                        if thumb_updates:
                            with self.db_lock:
                                self.conn.executemany(
                                    "UPDATE media_cache SET thumb_name=:thumb_name WHERE path=:path",
                                    thumb_updates,
                                )
                                self.conn.commit()

                # Sort groups by largest reclaimable space first and apply smart selection rule
                groups_out.sort(key=lambda g: -g["waste_bytes"])
                self._apply_smart_rule_to_groups(groups_out, rule=rule, prefer_keyword=prefer_keyword)
                extra_cnt = sum(len(g["items"]) - 1 for g in groups_out)
                reclaim_mb = round(sum(g["waste_bytes"] for g in groups_out) / 1024 / 1024, 1)
                elapsed = time.time() - t0

                with self.lock:
                    self.groups = groups_out
                    self.status["running"] = False
                    self.status["phase"] = "done"
                    self.status["group_count"] = len(groups_out)
                    self.status["extra_files"] = extra_cnt
                    self.status["reclaimable_mb"] = reclaim_mb
                    self.status["message"] = (
                        f"查重完成（耗时 {elapsed:.1f}s）：共发现 {len(groups_out)} 组 / {extra_cnt} 个多余副本，"
                        f"预计可释放 {reclaim_mb} MB（已按智能规则自动勾选，每组强制至少留 1 张）"
                    )
            except Exception as e:
                with self.lock:
                    self.status["running"] = False
                    self.status["phase"] = "error"
                    self.status["message"] = f"查重出错：{e}"

        threading.Thread(target=worker, daemon=True).start()
        return True, "查重任务已启动"
