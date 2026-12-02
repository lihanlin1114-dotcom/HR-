from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - handled by requirements in normal use
    load_dotenv = None


def _load_local_env_file() -> None:
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


if load_dotenv is not None:
    load_dotenv()
else:
    _load_local_env_file()


TEST_WEBHOOK_ENV = "WECOM_TEST_WEBHOOK_URL"
PDF_MIN_BYTES = 5
PDF_MAX_BYTES = 20 * 1024 * 1024
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "config"
ALLOWED_DECISIONS = {"推荐", "建议推荐", "可推荐", "建议面试", "进入面试"}
HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_WAIT_SECONDS = 1.2


class WeComPushError(Exception):
    """Raised when the WeCom test-group push cannot be completed."""


class WeComFileValidationError(WeComPushError):
    """Raised when a resume file should be skipped before upload."""


def get_test_webhook_url() -> str:
    return os.getenv(TEST_WEBHOOK_ENV, "").strip()


def is_test_webhook_configured() -> bool:
    return bool(get_test_webhook_url())


def _field(result: dict[str, Any], *names: str, default: str = "") -> str:
    for name in names:
        value = result.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return default


def _normalize_job_name(value: str) -> str:
    text = str(value or "").strip()
    replacements = {
        "－": "-",
        "—": "-",
        "–": "-",
        "｜": "|",
        "丨": "|",
        "／": "/",
        "（": "(",
        "）": ")",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    return "".join(text.split()).lower()


def load_job_group_config(mode: str) -> dict[str, Any]:
    if mode not in {"test", "real"}:
        raise WeComPushError(f"未知企业微信推送模式：{mode}")
    config_path = CONFIG_DIR / f"job_groups.{mode}.json"
    if not config_path.exists():
        raise WeComPushError(f"企业微信岗位群配置文件不存在：{config_path}")
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WeComPushError(f"企业微信岗位群配置文件格式错误：{config_path}，{exc}") from exc


def resolve_job_group(job_name: str, config: dict[str, Any]) -> dict[str, str] | None:
    normalized_target = _normalize_job_name(job_name)
    if not normalized_target:
        return None

    normalized_keys = {_normalize_job_name(name): name for name in config}
    matched_key = normalized_keys.get(normalized_target)
    if matched_key is None:
        return None

    entry = config.get(matched_key, {})
    visited = {matched_key}
    while isinstance(entry, dict) and entry.get("alias_of"):
        alias_target = str(entry["alias_of"]).strip()
        canonical_key = normalized_keys.get(_normalize_job_name(alias_target), alias_target)
        if canonical_key in visited:
            raise WeComPushError(f"企业微信岗位群配置 alias_of 存在循环：{matched_key}")
        visited.add(canonical_key)
        entry = config.get(canonical_key, {})
        matched_key = canonical_key

    if not isinstance(entry, dict) or not entry.get("webhook_env"):
        return None
    return {
        "job_name": matched_key,
        "group_name": str(entry.get("group_name") or matched_key),
        "webhook_env": str(entry.get("webhook_env") or ""),
    }


def _webhook_from_env(webhook_env: str) -> str:
    return os.getenv(str(webhook_env or "").strip(), "").strip()


def _webhook_for_group(group: dict[str, str], mode: str) -> str:
    webhook_url = _webhook_from_env(group["webhook_env"])
    if not webhook_url and mode == "test":
        webhook_url = get_test_webhook_url()
    return webhook_url


def build_recommend_message(result: dict[str, Any], canonical_job_name: str | None = None) -> str:
    return _field(result, "recommendation", "群推荐语", "一段式微信群推荐语", default="未填写")


def build_test_group_message(result: dict[str, Any]) -> str:
    return build_recommend_message(result)


def _with_retries(description: str, action: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    last_exc: Exception | None = None
    for attempt in range(1, HTTP_RETRY_ATTEMPTS + 1):
        try:
            return action()
        except WeComPushError as exc:
            last_exc = exc
        except requests.RequestException as exc:
            last_exc = exc
        if attempt < HTTP_RETRY_ATTEMPTS:
            time.sleep(HTTP_RETRY_WAIT_SECONDS * attempt)
    raise WeComPushError(f"{description}失败，已重试 {HTTP_RETRY_ATTEMPTS} 次：{last_exc}")


def _decode_wecom_response(response: requests.Response, description: str) -> dict[str, Any]:
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as exc:
        raise WeComPushError(f"{description}返回非 JSON 内容：{response.text}") from exc
    if data.get("errcode") != 0:
        raise WeComPushError(f"{description}失败：{data}")
    return data


def parse_webhook_key(webhook_url: str) -> str:
    parsed = urlparse(webhook_url)
    key = parse_qs(parsed.query).get("key", [""])[0].strip()
    if not key:
        raise WeComPushError("企业微信 Webhook URL 缺少 key，无法上传文件。")
    return key


def send_markdown_to_wecom(webhook_url: str, content: str) -> dict[str, Any]:
    if not webhook_url:
        raise WeComPushError(f"未配置企业微信测试群 Webhook，请在 .env 中设置 {TEST_WEBHOOK_ENV}。")

    payload = {"msgtype": "markdown", "markdown": {"content": content}}
    return _with_retries(
        "企业微信推荐语推送",
        lambda: _decode_wecom_response(requests.post(webhook_url, json=payload, timeout=10), "企业微信推荐语推送"),
    )


def validate_pdf_file(file_path: str | Path, candidate_name: str = "") -> Path:
    path_text = str(file_path or "").strip()
    if not path_text:
        name = candidate_name or "未知候选人"
        raise WeComFileValidationError(f"未找到简历 PDF，已跳过文件推送：{name}")

    path = Path(path_text)
    if not path.exists() or not path.is_file():
        name = candidate_name or path.name or "未知候选人"
        raise WeComFileValidationError(f"未找到简历 PDF，已跳过文件推送：{name}")

    if path.suffix.lower() != ".pdf":
        raise WeComFileValidationError(f"文件不是 PDF，已跳过文件推送：{path.name}")

    file_size = path.stat().st_size
    if file_size > PDF_MAX_BYTES:
        raise WeComFileValidationError(f"PDF 文件超过 20MB，已跳过文件推送：{path.name}")
    if file_size < PDF_MIN_BYTES:
        raise WeComFileValidationError(f"PDF 文件小于 5B，已跳过文件推送：{path.name}")
    return path


def upload_pdf_to_wecom(webhook_url: str, file_path: str | Path, candidate_name: str = "") -> dict[str, Any]:
    if not webhook_url:
        raise WeComPushError(f"未配置企业微信测试群 Webhook，请在 .env 中设置 {TEST_WEBHOOK_ENV}。")

    path = validate_pdf_file(file_path, candidate_name)
    key = parse_webhook_key(webhook_url)
    upload_url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media?key={key}&type=file"

    def upload_once() -> dict[str, Any]:
        with path.open("rb") as file:
            response = requests.post(upload_url, files={"media": (path.name, file, "application/pdf")}, timeout=30)
        return _decode_wecom_response(response, "企业微信简历 PDF 上传")

    data = _with_retries("企业微信简历 PDF 上传", upload_once)

    media_id = str(data.get("media_id") or "").strip()
    if not media_id:
        raise WeComPushError(f"企业微信上传接口未返回 media_id：{data}")

    return {"media_id": media_id, "file_name": path.name, "upload_result": data}


def send_file_media_to_wecom(webhook_url: str, media_id: str) -> dict[str, Any]:
    if not webhook_url:
        raise WeComPushError(f"未配置企业微信测试群 Webhook，请在 .env 中设置 {TEST_WEBHOOK_ENV}。")
    if not media_id:
        raise WeComPushError("企业微信文件消息缺少 media_id。")

    payload = {"msgtype": "file", "file": {"media_id": media_id}}
    return _with_retries(
        "企业微信简历 PDF 发送",
        lambda: _decode_wecom_response(requests.post(webhook_url, json=payload, timeout=10), "企业微信简历 PDF 发送"),
    )


def upload_pdf_to_test_group(file_path: str | Path, candidate_name: str = "") -> dict[str, Any]:
    return upload_pdf_to_wecom(get_test_webhook_url(), file_path, candidate_name)


def send_file_media_to_test_group(media_id: str) -> dict[str, Any]:
    return send_file_media_to_wecom(get_test_webhook_url(), media_id)


def push_candidate_to_test_group(result: dict[str, Any], dry_run: bool = False) -> dict[str, Any]:
    content = build_test_group_message(result)
    if dry_run:
        return {"dry_run": True, "content": content}

    send_result = send_markdown_to_wecom(get_test_webhook_url(), content)
    return {"dry_run": False, "content": content, "send_result": send_result}


def prepare_candidate_push(result: dict[str, Any], mode: str) -> dict[str, Any]:
    candidate_name = _field(result, "candidate_name", "候选人姓名", default="未知候选人")
    job_name = _field(result, "job_sheet_name", "岗位", "job_name", default="未指定岗位")
    decision = _field(result, "decision", "筛选结论", default="")

    if decision not in ALLOWED_DECISIONS:
        return {
            "text_sent": False,
            "pdf_sent": False,
            "skipped": True,
            "logs": [f"[企业微信] 候选人未达到推荐条件，已跳过推送：{candidate_name}｜{decision or '空'}"],
        }

    try:
        config = load_job_group_config(mode)
        group = resolve_job_group(job_name, config)
    except WeComPushError as exc:
        return {"text_sent": False, "pdf_sent": False, "skipped": True, "logs": [f"[企业微信] {exc}"]}

    if group is None:
        return {
            "text_sent": False,
            "pdf_sent": False,
            "skipped": True,
            "logs": [f"[企业微信] 岗位未配置企业微信群映射，已跳过推送：{job_name}"],
        }

    webhook_url = _webhook_for_group(group, mode)
    if not webhook_url:
        fallback_hint = f" 或 {TEST_WEBHOOK_ENV}" if mode == "test" else ""
        return {
            "text_sent": False,
            "pdf_sent": False,
            "skipped": True,
            "logs": [f"[企业微信] 未配置 Webhook，已跳过推送：{group['job_name']}｜{group['webhook_env']}{fallback_hint}"],
        }

    file_path = _field(result, "resume_file_path", "简历文件", "_final_resume_path", "_source_path", default="")
    try:
        pdf_path = validate_pdf_file(file_path, candidate_name)
    except WeComFileValidationError as exc:
        return {"text_sent": False, "pdf_sent": False, "skipped": True, "logs": [f"[企业微信] {exc}"], "group": group}

    return {
        "text_sent": False,
        "pdf_sent": False,
        "skipped": False,
        "candidate_name": candidate_name,
        "job_name": job_name,
        "decision": decision,
        "group": group,
        "webhook_url": webhook_url,
        "pdf_path": str(pdf_path),
        "content": build_recommend_message(result, group["job_name"]),
        "logs": [f"[企业微信] 已匹配岗位群：{group['job_name']} → {group['group_name']}"],
    }


def push_candidate_result(result: dict[str, Any], mode: str, prepared: dict[str, Any] | None = None) -> dict[str, Any]:
    prepared_result = prepared if prepared is not None else prepare_candidate_push(result, mode)
    logs = list(prepared_result.get("logs", []))
    if prepared_result.get("skipped"):
        return prepared_result

    candidate_name = str(prepared_result.get("candidate_name") or _field(result, "candidate_name", "候选人姓名", default="未知候选人"))
    group = prepared_result.get("group") or {}
    webhook_url = str(prepared_result.get("webhook_url") or "")
    content = str(prepared_result.get("content") or build_recommend_message(result, group.get("job_name") if isinstance(group, dict) else None))
    file_path = str(prepared_result.get("pdf_path") or _field(result, "resume_file_path", "简历文件", "_final_resume_path", "_source_path", default=""))

    pdf_sent = False
    text_sent = False
    try:
        upload_result = upload_pdf_to_wecom(webhook_url, file_path, candidate_name)
        logs.append(f"[企业微信] 已上传简历 PDF：{upload_result['file_name']}")
    except WeComFileValidationError as exc:
        logs.append(f"[企业微信] {exc}")
        return {"text_sent": False, "pdf_sent": False, "skipped": True, "logs": logs, "group": group}
    except WeComPushError as exc:
        logs.append(f"[企业微信] PDF 上传失败：{Path(file_path).name if file_path else candidate_name}｜{exc}")
        return {"text_sent": False, "pdf_sent": False, "skipped": False, "logs": logs, "group": group}

    try:
        send_markdown_to_wecom(webhook_url, content)
        text_sent = True
        logs.append(f"[企业微信] 已推送推荐语：{candidate_name}｜{group.get('job_name', '') if isinstance(group, dict) else ''}")
    except WeComPushError as exc:
        logs.append(f"[企业微信] 推荐语推送失败：{candidate_name}｜{exc}")
        return {"text_sent": False, "pdf_sent": False, "skipped": False, "logs": logs, "group": group}

    try:
        send_file_media_to_wecom(webhook_url, upload_result["media_id"])
        logs.append(f"[企业微信] 已推送简历 PDF：{upload_result['file_name']}")
        pdf_sent = True
    except WeComPushError as exc:
        logs.append(f"[企业微信] PDF 发送失败：{upload_result['file_name']}｜{exc}")

    return {"text_sent": text_sent, "pdf_sent": pdf_sent, "skipped": False, "logs": logs, "group": group}
