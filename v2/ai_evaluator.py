from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .ai_prompts import (
    EVALUATION_PROMPT_VERSION,
    PROFILE_CONVERSATION_PROMPT_VERSION,
    PROFILE_PROMPT_VERSION,
    REDACTION_VERSION,
)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def content_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def profile_to_natural_language(profile: dict[str, Any] | None) -> str:
    """Render a structured profile as an HR-editable natural-language standard."""
    source = profile if isinstance(profile, dict) else {}
    lines = ["岗位概述", str(source.get("job_summary") or "（请补充岗位概述）").strip(), "", "评估原则"]
    lines.append(str(source.get("evaluation_principles") or "（由岗位手册及 HR 修改稿确定）").strip())
    lines.extend(["", "结论判断原则"])
    guidance = source.get("decision_guidance") if isinstance(source.get("decision_guidance"), dict) else {}
    for conclusion in ("推荐", "备选", "不推荐"):
        lines.append(f"{conclusion}：{str(guidance.get(conclusion) or '（请补充）').strip()}")
    lines.extend(["", "能力与评分标准"])
    dimensions = source.get("dimensions") if isinstance(source.get("dimensions"), list) else []
    if not dimensions:
        lines.append("（请描述需要评估的能力、教育背景、权重和评分标准）")
    for index, item in enumerate(dimensions, start=1):
        dimension = item if isinstance(item, dict) else {}
        name = str(dimension.get("name") or dimension.get("id") or f"维度{index}").strip()
        weight = dimension.get("weight", "待定")
        core = "核心维度" if bool(dimension.get("core")) else "一般维度"
        lines.extend(
            [
                "",
                f"{index}. {name}（权重 {weight}%，{core}）",
                f"定义：{str(dimension.get('definition') or '（请补充）').strip()}",
                "评分标准：",
            ]
        )
        anchors = dimension.get("anchors")
        if isinstance(anchors, list):
            normalized_anchors = {
                str(score): str(anchors[score] if score < len(anchors) else "").strip()
                for score in range(6)
            }
        elif isinstance(anchors, dict):
            normalized_anchors = {
                str(score): str(anchors.get(str(score)) or anchors.get(f"{score}分") or "").strip()
                for score in range(6)
            }
        else:
            normalized_anchors = {str(score): "" for score in range(6)}
        for score in range(6):
            lines.append(f"{score}分：{normalized_anchors[str(score)] or '（请补充）'}")
    return "\n".join(lines).strip()


def make_cache_key(
    *,
    task_type: str,
    provider_id: str,
    model: str,
    prompt_version: str,
    input_hash: str,
    profile: dict[str, Any] | None = None,
) -> str:
    return content_hash(
        {
            "task_type": task_type,
            "provider_id": provider_id,
            "model": model,
            "prompt_version": prompt_version,
            "redaction_version": REDACTION_VERSION,
            "input_hash": input_hash,
            "profile_hash": content_hash(profile or {}),
        }
    )


def profile_user_prompt(job_name: str, job_material: dict[str, Any]) -> str:
    return (
        "请自行理解以下岗位材料并生成能力画像。根据岗位实际复杂度自主决定能力维度数量，"
        "不要为了凑数拆分或合并无关能力。摘要可选；维度权重合计必须为100，"
        "每个维度给出0到5分完整锚点，并为每个维度提供简短、稳定且唯一的ID。"
        "只返回JSON对象，使用结构：{\"job_summary\":\"可选摘要\",\"dimensions\":["
        "{\"id\":\"稳定ID\",\"name\":\"能力名称\",\"definition\":\"能力定义\","
        "\"weight\":权重整数,\"core\":true或false,\"anchors\":{\"0\":\"...\","
        "\"1\":\"...\",\"2\":\"...\",\"3\":\"...\",\"4\":\"...\",\"5\":\"...\"}}]}。\n"
        f"岗位：{job_name}\n岗位材料：{canonical_json(job_material)}\n"
        f"Prompt版本：{PROFILE_PROMPT_VERSION}"
    )


def evaluation_user_prompt(
    *,
    job_name: str,
    profile: dict[str, Any],
    redacted_resume: str,
) -> str:
    return (
        "请逐维度评估。score只能是0到5的整数或null；status由你根据岗位标准用自然语言给出，"
        "程序会原样展示，不使用本地状态枚举改写；非空分数必须引用脱敏原文中的行号和逐字片段。"
        "综合分为各维度 weight*score/5 之和四舍五入，null按0计；证据覆盖率为有非空分数维度的权重合计。"
        "每个维度必须解释为何得到该分数；未得5分时说明距离更高分还缺什么，并给出可选追问。"
        "请依据岗位标准中的判断指引自主给出结论和详细决策理由，不使用通用固定阈值。"
        "只返回JSON对象，必须包含 dimensions、overall_score、evidence_coverage、conclusion、"
        "decision_reason、strengths、risks、follow_up_questions、recommendation_body。"
        "dimensions每项必须包含dimension_id、score、status、reason、higher_score_gap、"
        "follow_up_question、evidence；evidence每项包含line_id和quote。\n"
        f"岗位：{job_name}\n岗位画像：{canonical_json(profile)}\n"
        "脱敏简历开始：\n"
        f"{redacted_resume}\n"
        "脱敏简历结束。\n"
        f"Prompt版本：{EVALUATION_PROMPT_VERSION}"
    )


def profile_conversation_user_prompt(
    *,
    job_name: str,
    job_material: dict[str, Any],
    current_profile: dict[str, Any],
    messages: list[dict[str, str]],
) -> str:
    return (
        "请结合岗位手册、当前标准和HR对话，回复HR并给出完整的新标准提案。"
        "能力维度数量由岗位复杂度决定；权重合计100；每个维度提供0到5分锚点。"
        "岗位专属判断指引由岗位手册和HR对话确定；可以使用教育背景，"
        "但不得使用性别、年龄、出生信息、民族、婚姻状况或政治面貌。"
        "只返回JSON对象，结构必须为："
        "{\"assistant_message\":\"给HR的回复\",\"change_summary\":[\"修改摘要\"],"
        "\"open_questions\":[\"待确认问题\"],\"profile\":{"
        "\"job_summary\":\"可选摘要\",\"evaluation_principles\":\"岗位评估原则\","
        "\"decision_guidance\":{\"推荐\":\"岗位专属指引\",\"备选\":\"岗位专属指引\","
        "\"不推荐\":\"岗位专属指引\"},\"dimensions\":[{\"id\":\"稳定ID\","
        "\"name\":\"能力名称\",\"definition\":\"定义\",\"weight\":权重整数,"
        "\"core\":true或false,\"anchors\":{\"0\":\"...\",\"1\":\"...\","
        "\"2\":\"...\",\"3\":\"...\",\"4\":\"...\",\"5\":\"...\"}}]}}。\n"
        f"岗位：{job_name}\n"
        f"脱敏岗位材料：{canonical_json(job_material)}\n"
        f"当前标准：{canonical_json(current_profile or {})}\n"
        f"最近对话：{canonical_json(messages[-20:])}\n"
        f"Prompt版本：{PROFILE_CONVERSATION_PROMPT_VERSION}"
    )


def build_ai_recommendation(job_name: str, candidate_name: str, conclusion: str, body: str, *, max_chars: int = 180) -> str:
    prefix = "推荐" if conclusion == "推荐" else "备选推荐"
    clean_body = re.sub(r"[\r\n]+", " ", str(body or "")).strip(" ，,。.;；")
    text = f"{prefix}【{job_name}】候选人{candidate_name}"
    if clean_body:
        text += f"。{clean_body}"
    text = text.rstrip("。") + "。"
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip("，、；。 ") + "…"
    return text
