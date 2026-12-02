from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import uuid
import warnings
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .job_rules import discover_job_catalog


EXCEL_SHEET_INVALID = re.compile(r"[\\/*?:\[\]]")
DETAIL_FIELDS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("display_name", "岗位名称", ("岗位名称",)),
    ("jd", "岗位JD", ("岗位JD", "JD")),
    ("headcount", "人数", ("人数",)),
    ("onboard_time", "到岗时间", ("到岗时间",)),
    ("job_type", "岗位性质", ("岗位性质",)),
    ("location", "工作地点", ("工作地点",)),
    ("salary_range", "薪酬区间", ("薪酬区间",)),
    (
        "screening_requirements",
        "简历筛选要求（经历/能力/学历要求等）",
        ("简历筛选要求",),
    ),
    ("elimination_items", "淘汰项", ("淘汰项",)),
    ("bonus_items", "加分项", ("加分项",)),
    ("recommendation_notes", "简历推荐说明", ("简历推荐说明", "简历推荐")),
    ("scoring_mode", "评分模式", ("评分模式",)),
)

_HANDBOOK_LOCK = threading.RLock()


@dataclass(frozen=True)
class HandbookWriteResult:
    handbook_path: Path
    backup_path: Path
    source_hash: str
    written_hash: str
    source_sheet: str


def workbook_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_job_name(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("系统岗位名不能为空")
    if len(name) > 31:
        raise ValueError("系统岗位名不能超过 31 个字符")
    if EXCEL_SHEET_INVALID.search(name):
        raise ValueError("系统岗位名不能包含 \\ / * ? : [ ]")
    if name.startswith("'") or name.endswith("'"):
        raise ValueError("系统岗位名不能以单引号开头或结尾")
    return name


def _clean_details(values: dict[str, Any]) -> dict[str, str]:
    allowed = {key for key, _, _ in DETAIL_FIELDS}
    result = {
        key: str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        for key, value in values.items()
        if key in allowed
    }
    if not result.get("display_name"):
        raise ValueError("岗位显示名称不能为空")
    if not result.get("jd"):
        raise ValueError("岗位 JD 不能为空")
    return result


def _cell_fingerprint(worksheet) -> str:
    payload = [
        [cell.value for cell in row]
        for row in worksheet.iter_rows()
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _media_hashes(path: Path) -> list[str]:
    with ZipFile(path) as archive:
        return sorted(
            hashlib.sha256(archive.read(name)).hexdigest()
            for name in archive.namelist()
            if "/media/" in name and not name.endswith("/")
        )


def _find_field_row(worksheet, candidates: tuple[str, ...]) -> int | None:
    for row in range(1, worksheet.max_row + 1):
        key = str(worksheet.cell(row=row, column=1).value or "").strip()
        if key and any(candidate == key or candidate in key for candidate in candidates):
            return row
    return None


def _clear_continuation_rows(worksheet, row: int) -> None:
    for candidate in range(row + 1, worksheet.max_row + 1):
        if str(worksheet.cell(row=candidate, column=1).value or "").strip():
            break
        worksheet.cell(row=candidate, column=2).value = None


def _next_detail_row(worksheet) -> int:
    populated = [
        row
        for row in range(1, worksheet.max_row + 1)
        if worksheet.cell(row=row, column=1).value is not None
        or worksheet.cell(row=row, column=2).value is not None
    ]
    return (max(populated) if populated else 0) + 1


def _write_existing_sheet(worksheet, details: dict[str, str]) -> None:
    for key, label, candidates in DETAIL_FIELDS:
        if key not in details:
            continue
        row = _find_field_row(worksheet, candidates)
        if row is None:
            row = _next_detail_row(worksheet)
            worksheet.cell(row=row, column=1).value = label
        else:
            _clear_continuation_rows(worksheet, row)
        worksheet.cell(row=row, column=2).value = details[key]


def _write_new_sheet(worksheet, details: dict[str, str]) -> None:
    worksheet.cell(row=1, column=1).value = "一、岗位基本信息"
    worksheet.cell(row=1, column=1).font = Font(bold=True, size=12)
    worksheet.cell(row=1, column=1).fill = PatternFill("solid", fgColor="D9EAF7")
    for row, (key, label, _) in enumerate(DETAIL_FIELDS, start=2):
        worksheet.cell(row=row, column=1).value = label
        worksheet.cell(row=row, column=2).value = details.get(key, "")
        worksheet.cell(row=row, column=1).font = Font(bold=True)
        worksheet.cell(row=row, column=1).alignment = Alignment(vertical="top")
        worksheet.cell(row=row, column=2).alignment = Alignment(wrap_text=True, vertical="top")
    worksheet.column_dimensions["A"].width = 28
    worksheet.column_dimensions["B"].width = 90


def _validate_roundtrip(
    original_path: Path,
    candidate_path: Path,
    *,
    source_sheet: str,
    creating: bool,
    aliases: dict[str, str] | None,
    before_sheets: list[str],
    before_states: dict[str, str],
    before_fingerprints: dict[str, str],
) -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(candidate_path, read_only=False, data_only=False, keep_links=True)
    try:
        expected_sheets = [*before_sheets, source_sheet] if creating else before_sheets
        if workbook.sheetnames != expected_sheets:
            raise IOError("岗位手册临时文件的 Sheet 结构校验失败")
        for name, state in before_states.items():
            if name != source_sheet and workbook[name].sheet_state != state:
                raise IOError(f"Sheet 状态意外变化：{name}")
        for name, fingerprint in before_fingerprints.items():
            if name != source_sheet and _cell_fingerprint(workbook[name]) != fingerprint:
                raise IOError(f"Sheet 内容意外变化：{name}")
    finally:
        workbook.close()
    if _media_hashes(original_path) != _media_hashes(candidate_path):
        raise IOError("岗位手册中的图片或媒体内容校验失败")
    catalog = {item.source_sheet: item for item in discover_job_catalog(candidate_path, aliases)}
    created = catalog.get(source_sheet)
    if not created or not created.structurally_valid:
        reason = created.reason if created else "未识别为岗位 Sheet"
        raise ValueError(f"岗位手册结构校验失败：{reason}")


def write_job_sheet(
    workbook_path: str | Path,
    backup_root: str | Path,
    *,
    source_sheet: str,
    values: dict[str, Any],
    create: bool,
    active: bool | None = None,
    aliases: dict[str, str] | None = None,
) -> HandbookWriteResult:
    path = Path(workbook_path)
    backup_dir = Path(backup_root)
    source_sheet = validate_job_name(source_sheet)
    details = _clean_details(values)
    with _HANDBOOK_LOCK:
        if not path.is_file():
            raise FileNotFoundError(f"岗位手册不存在：{path}")
        source_hash = workbook_hash(path)
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Workbook contains no default style")
            workbook = load_workbook(path, read_only=False, data_only=False, keep_links=True)
        temp_path = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp{path.suffix}")
        try:
            before_sheets = list(workbook.sheetnames)
            before_states = {name: workbook[name].sheet_state for name in before_sheets}
            before_fingerprints = {name: _cell_fingerprint(workbook[name]) for name in before_sheets}
            if create:
                if any(name.casefold() == source_sheet.casefold() for name in workbook.sheetnames):
                    raise ValueError(f"岗位 Sheet 已存在：{source_sheet}")
                worksheet = workbook.create_sheet(source_sheet)
                _write_new_sheet(worksheet, details)
                worksheet.sheet_state = "visible" if active is not False else "hidden"
            else:
                if source_sheet not in workbook.sheetnames:
                    raise KeyError(f"岗位来源 Sheet 不存在：{source_sheet}")
                worksheet = workbook[source_sheet]
                _write_existing_sheet(worksheet, details)
            workbook.save(temp_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        finally:
            workbook.close()

        try:
            _validate_roundtrip(
                path,
                temp_path,
                source_sheet=source_sheet,
                creating=create,
                aliases=aliases,
                before_sheets=before_sheets,
                before_states=before_states,
                before_fingerprints=before_fingerprints,
            )
            if workbook_hash(path) != source_hash:
                raise RuntimeError("岗位手册在编辑期间已被其他程序修改，请刷新后重试")
            backup_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            backup_path = backup_dir / f"{path.stem}_{timestamp}_{source_hash[:8]}{path.suffix}"
            shutil.copy2(path, backup_path)
            try:
                os.replace(temp_path, path)
            except PermissionError as exc:
                raise PermissionError("岗位手册可能正在被 Excel 占用，请关闭后重试") from exc
            written_hash = workbook_hash(path)
            return HandbookWriteResult(path, backup_path, source_hash, written_hash, source_sheet)
        finally:
            temp_path.unlink(missing_ok=True)


def restore_handbook(result: HandbookWriteResult) -> None:
    with _HANDBOOK_LOCK:
        if workbook_hash(result.handbook_path) != result.written_hash:
            raise RuntimeError("岗位手册已再次变更，为防止覆盖新内容，未自动恢复")
        temp_path = result.handbook_path.with_name(
            f".{result.handbook_path.stem}.{uuid.uuid4().hex}.restore{result.handbook_path.suffix}"
        )
        try:
            shutil.copy2(result.backup_path, temp_path)
            os.replace(temp_path, result.handbook_path)
        finally:
            temp_path.unlink(missing_ok=True)
