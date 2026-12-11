import json
import os
import re
import urllib.error
import urllib.request

TARGET = os.environ.get("IG_URL", "nadiia_fedoriak")
TARGET = re.sub(r"^.*instagram\.com/", "", TARGET).strip("/") or "nadiia_fedoriak"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

RESULTS = []


def rec(name, ok, detail):
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)


def fetch(url, headers=None, timeout=25):
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    try:
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")[:300]
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def codes_of(body):
    return list(dict.fromkeys(re.findall(r"/(?:p|reel|tv)/([A-Za-z0-9_-]{8,15})", body)))


# 1) ?__a=1&__d=dis 老接口
st, body = fetch(f"https://www.instagram.com/{TARGET}/?__a=1&__d=dis")
rec("?__a=1", st == 200 and body.strip().startswith("{"), f"HTTP {st} {len(body)}B {body[:150]}")

# 2) graphql 查询
st, body = fetch(
    f"https://www.instagram.com/graphql/query/?query_hash=472f257a40c653c64c666ce877d59d2b&variables="
    + urllib.parse.quote(json.dumps({"id": "", "first": 12}))
)
rec("graphql query_hash", st == 200 and '"shortcode"' in body, f"HTTP {st} {body[:150]}")

# 3) RSSHub 实例
for host in ("https://rsshub.app", "https://rsshub.rssforever.com", "https://rss.shab.fun"):
    st, body = fetch(f"{host}/instagram/user/{TARGET}", {"Accept": "application/rss+xml, text/xml, */*"}, timeout=30)
    found = codes_of(body)
    ok = st == 200 and (found or "<rss" in body or "<feed" in body)
    rec(f"RSSHub {host}", ok, f"HTTP {st} | {len(body)}B | codes={found[:5]}")

# 4) 其他镜像
for name, url in [
    ("inflact", f"https://inflact.com/instagram/profile/{TARGET}/"),
    ("gramhir", f"https://gramhir.com/profile/{TARGET}"),
    ("dumpor", f"https://dumpor.com/v/{TARGET}"),
    ("instanavigation", f"https://instanavigation.com/profile/{TARGET}"),
    ("greatfon", f"https://greatfon.com/v/{TARGET}"),
    ("pixwox", f"https://www.pixwox.com/profile/{TARGET}/"),
]:
    st, body = fetch(url, {"Accept": "text/html"}, timeout=25)
    found = codes_of(body)
    rec(name, bool(found), f"HTTP {st} | {len(body)}B | codes={found[:5]}")

# 5) IG oembed（单帖用，先确认通不通）
st, body = fetch(f"https://api.instagram.com/oembed/?url=https://www.instagram.com/p/C8xQvXyPqRs/")
rec("oembed", st == 200, f"HTTP {st} {body[:120]}")

print("\n===== 汇总 =====", flush=True)
ok_any = [n for n, o, _ in RESULTS if o]
for n, o, d in RESULTS:
    print(f"  {'✅' if o else '❌'} {n}: {d}", flush=True)
print(f"\n可用发现源: {ok_any}", flush=True)

HOOK = os.environ.get("FEISHU_WEBHOOK", "")
if HOOK:
    lines = ["[IG] 发现源补充探测"]
    for n, o, d in RESULTS:
        lines.append(f"{'✅' if o else '❌'} {n}: {d[:80]}")
    lines.append(f"可用: {', '.join(ok_any) or '无'}")
    body = json.dumps({"msg_type": "text", "content": {"text": "\n".join(lines)}}).encode()
    try:
        req = urllib.request.Request(HOOK, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            print("飞书:", resp.read().decode()[:80], flush=True)
    except Exception as e:
        print("飞书失败:", e, flush=True)
