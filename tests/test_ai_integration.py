from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest
import fitz

from v2.ai_client import AIClientError, AIResponse, OpenAICompatibleClient, normalize_base_url
from v2.ai_evaluator import profile_to_natural_language
from v2.ai_prompts import PROFILE_CONVERSATION_PROMPT_VERSION, PROFILE_PROMPT_VERSION
from v2.ai_redaction import RedactionError, redact_resume_text
from v2.ai_validation import (
    AIValidationError,
    sanitize_job_material,
    validate_evaluation,
    validate_job_profile,
    validate_profile_conversation_output,
)
from v2.database import Database
from v2.service import HRV2Service


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def sample_profile() -> dict:
    return {
        "job_summary": "负责接口测试与客户交付",
        "evaluation_principles": "依据可验证的项目职责、成果和复杂度综合判断",
        "decision_guidance": {
            "推荐": "能够独立承担主要工作并具有明确成果证据",
            "备选": "部分能力可用但仍有关键事实需要核实",
            "不推荐": "现有证据显示与岗位主要工作明显不匹配",
        },
        "dimensions": [
            {
                "id": "testing",
                "name": "测试能力",
                "definition": "能够设计和执行接口测试",
                "weight": 50,
                "core": True,
                "anchors": {str(score): f"测试能力锚点{score}" for score in range(6)},
            },
            {
                "id": "delivery",
                "name": "交付能力",
                "definition": "能够推进客户项目交付",
                "weight": 30,
                "core": True,
                "anchors": {str(score): f"交付能力锚点{score}" for score in range(6)},
            },
            {
                "id": "automation",
                "name": "自动化能力",
                "definition": "能够使用工具提升测试效率",
                "weight": 20,
                "core": False,
                "anchors": {str(score): f"自动化能力锚点{score}" for score in range(6)},
            },
        ],
    }


def temporary_project(root: Path) -> Path:
    (root / "00_岗位手册").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "config.yaml", root / "config.yaml")
    shutil.copy2(
        PROJECT_ROOT / "00_岗位手册" / "【工作手册】兼职招聘.xlsx",
        root / "00_岗位手册" / "【工作手册】兼职招聘.xlsx",
    )
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.real.json", root / "config" / "job_groups.real.json")
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.test.json", root / "config" / "job_groups.test.json")
    return root


def make_pdf(path: Path, text: str) -> bytes:
    document = fitz.open()
    page = document.new_page()
    page.insert_textbox(fitz.Rect(60, 60, 540, 760), text, fontsize=10)
    document.save(path)
    document.close()
    return path.read_bytes()


def test_redaction_removes_identity_gender_age_and_keeps_education() -> None:
    raw = """张三
性别：男 年龄：28
电话：13812345678 邮箱：zhangsan@example.com
教育背景
2015-2019 某某大学 本科
工作经历
在测试项目中设计接口自动化框架并推动客户验收。
期望薪资：20K
项目经历
负责支付系统压测与故障复盘。"""
    redacted = redact_resume_text(raw, {"name": "张三", "school": "某某大学", "education": "本科"})
    assert "张三" not in redacted.text
    assert "13812345678" not in redacted.text
    assert "zhangsan@example.com" not in redacted.text
    assert "性别" not in redacted.text
    assert "年龄" not in redacted.text
    assert "某某大学" in redacted.text
    assert "本科" in redacted.text
    assert "教育背景" in redacted.text
    assert "接口自动化框架" in redacted.text
    assert "支付系统压测" in redacted.text
    assert all(line.startswith("L") for line in redacted.text.splitlines())


def test_redaction_blocks_oversize_and_profile_forbidden_factors() -> None:
    with pytest.raises(RedactionError) as error:
        redact_resume_text("项目经验：接口测试和自动化。\n" * 100, max_chars=100)
    assert error.value.code == "input_too_long"
    profile = sample_profile()
    profile["dimensions"][0]["definition"] = "要求年龄30岁以下"
    with pytest.raises(AIValidationError) as forbidden:
        validate_job_profile(profile)
    assert forbidden.value.code == "forbidden_factor"
    profile["dimensions"][0]["definition"] = "要求本科及以上，可结合毕业院校评估"
    assert "本科" in validate_job_profile(profile)["dimensions"][0]["definition"]


def test_profile_dimensions_are_ai_driven_and_common_deepseek_envelopes_are_accepted() -> None:
    one_dimension = {
        "dimensions": [
            {
                "id": "delivery",
                "name": "交付能力",
                "definition": "能够独立推动项目交付",
                "weight": 100,
                "core": True,
                "anchors": {str(score): f"交付能力锚点{score}" for score in range(6)},
            }
        ]
    }
    normalized = validate_job_profile(one_dimension)
    assert normalized["job_summary"] == ""
    assert len(normalized["dimensions"]) == 1

    many_dimensions = {
        "summary": "复杂岗位画像",
        "capabilities": [
            {
                "dimension_id": f"capability_{index}",
                "dimension_name": f"能力{index}",
                "description": f"能力定义{index}",
                "weight": 10,
                "is_core": index == 1,
                "scoring_anchors": [f"能力{index}锚点{score}" for score in range(6)],
            }
            for index in range(1, 11)
        ],
    }
    wrapped = validate_job_profile({"result": {"job_profile": many_dimensions}})
    assert wrapped["job_summary"] == "复杂岗位画像"
    assert len(wrapped["dimensions"]) == 10


def test_profile_is_rendered_as_hr_editable_natural_language() -> None:
    rendered = profile_to_natural_language(sample_profile())
    assert "岗位概述" in rendered
    assert "评估原则" in rendered
    assert "结论判断原则" in rendered
    assert "1. 测试能力（权重 50%，核心维度）" in rendered
    assert "0分：测试能力锚点0" in rendered
    assert '"dimensions"' not in rendered


def test_job_material_sanitization_keeps_capabilities_and_removes_protected_factors() -> None:
    sanitized, report = sanitize_job_material(
        {
            "display_name": "接口测试工程师",
            "jd": "负责接口测试、自动化回归；本科及以上；3年以上项目交付经验",
            "screening_requirements": "年龄30岁以下，熟悉Python和持续集成",
            "elimination_items": "仅限男性；不能独立设计测试方案",
            "bonus_items": "985院校优先；有压测平台建设经验",
            "recommendation_notes": "关注客户沟通与问题闭环",
        }
    )
    outbound = json.dumps(sanitized, ensure_ascii=False)
    assert "接口测试" in outbound
    assert "Python" in outbound
    assert "压测平台" in outbound
    assert "本科" in outbound
    assert "985院校" in outbound
    for forbidden_term in ("年龄", "男性"):
        assert forbidden_term not in outbound
    assert report["removed_count"] == 2
    assert report["removed_categories"] == ["年龄与出生信息", "性别"]

    with pytest.raises(AIValidationError) as empty:
        sanitize_job_material(
            {
                "display_name": "招聘岗位",
                "jd": "年龄30岁以下",
                "screening_requirements": "仅限男性",
            }
        )
    assert empty.value.code == "job_material_empty"


def test_evaluation_requires_exact_evidence_and_recomputes_totals() -> None:
    profile = sample_profile()
    text = "\n".join(
        [
            "L0001: 设计接口测试方案并执行自动化回归",
            "L0002: 负责客户沟通、上线验收与问题闭环",
            "L0003: 使用Python构建测试数据工具",
        ]
    )
    output = {
        "dimensions": [
            {"dimension_id": "testing", "score": 5, "status": "满足", "reason": "接口测试经验充分", "evidence": [{"line_id": "L0001", "quote": "设计接口测试方案"}]},
            {"dimension_id": "delivery", "score": 4, "status": "满足", "reason": "具备客户交付闭环", "higher_score_gap": "未说明更大规模交付成果", "evidence": [{"line_id": "L0002", "quote": "上线验收与问题闭环"}]},
            {"dimension_id": "automation", "score": 4, "status": "满足", "reason": "能够使用Python提效", "higher_score_gap": "未说明工具推广范围", "evidence": [{"line_id": "L0003", "quote": "Python构建测试数据工具"}]},
        ],
        "overall_score": 90,
        "evidence_coverage": 100,
        "conclusion": "推荐",
        "reason": "核心测试和交付能力均有充分证据",
        "recommendation_body": "具备接口测试、自动化与客户交付闭环经验",
    }
    result = validate_evaluation(output, profile, text)
    assert result.overall_score == 90
    assert result.conclusion == "推荐"
    ai_labeled = json.loads(json.dumps(output, ensure_ascii=False))
    ai_labeled["dimensions"][0]["status"] = "AI判断：高度匹配并可独立承担工作"
    ai_labeled["dimensions"][1]["status"] = "具备主要能力，仍有少量事实待核实"
    ai_labeled["dimensions"][2]["status"] = "模型认为实践表现较强"
    labeled_result = validate_evaluation(ai_labeled, profile, text)
    assert [item["status"] for item in labeled_result.result["dimensions"]] == [
        "AI判断：高度匹配并可独立承担工作",
        "具备主要能力，仍有少量事实待核实",
        "模型认为实践表现较强",
    ]
    broken = json.loads(json.dumps(output, ensure_ascii=False))
    broken["dimensions"][0]["evidence"][0]["quote"] = "不存在的经历"
    with pytest.raises(AIValidationError) as mismatch:
        validate_evaluation(broken, profile, text)
    assert mismatch.value.code == "evidence_mismatch"


def test_information_insufficient_is_not_rejected() -> None:
    profile = sample_profile()
    text = "L0001: 设计接口测试方案并执行自动化回归"
    output = {
        "dimensions": [
            {"dimension_id": "testing", "score": 5, "status": "满足", "reason": "有测试证据", "evidence": [{"line_id": "L0001", "quote": "设计接口测试方案"}]},
            {"dimension_id": "delivery", "score": None, "status": "信息不足", "reason": "未提供交付信息", "higher_score_gap": "需要补充交付职责与结果", "evidence": []},
            {"dimension_id": "automation", "score": None, "status": "信息不足", "reason": "未提供工具信息", "higher_score_gap": "需要补充工具实践", "evidence": []},
        ],
        "overall_score": 50,
        "evidence_coverage": 50,
        "conclusion": "备选",
        "reason": "核心交付信息不足，需要人工核实",
        "recommendation_body": "测试能力有证据，交付情况需要进一步确认",
    }
    result = validate_evaluation(output, profile, text)
    assert result.conclusion == "备选"


@pytest.mark.parametrize(
    ("score", "supplied_total", "conclusion"),
    [(5, 100, "不推荐"), (1, 20, "推荐")],
)
def test_ai_conclusion_is_not_overridden_by_local_thresholds(
    score: int, supplied_total: int, conclusion: str
) -> None:
    profile = {
        "evaluation_principles": "由岗位专属标准综合判断",
        "decision_guidance": {"推荐": "岗位指引", "备选": "岗位指引", "不推荐": "岗位指引"},
        "dimensions": [
            {
                "id": "delivery",
                "name": "交付",
                "definition": "交付能力",
                "weight": 100,
                "core": False,
                "anchors": {str(value): f"锚点{value}" for value in range(6)},
            }
        ],
    }
    output = {
        "dimensions": [
            {
                "dimension_id": "delivery",
                "score": score,
                "status": "满足" if score >= 4 else "不满足",
                "reason": "AI 按岗位专属原则判断",
                "higher_score_gap": "已有差距说明" if score < 5 else "",
                "follow_up_question": "",
                "evidence": [{"line_id": "L0001", "quote": "负责复杂项目交付"}],
            }
        ],
        "overall_score": supplied_total,
        "evidence_coverage": 100,
        "conclusion": conclusion,
        "decision_reason": "该结论来自岗位专属判断指引",
        "strengths": [],
        "risks": [],
        "follow_up_questions": [],
        "recommendation_body": "",
    }
    validated = validate_evaluation(output, profile, "L0001: 负责复杂项目交付")
    assert validated.overall_score == supplied_total
    assert validated.conclusion == conclusion


def test_client_rejects_insecure_url_and_never_includes_response_body_in_error() -> None:
    with pytest.raises(ValueError):
        normalize_base_url("http://example.com/v1")
    response = Mock(status_code=401)
    response.text = "secret provider diagnostic"
    session = Mock()
    session.post.return_value = response
    client = OpenAICompatibleClient(base_url="https://example.com/v1", model="test", api_key="fake", session=session)
    with pytest.raises(AIClientError) as error:
        client.complete_json(system_prompt="system", user_prompt="user", schema_name="test", schema={"type": "object"})
    assert error.value.code == "http_401"
    assert "secret provider diagnostic" not in str(error.value)


def test_schema_v5_backup_is_once_and_preserves_rows() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "data" / "test.db"
        first = Database(path, backup_dir=root / "backups")
        first.execute("CREATE TABLE rules(id INTEGER PRIMARY KEY, definition TEXT NOT NULL)")
        first.execute("INSERT INTO rules(definition) VALUES('legacy rule definition')")
        first.audit("rules", "legacy", "replace", after={"rules": ["legacy rule definition"]})
        first.execute(
            """INSERT INTO candidates(id, job_name, resume_hash, source_file, current_file, file_name,
            fields_json, conclusion, score, manual_locked, decision_source, explanation_json,
            push_status, created_at, updated_at)
            VALUES('candidate_v4', '测试岗', 'hash', 'source.pdf', 'current.pdf', 'resume.pdf', ?,
            '推荐', 88, 0, 'legacy_rule', ?, '成功', '2026-07-20', '2026-07-20')""",
            (
                json.dumps({"候选人概况": "保留", "评分明细": "旧规则评分"}, ensure_ascii=False),
                json.dumps({"rules": {"matches": ["旧规则"]}, "requires_review": False}, ensure_ascii=False),
            ),
        )
        first.execute(
            """INSERT INTO candidate_revisions(id, candidate_id, version, before_json, after_json, actor, reason, created_at)
            VALUES('revision_v4', 'candidate_v4', 1, ?, ?, 'system', '历史', '2026-07-20')""",
            (
                json.dumps({"score": 88, "rules": ["旧规则"]}, ensure_ascii=False),
                json.dumps({"score": 88, "评分明细": "旧规则评分"}, ensure_ascii=False),
            ),
        )
        first.db_count = first.query_one("SELECT COUNT(*) AS count FROM candidates")["count"]
        first.set_setting("schema_version", "4")
        migrated = Database(path, backup_dir=root / "backups")
        assert Path(migrated.migration_backup).is_file()
        assert "schema_v4_to_v5" in Path(migrated.migration_backup).name
        assert migrated.get_setting("schema_version") == "5"
        assert migrated.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rules'") is None
        assert migrated.query_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_profile_conversations'")
        assert migrated.query_one("SELECT COUNT(*) AS count FROM audit_events WHERE entity_type='rules'")["count"] == 0
        assert migrated.query_one("SELECT COUNT(*) AS count FROM candidates")["count"] == first.db_count
        candidate = migrated.query_one("SELECT * FROM candidates WHERE id='candidate_v4'")
        assert (candidate["conclusion"], candidate["score"], candidate["push_status"]) == ("推荐", 88, "成功")
        assert candidate["decision_source"] == "legacy_removed"
        assert "评分明细" not in json.loads(candidate["fields_json"])
        assert "rules" not in json.loads(candidate["explanation_json"])
        revision = migrated.query_one("SELECT * FROM candidate_revisions WHERE id='revision_v4'")
        assert "rules" not in json.loads(revision["before_json"])
        assert "评分明细" not in json.loads(revision["after_json"])
        repeated = Database(path, backup_dir=root / "backups")
        assert repeated.migration_backup == ""


def test_provider_profile_conversation_publish_without_real_network() -> None:
    with TemporaryDirectory() as directory:
        project = temporary_project(Path(directory))
        service = HRV2Service(project, project / "data" / "test.db")
        provider = service.save_ai_provider(
            {
                "name": "测试兼容接口",
                "base_url": "https://example.com/v1",
                "model": "test-model",
                "credential_ref": "TEST_AI_API_KEY",
                "response_format": "json_object",
                "enabled": True,
                "data_egress_approved": True,
            }
        )
        safe_metadata = {
            "jd": "负责接口测试、自动化和客户交付",
            "screening_requirements": "关注可验证的测试和交付经历",
            "elimination_items": "",
            "bonus_items": "自动化工具建设",
            "recommendation_notes": "只基于工作能力",
        }
        service.db.execute("UPDATE jobs SET metadata_json=? WHERE name='深圳Java开发'", (json.dumps(safe_metadata, ensure_ascii=False),))
        fake_client = Mock()
        final_profile = sample_profile()
        final_profile["job_summary"] = "人工修改后更重视教育背景与复杂项目交付"
        fake_client.complete_json.side_effect = [
            AIResponse(
                {
                    "assistant_message": "已根据岗位手册形成首版评估标准，并排除年龄和性别因素，请核对。",
                    "change_summary": ["建立测试、交付和自动化三个维度"],
                    "open_questions": ["是否需要强化大型项目经验"],
                    "profile": sample_profile(),
                },
                {"total_tokens": 123},
                25,
                "req_test",
            ),
            AIResponse(
                {
                    "assistant_message": "已理解HR最终人工修改稿并转换为正式标准。",
                    "change_summary": ["按人工修改稿强化教育背景与复杂项目交付"],
                    "open_questions": [],
                    "profile": final_profile,
                },
                {"total_tokens": 156},
                28,
                "req_final_edit",
            ),
        ]
        with patch.object(service.credentials, "get", return_value="sk-test"), patch.object(service, "_ai_client", return_value=fake_client):
            conversation = service.start_profile_conversation("深圳Java开发")
            assert conversation["last_sequence"] == 0
            assert service.start_profile_conversation("深圳Java开发")["id"] == conversation["id"]
            service.db.execute(
                "UPDATE job_profile_conversations SET prompt_version='legacy-conversation-prompt' WHERE id=?",
                (conversation["id"],),
            )
            conversation = service.send_profile_message(
                conversation["id"], "请根据岗位手册制定首版标准", expected_sequence=0
            )
            assert [item["sequence"] for item in conversation["messages"]] == [1, 2]
            assert conversation["prompt_version"] == PROFILE_CONVERSATION_PROMPT_VERSION
            with pytest.raises(RuntimeError, match="其他窗口更新"):
                service.send_profile_message(conversation["id"], "这是过期页面提交", expected_sequence=0)
            published = service.publish_conversation_profile(
                conversation["id"],
                confirmed=True,
                edited_standard_text="最终人工标准：本科及以上优先，并重点评估复杂项目交付。",
                expected_sequence=int(conversation["last_sequence"]),
            )
            assert published["status"] == "active"
            assert published["prompt_version"] == PROFILE_CONVERSATION_PROMPT_VERSION
            assert "教育背景" in published["profile"]["job_summary"]
            next_conversation = service.start_profile_conversation("深圳Java开发")
            assert next_conversation["id"] != conversation["id"]
            closed = service.close_profile_conversation(next_conversation["id"], confirmed=True)
            assert closed["status"] == "closed"
            reopened = service.start_profile_conversation("深圳Java开发")
            assert reopened["id"] not in {conversation["id"], next_conversation["id"]}
            with pytest.raises(PermissionError, match="已退役"):
                service.set_job_screening_engine("深圳Java开发", "ai", confirmed=True)
        assert provider["credential"]["configured"] is False
        assert fake_client.complete_json.call_count == 2
        final_prompt = fake_client.complete_json.call_args_list[1].kwargs["user_prompt"]
        assert "HR最终人工修订稿" in final_prompt
        assert "本科及以上优先" in final_prompt
        log_text = (project / "logs" / "hr_v2.jsonl").read_text(encoding="utf-8")
        assert "请根据岗位手册制定首版标准" not in log_text
        assert "已根据岗位手册形成首版评估标准" not in log_text
        assert "负责接口测试、自动化和客户交付" not in log_text
        assert "sk-test" not in log_text


def test_profile_generation_sanitizes_outbound_material_and_all_forbidden_stays_local() -> None:
    with TemporaryDirectory() as directory:
        project = temporary_project(Path(directory))
        service = HRV2Service(project, project / "data" / "test.db")
        service.save_ai_provider(
            {
                "name": "脱敏测试接口",
                "base_url": "https://example.com/v1",
                "model": "test-model",
                "credential_ref": "TEST_AI_SANITIZE_KEY",
                "enabled": True,
                "data_egress_approved": True,
            }
        )
        mixed_metadata = {
            "jd": "负责接口测试、自动化回归；本科及以上",
            "screening_requirements": "年龄30岁以下；具备客户交付经验",
            "elimination_items": "",
            "bonus_items": "985院校优先；建设过压测平台",
            "recommendation_notes": "只基于可验证能力",
        }
        service.db.execute(
            "UPDATE jobs SET metadata_json=? WHERE name='深圳Java开发'",
            (json.dumps(mixed_metadata, ensure_ascii=False),),
        )
        fake_client = Mock()
        fake_client.complete_json.return_value = AIResponse(sample_profile(), {}, 10, "req_sanitize")
        with patch.object(service.credentials, "get", return_value="sk-test"), patch.object(service, "_ai_client", return_value=fake_client):
            draft = service.generate_job_profile("深圳Java开发")
        outbound_prompt = fake_client.complete_json.call_args.kwargs["user_prompt"]
        assert "接口测试" in outbound_prompt
        assert "客户交付" in outbound_prompt
        assert "压测平台" in outbound_prompt
        assert "本科" in outbound_prompt
        assert "985院校" in outbound_prompt
        for forbidden_term in ("年龄", "男性"):
            assert forbidden_term not in outbound_prompt
        assert draft["material_sanitization"]["removed_count"] == 1

        all_forbidden = {
            "jd": "年龄30岁以下",
            "screening_requirements": "仅限男性",
            "elimination_items": "",
            "bonus_items": "",
            "recommendation_notes": "",
        }
        service.db.execute(
            "UPDATE jobs SET metadata_json=? WHERE name='深圳Java开发'",
            (json.dumps(all_forbidden, ensure_ascii=False),),
        )
        blocked_client = Mock()
        with patch.object(service.credentials, "get", return_value="sk-test"), patch.object(service, "_ai_client", return_value=blocked_client):
            with pytest.raises(AIValidationError) as blocked:
                service.generate_job_profile("深圳Java开发", force_refresh=True)
        assert blocked.value.code == "job_material_empty"
        blocked_client.complete_json.assert_not_called()


def test_publish_accepts_ai_defined_education_standard_without_local_business_rules() -> None:
    with TemporaryDirectory() as directory:
        project = temporary_project(Path(directory))
        service = HRV2Service(project, project / "data" / "test.db")
        service.save_ai_provider(
            {
                "name": "发布校验测试接口",
                "base_url": "https://example.com/v1",
                "model": "test-model",
                "credential_ref": "TEST_AI_PUBLISH_KEY",
                "enabled": True,
                "data_egress_approved": True,
            }
        )
        with patch.object(service.credentials, "get", return_value="sk-test"):
            conversation = service.start_profile_conversation("深圳Java开发")
        profile = sample_profile()
        profile["evaluation_principles"] = ""
        profile["decision_guidance"] = {"推荐": "", "备选": "", "不推荐": ""}
        profile["dimensions"][0]["definition"] = "根据本科及以上学历与毕业院校层级评估"
        service.db.execute(
            "UPDATE job_profile_conversations SET current_profile_json=? WHERE id=?",
            (json.dumps(profile, ensure_ascii=False), conversation["id"]),
        )
        published = service.publish_conversation_profile(conversation["id"], confirmed=True)
        assert published["status"] == "active"
        assert "本科" in published["profile"]["dimensions"][0]["definition"]


def test_profile_conversation_does_not_block_identity_words_during_discussion() -> None:
    output = {
        "assistant_message": "已确认年龄和性别不参与判断，继续讨论岗位能力标准。",
        "change_summary": ["说明不使用年龄、性别"],
        "open_questions": [],
        "profile": {
            **sample_profile(),
            "evaluation_principles": "本轮对话提及性别与年龄仅用于说明不参与评分。",
        },
    }

    validated = validate_profile_conversation_output(output)

    assert "年龄和性别不参与判断" in validated["assistant_message"]
    assert "不参与评分" in validated["profile"]["evaluation_principles"]


def test_ai_batch_persists_evidence_and_protects_manual_values() -> None:
    with TemporaryDirectory() as directory:
        project = temporary_project(Path(directory))
        service = HRV2Service(project, project / "data" / "test.db")
        provider = service.save_ai_provider(
            {
                "name": "批处理测试接口",
                "base_url": "https://example.com/v1",
                "model": "test-model",
                "credential_ref": "TEST_AI_BATCH_KEY",
                "enabled": True,
                "data_egress_approved": True,
            }
        )
        job = service.db.query_one("SELECT * FROM jobs WHERE name='深圳Java开发'")
        profile_id = "profile_test_active"
        service.db.execute(
            """INSERT INTO job_profiles(id, job_id, version, status, profile_json, source_job_version,
            provider_id, model, prompt_version, input_hash, approved_at, created_at, updated_at)
            VALUES(?, ?, 1, 'active', ?, ?, ?, ?, ?, 'test', '2026-07-20', '2026-07-20', '2026-07-20')""",
            (profile_id, job["id"], json.dumps(sample_profile(), ensure_ascii=False), job["version"], provider["id"], provider["model"], PROFILE_PROMPT_VERSION),
        )
        evaluation = {
            "dimensions": [
                {"dimension_id": "testing", "score": 5, "status": "满足", "reason": "有接口测试实践", "evidence": [{"line_id": "L0001", "quote": "Built Java Spring service"}]},
                {"dimension_id": "delivery", "score": 4, "status": "满足", "reason": "负责客户交付", "higher_score_gap": "未说明跨区域复杂交付", "evidence": [{"line_id": "L0001", "quote": "led client delivery"}]},
                {"dimension_id": "automation", "score": 4, "status": "满足", "reason": "使用自动化工具", "higher_score_gap": "未说明平台化推广效果", "evidence": [{"line_id": "L0001", "quote": "automated API testing"}]},
            ],
            "overall_score": 90,
            "evidence_coverage": 100,
            "conclusion": "推荐",
            "decision_reason": "核心能力均有原文证据",
            "strengths": ["接口测试与交付"],
            "risks": ["规模尚待核实"],
            "follow_up_questions": ["请说明项目规模"],
            "recommendation_body": "具备服务开发、接口自动化和客户交付经验",
        }
        fake_client = Mock()
        fake_client.complete_json.return_value = AIResponse(evaluation, {"total_tokens": 88}, 12, "req_batch")
        pdf = make_pdf(project / "candidate.pdf", "Built Java Spring service, led client delivery, and automated API testing in production projects.")
        with patch.object(service.credentials, "get", return_value="sk-test"), patch.object(service, "_ai_client", return_value=fake_client):
            batch = service.import_pdf_bytes("深圳Java开发", [("candidate.pdf", pdf)])
            assert batch["failed"] == 0
            candidate = service.list_candidates(job_name="深圳Java开发")[0]
            assert candidate["ai_status"] == "succeeded"
            assert candidate["decision_source"] == "ai"
            assert candidate["conclusion"] == "推荐"
            assert candidate["score"] == 90
            latest = service.get_ai_evaluation(candidate_id=candidate["id"])
            assert latest["result"]["dimensions"][0]["evidence"][0]["quote"] == "Built Java Spring service"
            service.update_candidate(candidate["id"], {"筛选结论": "备选", "岗位匹配分": 77, "群推荐语": "人工保留文案"})
            service.evaluate_candidate(candidate["id"], force_refresh=True)
        protected = service.get_candidate(candidate["id"])
        assert protected["conclusion"] == "备选"
        assert protected["score"] == 77
        assert protected["recommendation"] == "人工保留文案"
        assert protected["decision_source"] == "manual"
        assert service.db.query_one("SELECT COUNT(*) AS count FROM ai_evaluations WHERE candidate_id=?", (candidate["id"],))["count"] == 2
        log_text = (project / "logs" / "hr_v2.jsonl").read_text(encoding="utf-8")
        assert "Built Java Spring service" not in log_text
        assert "核心能力均有原文证据" not in log_text
        assert "具备服务开发、接口自动化和客户交付经验" not in log_text
        assert "sk-test" not in log_text
