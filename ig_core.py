# -*- coding: utf-8 -*-
"""ig_core.py - Instagram 归档共享核心层

设计原则对标 douyin-daily 的 douyin_core.py：
    main.py 是稳定引擎，本模块统一负责配置归一化、校验、飞书推送、摘要解析，
    让 CLI / 云函数 / 面板等形态复用同一套逻辑，避免行为漂移。
"""
from __future__ import annotations

import os
import re
import json
import time
import urllib.request
import urllib.error
from pathlib import Path

# 所有支持的配置项：CLI 名 -> 环境变量名
CFG_KEYS = {
    "ig_url": "IG_URL",
    "engine": "ENGINE",
    "max_per_run": "MAX_PER_RUN",
    "webdav_url": "WEBDAV_URL",
    "webdav_user": "WEBDAV_USER",
    "webdav_pass": "WEBDAV_PASS",
    "feishu_webhook": "FEISHU_WEBHOOK",
    "apify_token": "APIFY_TOKEN",
    "cobalt_instances": "COBALT_INSTANCES",
    "proxy_url": "PROXY_URL",
}

REQUIRED_KEYS = ("ig_url", "webdav_url", "webdav_user", "webdav_pass")

DEFAULT_CFG = {"engine": "auto", "max_per_run": "30"}


def normalize_cfg(cfg: dict) -> dict:
    """把任意 key（别名/大写/环境变量名）归一到标准名，补默认值。"""
    out = dict(DEFAULT_CFG)
    for std, env in CFG_KEYS.items():
        for k in (std, env, env.lower(), std.upper()):
            if k in cfg and cfg[k] not in (None, ""):
                out[std] = str(cfg[k])
                break
    return out


def validate_cfg(cfg: dict) -> tuple[bool, str]:
    missing = [k for k in REQUIRED_KEYS if not cfg.get(k)]
    if missing:
        return False, "缺少必填项: " + ", ".join(missing)
    try:
        if int(cfg.get("max_per_run", "30")) < 1:
            return False, "max_per_run 必须 >= 1"
    except (TypeError, ValueError):
        return False, "max_per_run 必须是数字"
    return True, "OK"


def load_env_file(path: str | Path) -> dict:
    """轻量解析 .env（不依赖 python-dotenv）。"""
    result = {}
    p = Path(path)
    if not p.exists():
        return result
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        result[k.strip()] = v
    return result


def build_env(cfg: dict) -> dict:
    """把归一化配置写成子进程环境变量。"""
    env = os.environ.copy()
    for std, env_name in CFG_KEYS.items():
        if std in cfg:
            env[env_name] = str(cfg[std])
    return env


def parse_summary(stdout: str) -> dict:
    """从 main.py stdout 提取运行摘要。"""
    summary = {"success": 0, "skipped": 0, "failed": 0}
    m = re.search(
        r"Run summary:\s*Success (\d+), Skipped (\d+), Failed (\d+)", stdout
    )
    if m:
        summary = {
            "success": int(m.group(1)),
            "skipped": int(m.group(2)),
            "failed": int(m.group(3)),
        }
    return summary


def feishu_notify(text: str, webhook: str, retries: int = 2) -> bool:
    """飞书自定义机器人推送（msg_type=text），带重试。webhook 为空则跳过。"""
    if not webhook:
        return False
    body = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                webhook, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            # 飞书 HTTP 200 但业务码在 body 里
            if payload.get("code") == 0 or payload.get("StatusCode") == 0:
                return True
        except Exception:
            pass
        if attempt < retries:
            time.sleep(3)
    return False
