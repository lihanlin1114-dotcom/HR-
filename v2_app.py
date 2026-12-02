from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pandas as pd
import streamlit as st

from v2.ai_evaluator import profile_to_natural_language
from v2.service import HRV2Service


PROJECT_ROOT = Path(__file__).resolve().parent

st.set_page_config(
    page_title="Testin HR 简历筛选助手 V2",
    page_icon="🧭",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
      :root { --brand:#165DFF; --ink:#17233D; --muted:#667085; --line:#E6EAF0; }
      .stApp { background: #F6F8FB; color: var(--ink); }
      [data-testid="stSidebar"] { background: linear-gradient(180deg,#0B1F3A 0%,#102A4C 100%); }
      [data-testid="stSidebar"] * { color: #F8FAFC !important; }
      [data-testid="stMetric"] { background:#fff; border:1px solid var(--line); border-radius:14px; padding:16px; box-shadow:0 4px 16px rgba(16,42,76,.05); }
      .v2-hero { background:linear-gradient(135deg,#0B1F3A,#165DFF); border-radius:18px; padding:24px 28px; color:white; margin-bottom:22px; }
      .v2-hero h1 { margin:0 0 6px 0; font-size:28px; color:white; }
      .v2-hero p { margin:0; color:#DCE7FF; }
      .v2-card { background:#fff; border:1px solid var(--line); border-radius:14px; padding:18px; margin-bottom:14px; }
      .v2-tag { display:inline-block; padding:3px 9px; border-radius:999px; background:#E8F1FF; color:#165DFF; font-size:12px; margin-right:6px; }
      div[data-testid="stDataFrame"] { border:1px solid var(--line); border-radius:12px; overflow:hidden; }
      .stButton>button { border-radius:9px; font-weight:600; }
      h1,h2,h3 { color:var(--ink); letter-spacing:-.01em; }
    </style>
    """,
    unsafe_allow_html=True,
)


SERVICE_CACHE_VERSION = "schema-v5-ai-only-v3-ai-status"


@st.cache_resource(show_spinner="正在初始化 V2 数据库并迁移历史结果…")
def get_service(cache_version: str) -> HRV2Service:
    del cache_version  # The version is part of the Streamlit cache key.
    return HRV2Service(PROJECT_ROOT)


service = get_service(SERVICE_CACHE_VERSION)
NAV_PAGES = ["数据看板", "批量筛选", "候选人复核", "推送中心", "岗位与规则", "日志与回滚", "系统设置"]

st.session_state.setdefault("batch_upload_generation", 0)
st.session_state.setdefault("batch_upload_flash", "")
st.session_state.setdefault("candidate_delete_generation", 0)
st.session_state.setdefault("candidate_delete_flash", None)
st.session_state.setdefault("push_batch_job_filter", "全部岗位")
st.session_state.setdefault("push_batch_conclusion_filter", "全部结论")
st.session_state.setdefault("push_batch_selection", [])
st.session_state.setdefault("push_batch_confirmed", False)


def hero(title: str, subtitle: str) -> None:
    st.markdown(f'<div class="v2-hero"><h1>{title}</h1><p>{subtitle}</p></div>', unsafe_allow_html=True)


def notify_error(exc: Exception) -> None:
    st.error(str(exc), icon="🚫")


def jobs() -> list[dict]:
    return service.list_jobs()


def reset_push_batch_filters() -> None:
    st.session_state["push_batch_selection"] = []
    st.session_state["push_batch_confirmed"] = False


def reset_push_batch_confirmation() -> None:
    st.session_state["push_batch_confirmed"] = False


def select_all_push_batch(candidate_ids: list[str]) -> None:
    st.session_state["push_batch_selection"] = list(candidate_ids)
    st.session_state["push_batch_confirmed"] = False


with st.sidebar:
    st.markdown("## Testin HR V2")
    st.caption("云端 AI 建议、人工最终决策")
    requested_page = st.query_params.get("page", "数据看板")
    initial_page = requested_page if requested_page in NAV_PAGES else "数据看板"
    page = st.radio(
        "导航",
        NAV_PAGES,
        index=NAV_PAGES.index(initial_page),
        label_visibility="collapsed",
    )
    st.divider()
    dashboard_brief = service.dashboard()
    st.caption(f"历史候选人：{dashboard_brief['total']} 人")
    st.caption(f"数据库：{service.db.path.name}")
    st.caption("自动推送：默认关闭")


if page == "数据看板":
    hero("招聘数据看板", "从 AI 能力评估、人工复核到企业微信推送的统一视图")
    job_names = [item["name"] for item in jobs()]
    selected_job = st.selectbox("岗位筛选", ["全部岗位", *job_names], label_visibility="collapsed")
    data = service.dashboard("" if selected_job == "全部岗位" else selected_job)
    conclusions = data["by_conclusion"]
    reviews = data["by_review"]
    pushes = data["by_push"]
    cols = st.columns(5)
    cols[0].metric("候选人总数", data["total"])
    cols[1].metric("推荐/已推荐", conclusions.get("推荐", 0) + conclusions.get("已推荐", 0))
    cols[2].metric("待复核", reviews.get("待复核", 0))
    cols[3].metric("不推荐", conclusions.get("不推荐", 0))
    cols[4].metric("推送成功", pushes.get("成功", 0))
    ai_stats = service.ai_usage_stats()
    with st.container(border=True):
        st.markdown("#### 云端 AI 运行状态")
        ai_cols = st.columns(5)
        ai_cols[0].metric("评估总数", ai_stats["total"])
        ai_cols[1].metric("成功", ai_stats["succeeded"])
        ai_cols[2].metric("无效/失败", ai_stats["invalid"] + ai_stats["failed"])
        ai_cols[3].metric("缓存命中", ai_stats["cache_hits"])
        ai_cols[4].metric("累计 Token", ai_stats["total_tokens"])
    left, right = st.columns([1.35, 1])
    with left:
        st.subheader("岗位处理分布")
        frame = pd.DataFrame(data["by_job"])
        if not frame.empty:
            st.bar_chart(frame.set_index("job_name")[["total", "recommended", "rejected"]], height=360)
        else:
            st.info("暂无数据")
    with right:
        st.subheader("结论分布")
        conclusion_frame = pd.DataFrame(
            [{"结论": key, "人数": value} for key, value in conclusions.items()]
        )
        if not conclusion_frame.empty:
            st.bar_chart(conclusion_frame.set_index("结论"), height=360)
    trend_col, reason_col = st.columns([1.35, 1])
    with trend_col:
        st.subheader("处理趋势")
        trend_frame = pd.DataFrame(data["trends"])
        if not trend_frame.empty:
            st.line_chart(trend_frame.set_index("day")[["total", "recommended"]], height=280)
        else:
            st.info("暂无趋势数据")
    with reason_col:
        st.subheader("AI 决策理由与风险")
        reason_frame = pd.DataFrame(data["top_reject_reasons"])
        if not reason_frame.empty:
            st.bar_chart(reason_frame.set_index("reason"), height=280)
        else:
            st.info("暂无 AI 决策理由")
    st.subheader("最近批次")
    batch_frame = pd.DataFrame(data["batches"])
    if not batch_frame.empty:
        st.dataframe(
            batch_frame[["id", "job_name", "status", "total", "processed", "recommended", "review_required", "failed", "created_at"]],
            width="stretch",
            hide_index=True,
        )
    else:
        st.info("尚未通过 V2 创建批次")


elif page == "批量筛选":
    hero("PDF 批量 AI 筛选", "仅使用已发布的岗位 AI 标准；异常文件进入人工复核，不会回退本地规则")
    if flash := st.session_state.pop("batch_upload_flash", ""):
        st.success(flash)
    active_jobs = jobs()
    readiness_by_job = {item["name"]: service.ai_job_readiness(item["name"]) for item in active_jobs}
    ready_jobs = [item for item in active_jobs if readiness_by_job[item["name"]]["can_enable_ai"]]
    blocked_jobs = [item for item in active_jobs if not readiness_by_job[item["name"]]["can_enable_ai"]]
    left, right = st.columns([1, 2])
    with left:
        if ready_jobs:
            job_name = st.selectbox("目标岗位", [item["name"] for item in ready_jobs], key="batch_job_name")
            selected_job = next(item for item in ready_jobs if item["name"] == job_name)
            uploaded = st.file_uploader(
                "选择 PDF 简历",
                type=["pdf"],
                accept_multiple_files=True,
                key=f"batch_pdf_upload_{st.session_state['batch_upload_generation']}",
            )
            st.caption("文件按 SHA-256 去重；原始 PDF 归档后不删除。")
            start = st.button("开始批量 AI 筛选", type="primary", width="stretch", disabled=not uploaded)
        else:
            job_name = ""
            selected_job = {}
            uploaded = []
            start = False
            st.error("当前没有可筛选岗位。请先完成云端配置，并在岗位工作台发布 AI 评估标准。")
    with right:
        st.markdown(
            '<div class="v2-card"><b>处理引擎：云端 AI（唯一模式）</b><br>'
            '<span class="v2-tag">PDF 校验</span><span class="v2-tag">重复检测</span>'
            '<span class="v2-tag">AI 维度评估</span><span class="v2-tag">待人工复核</span><br><br>'
            '学历、学校与教育经历可按岗位标准参与 AI 评估；性别、年龄和出生信息不会发送给 AI。</div>',
            unsafe_allow_html=True,
        )
        if selected_job:
            providers = [item for item in service.list_ai_providers() if item["enabled"]]
            if providers:
                provider = providers[0]
                active_profile = next((item for item in service.list_job_profiles(job_name) if item["status"] == "active"), None)
                st.caption(
                    f"模型：{provider['model']}｜标准版本：v{(active_profile or {}).get('version', '-')}｜"
                    f"外发授权：{'已确认' if provider['data_egress_approved'] else '未确认'}"
                )
        if blocked_jobs:
            with st.expander(f"{len(blocked_jobs)} 个岗位尚未就绪"):
                for item in blocked_jobs:
                    state = readiness_by_job[item["name"]]
                    missing = [
                        label for label, passed in (
                            ("供应商", state["provider_enabled"]),
                            ("外发授权", state["data_egress_approved"]),
                            ("API Key", state["api_key_configured"]),
                            ("已发布标准", state["active_profile"]),
                        ) if not passed
                    ]
                    st.caption(f"{item['name']}：缺少{'、'.join(missing)}")
    if start:
        started_at = time.perf_counter()
        progress_bar = st.progress(0, text="正在创建批次…")
        status_box = st.empty()

        def on_progress(state: dict) -> None:
            percent = int(state["processed"] / max(1, state["total"]) * 100)
            progress_bar.progress(percent, text=f"{state['processed']}/{state['total']} · {state['current_file']}")
            status_box.info(
                f"成功 {state['succeeded']}｜推荐 {state['recommended']}｜待复核 {state['review_required']}｜失败 {state['failed']}｜耗时 {time.perf_counter() - started_at:.1f} 秒"
            )

        try:
            result = service.import_pdf_bytes(
                job_name,
                [(item.name, item.getvalue()) for item in uploaded],
                progress=on_progress,
            )
            progress_bar.progress(100, text="批次处理完成")
            st.session_state["batch_upload_flash"] = (
                f"批次 {result['id']}：成功 {result['succeeded']}，推荐 {result['recommended']}，待复核 {result['review_required']}，失败 {result['failed']}，耗时 {time.perf_counter() - started_at:.1f} 秒"
            )
            st.session_state["batch_upload_generation"] += 1
            st.rerun()
        except Exception as exc:
            notify_error(exc)
    st.subheader("历史批次")
    batch_frame = pd.DataFrame(service.recent_batches(50))
    if not batch_frame.empty:
        st.dataframe(batch_frame, width="stretch", hide_index=True)
        retryable = batch_frame[batch_frame["failed"] > 0]
        if not retryable.empty:
            retry_options = {
                f"{row['created_at']}｜{row['job_name']}｜失败 {row['failed']}｜{row['id'][-8:]}": row["id"]
                for _, row in retryable.iterrows()
            }
            retry_batch = st.selectbox("失败文件重试", list(retry_options))
            if st.button("重试该批次失败文件"):
                try:
                    result = service.retry_failed_batch(retry_options[retry_batch])
                    st.success(f"已创建重试批次 {result['id']}，失败 {result['failed']} 条")
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)


elif page == "候选人复核":
    hero("候选人复核", "AI 提供详细建议，人工修改立即入库并锁定；AI 重评不会覆盖受保护内容")
    if delete_flash := st.session_state.pop("candidate_delete_flash", None):
        if delete_flash["level"] == "warning":
            st.warning(delete_flash["message"])
        else:
            st.success(delete_flash["message"])
    job_names = [item["name"] for item in jobs()]
    c1, c2, c3, c4 = st.columns(4)
    filter_job = c1.selectbox("岗位", ["全部", *job_names])
    filter_conclusion = c2.selectbox("结论", ["全部", "推荐", "备选", "不推荐", "已推荐"])
    filter_review = c3.selectbox("复核状态", ["全部", "待复核", "已通过", "已驳回"])
    search = c4.text_input("搜索", placeholder="姓名或文件名")
    candidates = service.list_candidates(
        job_name="" if filter_job == "全部" else filter_job,
        conclusion="" if filter_conclusion == "全部" else filter_conclusion,
        review_status="" if filter_review == "全部" else filter_review,
        search=search,
    )
    table = pd.DataFrame(
        [
            {
                "ID": item["id"],
                "岗位": item["job_name"],
                "姓名": item["name"],
                "结论": item["conclusion"],
                "分数": item["score"],
                "复核": item["review_status"],
                "AI状态": item.get("ai_status", "not_requested"),
                "结论来源": item.get("decision_source", "legacy_removed"),
                "推送": item["push_status"],
                "文件": item["file_name"],
                "更新时间": item["updated_at"],
            }
            for item in candidates
        ]
    )
    if table.empty:
        st.info("没有符合条件的候选人")
    else:
        candidate_signature = hashlib.sha256(
            "|".join(str(value) for value in table["ID"].tolist()).encode("utf-8")
        ).hexdigest()[:16]
        selection_event = st.dataframe(
            table.drop(columns=["ID"]),
            width="stretch",
            hide_index=True,
            height=330,
            on_select="rerun",
            selection_mode="multi-row",
            key=f"candidate_delete_selection_{st.session_state['candidate_delete_generation']}_{candidate_signature}",
        )
        selected_rows = [
            index for index in selection_event.selection.rows if isinstance(index, int) and 0 <= index < len(table)
        ]
        selected_for_deletion = [str(table.iloc[index]["ID"]) for index in selected_rows]
        if selected_for_deletion:
            try:
                delete_preview = service.preview_candidate_deletion(selected_for_deletion)
            except Exception as exc:
                notify_error(exc)
            else:
                with st.container(border=True):
                    st.subheader("永久删除已选候选人")
                    st.dataframe(
                        pd.DataFrame(delete_preview["candidates"])[
                            ["name", "job_name", "file_name", "push_status", "external_message_remains"]
                        ].rename(
                            columns={
                                "name": "姓名",
                                "job_name": "岗位",
                                "file_name": "文件",
                                "push_status": "推送状态",
                                "external_message_remains": "企微消息仍保留",
                            }
                        ),
                        hide_index=True,
                        width="stretch",
                    )
                    st.caption(
                        f"共 {delete_preview['found']} 人；受管文件 {delete_preview['managed_files']} 份；"
                        f"可永久删除 {delete_preview['deletable_files']} 份；共享文件保留 {delete_preview['shared_files_retained']} 份。"
                    )
                    if delete_preview["unmanaged_files_retained"]:
                        st.info("历史 Excel、备份和 V1 外部来源文件不属于 V2 受管删除范围，将保持不变。")
                    if delete_preview["external_messages_remaining"]:
                        st.error(
                            f"其中 {delete_preview['external_messages_remaining']} 人已向企业微信发送过文字或 PDF。"
                            "删除本地数据不会撤回群内历史消息。"
                        )
                    if delete_preview["running_candidates"]:
                        st.warning("所选人员包含运行中批次，必须等待批次结束后再删除。")

                    selected_delete_signature = hashlib.sha256(
                        "|".join(selected_for_deletion).encode("utf-8")
                    ).hexdigest()[:16]
                    permanent_confirmed = st.checkbox(
                        "我确认永久删除上述候选人的本地业务数据和受管 PDF，此操作不可恢复。",
                        key=f"candidate_delete_permanent_confirm_{selected_delete_signature}",
                    )
                    delete_submitted = st.button(
                        "永久删除已选候选人",
                        type="primary",
                        icon=":material/delete_forever:",
                        key=f"candidate_delete_submit_{selected_delete_signature}",
                        disabled=(not permanent_confirmed or bool(delete_preview["running_candidates"])),
                        width="stretch",
                    )
                    if delete_submitted:
                        try:
                            delete_result = service.delete_candidates(
                                selected_for_deletion,
                                confirmed=True,
                                acknowledge_external=bool(delete_preview["external_messages_remaining"]),
                            )
                            reset_push_batch_filters()
                            st.session_state["candidate_delete_generation"] += 1
                            message = (
                                f"已永久删除 {delete_result['deleted']} 名候选人的本地记录，"
                                f"清理 {delete_result['deleted_files']} 份受管文件。"
                            )
                            if delete_result["shared_files_retained"]:
                                message += f" {delete_result['shared_files_retained']} 份共享文件仍供其他候选人使用。"
                            if delete_result["external_messages_remaining"]:
                                message += " 企业微信群中的既有消息未撤回。"
                            level = "warning" if delete_result["cleanup_pending"] else "success"
                            if delete_result["cleanup_pending"]:
                                message += " 文件已移出业务目录，但暂存区清理失败，请检查日志。"
                            st.session_state["candidate_delete_flash"] = {"level": level, "message": message}
                            st.rerun()
                        except Exception as exc:
                            notify_error(exc)
        options = {f"{row['姓名']}｜{row['岗位']}｜{row['文件']}｜{row['ID'][-8:]}": row["ID"] for _, row in table.iterrows()}
        approve_options = {
            label: candidate_id
            for label, candidate_id in options.items()
            if (service.get_candidate(candidate_id) or {}).get("conclusion") in {"推荐", "已推荐"}
        }
        selected_for_approval = st.multiselect("批量通过人工复核", list(approve_options))
        if st.button("批量标记为已通过", disabled=not selected_for_approval):
            result = service.bulk_approve([approve_options[label] for label in selected_for_approval])
            st.success(f"已通过 {result['count']} 人；未发送任何企业微信消息")
            st.rerun()
        with st.expander("历史候选人按需 AI 重评", expanded=False):
            ai_labels = st.multiselect(
                "选择候选人",
                list(options),
                key="candidate_bulk_ai_selection",
                help="只对明确选择的候选人发送脱敏简历；人工锁定和已推送内容不会被覆盖。",
            )
            ai_confirmed = st.checkbox(
                "我确认对以上候选人发起云端 AI 评估",
                key="candidate_bulk_ai_confirmed",
            )
            if st.button(
                "开始批量 AI 重评",
                key="candidate_bulk_ai_submit",
                disabled=not ai_labels or not ai_confirmed,
                icon=":material/psychology:",
            ):
                try:
                    result = service.bulk_evaluate_candidates(
                        [options[label] for label in ai_labels],
                        confirmed=True,
                    )
                    st.success(f"AI 评估成功 {result['count']} 人，未成功 {len(result['failed'])} 人")
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)
        selected_label = st.selectbox("打开候选人详情", list(options))
        candidate = service.get_candidate(options[selected_label])
        if candidate:
            fields = candidate["fields"]
            latest_ai = service.get_ai_evaluation(candidate_id=candidate["id"])
            ai_result = (latest_ai or {}).get("result") or {}
            with st.container(border=True):
                metric_row = st.columns(4)
                metric_row[0].metric("当前总分", candidate["score"])
                metric_row[1].metric("当前结论", candidate["conclusion"])
                metric_row[2].metric("AI 状态", candidate.get("ai_status") or "not_requested")
                metric_row[3].metric("结论来源", candidate.get("decision_source") or "legacy_removed")
                if ai_result.get("decision_reason"):
                    st.markdown(f"**AI 综合判断理由：** {ai_result['decision_reason']}")
                if latest_ai:
                    st.caption(
                        f"最新 AI 评估：{latest_ai['model'] or '未记录模型'}｜"
                        f"AI 分数 {latest_ai['overall_score']}｜结论 {latest_ai['conclusion'] or '无有效结论'}｜"
                        f"证据覆盖 {latest_ai['evidence_coverage']}%"
                    )
            left, right = st.columns([1.15, 1])
            with left:
                st.subheader("人工复核表")
                with st.form(f"review_{candidate['id']}"):
                    name = st.text_input("候选人姓名", candidate["name"])
                    fc1, fc2, fc3 = st.columns(3)
                    conclusion = fc1.selectbox(
                        "筛选结论",
                        ["推荐", "备选", "不推荐", "已推荐"],
                        index=["推荐", "备选", "不推荐", "已推荐"].index(candidate["conclusion"]),
                    )
                    score = fc2.number_input("岗位匹配分", 0, 100, int(candidate["score"]))
                    review_status = fc3.selectbox(
                        "复核状态",
                        ["待复核", "已通过", "已驳回"],
                        index=["待复核", "已通过", "已驳回"].index(candidate["review_status"]),
                    )
                    overview = st.text_area("候选人概况", fields.get("候选人概况", ""), height=90)
                    core = st.text_area("核心匹配点", fields.get("核心匹配点", ""), height=110)
                    risk = st.text_area("主要风险/待确认", fields.get("主要风险/待确认", ""), height=110)
                    recommendation = st.text_area("一段式群推荐语", candidate["recommendation"], height=130, max_chars=180)
                    candidate_job = next(item for item in jobs() if item["name"] == candidate["job_name"])
                    auto_confirm = False
                    if candidate_job["auto_push"]:
                        auto_confirm = st.checkbox(
                            f"保存且通过后立即发送到“{candidate_job['group_name'] or '未配置群'}”（我已核对推荐语和 PDF）",
                            value=False,
                        )
                    sf1, sf2 = st.columns(2)
                    saved = sf1.form_submit_button("保存人工修改", type="primary", width="stretch")
                    save_and_rescreen = sf2.form_submit_button("保存并追加 AI 重评", width="stretch")
                if saved or save_and_rescreen:
                    try:
                        updated = service.update_candidate(
                            candidate["id"],
                            {
                                "候选人姓名": name,
                                "筛选结论": conclusion,
                                "岗位匹配分": score,
                                "review_status": review_status,
                                "候选人概况": overview,
                                "核心匹配点": core,
                                "主要风险/待确认": risk,
                                "群推荐语": recommendation,
                            },
                        )
                        if save_and_rescreen:
                            updated = service.rescreen_candidate(candidate["id"])
                        if auto_confirm:
                            if updated["review_status"] != "已通过":
                                raise ValueError("自动推送要求复核状态为“已通过”")
                            push_result = service.push_candidate(candidate["id"], confirmed=True)
                            if push_result.get("status") != "成功":
                                st.warning(f"人工修改已保存；推送状态为 {push_result.get('status')}，请到推送中心重试")
                            else:
                                st.success("人工修改已保存，推荐语和 PDF 已发送")
                        else:
                            suffix = "；已追加最新 AI 评估" if save_and_rescreen else ""
                            st.success(f"人工修改已保存并锁定{suffix}；未发送企业微信消息")
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)
                action_columns = st.columns(3)
                if action_columns[0].button("AI 重新评估", width="stretch"):
                    try:
                        service.rescreen_candidate(candidate["id"])
                        st.success("已保存最新 AI 评估；人工锁定或已推送字段未覆盖")
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)
                recommendation_column = action_columns[-1]
                if action_columns[1].button("强制刷新 AI", width="stretch"):
                    try:
                        service.evaluate_candidate(candidate["id"], force_refresh=True)
                        st.success("已绕过缓存生成新评估；人工字段未覆盖")
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)
                if recommendation_column.button("重新生成推荐语", width="stretch"):
                    try:
                        service.regenerate_recommendation(candidate["id"])
                        st.success("推荐语已重新生成")
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)
            with right:
                st.subheader("简历预览")
                pdf_path = Path(candidate["current_file"])
                pdf_exists = pdf_path.is_file()
                is_pdf = pdf_path.suffix.lower() == ".pdf"
                if not pdf_exists:
                    st.warning("PDF 文件路径失效，无法预览或下载。")
                elif not is_pdf:
                    st.warning("当前文件不是 PDF，无法内嵌预览。")
                else:
                    try:
                        st.pdf(
                            pdf_path,
                            height=800,
                            key=f"candidate_pdf_{candidate['id']}_{candidate['resume_hash']}",
                        )
                    except Exception:
                        st.warning("PDF 无法内嵌预览，可使用下方备用下载。")
                if pdf_exists:
                    try:
                        pdf_bytes = pdf_path.read_bytes()
                    except OSError:
                        st.warning("本地文件无法读取，备用下载不可用。")
                    else:
                        st.download_button(
                            "下载原始 PDF（备用）",
                            pdf_bytes,
                            file_name=pdf_path.name,
                            mime="application/pdf" if is_pdf else "application/octet-stream",
                            width="stretch",
                        )
                st.caption(f"版本 {candidate['version']} · 文件哈希 {candidate['resume_hash'][:16]}…")
                with st.expander("筛选解释"):
                    st.json(candidate["explanation"], expanded=False)
                ai_evaluation = latest_ai
                if ai_evaluation:
                    with st.expander("AI 能力评估", expanded=True):
                        st.caption(
                            f"状态 {ai_evaluation['status']}｜模型 {ai_evaluation['model'] or '未记录'}｜"
                            f"分数 {ai_evaluation['overall_score']}｜证据覆盖 {ai_evaluation['evidence_coverage']}%｜"
                            f"缓存 {'命中' if ai_evaluation['cache_hit'] else '未命中'}"
                        )
                        dimensions = (ai_evaluation.get("result") or {}).get("dimensions") or []
                        result = ai_evaluation.get("result") or {}
                        if result.get("decision_reason"):
                            st.markdown(f"**综合判断：** {result['decision_reason']}")
                        summary_columns = st.columns(3)
                        summary_columns[0].markdown("**优势**\n\n" + ("；".join(result.get("strengths") or []) or "无"))
                        summary_columns[1].markdown("**风险**\n\n" + ("；".join(result.get("risks") or []) or "无"))
                        summary_columns[2].markdown("**待核实问题**\n\n" + ("；".join(result.get("follow_up_questions") or []) or "无"))
                        if dimensions:
                            dimension_rows = []
                            for item in dimensions:
                                evidence = "；".join(
                                    f"{value.get('line_id')}：{value.get('quote')}"
                                    for value in item.get("evidence") or []
                                )
                                dimension_rows.append(
                                    {
                                        "能力维度": item.get("dimension_id"),
                                        "分数": "信息不足" if item.get("score") is None else item.get("score"),
                                        "状态": item.get("status"),
                                        "对应评分锚点": item.get("anchor_text"),
                                        "理由": item.get("reason"),
                                        "未达到更高分原因": item.get("higher_score_gap"),
                                        "建议追问": item.get("follow_up_question"),
                                        "原文证据": evidence,
                                    }
                                )
                            st.dataframe(pd.DataFrame(dimension_rows), hide_index=True, width="stretch")
                        elif ai_evaluation.get("error_message"):
                            st.warning(ai_evaluation["error_message"])
                revisions = service.candidate_revisions(candidate["id"])
                if revisions:
                    with st.expander("修改历史"):
                        for revision in revisions[:10]:
                            st.caption(f"v{revision['version']} · {revision['reason']} · {revision['created_at']}")
                            if st.button("恢复此版本之前", key=revision["id"]):
                                service.restore_revision(candidate["id"], revision["id"])
                                st.rerun()


elif page == "岗位与规则":
    hero("AI 岗位评估标准工作台", "岗位手册提供事实背景，HR 通过持久化对话与云端 AI 共同制定并发布岗位专属标准")
    if flash := st.session_state.pop("job_management_flash", ""):
        st.success(flash)

    with st.expander(":material/add: 新增岗位", expanded=False):
        st.caption("新岗位会写入岗位手册，初始状态为“待制定 AI 标准”；不会创建本地规则或自动处理历史简历。")
        with st.form("create_job_form"):
            name_col, display_col = st.columns(2)
            new_job_name = name_col.text_input(
                "系统岗位名 *",
                key="new_job_name",
                help="同时作为 Excel Sheet 名和系统唯一标识，创建后不可修改。",
            )
            new_display_name = display_col.text_input("岗位显示名称 *", key="new_job_display_name")
            new_jd = st.text_area("岗位 JD *", height=180, key="new_job_jd")
            info1, info2, info3 = st.columns(3)
            new_headcount = info1.text_input("人数", key="new_job_headcount")
            new_onboard_time = info2.text_input("到岗时间", key="new_job_onboard_time")
            new_job_type = info3.text_input("岗位性质", key="new_job_type")
            info4, info5 = st.columns(2)
            new_location = info4.text_input("工作地点", key="new_job_location")
            new_salary = info5.text_input("薪酬区间", key="new_job_salary")
            new_screening = st.text_area("岗位筛选说明", key="new_job_screening")
            notes1, notes2 = st.columns(2)
            new_elimination = notes1.text_area("手册中的不适配说明", key="new_job_elimination")
            new_bonus_notes = notes2.text_area("手册中的重点经验", key="new_job_bonus_notes")
            new_recommendation_notes = st.text_area("推荐说明", key="new_job_recommendation_notes")
            new_activate = st.toggle("创建后立即启用", value=True, key="new_job_activate")
            new_confirmed = st.checkbox(
                "我已核对岗位信息，确认写入岗位手册",
                key="new_job_confirmed",
            )
            create_submitted = st.form_submit_button("创建岗位", type="primary", width="stretch")
        if create_submitted:
            if not new_confirmed:
                st.warning("请先勾选确认，再创建岗位")
            else:
                try:
                    result = service.create_job(
                        {
                            "job_name": new_job_name,
                            "display_name": new_display_name,
                            "jd": new_jd,
                            "headcount": new_headcount,
                            "onboard_time": new_onboard_time,
                            "job_type": new_job_type,
                            "location": new_location,
                            "salary_range": new_salary,
                            "screening_requirements": new_screening,
                            "elimination_items": new_elimination,
                            "bonus_items": new_bonus_notes,
                            "recommendation_notes": new_recommendation_notes,
                        },
                        activate=bool(new_activate),
                    )
                    st.session_state["ai_standard_job_selection"] = result["job"]["name"]
                    st.session_state["job_management_flash"] = (
                        f"岗位“{result['job']['name']}”已创建，当前待制定并发布 AI 评估标准。"
                    )
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)

    st.subheader("岗位启用与隐藏")
    job_catalog = service.list_job_catalog()
    catalog_rows = [
        {
            "岗位": item["job_name"],
            "岗位名称": item["display_name"],
            "来源 Sheet": item["source_sheet"],
            "Excel 状态": item["sheet_state"],
            "系统状态": "已启用" if item["system_active"] else "已隐藏",
            "结构校验": "有效" if item["structurally_valid"] else item["reason"],
        }
        for item in job_catalog
    ]
    st.dataframe(pd.DataFrame(catalog_rows), width="stretch", hide_index=True)

    enable_options = {
        item["job_name"]: item
        for item in job_catalog
        if item["structurally_valid"] and not item["system_active"]
    }
    hide_options = {
        item["job_name"]: item
        for item in job_catalog
        if item["system_active"]
    }
    for selection_key, confirmation_key, allowed in (
        ("job_activation_enable_selection", "job_activation_enable_confirmed", enable_options),
        ("job_activation_hide_selection", "job_activation_hide_confirmed", hide_options),
    ):
        current_selection = list(st.session_state.get(selection_key, []))
        valid_selection = [name for name in current_selection if name in allowed]
        if valid_selection != current_selection:
            st.session_state[selection_key] = valid_selection
            st.session_state[confirmation_key] = False
    enable_col, hide_col = st.columns(2)
    with enable_col:
        with st.form("enable_jobs_form"):
            enable_selection = st.multiselect(
                "启用岗位",
                list(enable_options),
                format_func=lambda name: f"{name}｜{enable_options[name]['display_name']}｜{enable_options[name]['sheet_state']}",
                key="job_activation_enable_selection",
            )
            if enable_selection:
                st.caption(f"将启用：{'、'.join(enable_selection)}")
            enable_confirmed = st.checkbox(
                "我已核对以上岗位，将其加入业务页面",
                key="job_activation_enable_confirmed",
            )
            enable_submitted = st.form_submit_button(
                "确认启用",
                type="primary",
                width="stretch",
            )
        if enable_submitted:
            if not enable_selection:
                st.warning("请先选择需要启用的岗位")
            elif not enable_confirmed:
                st.warning("请先勾选确认，再启用岗位")
            else:
                try:
                    service.update_job_activation(enable_selection, True)
                    st.success(f"已启用 {len(enable_selection)} 个岗位")
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)
    with hide_col:
        with st.form("hide_jobs_form"):
            hide_selection = st.multiselect(
                "隐藏岗位",
                list(hide_options),
                format_func=lambda name: f"{name}｜{hide_options[name]['display_name']}",
                key="job_activation_hide_selection",
            )
            if hide_selection:
                st.caption(f"将从四个业务页面隐藏：{'、'.join(hide_selection)}；历史数据仍完整保留")
            hide_confirmed = st.checkbox(
                "我已确认隐藏以上岗位",
                key="job_activation_hide_confirmed",
            )
            hide_submitted = st.form_submit_button(
                "确认隐藏",
                width="stretch",
            )
        if hide_submitted:
            if not hide_selection:
                st.warning("请先选择需要隐藏的岗位")
            elif not hide_confirmed:
                st.warning("请先勾选确认，再隐藏岗位")
            else:
                try:
                    service.update_job_activation(hide_selection, False)
                    st.success(f"已隐藏 {len(hide_selection)} 个岗位，所有数据均已保留")
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)

    st.divider()
    st.subheader("岗位信息与 AI 标准")
    job_list = service.list_jobs(active_only=False)
    if not job_list:
        st.info("岗位手册中暂无可配置岗位")
        st.stop()
    jobs_by_name = {item["name"]: item for item in job_list}
    if st.session_state.get("ai_standard_job_selection") not in jobs_by_name:
        st.session_state["ai_standard_job_selection"] = next(iter(jobs_by_name))
    job_name = st.selectbox(
        "选择岗位",
        list(jobs_by_name),
        format_func=lambda name: f"{name}{'' if jobs_by_name[name]['active'] else '（已隐藏）'}",
        key="ai_standard_job_selection",
    )
    job = jobs_by_name[job_name]
    meta = job["metadata"]
    readiness = service.ai_job_readiness(job_name)
    standard_status = "可进行 AI 筛选" if readiness["can_enable_ai"] and job["active"] else "待完成 AI 标准或云端配置"
    st.caption(f"系统岗位名：{job_name}（不可修改）｜来源 Sheet：{job.get('source_sheet') or job_name}｜{standard_status}")

    with st.expander("编辑岗位手册信息", expanded=True):
        with st.form(f"job_details_{job_name}_{job['version']}"):
            detail_display_name = st.text_input("岗位显示名称 *", job["display_name"], key=f"detail_display_{job_name}_{job['version']}")
            detail_jd = st.text_area("岗位 JD *", meta.get("jd", ""), height=180, key=f"detail_jd_{job_name}_{job['version']}")
            detail1, detail2, detail3 = st.columns(3)
            detail_headcount = detail1.text_input("人数", meta.get("headcount", ""), key=f"detail_headcount_{job_name}_{job['version']}")
            detail_onboard = detail2.text_input("到岗时间", meta.get("onboard_time", ""), key=f"detail_onboard_{job_name}_{job['version']}")
            detail_type = detail3.text_input("岗位性质", meta.get("job_type", ""), key=f"detail_type_{job_name}_{job['version']}")
            detail4, detail5 = st.columns(2)
            detail_location = detail4.text_input("工作地点", meta.get("location", ""), key=f"detail_location_{job_name}_{job['version']}")
            detail_salary = detail5.text_input("薪酬区间", meta.get("salary_range", ""), key=f"detail_salary_{job_name}_{job['version']}")
            detail_screening = st.text_area("岗位筛选说明", meta.get("screening_requirements", ""), key=f"detail_screening_{job_name}_{job['version']}")
            detail6, detail7 = st.columns(2)
            detail_elimination = detail6.text_area("手册中的不适配说明", meta.get("elimination_items", ""), key=f"detail_elimination_{job_name}_{job['version']}")
            detail_bonus = detail7.text_area("手册中的重点经验", meta.get("bonus_items", ""), key=f"detail_bonus_{job_name}_{job['version']}")
            detail_recommendation = st.text_area("推荐说明", meta.get("recommendation_notes", ""), key=f"detail_recommendation_{job_name}_{job['version']}")
            save_details = st.form_submit_button("保存岗位手册信息", type="primary")
        if save_details:
            try:
                service.update_job_details(
                    job_name,
                    {
                        "display_name": detail_display_name,
                        "jd": detail_jd,
                        "headcount": detail_headcount,
                        "onboard_time": detail_onboard,
                        "job_type": detail_type,
                        "location": detail_location,
                        "salary_range": detail_salary,
                        "screening_requirements": detail_screening,
                        "elimination_items": detail_elimination,
                        "bonus_items": detail_bonus,
                        "recommendation_notes": detail_recommendation,
                    },
                )
                st.session_state["job_management_flash"] = f"岗位“{job_name}”的手册信息已保存并备份原文件。"
                st.rerun()
            except Exception as exc:
                notify_error(exc)

    with st.form(f"job_settings_{job_name}_{job['version']}"):
        st.markdown("#### 推送配置")
        group_name = st.text_input("企业微信群名称", job["group_name"], key=f"setting_group_{job_name}_{job['version']}")
        webhook_env = st.text_input("Webhook 凭据引用", job["webhook_env"], key=f"setting_webhook_{job_name}_{job['version']}")
        auto_push = st.toggle("人工复核通过后自动推送", value=bool(job["auto_push"]), help="默认关闭；开启前请完成测试群验证。", key=f"setting_auto_push_{job_name}_{job['version']}")
        save_job = st.form_submit_button("保存岗位配置", type="primary")
    if save_job:
        try:
            service.update_job(
                job_name,
                {
                    "group_name": group_name,
                    "webhook_env": webhook_env,
                    "auto_push": auto_push,
                },
            )
            st.success("岗位配置已保存")
            st.rerun()
        except Exception as exc:
            notify_error(exc)
    st.divider()
    st.subheader("与 AI 共同制定岗位评估标准")
    with st.container(border=True):
        enabled_providers = [item for item in service.list_ai_providers() if item["enabled"]]
        if enabled_providers:
            active_provider = enabled_providers[0]
            st.caption(
                f"当前模型：{active_provider['model']}｜外发授权："
                f"{'已确认' if active_provider['data_egress_approved'] else '未确认'}｜"
                f"API Key：{active_provider['credential']['masked']}"
            )
        else:
            st.info("请先到“系统设置”配置并启用云端 AI 供应商。")
        readiness_labels = [
            ("供应商", readiness["provider_enabled"]),
            ("外发授权", readiness["data_egress_approved"]),
            ("API Key", readiness["api_key_configured"]),
            ("已发布标准", readiness["active_profile"]),
        ]
        st.caption(
            "岗位状态：" + "｜".join(
                f"{'✅' if passed else '❌'} {label}" for label, passed in readiness_labels
            )
        )
        if not readiness["can_generate_profile"]:
            st.warning("开始对话前需先启用供应商、确认数据外发授权并配置 API Key。")

        conversation = service.get_profile_conversation(job_name=job_name)
        if not conversation:
            if st.button(
                "开始制定 AI 岗位标准",
                key=f"start_profile_conversation_{job_name}",
                type="primary",
                icon=":material/forum:",
                disabled=not readiness["can_generate_profile"],
            ):
                try:
                    service.start_profile_conversation(job_name)
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)
        else:
            st.caption(
                f"开放会话｜模型 {conversation['model']}｜已保存 {conversation['last_sequence']} 条消息｜"
                "云端上下文仅包含最近 20 条已清洗消息"
            )
            for message in conversation.get("messages") or []:
                role = "user" if message["role"] == "hr" else "assistant"
                with st.chat_message(role):
                    st.write(message["content_text"])

            prompt = st.chat_input(
                "例如：更重视复杂项目落地，请调整维度和判断原则（最多 4,000 字）",
                key=f"profile_chat_input_{conversation['id']}",
                max_chars=4000,
                submit_mode="disable",
            )
            if prompt:
                try:
                    with st.spinner("AI 正在结合岗位手册和对话修订完整标准…"):
                        service.send_profile_message(
                            conversation["id"],
                            prompt,
                            expected_sequence=int(conversation["last_sequence"]),
                        )
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)

            assistant_messages = [
                item for item in (conversation.get("messages") or []) if item["role"] == "assistant"
            ]
            if assistant_messages:
                latest_proposal = assistant_messages[-1].get("proposal") or {}
                st.markdown("#### 最新岗位标准（自然语言，可编辑）")
                changes = latest_proposal.get("change_summary") or []
                questions = latest_proposal.get("open_questions") or []
                if changes:
                    st.info("本轮修改：" + "；".join(changes))
                if questions:
                    st.warning("待 HR 确认：" + "；".join(questions))
                latest_assistant_sequence = int(assistant_messages[-1]["sequence"])
                editor_key = f"profile_natural_editor_{conversation['id']}"
                editor_source_key = f"profile_natural_editor_source_{conversation['id']}"
                # Keep this pure presentation conversion outside the cached service object.
                # Streamlit can retain a service instance created before a hot-reloaded
                # method was added, which previously caused an AttributeError here.
                ai_natural_text = profile_to_natural_language(
                    conversation.get("current_profile") or {}
                )
                if st.session_state.get(editor_source_key) != latest_assistant_sequence:
                    st.session_state[editor_key] = ai_natural_text
                    st.session_state[editor_source_key] = latest_assistant_sequence

                editor_actions = st.container(horizontal=True)
                editor_actions.caption(
                    "可直接改写全部内容。发布时会再次调用 AI，将这份人工修改稿理解为最终业务意图。"
                )
                if editor_actions.button(
                    "恢复为 AI 最新提案",
                    icon=":material/restore:",
                    key=f"reset_profile_natural_editor_{conversation['id']}_{latest_assistant_sequence}",
                ):
                    st.session_state[editor_key] = ai_natural_text
                    st.rerun()
                edited_standard_text = st.text_area(
                    "岗位评估标准正文",
                    key=editor_key,
                    height=620,
                    max_chars=12_000,
                    help="支持直接修改岗位概述、评估原则、结论原则、能力维度、权重和0–5分标准。",
                )
                with st.expander("结构化技术预览", expanded=False):
                    st.caption("仅用于排查系统结构；实际修改请使用上方自然语言正文。")
                    st.json(conversation.get("current_profile") or {}, expanded=False)

                publish_confirmed = st.checkbox(
                    "我已核对自然语言标准，并确认由 AI 理解这份人工修改稿后发布不可变版本",
                    key=f"publish_conversation_confirm_{conversation['id']}_{conversation['last_sequence']}",
                )
                action_columns = st.columns(2)
                if action_columns[0].button(
                    "让 AI 理解修改并发布",
                    type="primary",
                    key=f"publish_conversation_{conversation['id']}_{conversation['last_sequence']}",
                    disabled=not publish_confirmed or not edited_standard_text.strip(),
                    width="stretch",
                ):
                    try:
                        with st.spinner("AI 正在理解人工修改稿并转换为正式岗位标准…"):
                            published = service.publish_conversation_profile(
                                conversation["id"],
                                confirmed=True,
                                edited_standard_text=edited_standard_text,
                                expected_sequence=int(conversation["last_sequence"]),
                            )
                        st.session_state["job_management_flash"] = (
                            f"岗位“{job_name}”的 AI 评估标准 v{published['version']} 已发布，可用于后续新简历筛选。"
                        )
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)
                close_confirmed = action_columns[1].checkbox(
                    "确认关闭且不发布",
                    key=f"close_conversation_confirm_{conversation['id']}",
                )
                if action_columns[1].button(
                    "关闭本次对话",
                    key=f"close_conversation_{conversation['id']}",
                    disabled=not close_confirmed,
                    width="stretch",
                ):
                    try:
                        service.close_profile_conversation(conversation["id"], confirmed=True)
                        st.rerun()
                    except Exception as exc:
                        notify_error(exc)

    profiles = service.list_job_profiles(job_name)
    st.subheader("标准版本历史")
    if profiles:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "版本": f"v{item['version']}",
                        "状态": item["status"],
                        "模型": item["model"],
                        "Prompt版本": item["prompt_version"],
                        "发布时间": item["approved_at"],
                        "能力维度数": len((item.get("profile") or {}).get("dimensions") or []),
                    }
                    for item in profiles
                ]
            ),
            hide_index=True,
            width="stretch",
        )
    else:
        st.info("该岗位尚无已发布 AI 标准，因此不能导入新简历。")


elif page == "推送中心":
    hero("企业微信推送中心", "先复核、再预览、后确认；推荐语和 PDF 均成功才标记完成")
    candidates = service.list_push_candidates(limit=1000)
    if not candidates:
        st.info("暂无已通过人工复核的推荐候选人")
    else:
        candidates_by_id = {item["id"]: item for item in candidates}
        job_options = ["全部岗位", *sorted({item["job_name"] for item in candidates})]
        conclusion_options = ["全部结论", "推荐", "已推荐"]
        if st.session_state["push_batch_job_filter"] not in job_options:
            st.session_state["push_batch_job_filter"] = "全部岗位"
            reset_push_batch_filters()
        if st.session_state["push_batch_conclusion_filter"] not in conclusion_options:
            st.session_state["push_batch_conclusion_filter"] = "全部结论"
            reset_push_batch_filters()

        st.subheader("批量推送")
        batch_filter_job_col, batch_filter_conclusion_col = st.columns(2)
        with batch_filter_job_col:
            batch_job_filter = st.selectbox(
                "岗位筛选",
                job_options,
                key="push_batch_job_filter",
                on_change=reset_push_batch_filters,
            )
        with batch_filter_conclusion_col:
            batch_conclusion_filter = st.segmented_control(
                "结论筛选",
                conclusion_options,
                key="push_batch_conclusion_filter",
                on_change=reset_push_batch_filters,
                required=True,
            )

        batch_candidates = [
            item
            for item in candidates
            if (batch_job_filter == "全部岗位" or item["job_name"] == batch_job_filter)
            and (batch_conclusion_filter == "全部结论" or item["conclusion"] == batch_conclusion_filter)
        ]
        batch_candidate_ids = [item["id"] for item in batch_candidates]
        valid_selection = [
            candidate_id
            for candidate_id in st.session_state["push_batch_selection"]
            if candidate_id in batch_candidate_ids
        ]
        if valid_selection != st.session_state["push_batch_selection"]:
            st.session_state["push_batch_selection"] = valid_selection
            reset_push_batch_confirmation()

        if not batch_candidates:
            st.info("当前筛选条件下没有可批量推送的候选人")
            batch_selection: list[str] = []
        else:
            select_all_col, batch_count_col = st.columns([1, 2])
            select_all_col.button(
                "全选当前筛选结果",
                key="push_batch_select_all",
                on_click=select_all_push_batch,
                args=(batch_candidate_ids,),
                disabled=len(valid_selection) == len(batch_candidate_ids),
                width="stretch",
            )
            batch_count_col.caption(f"符合筛选 {len(batch_candidate_ids)} 人，已选 {len(valid_selection)} 人")
            batch_selection = st.multiselect(
                "批量选择（可选）",
                batch_candidate_ids,
                format_func=lambda candidate_id: (
                    f"{candidates_by_id[candidate_id]['name']}｜"
                    f"{candidates_by_id[candidate_id]['job_name']}｜"
                    f"{candidates_by_id[candidate_id]['conclusion']}｜"
                    f"{candidates_by_id[candidate_id]['push_status']}｜"
                    f"{candidates_by_id[candidate_id]['file_name']}"
                ),
                key="push_batch_selection",
                on_change=reset_push_batch_confirmation,
            )
        if batch_selection:
            batch_previews = [service.push_preview(candidate_id) for candidate_id in batch_selection]
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "候选人": item["candidate_name"],
                            "岗位": item["job_name"],
                            "目标群": item["group_name"],
                            "推荐语": item["recommendation"],
                            "PDF": item["pdf_name"],
                            "凭据": "已配置" if item["credential_configured"] else "未配置",
                        }
                        for item in batch_previews
                    ]
                ),
                width="stretch",
                hide_index=True,
            )
            batch_confirmed = st.checkbox(
                "我已逐条核对以上目标群、推荐语和 PDF，确认批量发送",
                key="push_batch_confirmed",
            )
            if st.button(
                "批量发送所选推荐语与 PDF",
                type="primary",
                disabled=not batch_confirmed,
                key="push_batch_send",
            ):
                result = service.push_candidates(batch_selection, confirmed=True)
                if result["failed"]:
                    st.warning(f"成功 {result['success']} 条，未完整成功 {result['failed']} 条；可安全重试失败步骤。")
                else:
                    st.success(f"{result['success']} 条推荐语和 PDF 均已发送成功")

        st.divider()
        st.subheader("单条推送")
        single_options = {
            f"{item['name']}｜{item['job_name']}｜{item['push_status']}｜{item['file_name']}": item["id"]
            for item in candidates
        }
        selected = st.selectbox("选择候选人", list(single_options))
        try:
            preview = service.push_preview(single_options[selected])
            c1, c2, c3 = st.columns(3)
            c1.metric("目标岗位", preview["job_name"])
            c2.metric("目标群", preview["group_name"])
            c3.metric("当前状态", preview["push_status"])
            st.text_area("推送推荐语", preview["recommendation"], height=130, disabled=True)
            st.write(f"**PDF：** {preview['pdf_name']}　　**文件有效：** {'是' if preview['pdf_exists'] else '否'}　　**Webhook：** {'已配置' if preview['credential_configured'] else '未配置'}")
            confirmed = st.checkbox("我已核对目标群、推荐语和 PDF，确认发送本条")
            if st.button("发送推荐语与 PDF", type="primary", disabled=not confirmed):
                try:
                    result = service.push_candidate(preview["candidate_id"], confirmed=True)
                    if result.get("status") == "成功":
                        st.success("推荐语和 PDF 均已成功发送")
                    else:
                        st.warning(f"推送状态：{result.get('status')}；可再次点击，仅重试失败步骤。")
                except Exception as exc:
                    notify_error(exc)
        except Exception as exc:
            notify_error(exc)


elif page == "日志与回滚":
    hero("日志、审计与回滚", "所有人工修改、AI 标准发布、评估、导出和推送均保留可追溯记录")
    st.subheader("批次")
    batches = service.recent_batches()
    batch_frame = pd.DataFrame(batches)
    if not batch_frame.empty:
        st.dataframe(batch_frame, width="stretch", hide_index=True)
        rollback_options = {
            f"{item['created_at']}｜{item['job_name']}｜{item['status']}｜{item['id'][-8:]}": item["id"]
            for item in batches if not item["rolled_back"]
        }
        if rollback_options:
            selected = st.selectbox("选择要回滚的未推送批次", list(rollback_options))
            confirm_rollback = st.checkbox("确认回滚数据库记录；归档 PDF 将保留不删除")
            if st.button("回滚批次", disabled=not confirm_rollback):
                try:
                    result = service.rollback_batch(rollback_options[selected])
                    st.success(f"已回滚 {result['deleted_candidates']} 条记录，PDF 保留。")
                    st.rerun()
                except Exception as exc:
                    notify_error(exc)
    st.subheader("最近审计事件")
    audits = pd.DataFrame(service.recent_audits())
    if not audits.empty:
        f1, f2, f3 = st.columns(3)
        action_filter = f1.selectbox("操作类型", ["全部", *sorted(audits["action"].dropna().unique())])
        entity_filter = f2.selectbox("对象类型", ["全部", *sorted(audits["entity_type"].dropna().unique())])
        audit_search = f3.text_input("批次/候选人/消息搜索")
        if action_filter != "全部":
            audits = audits[audits["action"] == action_filter]
        if entity_filter != "全部":
            audits = audits[audits["entity_type"] == entity_filter]
        if audit_search:
            searchable = audits[[column for column in ["entity_id", "message", "batch_id"] if column in audits]].fillna("").astype(str)
            audits = audits[searchable.apply(lambda row: row.str.contains(audit_search, case=False, regex=False).any(), axis=1)]
        visible = [column for column in ["created_at", "entity_type", "entity_id", "action", "message", "batch_id"] if column in audits]
        st.dataframe(audits[visible], width="stretch", hide_index=True, height=420)


elif page == "系统设置":
    hero("系统设置与安全", "运行状态、岗位同步、Excel 兼容和 Windows 凭据管理")
    st.markdown(
        f'<div class="v2-card"><b>SQLite 数据库</b><br>{service.db.path}<br><br><b>首次迁移</b><br>{json.dumps(service.initialization["migration"], ensure_ascii=False)}</div>',
        unsafe_allow_html=True,
    )
    c1, c2, c3 = st.columns(3)
    if c1.button("同步岗位手册", width="stretch"):
        try:
            synced = service.sync_job_handbook()
            st.success(f"已同步 {len(synced)} 个在招岗位")
            st.rerun()
        except Exception as exc:
            notify_error(exc)
    if c2.button("导出 V2 Excel", width="stretch"):
        try:
            path = service.export_excel()
            st.success(f"已导出：{path}")
        except Exception as exc:
            notify_error(exc)
    if c3.button("导入旧 Excel 人工修改", width="stretch"):
        try:
            result = service.import_excel_manual_changes()
            st.success(f"应用 {result['applied']} 条，冲突 {result['conflicts']} 条，未变化 {result['unchanged']} 条")
        except Exception as exc:
            notify_error(exc)
    st.subheader("云端 AI 配置")
    if ai_provider_flash := st.session_state.pop("ai_provider_flash", ""):
        st.success(ai_provider_flash)
    providers = service.list_ai_providers()
    provider_options = ["__new__", *[item["id"] for item in providers]]
    providers_by_id = {item["id"]: item for item in providers}
    selected_provider_id = st.selectbox(
        "供应商配置",
        provider_options,
        format_func=lambda value: "新增供应商" if value == "__new__" else providers_by_id[value]["name"],
        key="ai_provider_selection",
    )
    selected_provider = providers_by_id.get(selected_provider_id, {})
    form_suffix = selected_provider_id
    with st.form(f"ai_provider_form_{form_suffix}"):
        provider_name = st.text_input(
            "供应商名称",
            selected_provider.get("name", "OpenAI-compatible"),
            key=f"ai_provider_name_{form_suffix}",
        )
        provider_base_url = st.text_input(
            "HTTPS Base URL",
            selected_provider.get("base_url", "https://api.example.com/v1"),
            key=f"ai_provider_url_{form_suffix}",
            help="系统将调用 {Base URL}/chat/completions；只接受 HTTPS。",
        )
        provider_model = st.text_input(
            "模型",
            selected_provider.get("model", ""),
            key=f"ai_provider_model_{form_suffix}",
        )
        provider_credential_ref = st.text_input(
            "API Key 凭据引用",
            selected_provider.get("credential_ref", "TESTIN_HR_AI_API_KEY"),
            key=f"ai_provider_credential_{form_suffix}",
            help="数据库只保存引用名，不保存 API Key。",
        )
        provider_response_format = st.selectbox(
            "结构化响应模式",
            ["json_object", "json_schema"],
            index=["json_object", "json_schema"].index(selected_provider.get("response_format", "json_object")),
            key=f"ai_provider_format_{form_suffix}",
        )
        pc1, pc2 = st.columns(2)
        provider_timeout = pc1.number_input(
            "超时（秒）",
            min_value=5,
            max_value=300,
            value=int(selected_provider.get("timeout_seconds", 60)),
            key=f"ai_provider_timeout_{form_suffix}",
        )
        provider_retries = pc2.number_input(
            "重试次数",
            min_value=0,
            max_value=5,
            value=int(selected_provider.get("max_retries", 2)),
            key=f"ai_provider_retries_{form_suffix}",
        )
        provider_enabled = st.toggle(
            "启用该供应商",
            value=bool(selected_provider.get("enabled", False)),
            key=f"ai_provider_enabled_{form_suffix}",
        )
        provider_egress = st.checkbox(
            "我已确认公司数据合规要求，允许将通过本地校验的脱敏简历发送到上述云端地址",
            value=bool(selected_provider.get("data_egress_approved", False)),
            key=f"ai_provider_egress_{form_suffix}",
        )
        save_provider = st.form_submit_button("保存 AI 配置", type="primary")
    if save_provider:
        try:
            saved_provider = service.save_ai_provider(
                {
                    "id": "" if selected_provider_id == "__new__" else selected_provider_id,
                    "name": provider_name,
                    "base_url": provider_base_url,
                    "model": provider_model,
                    "credential_ref": provider_credential_ref,
                    "response_format": provider_response_format,
                    "timeout_seconds": int(provider_timeout),
                    "max_retries": int(provider_retries),
                    "enabled": bool(provider_enabled),
                    "data_egress_approved": bool(provider_egress),
                }
            )
            st.session_state["ai_provider_flash"] = f"AI 配置“{saved_provider['name']}”已保存；未发起网络请求"
            st.rerun()
        except Exception as exc:
            notify_error(exc)
    if selected_provider_id != "__new__":
        st.info(
            f"API Key：{selected_provider['credential']['masked']}｜模型：{selected_provider['model']}｜"
            f"外发授权：{'已确认' if selected_provider['data_egress_approved'] else '未确认'}"
        )
        api_key = st.text_input(
            "新 API Key",
            type="password",
            key=f"ai_api_key_{selected_provider_id}",
            placeholder="只写入 Windows Credential Manager",
        )
        ai_key_col, ai_test_col = st.columns(2)
        if ai_key_col.button(
            "保存 API Key",
            key=f"save_ai_key_{selected_provider_id}",
            disabled=not api_key,
            width="stretch",
        ):
            try:
                service.save_ai_api_key(selected_provider_id, api_key)
                st.success("API Key 已安全保存，数据库和日志均未记录原文")
                st.rerun()
            except Exception as exc:
                notify_error(exc)
        ai_test_confirmed = ai_test_col.checkbox(
            "允许发送不含候选人信息的连接测试",
            key=f"ai_test_confirm_{selected_provider_id}",
        )
        if ai_test_col.button(
            "测试 AI 连接",
            key=f"ai_test_{selected_provider_id}",
            disabled=not ai_test_confirmed,
            width="stretch",
        ):
            try:
                result = service.test_ai_connection(selected_provider_id, confirmed=True)
                st.success(f"连接测试通过：{result['model']}，{result['latency_ms']} ms")
            except Exception as exc:
                notify_error(exc)
    st.divider()
    st.subheader("企业微信凭据")
    job_list = service.list_jobs(active_only=False)
    credential_jobs = {item["name"]: item for item in job_list}
    job_name = st.selectbox(
        "岗位",
        list(credential_jobs),
        format_func=lambda name: f"{name}{'' if credential_jobs[name]['active'] else '（已隐藏）'}",
        key="credential_job",
    )
    job = next(item for item in job_list if item["name"] == job_name)
    st.info(f"目标群：{job['group_name'] or '未配置'}｜凭据引用：{job['webhook_env'] or '未配置'}｜状态：{job['credential']['masked']}")
    webhook = st.text_input("新 Webhook", type="password", placeholder="完整地址只会写入 Windows Credential Manager")
    cc1, cc2 = st.columns(2)
    if cc1.button("保存到 Windows 凭据管理器", disabled=not webhook, width="stretch"):
        try:
            service.save_webhook(job_name, webhook)
            st.success("凭据已安全保存，数据库未保存完整 Webhook")
            st.rerun()
        except Exception as exc:
            notify_error(exc)
    test_confirm = cc2.checkbox("允许发送无候选人信息的连接测试消息")
    if cc2.button("发送连接测试", disabled=not test_confirm, width="stretch"):
        try:
            service.send_connection_test(job_name)
            st.success("连接测试消息已发送")
        except Exception as exc:
            notify_error(exc)
