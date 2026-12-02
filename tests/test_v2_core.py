from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz
import pytest
from openpyxl import load_workbook

from v2.database import Database
from v2.job_handbook import workbook_hash
from v2.migration import initialize_project
from v2.recommendation import compact_recommendation
from v2.resume_parser import parse_resume
from v2.security import redact
from v2.service import HRV2Service


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _make_pdf(path: Path, text: str = "") -> bytes:
    document = fitz.open()
    page = document.new_page()
    if text:
        page.insert_textbox(fitz.Rect(60, 60, 540, 760), text, fontsize=10)
    document.save(path)
    document.close()
    return path.read_bytes()


def _temporary_project(root: Path) -> Path:
    (root / "00_岗位手册").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config.yaml", root / "config.yaml")
    shutil.copy2(PROJECT_ROOT / "00_岗位手册" / "【工作手册】兼职招聘.xlsx", root / "00_岗位手册" / "【工作手册】兼职招聘.xlsx")
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.real.json", root / "config" / "job_groups.real.json")
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.test.json", root / "config" / "job_groups.test.json")
    return root


def _enable_mock_ai_screening(service: HRV2Service) -> None:
    """Keep non-AI workflow tests isolated from every real network and credential boundary."""
    service.ai_job_readiness = lambda job_name: {
        "provider_enabled": True,
        "data_egress_approved": True,
        "api_key_configured": True,
        "active_profile": True,
        "can_generate_profile": True,
        "can_enable_ai": True,
        "model": "mock-model",
    }

    def fake_screen(job_name: str, path: Path):
        resume = parse_resume(path)
        if len(resume.text.strip()) < 80:
            raise ValueError("PDF 可提取文本不足，可能是扫描件或文件内容异常")
        result = {
            "dimensions": [],
            "overall_score": 85,
            "evidence_coverage": 100,
            "conclusion": "推荐",
            "decision_reason": "模拟 AI 依据可验证项目经历给出建议",
            "strengths": ["项目经历可验证"],
            "risks": [],
            "follow_up_questions": [],
            "recommendation_body": "具备与岗位相关的可验证项目经历",
        }
        record = {
            "status": "succeeded",
            "result": result,
            "validation": {"valid": True},
            "profile_id": "",
            "profile_version": 1,
            "provider_id": "mock-provider",
            "model": "mock-model",
            "input_hash": "mock-input",
            "cache_key": "mock-cache",
            "usage": {},
            "latency_ms": 1,
            "cache_hit": False,
            "redaction_version": "mock-redaction",
        }
        row = {
            "岗位": job_name,
            "候选人姓名": resume.name,
            "候选人概况": result["decision_reason"],
            "核心匹配点": "项目经历可验证",
            "主要风险/待确认": "无",
            "评分明细": "模拟 AI 评分",
            "期望薪资": resume.expected_salary,
            "筛选结论": "推荐",
            "判断结果": "推荐",
            "岗位匹配分": "85",
            "群推荐语": f"推荐【{job_name}】候选人{resume.name}。具备与岗位相关的可验证项目经历。",
            "是否发群": "待判断",
            "是否生成群推荐语": "是",
        }
        return resume, row, {"ai": {"status": "succeeded", "result": result}, "requires_review": False, "_ai_record": record}

    service._screen_resume = fake_screen


@pytest.mark.skipif(
    os.environ.get("HR_V2_VERIFY_PRODUCTION") != "1",
    reason="生产历史完整性只在显式只读审计模式运行",
)
def test_legacy_migration_preserves_all_139_rows() -> None:
    with TemporaryDirectory() as directory:
        db = Database(Path(directory) / "migration.db")
        result = initialize_project(PROJECT_ROOT, db)
        assert result["migration"]["found"] == 139
        assert result["migration"]["inserted"] == 139
        assert db.query_one("SELECT COUNT(*) AS count FROM candidates")["count"] == 139
        assert db.query_one("SELECT COUNT(*) AS count FROM jobs WHERE active=1")["count"] == 8
        assert db.query_one("SELECT COUNT(*) AS count FROM legacy_status_records")["count"] == 137
        assert db.query_one("SELECT COUNT(*) AS count FROM recommendation_events")["count"] == 109
        paths = db.query("SELECT current_file, resume_hash FROM candidates")
        assert len(paths) == 139
        assert len({row["resume_hash"] for row in paths}) == 136
        assert all(Path(row["current_file"]).is_file() for row in paths)
        assert all((PROJECT_ROOT / "data" / "resumes") in Path(row["current_file"]).parents for row in paths)
        again = initialize_project(PROJECT_ROOT, db)
        assert again["migration"]["already_complete"] is True
        assert db.query_one("SELECT COUNT(*) AS count FROM candidates")["count"] == 139


def test_local_rules_are_physically_removed_and_retired() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        assert service.db.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'") is None
        assert service.get_rules("深圳Java开发") == []
        with pytest.raises(PermissionError, match="本地规则已退役"):
            service.replace_rules("深圳Java开发", [])


def test_recommendation_is_one_paragraph_and_bounded() -> None:
    row = {
        "岗位": "测试交付-上海",
        "候选人姓名": "测试候选人",
        "筛选结论": "推荐",
        "候选人概况": "5年测试经验；熟悉交付流程",
        "核心匹配点": "接口测试；数据库；客户沟通；项目统筹",
        "主要风险/待确认": "期望薪资待确认；到岗时间待确认",
    }
    result = compact_recommendation(row)
    assert "\n" not in result and "\r" not in result
    assert len(result) <= 180
    assert "接口测试" in result


def test_redaction_hides_webhook_phone_and_email() -> None:
    value = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=secret-123 13812345678 a.person@example.com"
    result = redact(value)
    assert "secret-123" not in result
    assert "13812345678" not in result
    assert "a.person@example.com" not in result


def test_pdf_batch_review_rollback_and_idempotent_push() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        valid_path = root / "valid.pdf"
        blank_path = root / "blank.pdf"
        text = ("Java Spring Boot MySQL Redis Linux Git Maven distributed microservice project delivery " * 4).strip()
        valid = _make_pdf(valid_path, text)
        blank = _make_pdf(blank_path)
        states: list[dict] = []
        batch = service.import_pdf_bytes(
            "深圳Java开发",
            [("测试候选人.pdf", valid), ("扫描简历.pdf", blank)],
            progress=states.append,
        )
        assert batch["processed"] == 2
        assert batch["succeeded"] == 2
        assert batch["review_required"] == 1
        assert len(states) == 2
        db_count = service.db.query_one("SELECT COUNT(*) AS count FROM batch_items WHERE batch_id=?", (batch["id"],))
        assert db_count
        assert db_count["count"] == 2
        candidates = service.list_candidates(job_name="深圳Java开发")
        assert len(candidates) == 2
        scan = next(item for item in candidates if item["file_name"] == "扫描简历.pdf")
        assert scan["conclusion"] == "备选"
        assert scan["review_status"] == "待复核"
        assert Path(scan["current_file"]).exists()

        target = next(item for item in candidates if item["file_name"] == "测试候选人.pdf")
        target = service.update_candidate(
            target["id"],
            {
                "筛选结论": "推荐",
                "review_status": "已通过",
                "群推荐语": "推荐测试候选人，具备Java项目经验、Spring Boot及数据库能力，岗位匹配度较高。",
            },
        )
        with (
            patch.object(service.credentials, "get", return_value="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake"),
            patch("v2.service.upload_pdf_to_wecom", return_value={"media_id": "media-1", "file_name": "测试候选人.pdf"}) as upload,
            patch("v2.service.send_markdown_to_wecom", return_value={"errcode": 0}) as send_text,
            patch("v2.service.send_file_media_to_wecom", return_value={"errcode": 0}) as send_file,
        ):
            first = service.push_candidate(target["id"], confirmed=True)
            second = service.push_candidate(target["id"], confirmed=True)
        assert first["status"] == "成功"
        assert second["idempotent"] is True
        assert upload.call_count == send_text.call_count == send_file.call_count == 1

        other_batch = service.import_pdf_bytes("深圳Java开发", [("另一个候选人.pdf", _make_pdf(root / "other.pdf", text + " extra"))])
        before = service.list_candidates(job_name="深圳Java开发")
        archived = [Path(item["current_file"]) for item in before if item["batch_id"] == other_batch["id"]]
        rollback = service.rollback_batch(other_batch["id"])
        assert rollback["rolled_back"] is True
        assert all(path.exists() for path in archived)
        assert not [item for item in service.list_candidates(job_name="深圳Java开发") if item["batch_id"] == other_batch["id"]]


def test_rule_target_guard_and_partial_push_retry() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        with pytest.raises(PermissionError, match="本地规则已退役"):
            service.replace_rules(
                "深圳Java开发",
                [{"name": "错误年龄规则", "layer": "hard_reject", "target": "age", "operator": "gte", "expected": [35]}],
            )

        content = _make_pdf(root / "retry.pdf", "Java Spring Boot MySQL Redis Linux project delivery " * 5)
        service.import_pdf_bytes("深圳Java开发", [("重试候选人.pdf", content)])
        candidate = service.list_candidates(job_name="深圳Java开发")[0]
        service.update_candidate(
            candidate["id"],
            {
                "筛选结论": "推荐",
                "review_status": "已通过",
                "群推荐语": "推荐重试候选人，具备Java、Spring Boot及数据库项目经验，岗位匹配度较高。",
            },
        )
        with (
            patch.object(service.credentials, "get", return_value="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake"),
            patch("v2.service.upload_pdf_to_wecom", return_value={"media_id": "media-retry", "file_name": "重试候选人.pdf"}) as upload,
            patch("v2.service.send_markdown_to_wecom", return_value={"errcode": 0}) as send_text,
            patch("v2.service.send_file_media_to_wecom", side_effect=[RuntimeError("temporary"), {"errcode": 0}]) as send_file,
        ):
            first = service.push_candidate(candidate["id"], confirmed=True)
            second = service.push_candidate(candidate["id"], confirmed=True)
        assert first["status"] == "部分成功"
        assert second["status"] == "成功"
        assert upload.call_count == 1
        assert send_text.call_count == 1
        assert send_file.call_count == 2


def test_list_push_candidates_filters_job_and_conclusion() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        job_names = [item["name"] for item in service.list_jobs()]
        assert len(job_names) >= 2
        first_job, second_job = job_names[:2]
        resume_text = "Java Python SQL project delivery testing automation experience " * 5

        first_job_files = []
        for index, file_name in enumerate(("推荐已通过.pdf", "已推荐已通过.pdf", "备选已通过.pdf", "推荐待复核.pdf")):
            content = _make_pdf(root / f"first-{index}.pdf", resume_text + file_name)
            first_job_files.append((file_name, content))
        service.import_pdf_bytes(first_job, first_job_files)
        service.import_pdf_bytes(
            second_job,
            [("其他岗位推荐.pdf", _make_pdf(root / "second.pdf", resume_text + second_job))],
        )

        candidates = {item["file_name"]: item for item in service.list_candidates(limit=100)}
        updates = {
            "推荐已通过.pdf": ("推荐", "已通过"),
            "已推荐已通过.pdf": ("已推荐", "已通过"),
            "备选已通过.pdf": ("备选", "已通过"),
            "推荐待复核.pdf": ("推荐", "待复核"),
            "其他岗位推荐.pdf": ("推荐", "已通过"),
        }
        for file_name, (conclusion, review_status) in updates.items():
            service.update_candidate(
                candidates[file_name]["id"],
                {"筛选结论": conclusion, "review_status": review_status},
            )

        recommend_first = candidates["推荐已通过.pdf"]["id"]
        recommended_first = candidates["已推荐已通过.pdf"]["id"]
        recommend_second = candidates["其他岗位推荐.pdf"]["id"]
        assert {item["id"] for item in service.list_push_candidates()} == {
            recommend_first,
            recommended_first,
            recommend_second,
        }
        assert {item["id"] for item in service.list_push_candidates(job_name=first_job)} == {
            recommend_first,
            recommended_first,
        }
        assert {item["id"] for item in service.list_push_candidates(conclusion="推荐")} == {
            recommend_first,
            recommend_second,
        }
        assert [
            item["id"]
            for item in service.list_push_candidates(job_name=first_job, conclusion="已推荐")
        ] == [recommended_first]
        with pytest.raises(ValueError, match="不支持的推送结论筛选"):
            service.list_push_candidates(conclusion="备选")


def test_hidden_job_activation_and_hiding_preserve_full_business_data() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        catalog = {item["job_name"]: item for item in service.list_job_catalog()}

        assert catalog["品牌宣传实习生"]["sheet_state"] == "hidden"
        assert catalog["品牌宣传实习生"]["structurally_valid"] is True
        assert catalog["品牌宣传实习生"]["system_active"] is False
        assert catalog["招投标-即将关闭"]["structurally_valid"] is False
        assert "多个岗位名称" in catalog["招投标-即将关闭"]["reason"]

        service.update_job_activation(["品牌宣传实习生"], True)
        active_names = {item["name"] for item in service.list_jobs()}
        assert "品牌宣传实习生" in active_names
        service.update_job(
            "品牌宣传实习生",
            {
                "group_name": "测试群引用",
                "webhook_env": "hidden_job_test_ref",
                "auto_push": True,
            },
        )

        content = _make_pdf(root / "hidden-job.pdf", "brand writing content operation project experience " * 10)
        service.import_pdf_bytes("品牌宣传实习生", [("隐藏岗位候选人.pdf", content)])
        candidate = service.list_candidates(job_name="品牌宣传实习生")[0]
        service.update_candidate(
            candidate["id"],
            {
                "筛选结论": "推荐",
                "review_status": "已通过",
                "群推荐语": "候选人具备品牌内容与项目协作经验，建议进一步沟通。",
            },
        )

        with (
            patch.object(service.credentials, "get", return_value="credential-value"),
            patch("v2.service.upload_pdf_to_wecom", return_value={"media_id": "media-hidden"}),
            patch("v2.service.send_markdown_to_wecom"),
            patch("v2.service.send_file_media_to_wecom"),
        ):
            pushed = service.push_candidate(candidate["id"], confirmed=True)
        assert pushed["status"] == "成功"

        total_before_hide = service.dashboard()["total"]
        service.update_job_activation(["品牌宣传实习生"], False)
        assert "品牌宣传实习生" not in {item["name"] for item in service.list_jobs()}
        assert service.list_candidates(job_name="品牌宣传实习生") == []
        hidden_candidates = service.list_candidates(job_name="品牌宣传实习生", active_jobs_only=False)
        assert [item["id"] for item in hidden_candidates] == [candidate["id"]]
        assert service.dashboard()["total"] == total_before_hide - 1
        with pytest.raises(PermissionError, match="岗位已隐藏"):
            service.import_pdf_bytes("品牌宣传实习生", [("不应导入.pdf", content)])
        with pytest.raises(PermissionError, match="岗位已隐藏"):
            service.push_preview(candidate["id"])
        with pytest.raises(PermissionError, match="岗位已隐藏"):
            service.push_candidate(candidate["id"], confirmed=True)

        stored = service.db.query_one("SELECT * FROM jobs WHERE name=?", ("品牌宣传实习生",))
        assert stored["active"] == 0
        assert stored["group_name"] == "测试群引用"
        assert stored["webhook_env"] == "hidden_job_test_ref"
        assert stored["auto_push"] == 1
        assert service.candidate_revisions(candidate["id"])

        export_path = service.export_excel(root / "hidden-job-export.xlsx")
        workbook = load_workbook(export_path, read_only=True, data_only=True)
        try:
            assert "品牌宣传实习生" in workbook.sheetnames
        finally:
            workbook.close()

        service.sync_job_handbook()
        restarted = HRV2Service(root)
        assert "品牌宣传实习生" not in {item["name"] for item in restarted.list_jobs()}
        restarted.update_job_activation(["品牌宣传实习生"], True)
        assert restarted.list_candidates(job_name="品牌宣传实习生")[0]["id"] == candidate["id"]
        restored = restarted.db.query_one("SELECT * FROM jobs WHERE name=?", ("品牌宣传实习生",))
        assert restored["group_name"] == "测试群引用"
        assert restored["webhook_env"] == "hidden_job_test_ref"
        assert restored["auto_push"] == 1


def test_visible_job_can_be_hidden_without_excel_sync_reactivating_it() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        assert "深圳Java开发" in {item["name"] for item in service.list_jobs()}

        service.update_job_activation(["深圳Java开发"], False)
        service.sync_job_handbook()
        assert "深圳Java开发" not in {item["name"] for item in service.list_jobs()}
        catalog = {item["job_name"]: item for item in service.list_job_catalog()}
        assert catalog["深圳Java开发"]["sheet_state"] == "visible"
        assert catalog["深圳Java开发"]["system_active"] is False
        assert catalog["深圳Java开发"]["activation_overridden"] is True

        audits = service.db.query(
            "SELECT action, message FROM audit_events WHERE entity_type='jobs' AND entity_id='activation'"
        )
        assert audits
        assert audits[-1]["action"] == "update_activation"
        assert audits[-1]["message"] == "隐藏岗位"


def test_ai_excel_export_keeps_visible_layout_links_and_hidden_tracking_sheets() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        content = _make_pdf(root / "ai-excel.pdf", "Java Spring Boot delivery automation project " * 6)
        service.import_pdf_bytes("深圳Java开发", [("AI评估候选人.pdf", content)])

        export_path = service.export_excel(root / "ai-export.xlsx")
        workbook = load_workbook(export_path, read_only=False, data_only=False)
        try:
            assert "汇总" in workbook.sheetnames
            assert "深圳Java开发" in workbook.sheetnames
            for hidden_name in ("__自动生成快照", "__结论状态记录", "__每日推荐事件", "__AI评估快照"):
                assert hidden_name in workbook.sheetnames
                assert workbook[hidden_name].sheet_state == "hidden"

            worksheet = workbook["深圳Java开发"]
            headers = {cell.value: cell.column for cell in worksheet[1]}
            assert "模拟 AI 评分" in str(worksheet.cell(row=2, column=headers["评分明细"]).value)
            resume_cell = worksheet.cell(row=2, column=headers["简历文件"])
            assert resume_cell.hyperlink is not None
            assert Path(resume_cell.hyperlink.target).is_file()

            snapshot_headers = {cell.value: cell.column for cell in workbook["__AI评估快照"][1]}
            assert {"评估ID", "AI状态", "画像版本", "结论来源", "模型"}.issubset(snapshot_headers)
        finally:
            workbook.close()


def test_create_job_validation_draft_and_database_failure_restore_handbook() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        handbook = root / "00_岗位手册" / "【工作手册】兼职招聘.xlsx"
        original_hash = workbook_hash(handbook)

        with pytest.raises(ValueError, match="31"):
            service.create_job(
                {"job_name": "x" * 32, "display_name": "超长", "jd": "JD"},
            )
        assert workbook_hash(handbook) == original_hash

        draft = service.create_job(
            {"job_name": "隐藏草稿岗位", "display_name": "草稿岗位", "jd": "待完善 AI 标准"},
            activate=False,
        )
        assert draft["job"]["active"] == 0
        assert draft["ai_ready"] is False
        assert service.get_rules("隐藏草稿岗位") == []
        assert "隐藏草稿岗位" not in {item["name"] for item in service.list_jobs()}
        assert "隐藏草稿岗位" in {item["name"] for item in service.list_jobs(active_only=False)}

        before_failure = workbook_hash(handbook)
        with patch.object(service.db, "transaction", side_effect=RuntimeError("模拟数据库失败")):
            with pytest.raises(RuntimeError, match="模拟数据库失败"):
                service.create_job(
                    {"job_name": "需自动恢复岗位", "display_name": "恢复测试", "jd": "测试 JD"},
                )
        assert workbook_hash(handbook) == before_failure
        assert service.db.query_one("SELECT 1 FROM jobs WHERE name=?", ("需自动恢复岗位",)) is None


def test_manual_edit_creates_revision_and_can_restore() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        path = root / "resume.pdf"
        content = _make_pdf(path, "Java Spring Boot MySQL Redis Linux project " * 5)
        service.import_pdf_bytes("深圳Java开发", [("候选人.pdf", content)])
        candidate = service.list_candidates(job_name="深圳Java开发")[0]
        original_name = candidate["name"]
        updated = service.update_candidate(candidate["id"], {"候选人姓名": "人工姓名", "review_status": "已通过"})
        assert updated["manual_locked"] is True
        assert updated["name"] == "人工姓名"
        revisions = service.candidate_revisions(candidate["id"])
        assert revisions
        restored = service.restore_revision(candidate["id"], revisions[0]["id"])
        assert restored["name"] == original_name


def test_excel_import_conflict_prefers_newer_ui_version() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        content = _make_pdf(root / "excel.pdf", "Java Spring Boot MySQL Redis Linux project " * 5)
        service.import_pdf_bytes("深圳Java开发", [("Excel候选人.pdf", content)])
        candidate = service.list_candidates(job_name="深圳Java开发")[0]
        candidate = service.update_candidate(candidate["id"], {"候选人姓名": "界面版本"})

        headers = ("岗位", "候选人姓名", "筛选结论", "简历文件", "简历唯一标识")
        values = (candidate["job_name"], "Excel版本", candidate["conclusion"], candidate["current_file"], candidate["resume_hash"])

        class FakeWorksheet:
            sheet_state = "visible"
            title = "深圳Java开发"

            def iter_rows(self, values_only: bool = True):
                return iter([headers, values])

        class FakeWorkbook:
            worksheets = [FakeWorksheet()]

            def close(self):
                return None

        excel_path = root / "manual.xlsx"
        excel_path.write_bytes(b"mocked workbook")
        os.utime(excel_path, (1_600_000_000, 1_600_000_000))
        with patch("openpyxl.load_workbook", return_value=FakeWorkbook()):
            conflict = service.import_excel_manual_changes(excel_path)
        assert conflict["conflicts"] == 1
        assert service.get_candidate(candidate["id"])["name"] == "界面版本"

        os.utime(excel_path, (4_000_000_000, 4_000_000_000))
        with patch("openpyxl.load_workbook", return_value=FakeWorkbook()):
            applied = service.import_excel_manual_changes(excel_path)
        assert applied["applied"] == 1
        assert service.get_candidate(candidate["id"])["name"] == "Excel版本"


def test_candidate_permanent_delete_cleans_local_data_and_keeps_anonymous_audit() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        first = _make_pdf(root / "delete-first.pdf", "Java Spring Boot MySQL Redis Linux project " * 5)
        second = _make_pdf(root / "delete-second.pdf", "Java Spring Boot Docker Git delivery project " * 5)
        batch = service.import_pdf_bytes(
            "深圳Java开发",
            [("待删除甲.pdf", first), ("待删除乙.pdf", second)],
        )
        candidates = service.list_candidates(job_name="深圳Java开发")
        candidate_ids = [candidate["id"] for candidate in candidates]
        service.update_candidate(candidate_ids[0], {"候选人姓名": "删除测试姓名", "review_status": "已驳回"})
        candidates = [service.get_candidate(candidate_id) for candidate_id in candidate_ids]
        managed_paths = {
            Path(value)
            for candidate in candidates
            if candidate
            for value in (candidate["current_file"], candidate["source_file"])
        }
        hashes = [candidate["resume_hash"] for candidate in candidates if candidate]

        preview = service.preview_candidate_deletion(candidate_ids)
        assert preview["found"] == 2
        assert preview["managed_files"] == 4
        assert preview["external_messages_remaining"] == 0
        with pytest.raises(PermissionError, match="确认"):
            service.delete_candidates(candidate_ids)

        result = service.delete_candidates(candidate_ids, confirmed=True)
        assert result["deleted"] == 2
        assert result["deleted_files"] == 4
        assert result["cleanup_pending"] is False
        assert all(not path.exists() for path in managed_paths)
        assert service.list_candidates(job_name="深圳Java开发") == []
        assert service.db.query_one(
            "SELECT COUNT(*) AS count FROM candidate_revisions WHERE candidate_id IN (?, ?)", candidate_ids
        )["count"] == 0
        assert service.db.query_one(
            "SELECT COUNT(*) AS count FROM files WHERE candidate_id IN (?, ?)", candidate_ids
        )["count"] == 0
        batch_items = service.db.query("SELECT * FROM batch_items WHERE batch_id=?", (batch["id"],))
        assert len(batch_items) == 2
        assert all(item["candidate_id"] is None for item in batch_items)
        assert all(item["file_name"] == "已删除候选人文件" for item in batch_items)
        assert all(not item["stored_path"] and not item["sha256"] and not item["error"] for item in batch_items)
        assert service.db.query_one(
            "SELECT COUNT(*) AS count FROM audit_events WHERE entity_type='candidate' AND entity_id IN (?, ?)",
            candidate_ids,
        )["count"] == 0
        deletion_audit = service.db.query_one(
            "SELECT * FROM audit_events WHERE entity_type='candidate_deletion' ORDER BY created_at DESC LIMIT 1"
        )
        assert deletion_audit
        serialized_audit = json.dumps(deletion_audit, ensure_ascii=False)
        assert "删除测试姓名" not in serialized_audit
        assert "待删除甲.pdf" not in serialized_audit
        assert all(value not in serialized_audit for value in hashes)
        assert all(str(path) not in serialized_audit for path in managed_paths)

        repeated = service.delete_candidates(candidate_ids, confirmed=True)
        assert repeated["already_deleted"] is True
        assert repeated["deleted"] == 0


def test_pushed_candidate_delete_requires_external_ack_and_never_sends_again() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        content = _make_pdf(root / "pushed-delete.pdf", "Java Spring Boot MySQL Redis Linux project " * 5)
        service.import_pdf_bytes("深圳Java开发", [("已推送待删除.pdf", content)])
        candidate = service.list_candidates(job_name="深圳Java开发")[0]
        candidate = service.update_candidate(
            candidate["id"],
            {
                "筛选结论": "推荐",
                "review_status": "已通过",
                "群推荐语": "推荐候选人，具备 Java 项目经验和数据库能力。",
            },
        )
        with (
            patch.object(service.credentials, "get", return_value="https://example.invalid/fake-webhook"),
            patch("v2.service.upload_pdf_to_wecom", return_value={"media_id": "media-delete", "file_name": "已推送待删除.pdf"}),
            patch("v2.service.send_markdown_to_wecom", return_value={"errcode": 0}),
            patch("v2.service.send_file_media_to_wecom", return_value={"errcode": 0}),
        ):
            pushed = service.push_candidate(candidate["id"], confirmed=True)
        assert pushed["status"] == "成功"
        assert service.preview_candidate_deletion([candidate["id"]])["external_messages_remaining"] == 1
        with pytest.raises(PermissionError, match="无法撤回"):
            service.delete_candidates([candidate["id"]], confirmed=True)

        with (
            patch("v2.service.upload_pdf_to_wecom") as upload,
            patch("v2.service.send_markdown_to_wecom") as send_text,
            patch("v2.service.send_file_media_to_wecom") as send_file,
        ):
            result = service.delete_candidates(
                [candidate["id"]],
                confirmed=True,
                acknowledge_external=True,
            )
        assert result["deleted"] == 1
        assert result["external_messages_remaining"] == 1
        upload.assert_not_called()
        send_text.assert_not_called()
        send_file.assert_not_called()
        assert service.db.query_one("SELECT 1 FROM push_attempts WHERE candidate_id=?", (candidate["id"],)) is None
        assert service.db.query_one(
            "SELECT 1 FROM legacy_status_records WHERE job_name=? AND resume_hash=?",
            (candidate["job_name"], candidate["resume_hash"]),
        ) is None
        assert service.db.query_one(
            "SELECT 1 FROM recommendation_events WHERE job_name=? AND resume_hash=?",
            (candidate["job_name"], candidate["resume_hash"]),
        ) is None


def test_candidate_delete_retains_shared_pdf_and_blocks_running_batch() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        job_names = [job["name"] for job in service.list_jobs()]
        first_job, second_job = job_names[:2]
        first_content = _make_pdf(root / "shared-first.pdf", "Java Python SQL delivery project " * 6)
        second_content = _make_pdf(root / "shared-second.pdf", "Testing API SQL delivery project " * 6)
        first_batch = service.import_pdf_bytes(first_job, [("共享甲.pdf", first_content)])
        service.import_pdf_bytes(second_job, [("共享乙.pdf", second_content)])
        first_candidate = service.list_candidates(job_name=first_job)[0]
        second_candidate = service.list_candidates(job_name=second_job)[0]
        shared_path = Path(first_candidate["current_file"])
        with service.db.transaction() as connection:
            connection.execute(
                "UPDATE candidates SET current_file=? WHERE id=?",
                (str(shared_path), second_candidate["id"]),
            )
            connection.execute(
                "UPDATE files SET current_path=?, sha256=?, size=? WHERE candidate_id=?",
                (str(shared_path), first_candidate["resume_hash"], shared_path.stat().st_size, second_candidate["id"]),
            )

        service.db.execute("UPDATE batches SET status='运行中' WHERE id=?", (first_batch["id"],))
        with pytest.raises(PermissionError, match="运行中批次"):
            service.delete_candidates([first_candidate["id"]], confirmed=True)
        assert shared_path.exists()
        assert service.get_candidate(first_candidate["id"])

        service.db.execute("UPDATE batches SET status='已完成' WHERE id=?", (first_batch["id"],))
        preview = service.preview_candidate_deletion([first_candidate["id"]])
        assert preview["shared_files_retained"] == 1
        result = service.delete_candidates([first_candidate["id"]], confirmed=True)
        assert result["shared_files_retained"] == 1
        assert shared_path.exists()
        remaining = service.get_candidate(second_candidate["id"])
        assert remaining and Path(remaining["current_file"]).is_file()


def test_candidate_delete_restores_staged_files_when_database_transaction_fails() -> None:
    with TemporaryDirectory() as directory:
        root = _temporary_project(Path(directory))
        service = HRV2Service(root)
        _enable_mock_ai_screening(service)
        content = _make_pdf(root / "restore-delete.pdf", "Java Spring Boot MySQL project " * 6)
        service.import_pdf_bytes("深圳Java开发", [("事务恢复.pdf", content)])
        candidate = service.list_candidates(job_name="深圳Java开发")[0]
        paths = [Path(candidate["current_file"]), Path(candidate["source_file"])]

        with patch.object(service.db, "transaction", side_effect=RuntimeError("模拟删除事务失败")):
            with pytest.raises(RuntimeError, match="模拟删除事务失败"):
                service.delete_candidates([candidate["id"]], confirmed=True)

        assert service.get_candidate(candidate["id"])
        assert all(path.is_file() for path in paths)
