import os
import re
import urllib.error
import urllib.request

TARGET = os.environ.get("IG_URL", "nadiia_fedoriak")
TARGET = re.sub(r"^.*instagram\.com/", "", TARGET).strip("/") or "nadiia_fedoriak"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def fetch(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", errors="replace")[:500]
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


for name, url in [("dumpor", f"https://dumpor.com/v/{TARGET}"), ("greatfon", f"https://greatfon.com/v/{TARGET}")]:
    st, body = fetch(url)
    print(f"\n{'='*60}\n{name} HTTP {st} | {len(body)}B\n{'='*60}")
    # 找所有链接
    links = list(dict.fromkeys(re.findall(r'href="([^"]*)"', body)))
    ig_links = [l for l in links if any(k in l for k in ("/p/", "/reel/", "/tv/", "instagram"))]
    print(f"IG 相关链接 {len(ig_links)} 个:")
    for l in ig_links[:15]:
        print(f"  {l}")
    # 找 shortcode 特征
    for pat in [r'data-shortcode="([^"]+)"', r'"shortcode"\s*:\s*"([^"]+)"', r'/v/([A-Za-z0-9_-]{10,12})']:
        found = re.findall(pat, body)
        if found:
            print(f"  模式 {pat} -> {found[:6]}")
    # 看是否有内容标记
    print(f"  含 login/robot 提示: {'robot' in body.lower() or 'captcha' in body.lower()}")
    print(f"  前 400 字符: {body[:400].replace(chr(10),' ')}")
