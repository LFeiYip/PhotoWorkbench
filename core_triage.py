#!/usr/bin/env python3
"""
ScreenshotTriage — AI 截图自动分拣、可视化审核与安全清理工具
--------------------------------------------------------------
核心能力：
1. 支持 3 种分析引擎：Windows 内置中文 OCR（100% 离线免费）、Gemini 视觉 API、OpenAI 兼容视觉 API（百炼/硅基流动/Ollama）。
2. 本地 Web 审核台（start_ui.bat / python triage.py serve）：
   - 网页内一键启动/暂停扫描，实时进度条；
   - 四大分桶浏览、保留分排序、关键词检索 OCR/摘要、紧凑网格整桶标记、灯箱键盘极速审核；
   - 网页内一键将“待清理”移入 Windows 回收站（绝不硬删）；
   - 网页内一键按分桶将原图整理到子文件夹，同步更新数据库并写入完整回溯日志 data/action_log.jsonl。
"""

import argparse
import base64
import concurrent.futures
import csv
import datetime
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageOps

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
THUMBS_DIR = DATA_DIR / "thumbs"
WEB_DIR = APP_DIR / "web"
DB_PATH = DATA_DIR / "triage.db"
ACTION_LOG_PATH = DATA_DIR / "action_log.jsonl"
CONFIG_LOCAL_PATH = APP_DIR / "config.local.json"
OCR_PS1 = APP_DIR / "win_ocr_worker.ps1"

DEFAULT_SCAN_DIR = r"C:\Users\10508\OneDrive\圖片\02_手机照片\手机截图与APP保存\手机截图"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def load_local_config() -> Dict[str, Any]:
    if CONFIG_LOCAL_PATH.exists():
        try:
            return json.loads(CONFIG_LOCAL_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}

BUCKETS = {
    "A_trash": "A_高概率垃圾",
    "B_info": "B_资讯与工具",
    "C_social": "C_聊天与社交回忆",
    "D_memory": "D_生活纪念与灵感",
    "E_photo": "E_实拍照片",
}

VISION_SYSTEM_PROMPT = """你是一个专业的个人相册整理助手。你的任务是把用户的图片分类到以下 5 个桶之一，帮助用户“删掉无意义截图，留住真实照片和能勾起回忆的珍贵截图”。

请严格输出合法的 JSON（不要输出任何 markdown 代码块或额外文字），格式如下：
{
  "bucket": "A_trash" | "B_info" | "C_social" | "D_memory" | "E_photo",
  "keep_score": 1到5的整数（1=毫无价值强烈建议删，2=大概率无用，3=可留可删，4=有记忆或参考价值建议留，5=真实照片或珍贵回忆务必留）,
  "summary": "15字以内简短描述画面内容（简体中文）",
  "reason": "25字以内说明归类理由（简体中文）"
}

五个分桶定义：
- E_photo（实拍照片）：微信/聊天保存或相册里的真实实拍照片（人物、合照、自拍、风景、美食、宠物、日常随拍等，画面主体是现实拍摄画面而非手机App界面），一律给 5 分保护！
- A_trash（高概率垃圾）：付款成功/账单/转账流水、快递物流/取件码、短信验证码/登录确认、电商订单/普通商品详情页、广告弹窗、软件报错/权限提示、锁屏误触/空白黑屏、导航临时截图、纯二维码/临时票码。
- B_info（资讯与工具）：股票行情/K线/持仓（如富途等）、技术文档/代码/教程、普通新闻网页、比价对比、软件设置页、待查资料、工作/学习临时笔记。
- C_social（聊天与社交回忆）：微信/QQ/WhatsApp/LINE/Instagram/朋友圈/小红书/微博等有真实情感互动、朋友对话、搞笑吐槽、重要关系动态或让人想回味的社交截图。
- D_memory（生活纪念与灵感）：机票/高铁票/演唱会/电影票纪念、旅行路线/攻略/美食清单、喜欢的书摘/金句、摄影构图/审美参考、游戏成就/纪念画面、有个人纪念意义的时刻。

判断原则：只要画面是真实拍摄的照片（即使没有EXIF、来自微信保存），优先归入 E_photo；若是聊天或温情/搞笑回忆截图，归入 C_social 或 D_memory，宁可保守也绝不把真照片或珍贵回忆误判为 A_trash。"""


# ----------------------------
# Database & Action Log Helpers
# ----------------------------
def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            sha256 TEXT NOT NULL,
            filename TEXT NOT NULL,
            folder TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime REAL NOT NULL,
            width INTEGER DEFAULT 0,
            height INTEGER DEFAULT 0,
            thumb_name TEXT DEFAULT '',
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            bucket TEXT NOT NULL,
            keep_score INTEGER NOT NULL,
            summary TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            ocr_text TEXT DEFAULT '',
            decision TEXT DEFAULT 'pending',
            status TEXT DEFAULT 'active',
            scanned_at TEXT NOT NULL
        );
        """
    )
    # Migrate older DBs smoothly if `status` column is missing
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "status" not in cols:
        conn.execute("ALTER TABLE items ADD COLUMN status TEXT DEFAULT 'active';")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_bucket ON items(bucket);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_decision ON items(decision);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_sha256 ON items(sha256);")
    conn.commit()
    return conn


def append_action_log(entries: List[Dict[str, Any]]) -> None:
    if not entries:
        return
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with open(ACTION_LOG_PATH, "a", encoding="utf-8") as f:
        for e in entries:
            rec = {"ts": ts, **e}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def send_files_to_recycle_bin(paths: List[str]) -> List[str]:
    """Send files safely to Windows Recycle Bin (never hard-delete)."""
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return []
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    ps_tmp = DATA_DIR / f"_tmp_recycle_{ts}.ps1"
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
# Image & OCR Helpers
# ----------------------------
def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_image_info_and_jpeg(
    path: Path, max_side: int = 512, thumb_max: int = 360, sha256_hex: str = ""
) -> Tuple[int, int, bytes, str]:
    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        orig_w, orig_h = im.size
        rgb = im.convert("RGB")

        thumb_name = f"{sha256_hex[:20]}.jpg" if sha256_hex else ""
        if thumb_name:
            thumb_path = THUMBS_DIR / thumb_name
            if not thumb_path.exists():
                t_im = rgb.copy()
                t_im.thumbnail((thumb_max, thumb_max), Image.Resampling.LANCZOS)
                t_im.save(thumb_path, format="JPEG", quality=80, optimize=True)

        api_im = rgb.copy()
        api_im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        api_im.save(buf, format="JPEG", quality=82)
        return orig_w, orig_h, buf.getvalue(), thumb_name


def parse_json_response(raw_text: str) -> Dict[str, Any]:
    text = (raw_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m:
        text = m.group(0)
    data = json.loads(text)
    bucket = str(data.get("bucket", "B_info")).strip()
    if bucket not in BUCKETS:
        bucket = "B_info"
    try:
        score = int(data.get("keep_score", 3))
    except (ValueError, TypeError):
        score = 3
    score = max(1, min(5, score))
    return {
        "bucket": bucket,
        "keep_score": score,
        "summary": str(data.get("summary", ""))[:100],
        "reason": str(data.get("reason", ""))[:160],
    }


def classify_gemini(jpeg_bytes: bytes, api_key: str, model: str, timeout: int = 45) -> Dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": VISION_SYSTEM_PROMPT},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                ]
            }
        ],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    raw_payload = json.dumps(payload).encode("utf-8")
    last_err: Optional[Exception] = None
    for attempt in range(4):
        req = urllib.request.Request(
            url,
            data=raw_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            candidates = body.get("candidates") or []
            if not candidates:
                raise RuntimeError(f"Gemini empty candidates: {body}")
            parts = candidates[0].get("content", {}).get("parts", [])
            text = "".join(p.get("text", "") for p in parts)
            return parse_json_response(text)
        except urllib.error.HTTPError as he:
            last_err = he
            if he.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(1.5 * (2 ** attempt))
                continue
            err_detail = he.read().decode("utf-8", errors="replace")[:260]
            raise RuntimeError(f"HTTP {he.code}: {err_detail}") from he
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(1.5 * (2 ** attempt))
                continue
            raise
    raise RuntimeError(f"Gemini request failed: {last_err}")


def classify_openai_compat(
    jpeg_bytes: bytes, api_key: str, model: str, base_url: str, timeout: int = 60
) -> Dict[str, Any]:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": VISION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "请分析这张截图并返回规定的 JSON。"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            },
        ],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    content = body["choices"][0]["message"]["content"]
    if isinstance(content, list):
        content = "".join(item.get("text", "") for item in content if isinstance(item, dict))
    return parse_json_response(content)


class WinOcrPool:
    def __init__(self, lang_tag: str = "zh-Hans-CN"):
        self.lock = threading.Lock()
        self.proc = subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(OCR_PS1),
                "-LangTag",
                lang_tag,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

    def recognize(self, image_path: Path) -> str:
        with self.lock:
            if self.proc.poll() is not None:
                raise RuntimeError("WinRT OCR worker exited unexpectedly.")
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write(str(image_path) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                return ""
            try:
                data = json.loads(line)
                return str(data.get("text") or "")
            except json.JSONDecodeError:
                return ""

    def close(self) -> None:
        try:
            if self.proc.poll() is None and self.proc.stdin:
                self.proc.stdin.write("__EXIT__\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


OFFLINE_RULES = {
    "A_trash": [
        "支付成功", "付款成功", "实付款", "订单编号", "订单号", "交易单号", "商户单号", "已支付",
        "确认收货", "待付款", "待发货", "待收货", "退款成功", "售后", "发票", "电子发票",
        "账单详情", "转账成功", "收款方", "余额", "支付宝", "微信支付", "PayMe", "FPS", "Alipay",
        "Payment Successful", "Order ID", "Receipt", "Subtotal", "Checkout", "Add to Cart",
        "验证码", "动态密码", "取件码", "菜鸟", "顺丰", "中通", "圆通", "韵达", "京东物流", "已签收",
        "派送中", "快递", "运单号", "Verification code", "OTP", "Delivered", "Tracking",
        "立即购买", "领券", "优惠券", "满减", "加入购物车", "销量", "月销", "淘宝", "天猫", "拼多多",
        "京东", "闲鱼", "得物", "美团", "饿了么", "滴滴", "打车", "Uber", "Deliveroo",
        "连接失败", "网络异常", "权限", "更新", "系统设置", "电量", "存储空间", "Error", "404",
        "扫一扫", "二维码", "长按识别", "截图保存",
    ],
    "B_info": [
        "富途", "牛牛", "涨跌幅", "市盈率", "成交量", "换手率", "持仓", "自选", "港股", "美股",
        "K线", "分时", "买入", "卖出", "开盘", "收盘", "Futu", "NASDAQ", "NYSE", "ETF", "BTC",
        "GitHub", "Python", "Stack Overflow", "ChatGPT", "Claude", "Gemini", "API", "SQL",
        "知乎", "赞同", "回答", "专栏", "论文", "PDF", "Excel", "Word", "简历", "面试",
        "攻略", "教程", "参数", "对比", "评测", "配置", "价格表", "汇率", "天气", "路线",
    ],
    "C_social": [
        "微信", "朋友圈", "点赞", "评论", "回复", "拍了拍", "撤回了一条消息", "语音通话", "视频通话",
        "按住 说话", "发送", "对方正在输入", "群聊", "小红书", "笔记", "关注", "粉丝", "收藏",
        "Instagram", "Followers", "Following", "Threads", "Messenger", "WhatsApp", "LINE",
        "微博", "转发", "豆瓣", "哔哩哔哩", "弹幕", "抖音", "哈哈", "笑死", "真的吗", "晚安",
    ],
    "D_memory": [
        "登机牌", "航班", "机票", "值机", "高铁", "火车票", "检票口", "座位", "出发", "到达",
        "Boarding Pass", "Flight", "Gate", "Hotel", "Check-in", "Booking", "Airbnb", "Trip",
        "电影票", "影院", "演出", "演唱会", "音乐节", "门票", "展览", "博物馆", "纪念",
        "结婚", "生日", "毕业", "旅行", "徒步", "雪山", "西藏", "西澳", "日本", "香港", "上海",
        "摄影", "光圈", "快门", "ISO", "胶片", "富士", "尼康", "Nikon", "Lightroom", "构图",
        "书摘", "读书", "名言", "日记", "年度报告", "听歌报告", "足迹", "成就", "通关",
    ],
}


def normalize_ocr_text(text: str) -> str:
    if not text:
        return ""
    t = re.sub(
        r"(?<=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef])",
        "",
        text,
    )
    return re.sub(r"[ \t]+", " ", t).strip()


def classify_offline_from_ocr(ocr_text: str, filename: str, width: int, height: int) -> Dict[str, Any]:
    ocr_text = normalize_ocr_text(ocr_text)
    combined = f"{ocr_text}\n{filename}"
    lower = combined.lower()
    scores = {k: 0 for k in OFFLINE_RULES}
    matched_words: Dict[str, List[str]] = {k: [] for k in OFFLINE_RULES}

    for bucket, keywords in OFFLINE_RULES.items():
        for kw in keywords:
            if kw.lower() in lower:
                scores[bucket] += 1
                if len(matched_words[bucket]) < 4:
                    matched_words[bucket].append(kw)

    text_len = len(re.sub(r"\s+", "", ocr_text))
    if text_len < 6:
        return {
            "bucket": "D_memory" if (width >= 1000 and height >= 1000) else "B_info",
            "keep_score": 3,
            "summary": "少文字视觉截图（待人工快速确认）",
            "reason": "几乎无文字（可能是纯图/表情/误触锁屏），保守不判垃圾",
        }

    best_bucket = max(
        ["D_memory", "C_social", "B_info", "A_trash"],
        key=lambda b: (scores[b], 1 if b in ("D_memory", "C_social") else 0),
    )

    if scores[best_bucket] == 0:
        snippet = re.sub(r"\s+", " ", ocr_text).strip()[:20]
        return {
            "bucket": "B_info",
            "keep_score": 3,
            "summary": snippet or "普通文字截图",
            "reason": "未命中明确垃圾/回忆关键词，归入资讯区待扫视",
        }

    hits = "、".join(matched_words[best_bucket])
    snippet = re.sub(r"\s+", " ", ocr_text).strip()[:18]
    if best_bucket == "A_trash":
        score = 1 if scores["A_trash"] >= 2 else 2
        reason = f"命中常见临时/交易词：{hits}"
    elif best_bucket == "B_info":
        score = 2 if scores["A_trash"] > 0 else 3
        reason = f"命中资讯/工具词：{hits}"
    elif best_bucket == "C_social":
        score = 4
        reason = f"命中聊天/社交词：{hits}"
    else:
        score = 4 if scores["D_memory"] < 3 else 5
        reason = f"命中纪念/出行/灵感词：{hits}"

    return {
        "bucket": best_bucket,
        "keep_score": score,
        "summary": snippet or f"命中: {hits}"[:18],
        "reason": reason[:150],
    }


# ----------------------------
# Reusable Scan Job Runner (Works in CLI and Web UI)
# ----------------------------
def collect_images(roots: List[Path]) -> List[Path]:
    found: List[Path] = []
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            if root.suffix.lower() in IMAGE_EXTS:
                found.append(root)
            continue
        for dp, _, fn in os.walk(root):
            for name in fn:
                p = Path(dp) / name
                if p.suffix.lower() in IMAGE_EXTS:
                    found.append(p)
    found.sort()
    return found


class ScanManager:
    def __init__(self, conn: sqlite3.Connection, db_lock: threading.Lock):
        self.conn = conn
        self.db_lock = db_lock
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.status: Dict[str, Any] = {
            "running": False,
            "total_found": 0,
            "todo": 0,
            "done": 0,
            "ok": 0,
            "err": 0,
            "rate": 0.0,
            "eta_sec": 0,
            "message": "空闲",
            "last_error": "",
        }

    def get_status(self) -> Dict[str, Any]:
        with self.state_lock:
            return dict(self.status)

    def stop(self) -> None:
        self.stop_event.set()
        with self.state_lock:
            if self.status["running"]:
                self.status["message"] = "正在停止..."

    def start(
        self,
        paths: List[str],
        provider: str = "offline",
        model: str = "",
        api_key: str = "",
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        workers: int = 6,
        max_size: int = 512,
        limit: int = 0,
        rescan: bool = False,
        upgrade_offline: bool = False,
        block: bool = False,
    ) -> Tuple[bool, str]:
        with self.state_lock:
            if self.status["running"]:
                return False, "已有扫描任务正在运行"

        cfg = load_local_config()
        if not model:
            model = "winrt-ocr-zh-hans" if provider == "offline" else (
                cfg.get("gemini_model", DEFAULT_GEMINI_MODEL) if provider == "gemini" else cfg.get("openai_model", "qwen2.5-vl-7b-instruct")
            )

        if provider == "gemini" and not api_key:
            api_key = (
                cfg.get("gemini_api_key")
                or os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or ""
            )
            if not api_key:
                return False, "使用 gemini 模式需要填写 API Key 或设置环境变量 GEMINI_API_KEY"
        elif provider == "openai" and not api_key:
            api_key = (
                cfg.get("openai_api_key")
                or os.environ.get("OPENAI_API_KEY")
                or os.environ.get("DASHSCOPE_API_KEY")
                or os.environ.get("OPENROUTER_API_KEY")
                or ""
            )
            if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
                return False, "使用 openai 兼容模式需要填写 API Key（本地 Ollama 除外）"

        self.stop_event.clear()
        # Set running=True synchronously BEFORE starting background thread so immediate UI polls never miss it!
        with self.state_lock:
            self.status.update(
                {
                    "running": True,
                    "total_found": 0,
                    "todo": 0,
                    "done": 0,
                    "ok": 0,
                    "err": 0,
                    "rate": 0.0,
                    "eta_sec": 0,
                    "last_error": "",
                    "message": f"正在统计待扫描图片（{provider} / {model}）...",
                }
            )

        def worker_fn() -> None:
            ocr_pool: Optional[WinOcrPool] = None
            try:
                roots = [Path(p.strip().strip('"')) for p in paths if p.strip()]
                all_images = collect_images(roots)
                existing_map: Dict[str, Tuple[int, float, str]] = {}
                if not rescan:
                    with self.db_lock:
                        for row in self.conn.execute(
                            "SELECT path, size_bytes, mtime, provider FROM items WHERE status='active'"
                        ):
                            existing_map[row["path"]] = (row["size_bytes"], row["mtime"], row["provider"])

                todo: List[Path] = []
                for p in all_images:
                    try:
                        st = p.stat()
                    except OSError:
                        continue
                    prev = existing_map.get(str(p))
                    if prev and prev[0] == st.st_size and abs(prev[1] - st.st_mtime) < 1.0:
                        if not upgrade_offline or prev[2] != "offline":
                            continue
                    todo.append(p)

                if limit and limit > 0:
                    todo = todo[:limit]

                with self.state_lock:
                    self.status.update(
                        {
                            "running": True,
                            "total_found": len(all_images),
                            "todo": len(todo),
                            "done": 0,
                            "ok": 0,
                            "err": 0,
                            "rate": 0.0,
                            "eta_sec": 0,
                            "last_error": "",
                            "message": f"扫描中（{provider} / {model}），共发现 {len(all_images)} 张，本次分析 {len(todo)} 张",
                        }
                    )

                if not todo:
                    with self.state_lock:
                        self.status["running"] = False
                        self.status["message"] = f"全部 {len(all_images)} 张均已在缓存中，无需重复分析"
                    return

                if provider == "offline":
                    ocr_pool = WinOcrPool(lang_tag="zh-Hans-CN")

                t0 = time.time()

                def process_one(img_path: Path) -> None:
                    if self.stop_event.is_set():
                        return
                    try:
                        if not img_path.exists():
                            return
                        st = img_path.stat()
                        sha = compute_sha256(img_path)
                        orig_w, orig_h, jpeg_bytes, thumb_name = load_image_info_and_jpeg(
                            img_path, max_side=max_size, sha256_hex=sha
                        )

                        ocr_text = ""
                        if provider == "offline":
                            assert ocr_pool is not None
                            ocr_text = normalize_ocr_text(ocr_pool.recognize(img_path))
                            res = classify_offline_from_ocr(ocr_text, img_path.name, orig_w, orig_h)
                        elif provider == "gemini":
                            res = classify_gemini(jpeg_bytes, api_key=api_key, model=model)
                        elif provider == "openai":
                            res = classify_openai_compat(
                                jpeg_bytes, api_key=api_key, model=model, base_url=base_url
                            )
                        else:
                            raise ValueError(f"Unsupported provider: {provider}")

                        now_iso = datetime.datetime.now().isoformat(timespec="seconds")
                        with self.db_lock:
                            self.conn.execute(
                                """
                                INSERT INTO items (
                                    path, sha256, filename, folder, size_bytes, mtime,
                                    width, height, thumb_name, provider, model,
                                    bucket, keep_score, summary, reason, ocr_text, decision, status, scanned_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'active', ?)
                                ON CONFLICT(path) DO UPDATE SET
                                    sha256=excluded.sha256,
                                    size_bytes=excluded.size_bytes,
                                    mtime=excluded.mtime,
                                    width=excluded.width,
                                    height=excluded.height,
                                    thumb_name=excluded.thumb_name,
                                    provider=excluded.provider,
                                    model=excluded.model,
                                    bucket=excluded.bucket,
                                    keep_score=excluded.keep_score,
                                    summary=excluded.summary,
                                    reason=excluded.reason,
                                    ocr_text=excluded.ocr_text,
                                    status='active',
                                    scanned_at=excluded.scanned_at
                                """,
                                (
                                    str(img_path),
                                    sha,
                                    img_path.name,
                                    str(img_path.parent),
                                    st.st_size,
                                    st.st_mtime,
                                    orig_w,
                                    orig_h,
                                    thumb_name,
                                    provider,
                                    model,
                                    res["bucket"],
                                    res["keep_score"],
                                    res["summary"],
                                    res["reason"],
                                    ocr_text[:2000],
                                    now_iso,
                                ),
                            )
                            if (self.status["ok"] + 1) % 10 == 0:
                                self.conn.commit()
                        with self.state_lock:
                            self.status["ok"] += 1
                            self.status["done"] += 1
                            elapsed = max(0.1, time.time() - t0)
                            rate = self.status["done"] / elapsed
                            self.status["rate"] = round(rate, 2)
                            self.status["eta_sec"] = int(
                                max(0, self.status["todo"] - self.status["done"]) / max(rate, 0.01)
                            )
                            if block and (self.status["done"] % 10 == 0 or self.status["done"] == self.status["todo"]):
                                print(
                                    f"  [{self.status['done']}/{self.status['todo']}] "
                                    f"{rate:.1f} 张/秒 | 剩余 ~{self.status['eta_sec']}s"
                                )
                    except Exception as e:
                        with self.state_lock:
                            self.status["err"] += 1
                            self.status["done"] += 1
                            self.status["last_error"] = f"{img_path.name}: {e}"
                        if block:
                            print(f"  [ERR] {img_path.name}: {e}")

                w = 1 if provider == "offline" else max(1, workers)
                with concurrent.futures.ThreadPoolExecutor(max_workers=w) as ex:
                    list(ex.map(process_one, todo))

                with self.db_lock:
                    self.conn.commit()
                with self.state_lock:
                    stopped = self.stop_event.is_set()
                    self.status["running"] = False
                    self.status["message"] = (
                        f"已手动暂停（已完成 {self.status['ok']}/{self.status['todo']}，下次可断点续跑）"
                        if stopped
                        else f"扫描完成！成功 {self.status['ok']} 张，失败 {self.status['err']} 张"
                    )
            except Exception as e:
                with self.state_lock:
                    self.status["running"] = False
                    self.status["last_error"] = str(e)
                    self.status["message"] = f"扫描出错: {e}"
            finally:
                if ocr_pool:
                    ocr_pool.close()

        self.thread = threading.Thread(target=worker_fn, daemon=True)
        self.thread.start()
        if block:
            self.thread.join()
        return True, "扫描已启动"


# ----------------------------
# Safe Actions: Recycle & Bucket Organize
# ----------------------------
def apply_recycle_trash(
    conn: sqlite3.Connection, db_lock: threading.Lock, item_ids: Optional[List[int]] = None, dry_run: bool = False
) -> Dict[str, Any]:
    with db_lock:
        if item_ids:
            ph = ",".join("?" for _ in item_ids)
            rows = conn.execute(
                f"SELECT id, path, size_bytes FROM items WHERE status='active' AND id IN ({ph})", item_ids
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, path, size_bytes FROM items WHERE status='active' AND decision='trash'"
            ).fetchall()

    existing_rows = [dict(r) for r in rows if os.path.exists(r["path"])]
    total_bytes = sum(r["size_bytes"] for r in existing_rows)
    if dry_run:
        return {"ok": True, "dry_run": True, "count": len(existing_rows), "mb": round(total_bytes / 1024 / 1024, 2)}

    recycled_paths = set(send_files_to_recycle_bin([r["path"] for r in existing_rows]))
    log_entries = []
    recycled_ids = []
    freed_bytes = 0
    for r in existing_rows:
        if r["path"] in recycled_paths:
            recycled_ids.append(r["id"])
            freed_bytes += r["size_bytes"]
            log_entries.append({"action": "recycle", "path": r["path"], "size_bytes": r["size_bytes"]})

    if recycled_ids:
        with db_lock:
            ph = ",".join("?" for _ in recycled_ids)
            conn.execute(f"UPDATE items SET status='recycled', decision='trash' WHERE id IN ({ph})", recycled_ids)
            conn.commit()
        append_action_log(log_entries)

    return {
        "ok": True,
        "recycled_count": len(recycled_ids),
        "freed_mb": round(freed_bytes / 1024 / 1024, 2),
        "log_path": str(ACTION_LOG_PATH),
    }


def apply_organize_buckets(
    conn: sqlite3.Connection,
    db_lock: threading.Lock,
    dest_root: Optional[str] = None,
    mode: str = "buckets",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Organize active files into subfolders cleanly & update SQLite paths:
    - mode == 'buckets': A_高概率垃圾 / B_资讯与工具 / C_聊天与社交回忆 / D_生活纪念与灵感 (trash -> 00_已标待清理)
    - mode == 'keep_cold': 精选回忆截图 (decision='keep') / 待删冷宫 (others)
    """
    with db_lock:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, path, filename, bucket, decision, folder FROM items WHERE status='active'"
            ).fetchall()
        ]

    plan = []
    for r in rows:
        src = Path(r["path"])
        if not src.exists():
            continue
        base_dir = Path(dest_root) if dest_root else src.parent
        # Avoid nesting bucket inside an already-organized bucket folder
        if base_dir.name in set(BUCKETS.values()) | {"00_已标待清理", "精选回忆截图", "待删冷宫"}:
            base_dir = base_dir.parent

        if mode == "keep_cold":
            sub = "精选回忆截图" if r["decision"] == "keep" else "待删冷宫"
        else:
            sub = "00_已标待清理" if r["decision"] == "trash" else BUCKETS.get(r["bucket"], r["bucket"])

        target_dir = base_dir / sub
        if src.parent.resolve() == target_dir.resolve():
            continue
        plan.append((r["id"], src, target_dir))

    if dry_run:
        return {"ok": True, "dry_run": True, "to_move": len(plan)}

    moved = 0
    log_entries = []
    with db_lock:
        for item_id, src, target_dir in plan:
            target_dir.mkdir(parents=True, exist_ok=True)
            dst = target_dir / src.name
            idx = 1
            while dst.exists():
                dst = target_dir / f"{src.stem}_{idx}{src.suffix}"
                idx += 1
            shutil.move(str(src), str(dst))
            conn.execute(
                "UPDATE items SET path=?, filename=?, folder=? WHERE id=?",
                (str(dst), dst.name, str(dst.parent), item_id),
            )
            log_entries.append({"action": "move_bucket", "src": str(src), "dst": str(dst)})
            moved += 1
        conn.commit()
    append_action_log(log_entries)
    return {"ok": True, "moved_count": moved, "log_path": str(ACTION_LOG_PATH)}


def export_decisions(conn: sqlite3.Connection, out_dir: Path) -> Dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    rows = [dict(r) for r in conn.execute("SELECT * FROM items WHERE status='active' ORDER BY bucket, keep_score, filename")]
    csv_path = out_dir / f"triage_report_{ts}.csv"
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        fields = ["id", "bucket", "keep_score", "decision", "filename", "summary", "reason", "size_bytes", "path"]
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return {"csv": str(csv_path), "count": str(len(rows))}


# ----------------------------
# Local Interactive Web Server
# ----------------------------
def make_handler(conn: sqlite3.Connection, db_lock: threading.Lock, scan_mgr: ScanManager):
    class TriageHandler(BaseHTTPRequestHandler):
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

            if path == "/" or path == "/index.html":
                html = (WEB_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/config":
                cfg = load_local_config()
                self.send_json(
                    {
                        "default_scan_dir": DEFAULT_SCAN_DIR,
                        "default_provider": cfg.get("default_provider", "gemini"),
                        "default_gemini_model": cfg.get("gemini_model", DEFAULT_GEMINI_MODEL),
                        "action_log": str(ACTION_LOG_PATH),
                        "has_gemini_key": bool(
                            cfg.get("gemini_api_key")
                            or os.environ.get("GEMINI_API_KEY")
                            or os.environ.get("GOOGLE_API_KEY")
                        ),
                        "has_openai_key": bool(
                            cfg.get("openai_api_key")
                            or os.environ.get("OPENAI_API_KEY")
                            or os.environ.get("DASHSCOPE_API_KEY")
                            or os.environ.get("OPENROUTER_API_KEY")
                        ),
                    }
                )
                return

            if path == "/api/scan_status":
                self.send_json(scan_mgr.get_status())
                return

            if path == "/api/stats":
                with db_lock:
                    total = conn.execute("SELECT COUNT(*) FROM items WHERE status='active'").fetchone()[0]
                    recycled = conn.execute("SELECT COUNT(*) FROM items WHERE status='recycled'").fetchone()[0]
                    by_bucket = dict(
                        conn.execute(
                            "SELECT bucket, COUNT(*) FROM items WHERE status='active' GROUP BY bucket"
                        ).fetchall()
                    )
                    by_decision = dict(
                        conn.execute(
                            "SELECT decision, COUNT(*) FROM items WHERE status='active' GROUP BY decision"
                        ).fetchall()
                    )
                    trash_bytes = conn.execute(
                        "SELECT COALESCE(SUM(size_bytes), 0) FROM items WHERE status='active' AND decision='trash'"
                    ).fetchone()[0]
                self.send_json(
                    {
                        "total": total,
                        "recycled": recycled,
                        "buckets": by_bucket,
                        "bucket_labels": BUCKETS,
                        "decisions": by_decision,
                        "trash_mb": round(trash_bytes / 1024 / 1024, 1),
                    }
                )
                return

            if path == "/api/items":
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

                sql = f"""SELECT id, path, filename, folder, size_bytes, mtime, width, height,
                                 thumb_name, provider, bucket, keep_score, summary, reason, ocr_text, decision
                          FROM items WHERE {' AND '.join(where)} ORDER BY {order_sql}"""
                with db_lock:
                    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                self.send_json({"items": rows, "count": len(rows)})
                return

            if path.startswith("/thumb/"):
                name = os.path.basename(path[len("/thumb/") :])
                fp = THUMBS_DIR / name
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
                with db_lock:
                    row = conn.execute("SELECT path FROM items WHERE id = ?", (item_id,)).fetchone()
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

            self.send_error(404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

            if parsed.path == "/api/pick_folder":
                # Open native Windows FolderBrowserDialog cleanly via PowerShell STA thread
                initial = (body.get("initial") or DEFAULT_SCAN_DIR).replace("'", "''")
                ps_code = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; $f.StartPosition = 'CenterScreen'; "
                    "$dlg = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    "$dlg.Description = '选择要扫描的截图或照片文件夹'; "
                    f"if (Test-Path -LiteralPath '{initial}') {{ $dlg.SelectedPath = '{initial}' }}; "
                    "if ($dlg.ShowDialog($f) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }"
                )
                try:
                    proc = subprocess.run(
                        ["powershell", "-NoProfile", "-STA", "-Command", ps_code],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=120,
                    )
                    chosen = (proc.stdout or "").strip()
                    self.send_json({"ok": True, "path": chosen})
                except Exception as e:
                    self.send_json({"ok": False, "error": str(e)}, status=500)
                return

            if parsed.path == "/api/start_scan":
                paths = body.get("paths") or [body.get("path") or DEFAULT_SCAN_DIR]
                if isinstance(paths, str):
                    paths = [paths]
                ok, msg = scan_mgr.start(
                    paths=paths,
                    provider=body.get("provider", "offline"),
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

            if parsed.path == "/api/stop_scan":
                scan_mgr.stop()
                self.send_json({"ok": True})
                return

            if parsed.path == "/api/update":
                item_id = int(body["id"])
                updates: List[str] = []
                params: List[Any] = []
                if "decision" in body and body["decision"] in ("pending", "keep", "trash"):
                    updates.append("decision = ?")
                    params.append(body["decision"])
                if "bucket" in body and body["bucket"] in BUCKETS:
                    updates.append("bucket = ?")
                    params.append(body["bucket"])
                if updates:
                    params.append(item_id)
                    with db_lock:
                        conn.execute(f"UPDATE items SET {', '.join(updates)} WHERE id = ?", params)
                        conn.commit()
                self.send_json({"ok": True})
                return

            if parsed.path == "/api/batch_decision":
                ids = [int(i) for i in body.get("ids", [])]
                decision = body.get("decision")
                if decision not in ("pending", "keep", "trash") or not ids:
                    self.send_json({"ok": False, "error": "invalid params"}, status=400)
                    return
                placeholders = ",".join("?" for _ in ids)
                with db_lock:
                    conn.execute(
                        f"UPDATE items SET decision = ? WHERE status='active' AND id IN ({placeholders})",
                        [decision] + ids,
                    )
                    conn.commit()
                self.send_json({"ok": True, "updated": len(ids)})
                return

            if parsed.path == "/api/apply_recycle":
                ids = body.get("ids")
                dry_run = bool(body.get("dry_run", False))
                res = apply_recycle_trash(conn, db_lock, item_ids=ids, dry_run=dry_run)
                self.send_json(res)
                return

            if parsed.path == "/api/apply_buckets":
                dest_root = (body.get("dest_root") or "").strip() or None
                mode = body.get("mode", "buckets")
                dry_run = bool(body.get("dry_run", False))
                res = apply_organize_buckets(conn, db_lock, dest_root=dest_root, mode=mode, dry_run=dry_run)
                self.send_json(res)
                return

            if parsed.path == "/api/export":
                with db_lock:
                    res = export_decisions(conn, DATA_DIR / "exports")
                self.send_json({"ok": True, **res})
                return

            self.send_error(404)

    return TriageHandler


def cmd_scan(args: argparse.Namespace) -> None:
    conn = init_db()
    db_lock = threading.Lock()
    mgr = ScanManager(conn, db_lock)
    ok, msg = mgr.start(
        paths=args.paths,
        provider=args.provider,
        model=args.model,
        api_key=args.api_key,
        base_url=args.base_url,
        workers=args.workers,
        max_size=args.max_size,
        limit=args.limit,
        rescan=args.rescan,
        upgrade_offline=args.upgrade_offline,
        block=True,
    )
    if not ok:
        print(f"[ERROR] {msg}")
        sys.exit(2)
    st = mgr.get_status()
    print(f"\n=== {st['message']} ===")


def cmd_serve(args: argparse.Namespace) -> None:
    conn = init_db()
    db_lock = threading.Lock()
    scan_mgr = ScanManager(conn, db_lock)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(conn, db_lock, scan_mgr))
    url = f"http://127.0.0.1:{args.port}"
    print(f"[SERVE] ScreenshotTriage 控制台已启动: {url}")
    print("[SAFE]  支持网页内直接扫描、一键移入 Windows 回收站、一键按分桶归类（均写入回溯日志）。")
    print("按 Ctrl+C 停止服务。")
    if not args.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        scan_mgr.stop()
        print("\n[STOP] 服务已停止。")
        server.server_close()


def cmd_export(args: argparse.Namespace) -> None:
    conn = init_db()
    res = export_decisions(conn, DATA_DIR / "exports")
    print(f"[EXPORTED] CSV ({res['count']} 条): {res['csv']}")


def cmd_apply(args: argparse.Namespace) -> None:
    conn = init_db()
    db_lock = threading.Lock()
    if args.mode == "recycle":
        res = apply_recycle_trash(conn, db_lock, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        res = apply_organize_buckets(
            conn, db_lock, dest_root=args.dest or None, mode=args.mode, dry_run=args.dry_run
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="ScreenshotTriage — AI 截图分拣、审核与安全清理工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="扫描截图目录并写入分析数据库")
    p_scan.add_argument("paths", nargs="*", default=[DEFAULT_SCAN_DIR], help="要扫描的目录路径")
    p_scan.add_argument("--provider", choices=["offline", "gemini", "openai"], default="gemini")
    p_scan.add_argument("--model", default="")
    p_scan.add_argument("--api-key", default="")
    p_scan.add_argument("--base-url", default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    p_scan.add_argument("--workers", type=int, default=6)
    p_scan.add_argument("--max-size", type=int, default=512)
    p_scan.add_argument("--limit", type=int, default=0)
    p_scan.add_argument("--rescan", action="store_true")
    p_scan.add_argument("--upgrade-offline", action="store_true")

    p_serve = sub.add_parser("serve", help="启动本地 Web 控制台（扫描+审核+一键清理）")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--no-open", action="store_true")

    sub.add_parser("export", help="导出审核结果 CSV")

    p_apply = sub.add_parser("apply", help="命令行执行移入回收站或按分桶整理文件夹")
    p_apply.add_argument("--mode", choices=["recycle", "buckets", "keep_cold"], default="recycle")
    p_apply.add_argument("--dest", default="", help="可选目标目录（默认在原截图目录下直接建分桶子目录）")
    p_apply.add_argument("--dry-run", action="store_true", help="仅预览影响数量，不执行操作")

    args = parser.parse_args()
    if args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "serve":
        cmd_serve(args)
    elif args.cmd == "export":
        cmd_export(args)
    elif args.cmd == "apply":
        cmd_apply(args)


if __name__ == "__main__":
    main()
