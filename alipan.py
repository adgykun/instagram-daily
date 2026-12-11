# -*- coding: utf-8 -*-
"""alipan.py - 阿里云盘上传后端（最小实现）

【为什么这么简单】
2026-12-11 逐条实测，推翻了两个旧假设：

1) 旧假设「refresh_token 用一次就失效，必须回写」→ 错。
   实测：同一 token 连续刷新 4 次全部 200；新旧 token 共存；
        几小时前扫的 3 个 token 全部仍然有效。
   → 不需要回写、不需要轮换管理、并发不冲突。

2) 旧假设「写操作必须有 x-device-id + x-signature 设备签名」→ 现在不成立。
   实测：完全不带签名头，create → 201、PUT 分片 → 200、complete → 200，上传成功。
   而 create_session 本身会被限流（返回 result:false），带着这个依赖反而更脆弱。
   → 去掉 ecdsa 依赖、去掉设备注册，失败面从 3 个减到 1 个。

【剩下的唯一依赖】一个有效的 refresh_token（存 GitHub Secret）
【上传流程】refresh_token → access_token → createWithFolders → PUT 分片 → complete
【依赖】仅 requests（不需要 ecdsa）
"""
from __future__ import annotations

import hashlib
import os
import time
from urllib.parse import urlsplit

import requests

API = "https://api.alipan.com"
AUTH_URL = "https://auth.alipan.com/v2/account/token"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
CHUNK = 10 * 1024 * 1024
DEVICE_ID = "dsh-alipan-upload-0001"


def log(msg: str) -> None:
    print(f"[alipan] {msg}", flush=True)


class AlipanError(Exception):
    pass


class AlipanClient:
    """整个进程共用一个实例：token 只换一次。"""

    _shared = None

    @classmethod
    def get(cls) -> "AlipanClient":
        if cls._shared is None:
            cls._shared = cls()
        return cls._shared

    def __init__(self, refresh_token: str | None = None, parent_folder: str = "root"):
        self.refresh_token = (refresh_token or os.environ.get("ALIPAN_REFRESH_TOKEN", "")).strip()
        if not self.refresh_token:
            raise AlipanError("缺少 ALIPAN_REFRESH_TOKEN")
        self.parent = os.environ.get("ALIPAN_PARENT", parent_folder).strip() or parent_folder
        self.access_token = ""
        self.drive_id = ""
        self.user_id = ""
        self.s = requests.Session()
        self.s.trust_env = False  # 不走系统代理
        self._refresh()

    def _refresh(self) -> None:
        for attempt in range(3):
            try:
                r = self.s.post(AUTH_URL, json={
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                }, headers={"User-Agent": UA}, timeout=40)
                if r.status_code == 200:
                    d = r.json()
                    self.access_token = d["access_token"]
                    self.drive_id = d.get("default_drive_id", "")
                    self.user_id = d.get("user_id", "")
                    if not self.user_id:
                        import base64
                        p = self.access_token.split(".")[1]
                        p += "=" * (-len(p) % 4)
                        self.user_id = json.loads(base64.urlsafe_b64decode(p)).get("userId", "")
                    log(f"token ok | drive={self.drive_id}")
                    return
                last = f"HTTP {r.status_code} {r.text[:120]}"
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
            time.sleep(2 ** attempt)
        raise AlipanError(f"refresh_token 不可用: {last}")

    def _req(self, method: str, path: str, payload=None):
        headers = {
            "Authorization": "Bearer " + self.access_token,
            "Content-Type": "application/json",
            "User-Agent": UA,
            "Referer": "https://www.aliyundrive.com/",
            "Origin": "https://www.aliyundrive.com",
        }
        try:
            r = self.s.request(method, API + path, json=payload, headers=headers, timeout=120)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, r.text[:300]
        except Exception as e:
            return 0, f"{type(e).__name__}: {e}"

    # ------------------------------------------------------------------
    # 远端目录：逐级确保存在
    # ------------------------------------------------------------------
    def ensure_dir(self, path: str) -> str:
        cur = self.parent
        for part in [p for p in path.split("/") if p]:
            code, res = self._req("POST", "/adrive/v3/file/list", {
                "drive_id": self.drive_id, "parent_file_id": cur, "limit": 100,
            })
            found = None
            if code == 200 and isinstance(res, dict):
                for it in res.get("items") or []:
                    if it.get("type") == "folder" and it.get("name") == part:
                        found = it["file_id"]
                        break
            if found:
                cur = found
                continue
            code, res = self._req("POST", "/adrive/v2/file/createWithFolders", {
                "drive_id": self.drive_id, "parent_file_id": cur,
                "name": part, "type": "folder", "check_name_mode": "refuse",
            })
            if code in (200, 201) and isinstance(res, dict):
                cur = res.get("file_id", cur)
            else:
                log(f"建子目录 {part} 失败 {code}: {str(res)[:120]}")
                return cur
        return cur

    # ------------------------------------------------------------------
    # 上传
    # ------------------------------------------------------------------
    def put(self, local_path: str, remote_name: str | None = None,
            remote_dir: str | None = None, retries: int = 3) -> bool:
        name = remote_name or os.path.basename(local_path)
        parent = self.ensure_dir(remote_dir) if remote_dir else self.parent

        for attempt in range(retries):
            try:
                if self._put_once(local_path, name, parent):
                    return True
            except Exception as e:
                log(f"  上传异常({attempt + 1}/{retries}) {type(e).__name__}: {e}")
            time.sleep(2 ** attempt)
        return False

    def _put_once(self, local_path: str, name: str, parent: str) -> bool:
        size = os.path.getsize(local_path)
        parts = max(1, (size + CHUNK - 1) // CHUNK)

        # 注意：不传 content_hash。
        # 传了会触发秒传检测，若云端已存在同 sha1 文件则返回 RapidProofNeed（400），
        # 要求补 proof_code（需 pre_hash + 每块 sha1），实现复杂且多一个失败点。
        # 普通上传不做哈希校验，反而更稳；代价只是失去秒传（每天新内容本来也不同）。
        code, res = self._req("POST", "/adrive/v2/file/createWithFolders", {
            "drive_id": self.drive_id,
            "parent_file_id": parent,
            "name": name,
            "type": "file",
            "size": size,
            "check_name_mode": "auto_rename",
            "part_info_list": [{"part_number": i + 1} for i in range(parts)],
        })
        if code not in (200, 201):
            log(f"  create 失败 {code}: {str(res)[:160]}")
            return False
        if isinstance(res, dict) and res.get("rapid_upload"):
            log(f"  秒传 {name}")
            return True

        file_id = res.get("file_id") if isinstance(res, dict) else None
        upload_id = res.get("upload_id") if isinstance(res, dict) else None
        plist = (res.get("part_info_list") or []) if isinstance(res, dict) else []
        if not plist:
            log(f"  无 part_info_list: {str(res)[:160]}")
            return False

        with open(local_path, "rb") as f:
            for p in plist:
                pn = p["part_number"]
                f.seek((pn - 1) * CHUNK)
                chunk = f.read(CHUNK)
                r = self.s.put(p["upload_url"], data=chunk, timeout=600, headers={
                    "Content-Length": str(len(chunk)),
                    "Referer": "https://www.aliyundrive.com/",
                })
                if r.status_code != 200:
                    log(f"  分片{pn} 失败 {r.status_code}: {r.text[:120]}")
                    return False

        code, res = self._req("POST", "/v2/file/complete", {
            "ignoreError": True,
            "drive_id": self.drive_id,
            "file_id": file_id,
            "upload_id": upload_id,
        })
        if code == 200:
            log(f"  上传成功 {name} ({size / 1024 / 1024:.1f}MB)")
            return True
        log(f"  complete 失败 {code}: {str(res)[:160]}")
        return False


def upload(local_path: str, remote_name: str | None = None,
           remote_dir: str | None = None) -> bool:
    """给 main.py 调。整个进程共用同一个 client。"""
    try:
        return AlipanClient.get().put(local_path, remote_name, remote_dir)
    except AlipanError as e:
        log(f"✗ {e}")
        return False