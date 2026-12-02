from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from .ai_client import AIClientError, OpenAICompatibleClient, normalize_base_url
from .ai_evaluator import (
    build_ai_recommendation,
    content_hash,
    evaluation_user_prompt,
    make_cache_key,
    profile_to_natural_language,
    profile_conversation_user_prompt,
    profile_user_prompt,
)
from .ai_prompts import (
    EVALUATION_JSON_SCHEMA,
    EVALUATION_PROMPT_VERSION,
    EVALUATION_SYSTEM_PROMPT,
    PROFILE_CONVERSATION_PROMPT_VERSION,
    PROFILE_CONVERSATION_SCHEMA,
    PROFILE_CONVERSATION_SYSTEM_PROMPT,
    PROFILE_JSON_SCHEMA,
    PROFILE_PROMPT_VERSION,
    PROFILE_SYSTEM_PROMPT,
    REDACTION_VERSION,
)
from .ai_redaction import RedactionError, redact_resume_text
from .ai_validation import (
    AIValidationError,
    sanitize_job_material,
    validate_evaluation,
    validate_job_profile,
    validate_profile_conversation_output,
)
from .config import build_fallback_excel_path, load_config
from .job_rules import discover_job_catalog, load_job_rules
from .job_handbook import restore_handbook, validate_job_name, write_job_sheet
from .resume_parser import Resume, parse_resume
from .wecom import (
    load_job_group_config,
    resolve_job_group,
    send_file_media_to_wecom,
    send_markdown_to_wecom,
    upload_pdf_to_wecom,
    validate_pdf_file,
)
from .excel_writer import write_results_excel

from .database import Database, new_id, now_text
from .logging_utils import configure_logging
from .migration import (
    deterministic_candidate_id,
    file_hash,
    get_job_activation_overrides,
    initialize_project,
    JOB_ACTIVATION_OVERRIDES_SETTING,
    sync_jobs,
)
from .recommendation import compact_recommendation
from .security import CredentialStore, redact


MANUAL_FIELDS = {
    "候选人姓名",
    "筛选结论",
    "岗位匹配分",
    "候选人概况",
    "核心匹配点",
    "主要风险/待确认",
    "期望薪资",
    "群推荐语",
    "评分明细",
}
CANONICAL_CONCLUSIONS = {"推荐", "备选", "不推荐", "已推荐"}
RECOMMENDABLE = {"推荐", "已推荐"}


def _json_load(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value or ""))
    except (json.JSONDecodeError, TypeError):
        return default


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _safe_name(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).name).strip(" .")
    return clean[:180] or "resume.pdf"


def _resume_fields(resume: Resume) -> dict[str, Any]:
    data = asdict(resume)
    data["file_path"] = str(resume.file_path)
    return data


def _job_metadata(rule: Any) -> dict[str, Any]:
    return {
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


def _candidate_public(row: dict[str, Any]) -> dict[str, Any]:
    result = dict(row)
    result["fields"] = _json_load(result.pop("fields_json", "{}"), {})
    result["explanation"] = _json_load(result.pop("explanation_json", "{}"), {})
    result["manual_locked"] = bool(result.get("manual_locked"))
    return result


class HRV2Service:
    def __init__(self, project_root: str | Path | None = None, database_path: str | Path | None = None):
        self.project_root = Path(project_root or Path(__file__).resolve().parents[1])
        self.config = load_config(self.project_root)
        self.data_root = self.project_root / "data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.db = Database(
            database_path or self.data_root / "hr_assistant_v2.db",
            backup_dir=self.project_root / "backups",
        )
        self.credentials = CredentialStore()
        self.logger = configure_logging(self.project_root)
        self._job_lock = threading.RLock()
        self._profile_conversation_lock = threading.RLock()
        self._candidate_delete_lock = threading.RLock()
        self.initialization = initialize_project(self.project_root, self.db)

    # ------------------------------------------------------------------
    # Dashboard and candidates
    # ------------------------------------------------------------------

    def dashboard(self, job_name: str = "") -> dict[str, Any]:
        clauses = ["j.active=1"]
        params: list[Any] = []
        if job_name:
            clauses.append("c.job_name=?")
            params.append(job_name)
        candidate_from = "candidates c JOIN jobs j ON j.name=c.job_name"
        where = " WHERE " + " AND ".join(clauses)
        total = self.db.query_one(f"SELECT COUNT(*) AS count FROM {candidate_from}{where}", params)["count"]
        grouped = self.db.query(
            f"SELECT c.conclusion, COUNT(*) AS count FROM {candidate_from}{where} GROUP BY c.conclusion",
            params,
        )
        reviews = self.db.query(
            f"SELECT c.review_status, COUNT(*) AS count FROM {candidate_from}{where} GROUP BY c.review_status",
            params,
        )
        pushes = self.db.query(
            f"SELECT c.push_status, COUNT(*) AS count FROM {candidate_from}{where} GROUP BY c.push_status",
            params,
        )
        by_job = self.db.query(
            "SELECT c.job_name, COUNT(*) AS total, "
            "SUM(CASE WHEN c.conclusion IN ('推荐','已推荐') THEN 1 ELSE 0 END) AS recommended, "
            "SUM(CASE WHEN c.conclusion='不推荐' THEN 1 ELSE 0 END) AS rejected "
            "FROM candidates c JOIN jobs j ON j.name=c.job_name AND j.active=1 "
            "GROUP BY c.job_name ORDER BY total DESC"
        )
        batches = self.db.query(
            "SELECT b.* FROM batches b JOIN jobs j ON j.name=b.job_name AND j.active=1 "
            "ORDER BY b.created_at DESC LIMIT 20"
        )
        trends = self.db.query(
            "SELECT substr(c.created_at, 1, 10) AS day, COUNT(*) AS total, "
            "SUM(CASE WHEN c.conclusion IN ('推荐','已推荐') THEN 1 ELSE 0 END) AS recommended "
            f"FROM {candidate_from}{where} GROUP BY substr(c.created_at, 1, 10) ORDER BY day DESC LIMIT 30",
            params,
        )
        reason_counts: Counter[str] = Counter()
        reason_rows = self.db.query(
            f"SELECT c.explanation_json FROM {candidate_from}{where} AND c.conclusion='不推荐'",
            params,
        )
        for row in reason_rows:
            explanation = _json_load(row.get("explanation_json"), {})
            ai_result = ((explanation.get("ai") or {}).get("result") or {})
            reasons = [str(ai_result.get("decision_reason") or "").strip()]
            reasons.extend(str(value).strip() for value in (ai_result.get("risks") or []))
            reason_counts.update(reason for reason in reasons if reason)
        return {
            "total": int(total or 0),
            "by_conclusion": {row["conclusion"]: row["count"] for row in grouped},
            "by_review": {row["review_status"]: row["count"] for row in reviews},
            "by_push": {row["push_status"]: row["count"] for row in pushes},
            "by_job": by_job,
            "batches": batches,
            "trends": list(reversed(trends)),
            "top_reject_reasons": [
                {"reason": reason, "count": count} for reason, count in reason_counts.most_common(10)
            ],
        }

    def list_jobs(self, active_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM jobs"
        if active_only:
            sql += " WHERE active=1"
        sql += " ORDER BY name"
        rows = self.db.query(sql)
        for row in rows:
            row["metadata"] = _json_load(row.pop("metadata_json", "{}"), {})
            row["credential"] = self.credentials.status(row.get("webhook_env", ""))
            row["auto_push"] = bool(row.get("auto_push"))
        return rows

    # ------------------------------------------------------------------
    # Cloud AI configuration and job profiles
    # ------------------------------------------------------------------

    def _provider_public(self, row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["enabled"] = bool(result.get("enabled"))
        result["data_egress_approved"] = bool(result.get("data_egress_approved"))
        result["credential"] = self.credentials.status(result.get("credential_ref", ""))
        return result

    def list_ai_providers(self) -> list[dict[str, Any]]:
        return [
            self._provider_public(row)
            for row in self.db.query("SELECT * FROM ai_provider_configs ORDER BY enabled DESC, name")
        ]

    def ai_job_readiness(self, job_name: str) -> dict[str, Any]:
        """Return the authoritative prerequisites for profile generation and AI mode."""
        if not self.db.query_one("SELECT id FROM jobs WHERE name=?", (job_name,)):
            raise KeyError(f"岗位不存在：{job_name}")
        provider = self.db.query_one(
            "SELECT * FROM ai_provider_configs WHERE enabled=1 ORDER BY updated_at DESC LIMIT 1"
        )
        provider_enabled = bool(provider)
        data_egress_approved = bool(provider and provider.get("data_egress_approved"))
        api_key_configured = bool(
            provider and self.credentials.status(provider.get("credential_ref", "")).get("configured")
        )
        active_profile = bool(
            self.db.query_one(
                "SELECT 1 AS present FROM job_profiles p JOIN jobs j ON j.id=p.job_id "
                "WHERE j.name=? AND p.status='active' LIMIT 1",
                (job_name,),
            )
        )
        can_generate_profile = provider_enabled and data_egress_approved and api_key_configured
        return {
            "provider_enabled": provider_enabled,
            "data_egress_approved": data_egress_approved,
            "api_key_configured": api_key_configured,
            "active_profile": active_profile,
            "can_generate_profile": can_generate_profile,
            "can_enable_ai": can_generate_profile and active_profile,
            "model": str((provider or {}).get("model") or ""),
        }

    def save_ai_provider(self, values: dict[str, Any]) -> dict[str, Any]:
        provider_id = str(values.get("id") or "").strip()
        current = self.db.query_one("SELECT * FROM ai_provider_configs WHERE id=?", (provider_id,)) if provider_id else None
        name = str(values.get("name") or (current or {}).get("name") or "").strip()
        base_url = normalize_base_url(str(values.get("base_url") or (current or {}).get("base_url") or ""))
        model = str(values.get("model") or (current or {}).get("model") or "").strip()
        credential_ref = str(values.get("credential_ref") or (current or {}).get("credential_ref") or "").strip()
        response_format = str(values.get("response_format") or (current or {}).get("response_format") or "json_object")
        if not name or not model or not credential_ref:
            raise ValueError("供应商名称、模型和凭据引用不能为空")
        if "://" in credential_ref or any(char.isspace() for char in credential_ref):
            raise ValueError("AI 凭据引用不能包含地址或空白字符")
        if response_format not in {"json_schema", "json_object"}:
            raise ValueError("响应格式只支持 json_schema 或 json_object")
        timeout_seconds = max(5, min(int(values.get("timeout_seconds", (current or {}).get("timeout_seconds", 60))), 300))
        max_retries = max(0, min(int(values.get("max_retries", (current or {}).get("max_retries", 2))), 5))
        enabled = bool(values.get("enabled", (current or {}).get("enabled", False)))
        approved = bool(values.get("data_egress_approved", (current or {}).get("data_egress_approved", False)))
        timestamp = now_text()
        provider_id = provider_id or new_id("provider")
        after = {
            "id": provider_id,
            "name": name,
            "base_url": base_url,
            "model": model,
            "credential_ref": credential_ref,
            "response_format": response_format,
            "timeout_seconds": timeout_seconds,
            "max_retries": max_retries,
            "enabled": 1 if enabled else 0,
            "data_egress_approved": 1 if approved else 0,
            "created_at": (current or {}).get("created_at") or timestamp,
            "updated_at": timestamp,
        }
        with self.db.transaction() as connection:
            if enabled:
                connection.execute("UPDATE ai_provider_configs SET enabled=0, updated_at=? WHERE id<>?", (timestamp, provider_id))
            connection.execute(
                """INSERT INTO ai_provider_configs(id, name, base_url, model, credential_ref, response_format,
                timeout_seconds, max_retries, enabled, data_egress_approved, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, base_url=excluded.base_url,
                model=excluded.model, credential_ref=excluded.credential_ref,
                response_format=excluded.response_format, timeout_seconds=excluded.timeout_seconds,
                max_retries=excluded.max_retries, enabled=excluded.enabled,
                data_egress_approved=excluded.data_egress_approved, updated_at=excluded.updated_at""",
                tuple(after[key] for key in (
                    "id", "name", "base_url", "model", "credential_ref", "response_format",
                    "timeout_seconds", "max_retries", "enabled", "data_egress_approved", "created_at", "updated_at"
                )),
            )
            self.db.audit(
                "ai_provider",
                provider_id,
                "save",
                before=current,
                after={key: value for key, value in after.items() if key != "created_at"},
                message="AI 配置已保存，未记录 API Key",
                connection=connection,
            )
        return self._provider_public(self.db.query_one("SELECT * FROM ai_provider_configs WHERE id=?", (provider_id,)) or after)

    def save_ai_api_key(self, provider_id: str, api_key: str) -> dict[str, Any]:
        provider = self.db.query_one("SELECT * FROM ai_provider_configs WHERE id=?", (provider_id,))
        if not provider:
            raise KeyError("AI 供应商不存在")
        self.credentials.set_secret(provider["credential_ref"], api_key)
        self.db.audit(
            "ai_provider",
            provider_id,
            "credential_saved",
            after={"credential_ref": provider["credential_ref"]},
            message="AI API Key 已写入 Windows Credential Manager",
        )
        return self.credentials.status(provider["credential_ref"])

    def _get_ai_provider(self, provider_id: str = "", *, require_approved: bool = True) -> dict[str, Any]:
        if provider_id:
            provider = self.db.query_one("SELECT * FROM ai_provider_configs WHERE id=?", (provider_id,))
        else:
            provider = self.db.query_one("SELECT * FROM ai_provider_configs WHERE enabled=1 ORDER BY updated_at DESC LIMIT 1")
        if not provider or not provider.get("enabled"):
            raise PermissionError("未启用云端 AI 供应商")
        if require_approved and not provider.get("data_egress_approved"):
            raise PermissionError("尚未完成云端数据外发授权")
        if not self.credentials.get(provider["credential_ref"]):
            raise PermissionError("AI API Key 未配置")
        return provider

    def _ai_client(self, provider: dict[str, Any]) -> OpenAICompatibleClient:
        return OpenAICompatibleClient(
            base_url=provider["base_url"],
            model=provider["model"],
            api_key=self.credentials.get(provider["credential_ref"]),
            response_format=provider["response_format"],
            timeout_seconds=int(provider["timeout_seconds"]),
            max_retries=int(provider["max_retries"]),
        )

    def test_ai_connection(self, provider_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("连接测试需要明确确认")
        provider = self._get_ai_provider(provider_id, require_approved=False)
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
        }
        response = self._ai_client(provider).complete_json(
            system_prompt="这是不包含候选人信息的连接测试。只返回结构化 JSON。",
            user_prompt='请返回 {"ok": true}。',
            schema_name="connection_test",
            schema=schema,
        )
        if response.content.get("ok") is not True:
            raise ValueError("AI 连接成功但结构化响应校验失败")
        self.db.audit(
            "ai_provider",
            provider_id,
            "connection_test",
            after={"success": True, "model": provider["model"], "latency_ms": response.latency_ms},
        )
        return {"success": True, "latency_ms": response.latency_ms, "model": provider["model"]}

    def _conversation_public(self, row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["current_profile"] = _json_load(result.pop("current_profile_json", "{}"), {})
        messages = self.db.query(
            "SELECT * FROM job_profile_messages WHERE conversation_id=? ORDER BY sequence",
            (result["id"],),
        )
        for message in messages:
            message["proposal"] = _json_load(message.pop("proposal_json", "{}"), {})
            message["sanitization"] = _json_load(message.pop("sanitization_json", "{}"), {})
            message["usage"] = _json_load(message.pop("usage_json", "{}"), {})
        result["messages"] = messages
        return result

    def get_profile_conversation(
        self, conversation_id: str = "", *, job_name: str = ""
    ) -> dict[str, Any] | None:
        if conversation_id:
            row = self.db.query_one(
                "SELECT c.*, j.name AS job_name FROM job_profile_conversations c "
                "JOIN jobs j ON j.id=c.job_id WHERE c.id=?",
                (conversation_id,),
            )
        else:
            row = self.db.query_one(
                "SELECT c.*, j.name AS job_name FROM job_profile_conversations c "
                "JOIN jobs j ON j.id=c.job_id WHERE j.name=? AND c.status='open' "
                "ORDER BY c.updated_at DESC LIMIT 1",
                (job_name,),
            )
        return self._conversation_public(row) if row else None

    def start_profile_conversation(self, job_name: str) -> dict[str, Any]:
        with self._profile_conversation_lock:
            existing = self.get_profile_conversation(job_name=job_name)
            if existing:
                return existing
            provider = self._get_ai_provider()
            job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
            if not job:
                raise KeyError(f"岗位不存在：{job_name}")
            active = self.db.query_one(
                "SELECT * FROM job_profiles WHERE job_id=? AND status='active'",
                (job["id"],),
            )
            current_profile = (
                validate_job_profile(_json_load(active.get("profile_json"), {})) if active else {}
            )
            conversation_id = new_id("conversation")
            timestamp = now_text()
            with self.db.transaction() as connection:
                connection.execute(
                    """INSERT INTO job_profile_conversations(
                    id, job_id, status, base_profile_id, provider_id, model, prompt_version,
                    current_profile_json, last_sequence, published_profile_id, created_at, updated_at, closed_at)
                    VALUES(?, ?, 'open', ?, ?, ?, ?, ?, 0, '', ?, ?, '')""",
                    (
                        conversation_id,
                        job["id"],
                        (active or {}).get("id", ""),
                        provider["id"],
                        provider["model"],
                        PROFILE_CONVERSATION_PROMPT_VERSION,
                        _json_dump(current_profile),
                        timestamp,
                        timestamp,
                    ),
                )
                self.db.audit(
                    "job_profile_conversation",
                    conversation_id,
                    "started",
                    after={"job": job_name, "base_profile_id": (active or {}).get("id", "")},
                    connection=connection,
                )
            return self.get_profile_conversation(conversation_id) or {}

    def send_profile_message(
        self,
        conversation_id: str,
        message: str,
        *,
        expected_sequence: int | None = None,
        _message_limit: int = 4000,
    ) -> dict[str, Any]:
        raw_message = str(message or "").strip()
        if not raw_message:
            raise ValueError("对话内容不能为空")
        message_limit = max(1, min(int(_message_limit), 13_000))
        if len(raw_message) > message_limit:
            raise ValueError(f"本次岗位标准内容不能超过 {message_limit:,} 字")
        with self._profile_conversation_lock:
            conversation = self.get_profile_conversation(conversation_id)
            if not conversation or conversation["status"] != "open":
                raise PermissionError("岗位标准对话不存在或已经关闭")
            if expected_sequence is not None and int(expected_sequence) != int(conversation["last_sequence"]):
                raise RuntimeError("岗位标准对话已在其他窗口更新，请刷新后重试")
            sanitized, sanitization = sanitize_job_material(
                {"display_name": "岗位标准讨论", "message": raw_message},
                min_capability_chars=2,
            )
            safe_message = sanitized["message"]
            provider = self._get_ai_provider(conversation["provider_id"])
            _, job_material, handbook_sanitization = self._job_profile_material(conversation["job_name"])
            hr_sequence = int(conversation["last_sequence"]) + 1
            timestamp = now_text()
            with self.db.transaction() as connection:
                current = connection.execute(
                    "SELECT status, last_sequence FROM job_profile_conversations WHERE id=?",
                    (conversation_id,),
                ).fetchone()
                if not current or current["status"] != "open" or int(current["last_sequence"]) != hr_sequence - 1:
                    raise RuntimeError("岗位标准对话已更新，请刷新后重试")
                connection.execute(
                    """INSERT INTO job_profile_messages(id, conversation_id, sequence, role, content_text,
                    proposal_json, sanitization_json, usage_json, latency_ms, created_at)
                    VALUES(?, ?, ?, 'hr', ?, '{}', ?, '{}', 0, ?)""",
                    (
                        new_id("message"),
                        conversation_id,
                        hr_sequence,
                        safe_message,
                        _json_dump(sanitization),
                        timestamp,
                    ),
                )
                connection.execute(
                    "UPDATE job_profile_conversations SET last_sequence=?, updated_at=? WHERE id=?",
                    (hr_sequence, timestamp, conversation_id),
                )
            recent = self.db.query(
                "SELECT role, content_text FROM job_profile_messages WHERE conversation_id=? "
                "ORDER BY sequence DESC LIMIT 20",
                (conversation_id,),
            )
            recent.reverse()
            response = self._ai_client(provider).complete_json(
                system_prompt=PROFILE_CONVERSATION_SYSTEM_PROMPT,
                user_prompt=profile_conversation_user_prompt(
                    job_name=conversation["job_name"],
                    job_material=job_material,
                    current_profile=conversation.get("current_profile") or {},
                    messages=[{"role": row["role"], "content": row["content_text"]} for row in recent],
                ),
                schema_name="job_standard_conversation",
                schema=PROFILE_CONVERSATION_SCHEMA,
            )
            validated = validate_profile_conversation_output(response.content)
            assistant_sequence = hr_sequence + 1
            timestamp = now_text()
            with self.db.transaction() as connection:
                current = connection.execute(
                    "SELECT status, last_sequence FROM job_profile_conversations WHERE id=?",
                    (conversation_id,),
                ).fetchone()
                if not current or current["status"] != "open" or int(current["last_sequence"]) != hr_sequence:
                    raise RuntimeError("岗位标准对话已更新，当前 AI 回复未保存，请刷新后重试")
                connection.execute(
                    """INSERT INTO job_profile_messages(id, conversation_id, sequence, role, content_text,
                    proposal_json, sanitization_json, usage_json, latency_ms, created_at)
                    VALUES(?, ?, ?, 'assistant', ?, ?, ?, ?, ?, ?)""",
                    (
                        new_id("message"),
                        conversation_id,
                        assistant_sequence,
                        validated["assistant_message"],
                        _json_dump(validated),
                        _json_dump({"handbook": handbook_sanitization}),
                        _json_dump(response.usage),
                        response.latency_ms,
                        timestamp,
                    ),
                )
                connection.execute(
                    "UPDATE job_profile_conversations SET current_profile_json=?, last_sequence=?, "
                    "prompt_version=?, updated_at=? WHERE id=?",
                    (
                        _json_dump(validated["profile"]),
                        assistant_sequence,
                        PROFILE_CONVERSATION_PROMPT_VERSION,
                        timestamp,
                        conversation_id,
                    ),
                )
                self.db.audit(
                    "job_profile_conversation",
                    conversation_id,
                    "message_completed",
                    after={
                        "sequence": assistant_sequence,
                        "dimensions": len((validated["profile"].get("dimensions") or [])),
                        "removed_items": sanitization["removed_count"],
                    },
                    connection=connection,
                )
            self.logger.info(
                "AI 岗位标准对话完成",
                extra={
                    "job_name": conversation["job_name"],
                    "stage": "ai_profile_conversation",
                    "request_id": response.request_id,
                    "model": provider["model"],
                    "status": "succeeded",
                    "duration_ms": response.latency_ms,
                    "prompt_tokens": int(response.usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(response.usage.get("completion_tokens") or 0),
                    "total_tokens": int(response.usage.get("total_tokens") or 0),
                    "cache_hit": False,
                },
            )
            return self.get_profile_conversation(conversation_id) or {}

    def profile_natural_text(self, profile: dict[str, Any] | None) -> str:
        return profile_to_natural_language(profile)

    def close_profile_conversation(self, conversation_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("关闭岗位标准对话需要明确确认")
        timestamp = now_text()
        updated = self.db.execute(
            "UPDATE job_profile_conversations SET status='closed', closed_at=?, updated_at=? "
            "WHERE id=? AND status='open'",
            (timestamp, timestamp, conversation_id),
        )
        if not updated:
            raise PermissionError("岗位标准对话不存在或已经关闭")
        self.db.audit("job_profile_conversation", conversation_id, "closed")
        return self.get_profile_conversation(conversation_id) or {}

    def publish_conversation_profile(
        self,
        conversation_id: str,
        *,
        confirmed: bool = False,
        edited_standard_text: str = "",
        expected_sequence: int | None = None,
    ) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("发布岗位评估标准需要明确确认")
        edited_text = str(edited_standard_text or "").strip()
        if edited_text:
            if len(edited_text) > 12_000:
                raise ValueError("人工修改后的岗位标准不能超过 12,000 字")
            final_message = (
                "【HR最终人工修订稿】以下自然语言标准是本次发布的权威业务意图。"
                "请完整理解并转换为可执行的结构化岗位标准；保留HR的实质修改，"
                "仅补齐系统计算所需的维度ID、权重和0到5分锚点。\n\n"
                + edited_text
            )
            self.send_profile_message(
                conversation_id,
                final_message,
                expected_sequence=expected_sequence,
                _message_limit=13_000,
            )
        conversation = self.get_profile_conversation(conversation_id)
        if not conversation or conversation["status"] != "open":
            raise PermissionError("岗位标准对话不存在或已经关闭")
        profile = validate_job_profile(conversation.get("current_profile") or {})
        job = self.db.query_one("SELECT * FROM jobs WHERE id=?", (conversation["job_id"],))
        if not job:
            raise KeyError("岗位不存在")
        latest = self.db.query_one(
            "SELECT MAX(version) AS version FROM job_profiles WHERE job_id=?", (job["id"],)
        )
        version = int((latest or {}).get("version") or 0) + 1
        profile_id = new_id("profile")
        timestamp = now_text()
        with self.db.transaction() as connection:
            current = connection.execute(
                "SELECT status, last_sequence FROM job_profile_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if not current or current["status"] != "open" or int(current["last_sequence"]) != int(conversation["last_sequence"]):
                raise RuntimeError("岗位标准对话已更新，请刷新后重新确认发布")
            connection.execute(
                "UPDATE job_profiles SET status='archived', updated_at=? WHERE job_id=? AND status='active'",
                (timestamp, job["id"]),
            )
            connection.execute(
                """INSERT INTO job_profiles(id, job_id, version, status, profile_json, source_job_version,
                provider_id, model, prompt_version, input_hash, approved_at, created_at, updated_at)
                VALUES(?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    profile_id,
                    job["id"],
                    version,
                    _json_dump(profile),
                    int(job["version"]),
                    conversation["provider_id"],
                    conversation["model"],
                    conversation["prompt_version"],
                    content_hash(profile),
                    timestamp,
                    timestamp,
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE job_profile_conversations SET status='published', published_profile_id=?, "
                "closed_at=?, updated_at=? WHERE id=?",
                (profile_id, timestamp, timestamp, conversation_id),
            )
            self.db.audit(
                "job_profile",
                profile_id,
                "published_from_conversation",
                after={"job": job["name"], "version": version, "conversation_id": conversation_id},
                connection=connection,
            )
        return self._active_job_profile(job["name"])

    def list_job_profiles(self, job_name: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT p.* FROM job_profiles p JOIN jobs j ON j.id=p.job_id WHERE j.name=? ORDER BY p.version DESC",
            (job_name,),
        )
        for row in rows:
            row["profile"] = _json_load(row.pop("profile_json", "{}"), {})
        return rows

    def _active_job_profile(self, job_name: str) -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT p.* FROM job_profiles p JOIN jobs j ON j.id=p.job_id WHERE j.name=? AND p.status='active'",
            (job_name,),
        )
        if not row:
            raise PermissionError(f"岗位“{job_name}”没有已发布的活动画像")
        row["profile"] = validate_job_profile(_json_load(row.pop("profile_json", "{}"), {}))
        return row

    def _job_profile_material(self, job_name: str) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
        if not job:
            raise KeyError(f"岗位不存在：{job_name}")
        metadata = _json_load(job.get("metadata_json"), {})
        material = {
            "display_name": job.get("display_name") or job_name,
            "jd": metadata.get("jd", ""),
            "screening_requirements": metadata.get("screening_requirements", ""),
            "elimination_items": metadata.get("elimination_items", ""),
            "bonus_items": metadata.get("bonus_items", ""),
            "recommendation_notes": metadata.get("recommendation_notes", ""),
        }
        sanitized, report = sanitize_job_material(material)
        return job, sanitized, report

    def generate_job_profile(self, job_name: str, *, force_refresh: bool = False) -> dict[str, Any]:
        job, material, sanitization = self._job_profile_material(job_name)
        provider = self._get_ai_provider()
        input_hash = content_hash(material)
        cache_key = make_cache_key(
            task_type="job_profile",
            provider_id=provider["id"],
            model=provider["model"],
            prompt_version=PROFILE_PROMPT_VERSION,
            input_hash=input_hash,
        )
        cached = None if force_refresh else self.db.query_one("SELECT * FROM ai_call_cache WHERE cache_key=?", (cache_key,))
        if cached:
            profile = validate_job_profile(_json_load(cached["output_json"], {}))
            self.db.execute(
                "UPDATE ai_call_cache SET hit_count=hit_count+1, last_used_at=? WHERE cache_key=?",
                (now_text(), cache_key),
            )
            usage, latency_ms = _json_load(cached.get("usage_json"), {}), int(cached.get("latency_ms") or 0)
        else:
            response = self._ai_client(provider).complete_json(
                system_prompt=PROFILE_SYSTEM_PROMPT,
                user_prompt=profile_user_prompt(material["display_name"], material),
                schema_name="job_profile",
                schema=PROFILE_JSON_SCHEMA,
            )
            profile = validate_job_profile(response.content)
            usage, latency_ms = response.usage, response.latency_ms
            timestamp = now_text()
            self.db.execute(
                """INSERT INTO ai_call_cache(cache_key, task_type, provider_id, model, prompt_version,
                redaction_version, input_hash, profile_hash, output_json, validation_json, usage_json,
                latency_ms, hit_count, created_at, last_used_at)
                VALUES(?, 'job_profile', ?, ?, ?, '', ?, '', ?, ?, ?, ?, 0, ?, ?)""",
                (
                    cache_key, provider["id"], provider["model"], PROFILE_PROMPT_VERSION, input_hash,
                    _json_dump(profile), _json_dump({"valid": True}), _json_dump(usage), latency_ms,
                    timestamp, timestamp,
                ),
            )
        self.logger.info(
            "AI 岗位画像生成完成",
            extra={
                "job_name": job_name,
                "stage": "ai_job_profile",
                "request_id": "" if cached else response.request_id,
                "model": provider["model"],
                "status": "succeeded",
                "duration_ms": latency_ms,
                "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                "completion_tokens": int(usage.get("completion_tokens") or 0),
                "total_tokens": int(usage.get("total_tokens") or 0),
                "cache_hit": bool(cached),
            },
        )
        latest = self.db.query_one("SELECT MAX(version) AS version FROM job_profiles WHERE job_id=?", (job["id"],))
        version = int((latest or {}).get("version") or 0) + 1
        profile_id = new_id("profile")
        timestamp = now_text()
        with self.db.transaction() as connection:
            connection.execute(
                """INSERT INTO job_profiles(id, job_id, version, status, profile_json, source_job_version,
                provider_id, model, prompt_version, input_hash, approved_at, created_at, updated_at)
                VALUES(?, ?, ?, 'draft', ?, ?, ?, ?, ?, ?, '', ?, ?)""",
                (
                    profile_id, job["id"], version, _json_dump(profile), int(job["version"]),
                    provider["id"], provider["model"], PROFILE_PROMPT_VERSION, input_hash, timestamp, timestamp,
                ),
            )
            self.db.audit(
                "job_profile", profile_id, "generated", after={
                    "job": job_name,
                    "version": version,
                    "cache_hit": bool(cached),
                    "removed_items": sanitization["removed_count"],
                    "removed_categories": sanitization["removed_categories"],
                },
                connection=connection,
            )
        result = next(item for item in self.list_job_profiles(job_name) if item["id"] == profile_id)
        result["material_sanitization"] = sanitization
        return result

    def save_profile_draft(self, profile_id: str, profile: dict[str, Any]) -> dict[str, Any]:
        current = self.db.query_one("SELECT * FROM job_profiles WHERE id=?", (profile_id,))
        if not current:
            raise KeyError("岗位画像不存在")
        if current["status"] != "draft":
            raise PermissionError("已发布或已归档的岗位画像不可修改")
        validated = validate_job_profile(profile)
        timestamp = now_text()
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE job_profiles SET profile_json=?, updated_at=? WHERE id=?",
                (_json_dump(validated), timestamp, profile_id),
            )
            self.db.audit("job_profile", profile_id, "draft_saved", before=_json_load(current["profile_json"], {}), after=validated, connection=connection)
        row = self.db.query_one("SELECT * FROM job_profiles WHERE id=?", (profile_id,)) or current
        row["profile"] = _json_load(row.pop("profile_json", "{}"), {})
        return row

    def publish_job_profile(self, profile_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("发布岗位画像需要明确确认")
        current = self.db.query_one("SELECT * FROM job_profiles WHERE id=?", (profile_id,))
        if not current:
            raise KeyError("岗位画像不存在")
        if current["status"] != "draft":
            raise PermissionError("只有草稿画像可以发布")
        profile = validate_job_profile(_json_load(current["profile_json"], {}))
        timestamp = now_text()
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE job_profiles SET status='archived', updated_at=? WHERE job_id=? AND status='active'",
                (timestamp, current["job_id"]),
            )
            connection.execute(
                "UPDATE job_profiles SET status='active', approved_at=?, updated_at=? WHERE id=?",
                (timestamp, timestamp, profile_id),
            )
            self.db.audit(
                "job_profile", profile_id, "published", after={"version": current["version"], "dimensions": len(profile["dimensions"])},
                connection=connection,
            )
        row = self.db.query_one("SELECT * FROM job_profiles WHERE id=?", (profile_id,)) or current
        row["profile"] = _json_load(row.pop("profile_json", "{}"), {})
        return row

    def set_job_screening_engine(self, job_name: str, engine: str, *, confirmed: bool = False) -> dict[str, Any]:
        del job_name, engine, confirmed
        raise PermissionError("本地规则与筛选引擎切换已退役；系统仅使用已发布的 AI 岗位评估标准")

    def list_job_catalog(self) -> list[dict[str, Any]]:
        handbook = self.project_root / self.config["manual_path"]
        workbook_entries = discover_job_catalog(handbook, self.config.get("job_sheet_aliases"))
        overrides = get_job_activation_overrides(self.db)
        stored_jobs = {row["name"]: row for row in self.db.query("SELECT * FROM jobs ORDER BY name")}
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in workbook_entries:
            stored = stored_jobs.get(entry.job_name)
            item = asdict(entry)
            item.update(
                {
                    "system_active": bool(stored and stored.get("active")),
                    "activation_overridden": entry.job_name in overrides,
                    "configured": stored is not None,
                }
            )
            result.append(item)
            seen.add(entry.job_name)
        for job_name, stored in stored_jobs.items():
            if job_name in seen:
                continue
            result.append(
                {
                    "source_sheet": stored.get("source_sheet") or job_name,
                    "job_name": job_name,
                    "display_name": stored.get("display_name") or job_name,
                    "sheet_state": "missing",
                    "structurally_valid": False,
                    "reason": "来源 Sheet 不存在或已不再包含有效岗位结构",
                    "system_active": bool(stored.get("active")),
                    "activation_overridden": job_name in overrides,
                    "configured": True,
                }
            )
        return result

    def update_job_activation(self, job_names: Iterable[str], active: bool) -> dict[str, Any]:
        with self._job_lock:
            return self._update_job_activation(job_names, active)

    def _update_job_activation(self, job_names: Iterable[str], active: bool) -> dict[str, Any]:
        requested = list(dict.fromkeys(str(name).strip() for name in job_names if str(name).strip()))
        if not requested:
            raise ValueError("请选择至少一个岗位")
        catalog = {item["job_name"]: item for item in self.list_job_catalog()}
        stored_names = {row["name"] for row in self.db.query("SELECT name FROM jobs")}
        unknown = [name for name in requested if name not in catalog and name not in stored_names]
        if unknown:
            raise ValueError(f"岗位不存在：{'、'.join(unknown)}")
        if active:
            invalid = [
                name
                for name in requested
                if name not in catalog or not catalog[name]["structurally_valid"]
            ]
            if invalid:
                details = [f"{name}（{catalog.get(name, {}).get('reason') or '结构无效'}）" for name in invalid]
                raise ValueError(f"以下岗位不能启用：{'、'.join(details)}")

        before_overrides = get_job_activation_overrides(self.db)
        after_overrides = dict(before_overrides)
        for name in requested:
            after_overrides[name] = bool(active)
        before_state = {
            name: bool(catalog.get(name, {}).get("system_active"))
            for name in requested
        }
        after_state = {name: bool(active) for name in requested}
        active_jobs = sync_jobs(
            self.project_root,
            self.db,
            activation_overrides=after_overrides,
            activation_audit={
                "before": {"jobs": before_state, "overrides": before_overrides},
                "after": {"jobs": after_state, "overrides": after_overrides},
                "message": "启用岗位" if active else "隐藏岗位",
            },
        )
        return {
            "changed": requested,
            "active": bool(active),
            "active_jobs": active_jobs,
            "catalog": self.list_job_catalog(),
        }

    def list_candidates(
        self,
        *,
        job_name: str = "",
        conclusion: str = "",
        review_status: str = "",
        push_status: str = "",
        search: str = "",
        limit: int = 500,
        active_jobs_only: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["j.active=1"] if active_jobs_only else []
        params: list[Any] = []
        for column, value in (
            ("job_name", job_name),
            ("conclusion", conclusion),
            ("review_status", review_status),
            ("push_status", push_status),
        ):
            if value:
                clauses.append(f"c.{column}=?")
                params.append(value)
        if search:
            clauses.append("(c.name LIKE ? OR c.file_name LIKE ? OR c.job_name LIKE ?)")
            token = f"%{search}%"
            params.extend([token, token, token])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 2000)))
        source = "candidates c"
        if active_jobs_only:
            source += " JOIN jobs j ON j.name=c.job_name"
        rows = self.db.query(
            f"SELECT c.* FROM {source}{where} ORDER BY c.updated_at DESC LIMIT ?",
            params,
        )
        return [_candidate_public(row) for row in rows]

    def list_push_candidates(
        self,
        *,
        job_name: str = "",
        conclusion: str = "",
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        if conclusion and conclusion not in RECOMMENDABLE:
            raise ValueError(f"不支持的推送结论筛选：{conclusion}")
        clauses = ["j.active=1", "c.review_status=?"]
        params: list[Any] = ["已通过"]
        if conclusion:
            clauses.append("c.conclusion=?")
            params.append(conclusion)
        else:
            clauses.append("c.conclusion IN (?, ?)")
            params.extend(sorted(RECOMMENDABLE))
        if job_name:
            clauses.append("c.job_name=?")
            params.append(job_name)
        params.append(max(1, min(int(limit), 2000)))
        rows = self.db.query(
            "SELECT c.* FROM candidates c JOIN jobs j ON j.name=c.job_name WHERE "
            + " AND ".join(clauses)
            + " ORDER BY c.updated_at DESC LIMIT ?",
            params,
        )
        return [_candidate_public(row) for row in rows]

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        row = self.db.query_one("SELECT * FROM candidates WHERE id=?", (candidate_id,))
        return _candidate_public(row) if row else None

    def candidate_revisions(self, candidate_id: str) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM candidate_revisions WHERE candidate_id=? ORDER BY version DESC, created_at DESC",
            (candidate_id,),
        )
        for row in rows:
            row["before"] = _json_load(row.pop("before_json", "{}"), {})
            row["after"] = _json_load(row.pop("after_json", "{}"), {})
        return rows

    def _candidate_deletion_context(self, candidate_ids: Iterable[str]) -> dict[str, Any]:
        requested = list(dict.fromkeys(str(item).strip() for item in candidate_ids if str(item).strip()))
        if not requested:
            raise ValueError("请选择至少一名候选人")

        placeholders = ",".join("?" for _ in requested)
        rows = self.db.query(f"SELECT * FROM candidates WHERE id IN ({placeholders})", requested)
        by_id = {row["id"]: row for row in rows}
        candidates = [by_id[candidate_id] for candidate_id in requested if candidate_id in by_id]
        missing_ids = [candidate_id for candidate_id in requested if candidate_id not in by_id]
        selected_ids = {row["id"] for row in candidates}

        if not candidates:
            return {
                "requested_ids": requested,
                "missing_ids": missing_ids,
                "candidates": [],
                "external_candidate_ids": set(),
                "running_candidate_ids": set(),
                "managed_paths": [],
                "deletable_paths": [],
                "shared_paths": [],
                "unmanaged_paths": [],
                "push_attempt_ids": [],
                "tracking_identities": [],
            }

        candidate_placeholders = ",".join("?" for _ in candidates)
        file_rows = self.db.query(
            f"SELECT candidate_id, current_path FROM files WHERE candidate_id IN ({candidate_placeholders})",
            list(selected_ids),
        )
        batch_item_rows = self.db.query(
            f"SELECT candidate_id, stored_path FROM batch_items WHERE candidate_id IN ({candidate_placeholders})",
            list(selected_ids),
        )
        push_attempts = self.db.query(
            f"SELECT id, candidate_id, text_sent, pdf_sent FROM push_attempts WHERE candidate_id IN ({candidate_placeholders})",
            list(selected_ids),
        )
        running_rows = self.db.query(
            f"SELECT c.id FROM candidates c JOIN batches b ON b.id=c.batch_id "
            f"WHERE c.id IN ({candidate_placeholders}) AND b.status='运行中'",
            list(selected_ids),
        )

        external_candidate_ids = {
            row["id"] for row in candidates if row.get("push_status") in {"成功", "部分成功"}
        }
        external_candidate_ids.update(
            row["candidate_id"] for row in push_attempts if row.get("text_sent") or row.get("pdf_sent")
        )

        resumes_root = (self.data_root / "resumes").resolve()
        inbox_root = (self.data_root / "inbox").resolve()

        def normalized_path(value: Any) -> tuple[str, Path] | None:
            raw = str(value or "").strip()
            if not raw:
                return None
            path = Path(raw).resolve()
            return os.path.normcase(str(path)), path

        def is_managed(path: Path) -> bool:
            return path == resumes_root or resumes_root in path.parents or path == inbox_root or inbox_root in path.parents

        selected_path_values: list[Any] = []
        for candidate in candidates:
            selected_path_values.extend([candidate.get("current_file"), candidate.get("source_file")])
        selected_path_values.extend(row.get("current_path") for row in file_rows)
        selected_path_values.extend(row.get("stored_path") for row in batch_item_rows)

        managed_by_key: dict[str, Path] = {}
        unmanaged_by_key: dict[str, Path] = {}
        for value in selected_path_values:
            resolved = normalized_path(value)
            if not resolved:
                continue
            key, path = resolved
            if not path.is_file():
                continue
            if is_managed(path):
                managed_by_key.setdefault(key, path)
            else:
                unmanaged_by_key.setdefault(key, path)

        unselected_references: set[str] = set()
        for row in self.db.query("SELECT id, current_file, source_file FROM candidates"):
            if row["id"] in selected_ids:
                continue
            for value in (row.get("current_file"), row.get("source_file")):
                resolved = normalized_path(value)
                if resolved:
                    unselected_references.add(resolved[0])
        for row in self.db.query("SELECT candidate_id, current_path FROM files"):
            if row.get("candidate_id") in selected_ids:
                continue
            resolved = normalized_path(row.get("current_path"))
            if resolved:
                unselected_references.add(resolved[0])
        for row in self.db.query("SELECT candidate_id, stored_path FROM batch_items"):
            if row.get("candidate_id") in selected_ids:
                continue
            resolved = normalized_path(row.get("stored_path"))
            if resolved:
                unselected_references.add(resolved[0])

        shared_paths = [path for key, path in managed_by_key.items() if key in unselected_references]
        deletable_paths = [path for key, path in managed_by_key.items() if key not in unselected_references]
        identities = list(dict.fromkeys((row["job_name"], row["resume_hash"]) for row in candidates))

        return {
            "requested_ids": requested,
            "missing_ids": missing_ids,
            "candidates": candidates,
            "external_candidate_ids": external_candidate_ids,
            "running_candidate_ids": {row["id"] for row in running_rows},
            "managed_paths": list(managed_by_key.values()),
            "deletable_paths": deletable_paths,
            "shared_paths": shared_paths,
            "unmanaged_paths": list(unmanaged_by_key.values()),
            "push_attempt_ids": [row["id"] for row in push_attempts],
            "tracking_identities": identities,
        }

    def preview_candidate_deletion(self, candidate_ids: Iterable[str]) -> dict[str, Any]:
        context = self._candidate_deletion_context(candidate_ids)
        external_ids = context["external_candidate_ids"]
        return {
            "requested": len(context["requested_ids"]),
            "found": len(context["candidates"]),
            "missing_ids": context["missing_ids"],
            "candidates": [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "job_name": row["job_name"],
                    "file_name": row["file_name"],
                    "push_status": row["push_status"],
                    "external_message_remains": row["id"] in external_ids,
                }
                for row in context["candidates"]
            ],
            "managed_files": len(context["managed_paths"]),
            "deletable_files": len(context["deletable_paths"]),
            "shared_files_retained": len(context["shared_paths"]),
            "unmanaged_files_retained": len(context["unmanaged_paths"]),
            "external_messages_remaining": len(external_ids),
            "running_candidates": len(context["running_candidate_ids"]),
        }

    def delete_candidates(
        self,
        candidate_ids: Iterable[str],
        *,
        confirmed: bool = False,
        acknowledge_external: bool = False,
    ) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("必须先预览并确认永久删除")

        with self._candidate_delete_lock:
            context = self._candidate_deletion_context(candidate_ids)
            if not context["candidates"]:
                return {
                    "requested": len(context["requested_ids"]),
                    "deleted": 0,
                    "already_deleted": True,
                    "deleted_files": 0,
                    "shared_files_retained": 0,
                    "unmanaged_files_retained": 0,
                    "external_messages_remaining": 0,
                    "cleanup_pending": False,
                }
            if context["missing_ids"]:
                raise KeyError("候选人列表已变化，请刷新页面后重新选择")
            if context["running_candidate_ids"]:
                raise PermissionError("所选候选人仍属于运行中批次，请等待批次结束后再删除")
            if context["external_candidate_ids"] and not acknowledge_external:
                raise PermissionError("所选候选人存在已发送的企微文字或 PDF，必须确认外部消息无法撤回")

            operation_id = new_id("candidate_delete")
            staging_root = self.data_root / ".candidate_delete_staging"
            staging_dir = staging_root / operation_id
            moved: list[tuple[Path, Path]] = []

            try:
                if context["deletable_paths"]:
                    staging_dir.mkdir(parents=True, exist_ok=False)
                for index, original in enumerate(context["deletable_paths"], start=1):
                    staged = staging_dir / f"{index:04d}_{new_id('file')}{original.suffix.lower()}"
                    original.replace(staged)
                    moved.append((original, staged))
            except Exception as exc:
                restore_failures = 0
                for original, staged in reversed(moved):
                    try:
                        if staged.exists() and not original.exists():
                            original.parent.mkdir(parents=True, exist_ok=True)
                            staged.replace(original)
                    except OSError:
                        restore_failures += 1
                if staging_dir.exists() and not restore_failures:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                self.logger.exception(
                    "候选人删除的文件隔离失败",
                    extra={"operation_id": operation_id, "stage": "candidate_delete_stage"},
                )
                if restore_failures:
                    raise RuntimeError("PDF 隔离失败且部分文件未能自动恢复，请停止应用并检查删除暂存目录") from exc
                raise OSError("候选人 PDF 正在占用或无法移动，未删除任何数据") from exc

            selected_ids = [row["id"] for row in context["candidates"]]
            placeholders = ",".join("?" for _ in selected_ids)
            cleanup_pending = False
            try:
                with self.db.transaction() as connection:
                    audit_rows = connection.execute(
                        "SELECT id, entity_type, entity_id, before_json, after_json FROM audit_events"
                    ).fetchall()
                    audit_ids_to_delete: list[str] = []
                    selected_set = set(selected_ids)

                    def contains_selected_id(value: Any) -> bool:
                        if isinstance(value, dict):
                            return any(contains_selected_id(item) for item in value.values())
                        if isinstance(value, list):
                            return any(contains_selected_id(item) for item in value)
                        return isinstance(value, str) and value in selected_set

                    for audit_row in audit_rows:
                        if audit_row["entity_type"] == "candidate" and audit_row["entity_id"] in selected_set:
                            audit_ids_to_delete.append(audit_row["id"])
                            continue
                        before = _json_load(audit_row["before_json"], {})
                        after = _json_load(audit_row["after_json"], {})
                        if contains_selected_id(before) or contains_selected_id(after):
                            audit_ids_to_delete.append(audit_row["id"])
                    if audit_ids_to_delete:
                        audit_placeholders = ",".join("?" for _ in audit_ids_to_delete)
                        connection.execute(
                            f"DELETE FROM audit_events WHERE id IN ({audit_placeholders})",
                            audit_ids_to_delete,
                        )

                    for attempt_id in context["push_attempt_ids"]:
                        connection.execute("DELETE FROM legacy_status_records WHERE id=?", (f"status_{attempt_id}",))
                        connection.execute("DELETE FROM recommendation_events WHERE id=?", (f"event_{attempt_id}",))

                    for job_name, resume_hash in context["tracking_identities"]:
                        remaining = connection.execute(
                            "SELECT 1 FROM candidates WHERE job_name=? AND resume_hash=? "
                            f"AND id NOT IN ({placeholders}) LIMIT 1",
                            (job_name, resume_hash, *selected_ids),
                        ).fetchone()
                        if not remaining:
                            connection.execute(
                                "DELETE FROM legacy_status_records WHERE job_name=? AND resume_hash=?",
                                (job_name, resume_hash),
                            )
                            connection.execute(
                                "DELETE FROM recommendation_events WHERE job_name=? AND resume_hash=?",
                                (job_name, resume_hash),
                            )

                    connection.execute(
                        f"UPDATE batch_items SET candidate_id=NULL, file_name='已删除候选人文件', "
                        f"stored_path='', sha256='', error='' WHERE candidate_id IN ({placeholders})",
                        selected_ids,
                    )
                    deleted = connection.execute(
                        f"DELETE FROM candidates WHERE id IN ({placeholders})",
                        selected_ids,
                    ).rowcount
                    if deleted != len(selected_ids):
                        raise RuntimeError("候选人列表在删除过程中发生变化")
                    self.db.audit(
                        "candidate_deletion",
                        operation_id,
                        "permanent_delete",
                        after={
                            "operation_id": operation_id,
                            "candidate_ids": selected_ids,
                            "deleted_count": deleted,
                            "deleted_file_count": len(moved),
                            "shared_file_count": len(context["shared_paths"]),
                            "external_messages_remaining": len(context["external_candidate_ids"]),
                        },
                        message="候选人本地业务记录已删除；受管文件已进入删除清理；企业微信既有消息无法撤回",
                        connection=connection,
                    )
            except Exception:
                restore_failures = 0
                for original, staged in reversed(moved):
                    try:
                        if staged.exists() and not original.exists():
                            original.parent.mkdir(parents=True, exist_ok=True)
                            staged.replace(original)
                    except OSError:
                        restore_failures += 1
                if staging_dir.exists() and not restore_failures:
                    shutil.rmtree(staging_dir, ignore_errors=True)
                if restore_failures:
                    self.logger.exception(
                        "候选人删除事务失败且文件恢复不完整",
                        extra={"operation_id": operation_id, "stage": "candidate_delete_restore"},
                    )
                    raise RuntimeError("删除事务失败，部分 PDF 未能自动恢复，请停止应用并检查数据目录")
                raise

            if staging_dir.exists():
                try:
                    shutil.rmtree(staging_dir)
                except OSError:
                    cleanup_pending = True
                    self.logger.exception(
                        "候选人删除暂存文件清理失败",
                        extra={"operation_id": operation_id, "stage": "candidate_delete_cleanup"},
                    )
            try:
                staging_root.rmdir()
            except OSError:
                pass

            return {
                "operation_id": operation_id,
                "requested": len(context["requested_ids"]),
                "deleted": len(selected_ids),
                "already_deleted": False,
                "deleted_files": len(moved) if not cleanup_pending else 0,
                "shared_files_retained": len(context["shared_paths"]),
                "unmanaged_files_retained": len(context["unmanaged_paths"]),
                "external_messages_remaining": len(context["external_candidate_ids"]),
                "cleanup_pending": cleanup_pending,
            }

    def update_candidate(self, candidate_id: str, updates: dict[str, Any], *, reason: str = "人工复核") -> dict[str, Any]:
        current = self.get_candidate(candidate_id)
        if not current:
            raise KeyError(f"候选人不存在：{candidate_id}")
        fields = dict(current.get("fields") or {})
        allowed_columns = {
            "name",
            "conclusion",
            "score",
            "review_status",
            "recommendation",
            "push_status",
        }
        column_updates: dict[str, Any] = {}
        for key, value in updates.items():
            if key in allowed_columns:
                column_updates[key] = value
            elif key in MANUAL_FIELDS:
                fields[key] = value
        if "候选人姓名" in updates:
            column_updates["name"] = updates["候选人姓名"]
        if "筛选结论" in updates:
            column_updates["conclusion"] = updates["筛选结论"]
        if "岗位匹配分" in updates:
            column_updates["score"] = int(float(updates["岗位匹配分"] or 0))
        if "群推荐语" in updates:
            column_updates["recommendation"] = updates["群推荐语"]
        conclusion = str(column_updates.get("conclusion", current["conclusion"]))
        if conclusion not in CANONICAL_CONCLUSIONS:
            raise ValueError(f"不支持的筛选结论：{conclusion}")
        score = max(0, min(100, int(column_updates.get("score", current["score"]))))
        column_updates["score"] = score
        new_version = int(current["version"]) + 1
        timestamp = now_text()
        after = dict(current)
        after.update(column_updates)
        after["fields"] = fields
        after["manual_locked"] = True
        after["version"] = new_version
        after["updated_at"] = timestamp
        if "recommendation" in column_updates or "群推荐语" in updates:
            after["recommendation_source"] = "manual"
        if any(key in column_updates for key in ("conclusion", "score")) or any(
            key in updates for key in ("筛选结论", "岗位匹配分")
        ):
            after["decision_source"] = "manual"

        with self.db.transaction() as connection:
            connection.execute(
                """UPDATE candidates SET name=?, fields_json=?, conclusion=?, score=?, review_status=?,
                recommendation=?, recommendation_source=?, manual_locked=1, push_status=?, decision_source=?, version=?, updated_at=?
                WHERE id=?""",
                (
                    after["name"],
                    _json_dump(fields),
                    after["conclusion"],
                    after["score"],
                    after["review_status"],
                    after["recommendation"],
                    after["recommendation_source"],
                    after["push_status"],
                    after["decision_source"],
                    new_version,
                    timestamp,
                    candidate_id,
                ),
            )
            connection.execute(
                "INSERT INTO candidate_revisions(id, candidate_id, version, before_json, after_json, actor, reason, created_at) "
                "VALUES(?, ?, ?, ?, ?, 'hr', ?, ?)",
                (new_id("revision"), candidate_id, new_version, _json_dump(current), _json_dump(after), reason, timestamp),
            )
            self.db.audit(
                "candidate", candidate_id, "manual_update", before=current, after=after, message=reason, connection=connection
            )
        return self.get_candidate(candidate_id) or after

    def restore_revision(self, candidate_id: str, revision_id: str) -> dict[str, Any]:
        revision = self.db.query_one(
            "SELECT before_json FROM candidate_revisions WHERE id=? AND candidate_id=?",
            (revision_id, candidate_id),
        )
        if not revision:
            raise KeyError("未找到指定版本")
        before = _json_load(revision["before_json"], {})
        updates = {
            "name": before.get("name", "待确认"),
            "conclusion": before.get("conclusion", "备选"),
            "score": before.get("score", 0),
            "review_status": before.get("review_status", "待复核"),
            "recommendation": before.get("recommendation", ""),
            "push_status": before.get("push_status", "未推送"),
        }
        for key in MANUAL_FIELDS:
            if key in (before.get("fields") or {}):
                updates[key] = before["fields"][key]
        return self.update_candidate(candidate_id, updates, reason=f"恢复版本 {revision_id}")

    def bulk_approve(self, candidate_ids: Iterable[str]) -> dict[str, Any]:
        approved: list[str] = []
        skipped: list[str] = []
        for candidate_id in dict.fromkeys(str(item) for item in candidate_ids if str(item)):
            candidate = self.get_candidate(candidate_id)
            if not candidate or candidate["conclusion"] not in RECOMMENDABLE:
                skipped.append(candidate_id)
                continue
            self.update_candidate(candidate_id, {"review_status": "已通过"}, reason="批量人工复核通过")
            approved.append(candidate_id)
        return {"approved": approved, "skipped": skipped, "count": len(approved)}

    # ------------------------------------------------------------------
    # Screening and batches
    # ------------------------------------------------------------------

    def _run_ai_resume_evaluation(
        self,
        *,
        job_name: str,
        resume: Resume,
        job: dict[str, Any],
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        provider: dict[str, Any] = {}
        profile_row: dict[str, Any] = {}
        redacted = None
        cache_key = ""
        try:
            provider = self._get_ai_provider()
            profile_row = self._active_job_profile(job_name)
            profile = profile_row["profile"]
            redacted = redact_resume_text(resume.text, _resume_fields(resume))
            cache_key = make_cache_key(
                task_type="resume_evaluation",
                provider_id=provider["id"],
                model=provider["model"],
                prompt_version=EVALUATION_PROMPT_VERSION,
                input_hash=redacted.sha256,
                profile=profile,
            )
            cached = None if force_refresh else self.db.query_one(
                "SELECT * FROM ai_call_cache WHERE cache_key=? AND task_type='resume_evaluation'",
                (cache_key,),
            )
            if cached:
                validation = validate_evaluation(
                    _json_load(cached["output_json"], {}),
                    profile,
                    redacted.text,
                )
                self.db.execute(
                    "UPDATE ai_call_cache SET hit_count=hit_count+1, last_used_at=? WHERE cache_key=?",
                    (now_text(), cache_key),
                )
                cached_usage = _json_load(cached.get("usage_json"), {})
                self.logger.info(
                    "AI 简历评估缓存命中",
                    extra={
                        "job_name": job_name,
                        "stage": "ai_evaluation",
                        "model": provider["model"],
                        "status": "succeeded",
                        "duration_ms": int(cached.get("latency_ms") or 0),
                        "prompt_tokens": int(cached_usage.get("prompt_tokens") or 0),
                        "completion_tokens": int(cached_usage.get("completion_tokens") or 0),
                        "total_tokens": int(cached_usage.get("total_tokens") or 0),
                        "cache_hit": True,
                    },
                )
                return {
                    "status": "succeeded",
                    "result": validation.result,
                    "validation": {"valid": True},
                    "profile_id": profile_row["id"],
                    "profile_version": int(profile_row["version"]),
                    "provider_id": provider["id"],
                    "model": provider["model"],
                    "input_hash": redacted.sha256,
                    "cache_key": cache_key,
                    "usage": cached_usage,
                    "latency_ms": int(cached.get("latency_ms") or 0),
                    "cache_hit": True,
                    "redaction_version": redacted.version,
                }
            response = self._ai_client(provider).complete_json(
                system_prompt=EVALUATION_SYSTEM_PROMPT,
                user_prompt=evaluation_user_prompt(
                    job_name=job_name,
                    profile=profile,
                    redacted_resume=redacted.text,
                ),
                schema_name="resume_evaluation",
                schema=EVALUATION_JSON_SCHEMA,
            )
            validation = validate_evaluation(
                response.content,
                profile,
                redacted.text,
            )
            timestamp = now_text()
            self.db.execute(
                """INSERT INTO ai_call_cache(cache_key, task_type, provider_id, model, prompt_version,
                redaction_version, input_hash, profile_hash, output_json, validation_json, usage_json,
                latency_ms, hit_count, created_at, last_used_at)
                VALUES(?, 'resume_evaluation', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                (
                    cache_key, provider["id"], provider["model"], EVALUATION_PROMPT_VERSION,
                    redacted.version, redacted.sha256, content_hash(profile), _json_dump(validation.result),
                    _json_dump({"valid": True}), _json_dump(response.usage), response.latency_ms,
                    timestamp, timestamp,
                ),
            )
            self.logger.info(
                "AI 简历评估完成",
                extra={
                    "job_name": job_name,
                    "stage": "ai_evaluation",
                    "request_id": response.request_id,
                    "model": provider["model"],
                    "status": "succeeded",
                    "duration_ms": response.latency_ms,
                    "prompt_tokens": int(response.usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(response.usage.get("completion_tokens") or 0),
                    "total_tokens": int(response.usage.get("total_tokens") or 0),
                    "cache_hit": False,
                },
            )
            return {
                "status": "succeeded",
                "result": validation.result,
                "validation": {"valid": True},
                "profile_id": profile_row["id"],
                "profile_version": int(profile_row["version"]),
                "provider_id": provider["id"],
                "model": provider["model"],
                "input_hash": redacted.sha256,
                "cache_key": cache_key,
                "usage": response.usage,
                "latency_ms": response.latency_ms,
                "cache_hit": False,
                "redaction_version": redacted.version,
            }
        except AIValidationError as error:
            status, code, safe_message = "invalid", error.code, redact(error)
        except RedactionError as error:
            status, code, safe_message = "failed", error.code, redact(error)
        except AIClientError as error:
            status, code, safe_message = "failed", error.code, redact(error)
        except Exception as error:
            status, code, safe_message = "failed", "ai_workflow_error", redact(error)
        self.logger.warning(
            "AI 简历评估未通过：%s",
            safe_message,
            extra={"job_name": job_name, "stage": "ai_evaluation"},
        )
        return {
            "status": status,
            "result": {},
            "validation": {"valid": False, "error_code": code},
            "profile_id": profile_row.get("id", ""),
            "profile_version": int(profile_row.get("version") or 0),
            "provider_id": provider.get("id", ""),
            "model": provider.get("model", ""),
            "input_hash": redacted.sha256 if redacted else "",
            "cache_key": cache_key,
            "usage": {},
            "latency_ms": 0,
            "cache_hit": False,
            "redaction_version": redacted.version if redacted else REDACTION_VERSION,
            "error_code": code,
            "error_message": safe_message,
        }

    def _ai_screen_result(
        self,
        *,
        job_name: str,
        resume: Resume,
        job: dict[str, Any],
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        record = self._run_ai_resume_evaluation(
            job_name=job_name,
            resume=resume,
            job=job,
            force_refresh=force_refresh,
        )
        if record["status"] != "succeeded":
            row = {
                "岗位": job_name,
                "候选人姓名": resume.name,
                "候选人概况": "AI 评估未完成，需人工复核",
                "核心匹配点": "",
                "主要风险/待确认": record.get("error_message") or "AI 评估异常",
                "评分明细": "AI 评估未形成有效结果",
                "期望薪资": resume.expected_salary,
                "筛选结论": "备选",
                "判断结果": "备选",
                "岗位匹配分": "0",
                "群推荐语": "",
                "是否发群": "否",
                "是否生成群推荐语": "否",
            }
            return row, {
                "ai": {
                    "status": record["status"],
                    "error_code": record.get("error_code", ""),
                    "profile_version": record.get("profile_version", 0),
                    "model": record.get("model", ""),
                },
                "requires_review": True,
                "_ai_record": record,
            }
        result = record["result"]
        strengths = [str(value).strip() for value in (result.get("strengths") or []) if str(value).strip()]
        risks = [str(value).strip() for value in (result.get("risks") or []) if str(value).strip()]
        recommendation = (
            build_ai_recommendation(job_name, resume.name, result["conclusion"], result.get("recommendation_body", ""))
            if result["conclusion"] in {"推荐", "备选"}
            else ""
        )
        row = {
            "岗位": job_name,
            "候选人姓名": resume.name,
            "候选人概况": result["decision_reason"],
            "核心匹配点": "；".join(strengths[:4]) or "无",
            "主要风险/待确认": "；".join(risks[:4]) or "无",
            "评分明细": "；".join(
                f"{item['dimension_id']}：{'信息不足' if item['score'] is None else str(item['score']) + '/5'}，"
                f"理由：{item['reason']}，锚点：{item.get('anchor_text') or '无'}，"
                f"差距：{item.get('higher_score_gap') or '无'}"
                for item in result["dimensions"]
            ),
            "期望薪资": resume.expected_salary,
            "筛选结论": result["conclusion"],
            "判断结果": result["conclusion"],
            "岗位匹配分": str(result["overall_score"]),
            "群推荐语": recommendation,
            "是否发群": "待判断" if result["conclusion"] in {"推荐", "备选"} else "否",
            "是否生成群推荐语": "是" if recommendation else "否",
        }
        explanation = {
            "ai": {
                "status": "succeeded",
                "profile_id": record["profile_id"],
                "profile_version": record["profile_version"],
                "model": record["model"],
                "cache_hit": record["cache_hit"],
                "result": result,
            },
            "requires_review": False,
            "_ai_record": record,
        }
        return row, explanation

    def _screen_resume(self, job_name: str, path: Path) -> tuple[Resume, dict[str, Any], dict[str, Any]]:
        resume = parse_resume(path)
        if len(resume.text.strip()) < 80:
            raise ValueError("PDF 可提取文本不足，可能是扫描件或文件内容异常")
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
        if not job:
            raise KeyError(f"岗位未同步：{job_name}")
        row, explanation = self._ai_screen_result(job_name=job_name, resume=resume, job=job)
        return resume, row, explanation

    def _archive_pdf(self, job_name: str, source: Path, resume_hash: str) -> Path:
        target_dir = self.data_root / "resumes" / _safe_name(job_name) / resume_hash[:2]
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / _safe_name(source.name)
        if target.exists():
            if file_hash(target) == resume_hash:
                return target
            target = target.with_name(f"{target.stem}_{resume_hash[:8]}{target.suffix}")
        shutil.copy2(source, target)
        if file_hash(target) != resume_hash:
            target.unlink(missing_ok=True)
            raise IOError("PDF 归档后哈希校验失败")
        return target

    def _insert_ai_evaluation(
        self,
        connection: Any,
        *,
        candidate_id: str,
        candidate_version: int,
        record: dict[str, Any],
    ) -> str:
        evaluation_id = new_id("evaluation")
        result = record.get("result") or {}
        connection.execute(
            """INSERT INTO ai_evaluations(id, candidate_id, candidate_version, job_profile_id,
            provider_id, model, prompt_version, redaction_version, input_hash, cache_key, status,
            overall_score, conclusion, evidence_coverage, result_json, validation_json, usage_json,
            latency_ms, error_code, error_message, cache_hit, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                evaluation_id,
                candidate_id,
                int(candidate_version),
                str(record.get("profile_id") or ""),
                str(record.get("provider_id") or ""),
                str(record.get("model") or ""),
                EVALUATION_PROMPT_VERSION,
                str(record.get("redaction_version") or REDACTION_VERSION),
                str(record.get("input_hash") or ""),
                str(record.get("cache_key") or ""),
                str(record.get("status") or "failed"),
                int(result.get("overall_score") or 0),
                str(result.get("conclusion") or ""),
                int(result.get("evidence_coverage") or 0),
                _json_dump(result),
                _json_dump(record.get("validation") or {}),
                _json_dump(record.get("usage") or {}),
                int(record.get("latency_ms") or 0),
                str(record.get("error_code") or ""),
                redact(record.get("error_message") or ""),
                1 if record.get("cache_hit") else 0,
                now_text(),
            ),
        )
        return evaluation_id

    def import_pdf_bytes(
        self,
        job_name: str,
        files: Iterable[tuple[str, bytes]],
        *,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        job = self.db.query_one("SELECT name, active FROM jobs WHERE name=?", (job_name,))
        if not job:
            raise KeyError(f"岗位未同步：{job_name}")
        if not job["active"]:
            raise PermissionError(f"岗位已隐藏，不能导入新简历：{job_name}")
        readiness = self.ai_job_readiness(job_name)
        missing = [
            label
            for label, ready in (
                ("已启用的云端供应商", readiness["provider_enabled"]),
                ("数据外发授权", readiness["data_egress_approved"]),
                ("API Key", readiness["api_key_configured"]),
                ("已发布 AI 岗位评估标准", readiness["active_profile"]),
            )
            if not ready
        ]
        if missing:
            raise PermissionError(f"岗位“{job_name}”尚未满足 AI 筛选条件：{'、'.join(missing)}")
        payloads = list(files)
        if not payloads:
            raise ValueError("请选择至少一份 PDF")
        batch_id = new_id("batch")
        timestamp = now_text()
        self.db.execute(
            "INSERT INTO batches(id, source, job_name, status, total, created_at, started_at) VALUES(?, 'ui', ?, '运行中', ?, ?, ?)",
            (batch_id, job_name, len(payloads), timestamp, timestamp),
        )
        inbox = self.data_root / "inbox" / batch_id
        inbox.mkdir(parents=True, exist_ok=True)
        counters = {"processed": 0, "succeeded": 0, "recommended": 0, "review_required": 0, "failed": 0}
        try:
            for index, (file_name, content) in enumerate(payloads, start=1):
                safe_name = _safe_name(file_name)
                item_id = new_id("batch_item")
                source = inbox / f"{index:04d}" / safe_name
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(content)
                resume_hash = hashlib.sha256(content).hexdigest()
                self.db.execute(
                    "INSERT INTO batch_items(id, batch_id, job_name, file_name, stored_path, sha256, status, attempts, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, '处理中', 1, ?, ?)",
                    (item_id, batch_id, job_name, safe_name, str(source), resume_hash, timestamp, now_text()),
                )
                self.db.execute("UPDATE batches SET current_file=? WHERE id=?", (safe_name, batch_id))
                try:
                    if Path(safe_name).suffix.lower() != ".pdf":
                        raise ValueError("V2 首版仅支持 PDF")
                    if not content.startswith(b"%PDF"):
                        raise ValueError("文件不是有效的 PDF")
                    duplicate = self.db.query_one(
                        "SELECT id, name FROM candidates WHERE job_name=? AND resume_hash=?",
                        (job_name, resume_hash),
                    )
                    if duplicate:
                        counters["succeeded"] += 1
                        self.db.execute(
                            "UPDATE batch_items SET status='重复', candidate_id=?, updated_at=? WHERE id=?",
                            (duplicate["id"], now_text(), item_id),
                        )
                        self.db.audit(
                            "batch", batch_id, "duplicate_skipped", after={"candidate_id": duplicate["id"], "file": safe_name}, batch_id=batch_id
                        )
                    else:
                        archived = self._archive_pdf(job_name, source, resume_hash)
                        candidate_id = deterministic_candidate_id(job_name, resume_hash, str(archived))
                        try:
                            resume, row, explanation = self._screen_resume(job_name, archived)
                            ai_record = explanation.pop("_ai_record", None)
                            fields = _resume_fields(resume)
                            conclusion = row["筛选结论"]
                            score = int(float(row["岗位匹配分"] or 0))
                            recommendation = row.get("群推荐语", "")
                            if conclusion == "推荐":
                                counters["recommended"] += 1
                            if explanation.get("requires_review"):
                                counters["review_required"] += 1
                                item_status = "待复核"
                            else:
                                item_status = "成功"
                        except Exception as exc:
                            ai_record = {
                                "status": "failed",
                                "result": {},
                                "validation": {"valid": False, "error_code": "resume_processing_error"},
                                "profile_id": "",
                                "profile_version": 0,
                                "provider_id": "",
                                "model": readiness.get("model", ""),
                                "input_hash": "",
                                "cache_key": "",
                                "usage": {},
                                "latency_ms": 0,
                                "cache_hit": False,
                                "redaction_version": REDACTION_VERSION,
                                "error_code": "resume_processing_error",
                                "error_message": redact(exc),
                            }
                            fields = {"file_path": str(archived), "file_name": safe_name, "parse_error": str(exc)}
                            row = {
                                "岗位": job_name,
                                "候选人姓名": Path(safe_name).stem,
                                "候选人概况": "PDF 解析结果待人工确认",
                                "核心匹配点": "",
                                "主要风险/待确认": str(exc),
                                "评分明细": "解析不足，不执行自动评分",
                                "期望薪资": "待确认",
                            }
                            explanation = {
                                "parse_error": redact(exc),
                                "ai": {
                                    "status": "failed",
                                    "error_code": "resume_processing_error",
                                    "model": readiness.get("model", ""),
                                },
                                "requires_review": True,
                            }
                            conclusion = "备选"
                            score = 0
                            recommendation = ""
                            counters["review_required"] += 1
                            item_status = "待复核"
                        ai_status = str((ai_record or {}).get("status") or "not_requested")
                        decision_source = "ai" if ai_status == "succeeded" else "none"
                        recommendation_source = "ai" if ai_status == "succeeded" else "none"
                        with self.db.transaction() as connection:
                            connection.execute(
                                """INSERT INTO candidates(id, job_name, resume_hash, source_file, current_file,
                                file_name, name, fields_json, raw_text, conclusion, legacy_conclusion, score,
                                review_status, recommendation, recommendation_source, manual_locked,
                                ai_status, decision_source, latest_ai_evaluation_id, explanation_json,
                                rule_version, batch_id, push_status, version, created_at, updated_at)
                                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, '待复核', ?, ?, 0, ?, ?, '', ?, 1, ?, '未推送', 1, ?, ?)""",
                                (
                                    candidate_id,
                                    job_name,
                                    resume_hash,
                                    str(source),
                                    str(archived),
                                    safe_name,
                                    row.get("候选人姓名", Path(safe_name).stem),
                                    _json_dump({**fields, **row}),
                                    str(fields.get("text", "")),
                                    conclusion,
                                    score,
                                    recommendation,
                                    recommendation_source,
                                    ai_status,
                                    decision_source,
                                    _json_dump(explanation),
                                    batch_id,
                                    timestamp,
                                    timestamp,
                                ),
                            )
                            if ai_record:
                                evaluation_id = self._insert_ai_evaluation(
                                    connection,
                                    candidate_id=candidate_id,
                                    candidate_version=1,
                                    record=ai_record,
                                )
                                connection.execute(
                                    "UPDATE candidates SET latest_ai_evaluation_id=? WHERE id=?",
                                    (evaluation_id, candidate_id),
                                )
                            connection.execute(
                                "INSERT INTO files(id, candidate_id, original_name, current_path, sha256, size, mime, created_at) "
                                "VALUES(?, ?, ?, ?, ?, ?, 'application/pdf', ?)",
                                (new_id("file"), candidate_id, safe_name, str(archived), resume_hash, archived.stat().st_size, timestamp),
                            )
                            self.db.audit(
                                "candidate",
                                candidate_id,
                                "screened",
                                after={"job": job_name, "conclusion": conclusion, "score": score, "decision_source": decision_source},
                                batch_id=batch_id,
                                connection=connection,
                            )
                            connection.execute(
                                "UPDATE batch_items SET status=?, candidate_id=?, error=?, updated_at=? WHERE id=?",
                                (
                                    item_status,
                                    candidate_id,
                                    str((explanation or {}).get("parse_error") or (ai_record or {}).get("error_message") or ""),
                                    now_text(),
                                    item_id,
                                ),
                            )
                        counters["succeeded"] += 1
                except Exception as exc:
                    counters["failed"] += 1
                    self.db.execute(
                        "UPDATE batch_items SET status='失败', error=?, updated_at=? WHERE id=?",
                        (redact(exc), now_text(), item_id),
                    )
                    self.logger.exception(
                        "PDF 批处理失败：%s", redact(exc), extra={"batch_id": batch_id, "job_name": job_name, "stage": "import"}
                    )
                    self.db.audit("batch", batch_id, "file_failed", after={"file": safe_name, "error": redact(exc)}, batch_id=batch_id)
                counters["processed"] = index
                self.db.execute(
                    """UPDATE batches SET processed=?, succeeded=?, recommended=?, review_required=?, failed=?, current_file=?
                    WHERE id=?""",
                    (
                        counters["processed"],
                        counters["succeeded"],
                        counters["recommended"],
                        counters["review_required"],
                        counters["failed"],
                        safe_name,
                        batch_id,
                    ),
                )
                if progress:
                    progress({"batch_id": batch_id, "total": len(payloads), **counters, "current_file": safe_name})
            status = "已完成" if counters["failed"] == 0 else "部分完成"
            self.db.execute(
                "UPDATE batches SET status=?, current_file='', finished_at=? WHERE id=?",
                (status, now_text(), batch_id),
            )
        except Exception as exc:
            self.db.execute(
                "UPDATE batches SET status='失败', error=?, finished_at=? WHERE id=?",
                (redact(exc), now_text(), batch_id),
            )
            raise
        return self.db.query_one("SELECT * FROM batches WHERE id=?", (batch_id,)) or {"id": batch_id, **counters}

    def retry_failed_batch(
        self,
        batch_id: str,
        *,
        progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        batch = self.db.query_one("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not batch:
            raise KeyError("批次不存在")
        items = self.db.query(
            "SELECT file_name, stored_path FROM batch_items WHERE batch_id=? AND status IN ('失败','待处理','处理中') ORDER BY created_at",
            (batch_id,),
        )
        payloads: list[tuple[str, bytes]] = []
        missing: list[str] = []
        for item in items:
            path = Path(item["stored_path"])
            if path.exists():
                payloads.append((item["file_name"], path.read_bytes()))
            else:
                missing.append(item["file_name"])
        if not payloads:
            detail = f"；缺失文件：{'、'.join(missing)}" if missing else ""
            raise ValueError(f"批次没有可重试的失败文件{detail}")
        result = self.import_pdf_bytes(batch["job_name"], payloads, progress=progress)
        self.db.execute("UPDATE batches SET source=? WHERE id=?", (f"retry:{batch_id}", result["id"]))
        self.db.audit(
            "batch",
            result["id"],
            "retry_failed",
            after={"source_batch": batch_id, "files": len(payloads), "missing": missing},
            batch_id=result["id"],
        )
        return result

    def rescreen_candidate(self, candidate_id: str) -> dict[str, Any]:
        return self.evaluate_candidate(candidate_id)

    def get_ai_evaluation(self, evaluation_id: str = "", *, candidate_id: str = "") -> dict[str, Any] | None:
        if evaluation_id:
            row = self.db.query_one("SELECT * FROM ai_evaluations WHERE id=?", (evaluation_id,))
        elif candidate_id:
            row = self.db.query_one(
                "SELECT * FROM ai_evaluations WHERE candidate_id=? ORDER BY created_at DESC LIMIT 1",
                (candidate_id,),
            )
        else:
            raise ValueError("请提供评估 ID 或候选人 ID")
        if not row:
            return None
        row["result"] = _json_load(row.pop("result_json", "{}"), {})
        row["validation"] = _json_load(row.pop("validation_json", "{}"), {})
        row["usage"] = _json_load(row.pop("usage_json", "{}"), {})
        row["cache_hit"] = bool(row.get("cache_hit"))
        return row

    def evaluate_candidate(self, candidate_id: str, *, force_refresh: bool = False) -> dict[str, Any]:
        current = self.get_candidate(candidate_id)
        if not current:
            raise KeyError("候选人不存在")
        path = Path(current["current_file"])
        if not path.is_file():
            raise FileNotFoundError(path)
        resume = parse_resume(path)
        if len(resume.text.strip()) < 80:
            raise ValueError("PDF 可提取文本不足，不能发送云端评估")
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (current["job_name"],))
        if not job:
            raise KeyError(f"岗位不存在：{current['job_name']}")
        row, explanation = self._ai_screen_result(
            job_name=current["job_name"],
            resume=resume,
            job=job,
            force_refresh=force_refresh,
        )
        record = explanation.pop("_ai_record")
        protected = bool(current["manual_locked"]) or current["push_status"] in {"成功", "部分成功"}
        succeeded = record["status"] == "succeeded"
        timestamp = now_text()
        new_version = int(current["version"]) + 1
        after = dict(current)
        if succeeded and not protected:
            fields = {**_resume_fields(resume), **row}
            after.update(
                {
                    "name": row.get("候选人姓名", current["name"]),
                    "fields": fields,
                    "conclusion": row["筛选结论"],
                    "score": int(row["岗位匹配分"]),
                    "recommendation": row.get("群推荐语", ""),
                    "recommendation_source": "ai",
                    "decision_source": "ai",
                }
            )
        else:
            after["fields"] = current["fields"]
        if protected and succeeded:
            explanation["ai"]["protected_conflict"] = {
                "message": "AI 最新结果已保存，但人工锁定或已推送内容保持不变",
                "current_conclusion": current["conclusion"],
                "latest_ai_conclusion": row["筛选结论"],
                "current_score": int(current["score"]),
                "latest_ai_score": int(row["岗位匹配分"]),
            }
        after["ai_status"] = record["status"]
        if not succeeded and not protected:
            after["review_status"] = "待复核"
        after["explanation"] = explanation
        after["version"] = new_version
        after["updated_at"] = timestamp
        with self.db.transaction() as connection:
            evaluation_id = self._insert_ai_evaluation(
                connection,
                candidate_id=candidate_id,
                candidate_version=new_version,
                record=record,
            )
            after["latest_ai_evaluation_id"] = evaluation_id
            connection.execute(
                """UPDATE candidates SET name=?, fields_json=?, conclusion=?, score=?, review_status=?,
                recommendation=?, recommendation_source=?, ai_status=?, decision_source=?,
                latest_ai_evaluation_id=?, explanation_json=?, version=?, updated_at=? WHERE id=?""",
                (
                    after["name"], _json_dump(after["fields"]), after["conclusion"], after["score"],
                    after["review_status"], after["recommendation"], after["recommendation_source"],
                    after["ai_status"], after.get("decision_source", current.get("decision_source", "legacy_removed")),
                    evaluation_id, _json_dump(explanation), new_version, timestamp, candidate_id,
                ),
            )
            connection.execute(
                "INSERT INTO candidate_revisions(id, candidate_id, version, before_json, after_json, actor, reason, created_at) "
                "VALUES(?, ?, ?, ?, ?, 'system_ai', 'AI 重新评估', ?)",
                (new_id("revision"), candidate_id, new_version, _json_dump(current), _json_dump(after), timestamp),
            )
            self.db.audit(
                "candidate", candidate_id, "ai_evaluated", before=current,
                after={"status": record["status"], "evaluation_id": evaluation_id, "protected": protected},
                connection=connection,
            )
        return self.get_candidate(candidate_id) or after

    def bulk_evaluate_candidates(self, candidate_ids: Iterable[str], *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("批量 AI 评估需要明确确认")
        succeeded: list[str] = []
        failed: list[dict[str, str]] = []
        for candidate_id in dict.fromkeys(str(value).strip() for value in candidate_ids if str(value).strip()):
            try:
                result = self.evaluate_candidate(candidate_id)
                if result.get("ai_status") == "succeeded":
                    succeeded.append(candidate_id)
                else:
                    failed.append({"id": candidate_id, "error": str(result.get("ai_status") or "failed")})
            except Exception as exc:
                failed.append({"id": candidate_id, "error": redact(exc)})
        self.db.audit(
            "ai_evaluation", "bulk", "completed",
            after={"requested": len(succeeded) + len(failed), "succeeded": len(succeeded), "failed": len(failed)},
        )
        return {"succeeded": succeeded, "failed": failed, "count": len(succeeded)}

    def ai_usage_stats(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT status, cache_hit, usage_json, latency_ms FROM ai_evaluations ORDER BY created_at DESC"
        )
        counts = Counter(str(row["status"]) for row in rows)
        total_tokens = 0
        for row in rows:
            total_tokens += int((_json_load(row.get("usage_json"), {}) or {}).get("total_tokens") or 0)
        return {
            "total": len(rows),
            "succeeded": counts.get("succeeded", 0),
            "invalid": counts.get("invalid", 0),
            "failed": counts.get("failed", 0),
            "cache_hits": sum(1 for row in rows if row.get("cache_hit")),
            "total_tokens": total_tokens,
            "average_latency_ms": int(sum(int(row.get("latency_ms") or 0) for row in rows) / len(rows)) if rows else 0,
        }

    def regenerate_recommendation(self, candidate_id: str) -> dict[str, Any]:
        current = self.get_candidate(candidate_id)
        if not current:
            raise KeyError("候选人不存在")
        row = dict(current.get("fields") or {})
        row.update(
            {
                "岗位": current["job_name"],
                "候选人姓名": current["name"],
                "筛选结论": current["conclusion"],
            }
        )
        recommendation = compact_recommendation(row)
        updated = self.update_candidate(candidate_id, {"recommendation": recommendation}, reason="人工触发重新生成推荐语")
        self.db.execute("UPDATE candidates SET recommendation_source='auto' WHERE id=?", (candidate_id,))
        return self.get_candidate(candidate_id) or updated

    # ------------------------------------------------------------------
    # Jobs and rules
    # ------------------------------------------------------------------

    def _restore_handbook_after_failure(self, write_result: Any, original_error: Exception) -> None:
        try:
            restore_handbook(write_result)
        except Exception as restore_error:
            self.logger.exception("岗位手册自动恢复失败")
            raise RuntimeError(
                f"岗位数据库保存失败，且手册未能自动恢复；请使用备份 {write_result.backup_path}"
            ) from restore_error
        raise original_error

    def create_job(
        self,
        values: dict[str, Any],
        activate: bool = True,
    ) -> dict[str, Any]:
        job_name = validate_job_name(values.get("job_name", values.get("name", "")))
        details = {
            key: values.get(key, "")
            for key in (
                "display_name",
                "jd",
                "headcount",
                "onboard_time",
                "job_type",
                "location",
                "salary_range",
                "screening_requirements",
                "elimination_items",
                "bonus_items",
                "recommendation_notes",
            )
        }
        aliases = self.config.get("job_sheet_aliases") or {}
        with self._job_lock:
            existing_tokens = {
                str(value).strip().casefold()
                for row in self.list_job_catalog()
                for value in (row.get("job_name"), row.get("source_sheet"))
                if str(value or "").strip()
            }
            existing_tokens.update(
                str(value).strip().casefold()
                for pair in aliases.items()
                for value in pair
                if str(value or "").strip()
            )
            existing_tokens.update(
                str(row["name"]).strip().casefold()
                for row in self.db.query("SELECT name FROM jobs")
            )
            if job_name.casefold() in existing_tokens:
                raise ValueError(f"系统岗位名已存在或与岗位别名冲突：{job_name}")
            handbook = self.project_root / self.config["manual_path"]
            write_result = write_job_sheet(
                handbook,
                self.project_root / "backups" / "job_handbook",
                source_sheet=job_name,
                values=details,
                create=True,
                active=bool(activate),
                aliases=aliases,
            )
            try:
                parsed = load_job_rules(handbook, [job_name], aliases)[job_name]
                metadata = _job_metadata(parsed)
                timestamp = now_text()
                overrides = get_job_activation_overrides(self.db)
                overrides[job_name] = bool(activate)
                with self.db.transaction() as connection:
                    if connection.execute("SELECT 1 FROM jobs WHERE name=?", (job_name,)).fetchone():
                        raise ValueError(f"系统岗位名已存在：{job_name}")
                    connection.execute(
                        """INSERT INTO jobs(name, source_sheet, display_name, active, metadata_json,
                        group_name, webhook_env, auto_push, version, updated_at)
                        VALUES(?, ?, ?, ?, ?, '', '', 0, 1, ?)""",
                        (
                            job_name,
                            job_name,
                            parsed.job_name or job_name,
                            1 if activate else 0,
                            _json_dump(metadata),
                            timestamp,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                        (JOB_ACTIVATION_OVERRIDES_SETTING, _json_dump(overrides), timestamp),
                    )
                    self.db.audit(
                        "job",
                        job_name,
                        "create",
                        after={
                            "source_sheet": job_name,
                            "display_name": parsed.job_name or job_name,
                            "active": bool(activate),
                            "metadata": metadata,
                            "ai_standard_status": "pending",
                            "auto_push": False,
                            "backup_path": str(write_result.backup_path),
                        },
                        message="页面新增岗位",
                        connection=connection,
                    )
            except Exception as exc:
                self._restore_handbook_after_failure(write_result, exc)
            created = next((item for item in self.list_jobs(active_only=False) if item["name"] == job_name), None)
            if not created:
                raise RuntimeError("岗位已写入但未能从数据库重新读取")
            return {
                "job": created,
                "ai_ready": False,
                "backup_path": str(write_result.backup_path),
            }

    def update_job_details(self, job_name: str, values: dict[str, Any]) -> dict[str, Any]:
        current = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
        if not current:
            raise KeyError(job_name)
        metadata_before = _json_load(current.get("metadata_json"), {})
        details = {
            key: values.get(key, metadata_before.get(key, ""))
            for key in (
                "display_name",
                "jd",
                "headcount",
                "onboard_time",
                "job_type",
                "location",
                "salary_range",
                "screening_requirements",
                "elimination_items",
                "bonus_items",
                "recommendation_notes",
            )
        }
        details["display_name"] = values.get("display_name", current.get("display_name", ""))
        aliases = self.config.get("job_sheet_aliases") or {}
        handbook = self.project_root / self.config["manual_path"]
        with self._job_lock:
            write_result = write_job_sheet(
                handbook,
                self.project_root / "backups" / "job_handbook",
                source_sheet=str(current.get("source_sheet") or job_name),
                values=details,
                create=False,
                aliases=aliases,
            )
            try:
                parsed = load_job_rules(handbook, [job_name], aliases)[job_name]
                metadata_after = _job_metadata(parsed)
                timestamp = now_text()
                next_version = int(current["version"]) + 1
                with self.db.transaction() as connection:
                    connection.execute(
                        "UPDATE jobs SET display_name=?, metadata_json=?, version=?, updated_at=? WHERE name=?",
                        (parsed.job_name or job_name, _json_dump(metadata_after), next_version, timestamp, job_name),
                    )
                    self.db.audit(
                        "job",
                        job_name,
                        "update_details",
                        before={
                            "display_name": current.get("display_name"),
                            "metadata": metadata_before,
                            "version": current.get("version"),
                        },
                        after={
                            "display_name": parsed.job_name or job_name,
                            "metadata": metadata_after,
                            "version": next_version,
                            "backup_path": str(write_result.backup_path),
                        },
                        message="页面修改岗位手册信息",
                        connection=connection,
                    )
            except Exception as exc:
                self._restore_handbook_after_failure(write_result, exc)
            updated = next((item for item in self.list_jobs(active_only=False) if item["name"] == job_name), None)
            if not updated:
                raise RuntimeError("岗位信息已写入但未能从数据库重新读取")
            return {"job": updated, "backup_path": str(write_result.backup_path)}

    def sync_job_handbook(self) -> list[str]:
        with self._job_lock:
            jobs = sync_jobs(self.project_root, self.db)
            self.db.audit("jobs", "all", "sync_handbook", after={"jobs": jobs})
            return jobs

    def get_rules(self, job_name: str) -> list[dict[str, Any]]:
        del job_name
        return []

    def update_job(self, job_name: str, values: dict[str, Any]) -> dict[str, Any]:
        with self._job_lock:
            return self._update_job(job_name, values)

    def _update_job(self, job_name: str, values: dict[str, Any]) -> dict[str, Any]:
        current = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
        if not current:
            raise KeyError(job_name)
        webhook_ref = str(values.get("webhook_env", current["webhook_env"])).strip()
        if "://" in webhook_ref or "webhook/send?key=" in webhook_ref.lower():
            raise ValueError("此处只能填写凭据引用，完整 Webhook 请在系统设置中保存")
        after = {
            **current,
            "group_name": str(values.get("group_name", current["group_name"])),
            "webhook_env": webhook_ref,
            "auto_push": 1 if values.get("auto_push", bool(current["auto_push"])) else 0,
            "version": int(current["version"]) + 1,
            "updated_at": now_text(),
        }
        self.db.execute(
            "UPDATE jobs SET group_name=?, webhook_env=?, auto_push=?, version=?, updated_at=? WHERE name=?",
            (
                after["group_name"], after["webhook_env"], after["auto_push"],
                after["version"], after["updated_at"], job_name,
            ),
        )
        self.db.audit("job", job_name, "update", before=current, after=after)
        return after

    def replace_rules(self, job_name: str, rules: list[dict[str, Any]]) -> dict[str, Any]:
        del job_name, rules
        raise PermissionError("本地规则已退役；请在 AI 岗位评估标准工作台中通过对话修订并发布标准")

    # ------------------------------------------------------------------
    # Excel compatibility
    # ------------------------------------------------------------------

    def _excel_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for candidate in self.list_candidates(limit=2000, active_jobs_only=False):
            fields = dict(candidate.get("fields") or {})
            row = dict(fields)
            row.update(
                {
                    "岗位": candidate["job_name"],
                    "候选人姓名": candidate["name"],
                    "筛选结论": candidate["conclusion"],
                    "岗位匹配分": str(candidate["score"]),
                    "群推荐语": candidate["recommendation"],
                    "简历文件": candidate["current_file"],
                    "_source_path": candidate["current_file"],
                    "_final_resume_path": candidate["current_file"],
                    "_resume_hash": candidate["resume_hash"],
                }
            )
            rows.append(row)
        return rows

    def _excel_tracking_rows(self) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
        status_records = [
            {
                "岗位": row["job_name"],
                "简历唯一标识": row["resume_hash"],
                "简历文件": row["file_path"],
                "候选人姓名": row["candidate_name"],
                "筛选结论": row["conclusion"],
                "最后记录日期": row["last_record_date"],
            }
            for row in self.db.query("SELECT * FROM legacy_status_records ORDER BY last_record_date, id")
        ]
        daily_events = [
            {
                "日期": row["event_date"],
                "岗位": row["job_name"],
                "简历唯一标识": row["resume_hash"],
                "简历文件": row["file_path"],
                "候选人姓名": row["candidate_name"],
                "事件类型": row["event_type"],
                "当前结论": row["current_conclusion"],
            }
            for row in self.db.query("SELECT * FROM recommendation_events ORDER BY event_date, id")
        ]
        ai_evaluations = [
            {
                "候选人ID": row["candidate_id"],
                "岗位": row["job_name"],
                "简历唯一标识": row["resume_hash"],
                "评估ID": row.get("evaluation_id") or "",
                "AI状态": row.get("ai_status") or "not_requested",
                "画像版本": str(row.get("profile_version") or ""),
                "结论来源": row.get("decision_source") or "legacy_removed",
                "模型": row.get("model") or "",
                "缓存命中": "是" if row.get("cache_hit") else "否",
                "评估时间": row.get("evaluation_created_at") or "",
            }
            for row in self.db.query(
                """SELECT c.id AS candidate_id, c.job_name, c.resume_hash, c.ai_status, c.decision_source,
                e.id AS evaluation_id, e.model, e.cache_hit, e.created_at AS evaluation_created_at,
                p.version AS profile_version
                FROM candidates c
                LEFT JOIN ai_evaluations e ON e.id=c.latest_ai_evaluation_id
                LEFT JOIN job_profiles p ON p.id=e.job_profile_id
                ORDER BY c.updated_at DESC"""
            )
        ]
        return status_records, daily_events, ai_evaluations

    def export_excel(self, target: str | Path | None = None) -> Path:
        output_root = self.project_root / self.config["output_root"]
        output_root.mkdir(parents=True, exist_ok=True)
        target_path = Path(target) if target else output_root / "简历筛选结果_V2.xlsx"
        temp_path = target_path.with_name(f".{target_path.stem}.{new_id('tmp')}.xlsx")
        rows = self._excel_rows()
        status_records, daily_events, ai_evaluations = self._excel_tracking_rows()
        write_results_excel(
            rows,
            temp_path,
            status_records=status_records,
            daily_events=daily_events,
            ai_evaluations=ai_evaluations,
            today=datetime.now().date().isoformat(),
        )
        try:
            os.replace(temp_path, target_path)
        except PermissionError:
            fallback = build_fallback_excel_path(target_path)
            os.replace(temp_path, fallback)
            target_path = fallback
        self.db.set_setting("last_excel_export", {"path": str(target_path), "at": now_text()})
        self.db.audit(
            "excel",
            str(target_path),
            "export",
            after={
                "rows": len(rows),
                "status_records": len(status_records),
                "daily_events": len(daily_events),
                "ai_evaluations": len(ai_evaluations),
            },
        )
        return target_path

    def import_excel_manual_changes(self, path: str | Path | None = None) -> dict[str, Any]:
        excel_path = Path(path) if path else self.project_root / self.config["output_root"] / self.config["result_excel"]
        workbook = __import__("openpyxl").load_workbook(excel_path, read_only=True, data_only=True)
        applied = conflicts = unchanged = 0
        file_time = datetime.fromtimestamp(excel_path.stat().st_mtime).isoformat(timespec="seconds")
        try:
            for worksheet in workbook.worksheets:
                if worksheet.sheet_state != "visible" or worksheet.title == "汇总":
                    continue
                values_iter = worksheet.iter_rows(values_only=True)
                header_values = next(values_iter, None)
                if not header_values:
                    continue
                headers = [str(value or "") for value in header_values]
                index = {header: pos for pos, header in enumerate(headers)}
                if not {"岗位", "筛选结论", "简历文件"}.issubset(index):
                    continue
                for values in values_iter:
                    if not any(values):
                        continue
                    job = str(values[index["岗位"]] or worksheet.title)
                    resume_hash = str(values[index.get("简历唯一标识", -1)] or "") if "简历唯一标识" in index else ""
                    file_text = str(values[index["简历文件"]] or "")
                    if resume_hash:
                        candidate = self.db.query_one(
                            "SELECT * FROM candidates WHERE job_name=? AND resume_hash=? ORDER BY updated_at DESC LIMIT 1",
                            (job, resume_hash),
                        )
                    else:
                        candidate = self.db.query_one(
                            "SELECT * FROM candidates WHERE job_name=? AND (current_file=? OR file_name=?) ORDER BY updated_at DESC LIMIT 1",
                            (job, file_text, Path(file_text).name),
                        )
                    if not candidate:
                        continue
                    updates: dict[str, Any] = {}
                    current_fields = _json_load(candidate["fields_json"], {})
                    for field in MANUAL_FIELDS:
                        if field not in index:
                            continue
                        value = "" if values[index[field]] is None else str(values[index[field]])
                        current_value = {
                            "候选人姓名": candidate["name"],
                            "筛选结论": candidate["conclusion"],
                            "岗位匹配分": str(candidate["score"]),
                            "群推荐语": candidate["recommendation"],
                        }.get(field, str(current_fields.get(field, "")))
                        if value != current_value:
                            updates[field] = value
                    if not updates:
                        unchanged += 1
                        continue
                    if str(candidate["updated_at"]) > file_time:
                        conflicts += 1
                        self.db.audit(
                            "candidate", candidate["id"], "excel_conflict", before=candidate, after=updates,
                            message="界面版本更新于 Excel，保留界面版本"
                        )
                        continue
                    self.update_candidate(candidate["id"], updates, reason=f"从 Excel 导入人工修改：{excel_path.name}")
                    applied += 1
        finally:
            workbook.close()
        return {"applied": applied, "conflicts": conflicts, "unchanged": unchanged, "path": str(excel_path)}

    # ------------------------------------------------------------------
    # Push and rollback
    # ------------------------------------------------------------------

    def push_preview(self, candidate_id: str) -> dict[str, Any]:
        candidate = self.get_candidate(candidate_id)
        if not candidate:
            raise KeyError("候选人不存在")
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (candidate["job_name"],))
        if not job:
            raise KeyError("岗位配置不存在")
        if not job["active"]:
            raise PermissionError("岗位已隐藏，不能预览或发起新推送")
        path = Path(candidate["current_file"])
        return {
            "candidate_id": candidate_id,
            "candidate_name": candidate["name"],
            "job_name": candidate["job_name"],
            "group_name": job["group_name"] or "未配置",
            "webhook_env": job["webhook_env"],
            "credential_configured": bool(self.credentials.get(job["webhook_env"])),
            "recommendation": candidate["recommendation"],
            "pdf_name": path.name,
            "pdf_exists": path.exists() and path.suffix.lower() == ".pdf",
            "review_status": candidate["review_status"],
            "conclusion": candidate["conclusion"],
            "push_status": candidate["push_status"],
        }

    def push_candidate(self, candidate_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("必须先预览并人工确认推送")
        candidate = self.get_candidate(candidate_id)
        if not candidate:
            raise KeyError("候选人不存在")
        if candidate["review_status"] != "已通过":
            raise PermissionError("候选人尚未通过人工复核")
        if candidate["conclusion"] not in RECOMMENDABLE:
            raise ValueError("只有推荐或已推荐候选人可以推送")
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (candidate["job_name"],))
        if not job:
            raise ValueError("岗位配置不存在")
        if not job["active"]:
            raise PermissionError("岗位已隐藏，不能发起新推送")
        if not job["webhook_env"]:
            raise ValueError("岗位未配置企业微信群映射")
        webhook = self.credentials.get(job["webhook_env"])
        if not webhook:
            raise ValueError(f"岗位群凭据未配置：{job['webhook_env']}")
        pdf_path = validate_pdf_file(candidate["current_file"], candidate["name"])
        recommendation = str(candidate["recommendation"] or "").strip()
        if not recommendation:
            raise ValueError("推荐语为空")
        idem = hashlib.sha256(
            f"{candidate_id}|{candidate['version']}|{job['group_name']}|{job['webhook_env']}".encode("utf-8")
        ).hexdigest()
        attempt = self.db.query_one("SELECT * FROM push_attempts WHERE idempotency_key=?", (idem,))
        if attempt and attempt["status"] == "成功":
            return {**attempt, "idempotent": True}
        timestamp = now_text()
        attempt_id = attempt["id"] if attempt else new_id("push")
        text_sent = bool(attempt and attempt["text_sent"])
        pdf_sent = bool(attempt and attempt["pdf_sent"])
        if not attempt:
            self.db.execute(
                """INSERT INTO push_attempts(id, candidate_id, idempotency_key, group_name, webhook_env,
                status, text_sent, pdf_sent, request_json, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, '推送中', 0, 0, ?, ?, ?)""",
                (
                    attempt_id, candidate_id, idem, job["group_name"], job["webhook_env"],
                    _json_dump({"candidate_id": candidate_id, "version": candidate["version"], "pdf": pdf_path.name}),
                    timestamp, timestamp,
                ),
            )
        else:
            self.db.execute("UPDATE push_attempts SET status='推送中', error='', updated_at=? WHERE id=?", (timestamp, attempt_id))

        error = ""
        media_id = str(attempt["media_id"] or "") if attempt else ""
        try:
            if not pdf_sent and not media_id:
                upload = upload_pdf_to_wecom(webhook, pdf_path, candidate["name"])
                media_id = upload["media_id"]
                self.db.execute("UPDATE push_attempts SET media_id=?, updated_at=? WHERE id=?", (media_id, now_text(), attempt_id))
            if not text_sent:
                send_markdown_to_wecom(webhook, recommendation)
                text_sent = True
                self.db.execute("UPDATE push_attempts SET text_sent=1, updated_at=? WHERE id=?", (now_text(), attempt_id))
            if not pdf_sent:
                send_file_media_to_wecom(webhook, media_id)
                pdf_sent = True
                self.db.execute("UPDATE push_attempts SET pdf_sent=1, updated_at=? WHERE id=?", (now_text(), attempt_id))
        except Exception as exc:
            error = redact(exc)
            self.logger.exception(
                "企业微信推送失败：%s", error, extra={"candidate_id": candidate_id, "job_name": candidate["job_name"], "stage": "wecom"}
            )
        status = "成功" if text_sent and pdf_sent else "部分成功" if text_sent or pdf_sent else "失败"
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE push_attempts SET status=?, text_sent=?, pdf_sent=?, error=?, updated_at=? WHERE id=?",
                (status, 1 if text_sent else 0, 1 if pdf_sent else 0, error, now_text(), attempt_id),
            )
            connection.execute(
                "UPDATE candidates SET push_status=?, pushed_at=? WHERE id=?",
                (status, now_text() if status == "成功" else candidate["pushed_at"], candidate_id),
            )
            if status == "成功" and candidate["push_status"] != "成功":
                event_time = now_text()
                connection.execute(
                    """INSERT OR IGNORE INTO legacy_status_records(
                    id, job_name, resume_hash, file_path, candidate_name, conclusion,
                    last_record_date, source, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, 'v2', ?)""",
                    (
                        f"status_{attempt_id}",
                        candidate["job_name"],
                        candidate["resume_hash"],
                        candidate["current_file"],
                        candidate["name"],
                        "已推荐",
                        event_time[:10],
                        event_time,
                    ),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO recommendation_events(
                    id, event_date, job_name, resume_hash, file_path, candidate_name,
                    event_type, current_conclusion, source, created_at)
                    VALUES(?, ?, ?, ?, ?, ?, '新增已推荐', '已推荐', 'v2', ?)""",
                    (
                        f"event_{attempt_id}",
                        event_time[:10],
                        candidate["job_name"],
                        candidate["resume_hash"],
                        candidate["current_file"],
                        candidate["name"],
                        event_time,
                    ),
                )
            self.db.audit(
                "candidate", candidate_id, "wecom_push", after={"status": status, "text_sent": text_sent, "pdf_sent": pdf_sent},
                message=error, connection=connection
            )
        result = self.db.query_one("SELECT * FROM push_attempts WHERE id=?", (attempt_id,)) or {}
        return {**result, "idempotent": False}

    def push_candidates(self, candidate_ids: Iterable[str], *, confirmed: bool = False) -> dict[str, Any]:
        if not confirmed:
            raise PermissionError("必须先预览并人工确认批量推送")
        results: list[dict[str, Any]] = []
        for candidate_id in dict.fromkeys(str(item) for item in candidate_ids if str(item)):
            try:
                result = self.push_candidate(candidate_id, confirmed=True)
                results.append({"candidate_id": candidate_id, "status": result.get("status", "失败"), "error": ""})
            except Exception as exc:
                results.append({"candidate_id": candidate_id, "status": "失败", "error": redact(exc)})
        return {
            "results": results,
            "success": sum(item["status"] == "成功" for item in results),
            "failed": sum(item["status"] != "成功" for item in results),
        }

    def rollback_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.db.query_one("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not batch:
            raise KeyError("批次不存在")
        pushed = self.db.query_one(
            "SELECT COUNT(*) AS count FROM candidates WHERE batch_id=? AND push_status IN ('成功','部分成功')",
            (batch_id,),
        )["count"]
        if pushed:
            raise PermissionError("批次包含已推送记录，不能整体回滚；企业微信消息无法撤回")
        candidates = self.db.query("SELECT id, current_file FROM candidates WHERE batch_id=?", (batch_id,))
        with self.db.transaction() as connection:
            connection.execute("DELETE FROM candidates WHERE batch_id=?", (batch_id,))
            connection.execute("UPDATE batches SET status='已回滚', rolled_back=1, finished_at=? WHERE id=?", (now_text(), batch_id))
            self.db.audit(
                "batch", batch_id, "rollback", before=batch, after={"deleted_candidates": len(candidates)}, batch_id=batch_id,
                message="物理 PDF 保留在 V2 数据目录，未删除原始文件", connection=connection
            )
        return {"batch_id": batch_id, "rolled_back": True, "deleted_candidates": len(candidates), "files_retained": True}

    def recent_audits(self, limit: int = 200) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM audit_events ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 1000)),))

    def recent_batches(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.db.query("SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 500)),))

    def save_webhook(self, job_name: str, webhook_url: str) -> dict[str, Any]:
        job = self.db.query_one("SELECT webhook_env FROM jobs WHERE name=?", (job_name,))
        if not job or not job["webhook_env"]:
            raise ValueError("请先为岗位配置 Webhook 凭据引用")
        self.credentials.set(job["webhook_env"], webhook_url)
        self.db.audit("job", job_name, "credential_saved", after={"webhook_env": job["webhook_env"]}, message="密钥已写入凭据管理器")
        return self.credentials.status(job["webhook_env"])

    def send_connection_test(self, job_name: str) -> dict[str, Any]:
        job = self.db.query_one("SELECT * FROM jobs WHERE name=?", (job_name,))
        if not job or not job["webhook_env"]:
            raise ValueError("岗位未配置群映射")
        webhook = self.credentials.get(job["webhook_env"])
        if not webhook:
            raise ValueError("Webhook 未配置")
        result = send_markdown_to_wecom(webhook, f"HR 简历筛选助手 V2 连接测试：{job_name}。此消息不包含候选人信息。")
        self.db.audit("job", job_name, "wecom_connection_test", after={"success": True})
        return result
