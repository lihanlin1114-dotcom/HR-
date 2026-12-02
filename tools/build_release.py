from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]

ROOT_FILES = (
    ".env.example",
    ".gitignore",
    "AGENTS.md",
    "README.md",
    "V2_操作指南.md",
    "config.yaml",
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-lock.txt",
    "run_v2.bat",
    "v2_app.py",
    "交付清单.md",
)

HANDBOOK_FILES = (
    "00_岗位手册/【工作手册】兼职招聘.xlsx",
    "00_岗位手册/【工作手册】兼职招聘_企微测试.xlsx",
)

EMPTY_RUNTIME_DIRS = (
    "data",
    "logs",
    "backups",
    "01_待筛简历",
    "02_输出结果",
    "03_已处理简历",
    "outputs",
    "tmp",
    "work",
)

BLOCKED_SUFFIXES = {
    ".pdf",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".log",
    ".pyc",
    ".pyo",
}

BLOCKED_NAMES = {
    ".env",
    "secrets.toml",
}

TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".bat",
    ".example",
}

WECOM_SECRET_PATTERN = re.compile(
    rb"https?://qyapi\.weixin\.qq\.com/cgi-bin/webhook/(?:send|upload_media)[^\s\"']*key=[A-Za-z0-9_-]{20,}",
    re.IGNORECASE,
)
AI_SECRET_PATTERNS = (
    re.compile(rb"authorization\s*[:=]\s*bearer\s+[A-Za-z0-9._-]{12,}", re.IGNORECASE),
    re.compile(rb"\bsk-[A-Za-z0-9_-]{12,}\b", re.IGNORECASE),
    re.compile(rb"(?:api[-_ ]?key)[\"']?\s*[:=]\s*[\"'][A-Za-z0-9._-]{12,}[\"']", re.IGNORECASE),
)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_relative(source_root: Path, target_root: Path, relative: str | Path) -> None:
    relative_path = Path(relative)
    source = source_root / relative_path
    if not source.is_file():
        raise FileNotFoundError(f"发布必需文件不存在：{relative_path.as_posix()}")
    target = target_root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def copy_release_files(source_root: Path, target_root: Path) -> None:
    for relative in ROOT_FILES:
        copy_relative(source_root, target_root, relative)
    for relative in HANDBOOK_FILES:
        copy_relative(source_root, target_root, relative)

    for directory in ("v2", "tests", "tools"):
        base = source_root / directory
        if not base.is_dir():
            raise FileNotFoundError(f"发布必需目录不存在：{directory}")
        for source in sorted(base.rglob("*.py")):
            if "__pycache__" in source.parts:
                continue
            copy_relative(source_root, target_root, source.relative_to(source_root))

    config_dir = source_root / "config"
    for source in sorted(config_dir.glob("*.json")):
        copy_relative(source_root, target_root, source.relative_to(source_root))

    docs_dir = source_root / "docs"
    for source in sorted(docs_dir.glob("*.md")):
        copy_relative(source_root, target_root, source.relative_to(source_root))

    for relative in EMPTY_RUNTIME_DIRS:
        (target_root / relative).mkdir(parents=True, exist_ok=True)


def scan_release_tree(target_root: Path, source_root: Path) -> dict[str, int]:
    allowed_workbooks = {Path(item).as_posix() for item in HANDBOOK_FILES}
    source_markers = {
        str(source_root.resolve()).casefold(),
        source_root.resolve().as_posix().casefold(),
    }
    files = [path for path in target_root.rglob("*") if path.is_file()]
    workbook_count = 0
    text_count = 0

    for path in files:
        relative = path.relative_to(target_root).as_posix()
        name = path.name.casefold()
        suffix = path.suffix.casefold()
        if name in BLOCKED_NAMES or suffix in BLOCKED_SUFFIXES:
            raise RuntimeError(f"发布包包含禁止文件：{relative}")
        if any(part in {".git", ".agents", ".venv", "__pycache__"} for part in path.parts):
            raise RuntimeError(f"发布包包含禁止目录：{relative}")
        if suffix in {".xlsx", ".xls"}:
            workbook_count += 1
            if relative not in allowed_workbooks:
                raise RuntimeError(f"发布包包含非岗位手册 Excel：{relative}")

        raw = path.read_bytes()
        if WECOM_SECRET_PATTERN.search(raw):
            raise RuntimeError(f"发布包疑似包含完整企业微信 Webhook：{relative}")
        if any(pattern.search(raw) for pattern in AI_SECRET_PATTERNS):
            raise RuntimeError(f"发布包疑似包含云端 AI API Key 或 Bearer 凭据：{relative}")
        if suffix in TEXT_SUFFIXES or name in {".gitignore"}:
            text_count += 1
            text = raw.decode("utf-8", errors="ignore").casefold()
            if any(marker in text for marker in source_markers):
                raise RuntimeError(f"发布文件泄露构建机绝对路径：{relative}")

    for relative in EMPTY_RUNTIME_DIRS:
        runtime_dir = target_root / relative
        if any(path.is_file() for path in runtime_dir.rglob("*")):
            raise RuntimeError(f"运行时目录不是空目录：{relative}")

    if workbook_count != len(HANDBOOK_FILES):
        raise RuntimeError(f"岗位手册数量错误：期望 {len(HANDBOOK_FILES)}，实际 {workbook_count}")

    return {
        "files": len(files),
        "workbooks": workbook_count,
        "text_files_scanned": text_count,
        "pdfs": 0,
        "databases": 0,
        "webhook_urls": 0,
    }


def build_inventory(target_root: Path) -> list[dict[str, str | int]]:
    inventory: list[dict[str, str | int]] = []
    for path in sorted(target_root.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS.txt":
            continue
        inventory.append(
            {
                "path": path.relative_to(target_root).as_posix(),
                "size": path.stat().st_size,
                "sha256": sha256_file(path),
            }
        )
    return inventory


def write_manifests(target_root: Path, release_name: str, scan: dict[str, int]) -> None:
    manifest_path = target_root / "发布清单.json"
    first_inventory = build_inventory(target_root)
    manifest = {
        "release": release_name,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "privacy": {
            "business_data": "empty",
            "candidate_pdfs": 0,
            "databases": 0,
            "credentials": 0,
            "full_wecom_webhooks": 0,
        },
        "scan": scan,
        "files": first_inventory,
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    checksum_lines = []
    for item in build_inventory(target_root):
        checksum_lines.append(f"{item['sha256']}  {item['path']}")
    (target_root / "SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")


def write_zip(source_dir: Path, top_level_name: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=f".{destination.stem}-",
        suffix=".tmp",
        dir=destination.parent,
        delete=False,
    ) as handle:
        temporary_zip = Path(handle.name)
    try:
        with zipfile.ZipFile(temporary_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for path in sorted(source_dir.rglob("*")):
                relative = path.relative_to(source_dir).as_posix()
                archive_name = f"{top_level_name}/{relative}"
                if path.is_dir():
                    if not any(path.iterdir()):
                        archive.writestr(f"{archive_name}/", b"")
                    continue
                archive.write(path, archive_name)
        os.replace(temporary_zip, destination)
    finally:
        if temporary_zip.exists():
            temporary_zip.unlink()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="构建不含候选人历史数据的 HR V2 源码交付包")
    parser.add_argument("--output-dir", default="dist", help="ZIP 输出目录，默认 dist")
    parser.add_argument(
        "--release-date",
        default=datetime.now().strftime("%Y%m%d"),
        help="发布日期，格式 YYYYMMDD",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not re.fullmatch(r"\d{8}", args.release_date):
        raise ValueError("--release-date 必须是 YYYYMMDD 格式")

    release_name = f"Testin_HR筛选助手_V2_{args.release_date}"
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = PROJECT_ROOT / output_dir
    output_dir = output_dir.resolve()
    zip_path = output_dir / f"{release_name}.zip"
    checksum_path = output_dir / f"{release_name}.zip.sha256"

    with tempfile.TemporaryDirectory(prefix="hr_v2_release_") as temporary_directory:
        staged_root = Path(temporary_directory) / release_name
        staged_root.mkdir()
        copy_release_files(PROJECT_ROOT, staged_root)
        scan = scan_release_tree(staged_root, PROJECT_ROOT)
        write_manifests(staged_root, release_name, scan)
        final_scan = scan_release_tree(staged_root, PROJECT_ROOT)
        write_zip(staged_root, release_name, zip_path)

    archive_hash = sha256_file(zip_path)
    checksum_path.write_text(f"{archive_hash}  {zip_path.name}\n", encoding="utf-8")
    result = {
        "zip": str(zip_path),
        "size": zip_path.stat().st_size,
        "sha256": archive_hash,
        "scan": final_scan,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
