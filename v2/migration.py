from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook

from .config import load_config
from .database import Database, now_text
from .job_rules import discover_job_catalog, load_job_rules
from .wecom import load_job_group_config, resolve_job_group


MIGRATION_VERSION = 3
MANUAL_COLUMNS = {
    "候选人姓名",
    "筛选结论",
    "岗位匹配分",
    "候选人概况",
    "核心匹配点",
    "主要风险/待确认",
    "期望薪资",
    "群推荐语",
    "评分明细",
    "是否发群",
}
TRACKING_SHEETS = {"汇总", "__自动生成快照", "__结论状态记录", "__每日推荐事件"}
JOB_ACTIVATION_OVERRIDES_SETTING = "job_activation_overrides"


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def deterministic_candidate_id(job: str, resume_hash: str, source_file: str) -> str:
    value = hashlib.sha256(f"{job}|{resume_hash}|{source_file}".encode("utf-8")).hexdigest()
    return f"candidate_{value[:32]}"


def _deterministic_id(prefix: str, values: Iterable[Any]) -> str:
    payload = "|".join(str(value or "").strip() for value in values)
    return f"{prefix}_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:32]}"


def _safe_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _safe_name(value: str, fallback: str = "resume.pdf") -> str:
    invalid = '<>:"/\\|?*'
    result = "".join("_" if char in invalid or ord(char) < 32 else char for char in Path(value).name).strip(" .")
    return result[:180] or fallback


def get_job_activation_overrides(db: Database) -> dict[str, bool]:
    raw = db.get_setting(JOB_ACTIVATION_OVERRIDES_SETTING, "{}")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        str(name).strip(): enabled
        for name, enabled in value.items()
        if str(name).strip() and isinstance(enabled, bool)
    }


def sync_jobs(
    project_root: Path,
    db: Database,
    activation_overrides: dict[str, bool] | None = None,
    activation_audit: dict[str, Any] | None = None,
) -> list[str]:
    config = load_config(project_root)
    handbook = project_root / config["manual_path"]
    catalog = discover_job_catalog(handbook, config.get("job_sheet_aliases"))
    valid_catalog = [item for item in catalog if item.structurally_valid]
    overrides = get_job_activation_overrides(db) if activation_overrides is None else {
        str(name).strip(): bool(enabled)
        for name, enabled in activation_overrides.items()
        if str(name).strip()
    }
    jobs = [
        item.job_name
        for item in valid_catalog
        if overrides.get(item.job_name, item.sheet_state == "visible")
    ]
    all_valid_jobs = [item.job_name for item in valid_catalog]
    handbook_jobs = load_job_rules(handbook, all_valid_jobs, config.get("job_sheet_aliases"))
    try:
        group_config = load_job_group_config("real")
    except Exception:
        group_config = {}
    timestamp = now_text()

    with db.transaction() as connection:
        if activation_overrides is not None:
            connection.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (JOB_ACTIVATION_OVERRIDES_SETTING, _safe_json(overrides), timestamp),
            )

        catalog_by_name = {item.job_name: item for item in valid_catalog}
        active_names = set(jobs)
        for job in all_valid_jobs:
            rule = handbook_jobs[job]
            catalog_item = catalog_by_name[job]
            group = resolve_job_group(job, group_config) if group_config else None
            metadata = {
                "jd": rule.jd,
                "headcount": rule.headcount,
                "onboard_time": rule.onboard_time,
                "job_type": rule.job_type,
                "location": rule.location,
                "salary_range": rule.salary_range,
                "screening_requirements": rule.screening_requirements,
                "elimination_items": rule.elimination_items,
                "bonus_items": rule.bonus_items,
                "recommendation_notes": rule.recommendation_notes,
            }
            connection.execute(
                """
                INSERT INTO jobs(name, source_sheet, display_name, active, metadata_json,
                    group_name, webhook_env, auto_push, version, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, 0, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    source_sheet=excluded.source_sheet,
                    display_name=excluded.display_name,
                    active=excluded.active,
                    metadata_json=excluded.metadata_json,
                    group_name=CASE WHEN jobs.group_name='' THEN excluded.group_name ELSE jobs.group_name END,
                    webhook_env=CASE WHEN jobs.webhook_env='' THEN excluded.webhook_env ELSE jobs.webhook_env END,
                    updated_at=excluded.updated_at
                """,
                (
                    job,
                    catalog_item.source_sheet,
                    rule.job_name or job,
                    1 if job in active_names else 0,
                    _safe_json(metadata),
                    (group or {}).get("group_name", ""),
                    (group or {}).get("webhook_env", ""),
                    timestamp,
                ),
            )

        if all_valid_jobs:
            placeholders = ",".join("?" for _ in all_valid_jobs)
            connection.execute(
                f"UPDATE jobs SET active=0, updated_at=? WHERE name NOT IN ({placeholders})",
                (timestamp, *all_valid_jobs),
            )
        else:
            connection.execute("UPDATE jobs SET active=0, updated_at=?", (timestamp,))

        if activation_audit:
            db.audit(
                "jobs",
                "activation",
                "update_activation",
                before=activation_audit.get("before"),
                after=activation_audit.get("after"),
                message=str(activation_audit.get("message") or "岗位启用状态已更新"),
                connection=connection,
            )
    return jobs


def _row_dict(headers: list[str], values: tuple[Any, ...]) -> dict[str, str]:
    return {
        header: "" if index >= len(values) or values[index] is None else str(values[index])
        for index, header in enumerate(headers)
        if header
    }


def _sheet_rows(worksheet) -> list[tuple[int, dict[str, str]]]:
    rows = worksheet.iter_rows(values_only=True)
    first = next(rows, None)
    if not first:
        return []
    headers = [str(value or "").strip() for value in first]
    return [(number, _row_dict(headers, values)) for number, values in enumerate(rows, start=2) if any(values)]


def _snapshot_index(workbook) -> tuple[dict[tuple[str, str], dict[str, str]], dict[tuple[str, str], dict[str, str]]]:
    by_hash: dict[tuple[str, str], dict[str, str]] = {}
    by_name: dict[tuple[str, str], dict[str, str]] = {}
    if "__自动生成快照" not in workbook.sheetnames:
        return by_hash, by_name
    for _, row in _sheet_rows(workbook["__自动生成快照"]):
        job = row.get("岗位", "").strip()
        resume_hash = row.get("简历唯一标识", "").strip().lower()
        file_name = Path(row.get("简历文件", "")).name.lower()
        if job and resume_hash:
            by_hash[(job, resume_hash)] = row
        if job and file_name:
            by_name[(job, file_name)] = row
    return by_hash, by_name


def _is_manual(row: dict[str, str], snapshot: dict[str, str] | None, conclusion: str) -> bool:
    if conclusion == "已推荐":
        return True
    if not snapshot:
        return False
    return any(str(row.get(column, "")).strip() != str(snapshot.get(column, "")).strip() for column in MANUAL_COLUMNS)


def _canonical_conclusion(value: str) -> str:
    conclusion = str(value or "备选").strip()
    return "已推荐" if conclusion in {"已推", "已推荐"} else conclusion


def _import_candidates(project_root: Path, workbook, db: Database) -> dict[str, int]:
    snapshots_by_hash, snapshots_by_name = _snapshot_index(workbook)
    found = inserted = skipped = 0
    timestamp = now_text()
    with db.transaction() as connection:
        for worksheet in workbook.worksheets:
            if worksheet.sheet_state != "visible" or worksheet.title in TRACKING_SHEETS:
                continue
            for row_number, row in _sheet_rows(worksheet):
                if not {"岗位", "筛选结论", "简历文件"}.issubset(row):
                    continue
                found += 1
                job = (row.get("岗位") or worksheet.title).strip()
                source_file = row.get("简历文件", "").strip()
                path = Path(source_file) if source_file else Path()
                resume_hash = row.get("简历唯一标识", "").strip().lower()
                if not resume_hash and path.is_file():
                    resume_hash = file_hash(path)
                if not resume_hash:
                    resume_hash = hashlib.sha256(f"{job}|{source_file}|{worksheet.title}|{row_number}".encode("utf-8")).hexdigest()
                candidate_id = deterministic_candidate_id(job, resume_hash, f"{source_file}|legacy={worksheet.title}:{row_number}")
                snapshot = snapshots_by_hash.get((job, resume_hash)) or snapshots_by_name.get((job, path.name.lower()))
                legacy_conclusion = row.get("筛选结论", "备选")
                conclusion = _canonical_conclusion(legacy_conclusion)
                manual_locked = _is_manual(row, snapshot, conclusion)
                try:
                    score = int(float(row.get("岗位匹配分", "0") or 0))
                except ValueError:
                    score = 0
                explanation = {
                    "legacy": {
                        "core_points": row.get("核心匹配点", ""),
                        "risks": row.get("主要风险/待确认", ""),
                        "score_detail": row.get("评分明细", ""),
                    }
                }
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO candidates(
                        id, job_name, resume_hash, source_file, current_file, file_name, name,
                        fields_json, raw_text, conclusion, legacy_conclusion, score, review_status,
                        recommendation, recommendation_source, manual_locked, explanation_json,
                        rule_version, batch_id, push_status, pushed_at, version, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?, 1, ?, ?)
                    """,
                    (
                        candidate_id,
                        job,
                        resume_hash,
                        source_file,
                        source_file,
                        path.name if source_file else "",
                        row.get("候选人姓名", "待确认"),
                        _safe_json(row),
                        conclusion,
                        legacy_conclusion,
                        score,
                        "已通过" if manual_locked else "待复核",
                        row.get("群推荐语", ""),
                        "manual" if manual_locked and row.get("群推荐语") else "auto",
                        1 if manual_locked else 0,
                        _safe_json(explanation),
                        "成功" if conclusion == "已推荐" else "未推送",
                        timestamp if conclusion == "已推荐" else "",
                        timestamp,
                        timestamp,
                    ),
                )
                if cursor.rowcount:
                    inserted += 1
                    size = path.stat().st_size if path.is_file() else 0
                    connection.execute(
                        "INSERT INTO files(id, candidate_id, original_name, current_path, sha256, size, mime, created_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, 'application/pdf', ?)",
                        (f"file_{candidate_id}", candidate_id, path.name, source_file, resume_hash, size, timestamp),
                    )
                else:
                    skipped += 1
    return {"found": found, "inserted": inserted, "skipped": skipped}


def _import_tracking_sheet(workbook, db: Database, sheet_name: str) -> dict[str, int]:
    found = inserted = 0
    if sheet_name not in workbook.sheetnames:
        return {"found": 0, "inserted": 0, "skipped": 0}
    timestamp = now_text()
    rows = _sheet_rows(workbook[sheet_name])
    with db.transaction() as connection:
        for row_number, row in rows:
            found += 1
            if sheet_name == "__结论状态记录":
                record_id = _deterministic_id("status", [sheet_name, row_number, *row.values()])
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO legacy_status_records(
                    id, job_name, resume_hash, file_path, candidate_name, conclusion,
                    last_record_date, source, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, 'v1_excel', ?)""",
                    (
                        record_id,
                        row.get("岗位", ""),
                        row.get("简历唯一标识", "").lower(),
                        row.get("简历文件", ""),
                        row.get("候选人姓名", ""),
                        row.get("筛选结论", ""),
                        row.get("最后记录日期", ""),
                        timestamp,
                    ),
                )
            else:
                record_id = _deterministic_id("event", [sheet_name, row_number, *row.values()])
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO recommendation_events(
                    id, event_date, job_name, resume_hash, file_path, candidate_name,
                    event_type, current_conclusion, source, created_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'v1_excel', ?)""",
                    (
                        record_id,
                        row.get("日期", ""),
                        row.get("岗位", ""),
                        row.get("简历唯一标识", "").lower(),
                        row.get("简历文件", ""),
                        row.get("候选人姓名", ""),
                        row.get("事件类型", ""),
                        row.get("当前结论", ""),
                        timestamp,
                    ),
                )
            inserted += int(cursor.rowcount > 0)
    return {"found": found, "inserted": inserted, "skipped": found - inserted}


def _legacy_hash_index(project_root: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    for relative in ("02_输出结果", "03_已处理简历"):
        root = project_root / relative
        if not root.exists():
            continue
        for path in root.rglob("*.pdf"):
            try:
                index.setdefault(file_hash(path), path)
            except OSError:
                continue
    return index


def archive_legacy_resumes(project_root: Path, db: Database) -> dict[str, int]:
    candidates = db.query("SELECT id, job_name, resume_hash, source_file, current_file, file_name FROM candidates")
    hash_index: dict[str, Path] | None = None
    canonical_by_hash: dict[str, Path] = {}
    copied = reused = missing = updated = 0
    for candidate in candidates:
        resume_hash = str(candidate["resume_hash"] or "").lower()
        target = canonical_by_hash.get(resume_hash, Path())
        if target.is_file() and file_hash(target) == resume_hash:
            reused += 1
        else:
            current = Path(candidate["current_file"]) if candidate["current_file"] else Path()
            source = current if current.is_file() else Path(candidate["source_file"] or "")
            if not source.is_file():
                if hash_index is None:
                    hash_index = _legacy_hash_index(project_root)
                source = hash_index.get(resume_hash, Path())
            if not source.is_file() or file_hash(source) != resume_hash:
                missing += 1
                continue
            target_dir = project_root / "data" / "resumes" / _safe_name(candidate["job_name"], "未分类") / resume_hash[:2]
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / _safe_name(candidate["file_name"] or source.name)
            if target.exists() and file_hash(target) == resume_hash:
                reused += 1
            else:
                if target.exists():
                    target = target.with_name(f"{target.stem}_{resume_hash[:8]}{target.suffix}")
                shutil.copy2(source, target)
                if file_hash(target) != resume_hash:
                    target.unlink(missing_ok=True)
                    raise IOError(f"简历迁移哈希校验失败：{source}")
                copied += 1
            canonical_by_hash[resume_hash] = target
        with db.transaction() as connection:
            connection.execute("UPDATE candidates SET current_file=?, updated_at=? WHERE id=?", (str(target), now_text(), candidate["id"]))
            connection.execute(
                "UPDATE files SET current_path=?, sha256=?, size=? WHERE candidate_id=?",
                (str(target), resume_hash, target.stat().st_size, candidate["id"]),
            )
        updated += 1
    return {"candidates": len(candidates), "copied": copied, "reused": reused, "updated": updated, "missing": missing}


def migrate_legacy_excel(project_root: Path, db: Database) -> dict[str, Any]:
    completed = db.get_setting("legacy_v1_migration_version")
    if completed == str(MIGRATION_VERSION):
        stored = db.get_setting("legacy_v1_migration_summary", "{}")
        try:
            result = json.loads(stored)
        except json.JSONDecodeError:
            result = {}
        result["already_complete"] = True
        return result

    config = load_config(project_root)
    excel_path = project_root / config["output_root"] / config["result_excel"]
    if not excel_path.exists():
        return {"found": 0, "inserted": 0, "skipped": 0, "status_records": {}, "events": {}, "resumes": {}}

    workbook = load_workbook(excel_path, read_only=True, data_only=True)
    try:
        candidates = _import_candidates(project_root, workbook, db)
        status_records = _import_tracking_sheet(workbook, db, "__结论状态记录")
        events = _import_tracking_sheet(workbook, db, "__每日推荐事件")
    finally:
        workbook.close()
    resumes = archive_legacy_resumes(project_root, db)
    result: dict[str, Any] = {
        **candidates,
        "status_records": status_records,
        "events": events,
        "resumes": resumes,
        "source": str(excel_path),
        "already_complete": False,
    }
    if resumes["missing"]:
        raise FileNotFoundError(f"仍有 {resumes['missing']} 条候选人简历无法迁移，已停止标记迁移完成")
    timestamp = now_text()
    db.set_setting("legacy_v1_migration_summary", result)
    db.set_setting("legacy_v1_migration_version", str(MIGRATION_VERSION))
    db.audit("migration", "v1_to_v2", "complete", after=result, message="V1 数据已完整迁移到 V2")
    return result


def initialize_project(project_root: Path, db: Database) -> dict[str, Any]:
    jobs = sync_jobs(project_root, db)
    migration = migrate_legacy_excel(project_root, db)
    return {"jobs": jobs, "migration": migration}
