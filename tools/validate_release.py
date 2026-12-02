from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

from streamlit.testing.v1 import AppTest


NAV_PAGES = (
    "数据看板",
    "批量筛选",
    "候选人复核",
    "岗位与规则",
    "推送中心",
    "日志与回滚",
    "系统设置",
)

HANDBOOK_FILES = (
    "00_岗位手册/【工作手册】兼职招聘.xlsx",
    "00_岗位手册/【工作手册】兼职招聘_企微测试.xlsx",
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_pages(release_root: Path) -> list[str]:
    sys.path.insert(0, str(release_root))
    loaded: list[str] = []
    for page in NAV_PAGES:
        app = AppTest.from_file(release_root / "v2_app.py", default_timeout=45)
        app.query_params["page"] = page
        app.run(timeout=45)
        if app.exception:
            details = "; ".join(str(item.value) for item in app.exception)
            raise RuntimeError(f"页面加载失败：{page}：{details}")
        loaded.append(page)
    return loaded


def validate_database(release_root: Path) -> dict[str, int | str]:
    from v2.database import SCHEMA_VERSION

    database_path = release_root / "data" / "hr_assistant_v2.db"
    if not database_path.is_file():
        raise FileNotFoundError(f"首次启动未生成数据库：{database_path}")
    connection = sqlite3.connect(f"file:{database_path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        candidates = int(connection.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
        jobs = int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        schema_row = connection.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
    finally:
        connection.close()
    schema_version = str(schema_row[0]) if schema_row else ""
    if candidates != 0:
        raise RuntimeError(f"空白交付包出现候选人记录：{candidates}")
    if jobs < 1:
        raise RuntimeError("岗位手册未同步出任何岗位")
    if schema_version != str(SCHEMA_VERSION):
        raise RuntimeError(f"数据库 schema 版本错误：{schema_version}")
    return {"candidates": candidates, "jobs": jobs, "schema_version": schema_version}


def validate_handbooks(release_root: Path, source_root: Path | None) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for relative in HANDBOOK_FILES:
        released = release_root / relative
        if not released.is_file():
            raise FileNotFoundError(f"缺少岗位手册：{relative}")
        released_hash = sha256_file(released)
        hashes[relative] = released_hash
        if source_root is not None:
            source = source_root / relative
            if not source.is_file() or sha256_file(source) != released_hash:
                raise RuntimeError(f"岗位手册与源文件哈希不一致：{relative}")
    return hashes


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="验证解压后的 HR V2 空白源码交付包")
    parser.add_argument("--release-root", required=True, help="解压后包含 v2_app.py 的目录")
    parser.add_argument("--source-root", help="可选；原项目目录，用于比较岗位手册哈希")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    release_root = Path(args.release_root).resolve()
    source_root = Path(args.source_root).resolve() if args.source_root else None
    if not (release_root / "v2_app.py").is_file():
        raise FileNotFoundError(f"不是有效的交付目录：{release_root}")
    result = {
        "release_root": str(release_root),
        "pages": validate_pages(release_root),
        "database": validate_database(release_root),
        "handbooks": validate_handbooks(release_root, source_root),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
