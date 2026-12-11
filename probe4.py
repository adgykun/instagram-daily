import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

TARGET = os.environ.get("IG_URL", "nadiia_fedoriak")
TARGET = re.sub(r"^.*instagram\.com/", "", TARGET).strip("/") or "nadiia_fedoriak"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
HOOK = os.environ.get("FEISHU_WEBHOOK", "")
COBALTS = [s.strip() for s in os.environ.get("COBALT_INSTANCES", "").split(",") if s.strip()]

RESULTS = []


def rec(name, ok, detail):
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def fetch(url, headers=None, timeout=30, data=None):
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    try:
        req = urllib.request.Request(url, headers=h, data=data)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")[:400]
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def codes_of(body):
    return list(dict.fromkeys(re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})", body)))


print("=== A. dumpor / greatfon XHR 接口 ===", flush=True)
for host in ("https://dumpor.com", "https://greatfon.com"):
    # 常见 SPA 数据端点
    for ep in [
        f"{host}/v/{TARGET}?__a=1",
        f"{host}/api/profile/{TARGET}",
        f"{host}/load/{TARGET}",
        f"{host}/v/{TARGET}/?p=1",
    ]:
        st, body = fetch(ep, {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json, text/html"})
        found = codes_of(body)
        hit = bool(found) or (st == 200 and body.strip().startswith("{") and len(body) > 500)
        rec(f"{ep.replace(host,'')} @{host.split('//')[1]}", hit, f"HTTP {st} {len(body)}B codes={found[:4]}")
        if hit and body.strip().startswith("{"):
            print(f"    JSON 片段: {body[:300]}", flush=True)

print("\n=== B. cobalt 对 IG 实际取流 ===", flush=True)
# 用一个公开、长期存在的 IG reel 测试
TEST_CODES = ["C8xQvXyPqRs", "C1a2b3c4d5e"]
for code in TEST_CODES:
    post = f"https://www.instagram.com/reel/{code}/"
    got = False
    for inst in COBALTS:
        for payload in (
            {"url": post, "videoQuality": "1080", "downloadMode": "auto"},
            {"url": post},
        ):
            try:
                st, body = fetch(inst + "/", {"Content-Type": "application/json", "Accept": "application/json"},
                                 timeout=40, data=json.dumps(payload).encode())
                if st == 200 and body.strip().startswith("{"):
                    j = json.loads(body)
                    url = j.get("url") or (j.get("picker") or [{}])[0].get("url") or j.get("tunnel")
                    status = j.get("status")
                    rec(f"cobalt {inst.split('//')[1]} / {code}", bool(url), f"HTTP {st} status={status} url={'有' if url else '无'} {str(j)[:150]}")
                    if url:
                        got = True
                        break
                else:
                    rec(f"cobalt {inst.split('//')[1]} / {code}", False, f"HTTP {st} {body[:120]}")
            except Exception as e:
                rec(f"cobalt {inst.split('//')[1]} / {code}", False, f"{type(e).__name__}")
        if got:
            break

print("\n===== 汇总 =====", flush=True)
for n, o, d in RESULTS:
    print(f"  {'✅' if o else '❌'} {n}: {d}", flush=True)

if HOOK:
    lines = ["[IG] 最终探测"]
    for n, o, d in RESULTS:
        lines.append(f"{'✅' if o else '❌'} {n}: {d[:75]}")
    body = json.dumps({"msg_type": "text", "content": {"text": "\n".join(lines)}}).encode()
    try:
        req = urllib.request.Request(HOOK, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            print("飞书:", resp.read().decode()[:60], flush=True)
    except Exception as e:
        print("飞书失败:", e, flush=True)
