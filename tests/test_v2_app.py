from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import fitz
import streamlit as st
from streamlit.testing.v1 import AppTest

from v2.ai_client import AIResponse
from v2.ai_prompts import PROFILE_CONVERSATION_PROMPT_VERSION, PROFILE_PROMPT_VERSION
from v2.security import CredentialStore
from v2.service import HRV2Service


PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_NAVIGATION = ["数据看板", "批量筛选", "候选人复核", "推送中心", "岗位与规则", "日志与回滚", "系统设置"]


def _temporary_app(root: Path) -> Path:
    (root / "00_岗位手册").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    shutil.copy2(PROJECT_ROOT / "v2_app.py", root / "v2_app.py")
    shutil.copy2(PROJECT_ROOT / "config.yaml", root / "config.yaml")
    shutil.copy2(
        PROJECT_ROOT / "00_岗位手册" / "【工作手册】兼职招聘.xlsx",
        root / "00_岗位手册" / "【工作手册】兼职招聘.xlsx",
    )
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.real.json", root / "config" / "job_groups.real.json")
    shutil.copy2(PROJECT_ROOT / "config" / "job_groups.test.json", root / "config" / "job_groups.test.json")
    return root / "v2_app.py"


def _pdf_bytes(path: Path, text: str) -> bytes:
    document = fitz.open()
    page = document.new_page()
    page.insert_textbox(fitz.Rect(60, 60, 540, 760), text, fontsize=10)
    document.save(path)
    document.close()
    return path.read_bytes()


def _button(app: AppTest, label: str):
    return next(button for button in app.button if button.label == label)


def _profile() -> dict:
    return {
        "job_summary": "测试岗位能力画像",
        "evaluation_principles": "只依据可验证项目经历判断",
        "decision_guidance": {"推荐": "能够独立交付", "备选": "需要补充核实", "不推荐": "明显不匹配"},
        "dimensions": [
            {
                "id": "delivery",
                "name": "交付能力",
                "definition": "能够独立推动项目交付",
                "weight": 100,
                "core": False,
                "anchors": {str(score): f"交付能力锚点{score}" for score in range(6)},
            }
        ],
    }


def _configure_ready_job(service: HRV2Service) -> tuple[dict, dict]:
    job = service.list_jobs(active_only=False)[0]
    provider = service.save_ai_provider(
        {
            "name": "界面测试接口",
            "base_url": "https://example.com/v1",
            "model": "test-model",
            "credential_ref": "TEST_UI_AI_KEY",
            "enabled": True,
            "data_egress_approved": True,
        }
    )
    service.db.execute(
        """INSERT INTO job_profiles(id, job_id, version, status, profile_json, source_job_version,
        provider_id, model, prompt_version, input_hash, approved_at, created_at, updated_at)
        VALUES('profile_ui_active', ?, 1, 'active', ?, ?, ?, ?, ?, 'ui-test',
        '2026-07-20', '2026-07-20', '2026-07-20')""",
        (
            job["id"], json.dumps(_profile(), ensure_ascii=False), job["version"],
            provider["id"], provider["model"], PROFILE_PROMPT_VERSION,
        ),
    )
    return job, provider


def test_navigation_upload_reset_failure_retention_and_candidate_delete() -> None:
    with TemporaryDirectory() as directory:
        st.cache_resource.clear()
        root = Path(directory)
        app_path = _temporary_app(root)
        service = HRV2Service(root)
        _configure_ready_job(service)
        content = _pdf_bytes(root / "app-test.pdf", "Java Spring Boot MySQL Redis Linux project delivery " * 5)
        app = AppTest.from_file(app_path, default_timeout=60)
        evaluation = {
            "dimensions": [{
                "dimension_id": "delivery", "score": 5, "status": "AI判断：高度匹配并可独立交付",
                "reason": "有可验证项目交付经历", "higher_score_gap": "", "follow_up_question": "",
                "evidence": [{"line_id": "L0001", "quote": "Java Spring Boot"}],
            }],
            "overall_score": 100,
            "evidence_coverage": 100,
            "conclusion": "推荐",
            "decision_reason": "项目交付能力有明确证据",
            "strengths": ["项目交付"],
            "risks": [],
            "follow_up_questions": [],
            "recommendation_body": "具备可验证项目交付经历",
        }
        fake_client = Mock()
        fake_client.complete_json.return_value = AIResponse(evaluation, {}, 1, "req-ui")

        with patch.object(CredentialStore, "get", return_value="sk-test"), patch.object(
            HRV2Service, "_ai_client", return_value=fake_client
        ):
            app.run()
            assert not list(app.exception)
            assert app.radio[0].options == EXPECTED_NAVIGATION
            app_source = app_path.read_text(encoding="utf-8")
            assert "candidate_delete_external_confirm" not in app_source
            assert "candidate_delete_form_" not in app_source
            for page_name in EXPECTED_NAVIGATION:
                app.radio[0].set_value(page_name).run()
                assert not list(app.exception), page_name

            app.radio[0].set_value("岗位与规则").run()
            assert any("岗位状态" in caption.value for caption in app.caption)

            app.radio[0].set_value("批量筛选").run()
            assert not list(app.exception)
            first_uploader_key = app.file_uploader[0].key
            app.file_uploader[0].set_value(("界面清空测试.pdf", content, "application/pdf")).run()
            _button(app, "开始批量 AI 筛选").click().run(timeout=60)
            assert not list(app.exception)
            assert app.file_uploader[0].key != first_uploader_key
            assert app.file_uploader[0].value == []
            assert any("批次" in message.value and "成功" in message.value for message in app.success)

            retained_uploader_key = app.file_uploader[0].key
            app.file_uploader[0].set_value(("整体异常保留.pdf", content, "application/pdf")).run()
            with patch.object(HRV2Service, "import_pdf_bytes", side_effect=RuntimeError("模拟整体异常")):
                _button(app, "开始批量 AI 筛选").click().run(timeout=60)
            assert not list(app.exception)
            assert app.file_uploader[0].key == retained_uploader_key
            assert [uploaded.name for uploaded in app.file_uploader[0].value] == ["整体异常保留.pdf"]
            assert any("模拟整体异常" in message.value for message in app.error)

            app.radio[0].set_value("候选人复核").run()
            assert not list(app.exception)
            selection_key = next(
                key
                for key in app.session_state.filtered_state
                if str(key).startswith("candidate_delete_selection_")
            )
            app.session_state[selection_key] = {
                "selection": {"rows": [0], "columns": [], "cells": []}
            }
            app.run()
            assert not list(app.exception)
            assert any(subheader.value == "永久删除已选候选人" for subheader in app.subheader)
            delete_confirmations = [
                checkbox
                for checkbox in app.checkbox
                if str(checkbox.key).startswith("candidate_delete_")
            ]
            assert len(delete_confirmations) == 1
            confirmation = delete_confirmations[0]
            assert "我确认永久删除上述候选人" in confirmation.label
            app.session_state[selection_key] = {
                "selection": {"rows": [0], "columns": [], "cells": []}
            }
            app.session_state[confirmation.key] = True
            app.run()
            delete_button = _button(app, "永久删除已选候选人")
            assert delete_button.disabled is False
            delete_button.click()
            app.session_state[selection_key] = {
                "selection": {"rows": [0], "columns": [], "cells": []}
            }
            app.session_state[confirmation.key] = True
            app.run(timeout=60)
            assert not list(app.exception)
            assert any("已永久删除 1 名候选人" in message.value for message in app.success)


def test_ai_standard_conversation_can_publish_without_engine_switch() -> None:
    with TemporaryDirectory() as directory:
        st.cache_resource.clear()
        root = Path(directory)
        app_path = _temporary_app(root)
        service = HRV2Service(root)
        job = service.list_jobs(active_only=False)[0]
        provider = service.save_ai_provider(
            {
                "name": "界面切换测试接口",
                "base_url": "https://example.com/v1",
                "model": "test-model",
                "credential_ref": "TEST_UI_AI_KEY",
                "enabled": True,
                "data_egress_approved": True,
            }
        )
        conversation_output = {
            "assistant_message": "已形成首版岗位评估标准，请核对后发布。",
            "change_summary": ["按岗位交付职责建立能力维度"],
            "open_questions": [],
            "profile": _profile(),
        }
        fake_client = Mock()
        fake_client.complete_json.return_value = AIResponse(conversation_output, {}, 1, "req-chat-ui")
        app = AppTest.from_file(app_path, default_timeout=60)
        with patch.object(CredentialStore, "get", return_value="sk-test"), patch.object(
            HRV2Service, "_ai_client", return_value=fake_client
        ):
            app.run()
            app.radio[0].set_value("岗位与规则").run()
            assert not list(app.exception)
            assert not [item for item in app.segmented_control if item.label == "岗位筛选引擎"]
            _button(app, "开始制定 AI 岗位标准").click().run()
            assert not list(app.exception)
            app.chat_input[0].set_value("请根据岗位手册形成首版标准").run(timeout=60)
            assert not list(app.exception)
            assert any("已形成首版岗位评估标准" in item.value for item in app.markdown)
            natural_editor = next(
                item for item in app.text_area if item.label == "岗位评估标准正文"
            )
            natural_editor.set_value(
                natural_editor.value + "\n人工修改：进一步强调本科教育背景和复杂项目落地。"
            ).run()
            confirmation = next(
                item for item in app.checkbox
                if item.label.startswith("我已核对自然语言标准")
            )
            confirmation.set_value(True).run()
            submit = _button(app, "让 AI 理解修改并发布")
            assert submit.disabled is False
            submit.click().run()
            assert not list(app.exception)
            assert fake_client.complete_json.call_count == 2
            assert "进一步强调本科教育背景" in fake_client.complete_json.call_args_list[1].kwargs["user_prompt"]
        active = service.db.query_one(
            "SELECT * FROM job_profiles WHERE job_id=? AND status='active'", (job["id"],)
        )
        assert active and active["prompt_version"] == PROFILE_CONVERSATION_PROMPT_VERSION


def test_streamlit_health_endpoint_on_temporary_project() -> None:
    with TemporaryDirectory() as directory:
        root = Path(directory)
        app_path = _temporary_app(root)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "streamlit",
                "run",
                str(app_path),
                "--server.headless=true",
                f"--server.port={port}",
                "--browser.gatherUsageStats=false",
            ],
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            deadline = time.monotonic() + 30
            response_text = ""
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/_stcore/health",
                        timeout=2,
                    ) as response:
                        response_text = response.read().decode("utf-8")
                        assert response.status == 200
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                output = process.stdout.read() if process.stdout else ""
                raise AssertionError(f"Streamlit 健康检查超时：{output[-2000:]}")
            assert response_text == "ok"
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
