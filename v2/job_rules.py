from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook


@dataclass
class JobRule:
    sheet_name: str
    job_name: str
    jd: str
    headcount: str
    onboard_time: str
    job_type: str
    location: str
    salary_range: str
    screening_requirements: str
    elimination_items: str
    bonus_items: str
    recommendation_notes: str
    raw_fields: dict[str, str]
    scoring_mode: str = "legacy_plus_rules"


@dataclass(frozen=True)
class JobSheetInfo:
    source_sheet: str
    job_name: str
    display_name: str
    sheet_state: str
    structurally_valid: bool
    reason: str = ""


def _clean(value: object) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").replace("\r", "\n").strip()


def _find_field(fields: dict[str, str], *candidates: str) -> str:
    for candidate in candidates:
        for key, value in fields.items():
            if candidate in key:
                return value
    return ""


def _read_fields(worksheet) -> dict[str, str]:
    fields: dict[str, str] = {}
    last_key = ""
    # Some externally maintained workbooks have a stale worksheet dimension
    # that only declares column A even though values exist in column B. Read
    # the two handbook columns explicitly so those sheets are not skipped.
    for row in worksheet.iter_rows(min_col=1, max_col=2, values_only=True):
        key = _clean(row[0] if len(row) > 0 else "")
        value = _clean(row[1] if len(row) > 1 else "")
        if key:
            fields[key] = value
            last_key = key
        elif value and last_key:
            fields[last_key] = f"{fields[last_key]}\n{value}".strip()
    return fields


def _field_values(worksheet, *candidates: str) -> list[str]:
    values: list[str] = []
    for row in worksheet.iter_rows(min_col=1, max_col=2, values_only=True):
        key = _clean(row[0] if len(row) > 0 else "")
        value = _clean(row[1] if len(row) > 1 else "")
        if key and value and any(candidate in key for candidate in candidates):
            values.append(value)
    return values


def _job_sheet_info(worksheet, aliases: dict[str, str]) -> JobSheetInfo | None:
    names = _field_values(worksheet, "岗位名称")
    jd_values = _field_values(worksheet, "岗位JD", "JD")
    if not names and not jd_values:
        return None
    canonical_name = aliases.get(worksheet.title, worksheet.title)
    reason = ""
    if len(names) > 1:
        reason = "同一 Sheet 包含多个岗位名称，暂不支持直接启用"
    elif not names:
        reason = "缺少岗位名称"
    elif not jd_values:
        reason = "缺少岗位 JD"
    return JobSheetInfo(
        source_sheet=worksheet.title,
        job_name=canonical_name,
        display_name=names[0] if names else canonical_name,
        sheet_state=worksheet.sheet_state,
        structurally_valid=not reason,
        reason=reason,
    )


def _catalog(workbook, sheet_aliases: dict[str, str] | None = None) -> list[JobSheetInfo]:
    aliases = {
        str(source).strip(): str(canonical).strip()
        for source, canonical in (sheet_aliases or {}).items()
        if str(source).strip() and str(canonical).strip()
    }
    catalog = [
        info
        for worksheet in workbook.worksheets
        if (info := _job_sheet_info(worksheet, aliases)) is not None
    ]
    duplicates: dict[str, list[str]] = {}
    for info in catalog:
        if info.structurally_valid:
            duplicates.setdefault(info.job_name, []).append(info.source_sheet)
    duplicate_names = {name for name, sheets in duplicates.items() if len(sheets) > 1}
    if not duplicate_names:
        return catalog
    result: list[JobSheetInfo] = []
    for info in catalog:
        if info.job_name not in duplicate_names:
            result.append(info)
            continue
        sheets = "、".join(duplicates[info.job_name])
        result.append(
            JobSheetInfo(
                source_sheet=info.source_sheet,
                job_name=info.job_name,
                display_name=info.display_name,
                sheet_state=info.sheet_state,
                structurally_valid=False,
                reason=f"多个 Sheet 映射到同一岗位：{sheets}",
            )
        )
    return result


def _job_sheet_map(
    workbook,
    sheet_aliases: dict[str, str] | None = None,
    *,
    visible_only: bool = False,
) -> dict[str, str]:
    return {
        info.job_name: info.source_sheet
        for info in _catalog(workbook, sheet_aliases)
        if info.structurally_valid and (not visible_only or info.sheet_state == "visible")
    }


def discover_job_catalog(
    workbook_path: Path,
    sheet_aliases: dict[str, str] | None = None,
) -> list[JobSheetInfo]:
    """Return job-like workbook sheets, including invalid and hidden entries."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        return _catalog(workbook, sheet_aliases)
    finally:
        workbook.close()


def discover_active_jobs(workbook_path: Path, sheet_aliases: dict[str, str] | None = None) -> list[str]:
    """Return canonical names for visible workbook sheets that look like active jobs."""
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        return list(_job_sheet_map(workbook, sheet_aliases, visible_only=True))
    finally:
        workbook.close()


def load_job_rules(
    workbook_path: Path,
    target_jobs: list[str],
    sheet_aliases: dict[str, str] | None = None,
) -> dict[str, JobRule]:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Workbook contains no default style")
        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    rules: dict[str, JobRule] = {}

    try:
        active_sheet_map = _job_sheet_map(workbook, sheet_aliases)
        for job_name in target_jobs:
            source_sheet_name = active_sheet_map.get(job_name)
            if not source_sheet_name:
                rules[job_name] = JobRule(
                    sheet_name=job_name,
                    job_name=job_name,
                    jd="",
                    headcount="",
                    onboard_time="",
                    job_type="",
                    location="",
                    salary_range="",
                    screening_requirements="",
                    elimination_items="",
                    bonus_items="",
                    recommendation_notes="",
                    scoring_mode="legacy_plus_rules",
                    raw_fields={},
                )
                continue

            worksheet = workbook[source_sheet_name]
            fields = _read_fields(worksheet)

            rules[job_name] = JobRule(
                sheet_name=job_name,
                job_name=_find_field(fields, "岗位名称") or job_name,
                jd=_find_field(fields, "岗位JD", "JD"),
                headcount=_find_field(fields, "人数"),
                onboard_time=_find_field(fields, "到岗时间"),
                job_type=_find_field(fields, "岗位性质"),
                location=_find_field(fields, "工作地点"),
                salary_range=_find_field(fields, "薪酬区间"),
                screening_requirements=_find_field(fields, "简历筛选要求"),
                elimination_items=_find_field(fields, "淘汰项"),
                bonus_items=_find_field(fields, "加分项"),
                recommendation_notes=_find_field(fields, "简历推荐"),
                scoring_mode=_find_field(fields, "评分模式") or "legacy_plus_rules",
                raw_fields=fields,
            )
    finally:
        workbook.close()
    return rules
