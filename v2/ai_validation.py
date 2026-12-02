from __future__ import annotations

import copy
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any


FORBIDDEN_FACTOR_PATTERN = re.compile(
    r"(?:性别|年龄|出生|生日|男女|男生|女生|男士|女士|男性|女性|民族|婚姻|政治面貌)",
    flags=re.I,
)
FORBIDDEN_FACTOR_CATEGORIES = {
    "性别": re.compile(r"(?:性别|男女|男生|女生|男士|女士|男性|女性)", flags=re.I),
    "年龄与出生信息": re.compile(r"(?:年龄|出生|生日)", flags=re.I),
    "其他敏感身份信息": re.compile(r"(?:民族|婚姻|政治面貌)", flags=re.I),
}
VALID_CONCLUSIONS = {"推荐", "备选", "不推荐"}


class AIValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class EvaluationValidation:
    result: dict[str, Any]
    overall_score: int
    evidence_coverage: int
    conclusion: str


def _contains_forbidden(value: Any) -> bool:
    return bool(FORBIDDEN_FACTOR_PATTERN.search(json.dumps(value, ensure_ascii=False, default=str)))


def assert_no_forbidden_factors(value: Any, *, context: str = "内容") -> None:
    if _contains_forbidden(value):
        raise AIValidationError("forbidden_factor", f"{context}包含禁止使用的性别、年龄或其他身份因素")


def sanitize_job_material(
    material: dict[str, Any], *, min_capability_chars: int = 8
) -> tuple[dict[str, str], dict[str, Any]]:
    """Remove prohibited job requirements locally before any cloud request.

    A whole clause is removed when it contains a prohibited factor. This is
    deliberately conservative: mixed clauses are not rewritten because doing
    so could change the meaning of the original requirement.
    """
    if not isinstance(material, dict):
        raise AIValidationError("job_material_type", "岗位材料必须是对象")
    sanitized: dict[str, str] = {}
    removed_count = 0
    category_counts: Counter[str] = Counter()
    for field, value in material.items():
        raw = str(value or "").strip()
        if not raw:
            sanitized[str(field)] = ""
            continue
        kept: list[str] = []
        clauses = re.split(r"(?:[\r\n]+|[。！？!?；;，,、|]+)", raw)
        for clause in clauses:
            clause = clause.strip(" \t:：-—")
            if not clause:
                continue
            categories = [
                category
                for category, pattern in FORBIDDEN_FACTOR_CATEGORIES.items()
                if pattern.search(clause)
            ]
            if categories:
                removed_count += 1
                category_counts.update(categories)
                continue
            kept.append(clause)
        sanitized[str(field)] = "；".join(kept)

    if not sanitized.get("display_name"):
        sanitized["display_name"] = "当前岗位"
    assert_no_forbidden_factors(sanitized, context="清洗后的岗位材料")
    capability_text = "".join(
        value for field, value in sanitized.items() if field != "display_name"
    ).strip()
    if len(capability_text) < max(1, int(min_capability_chars)):
        raise AIValidationError(
            "job_material_empty",
            "岗位材料排除性别、年龄等禁用身份因素后，没有足够的可评估信息，未调用云端 AI",
        )
    return sanitized, {
        "removed_count": removed_count,
        "removed_categories": sorted(category_counts),
        "category_counts": dict(sorted(category_counts.items())),
    }


def _profile_payload(profile: dict[str, Any]) -> dict[str, Any]:
    """Accept common OpenAI-compatible JSON envelopes and equivalent field names."""
    payload = profile
    dimension_keys = ("dimensions", "capabilities", "competencies", "能力维度", "能力项")
    for _ in range(3):
        if any(key in payload for key in dimension_keys):
            break
        nested = next(
            (
                payload.get(key)
                for key in ("job_profile", "profile", "result", "data", "岗位画像")
                if isinstance(payload.get(key), dict)
            ),
            None,
        )
        if not isinstance(nested, dict):
            break
        payload = nested
    dimensions = next((payload.get(key) for key in dimension_keys if key in payload), None)
    summary = next(
        (
            payload.get(key)
            for key in ("job_summary", "summary", "overview", "岗位摘要", "岗位概述")
            if payload.get(key) is not None
        ),
        "",
    )
    return {
        "job_summary": summary,
        "evaluation_principles": payload.get("evaluation_principles") or payload.get("评估原则") or "",
        "decision_guidance": payload.get("decision_guidance") or payload.get("结论指引") or {},
        "dimensions": dimensions,
    }


def _dimension_value(source: dict[str, Any], *keys: str, default: Any = None) -> Any:
    return next((source.get(key) for key in keys if source.get(key) is not None), default)


def _core_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "y", "是", "核心"}
    return bool(value)


def validate_job_profile(profile: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(profile, dict):
        raise AIValidationError("profile_type", "岗位画像必须是对象")
    if _contains_forbidden(profile):
        raise AIValidationError("forbidden_factor", "岗位标准包含禁止使用的性别、年龄或其他身份因素")
    payload = _profile_payload(profile)
    summary = str(payload.get("job_summary") or "").strip()
    dimensions = payload.get("dimensions")
    if not isinstance(dimensions, list) or not dimensions:
        raise AIValidationError("profile_shape", "AI 未生成可识别的能力维度，请重试或检查模型的 JSON 输出能力")
    normalized: list[dict[str, Any]] = []
    ids: set[str] = set()
    total_weight = 0
    for index, source in enumerate(dimensions, start=1):
        if not isinstance(source, dict):
            raise AIValidationError("dimension_type", f"第 {index} 个能力维度不是对象")
        dimension_id = str(_dimension_value(source, "id", "dimension_id", "能力ID", "维度ID", default="") or "").strip()
        if not dimension_id or len(dimension_id) > 64:
            raise AIValidationError("dimension_id", f"第 {index} 个能力维度 ID 无效")
        if dimension_id in ids:
            raise AIValidationError("dimension_duplicate", f"能力维度 ID 重复：{dimension_id}")
        ids.add(dimension_id)
        name = str(_dimension_value(source, "name", "dimension_name", "能力名称", "维度名称", default="") or "").strip()
        definition = str(_dimension_value(source, "definition", "description", "能力定义", "定义", default="") or "").strip()
        try:
            weight = int(_dimension_value(source, "weight", "权重"))
        except (TypeError, ValueError) as exc:
            raise AIValidationError("dimension_weight", f"能力维度 {dimension_id} 的权重无效") from exc
        anchors = _dimension_value(source, "anchors", "scoring_anchors", "评分锚点")
        if not name or not definition or not 1 <= weight <= 100 or not isinstance(anchors, (dict, list)):
            raise AIValidationError("dimension_shape", f"能力维度 {dimension_id} 内容不完整")
        if isinstance(anchors, list):
            normalized_anchors = {
                str(score): str(anchors[score] if score < len(anchors) else "").strip()
                for score in range(6)
            }
        else:
            normalized_anchors = {
                str(score): str(anchors.get(str(score)) or anchors.get(f"{score}分") or "").strip()
                for score in range(6)
            }
        if not all(normalized_anchors.values()):
            raise AIValidationError("anchors", f"能力维度 {dimension_id} 缺少 0–5 分锚点")
        total_weight += weight
        normalized.append(
            {
                "id": dimension_id,
                "name": name,
                "definition": definition,
                "weight": weight,
                "core": _core_flag(_dimension_value(source, "core", "is_core", "是否核心", "核心", default=False)),
                "anchors": normalized_anchors,
            }
        )
    if total_weight != 100:
        raise AIValidationError("profile_weight", f"能力维度权重合计必须为 100，当前为 {total_weight}")
    principles = str(payload.get("evaluation_principles") or profile.get("evaluation_principles") or "").strip()
    raw_guidance = payload.get("decision_guidance") or profile.get("decision_guidance") or {}
    guidance = {
        conclusion: str(raw_guidance.get(conclusion) or "").strip()
        for conclusion in ("推荐", "备选", "不推荐")
    } if isinstance(raw_guidance, dict) else {"推荐": "", "备选": "", "不推荐": ""}
    result = {
        "job_summary": summary,
        "evaluation_principles": principles,
        "decision_guidance": guidance,
        "dimensions": normalized,
    }
    if _contains_forbidden(result):
        raise AIValidationError("forbidden_factor", "岗位标准包含禁止使用的性别、年龄或其他身份因素")
    return result


def validate_profile_conversation_output(output: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(output, dict):
        raise AIValidationError("conversation_type", "AI 对话结果必须是对象")
    assistant_message = str(output.get("assistant_message") or "").strip()
    if not assistant_message:
        raise AIValidationError("conversation_message", "AI 对话结果缺少回复说明")
    profile = output.get("profile")
    if not isinstance(profile, dict):
        raise AIValidationError("conversation_profile", "AI 对话结果缺少岗位标准对象")
    change_summary = output.get("change_summary") or []
    open_questions = output.get("open_questions") or []
    if not isinstance(change_summary, list) or not isinstance(open_questions, list):
        raise AIValidationError("conversation_lists", "AI 对话摘要或待确认问题格式无效")
    return {
        "assistant_message": assistant_message,
        "change_summary": [str(value).strip() for value in change_summary if str(value).strip()],
        "open_questions": [str(value).strip() for value in open_questions if str(value).strip()],
        "profile": copy.deepcopy(profile),
    }


def _line_map(redacted_text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in str(redacted_text or "").splitlines():
        match = re.match(r"^(L\d{4}):\s?(.*)$", line)
        if match:
            result[match.group(1)] = match.group(2)
    return result


def validate_evaluation(
    output: dict[str, Any],
    profile: dict[str, Any],
    redacted_text: str,
) -> EvaluationValidation:
    if not isinstance(output, dict) or _contains_forbidden(output):
        raise AIValidationError("evaluation_forbidden", "AI 结果包含禁止使用的性别、年龄或其他身份因素，或结构无效")
    profile = validate_job_profile(profile)
    expected = {item["id"]: item for item in profile["dimensions"]}
    dimensions = output.get("dimensions")
    if not isinstance(dimensions, list) or len(dimensions) != len(expected):
        raise AIValidationError("evaluation_dimensions", "AI 结果的能力维度数量不匹配")
    lines = _line_map(redacted_text)
    seen: set[str] = set()
    normalized_dimensions: list[dict[str, Any]] = []
    weighted_score = 0.0
    covered_weight = 0
    for item in dimensions:
        if not isinstance(item, dict):
            raise AIValidationError("evaluation_dimension_type", "AI 能力维度不是对象")
        dimension_id = str(item.get("dimension_id") or "")
        if dimension_id not in expected or dimension_id in seen:
            raise AIValidationError("evaluation_dimension_id", f"AI 能力维度无效或重复：{dimension_id}")
        seen.add(dimension_id)
        raw_score = item.get("score")
        if raw_score is None:
            score = None
        elif isinstance(raw_score, bool) or not isinstance(raw_score, int) or not 0 <= raw_score <= 5:
            raise AIValidationError("evaluation_score", f"能力维度 {dimension_id} 分数无效")
        else:
            score = raw_score
        # The model owns this human-readable label. Preserve it instead of
        # forcing a local enum or deriving a status from the numeric score.
        status = str(item.get("status") or "").strip()
        evidence = item.get("evidence")
        if not isinstance(evidence, list):
            raise AIValidationError("evaluation_evidence", f"能力维度 {dimension_id} 证据格式无效")
        normalized_evidence: list[dict[str, str]] = []
        for evidence_item in evidence:
            if not isinstance(evidence_item, dict):
                raise AIValidationError("evaluation_evidence", f"能力维度 {dimension_id} 证据格式无效")
            line_id = str(evidence_item.get("line_id") or "")
            quote = str(evidence_item.get("quote") or "").strip()
            if line_id not in lines or len(quote) < 4 or quote not in lines[line_id]:
                raise AIValidationError("evidence_mismatch", f"能力维度 {dimension_id} 的证据无法在脱敏原文定位")
            normalized_evidence.append({"line_id": line_id, "quote": quote})
        if score is None and normalized_evidence:
            raise AIValidationError("insufficient_with_evidence", f"能力维度 {dimension_id} 信息不足时不应提供能力证据")
        if score is not None and not normalized_evidence:
            raise AIValidationError("score_without_evidence", f"能力维度 {dimension_id} 有分数但没有证据")
        weight = int(expected[dimension_id]["weight"])
        if score is not None:
            weighted_score += weight * score / 5
            covered_weight += weight
        reason = str(item.get("reason") or "").strip()
        if not reason:
            raise AIValidationError("evaluation_dimension_reason", f"能力维度 {dimension_id} 缺少详细打分理由")
        higher_score_gap = str(item.get("higher_score_gap") or "").strip()
        if score != 5 and not higher_score_gap:
            raise AIValidationError("evaluation_score_gap", f"能力维度 {dimension_id} 缺少未达到更高分的说明")
        normalized_dimensions.append(
            {
                "dimension_id": dimension_id,
                "score": score,
                "status": status,
                "reason": reason,
                "anchor_text": "" if score is None else str(expected[dimension_id]["anchors"][str(score)]),
                "higher_score_gap": higher_score_gap,
                "follow_up_question": str(item.get("follow_up_question") or "").strip(),
                "evidence": normalized_evidence,
            }
        )
    overall_score = int(weighted_score + 0.5)
    evidence_coverage = covered_weight
    try:
        supplied_score = int(output.get("overall_score"))
        supplied_coverage = int(output.get("evidence_coverage"))
    except (TypeError, ValueError) as exc:
        raise AIValidationError("evaluation_totals", "AI 综合分或证据覆盖率无效") from exc
    conclusion = str(output.get("conclusion") or "")
    if supplied_score != overall_score or supplied_coverage != evidence_coverage:
        raise AIValidationError("evaluation_totals", "AI 综合分或证据覆盖率与程序复算不一致")
    if conclusion not in VALID_CONCLUSIONS:
        raise AIValidationError("evaluation_conclusion", "AI 结论无效")
    reason = str(output.get("decision_reason") or output.get("reason") or "").strip()
    recommendation_body = re.sub(r"[\r\n]+", " ", str(output.get("recommendation_body") or "")).strip()
    if not reason:
        raise AIValidationError("evaluation_reason", "AI 结果缺少总结理由")
    if len(recommendation_body) > 150:
        raise AIValidationError("recommendation_length", "AI 推荐语正文超过 150 字")
    normalized = copy.deepcopy(output)
    normalized.update(
        {
            "dimensions": normalized_dimensions,
            "overall_score": overall_score,
            "evidence_coverage": evidence_coverage,
            "conclusion": conclusion,
            "reason": reason,
            "decision_reason": reason,
            "strengths": [str(value).strip() for value in (output.get("strengths") or []) if str(value).strip()],
            "risks": [str(value).strip() for value in (output.get("risks") or []) if str(value).strip()],
            "follow_up_questions": [str(value).strip() for value in (output.get("follow_up_questions") or []) if str(value).strip()],
            "recommendation_body": recommendation_body,
        }
    )
    return EvaluationValidation(normalized, overall_score, evidence_coverage, conclusion)
