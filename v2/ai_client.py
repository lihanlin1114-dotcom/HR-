from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests


class AIClientError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


@dataclass(frozen=True)
class AIResponse:
    content: dict[str, Any]
    usage: dict[str, int]
    latency_ms: int
    request_id: str


def normalize_base_url(value: str) -> str:
    text = str(value or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("AI Base URL 必须是无账号信息的 HTTPS 地址")
    return text


class OpenAICompatibleClient:
    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        response_format: str = "json_object",
        timeout_seconds: int = 60,
        max_retries: int = 2,
        session: requests.Session | None = None,
    ):
        self.base_url = normalize_base_url(base_url)
        self.model = str(model or "").strip()
        self.api_key = str(api_key or "").strip()
        if not self.model:
            raise ValueError("AI 模型不能为空")
        if not self.api_key:
            raise ValueError("AI API Key 未配置")
        if response_format not in {"json_schema", "json_object"}:
            raise ValueError("AI 响应格式只支持 json_schema 或 json_object")
        self.response_format = response_format
        self.timeout_seconds = max(5, min(int(timeout_seconds), 300))
        self.max_retries = max(0, min(int(max_retries), 5))
        self.session = session or requests.Session()

    def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema_name: str,
        schema: dict[str, Any],
    ) -> AIResponse:
        request_id = f"ai_{uuid.uuid4().hex}"
        response_format: dict[str, Any]
        if self.response_format == "json_schema":
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "strict": True, "schema": schema},
            }
        else:
            response_format = {"type": "json_object"}
        payload = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": response_format,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "X-Client-Request-Id": request_id,
        }
        started = time.perf_counter()
        last_error: AIClientError | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self.session.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                    timeout=self.timeout_seconds,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = AIClientError("network_error", "AI 服务连接失败或超时", retryable=True)
                if attempt < self.max_retries:
                    time.sleep(min(2**attempt, 4))
                    continue
                raise last_error from exc
            if response.status_code == 429 or response.status_code >= 500:
                last_error = AIClientError(
                    f"http_{response.status_code}",
                    f"AI 服务暂时不可用（HTTP {response.status_code}）",
                    retryable=True,
                )
                if attempt < self.max_retries:
                    time.sleep(min(2**attempt, 4))
                    continue
                raise last_error
            if response.status_code >= 400:
                raise AIClientError(
                    f"http_{response.status_code}",
                    f"AI 服务拒绝请求（HTTP {response.status_code}）",
                )
            try:
                body = response.json()
                content = body["choices"][0]["message"]["content"]
                if isinstance(content, list):
                    content = "".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
                parsed = json.loads(str(content))
                if not isinstance(parsed, dict):
                    raise TypeError("JSON root is not object")
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise AIClientError("invalid_response", "AI 返回内容不是有效的结构化 JSON") from exc
            raw_usage = body.get("usage") or {}
            usage = {
                "prompt_tokens": int(raw_usage.get("prompt_tokens") or 0),
                "completion_tokens": int(raw_usage.get("completion_tokens") or 0),
                "total_tokens": int(raw_usage.get("total_tokens") or 0),
            }
            return AIResponse(
                content=parsed,
                usage=usage,
                latency_ms=int((time.perf_counter() - started) * 1000),
                request_id=request_id,
            )
        raise last_error or AIClientError("unknown", "AI 服务调用失败")
