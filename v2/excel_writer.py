from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


OUTPUT_COLUMNS = [
    "岗位",
    "候选人姓名",
    "筛选结论",
    "岗位匹配分",
    "候选人概况",
    "核心匹配点",
    "主要风险/待确认",
    "期望薪资",
    "群推荐语",
    "评分明细",
    "简历文件",
]
IDENTITY_COLUMN = "简历唯一标识"
EXCEL_COLUMNS = OUTPUT_COLUMNS + [IDENTITY_COLUMN]
AUTO_SNAPSHOT_SHEET_NAME = "__自动生成快照"
STATUS_TRACKING_SHEET_NAME = "__结论状态记录"
DAILY_EVENT_SHEET_NAME = "__每日推荐事件"
AI_EVALUATION_SHEET_NAME = "__AI评估快照"
STATUS_TRACKING_COLUMNS = ["岗位", IDENTITY_COLUMN, "简历文件", "候选人姓名", "筛选结论", "最后记录日期"]
DAILY_EVENT_COLUMNS = ["日期", "岗位", IDENTITY_COLUMN, "简历文件", "候选人姓名", "事件类型", "当前结论"]
AI_EVALUATION_COLUMNS = [
    "候选人ID",
    "岗位",
    IDENTITY_COLUMN,
    "评估ID",
    "AI状态",
    "画像版本",
    "结论来源",
    "模型",
    "缓存命中",
    "评估时间",
]

STATUS_ORDER = {"已推": 0, "已推荐": 0, "推荐": 1, "备选": 2, "不推荐": 3}
PASSED_STATUSES = {"已推", "已推荐", "推荐"}
PUSHED_STATUSES = {"已推", "已推荐"}


def _display_row(row: dict[str, str]) -> dict[str, str]:
    display = {column: row.get(column, "") for column in OUTPUT_COLUMNS}
    display[IDENTITY_COLUMN] = row.get("_resume_hash", row.get(IDENTITY_COLUMN, ""))
    return display


def _snapshot_display_row(row: dict[str, str]) -> dict[str, str]:
    snapshot = row.get("_auto_snapshot")
    if not isinstance(snapshot, dict):
        snapshot = row
    display = _display_row(snapshot)
    display["岗位"] = row.get("岗位", display.get("岗位", ""))
    display["简历文件"] = row.get("简历文件", display.get("简历文件", ""))
    display[IDENTITY_COLUMN] = row.get("_resume_hash", row.get(IDENTITY_COLUMN, display.get(IDENTITY_COLUMN, "")))
    return display


def _sort_rows(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    def sort_key(row: dict[str, str]) -> tuple[int, int, str]:
        status = str(row.get("筛选结论", "")).strip()
        try:
            score = int(float(row.get("岗位匹配分", 0) or 0))
        except (TypeError, ValueError):
            score = 0
        return (STATUS_ORDER.get(status, 99), -score, str(row.get("候选人姓名", "")))

    return sorted(rows, key=sort_key)


def _safe_sheet_name(name: str, used_names: set[str]) -> str:
    invalid_chars = set("[]:*?/\\")
    cleaned = "".join("_" if ch in invalid_chars else ch for ch in name).strip() or "未分类"
    cleaned = cleaned[:31]
    candidate = cleaned
    counter = 2
    while candidate in used_names:
        suffix = f"_{counter}"
        candidate = f"{cleaned[:31 - len(suffix)]}{suffix}"
        counter += 1
    used_names.add(candidate)
    return candidate


def _format_worksheet(worksheet) -> None:
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    header_fill = PatternFill("solid", fgColor="D9EAF7")
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    headers = [cell.value for cell in worksheet[1]]
    conclusion_col = headers.index("筛选结论") + 1 if "筛选结论" in headers else None
    resume_col = headers.index("简历文件") + 1 if "简历文件" in headers else None
    recommendation_col = headers.index("群推荐语") + 1 if "群推荐语" in headers else None
    status_colors = {"已推": "A2C4C9", "已推荐": "A2C4C9", "推荐": "D9EAD3", "备选": "FFF2CC", "不推荐": "F4CCCC"}

    widths = {
        "岗位": 16,
        "候选人姓名": 12,
        "筛选结论": 10,
        "岗位匹配分": 10,
        "候选人概况": 28,
        "核心匹配点": 38,
        "主要风险/待确认": 38,
        "期望薪资": 16,
        "群推荐语": 58,
        "评分明细": 42,
        "简历文件": 72,
    }
    for idx, column_name in enumerate(EXCEL_COLUMNS, start=1):
        worksheet.column_dimensions[get_column_letter(idx)].width = widths.get(column_name, 14)
        if column_name == IDENTITY_COLUMN:
            worksheet.column_dimensions[get_column_letter(idx)].hidden = True

    for row in worksheet.iter_rows(min_row=2):
        if conclusion_col:
            status = row[conclusion_col - 1].value
            if status in status_colors:
                fill = PatternFill("solid", fgColor=status_colors[status])
                for cell in row:
                    cell.fill = fill
        if resume_col:
            cell = row[resume_col - 1]
            if cell.value:
                path = Path(str(cell.value))
                cell.hyperlink = str(path.resolve())
                cell.font = Font(color="0563C1", underline="single")
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
        if recommendation_col:
            recommendation = str(row[recommendation_col - 1].value or "")
            line_count = recommendation.count("\n") + 1
            if line_count > 1:
                current_height = worksheet.row_dimensions[row[0].row].height or 15
                worksheet.row_dimensions[row[0].row].height = max(current_height, min(150, line_count * 15 + 8))


def _daily_event_counts(daily_events: list[dict[str, str]], today: str) -> tuple[dict[str, dict[str, int]], pd.DataFrame]:
    today_counts: dict[str, dict[str, int]] = {}
    daily_rows = []
    if daily_events:
        events = pd.DataFrame(daily_events)
        if not events.empty and {"日期", "岗位", "事件类型"}.issubset(events.columns):
            for (date, job), group in events.groupby(["日期", "岗位"], dropna=False):
                pushed = int((group["事件类型"] == "新增已推荐").sum())
                recommended = int((group["事件类型"] == "新增推荐").sum())
                daily_rows.append(
                    {
                        "日期": date,
                        "岗位": job,
                        "新增已推荐": pushed,
                        "新增推荐": recommended,
                        "新增推荐合计": pushed + recommended,
                    }
                )
                if str(date) == today:
                    today_counts[str(job)] = {
                        "今日新增已推荐": pushed,
                        "今日新增推荐": recommended,
                        "今日新增推荐合计": pushed + recommended,
                    }
    daily_dataframe = pd.DataFrame(
        daily_rows,
        columns=["日期", "岗位", "新增已推荐", "新增推荐", "新增推荐合计"],
    )
    if not daily_dataframe.empty:
        daily_dataframe = daily_dataframe.sort_values(["日期", "岗位"], ascending=[False, True])
    return today_counts, daily_dataframe


def _write_summary(writer, rows: list[dict[str, str]], daily_events: list[dict[str, str]] | None = None, today: str = "") -> None:
    summary_rows = []
    daily_events = daily_events or []
    today_counts, daily_dataframe = _daily_event_counts(daily_events, today)
    if rows:
        dataframe = pd.DataFrame(rows)
        for job, job_df in dataframe.groupby("岗位"):
            counts = job_df["筛选结论"].value_counts().to_dict()
            job_today_counts = today_counts.get(str(job), {})
            avg_score = ""
            if "岗位匹配分" in job_df:
                scores = pd.to_numeric(job_df["岗位匹配分"], errors="coerce").dropna()
                avg_score = round(float(scores.mean()), 1) if not scores.empty else ""
            reasons = []
            for column in ["主要风险/待确认", "硬性淘汰项命中", "降级原因", "风险点"]:
                if column in job_df:
                    for value in job_df[column].dropna().astype(str):
                        if value and value != "无":
                            reasons.extend([item.strip() for item in value.split("；") if item.strip()])
            top_reasons = "；".join(pd.Series(reasons).value_counts().head(5).index.tolist()) if reasons else ""
            summary_rows.append(
                {
                    "岗位": job,
                    "已推荐": counts.get("已推", 0) + counts.get("已推荐", 0),
                    "推荐": counts.get("推荐", 0),
                    "备选": counts.get("备选", 0),
                    "不推荐": counts.get("不推荐", 0),
                    "平均分": avg_score,
                    "今日新增已推荐": job_today_counts.get("今日新增已推荐", 0),
                    "今日新增推荐": job_today_counts.get("今日新增推荐", 0),
                    "今日新增推荐合计": job_today_counts.get("今日新增推荐合计", 0),
                    "主要风险/待确认": top_reasons,
                }
            )
    summary_columns = [
        "岗位",
        "已推荐",
        "推荐",
        "备选",
        "不推荐",
        "平均分",
        "今日新增已推荐",
        "今日新增推荐",
        "今日新增推荐合计",
        "主要风险/待确认",
    ]
    summary = pd.DataFrame(summary_rows, columns=summary_columns)
    summary.to_excel(writer, sheet_name="汇总", index=False)
    worksheet = writer.book["汇总"]
    if daily_dataframe.empty:
        daily_dataframe = pd.DataFrame(columns=["日期", "岗位", "新增已推荐", "新增推荐", "新增推荐合计"])
    startrow = len(summary) + 3
    worksheet.cell(row=startrow, column=1, value="每日新增推荐统计")
    worksheet.cell(row=startrow, column=1).font = Font(bold=True)
    daily_dataframe.to_excel(writer, sheet_name="汇总", startrow=startrow, index=False)
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    header_fill = PatternFill("solid", fgColor="D9EAF7")
    for row_idx in [1, startrow + 1]:
        for cell in worksheet[row_idx]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    worksheet.column_dimensions["A"].width = 18
    worksheet.column_dimensions["B"].width = 18
    worksheet.column_dimensions["J"].width = 70


def _write_hidden_dataframe(writer, sheet_name: str, rows: list[dict[str, str]], columns: list[str]) -> None:
    dataframe = pd.DataFrame(rows, columns=columns)
    dataframe.to_excel(writer, sheet_name=sheet_name, index=False)
    writer.book[sheet_name].sheet_state = "hidden"


def write_results_excel(
    rows: list[dict[str, str]],
    excel_path: Path,
    *,
    status_records: list[dict[str, str]] | None = None,
    daily_events: list[dict[str, str]] | None = None,
    ai_evaluations: list[dict[str, str]] | None = None,
    today: str = "",
) -> None:
    excel_path.parent.mkdir(parents=True, exist_ok=True)
    status_records = status_records or []
    daily_events = daily_events or []
    ai_evaluations = ai_evaluations or []

    with pd.ExcelWriter(excel_path, engine="openpyxl") as writer:
        if not rows:
            dataframe = pd.DataFrame(columns=EXCEL_COLUMNS)
            dataframe.to_excel(writer, sheet_name="筛选结果", index=False)
            _format_worksheet(writer.book["筛选结果"])
            _write_hidden_dataframe(writer, STATUS_TRACKING_SHEET_NAME, status_records, STATUS_TRACKING_COLUMNS)
            _write_hidden_dataframe(writer, DAILY_EVENT_SHEET_NAME, daily_events, DAILY_EVENT_COLUMNS)
            _write_hidden_dataframe(writer, AI_EVALUATION_SHEET_NAME, ai_evaluations, AI_EVALUATION_COLUMNS)
            return

        _write_summary(writer, rows, daily_events, today)

        snapshot_rows = [_snapshot_display_row(row) for row in rows]
        snapshot_dataframe = pd.DataFrame(snapshot_rows, columns=EXCEL_COLUMNS)
        snapshot_dataframe.to_excel(writer, sheet_name=AUTO_SNAPSHOT_SHEET_NAME, index=False)
        writer.book[AUTO_SNAPSHOT_SHEET_NAME].sheet_state = "hidden"
        _write_hidden_dataframe(writer, STATUS_TRACKING_SHEET_NAME, status_records, STATUS_TRACKING_COLUMNS)
        _write_hidden_dataframe(writer, DAILY_EVENT_SHEET_NAME, daily_events, DAILY_EVENT_COLUMNS)
        _write_hidden_dataframe(writer, AI_EVALUATION_SHEET_NAME, ai_evaluations, AI_EVALUATION_COLUMNS)

        grouped_rows: dict[str, list[dict[str, str]]] = {}
        for row in rows:
            job_folder = row.get("岗位", row.get("岗位文件夹", "未分类")) or "未分类"
            grouped_rows.setdefault(job_folder, []).append(row)

        used_sheet_names: set[str] = set()
        for job_folder, job_rows in grouped_rows.items():
            dataframe = pd.DataFrame([_display_row(row) for row in _sort_rows(job_rows)], columns=EXCEL_COLUMNS)
            sheet_name = _safe_sheet_name(job_folder, used_sheet_names)
            dataframe.to_excel(writer, sheet_name=sheet_name, index=False)
            _format_worksheet(writer.book[sheet_name])


def _unique_destination(path: Path, reserved: set[Path] | None = None) -> Path:
    reserved = reserved or set()
    resolved = path.resolve()
    if not path.exists() and resolved not in reserved:
        reserved.add(resolved)
        return path
    stem = path.stem
    suffix = path.suffix
    counter = 2
    while True:
        candidate = path.with_name(f"{stem}_{counter}{suffix}")
        resolved_candidate = candidate.resolve()
        if not candidate.exists() and resolved_candidate not in reserved:
            reserved.add(resolved_candidate)
            return candidate
        counter += 1


def _file_hash(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _canonical_file_name(name: str) -> str:
    path = Path(name)
    stem = re.sub(r"(_\d+)+$", "", path.stem)
    return f"{stem}{path.suffix}"


def _same_file(path_a: Path, path_b: Path) -> bool:
    if not path_a.exists() or not path_b.exists() or path_a.stat().st_size != path_b.stat().st_size:
        return False
    return _file_hash(path_a) == _file_hash(path_b)


def _find_equivalent_destination(source: Path, destination_dir: Path) -> Path | None:
    if not source.exists() or not destination_dir.exists():
        return None
    source_hash = _file_hash(source)
    candidates = []
    for candidate in destination_dir.iterdir():
        if candidate.is_file() and candidate.stat().st_size == source.stat().st_size and _file_hash(candidate) == source_hash:
            candidates.append(candidate)
    if not candidates:
        return None
    return sorted(candidates, key=lambda item: (item.name != _canonical_file_name(item.name), len(item.name), item.name))[0]


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except ValueError:
        return False
    return True


def _cleanup_unreferenced_output_files(
    output_root: Path,
    roots: list[Path],
    referenced_paths: set[Path],
    known_resume_names: set[str],
) -> int:
    referenced_paths = {path.resolve() for path in referenced_paths}
    referenced_hashes = set()
    for path in referenced_paths:
        if path.exists() and path.is_file():
            referenced_hashes.add(_file_hash(path))

    removed = 0
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*"), key=lambda item: len(str(item)), reverse=True):
            if not path.is_file():
                continue
            resolved = path.resolve()
            if resolved in referenced_paths or not _is_within(resolved, output_root):
                continue
            is_duplicate = _file_hash(path) in referenced_hashes
            is_stale_managed_file = path.name in known_resume_names
            if is_duplicate or is_stale_managed_file:
                path.unlink()
                removed += 1

        for directory in sorted((item for item in root.rglob("*") if item.is_dir()), key=lambda item: len(str(item)), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
    return removed


def _find_existing_output_file(source: Path, output_root: Path, preferred_roots: list[Path]) -> Path | None:
    if source.exists():
        return source
    for root in preferred_roots:
        candidate = root / source.parent.name / source.name
        if candidate.exists():
            return candidate
    matches = list(output_root.glob(f"*/**/{source.name}"))
    return matches[0] if matches else None


def _place_resume_file(source: Path, destination_dir: Path, reserved: set[Path], *, move_source: bool) -> Path | None:
    if not source.exists():
        return None
    destination_dir.mkdir(parents=True, exist_ok=True)
    equivalent = _find_equivalent_destination(source, destination_dir)
    if equivalent is not None:
        reserved.add(equivalent.resolve())
        return equivalent

    destination = destination_dir / _canonical_file_name(source.name)
    if source.resolve() == destination.resolve():
        reserved.add(destination.resolve())
        return destination
    if destination.exists():
        if destination.resolve() == source.resolve() or _same_file(source, destination):
            reserved.add(destination.resolve())
            return destination
        destination = _unique_destination(destination, reserved)
    else:
        reserved.add(destination.resolve())
    if move_source:
        shutil.move(str(source), str(destination))
    else:
        shutil.copy2(source, destination)
    return destination


def sync_output_resumes(
    rows: list[dict[str, str]],
    passed_root: Path,
    passed_statuses: set[str],
    pushed_root: Path,
    pushed_statuses: set[str],
) -> dict[str, int]:
    passed_root.mkdir(parents=True, exist_ok=True)
    pushed_root.mkdir(parents=True, exist_ok=True)

    output_root = passed_root.parent
    active_passed_statuses = passed_statuses or {"推荐"}
    active_pushed_statuses = pushed_statuses or PUSHED_STATUSES
    preferred_roots = [passed_root, pushed_root]
    moved_pushed = 0
    copied = 0
    removed_duplicates = 0
    reserved: set[Path] = set()
    referenced_paths: set[Path] = set()
    known_resume_names = {
        Path(str(row.get("_source_path") or row.get("简历文件") or "")).name
        for row in rows
        if row.get("_source_path") or row.get("简历文件")
    }
    for row in rows:
        status = row.get("筛选结论")
        is_pushed = status in active_pushed_statuses
        is_passed = status in active_passed_statuses
        if not is_pushed and not is_passed:
            continue
        source_text = row.get("_source_path", "")
        if not source_text:
            source_text = row.get("简历文件", "")
        if not source_text:
            continue
        source = Path(source_text)
        existing_source = _find_existing_output_file(source, output_root, preferred_roots)
        if existing_source is None:
            continue
        job = row.get("岗位", row.get("岗位文件夹", "未分类"))
        if is_pushed:
            destination = _place_resume_file(existing_source, pushed_root / job, reserved, move_source=passed_root in existing_source.parents)
            if destination is not None and destination.resolve() != existing_source.resolve():
                moved_pushed += 1
        else:
            destination = _place_resume_file(existing_source, passed_root / job, reserved, move_source=False)
            if destination is not None and destination.resolve() != existing_source.resolve():
                copied += 1
        if destination is None:
            continue
        row["_passed_path"] = str(destination)
        row["_final_resume_path"] = str(destination)
        row["简历文件"] = str(destination)
        referenced_paths.add(destination.resolve())
    removed_duplicates = _cleanup_unreferenced_output_files(output_root, [passed_root, pushed_root], referenced_paths, known_resume_names)
    return {"pushed_moved": moved_pushed, "passed_copied": copied, "removed_duplicates": removed_duplicates}


def copy_passed_resumes(rows: list[dict[str, str]], passed_root: Path, passed_statuses: set[str]) -> int:
    result = sync_output_resumes(rows, passed_root, passed_statuses, passed_root, set())
    return result["passed_copied"] + result["pushed_moved"]


def prepare_processed_resumes(rows: list[dict[str, str]], processed_root: Path) -> int:
    processed_root.mkdir(parents=True, exist_ok=True)
    reserved: set[Path] = set()
    prepared = 0
    for row in rows:
        source_text = row.get("_source_path", "")
        if not source_text:
            continue
        source = Path(source_text)
        if not source.exists():
            continue
        job_dir = processed_root / row.get("岗位", row.get("岗位文件夹", "未分类"))
        job_dir.mkdir(parents=True, exist_ok=True)
        if source.parent.resolve() == job_dir.resolve():
            destination = source
            reserved.add(destination.resolve())
        else:
            destination = _unique_destination(job_dir / source.name, reserved)
        row["_processed_path"] = str(destination)
        if not row.get("_final_resume_path"):
            row["_final_resume_path"] = str(destination)
            row["简历文件"] = str(destination)
        prepared += 1
    return prepared


def move_processed_resumes(rows: list[dict[str, str]], processed_root: Path) -> int:
    processed_root.mkdir(parents=True, exist_ok=True)

    moved = 0
    for row in rows:
        source_text = row.get("_source_path", "")
        if not source_text:
            continue
        source = Path(source_text)
        if not source.exists():
            continue
        destination_text = row.get("_processed_path")
        if destination_text:
            destination = Path(destination_text)
            destination.parent.mkdir(parents=True, exist_ok=True)
        else:
            job_dir = processed_root / row.get("岗位", row.get("岗位文件夹", "未分类"))
            job_dir.mkdir(parents=True, exist_ok=True)
            destination = _unique_destination(job_dir / source.name)
        if source.resolve() == destination.resolve():
            continue
        shutil.move(str(source), str(destination))
        moved += 1
    return moved
