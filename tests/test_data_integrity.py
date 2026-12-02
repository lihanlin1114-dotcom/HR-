from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from openpyxl import load_workbook

from v2.service import HRV2Service


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PRODUCTION_DB = PROJECT_ROOT / "data" / "hr_assistant_v2.db"
VERIFY_PRODUCTION = os.environ.get("HR_V2_VERIFY_PRODUCTION") == "1"

pytestmark = pytest.mark.skipif(
    not VERIFY_PRODUCTION,
    reason="设置 HR_V2_VERIFY_PRODUCTION=1 后才执行只读生产数据检查",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _query_count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _copy_runtime_config(target: Path) -> None:
    shutil.copy2(PROJECT_ROOT / "config.yaml", target / "config.yaml")
    shutil.copytree(PROJECT_ROOT / "config", target / "config")
    shutil.copytree(PROJECT_ROOT / "00_岗位手册", target / "00_岗位手册")


def test_production_database_has_complete_v2_owned_data() -> None:
    assert PRODUCTION_DB.is_file()
    connection = _connect_read_only(PRODUCTION_DB)
    try:
        rows = connection.execute(
            "SELECT c.id, c.resume_hash, c.source_file, c.current_file, f.current_path, f.sha256 "
            "FROM candidates c JOIN files f ON f.candidate_id=c.id"
        ).fetchall()
        # 139/136/137/109/8 是迁移验收下限，不是未来数据库的固定总量。
        assert len(rows) >= 139
        assert len({row["resume_hash"] for row in rows}) >= 136
        assert _query_count(connection, "legacy_status_records") >= 137
        assert _query_count(connection, "recommendation_events") >= 109
        assert _query_count(connection, "jobs") >= 8
        for row in rows:
            current = Path(row["current_file"])
            assert current == Path(row["current_path"])
            assert current.is_file()
            assert (PROJECT_ROOT / "data" / "resumes") in current.parents
            assert _sha256(current) == row["resume_hash"] == row["sha256"]
            assert row["source_file"]
    finally:
        connection.close()


def test_v2_excel_export_restores_tracking_and_links() -> None:
    with TemporaryDirectory() as directory:
        temporary_root = Path(directory) / "临时交付 验收"
        temporary_root.mkdir()
        _copy_runtime_config(temporary_root)
        temporary_db = temporary_root / "data" / "production-copy.db"
        temporary_db.parent.mkdir()
        source = _connect_read_only(PRODUCTION_DB)
        destination = sqlite3.connect(temporary_db)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

        service = HRV2Service(temporary_root, database_path=temporary_db)
        candidate_count = service.db.query_one("SELECT COUNT(*) AS count FROM candidates")["count"]
        status_count = service.db.query_one("SELECT COUNT(*) AS count FROM legacy_status_records")["count"]
        event_count = service.db.query_one("SELECT COUNT(*) AS count FROM recommendation_events")["count"]
        target = service.export_excel(temporary_root / "v2_export.xlsx")
        workbook = load_workbook(target, read_only=False, data_only=True)
        try:
            assert workbook["__自动生成快照"].max_row == candidate_count + 1
            assert workbook["__结论状态记录"].max_row == status_count + 1
            assert workbook["__每日推荐事件"].max_row == event_count + 1
            assert workbook["__AI评估快照"].max_row == candidate_count + 1
            assert workbook["__自动生成快照"].sheet_state == "hidden"
            assert workbook["__结论状态记录"].sheet_state == "hidden"
            assert workbook["__每日推荐事件"].sheet_state == "hidden"
            assert workbook["__AI评估快照"].sheet_state == "hidden"
            linked = 0
            for worksheet in workbook.worksheets:
                if worksheet.sheet_state != "visible" or worksheet.title == "汇总":
                    continue
                headers = {cell.value: cell.column for cell in worksheet[1]}
                if "简历文件" not in headers:
                    continue
                column = headers["简历文件"]
                for row_number in range(2, worksheet.max_row + 1):
                    cell = worksheet.cell(row_number, column)
                    if cell.value:
                        linked += 1
                        assert cell.hyperlink is not None
                        assert Path(str(cell.value)).is_file()
            assert linked == candidate_count
        finally:
            workbook.close()
