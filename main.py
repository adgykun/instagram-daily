# -*- coding: utf-8 -*-
"""
main.py - Instagram 全类型作品归档引擎

【成本控制（核心）】
两种 actor 输出结构不同，本脚本自适应：

  apidojo~instagram-scraper   $0.60/1k 条   ← 默认，最便宜
      code / video.url / image.url / isVideo / isCarousel
  apify~instagram-scraper     $2.76/1k 条   ← 备用，贵 4.6 倍
      shortCode / videoUrl / displayUrl / childPosts

355 条全量：便宜档约 $0.21，贵档约 $0.98。

【为什么"看"也要钱】
PRICE_PER_DATASET_ITEM 按返回结果条数计费，不是按视频数。
去重只省下载流量，不省 Apify 额度 —— 所以每天增量要把 resultsLimit 压低。

【三道防超支保险】
1. 账户级：maxMonthlyUsageUsd=$5，免费档未绑卡，花满即停不欠费
2. 运行级：maxTotalChargeUsd 参数（RUN_CHARGE_CAP）
3. 脚本级：MAX_SPEND_USD 累计估算超限即停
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
# 1. 配置
# ------------------------------------------------------------------------------
IG_URL = os.environ.get("IG_URL", "").strip()
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "50"))
WEBDAV_URL = os.environ.get("WEBDAV_URL", "").rstrip("/")
WEBDAV_USER = os.environ.get("WEBDAV_USER", "")
WEBDAV_PASS = os.environ.get("WEBDAV_PASS", "")

# 存储后端：webdav（InfiniCLOUD，默认） | alipan（阿里云盘）
STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "webdav").strip().lower() or "webdav"
ALIPAN_REFRESH_TOKEN = os.environ.get("ALIPAN_REFRESH_TOKEN", "").strip()
ALIPAN_DIR = os.environ.get("ALIPAN_DIR", "instagram-daily").strip() or "instagram-daily"
FEISHU_WEBHOOK = os.environ.get("FEISHU_WEBHOOK", "")
APIFY_TOKEN = os.environ.get("APIFY_TOKEN", "")

# 默认用便宜的 apidojo（$0.60/1k），可由变量覆盖为 apify~instagram-scraper
APIFY_ACTOR = os.environ.get("APIFY_ACTOR", "").strip() or "apidojo~instagram-scraper"

MAX_SPEND_USD = float(os.environ.get("MAX_SPEND_USD", "4.5"))
RUN_CHARGE_CAP = float(os.environ.get("RUN_CHARGE_CAP", "1.5"))

# 单价（含平台加价）
UNIT_PRICE_OF = {
    "apidojo~instagram-scraper": 0.00060,
    "apify~instagram-scraper": 0.00276,
    "apify~instagram-profile-scraper": 0.00276,
    "apify~instagram-reel-scraper": 0.00276,
}
UNIT_PRICE = UNIT_PRICE_OF.get(APIFY_ACTOR, 0.00276)

RESULTS_TYPE = os.environ.get("RESULTS_TYPE", "posts").strip() or "posts"
WANT_IMAGES = os.environ.get("WANT_IMAGES", "1") not in ("0", "false", "False", "")

# 增量核心：只返回比这个日期新的帖子，被过滤掉的不计费。
# 支持相对值（7 days / 2 months）或绝对日期（2026-12-01）。
# 这是避免"每次全扫都要重新付费"的关键参数。
INCREMENTAL = os.environ.get("INCREMENTAL", "1") not in ("0", "false", "False", "")
SINCE = os.environ.get("SINCE", "").strip()          # 显式指定则优先
SINCE_DAYS = int(os.environ.get("SINCE_DAYS", "30"))  # 默认看最近 30 天

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
BJ = timezone(timedelta(hours=8))

BASE_DIR = Path(__file__).resolve().parent
HIST_FILE = BASE_DIR / "history.json"
STATE_FILE = BASE_DIR / "state.json"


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


def parse_username(raw: str) -> str:
    if not raw:
        return ""
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", raw)
    if m:
        return m.group(1).strip(".")
    return re.sub(r"[^A-Za-z0-9._]", "", raw).strip(".")


# ------------------------------------------------------------------------------
# 2. Apify 用量查询（免费）
# ------------------------------------------------------------------------------
def apify_usage() -> dict:
    if not APIFY_TOKEN:
        return {}
    try:
        r = requests.get("https://api.apify.com/v2/users/me/limits",
                         params={"token": APIFY_TOKEN}, timeout=30)
        if r.status_code != 200:
            return {}
        d = (r.json() or {}).get("data") or {}
        return {
            "used": (d.get("current") or {}).get("monthlyUsageUsd", 0.0),
            "limit": (d.get("limits") or {}).get("maxMonthlyUsageUsd", 0.0),
        }
    except Exception:
        return {}


def _apify_call(actor: str, username: str, limit: int, charge_cap: float) -> tuple[list[dict], str]:
    """调单个 actor，返回 (有效 items, 错误说明)。"""
    payload = {
        "directUrls": [f"https://www.instagram.com/{username}/"],
        "resultsType": RESULTS_TYPE,
        "resultsLimit": limit,
    }
    if "apify~" in actor:
        payload["addParentData"] = False
    else:
        payload.pop("directUrls", None)
        payload["startUrls"] = [f"https://www.instagram.com/{username}/"]
        payload.pop("resultsType", None)

    since = SINCE
    if not since and INCREMENTAL:
        since = f"{SINCE_DAYS} days"
    if since:
        payload["until"] = since

    try:
        r = requests.post(
            f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items",
            params={"token": APIFY_TOKEN, "maxTotalChargeUsd": f"{charge_cap:.2f}"},
            json=payload,
            # 480s：actor 跑完才返回。设太长（曾用 1200）会让一个坏 actor 空耗 20 分钟。
            timeout=480,
        )
        if r.status_code not in (200, 201):
            return [], f"HTTP {r.status_code}: {r.text[:200]}"
        body = r.json()
        raw = body if isinstance(body, list) else (
            (body.get("data") or {}).get("items") or body.get("items") or []
        )
        items = [it for it in raw if not it.get("noResults")]
        if len(items) != len(raw):
            log(f"  {actor.split('~')[-1]}: {len(raw)} 条中 {len(raw) - len(items)} 条为 noResults")
        return items, ""
    except Exception as e:
        return [], f"{type(e).__name__}: {e}"


def apify_fetch(username: str, limit: int, charge_cap: float) -> tuple[list[dict], str]:
    """多 actor 顺序 fallback。

    【为什么必须 fallback】
    2026-12-11 实测：apidojo（$0.60/千条，便宜 4.6 倍）突然开始对所有请求返回
    {"noResults": true} 占位记录 —— 不报错、HTTP 201、计费 0。
    若只看它，就会把"抓取坏了"误判成"博主今天没发帖"，永久静默失效。
    官方 apify~instagram-scraper（$2.76/千条）同时实测正常。

    所以策略：先试便宜档，拿不到就自动切官方档，并在日志里明确写出换了哪个。
    """
    if not APIFY_TOKEN:
        return [], "未配置 APIFY_TOKEN"

    since = SINCE or (f"{SINCE_DAYS} days" if INCREMENTAL else "")
    if since:
        log(f"增量过滤 until={since}（更早的帖子不计费）")

    chain = [APIFY_ACTOR]
    # 【顺序很重要】官方档放最前面：实测 2026-12-11 便宜档 apidojo 已对所有请求
    # 返回 noResults（不报错、静默失效、白等超时），放第一会浪费数分钟。
    # 仍保留它作尾位，万一官方档出问题还有便宜兜底。
    if APIFY_ACTOR != "apify~instagram-scraper":
        chain = ["apify~instagram-scraper", APIFY_ACTOR]

    errors = []
    for i, actor in enumerate(chain):
        items, err = _apify_call(actor, username, limit, charge_cap)
        tag = actor.split("~")[-1]
        if err:
            log(f"  [{i+1}/{len(chain)}] {tag} 失败: {err}")
            errors.append(f"{tag}: {err}")
            continue
        if items:
            log(f"  [{i+1}/{len(chain)}] {tag} 有效 {len(items)} 条")
            return items, ""
        # 0 条有效：可能是真没新帖，也可能是 actor 静默失效 → 换下一个验证
        if i < len(chain) - 1:
            log(f"  [{i+1}/{len(chain)}] {tag} 返回 0 条，换下一个 actor 复核")
            errors.append(f"{tag}: 0 条")
            continue
        log(f"  [{i+1}/{len(chain)}] {tag} 返回 0 条（所有 actor 均无结果）")
        return [], ""

    return [], "; ".join(errors)


# ------------------------------------------------------------------------------
# 3. 归一化：两种 actor 结构都能解析
# ------------------------------------------------------------------------------
def normalize_item(item: dict) -> tuple[str, list[dict]]:
    """返回 (code, 任务列表)。任务: {kind: video|image, url, suffix}"""
    # ---- code ----
    code = (item.get("shortCode") or item.get("shortcode")
            or item.get("code") or "")
    if not code:
        u = item.get("url") or item.get("inputUrl") or ""
        m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})", u)
        if m:
            code = m.group(1)
    if not code:
        return "", []

    tasks: list[dict] = []

    # ---- apify 官方结构：childPosts 轮播 ----
    children = item.get("childPosts") or item.get("child_posts") or []
    if isinstance(children, list) and children:
        for i, ch in enumerate(children):
            if not isinstance(ch, dict):
                continue
            v = ch.get("videoUrl") or ch.get("video_url")
            if not v:
                vv = ch.get("video")
                if isinstance(vv, dict):
                    v = vv.get("url")
            if v:
                tasks.append({"kind": "video", "url": v, "suffix": f"_c{i+1}"})
            elif WANT_IMAGES:
                img = ch.get("displayUrl") or ch.get("display_url")
                if not img:
                    ii = ch.get("image")
                    if isinstance(ii, dict):
                        img = ii.get("url")
                if img:
                    tasks.append({"kind": "image", "url": img, "suffix": f"_c{i+1}"})
        if tasks:
            return code, tasks

    # ---- apidojo 结构：video / image 是对象 ----
    video = item.get("videoUrl") or item.get("video_url")
    if not video:
        v = item.get("video")
        if isinstance(v, dict):
            video = v.get("url")
        elif isinstance(v, str):
            video = v

    images = item.get("images")
    if video:
        tasks.append({"kind": "video", "url": video, "suffix": ""})
        # 视频封面也存一张（可选，图集判定用不到）
    elif WANT_IMAGES:
        if isinstance(images, list) and images:
            for i, u in enumerate(images):
                if isinstance(u, dict):
                    u = u.get("url")
                if isinstance(u, str) and u:
                    tasks.append({"kind": "image", "url": u, "suffix": f"_i{i+1}"})
        else:
            img = item.get("displayUrl") or item.get("display_url")
            if not img:
                im = item.get("image") or item.get("thumbnail")
                if isinstance(im, dict):
                    img = im.get("url")
                elif isinstance(im, str):
                    img = im
            if img:
                tasks.append({"kind": "image", "url": img, "suffix": ""})

    return code, tasks


# ------------------------------------------------------------------------------
# 4. 下载 / 分辨率 / WebDAV
# ------------------------------------------------------------------------------
def probe_resolution(path: Path) -> str:
    if not shutil.which("ffprobe"):
        return "unknown"
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(path)],
            capture_output=True, text=True, timeout=60,
        )
        val = out.stdout.strip()
        return val if re.match(r"^\d+x\d+$", val) else "unknown"
    except Exception:
        return "unknown"


def download(url: str, dest: Path, retries: int = 4) -> bool:
    last = ""
    for attempt in range(retries):
        try:
            with requests.get(url, stream=True, timeout=120,
                              headers={"User-Agent": UA}) as r:
                if r.status_code != 200:
                    last = f"HTTP {r.status_code}"
                    time.sleep(2 ** attempt)
                    continue
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1 << 20):
                        if chunk:
                            f.write(chunk)
            if dest.stat().st_size == 0:
                last = "空文件"
                time.sleep(2 ** attempt)
                continue
            return True
        except Exception as e:
            last = type(e).__name__
            try:
                dest.unlink()
            except Exception:
                pass
            time.sleep(2 ** attempt)
    log(f"  下载失败({retries}次) {last}")
    return False


_mkd_cache: set[str] = set()


def webdav_mkdir(subdir: str) -> None:
    """确保 WebDAV 子目录存在（同一进程内每个目录只 MKCOL 一次）。

    InfiniCLOUD 对不存在的目录直接 PUT 会返回 403，所以必须先建。
    目录已存在时 MKCOL 返回 405，属正常，忽略。
    """
    if not subdir or subdir in _mkd_cache:
        return
    _mkd_cache.add(subdir)
    try:
        r = requests.request("MKCOL", WEBDAV_URL + "/" + quote(subdir.strip("/")) + "/",
                             auth=(WEBDAV_USER, WEBDAV_PASS), timeout=30)
        if r.status_code not in (200, 201, 204, 405):
            log(f"  建目录 {subdir} 返回 {r.status_code}（继续尝试上传）")
    except Exception as e:
        log(f"  建目录 {subdir} 异常 {type(e).__name__}: {e}")


def webdav_put(local: Path, remote_name: str) -> bool:
    try:
        url = WEBDAV_URL + "/" + quote(remote_name)
        with open(local, "rb") as f:
            r = requests.put(url, data=f, auth=(WEBDAV_USER, WEBDAV_PASS), timeout=600)
        if r.status_code in (200, 201, 204):
            return True
        log(f"  上传被拒 HTTP {r.status_code}: {r.text[:120]}")
        return False
    except Exception as e:
        log(f"  WebDAV 异常 {type(e).__name__}: {e}")
        return False


def storage_put(local: Path, filename: str, subdir: str) -> bool:
    """统一存储出口。STORAGE_BACKEND 决定写到哪。

    webdav : InfiniCLOUD（原生 WebDAV，25GB）
    alipan : 阿里云盘（2.4TB，网页 API 上传）
    """
    if STORAGE_BACKEND == "alipan":
        try:
            import alipan
        except ImportError as e:
            log(f"  无法加载 alipan 模块: {e}")
            return False
        return alipan.upload(str(local), filename, f"{ALIPAN_DIR}/{subdir}".strip("/"))
    webdav_mkdir(subdir)
    return webdav_put(local, f"{subdir}/{filename}")


# ------------------------------------------------------------------------------
# 5. 主流程
# ------------------------------------------------------------------------------
def main() -> int:
    log("=== Instagram 全类型归档开始 ===")
    required = {"IG_URL": IG_URL, "APIFY_TOKEN": APIFY_TOKEN}
    if STORAGE_BACKEND == "alipan":
        required["ALIPAN_REFRESH_TOKEN"] = ALIPAN_REFRESH_TOKEN
    else:
        required.update({
            "WEBDAV_URL": WEBDAV_URL,
            "WEBDAV_USER": WEBDAV_USER,
            "WEBDAV_PASS": WEBDAV_PASS,
        })
    missing = [k for k, v in required.items() if not v]
    if missing:
        log("缺少必填配置: " + ", ".join(missing))
        ig_core.feishu_notify("[IG] 配置缺失: " + ", ".join(missing), FEISHU_WEBHOOK)
        return 2
    log(f"存储后端: {STORAGE_BACKEND}" + (f" (目录 {ALIPAN_DIR})" if STORAGE_BACKEND == "alipan" else ""))

    username = parse_username(IG_URL)
    if not username:
        log("无法解析目标账号")
        return 2

    usage_before = apify_usage()
    est = MAX_PER_RUN * UNIT_PRICE
    log(f"目标 @{username} | 上限 {MAX_PER_RUN} 条 | actor {APIFY_ACTOR}")
    log(f"单价 ${UNIT_PRICE:.5f}/条 | 本批预估 ${est:.3f}")
    if usage_before:
        log(f"Apify 本月已用 ${usage_before['used']:.3f} / ${usage_before['limit']:.2f}")

    state = load_state()
    seen = set(state.get("seen", []))

    items, err = apify_fetch(username, MAX_PER_RUN, RUN_CHARGE_CAP)
    if err:
        log(f"Apify 失败: {err}")
        ig_core.feishu_notify(f"[IG] Apify 调用失败\n{err}", FEISHU_WEBHOOK)
        return 1

    fresh = [it for it in items
             if (it.get("shortCode") or it.get("code") or it.get("id") or "") not in seen]
    log(f"候选 {len(items)} 条 | 去重后待处理 {len(fresh)} 条")

    stats = {"posts": 0, "videos": 0, "images": 0,
             "failed": 0, "skipped": 0, "resolutions": {}, "bytes": 0}
    est_spend = len(items) * UNIT_PRICE

    tmpdir = Path(tempfile.mkdtemp(prefix="igdl-"))
    try:
        for item in fresh:
            if est_spend > MAX_SPEND_USD:
                log(f"⚠️ 估算 ${est_spend:.2f} 超上限 ${MAX_SPEND_USD}，停止")
                break

            code, tasks = normalize_item(item)
            if not code or not tasks:
                stats["skipped"] += 1
                continue

            is_video = any(t["kind"] == "video" for t in tasks)
            subdir = "videos" if is_video else "images"
            ok_any = False

            for t in tasks:
                ext = "mp4" if t["kind"] == "video" else "jpg"
                fn = f"{username}_{code}{t['suffix']}.{ext}"
                local = tmpdir / fn
                if not download(t["url"], local):
                    stats["failed"] += 1
                    continue
                size = local.stat().st_size
                if t["kind"] == "video":
                    res = probe_resolution(local)
                    stats["resolutions"][res] = stats["resolutions"].get(res, 0) + 1
                if storage_put(local, fn, subdir):
                    ok_any = True
                    stats["bytes"] += size
                    if t["kind"] == "video":
                        stats["videos"] += 1
                    else:
                        stats["images"] += 1
                else:
                    stats["failed"] += 1
                try:
                    local.unlink()
                except Exception:
                    pass

            if ok_any:
                stats["posts"] += 1
                seen.add(code)
            time.sleep(0.4)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    state["seen"] = list(seen)
    save_state(state)

    log(f"Run summary: Success {stats['posts']}, Videos {stats['videos']}, "
        f"Images {stats['images']}, Skipped {stats['skipped']}, Failed {stats['failed']}")
    log("分辨率分布: " + json.dumps(stats["resolutions"], ensure_ascii=False))
    log(f"上传 {stats['bytes']/1024/1024:.1f} MB | 本批估算 ${est_spend:.3f}")

    usage_after = apify_usage()
    lines = [
        "✅ IG 归档" if stats["failed"] == 0 else "⚠️ IG 归档有失败",
        f"@{username} | {APIFY_ACTOR.split('~')[-1]} | 上限 {MAX_PER_RUN} 条",
        f"帖子 {stats['posts']} | 视频 {stats['videos']} | 图片 {stats['images']} | 失败 {stats['failed']}",
        f"分辨率: {', '.join(f'{k}:{v}' for k, v in stats['resolutions'].items()) or '无'}",
        f"上传 {stats['bytes']/1024/1024:.1f} MB → {STORAGE_BACKEND} | 估算 ${est_spend:.3f}",
    ]
    if usage_after:
        lines.append(f"Apify 本月 ${usage_after['used']:.3f}/${usage_after['limit']:.2f}")
    lines.append(datetime.now(BJ).strftime("%Y-%m-%d %H:%M"))

    # 推送策略：默认只在「有新内容」或「有失败」时打扰。
    # 每天 0 条也推等于天天制造垃圾消息（该博主可能几个月不发帖）。
    # NOTIFY_POLICY: new = 有新增或失败才推；always = 每次都推；fail = 只在失败时推
    notify_policy = os.environ.get("NOTIFY_POLICY", "new").strip().lower()
    should_notify = (
        notify_policy == "always"
        or (notify_policy == "fail" and stats["failed"] > 0)
        or (stats["posts"] > 0)
        or (stats["failed"] > 0)
    )
    if should_notify:
        ig_core.feishu_notify("\n".join(lines), FEISHU_WEBHOOK)
        log("飞书战报已推送")
    else:
        log("本轮无新增、无失败 → 静默（NOTIFY_POLICY=new）")

    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
