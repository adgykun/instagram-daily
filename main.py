# -*- coding: utf-8 -*-
"""
main.py - Instagram 视频归档自动备份核心引擎

【这个脚本是干嘛的？】
自动发现某个公开 Instagram 博主的帖子，拉取视频，验证分辨率（争取 1080），
存到你的 WebDAV 网盘，并通过飞书机器人发一份运行战报（含分辨率分布）。

【为什么主要走 Apify？】
2026-12 实测（probe.py / probe2.py / probe4.py，Actions 机房 IP + 本机双测）：
    IG 官方 web_profile_info ........ HTTP 429
    IG graphql .................... HTTP 401 require_login
    imginn ........................ HTTP 403（已封）
    imgsed / picuki / pixwox ...... HTTP 403
    dumpor / greatfon ............. 200 但空壳 SPA，XHR 无数据
    RSSHub 公共实例 ............... 403 / 503
    cobalt 公共实例 ............... JWT 鉴权 或 Cloudflare 403
结论：所谓「无 Cookie 免费链」已全面失效。Apify 用 x-access-key 鉴权、
不依赖 IP 信誉，且**一次调用同时返回列表与 videoUrl**，是当前唯一稳的路。

【God's eye view - 数据流】
    IG_URL(账号)
      → apify_fetch()     一次拿 items（含 shortcode + videoUrl）
      → download()        下载到临时文件（IG CDN 直链，不耗 Apify 额度）
      → ffprobe           实测分辨率
      → webdav_put()      上传到网盘
      → history.json      增量去重
      → feishu notify     战报推送（带分辨率分布与 Apify 剩余额度）
副引擎：cobalt / direct(yt-dlp) 保留，用 engine 参数可切，但默认不指望它们。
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

import ig_core

# ------------------------------------------------------------------------------
# 1. 配置（全部来自环境变量 / GitHub Secrets）
# ------------------------------------------------------------------------------
IG_URL = os.environ.get("IG_URL", "").strip()
ENGINE = os.environ.get("ENGINE", "apify").strip().lower()
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "30"))
WEBDAV_URL = os.environ.get("WEBDAV_URL", "").rstrip("/")
WEBDAV_USER = os.environ.get("WEBDAV_USER", "")
WEBDAV_PASS = os.environ.get("WEBDAV_PASS", "")
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")
COBALT_INSTANCES = [s.strip().rstrip("/") for s in os.environ.get("COBALT_INSTANCES", "").split(",") if s.strip()]
PROXY_URL = os.environ.get("PROXY_URL", "").strip()

# Apify actor：实测 apify~instagram-scraper 可用（ID shu8hvrXbJbY3Eb9W）
APIFY_ACTOR = os.environ.get("APIFY_ACTOR", "").strip() or "apify~instagram-scraper"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
BJ = timezone(timedelta(hours=8))
DATE = datetime.now(BJ).strftime("%Y-%m-%d")

BASE_DIR = Path(__file__).resolve().parent
HIST_FILE = BASE_DIR / "history.json"
STATE_FILE = BASE_DIR / "state.json"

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
    if not raw:
        return ""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", raw)
    if m:
        return m.group(1).strip(".")
    return re.sub(r"[^A-Za-z0-9._]", "", raw).strip(".")


# ------------------------------------------------------------------------------
# 3. Apify 引擎：一次拿 items（shortcode + videoUrl + 元数据）
# ------------------------------------------------------------------------------
def apify_balance() -> str:
    """查 Apify 剩余额度（免费，不计费）。失败返回空串。"""
    if not APIFY_TOKEN:
        return ""
    try:
        r = requests.get(
            "https://api.apify.com/v2/users/me",
            params={"token": APIFY_TOKEN},
            timeout=30,
        )
        if r.status_code != 200:
            return ""
        data = (r.json() or {}).get("data") or {}
        plan = (data.get("plan") or {})
        used = plan.get("current", {}).get("monthlyUsageUsd")
        limit = plan.get("monthlyUsageLimitUsd")
        if used is not None and limit is not None:
            return f"Apify 用量 ${used:.2f}/${limit:.2f}"
        return "Apify 已连通"
    except Exception:
        return ""


def apify_fetch(username: str, limit: int) -> tuple[list[dict], str]:
    """调用 Apify actor，返回 (items, 错误说明)。

    items 每条至少含 shortCode 与 videoUrl（若有视频）。
    """
    if not APIFY_TOKEN:
        return [], "未配置 APIFY_TOKEN"
    # 官方 actor 与 apidojo 的输入字段基本兼容
    payload = {
        "directUrls": [f"https://www.instagram.com/{username}/"],
        "resultsType": "posts",
        "resultsLimit": limit,
        "addParentData": False,
    }
    try:
        # 用 run-sync-get-dataset-items：直接返回 items 数组（已实测 201 + list）
        r = requests.post(
            f"https://api.apify.com/v2/acts/{APIFY_ACTOR}/run-sync-get-dataset-items",
            params={"token": APIFY_TOKEN},
            json=payload,
            timeout=420,
        )
        if r.status_code not in (200, 201):
            return [], f"HTTP {r.status_code}: {r.text[:200]}"
        body = r.json()
        # 正常是 list；兼容包了一层的返回
        if isinstance(body, list):
            items = body
        else:
            items = (body.get("data") or {}).get("items") or body.get("items") or []
        log(f"Apify 返回 {len(items)} 条原始 items")
        return items, ""
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"


def apify_item_to_row(item: dict) -> dict | None:
    """把 Apify item 归一成本脚本需要的行。"""
    code = item.get("shortCode") or item.get("shortcode") or item.get("code")
    if not code:
        # 有时只在 url 里
        u = item.get("url") or item.get("displayUrl") or ""
        m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})", u)
        if m:
            code = m.group(1)
    if not code:
        return None
    video = item.get("videoUrl") or item.get("video_url")
    # 有些字段是列表（轮播）
    if not video and isinstance(item.get("videos"), list):
        for v in item["videos"]:
            if isinstance(v, dict) and v.get("videoUrl"):
                video = v["videoUrl"]
                break
            if isinstance(v, str) and v.startswith("http"):
                video = v
                break
    return {
        "code": str(code),
        "video": video,
        "ts": item.get("timestamp") or item.get("taken_at") or "",
        "type": item.get("type") or item.get("productType") or "",
    }


# ------------------------------------------------------------------------------
# 4. 备用取流层（免费链已失效，保留但默认不指望）
# ------------------------------------------------------------------------------
def stream_cobalt(code: str) -> str | None:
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
            if data.get("url"):
                return data["url"]
            picker = data.get("picker") or []
            if picker and picker[0].get("url"):
                return picker[0]["url"]
        except Exception:
            continue
    return None


def stream_ytdlp(code: str) -> str | None:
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
                return lines[0]
    except Exception:
        pass
    return None


# ------------------------------------------------------------------------------
# 5. 下载 + 分辨率验证
# ------------------------------------------------------------------------------
def probe_resolution(path: Path) -> str:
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
        with requests.get(url, stream=True, timeout=90,
                          headers={"User-Agent": UA}, proxies=PROXIES) as r:
            if r.status_code != 200:
                log(f"  下载被拒 HTTP {r.status_code}")
                return False
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=1 << 20):
                    if chunk:
                        f.write(chunk)
        size = dest.stat().st_size
        if size == 0:
            log("  下载得到空文件")
            return False
        log(f"  下载完成 {size/1024:.0f}KB")
        return True
    except Exception as e:
        log(f"  下载异常 {type(e).__name__}: {e}")
        return False


# ------------------------------------------------------------------------------
# 6. WebDAV 上传
# ------------------------------------------------------------------------------
def webdav_mkdir(path: str) -> None:
    try:
        requests.request("MKCOL", WEBDAV_URL + "/" + path.strip("/") + "/",
                         auth=(WEBDAV_USER, WEBDAV_PASS), timeout=20)
    except Exception:
        pass


def webdav_put(local: Path, remote_name: str) -> bool:
    try:
        url = WEBDAV_URL + "/" + quote(remote_name)
        size = local.stat().st_size
        with open(local, "rb") as f:
            r = requests.put(url, data=f, auth=(WEBDAV_USER, WEBDAV_PASS), timeout=300)
        if r.status_code in (200, 201, 204):
            log(f"  上传成功 {size/1024/1024:.1f}MB -> {remote_name}")
            return True
        log(f"  上传被拒 HTTP {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        log(f"  WebDAV 异常 {type(e).__name__}: {e}")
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
        ig_core.feishu_notify("[IG] 配置缺失: " + ", ".join(missing), FEISHU_WEBHOOK)
        return 2

    username = parse_username(IG_URL)
    if not username:
        log("无法解析目标账号")
        return 2
    log(f"目标账号: @{username} | 引擎: {ENGINE} | 本轮上限: {MAX_PER_RUN}")

    state = load_state()
    seen = set(state.get("seen", []))

    rows: list[dict] = []
    src = "none"

    if ENGINE == "apify" or ENGINE == "auto":
        items, err = apify_fetch(username, MAX_PER_RUN)
        if err:
            log(f"Apify 失败: {err}")
        else:
            src = "apify"
            for it in items:
                row = apify_item_to_row(it)
                if row:
                    rows.append(row)
            log(f"Apify 有效行 {len(rows)} 条（含视频 {sum(1 for r in rows if r['video'])} 条）")

    # 备用：cobalt / direct 引擎（若 Apify 不可用且显式指定）
    if not rows and ENGINE in ("cobalt", "direct"):
        src = ENGINE
        log("备用引擎：Apify 不可用，尝试免费链（预期失败）")

    log(f"列表来源: {src} | 候选 {len(rows)} 条")

    fresh = [r for r in rows if r["code"] not in seen][:MAX_PER_RUN]
    log(f"去重后待处理: {len(fresh)} 条")

    stats = {"success": 0, "skipped": 0, "failed": 0, "no_video": 0, "resolutions": {}}
    tmpdir = Path(tempfile.mkdtemp(prefix="igdl-"))
    try:
        for row in fresh:
            code = row["code"]
            video_url = row["video"]

            # 无 videoUrl 时按引擎取流
            if not video_url:
                if ENGINE in ("cobalt", "auto"):
                    video_url = stream_cobalt(code)
                if not video_url and ENGINE in ("direct", "auto", "apify"):
                    video_url = stream_ytdlp(code)
            if not video_url:
                stats["no_video"] += 1
                log(f"[{code}] 无视频直链（可能是图文帖）")
                seen.add(code)   # 图文帖也标记，避免每轮重试
                continue

            fn = f"{username}_{code}.mp4"
            local = tmpdir / fn
            if not download(video_url, local):
                stats["failed"] += 1
                continue
            res = probe_resolution(local)
            stats["resolutions"][res] = stats["resolutions"].get(res, 0) + 1
            if webdav_put(local, fn):
                seen.add(code)
                stats["success"] += 1
                log(f"[{code}] 完成 {res}")
            else:
                stats["failed"] += 1
            try:
                local.unlink()
            except Exception:
                pass
            time.sleep(1.0)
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

    res_text = ", ".join(f"{k}:{v}" for k, v in stats["resolutions"].items()) or "无"
    ok = stats["success"] > 0 and stats["failed"] == 0
    title = "✅ IG 归档" if ok else ("⚠️ IG 归档异常" if stats["failed"] else "ℹ️ IG 归档无新增")
    lines = [
        title,
        f"账号 @{username} | 来源 {src} | 引擎 {ENGINE}",
        f"新增 {stats['success']} / 无视频 {stats['no_video']} / 失败 {stats['failed']}",
        f"分辨率: {res_text}",
    ]
    bal = apify_balance()
    if bal:
        lines.append(bal)
    lines.append(f"时间 {datetime.now(BJ).strftime('%Y-%m-%d %H:%M')}")
    ig_core.feishu_notify("\n".join(lines), FEISHU_WEBHOOK)

    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
