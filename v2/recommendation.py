from __future__ import annotations

import re
from typing import Any


def _parts(value: Any) -> list[str]:
    text = re.sub(r"[\r\n]+", "；", str(value or ""))
    return [item.strip(" ：:，,。.；;") for item in text.split("；") if item.strip(" ：:，,。.；;") and item.strip() != "无"]


def _compact(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip(" ；;。.")


def compact_recommendation(row: dict[str, Any], max_chars: int = 180) -> str:
    """Build one concise paragraph without using protected demographics for scoring."""
    job = _compact(row.get("岗位") or row.get("job_name") or "目标岗位")
    name = _compact(row.get("候选人姓名") or row.get("name") or "候选人")
    conclusion = _compact(row.get("筛选结论") or row.get("conclusion") or "推荐")
    prefix = "推荐" if conclusion in {"推荐", "已推荐", "已推"} else "备选推荐"
    overview = _compact(row.get("候选人概况") or row.get("summary"))
    points = _parts(row.get("核心匹配点") or row.get("core_points"))[:3]
    risks = _parts(row.get("主要风险/待确认") or row.get("risk"))[:1]

    sentences = [f"{prefix}【{job}】候选人{name}"]
    if overview and overview not in {"基础信息待确认", "待确认"}:
        sentences.append(overview)
    if points:
        sentences.append("核心匹配点为" + "、".join(points))
    else:
        sentences.append("岗位相关能力与经历建议结合面试进一步核实")
    if risks:
        sentences.append("需确认" + risks[0])
    text = "。".join(_compact(item) for item in sentences if _compact(item)) + "。"
    text = re.sub(r"[\r\n]+", "", text)
    text = re.sub(r"。{2,}", "。", text)
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip("，、；。 ") + "…"
    return text


def ensure_compact_recommendation(row: dict[str, Any], *, force: bool = False) -> str:
    current = str(row.get("群推荐语") or row.get("recommendation") or "").strip()
    source = str(row.get("recommendation_source") or "auto")
    if current and source == "manual" and not force:
        return current
    return compact_recommendation(row)
