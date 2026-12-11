# -*- coding: utf-8 -*-
"""
main.py - Instagram 视频归档自动备份核心引擎

【这个脚本是干嘛的？】
自动发现某个公开 Instagram 博主的帖子，拉取视频，验证分辨率（争取 1080），
存到你的 WebDAV 网盘，并通过飞书机器人发一份运行战报（含分辨率分布）。

【为什么不用 Cookie？】
本机/Actions 都没有 IG 登录态。这套走「无 Cookie 免费引擎链」：
    列表发现:  imginn（免费匿名）→ Apify（应急，$5 免费额度）
    取视频流:  cobalt 社区实例（免费，指定 1080，源没有则回退）→ yt-dlp 兜底
视频文件本体从 IG CDN 直链下载，不耗任何 API 额度。

【God's eye view - 数据流】
    IG_URL(账号)
      → discover()        列出帖子 shortcode（多源 fallback）
      → resolve_stream()  每个 shortcode 拿到视频直链（cobalt/yt-dlp）
      → download()        下载到临时文件
      → ffprobe           实测分辨率
      → webdav_put()      上传到网盘
      → history.json      增量去重（已存过的跳过）
      → feishu notify     战报推送
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import shutil
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import requests

# 共享层：配置归一化、飞书、摘要解析
import ig_core

# ------------------------------------------------------------------------------
# 1. 配置（全部来自环境变量 / GitHub Secrets）
# ------------------------------------------------------------------------------
IG_URL = os.environ.get("IG_URL", "").strip()          # 目标账号：用户名或主页链接
ENGINE = os.environ.get("ENGINE", "auto").strip().lower()  # auto | cobalt | apify | direct
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "30"))
WEBDAV_URL = os.environ.get("WEBDAV_URL", "").rstrip("/")
WEBDAV_USER = os.environ.get("WEBDAV_USER", "")
WEBDAV_PASS = os.environ.get("WEBDAV_PASS", "")
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
COBALT_INSTANCES = [s.strip().rstrip("/") for s in os.environ.get("COBALT_INSTANCES", "").split(",") if s.strip()]
PROXY_URL = os.environ.get("PROXY_URL", "").strip()     # 可选，仅 direct 引擎用

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
BJ = timezone(timedelta(hours=8))
DATE = datetime.now(BJ).strftime("%Y-%m-%d")

BASE_DIR = Path(__file__).resolve().parent
HIST_FILE = BASE_DIR / "history.json"
STATE_FILE = BASE_DIR / "state.json"

# 无代理时的默认会话；有 PROXY_URL 时给直连引擎用
PROXIES = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None


def log(msg: str) -> None:
    print(f"[{datetime.now(BJ).strftime('%H:%M:%S')}] {msg}", flush=True)


def load_state() -> dict:
    for path in (STATE_FILE, HIST_FILE):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
    return {"seen": [], "last_run": None, "history": {}}


def save_state(state: dict) -> None:
    data = {
        "seen": state.get("seen", []),
        "last_run": datetime.now(BJ).isoformat(),
        "history": state.get("history", {}),
    }
    for path in (STATE_FILE, HIST_FILE):
        tmp = str(path) + ".tmp"
        Path(tmp).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)


# ------------------------------------------------------------------------------
# 2. 目标账号解析
# ------------------------------------------------------------------------------
def parse_username(raw: str) -> str:
    """从链接或裸用户名里提取 Instagram 账号名。"""
    if not raw:
        return ""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", raw)
    if m:
        return m.group(1).strip(".")
    return re.sub(r"[^A-Za-z0-9._]", "", raw).strip(".")


# ------------------------------------------------------------------------------
# 3. 列表发现层：拿到帖子 shortcode 列表
# ------------------------------------------------------------------------------
def discover_imginn(username: str, limit: int) -> list[str]:
    """免费匿名：从 imginn 镜像站翻主页，抓 shortcode 列表。"""
    codes: list[str] = []
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    for host in ("https://www.imginn.com", "https://imginn.com"):
        try:
            r = session.get(f"{host}/{username}/", timeout=20)
            if r.status_code != 200:
                continue
            # shortcode: Instagram 的 11 位 base64 码，出现在 /p/ 或 /reel/ 路径里
            found = re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})/?", r.text)
            for c in found:
                if c not in codes:
                    codes.append(c)
            if codes:
                log(f"imginn 发现 {len(codes)} 条（{host}）")
                break
        except Exception as e:
            log(f"imginn {host} 失败: {e}")
    return codes[:limit]


def discover_apify(username: str, limit: int) -> list[str]:
    """应急付费源：Apify 官方 instagram-scraper，返回 shortcode。"""
    if not APIFY_TOKEN:
        return []
    try:
        url = "https://api.apify.com/v2/acts/apify~instagram-scraper/runs-sync"
        payload = {
            "directUrls": [f"https://www.instagram.com/{username}/"],
            "resultsType": "posts",
            "resultsLimit": limit,
        }
        r = requests.post(
            url,
            params={"token": APIFY_TOKEN, "waitSecs": "120"},
            json=payload,
            timeout=180,
        )
        r.raise_for_status()
        data = r.json()
        items = (data.get("data") or {}).get("items") or data.get("items") or []
        codes = []
        for it in items:
            code = it.get("shortCode") or it.get("shortcode") or it.get("id")
            if code:
                codes.append(str(code))
        log(f"Apify 发现 {len(codes)} 条")
        return codes[:limit]
    except Exception as e:
        log(f"Apify 失败: {e}")
        return []


def discover(username: str, limit: int) -> tuple[list[str], str]:
    """按引擎策略返回 (shortcode 列表, 来源标记)。"""
    if ENGINE == "apify":
        return discover_apify(username, limit), "apify"
    if ENGINE == "cobalt" or ENGINE == "direct":
        return discover_imginn(username, limit), "imginn"
    # auto：免费优先，imginn 空了才动 Apify
    codes = discover_imginn(username, limit)
    if codes:
        return codes, "imginn"
    codes = discover_apify(username, limit)
    if codes:
        return codes, "apify"
    return [], "none"


# ------------------------------------------------------------------------------
# 4. 取流层：shortcode → 视频直链（争取 1080）
# ------------------------------------------------------------------------------
def stream_cobalt(code: str) -> str | None:
    """cobalt 社区实例：指定 1080，源没有则回退次优。免费。"""
    post_url = f"https://www.instagram.com/reel/{code}/"
    payload = {"url": post_url, "videoQuality": "1080", "downloadMode": "auto"}
    for inst in COBALT_INSTANCES:
        try:
            r = requests.post(
                inst + "/",
                json=payload,
                headers={"Accept": "application/json", "Content-Type": "application/json", "User-Agent": UA},
                timeout=45,
            )
            if r.status_code != 200:
                continue
            data = r.json()
            # cobalt v10 返回 {"url": ...} 或 {"picker": [{"url": ...}]}
            if data.get("url"):
                return data["url"]
            picker = data.get("picker") or []
            if picker and picker[0].get("url"):
                return picker[0]["url"]
            # 有些实例把直链放在 tunnel 字段
            if data.get("tunnel"):
                return data["tunnel"]
        except Exception as e:
            log(f"cobalt {inst} 失败: {e}")
    return None


def stream_ytdlp(code: str) -> str | None:
    """yt-dlp 兜底：机房 IP 大概率挂，但挂了不花钱。"""
    if not shutil.which("yt-dlp"):
        return None
    url = f"https://www.instagram.com/reel/{code}/"
    cmd = ["yt-dlp", "-f", "bv*[height>=1080]+ba/b[height>=1080]/b", "-g", "--no-warnings", url]
    if PROXY_URL:
        cmd += ["--proxy", PROXY_URL]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if out.returncode == 0:
            lines = [l.strip() for l in out.stdout.splitlines() if l.strip().startswith("http")]
            if lines:
                # 多行是 视频+音频 分离，取视频流那行；progressive 单行直接返回
                return lines[0]
    except Exception as e:
        log(f"yt-dlp 失败: {e}")
    return None


def resolve_stream(code: str) -> tuple[str | None, str]:
    """按策略拿直链，返回 (url, 引擎)。"""
    order: list[str]
    if ENGINE == "cobalt":
        order = ["cobalt", "ytdlp"]
    elif ENGINE == "direct":
        order = ["ytdlp", "cobalt"]
    elif ENGINE == "apify":
        order = ["cobalt", "ytdlp"]  # Apify 只负责列表，取流仍走免费链
    else:  # auto
        order = ["cobalt", "ytdlp"]
    for eng in order:
        url = stream_cobalt(code) if eng == "cobalt" else stream_ytdlp(code)
        if url:
            return url, eng
    return None, "none"


# ------------------------------------------------------------------------------
# 5. 下载 + 分辨率验证
# ------------------------------------------------------------------------------
def probe_resolution(path: Path) -> str:
    """用 ffprobe 读实际分辨率，返回 '1080x1920' 或 'unknown'。"""
    if not shutil.which("ffprobe"):
        return "unknown"
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        val = out.stdout.strip()
        return val if re.match(r"^\d+x\d+$", val) else "unknown"
    except Exception:
        return "unknown"


def download(url: str, dest: Path) -> bool:
    try:
        with requests.get(url, stream=True, timeout=60, headers={"User-Agent": UA}, proxies=PROXIES) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
        return dest.stat().st_size > 0
    except Exception as e:
        log(f"下载失败: {e}")
        return False


# ------------------------------------------------------------------------------
# 6. WebDAV 上传
# ------------------------------------------------------------------------------
def webdav_mkdir(path: str) -> None:
    try:
        requests.request("MKCOL", WEBDAV_URL + "/" + path.strip("/") + "/",
                         auth=(WEBDAV_USER, WEBDAV_PASS), timeout=20)
    except Exception:
        pass  # 目录已存在会 405，忽略


def webdav_put(local: Path, remote_name: str) -> bool:
    try:
        url = WEBDAV_URL + "/" + quote(remote_name)
        with open(local, "rb") as f:
            r = requests.put(url, data=f, auth=(WEBDAV_USER, WEBDAV_PASS), timeout=180)
        return r.status_code in (200, 201, 204)
    except Exception as e:
        log(f"WebDAV 上传失败: {e}")
        return False


# ------------------------------------------------------------------------------
# 7. 主流程
# ------------------------------------------------------------------------------
def main() -> int:
    log("=== Instagram 归档开始 ===")
    missing = [k for k, v in {
        "IG_URL": IG_URL, "WEBDAV_URL": WEBDAV_URL,
        "WEBDAV_USER": WEBDAV_USER, "WEBDAV_PASS": WEBDAV_PASS,
    }.items() if not v]
    if missing:
        log("缺少必填配置: " + ", ".join(missing))
        return 2

    username = parse_username(IG_URL)
    if not username:
        log("无法解析目标账号")
        return 2
    log(f"目标账号: @{username} | 引擎: {ENGINE} | 本轮上限: {MAX_PER_RUN}")

    state = load_state()
    seen = set(state.get("seen", []))

    codes, src = discover(username, MAX_PER_RUN)
    log(f"列表来源: {src} | 候选 {len(codes)} 条")

    fresh = [c for c in codes if c not in seen][:MAX_PER_RUN]
    log(f"去重后待处理: {len(fresh)} 条")

    stats = {"success": 0, "skipped": 0, "failed": 0, "resolutions": {}}
    tmpdir = Path(tempfile.mkdtemp(prefix="igdl-"))
    try:
        for code in fresh:
            url, eng = resolve_stream(code)
            if not url:
                stats["failed"] += 1
                log(f"[{code}] 取流失败")
                continue
            fn = f"{username}_{code}.mp4"
            local = tmpdir / fn
            if not download(url, local):
                stats["failed"] += 1
                continue
            res = probe_resolution(local)
            stats["resolutions"][res] = stats["resolutions"].get(res, 0) + 1
            if webdav_put(local, fn):
                seen.add(code)
                stats["success"] += 1
                log(f"[{code}] 完成 {res} ({eng})")
            else:
                stats["failed"] += 1
            try:
                local.unlink()
            except Exception:
                pass
            time.sleep(1.5)  # 限速，避免触发风控
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    state["seen"] = list(seen)
    save_state(state)

    summary = (
        f"Run summary: Success {stats['success']}, Skipped {stats['skipped']}, "
        f"Failed {stats['failed']}"
    )
    log(summary)
    log("分辨率分布: " + json.dumps(stats["resolutions"], ensure_ascii=False))

    # 飞书战报：失败、有新增、或有分辨率变化时推送
    res_text = ", ".join(f"{k}:{v}" for k, v in stats["resolutions"].items()) or "无"
    title = "✅ IG 归档" if stats["failed"] == 0 else "⚠️ IG 归档异常"
    lines = [
        title,
        f"账号 @{username} | 来源 {src} | 引擎 {ENGINE}",
        f"新增 {stats['success']} / 跳过 {stats['skipped']} / 失败 {stats['failed']}",
        f"分辨率: {res_text}",
        f"时间 {datetime.now(BJ).strftime('%Y-%m-%d %H:%M')}",
    ]
    ig_core.feishu_notify("\n".join(lines), FEISHU_WEBHOOK)
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
