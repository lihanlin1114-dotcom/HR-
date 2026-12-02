# Testin HR 简历筛选助手 V2

这是当前唯一生产版本：Windows 本地 Streamlit 应用，使用 SQLite 保存候选人、AI 岗位评估标准、岗位对话、人工版本、批次、推送记录和审计事件。V1 CLI 和本地规则筛选均已退役。源码交付包采用空白业务数据，首次启动会自动创建数据库并从岗位手册同步岗位。

## 启动

在 Windows 10/11 64 位系统安装 Python 3.11–3.14 后，双击 `run_v2.bat`。首次运行会创建项目专用 `.venv`，按 `requirements-lock.txt` 安装已验证依赖，然后在浏览器打开：

```text
http://127.0.0.1:8501
```

也可在 PowerShell 中运行：

```powershell
cd "解压后的项目目录"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
.\.venv\Scripts\python.exe -m streamlit run v2_app.py
```

详细日常操作见 `V2_操作指南.md`；业务需求和配置说明见 `docs/V2_需求与配置说明.md`；首次部署和故障排查见 `docs/V2_交付部署说明.md`。

## 生产数据

- 权威数据库：`data/hr_assistant_v2.db`
- 权威简历副本：`data/resumes/<岗位>/<哈希前缀>/`
- 岗位手册：`00_岗位手册/【工作手册】兼职招聘.xlsx`
- 岗位群映射：`config/job_groups.real.json`、`config/job_groups.test.json`
- 兼容 Excel 导出：`02_输出结果/简历筛选结果_V2.xlsx`
- 结构化日志：`logs/`

`01_待筛简历`、`02_输出结果` 和 `03_已处理简历` 中原有文件均保留作历史备份，但不再是 V2 权威数据源。不要手动编辑 SQLite，也不要直接删除 `data/resumes`。

## 功能

- 数据看板：处理量、推荐率、复核量、推送状态、岗位分布、AI 决策理由与风险项，以及成功率、无效率、失败率、缓存、Token 和平均延迟统计。
- 批量筛选：PDF 多文件导入、哈希去重和持久化进度；新简历只按已发布的 AI 岗位标准处理，失败与扫描件只转人工复核。
- 候选人复核：预览归档 PDF，人工复核表直接采用 AI 给出的总分、推荐/备选/不推荐结论、综合理由和维度状态；维度状态按 AI 原文展示，不套用本地状态枚举。支持人工锁定、版本恢复、按需 AI 重评及受控永久删除。
- 推送中心：可按岗位和推荐结论筛选批量候选人、全选当前筛选结果，预览岗位群、单段推荐语和 PDF 并人工确认后推送；支持幂等和部分失败补发。
- 岗位与规则：以“岗位手册 + HR 与 AI 的持久化对话”制定岗位专属评估标准；AI 提案以可编辑自然语言呈现，HR 可直接改写，发布时由 AI 再次理解修改稿并转换为不可变执行版本。历史候选人不会自动重评。
- 日志与回滚：按批次、候选人查询审计事件；未推送批次可回滚。
- 系统设置：Excel 导入导出、OpenAI-compatible 供应商、一次性数据外发授权，以及存放在 Windows Credential Manager 中的 AI/企微凭据。

## 安全约束

- 自动推送默认关闭；程序筛选结果不得绕过人工复核直接发送。
- 删除已推送候选人的本地数据不会撤回企业微信群中的既有消息；页面会显示红色警告，并要求勾选唯一的不可恢复确认框。
- Webhook 和 AI API Key 写入 Windows Credential Manager，数据库只保存凭据引用。
- `.env` 仅作旧凭据迁移备份，不提交版本库，不在界面或日志显示完整内容。
- 日志会遮蔽 Webhook、AI Bearer/API Key、完整手机号和邮箱；不记录云端 Prompt、脱敏简历或模型输出全文。
- 学历、学校、院校层级、学位和教育经历可以依据岗位手册及 HR-AI 对话进入评估标准和候选人评分；岗位标准对话回复不会因提及禁用因素而被本地关键词拦截。性别、年龄、出生信息、民族、婚姻状况和政治面貌仍不得进入已发布评分标准或候选人判断。
- 云端 AI 默认关闭；未发布岗位标准、脱敏残留、文本过长、API 失败、结构无效或证据无法定位时禁止筛选或转人工，不存在本地规则回退。

## DeepSeek 配置示例

在“系统设置”新增 OpenAI-compatible 供应商：Base URL 填 `https://api.deepseek.com`，模型可填 `deepseek-chat`，结构化响应模式选 `json_object`。凭据引用填写一个不含密钥的名称，然后用密码框把 API Key 保存到 Windows Credential Manager。启用供应商并确认一次性脱敏数据外发授权后，在“岗位与规则”通过对话制定并发布岗位标准；岗位就绪后才会出现在“批量筛选”。连接测试和所有真实简历外发都必须由用户显式触发。

## 测试

```powershell
$files = @('v2_app.py') + (Get-ChildItem v2 -Filter *.py | ForEach-Object FullName)
python -m py_compile @files
python -m pytest tests -q
```

普通测试会跳过只读生产数据审计。仅在生产项目目录中明确运行 `$env:HR_V2_VERIFY_PRODUCTION='1'; python -m pytest tests/test_data_integrity.py -q` 才检查生产数据库和简历哈希。企业微信自动测试全部使用模拟请求，不访问真实群。

## 构建空白交付包

```powershell
python tools/build_release.py --output-dir dist
```

构建器采用白名单复制，只在临时目录组装文件，不删除或修改生产数据。交付 ZIP 保留程序、测试、配置、文档和两份岗位手册，但不包含 PDF、SQLite、历史 Excel、日志、备份、`.env` 或真实凭据。详见 `交付清单.md`。

## 目录

```text
HR筛选助手/
├─ v2_app.py
├─ run_v2.bat
├─ requirements-lock.txt   # 首次运行安装的完整锁定依赖
├─ v2/                     # 生产核心代码
├─ tests/                  # V2 自动测试
├─ tools/                  # 安全发布构建器
├─ config/                 # 岗位群映射
├─ data/                   # SQLite、权威简历、批次工作区
├─ logs/
├─ backups/
├─ docs/
├─ 00_岗位手册/
├─ 01_待筛简历/             # 历史兼容目录
├─ 02_输出结果/             # Excel 导出与历史结果
└─ 03_已处理简历/           # V1 历史只读备份
```
