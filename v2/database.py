from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA_VERSION = 5


_RULE_ARTIFACT_KEYS = {
    "rules",
    "legacy",
    "scoring_mode",
    "base_score",
    "rule_version",
    "recommend_threshold",
    "backup_threshold",
    "hard_rejects",
    "score_detail",
    "rule_conflict",
    "rule_matches",
    "bonus_matches",
    "risk_matches",
    "threshold",
    "thresholds",
}
_LEGACY_FIELD_KEYS = {
    "评分明细",
    "硬性淘汰项命中",
    "不推荐原因",
    "降级原因",
    "规则命中",
    "分数变化",
    "基础评分",
}


def _strip_rule_artifacts(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_rule_artifacts(item)
            for key, item in value.items()
            if key not in _RULE_ARTIFACT_KEYS
        }
    if isinstance(value, list):
        return [_strip_rule_artifacts(item) for item in value]
    return value


def _clean_json_text(text: str, *, legacy_fields: bool = False) -> str:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return "{}"
    value = _strip_rule_artifacts(value)
    if legacy_fields and isinstance(value, dict):
        value = {key: item for key, item in value.items() if key not in _LEGACY_FIELD_KEYS}
    return json.dumps(value, ensure_ascii=False, default=str)


def now_text() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}_{value}" if prefix else value


class Database:
    """Small SQLite repository with explicit transactions and row dictionaries."""

    def __init__(self, path: str | Path, backup_dir: str | Path | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir = Path(backup_dir) if backup_dir else self.path.parent / "backups"
        self._lock = threading.RLock()
        existing_version = self._existing_schema_version()
        self.existing_version = existing_version
        if existing_version > SCHEMA_VERSION:
            raise RuntimeError(f"数据库版本 {existing_version} 高于程序支持版本 {SCHEMA_VERSION}")
        self.migration_backup = ""
        if 0 < existing_version < SCHEMA_VERSION:
            self.migration_backup = str(self._backup_before_migration(existing_version, SCHEMA_VERSION))
        self.initialize()

    def _existing_schema_version(self) -> int:
        if not self.path.is_file() or self.path.stat().st_size == 0:
            return 0
        connection = sqlite3.connect(self.path, timeout=30)
        try:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
            ).fetchone()
            if not table:
                return 0
            row = connection.execute("SELECT value FROM settings WHERE key='schema_version'").fetchone()
            return int(row[0]) if row else 0
        finally:
            connection.close()

    def _backup_before_migration(self, source_version: int, target_version: int) -> Path:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = self.backup_dir / f"schema_v{source_version}_to_v{target_version}_{timestamp}.db"
        counter = 2
        while target.exists():
            target = self.backup_dir / f"schema_v{source_version}_to_v{target_version}_{timestamp}_{counter}.db"
            counter += 1
        source = sqlite3.connect(self.path, timeout=30)
        destination = sqlite3.connect(target)
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
            source.close()
        return target

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self.connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(sql, tuple(params))
            return cursor.rowcount

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        connection = self.connect()
        try:
            return [dict(row) for row in connection.execute(sql, tuple(params)).fetchall()]
        finally:
            connection.close()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def initialize(self) -> None:
        schema = """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            source_sheet TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            recommend_threshold INTEGER NOT NULL DEFAULT 80,
            backup_threshold INTEGER NOT NULL DEFAULT 60,
            group_name TEXT NOT NULL DEFAULT '',
            webhook_env TEXT NOT NULL DEFAULT '',
            auto_push INTEGER NOT NULL DEFAULT 0,
            screening_engine TEXT NOT NULL DEFAULT 'ai' CHECK(screening_engine IN ('rules', 'ai')),
            version INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS batches (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT 'ui',
            job_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT '待处理',
            total INTEGER NOT NULL DEFAULT 0,
            processed INTEGER NOT NULL DEFAULT 0,
            succeeded INTEGER NOT NULL DEFAULT 0,
            recommended INTEGER NOT NULL DEFAULT 0,
            review_required INTEGER NOT NULL DEFAULT 0,
            failed INTEGER NOT NULL DEFAULT 0,
            current_file TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            started_at TEXT NOT NULL DEFAULT '',
            finished_at TEXT NOT NULL DEFAULT '',
            rolled_back INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS candidates (
            id TEXT PRIMARY KEY,
            job_name TEXT NOT NULL,
            resume_hash TEXT NOT NULL,
            source_file TEXT NOT NULL,
            current_file TEXT NOT NULL,
            file_name TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '待确认',
            fields_json TEXT NOT NULL DEFAULT '{}',
            raw_text TEXT NOT NULL DEFAULT '',
            conclusion TEXT NOT NULL DEFAULT '备选',
            legacy_conclusion TEXT NOT NULL DEFAULT '',
            score INTEGER NOT NULL DEFAULT 0,
            review_status TEXT NOT NULL DEFAULT '待复核',
            recommendation TEXT NOT NULL DEFAULT '',
            recommendation_source TEXT NOT NULL DEFAULT 'auto',
            manual_locked INTEGER NOT NULL DEFAULT 0,
            ai_status TEXT NOT NULL DEFAULT 'not_requested',
            decision_source TEXT NOT NULL DEFAULT 'none',
            latest_ai_evaluation_id TEXT NOT NULL DEFAULT '',
            explanation_json TEXT NOT NULL DEFAULT '{}',
            rule_version INTEGER NOT NULL DEFAULT 1,
            batch_id TEXT,
            push_status TEXT NOT NULL DEFAULT '未推送',
            pushed_at TEXT NOT NULL DEFAULT '',
            version INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(batch_id) REFERENCES batches(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS candidate_revisions (
            id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            before_json TEXT NOT NULL,
            after_json TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT 'hr',
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY(candidate_id) REFERENCES candidates(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS files (
            id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            original_name TEXT NOT NULL,
            current_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL DEFAULT 0,
            mime TEXT NOT NULL DEFAULT 'application/pdf',
            created_at TEXT NOT NULL,
            FOREIGN KEY(candidate_id) REFERENCES candidates(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS batch_items (
            id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL,
            job_name TEXT NOT NULL,
            file_name TEXT NOT NULL,
            stored_path TEXT NOT NULL DEFAULT '',
            sha256 TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '待处理',
            candidate_id TEXT,
            error TEXT NOT NULL DEFAULT '',
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(batch_id) REFERENCES batches(id) ON DELETE CASCADE,
            FOREIGN KEY(candidate_id) REFERENCES candidates(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS push_attempts (
            id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL UNIQUE,
            group_name TEXT NOT NULL DEFAULT '',
            webhook_env TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '待推送',
            text_sent INTEGER NOT NULL DEFAULT 0,
            pdf_sent INTEGER NOT NULL DEFAULT 0,
            media_id TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            request_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(candidate_id) REFERENCES candidates(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS audit_events (
            id TEXT PRIMARY KEY,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            action TEXT NOT NULL,
            before_json TEXT NOT NULL DEFAULT '{}',
            after_json TEXT NOT NULL DEFAULT '{}',
            batch_id TEXT,
            message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS legacy_status_records (
            id TEXT PRIMARY KEY,
            job_name TEXT NOT NULL,
            resume_hash TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL DEFAULT '',
            candidate_name TEXT NOT NULL DEFAULT '',
            conclusion TEXT NOT NULL DEFAULT '',
            last_record_date TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'v1_excel',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recommendation_events (
            id TEXT PRIMARY KEY,
            event_date TEXT NOT NULL DEFAULT '',
            job_name TEXT NOT NULL,
            resume_hash TEXT NOT NULL DEFAULT '',
            file_path TEXT NOT NULL DEFAULT '',
            candidate_name TEXT NOT NULL DEFAULT '',
            event_type TEXT NOT NULL DEFAULT '',
            current_conclusion TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'v1_excel',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ai_provider_configs (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            base_url TEXT NOT NULL,
            model TEXT NOT NULL,
            credential_ref TEXT NOT NULL,
            response_format TEXT NOT NULL DEFAULT 'json_object'
                CHECK(response_format IN ('json_schema', 'json_object')),
            timeout_seconds INTEGER NOT NULL DEFAULT 60,
            max_retries INTEGER NOT NULL DEFAULT 2,
            enabled INTEGER NOT NULL DEFAULT 0,
            data_egress_approved INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS job_profiles (
            id TEXT PRIMARY KEY,
            job_id INTEGER NOT NULL,
            version INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft', 'active', 'archived')),
            profile_json TEXT NOT NULL DEFAULT '{}',
            source_job_version INTEGER NOT NULL DEFAULT 1,
            provider_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            input_hash TEXT NOT NULL DEFAULT '',
            approved_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(job_id, version),
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS job_profile_conversations (
            id TEXT PRIMARY KEY,
            job_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open', 'closed', 'published')),
            base_profile_id TEXT NOT NULL DEFAULT '',
            provider_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            current_profile_json TEXT NOT NULL DEFAULT '{}',
            last_sequence INTEGER NOT NULL DEFAULT 0,
            published_profile_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            closed_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS job_profile_messages (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('hr', 'assistant')),
            content_text TEXT NOT NULL DEFAULT '',
            proposal_json TEXT NOT NULL DEFAULT '{}',
            sanitization_json TEXT NOT NULL DEFAULT '{}',
            usage_json TEXT NOT NULL DEFAULT '{}',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(conversation_id, sequence),
            FOREIGN KEY(conversation_id) REFERENCES job_profile_conversations(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ai_call_cache (
            cache_key TEXT PRIMARY KEY,
            task_type TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            redaction_version TEXT NOT NULL DEFAULT '',
            input_hash TEXT NOT NULL,
            profile_hash TEXT NOT NULL DEFAULT '',
            output_json TEXT NOT NULL,
            validation_json TEXT NOT NULL DEFAULT '{}',
            usage_json TEXT NOT NULL DEFAULT '{}',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            hit_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            last_used_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS ai_evaluations (
            id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            candidate_version INTEGER NOT NULL DEFAULT 1,
            job_profile_id TEXT NOT NULL DEFAULT '',
            provider_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            prompt_version TEXT NOT NULL DEFAULT '',
            redaction_version TEXT NOT NULL DEFAULT '',
            input_hash TEXT NOT NULL DEFAULT '',
            cache_key TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL CHECK(status IN ('succeeded', 'invalid', 'failed')),
            overall_score INTEGER NOT NULL DEFAULT 0,
            conclusion TEXT NOT NULL DEFAULT '',
            evidence_coverage INTEGER NOT NULL DEFAULT 0,
            result_json TEXT NOT NULL DEFAULT '{}',
            validation_json TEXT NOT NULL DEFAULT '{}',
            usage_json TEXT NOT NULL DEFAULT '{}',
            latency_ms INTEGER NOT NULL DEFAULT 0,
            error_code TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            cache_hit INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY(candidate_id) REFERENCES candidates(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_candidates_job ON candidates(job_name);
        CREATE INDEX IF NOT EXISTS idx_candidates_hash ON candidates(job_name, resume_hash);
        CREATE INDEX IF NOT EXISTS idx_candidates_batch ON candidates(batch_id);
        CREATE INDEX IF NOT EXISTS idx_candidates_review ON candidates(review_status);
        CREATE INDEX IF NOT EXISTS idx_candidates_push ON candidates(push_status);
        CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items(batch_id, status);
        CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_events(entity_type, entity_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_legacy_status_job ON legacy_status_records(job_name, resume_hash);
        CREATE INDEX IF NOT EXISTS idx_recommendation_events_date ON recommendation_events(event_date, job_name);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_job_profiles_active ON job_profiles(job_id) WHERE status='active';
        CREATE INDEX IF NOT EXISTS idx_job_profiles_job ON job_profiles(job_id, version DESC);
        CREATE INDEX IF NOT EXISTS idx_ai_evaluations_candidate ON ai_evaluations(candidate_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_ai_evaluations_status ON ai_evaluations(status, created_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_job_profile_conversations_open
            ON job_profile_conversations(job_id) WHERE status='open';
        CREATE INDEX IF NOT EXISTS idx_job_profile_messages_conversation
            ON job_profile_messages(conversation_id, sequence);
        """
        with self.transaction() as connection:
            for statement in schema.split(";"):
                if statement.strip():
                    connection.execute(statement)
            job_columns = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
            if "screening_engine" not in job_columns:
                connection.execute(
                    "ALTER TABLE jobs ADD COLUMN screening_engine TEXT NOT NULL DEFAULT 'ai' "
                    "CHECK(screening_engine IN ('rules', 'ai'))"
                )
            candidate_columns = {row[1] for row in connection.execute("PRAGMA table_info(candidates)")}
            for name, definition in (
                ("ai_status", "TEXT NOT NULL DEFAULT 'not_requested'"),
                ("decision_source", "TEXT NOT NULL DEFAULT 'none'"),
                ("latest_ai_evaluation_id", "TEXT NOT NULL DEFAULT ''"),
            ):
                if name not in candidate_columns:
                    connection.execute(f"ALTER TABLE candidates ADD COLUMN {name} {definition}")
            if 0 < self.existing_version < 5:
                candidate_rows = connection.execute(
                    "SELECT id, fields_json, explanation_json, decision_source FROM candidates"
                ).fetchall()
                for row in candidate_rows:
                    decision_source = (
                        "legacy_removed" if row["decision_source"] == "legacy_rule" else row["decision_source"]
                    )
                    connection.execute(
                        "UPDATE candidates SET fields_json=?, explanation_json=?, decision_source=? WHERE id=?",
                        (
                            _clean_json_text(row["fields_json"], legacy_fields=True),
                            _clean_json_text(row["explanation_json"]),
                            decision_source,
                            row["id"],
                        ),
                    )
                revision_rows = connection.execute(
                    "SELECT id, before_json, after_json FROM candidate_revisions"
                ).fetchall()
                for row in revision_rows:
                    connection.execute(
                        "UPDATE candidate_revisions SET before_json=?, after_json=? WHERE id=?",
                        (
                            _clean_json_text(row["before_json"], legacy_fields=True),
                            _clean_json_text(row["after_json"], legacy_fields=True),
                            row["id"],
                        ),
                    )
                audit_rows = connection.execute(
                    "SELECT id, before_json, after_json FROM audit_events WHERE entity_type<>'rules'"
                ).fetchall()
                for row in audit_rows:
                    connection.execute(
                        "UPDATE audit_events SET before_json=?, after_json=? WHERE id=?",
                        (
                            _clean_json_text(row["before_json"]),
                            _clean_json_text(row["after_json"]),
                            row["id"],
                        ),
                    )
                connection.execute("DELETE FROM audit_events WHERE entity_type='rules'")
                connection.execute("DROP TABLE IF EXISTS rules")
                connection.execute("UPDATE jobs SET screening_engine='ai'")
                connection.execute(
                    "DELETE FROM ai_call_cache WHERE task_type='resume_evaluation' AND prompt_version<>'resume-evaluation-v2-ai-authority'"
                )
            connection.execute(
                "UPDATE candidates SET decision_source=CASE WHEN manual_locked=1 THEN 'manual' ELSE 'none' END "
                "WHERE decision_source NOT IN ('legacy_removed','ai','manual','none') OR decision_source IS NULL"
            )
            timestamp = now_text()
            connection.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES('schema_version', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (str(SCHEMA_VERSION), timestamp),
            )
            if self.migration_backup:
                connection.execute(
                    "INSERT INTO settings(key, value, updated_at) VALUES('last_schema_backup', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (self.migration_backup, timestamp),
                )
            connection.execute(
                "UPDATE batches SET status='已中断', finished_at=? WHERE status='运行中'",
                (timestamp,),
            )

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        stored = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        self.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, stored, now_text()),
        )

    def audit(
        self,
        entity_type: str,
        entity_id: str,
        action: str,
        *,
        before: Any = None,
        after: Any = None,
        batch_id: str | None = None,
        message: str = "",
        connection: sqlite3.Connection | None = None,
    ) -> str:
        audit_id = new_id("audit")
        params = (
            audit_id,
            entity_type,
            entity_id,
            action,
            json.dumps(before or {}, ensure_ascii=False, default=str),
            json.dumps(after or {}, ensure_ascii=False, default=str),
            batch_id,
            message,
            now_text(),
        )
        sql = (
            "INSERT INTO audit_events(id, entity_type, entity_id, action, before_json, after_json, "
            "batch_id, message, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)"
        )
        if connection is not None:
            connection.execute(sql, params)
        else:
            self.execute(sql, params)
        return audit_id
