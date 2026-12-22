#!/usr/bin/env python3
"""
PhotoWorkbench — 统一本地照片工作台
整合三大核心模块：
  1. 📱 iPhone / 手机导入归档（原生 Apple AFC 极速通道 + MTP + 本地目录，支持校验后可选删源图）
  2. 📸 AI 截图与杂图分拣清理（Gemini 3.5 Flash Lite 五桶分类含「E_实拍照片」保护 + 离线 OCR + 回收站清理）
  3. 🕒 真实拍摄/创建媒体日期重排（PyAV + EXIF + HEIC + LIVP，自动对齐文件修改时间 mtime）
"""

import argparse
import json
import mimetypes
import os
import subprocess
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List

import core_archive as ca
import core_dedup as cd
import core_triage as ct

APP_DIR = Path(__file__).resolve().parent
WEB_DIR = APP_DIR / "web"


def make_handler(
    imp_conn: Any,
    imp_lock: threading.Lock,
    imp_mgr: ca.ImportManager,
    resort_mgr: ca.ResortManager,
    tri_conn: Any,
    tri_lock: threading.Lock,
    tri_scan_mgr: ct.ScanManager,
    dedup_mgr: cd.DedupManager,
):
    class WorkbenchHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_json(self, obj: Any, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                html = (WEB_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            # ---------- Unified Config ----------
            if path == "/api/config":
                acfg = ca.load_config()
                tcfg = ct.load_local_config()
                self.send_json(
                    {
                        **acfg,
                        "default_provider": tcfg.get("default_provider", "gemini"),
                        "default_gemini_model": tcfg.get("gemini_model", ct.DEFAULT_GEMINI_MODEL),
                        "has_gemini_key": bool(
                            tcfg.get("gemini_api_key")
                            or os.environ.get("GEMINI_API_KEY")
                            or os.environ.get("GOOGLE_API_KEY")
                        ),
                        "has_openai_key": bool(
                            tcfg.get("openai_api_key")
                            or os.environ.get("OPENAI_API_KEY")
                            or os.environ.get("DASHSCOPE_API_KEY")
                            or os.environ.get("OPENROUTER_API_KEY")
                        ),
                        "has_afc": ca.HAS_AFC,
                        "has_pyav": ca.HAS_PYAV,
                    }
                )
                return

            # ---------- Tab 1: iPhone / Phone Importer ----------
            if path == "/api/devices":
                try:
                    afc_devs = ca.afc_list_devices()
                    mtp_devs = ca.mtp_list_devices()
                    if afc_devs:
                        mtp_devs = [d for d in mtp_devs if "iphone" not in str(d.get("name", "")).lower()]
                    for d in mtp_devs:
                        d["mode"] = "mtp"
                    self.send_json({"ok": True, "devices": afc_devs + mtp_devs, "has_afc": ca.HAS_AFC})
                except Exception as e:
                    self.send_json({"ok": False, "devices": [], "error": str(e)})
                return

            if path == "/api/import/status":
                self.send_json(imp_mgr.get_status())
                return

            if path == "/api/import/history":
                with imp_lock:
                    total = imp_conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0]
                    rows = [
                        dict(r)
                        for r in imp_conn.execute(
                            "SELECT device_name, orig_name, category, capture_year, dest_path, size_bytes, imported_at "
                            "FROM imports ORDER BY id DESC LIMIT 60"
                        ).fetchall()
                    ]
                self.send_json({"total": total, "recent": rows})
                return

            # ---------- Tab 2: AI Screenshot Triage ----------
            if path == "/api/triage/scan_status":
                self.send_json(tri_scan_mgr.get_status())
                return

            if path == "/api/triage/stats":
                with tri_lock:
                    total = tri_conn.execute("SELECT COUNT(*) FROM items WHERE status='active'").fetchone()[0]
                    recycled = tri_conn.execute("SELECT COUNT(*) FROM items WHERE status='recycled'").fetchone()[0]
                    by_bucket = dict(
                        tri_conn.execute(
                            "SELECT bucket, COUNT(*) FROM items WHERE status='active' GROUP BY bucket"
                        ).fetchall()
                    )
                    by_decision = dict(
                        tri_conn.execute(
                            "SELECT decision, COUNT(*) FROM items WHERE status='active' GROUP BY decision"
                        ).fetchall()
                    )
                    trash_bytes = tri_conn.execute(
                        "SELECT COALESCE(SUM(size_bytes), 0) FROM items WHERE status='active' AND decision='trash'"
                    ).fetchone()[0]
                self.send_json(
                    {
                        "total": total,
                        "recycled": recycled,
                        "buckets": by_bucket,
                        "bucket_labels": ct.BUCKETS,
                        "decisions": by_decision,
                        "trash_mb": round(trash_bytes / 1024 / 1024, 1),
                    }
                )
                return

            if path == "/api/triage/items":
                bucket = (qs.get("bucket") or ["all"])[0]
                decision = (qs.get("decision") or ["all"])[0]
                max_score = (qs.get("max_score") or ["5"])[0]
                q = (qs.get("q") or [""])[0].strip()
                sort_by = (qs.get("sort") or ["score_asc"])[0]

                where = ["status = 'active'", "keep_score <= ?"]
                params: List[Any] = [int(max_score)]
                if bucket != "all":
                    where.append("bucket = ?")
                    params.append(bucket)
                if decision != "all":
                    where.append("decision = ?")
                    params.append(decision)
                if q:
                    where.append("(filename LIKE ? OR summary LIKE ? OR reason LIKE ? OR ocr_text LIKE ?)")
                    like = f"%{q}%"
                    params.extend([like, like, like, like])

                order_map = {
                    "score_asc": "keep_score ASC, mtime DESC",
                    "score_desc": "keep_score DESC, mtime DESC",
                    "newest": "mtime DESC",
                    "oldest": "mtime ASC",
                    "largest": "size_bytes DESC",
                }
                order_sql = order_map.get(sort_by, "keep_score ASC, mtime DESC")
                sql = (
                    "SELECT id, path, filename, folder, size_bytes, mtime, width, height, "
                    "thumb_name, provider, bucket, keep_score, summary, reason, ocr_text, decision "
                    f"FROM items WHERE {' AND '.join(where)} ORDER BY {order_sql}"
                )
                with tri_lock:
                    rows = [dict(r) for r in tri_conn.execute(sql, params).fetchall()]
                self.send_json({"items": rows, "count": len(rows)})
                return

            if path.startswith("/thumb/"):
                name = os.path.basename(path[len("/thumb/") :])
                fp = ct.THUMBS_DIR / name
                if fp.exists():
                    data = fp.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_error(404)
                return

            if path.startswith("/full/"):
                try:
                    item_id = int(path[len("/full/") :])
                except ValueError:
                    self.send_error(400)
                    return
                with tri_lock:
                    row = tri_conn.execute("SELECT path FROM items WHERE id = ?", (item_id,)).fetchone()
                if not row:
                    self.send_error(404)
                    return
                fp = Path(row["path"])
                if not fp.exists():
                    self.send_error(404, "File no longer exists")
                    return
                mime, _ = mimetypes.guess_type(str(fp))
                data = fp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            # ---------- Tab 3: True-Date Re-Sort ----------
            if path == "/api/resort/status":
                self.send_json(resort_mgr.get_status())
                return

            # ---------- Tab 4: Duplicate Finder ----------
            if path == "/api/dedup/status":
                self.send_json(dedup_mgr.get_status())
                return

            if path == "/api/dedup/groups":
                kind = (qs.get("kind") or ["all"])[0]
                offset = int((qs.get("offset") or ["0"])[0])
                limit = int((qs.get("limit") or ["60"])[0])
                self.send_json(dedup_mgr.get_groups(kind=kind, offset=offset, limit=limit))
                return

            if path.startswith("/dedup_thumb/"):
                name = os.path.basename(path[len("/dedup_thumb/") :])
                fp = cd.DEDUP_THUMBS / name
                if fp.exists():
                    data = fp.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "max-age=86400")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_error(404)
                return

            self.send_error(404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            # ---------- Shared ----------
            if path == "/api/config":
                saved = ca.save_config(body)
                self.send_json({"ok": True, "config": saved})
                return

            if path == "/api/pick_folder":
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

            # ---------- Tab 1: iPhone / Phone Importer ----------
            if path == "/api/import/scan":
                ok, msg = imp_mgr.start_scan(
                    source_type=body.get("source_type", "afc"),
                    device_path=body.get("device_path", ""),
                    device_name=body.get("device_name", ""),
                    local_path=body.get("local_path", ""),
                )
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/import/start":
                ok, msg = imp_mgr.start_import()
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/import/stop":
                imp_mgr.stop()
                self.send_json({"ok": True})
                return

            # ---------- Tab 2: AI Screenshot Triage ----------
            if path == "/api/triage/start_scan":
                acfg = ca.load_config()
                default_ss = acfg.get("screenshot_dir") or ct.DEFAULT_SCAN_DIR
                paths = body.get("paths") or [body.get("path") or default_ss]
                if isinstance(paths, str):
                    paths = [paths]
                ok, msg = tri_scan_mgr.start(
                    paths=paths,
                    provider=body.get("provider", "gemini"),
                    model=body.get("model", ""),
                    api_key=body.get("api_key", ""),
                    base_url=body.get("base_url", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
                    workers=int(body.get("workers", 6)),
                    limit=int(body.get("limit", 0)),
                    rescan=bool(body.get("rescan", False)),
                    upgrade_offline=bool(body.get("upgrade_offline", False)),
                    block=False,
                )
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/triage/stop_scan":
                tri_scan_mgr.stop()
                self.send_json({"ok": True})
                return

            if path == "/api/triage/update":
                item_id = int(body["id"])
                updates: List[str] = []
                params: List[Any] = []
                if "decision" in body and body["decision"] in ("pending", "keep", "trash"):
                    updates.append("decision = ?")
                    params.append(body["decision"])
                if "bucket" in body and body["bucket"] in ct.BUCKETS:
                    updates.append("bucket = ?")
                    params.append(body["bucket"])
                if updates:
                    params.append(item_id)
                    with tri_lock:
                        tri_conn.execute(f"UPDATE items SET {', '.join(updates)} WHERE id = ?", params)
                        tri_conn.commit()
                self.send_json({"ok": True})
                return

            if path == "/api/triage/batch_decision":
                ids = [int(i) for i in body.get("ids", [])]
                decision = body.get("decision")
                if decision not in ("pending", "keep", "trash") or not ids:
                    self.send_json({"ok": False, "error": "invalid params"}, status=400)
                    return
                ph = ",".join("?" for _ in ids)
                with tri_lock:
                    tri_conn.execute(
                        f"UPDATE items SET decision = ? WHERE status='active' AND id IN ({ph})",
                        [decision] + ids,
                    )
                    tri_conn.commit()
                self.send_json({"ok": True, "updated": len(ids)})
                return

            if path == "/api/triage/apply_recycle":
                res = ct.apply_recycle_trash(
                    tri_conn, tri_lock, item_ids=body.get("ids"), dry_run=bool(body.get("dry_run", False))
                )
                self.send_json(res)
                return

            if path == "/api/triage/apply_buckets":
                res = ct.apply_organize_buckets(
                    tri_conn,
                    tri_lock,
                    dest_root=(body.get("dest_root") or "").strip() or None,
                    mode=body.get("mode", "buckets"),
                    dry_run=bool(body.get("dry_run", False)),
                )
                self.send_json(res)
                return

            if path == "/api/triage/export":
                with tri_lock:
                    res = ct.export_decisions(tri_conn, ct.DATA_DIR / "exports")
                self.send_json({"ok": True, **res})
                return

            # ---------- Tab 3: True-Date Re-Sort ----------
            if path == "/api/resort/scan":
                ok, msg = resort_mgr.start_scan(body.get("root_dir", ""))
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/resort/apply":
                ok, msg = resort_mgr.start_apply(sync_mtime=bool(body.get("sync_mtime", True)))
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/resort/stop":
                resort_mgr.stop()
                self.send_json({"ok": True})
                return

            # ---------- Tab 4: Duplicate Finder ----------
            if path == "/api/dedup/scan":
                ok, msg = dedup_mgr.start_scan(
                    root_dir=body.get("root_dir", ""),
                    mode=body.get("mode", "both"),
                    similarity=int(body.get("similarity", 94)),
                    include_videos=bool(body.get("include_videos", True)),
                    include_raw=bool(body.get("include_raw", True)),
                    rule=body.get("rule", "best_quality"),
                    prefer_keyword=body.get("prefer_keyword", ""),
                )
                self.send_json({"ok": ok, "message": msg}, status=200 if ok else 400)
                return

            if path == "/api/dedup/stop":
                dedup_mgr.stop()
                self.send_json({"ok": True})
                return

            if path == "/api/dedup/apply_rule":
                res = dedup_mgr.apply_rule(
                    rule=body.get("rule", "best_quality"),
                    prefer_keyword=body.get("prefer_keyword", ""),
                )
                self.send_json(res)
                return

            if path == "/api/dedup/toggle":
                res = dedup_mgr.toggle_item(
                    group_id=int(body["group_id"]),
                    path=body["path"],
                    selected=bool(body["selected"]),
                )
                self.send_json(res, status=200 if res.get("ok") else 400)
                return

            if path == "/api/dedup/recycle":
                res = dedup_mgr.recycle_selected(dry_run=bool(body.get("dry_run", False)))
                self.send_json(res)
                return

            self.send_error(404)

    return WorkbenchHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="PhotoWorkbench — 统一本地照片工作台")
    parser.add_argument("--port", type=int, default=8780, help="监听端口（默认 8780）")
    parser.add_argument("--no-open", action="store_true", help="启动时不自动打开浏览器")
    args = parser.parse_args()

    imp_conn = ca.init_db()
    imp_lock = threading.Lock()
    imp_mgr = ca.ImportManager(imp_conn, imp_lock)
    resort_mgr = ca.ResortManager()

    tri_conn = ct.init_db()
    tri_lock = threading.Lock()
    tri_scan_mgr = ct.ScanManager(tri_conn, tri_lock)
    dedup_mgr = cd.DedupManager()

    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port),
        make_handler(imp_conn, imp_lock, imp_mgr, resort_mgr, tri_conn, tri_lock, tri_scan_mgr, dedup_mgr),
    )
    url = f"http://127.0.0.1:{args.port}"
    print(f"[PhotoWorkbench] 统一工作台已启动: {url}")
    print(f"[INFO] 原生 Apple AFC: {'可用' if ca.HAS_AFC else '未启用'} | PyAV: {'可用' if ca.HAS_PYAV else '未启用'} | 查重引擎: 已就绪")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        imp_mgr.stop()
        tri_scan_mgr.stop()
        resort_mgr.stop()
        dedup_mgr.stop()
        server.server_close()


if __name__ == "__main__":
    main()
