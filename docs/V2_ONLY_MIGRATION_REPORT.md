# HR 简历筛选助手 V2-only 迁移与清理报告

更新时间：2026-07-16

执行状态：已完成。本文前半部分保留清理前分析作为审计依据；文末记录实际迁移、清理和验证结果。

## 1. 结论摘要

当前 V2 界面和 SQLite 数据层已经可用，但运行时仍直接导入根目录的 V1 模块，因此根目录 V1 文件尚不能直接删除。数据审计还确认：候选人主数据已迁入 SQLite，但 V1 Excel 的历史结论状态、每日推荐事件以及 V2 自有简历副本尚未完整迁移。

清理采用以下顺序：先将仍被 V2 使用的解析、匹配、Excel 和企业微信能力收拢到 `v2/`，再把历史追踪表和简历复制到 V2 数据目录并校验哈希；只有在依赖扫描、数据核对和自动测试全部通过后，才移除明确属于 V1 的入口、守护脚本与旧测试。

## 2. V1/V2 文件功能分析

### V2 生产入口与核心

| 文件/目录 | 功能 | 处理决定 |
|---|---|---|
| `v2_app.py` | Streamlit V2 七页面浏览器界面 | 保留 |
| `run_v2.bat` | Windows 双击启动 V2 | 保留 |
| `v2/database.py` | SQLite 表结构、事务、审计 | 保留并升级架构 |
| `v2/service.py` | 批量筛选、复核、Excel、推送、回滚的应用服务 | 保留并解除 V1 导入 |
| `v2/migration.py` | 岗位同步与历史数据迁移 | 保留并补齐迁移 |
| `v2/rule_engine.py` | 硬性淘汰、加分项、风险项规则引擎 | 保留 |
| `v2/recommendation.py` | 单段精简推荐语 | 保留 |
| `v2/security.py` | Windows 凭据管理器及日志脱敏 | 保留 |
| `v2/logging_utils.py` | 结构化日志 | 保留 |

### V1 根模块中仍被 V2 使用的能力

| 当前文件 | 被 V2 使用的功能 | V2-only 处理 |
|---|---|---|
| `job_rules.py` | 读取岗位手册、发现可见岗位 | 迁入 `v2/job_rules.py` |
| `resume_parser.py` | PDF 简历解析和字段提取 | 迁入 `v2/resume_parser.py` |
| `matcher.py` | 现有岗位专项匹配与基础评分 | 迁入 `v2/matcher.py`，作为 V2 兼容评分核心 |
| `writer.py` | Excel 汇总、岗位 sheet、隐藏追踪表、颜色和超链接 | 迁入 `v2/excel_writer.py` |
| `wecom_sender.py` | 岗位群映射、推荐语消息、PDF 上传和文件消息 | 迁入 `v2/wecom.py` |
| `app.py` | V2 只依赖配置读取、备用 Excel 路径和旧人工修改识别 | 配置能力迁入 `v2/config.py`；迁移逻辑在 `v2/migration.py` 独立实现，不保留 V1 CLI |

### 明确属于 V1 的入口和辅助工具

| 文件 | 功能 | 清理条件满足后的决定 |
|---|---|---|
| `app.py` | V1 CLI 主入口 | 删除 |
| `run.bat`、`run_mode.bat`、四个中文运行批处理 | V1 CLI/推送模式入口 | 删除 |
| `downloads_watcher.py` 及 watcher 安装、卸载、单次处理脚本 | V1 下载目录守护和自动路由 | 删除；V2 使用界面批量导入 |
| `demo_wecom_push.py`、`demo_wecom_push_file.py` | 旧企微演示脚本 | 删除；功能由 V2 推送中心和模拟测试覆盖 |
| `migrate_pushed_resumes.py` | 旧已推简历整理脚本 | 删除；由 V2 数据迁移替代 |
| `open_result_excel.py` | 旧 Excel 快捷打开 | 删除；V2 设置页提供导入导出 |
| 根目录旧测试 | V1 CLI、watcher 和旧覆盖行为测试 | 保留有效解析/匹配/推送断言并改写到 `tests/`，随后删除旧测试文件 |
| `AGENT_README.md`、`PACKAGE_MANIFEST.md` | V1 说明和打包清单 | 以 V2 文档替代后删除 |

## 3. 必须迁移的数据

| 数据 | 审计数量 | 目标位置/形式 | 验收标准 |
|---|---:|---|---|
| 候选人与筛选结果 | 139 条 | SQLite `candidates` | 总数、岗位、结论、人工锁定与推送状态一致 |
| 人工锁定记录 | 118 条 | `candidates.manual_locked`、`candidate_revisions` | 重筛不覆盖人工值，可查看/恢复版本 |
| 历史结论状态 | 137 条 | SQLite `legacy_status_records` | 幂等迁移，V2 Excel 隐藏 sheet 可还原 |
| 每日推荐事件 | 109 条 | SQLite `recommendation_events` | 幂等迁移，统计和 Excel 隐藏 sheet 可还原 |
| 候选人简历 | 139 条引用、136 个唯一 PDF 哈希 | `data/resumes/<岗位>/<哈希前缀>/` | 全部复制、SHA-256 一致、DB 当前路径只指向 V2 目录 |
| 原始简历来源路径 | 139 条 | `candidates.source_file` | 保留 V1 来源路径用于追溯，不删除源文件 |
| 岗位手册 | 1 份 | `00_岗位手册/` | 可见岗位同步，8 个当前岗位有效 |
| 岗位/群映射 | `config.yaml` 与 `config/job_groups.*.json` | V2 配置和 `jobs` 表 | 别名、真实群/测试群、凭据引用完整 |
| Webhook 凭据 | `.env` 中的旧引用（内容不写入报告） | Windows Credential Manager；`.env` 暂作迁移备份 | 界面仅显示“已配置/未配置”，日志不出现完整地址 |
| Excel 历史结果 | V1 与 V2 工作簿各 139 行 | V2 SQLite 为权威，V2 Excel 为兼容导出 | 行数、岗位 sheet、链接及隐藏追踪数据一致 |

说明：`02_输出结果` 和 `03_已处理简历` 内共有 268 个 PDF 副本，对应 136 个唯一文件哈希；这些副本没有未知孤儿数据。源目录仍作为只读历史备份保留，不纳入 V2 运行依赖。

## 4. 可删除文件列表

以下列表是“验证通过后可删除”，不是立即删除清单：

- `app.py`
- `run.bat`
- `run_mode.bat`
- `运行-企微测试副本只筛选不推送.bat`
- `运行-企微测试副本筛选并推送测试群.bat`
- `运行-只筛选不推送.bat`
- `运行-正式岗位筛选并推送真实群.bat`
- `downloads_watcher.py`
- `watch_downloads.bat`
- `process_downloads_once.bat`
- `install_watcher_startup.bat`
- `uninstall_watcher_startup.bat`
- `demo_wecom_push.py`
- `demo_wecom_push_file.py`
- `migrate_pushed_resumes.py`
- `open_result_excel.py`
- 已迁入 `v2/` 后的根目录 `job_rules.py`、`resume_parser.py`、`matcher.py`、`writer.py`、`wecom_sender.py`
- 完成断言迁移后的根目录 V1 测试文件
- 被 V2 文档替代后的 `AGENT_README.md`、`PACKAGE_MANIFEST.md`

禁止删除或自动清空：`.env`、岗位手册、`01_待筛简历`、`02_输出结果`、`03_已处理简历`、`backups`、`data`、`logs`、`outputs`，以及任何未在本报告中完成分类的文件。

## 5. 目标生产目录结构

```text
HR筛选助手/
├─ v2_app.py                     # 唯一应用入口
├─ run_v2.bat                    # 唯一双击启动入口
├─ config.yaml                   # 共享业务配置
├─ requirements.txt
├─ README.md
├─ AGENTS.md
├─ V2_操作指南.md
├─ 00_岗位手册/
│  └─ 【工作手册】兼职招聘.xlsx
├─ 01_待筛简历/                   # 历史兼容/人工暂存，不作为 V2 权威库
├─ 02_输出结果/                   # Excel 导出及历史结果备份
├─ 03_已处理简历/                 # V1 历史只读备份
├─ config/
│  ├─ job_groups.real.json
│  └─ job_groups.test.json
├─ data/
│  ├─ hr_assistant_v2.db         # V2 权威数据
│  ├─ resumes/<岗位>/<哈希前缀>/  # V2 权威简历副本
│  └─ inbox/                     # 批量导入工作区
├─ backups/                      # 迁移前数据库/关键文件备份
├─ logs/
├─ docs/
│  └─ V2_ONLY_MIGRATION_REPORT.md
├─ tests/
│  ├─ test_v2_core.py
│  ├─ test_migration.py
│  ├─ test_excel.py
│  └─ test_wecom.py
└─ v2/
   ├─ __init__.py
   ├─ config.py
   ├─ database.py
   ├─ migration.py
   ├─ service.py
   ├─ job_rules.py
   ├─ resume_parser.py
   ├─ matcher.py
   ├─ excel_writer.py
   ├─ wecom.py
   ├─ recommendation.py
   ├─ rule_engine.py
   ├─ security.py
   └─ logging_utils.py
```

## 6. 清理门槛

只有同时满足下列条件才执行删除：

1. `v2/` 与 `v2_app.py` 不再导入任何 V1 根模块。
2. SQLite 中仍有 139 条候选人，且 139 条当前文件路径全部存在于 `data/resumes`。
3. 136 个唯一 PDF 哈希复制后逐一校验一致；源文件保持不变。
4. 137 条历史状态和 109 条推荐事件已幂等写入 SQLite。
5. V2 Excel 导出包含 139 条候选人、137 条状态和 109 条事件，且链接有效。
6. AI 筛选、单段推荐语、岗位群映射、人工确认、企微文字+PDF、部分失败重试和幂等性测试通过。
7. 全部 V2 自动测试、七个 Streamlit 页面和本地健康检查通过。
8. 日志扫描确认不含完整 Webhook、手机号或邮箱。

## 7. 实际执行结果

- 已在 `backups/v2_only_before_cleanup_20260716_101632/` 保存迁移前数据库、V1/V2 Excel、业务配置和岗位群映射副本。
- 139 条候选人全部保留；结论分布、118 条人工锁定和 76 条历史已推送状态未丢失。
- 137 条历史结论状态已写入 `legacy_status_records`。
- 109 条每日推荐事件已写入 `recommendation_events`。
- 139 条候选人的当前简历路径全部改为 `data/resumes`，对应 136 个唯一 SHA-256；数据库路径、文件表路径和实际哈希一致，缺失数为 0。
- V1 原始路径继续保存在 `candidates.source_file`，`02_输出结果` 与 `03_已处理简历` 的历史 PDF 未删除。
- 8 个岗位和真实/测试群映射均保留；5 个已有旧 Webhook 已迁入 Windows Credential Manager，3 个未提供旧值的引用保持“未配置”。报告和日志未输出凭据内容。
- 根目录解析、匹配、Excel 和企微模块已迁入 `v2/`，生产代码不再导入 V1 根模块。
- 已移除本报告列明的 V1 CLI、下载守护器、演示脚本、旧运行批处理和 V1 CLI 专用测试。
- V2 Excel 验证包含 139 条候选人、137 条状态、109 条事件及 139 个可打开的简历超链接。
- 自动测试：28 passed，另有 2 个 unittest subtests passed。
- Streamlit 七个页面均通过 AppTest；本地 `/_stcore/health` 返回 HTTP 200 `ok`。
- 日志扫描结果：完整 Webhook 0、完整手机号 0、完整邮箱 0。

说明：所有企微自动测试均为模拟请求，本次清理没有向真实企业微信群发送消息。
