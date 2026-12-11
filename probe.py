# -*- coding: utf-8 -*-
"""probe.py - 一次性探针：在 Actions 机房 IP 上实测每条 IG 发现/取流路线

跑完把结果打成 summary 并推飞书，用来决定 main.py 的引擎顺序。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request

TARGET = os.environ.get("IG_URL", "nadiia_fedoriak").strip()
TARGET = re.sub(r"^.*instagram\.com/", "", TARGET).strip("/") or "nadiia_fedoriak"
HOOK = os.environ.get("FEISHU_WEBHOOK", "")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
RESULTS: list[dict] = []


def rec(name: str, ok: bool, detail: str) -> None:
    RESULTS.append({"name": name, "ok": ok, "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def fetch(url: str, headers: dict | None = None, timeout: int = 25):
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")[:400]
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


# ---------- 发现层候选 ----------
print(f"=== 探针目标: @{TARGET} ===", flush=True)


def p_wpi_i():
    st, body = fetch(f"https://i.instagram.com/api/v1/users/web_profile_info/?username={TARGET}",
                     {"X-IG-App-ID": "936619743392459", "Referer": f"https://www.instagram.com/{TARGET}/",
                      "X-Requested-With": "XMLHttpRequest"})
    if st == 200 and body.strip().startswith("{"):
        try:
            j = json.loads(body)
            edges = ((j.get("data") or {}).get("user") or {}).get("edge_owner_to_timeline_media", {}).get("edges", [])
            if edges:
                return rec("web_profile_info(i.instagram)", True, f"{len(edges)} 帖, 首个={edges[0]['node'].get('shortcode')}")
        except Exception as e:
            return rec("web_profile_info(i.instagram)", False, f"解析失败 {e}")
    rec("web_profile_info(i.instagram)", False, f"HTTP {st} {body[:120]}")


def p_wpi_www():
    st, body = fetch(f"https://www.instagram.com/api/v1/users/web_profile_info/?username={TARGET}",
                     {"X-IG-App-ID": "936619743392459", "Referer": f"https://www.instagram.com/{TARGET}/",
                      "X-Requested-With": "XMLHttpRequest"})
    if st == 200 and body.strip().startswith("{"):
        try:
            j = json.loads(body)
            edges = ((j.get("data") or {}).get("user") or {}).get("edge_owner_to_timeline_media", {}).get("edges", [])
            if edges:
                return rec("web_profile_info(www)", True, f"{len(edges)} 帖")
        except Exception:
            pass
    rec("web_profile_info(www)", False, f"HTTP {st} {body[:120]}")


def p_embed():
    st, body = fetch(f"https://www.instagram.com/{TARGET}/embed/", {"Accept": "text/html"})
    codes = list(dict.fromkeys(re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})/", body)))
    rec("embed 页", bool(codes), f"HTTP {st} | {len(body)}B | codes={codes[:5]}")


def p_imginn():
    st, body = fetch(f"https://www.imginn.com/{TARGET}/", {"Accept": "text/html"})
    codes = list(dict.fromkeys(re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})/", body)))
    rec("imginn", bool(codes), f"HTTP {st} | {len(body)}B | codes={codes[:5]}")


def p_imgsed():
    st, body = fetch(f"https://imgsed.com/{TARGET}/", {"Accept": "text/html"})
    codes = list(dict.fromkeys(re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})/", body)))
    rec("imgsed", bool(codes), f"HTTP {st} | {len(body)}B | codes={codes[:5]}")


def p_picuki():
    st, body = fetch(f"https://www.picuki.com/profile/{TARGET}", {"Accept": "text/html"})
    codes = list(dict.fromkeys(re.findall(r"/p/([A-Za-z0-9_-]{8,15})", body)))
    rec("picuki", bool(codes), f"HTTP {st} | {len(body)}B | codes={codes[:5]}")


for fn in (p_wpi_i, p_wpi_www, p_embed, p_imginn, p_imgsed, p_picuki):
    try:
        fn()
    except Exception as e:
        rec(fn.__name__, False, f"异常 {e}")

# ---------- 取流层候选 ----------
print("\n=== 取流层 ===", flush=True)
COBALTS = [s.strip() for s in os.environ.get("COBALT_INSTANCES", "").split(",") if s.strip()]
for inst in COBALTS:
    st, body = fetch(inst + "/api/serverInfo", {"Accept": "application/json"}, timeout=15)
    rec(f"cobalt {inst}", st == 200 and '"cobalt"' in body, f"HTTP {st}")

# yt-dlp 直连测试（用一个已知公开 reel）
try:
    out = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=30)
    rec("yt-dlp 安装", out.returncode == 0, out.stdout.strip()[:40])
except Exception as e:
    rec("yt-dlp 安装", False, str(e))

# ---------- 汇总 ----------
print("\n===== 探针汇总 =====", flush=True)
for r in RESULTS:
    print(f"  {'✅' if r['ok'] else '❌'} {r['name']}: {r['detail']}", flush=True)

if HOOK:
    lines = ["[IG] 探针结果"]
    for r in RESULTS:
        lines.append(f"{'✅' if r['ok'] else '❌'} {r['name']}: {r['detail'][:90]}")
    body = json.dumps({"msg_type": "text", "content": {"text": "\n".join(lines)}}).encode()
    try:
        req = urllib.request.Request(HOOK, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            print("飞书已推送:", resp.read().decode()[:100], flush=True)
    except Exception as e:
        print(f"飞书推送失败: {e}", flush=True)
