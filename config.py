"""本地配置：输出目录、单次抓取上限、无头模式。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

APP_DIR = Path(os.environ.get("DOUYIN_CRAWL_HOME", Path.home() / ".douyin_crawl"))
CACHE_DIR = APP_DIR / "cache"
CONFIG_PATH = APP_DIR / "config.json"

DEFAULTS: dict[str, Any] = {
    "out_dir": str(Path.cwd() / "downloads"),
    "max_items": 100,
    "headless": True,
}


def load() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update({k: data[k] for k in DEFAULTS if k in data})
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg: dict[str, Any]) -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    data = {k: cfg[k] for k in DEFAULTS if k in cfg}
    CONFIG_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
