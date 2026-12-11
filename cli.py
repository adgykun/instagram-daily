# -*- coding: utf-8 -*-
"""cli.py - Instagram 归档命令行入口

用干净子进程调用 main.py（每次全新状态，互不污染），
参数来自命令行或 .env 文件，配置归一化交给 ig_core。

用法：
    python cli.py --ig-url nadiia_fedoriak --max 2
    python cli.py --env .env
"""
from __future__ import annotations

import os
import sys
import subprocess
from pathlib import Path

import ig_core

BASE_DIR = Path(__file__).resolve().parent
MAIN_PY = BASE_DIR / "main.py"


def parse_args(argv: list[str]) -> dict:
    cfg: dict = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--env" and i + 1 < len(argv):
            cfg.update(ig_core.load_env_file(argv[i + 1]))
            i += 2
            continue
        key_map = {
            "--ig-url": "ig_url", "--engine": "engine", "--max": "max_per_run",
            "--webdav-url": "webdav_url", "--webdav-user": "webdav_user",
            "--webdav-pass": "webdav_pass", "--feishu": "feishu_webhook",
            "--apify-token": "apify_token", "--cobalt": "cobalt_instances",
            "--proxy": "proxy_url",
        }
        if a in key_map and i + 1 < len(argv):
            cfg[key_map[a]] = argv[i + 1]
            i += 2
            continue
        i += 1
    return cfg


def main() -> int:
    cfg = ig_core.normalize_cfg(parse_args(sys.argv[1:]))
    ok, msg = ig_core.validate_cfg(cfg)
    if not ok:
        print("配置校验失败: " + msg)
        return 2
    env = ig_core.build_env(cfg)
    result = subprocess.run([sys.executable, str(MAIN_PY)], env=env)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
