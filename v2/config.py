from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


DEFAULT_CONFIG: dict[str, Any] = {
    "manual_path": "00_岗位手册/【工作手册】兼职招聘.xlsx",
    "resume_root": "01_待筛简历",
    "output_root": "02_输出结果",
    "processed_root": "03_已处理简历",
    "result_excel": "简历筛选结果.xlsx",
    "job_sheet_aliases": {},
    "keywords": {},
    "match_thresholds": {"recommend": 80, "backup": 60},
}


def load_config(project_root: str | Path) -> dict[str, Any]:
    """Load the shared business config without importing the retired V1 CLI."""

    config = deepcopy(DEFAULT_CONFIG)
    config_path = Path(project_root) / "config.yaml"
    if not config_path.exists():
        return config
    loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"配置文件根节点必须是对象：{config_path}")
    for key, value in loaded.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key] = {**config[key], **value}
        else:
            config[key] = value
    return config


def build_fallback_excel_path(excel_path: str | Path) -> Path:
    path = Path(excel_path)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fallback = path.with_name(f"{path.stem}_备用_{timestamp}{path.suffix}")
    counter = 2
    while fallback.exists():
        fallback = path.with_name(f"{path.stem}_备用_{timestamp}_{counter}{path.suffix}")
        counter += 1
    return fallback
