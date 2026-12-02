# MedCite

一个独立的 FastAPI + LangChain 最小项目，方便从 Java 转入 Python Agent 开发。

当前已实现：独立用户问答端与运营管理端、账号登录和角色权限、个人会话隔离、文件上传解析、文档管理、带引用问答与独立评估；同时保留健康检查、普通工具聊天和离线测试。
已注册工具：整数加法 `add_numbers`、当前时间查询 `get_current_time`。
模型使用 DeepSeek；未配置密钥时服务仍可启动，聊天接口返回明确的配置提示。

## 1. 安装并启动

已经安装过依赖时，直接双击项目根目录的 **`start.bat`** 启动并打开首页；双击 **`stop.bat`** 停止项目（包括自动重载进程）。启动脚本在后台运行服务，重复启动只会打开现有页面；关闭浏览器不会停止项目。

脚本固定使用本项目 `.venv`，支持从任意目录运行，不会按端口强杀其他程序。启动时会启动网站与独立后台 worker；重复启动会复用已运行进程。停止最后一个本项目网站实例时，也会停止脚本管理的 worker，不会停止手动运行的其他 worker。运行记录和日志位于 `.runtime/`，worker 日志为 `worker.out.log` 与 `worker.err.log`。端口被其他程序占用时会提示，不会自动结束该程序；首次安装仍需执行下方步骤。脚本不会覆盖 `.env`、删除文档或自动安装依赖。

需要查看状态、暂不打开浏览器或使用其他端口时：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage.ps1 -Action Start -NoBrowser
# 自定义端口时，启动和停止都需要使用同一个端口。
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage.ps1 -Action Start -Port 8080
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage.ps1 -Action Stop -Port 8080
```

需要 Python 3.11 或更高版本。在本项目目录打开 PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

管理员可在后台“系统设置”中填写 DeepSeek API Key 并保存，也可在 `.env` 中配置 `DEEPSEEK_API_KEY`。不要把密钥写入源码。页面保存的 Key 优先于环境配置。
默认模型为 `deepseek-chat`，也可以通过 `DEEPSEEK_MODEL` 修改为账号可用、支持工具调用的模型。

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

手动启动网站时，还需要在另一个终端运行独立 worker。仅启动网站会接收并保留任务，但不会执行解析：

```powershell
.\.venv\Scripts\python.exe -m app.worker
# 执行一个可领取任务后退出；用于离线排障或验证。
.\.venv\Scripts\python.exe -m app.worker --once
# 查看最近 20 秒内是否有在线 worker。
.\.venv\Scripts\python.exe -m app.worker --check
```

API 与 worker 必须使用相同的 `DOCUMENTS_DATABASE_PATH`、`RUNTIME_DATABASE_PATH` 和 `INGESTION_DIRECTORY`，默认分别为 `data/documents.db`、`data/runtime.db` 和 `data/ingestion/`。本期队列为单机共享 SQLite 与暂存目录，不支持多主机共享队列。多个本机 worker 通过数据库原子领取任务，合计并发不超过系统设置的全局上限。

浏览器打开 **<http://127.0.0.1:8000/>** 进入普通用户问答端，可注册普通账号并登录；后台入口为 **<http://127.0.0.1:8000/admin>**。无需另外启动前端或安装 Node.js。

首次使用管理端前，通过服务器命令创建管理员，交互输入密码，不设置默认密码：

```powershell
.\.venv\Scripts\python.exe -m scripts.manage_accounts create admin --name 管理员 --role admin
# 资料维护者与医学审核员；可重复 --role 让同一账号兼任。
.\.venv\Scripts\python.exe -m scripts.manage_accounts create editor --name 资料维护者 --role curator
.\.venv\Scripts\python.exe -m scripts.manage_accounts create reviewer --name 医学审核员 --role reviewer
# 停用账号会立即撤销其现有登录。
.\.venv\Scripts\python.exe -m scripts.manage_accounts disable editor
```

浏览器登录使用 HttpOnly、SameSite Cookie 和服务端持久化会话；写操作需携带 `/api/auth/me` 返回的 `csrf_token`，放入 `X-CSRF-Token` 请求头。前端自动处理。账号与会话存于 `data/accounts.db`，密码使用独立盐的 scrypt 散列，会话凭据只保存摘要。登录有效期默认 12 小时；登录和注册具有持久化请求次数限制。正式 HTTPS 部署设置 `AUTH_COOKIE_SECURE=true`；可用 `AUTH_ALLOW_REGISTRATION=false` 关闭公开注册。

API 客户端仍可使用 `Authorization: Bearer <token>`。`APP_ACCESS_TOKEN` 为默认工作空间的管理员级服务令牌，仅应放在受信任的服务端；`APP_WORKSPACE_MEMBERS` 可配置独立令牌和角色，默认仅为普通用户，后台角色必须显式配置，示例见 `.env.example`。保留已有工作空间隔离能力，本期前端按单个服务运营，无需普通用户加入团队。

| 身份 | 权限 |
| --- | --- |
| 普通用户 `user` | 已审核现行资料的问答、个人会话与来源快照 |
| 资料维护者 `curator` | 读取、上传、编辑、归档、删除资料，查看评估与任务 |
| 医学审核员 `reviewer` | 读取资料、查看评估与任务、审核资料、本人引用和用户主动提交的单轮反馈 |
| 管理员 `admin` | 全部后台操作、运行指标与开发 API 文档 |

所有角色的会话均按账号私有，管理员也不能通过会话 API 查看其他用户的记录。用户可在单条回答下选择“反馈 / 申请审核”，明确勾选授权后，服务端保存这一轮问题、回答、引用和结论的不可变快照，进入后台“用户反馈”队列。审核员只能读取这一轮快照，无法查看其他历史。审核结果和回复在用户“我的反馈”中展示；同一回答只提交一次，已处理结果不能被并发审核覆盖。升级前的无账号历史保留为 `local-developer` 所有，不会自动分配给新账号。普通用户问答强制仅使用 `current + approved` 资料，后台人员可进行资料预览。审核人由登录身份记录，客户端填写的审核姓名不会覆盖身份。

后台“成员与权限”已支持账号搜索、角色筛选、创建账号、调整角色、启用与停用、操作记录和一次性密码重置链接。角色调整或启停会撤销现有登录，禁止停用当前账号或移除自己的管理员角色，且至少保留一个启用的管理员。账号管理仅对默认工作空间的服务管理员开放，不管理 `.env` 中的机器令牌。首次管理员仍由上面的本地命令初始化。

密码重置链接有效期 30 分钟，只展示一次，由管理员通过可信渠道交给本人；系统不会自动发送邮件或消息。重置凭据位于 URL 片段中，不进入服务器请求路径，服务端只保存凭据摘要。生成新链接会撤销之前的链接，停用或变更角色也会撤销链接；使用成功后撤销该账号全部登录，需用新密码重新登录。密码与重置凭据均不写入操作记录。

- **工作台概览**：查看真实资料数量和最近入库内容。
- **文档中心**：搜索、筛选、预览、编辑、归档恢复和删除资料。
- **上传资料**：拖拽或批量选择 PDF、DOCX、TXT、Markdown，也可粘贴文本。单文件上限 10 MB。格式、大小或字节校验失败时直接返回 `4xx`，不创建任务。通过校验的文件返回 `202` 和任务 ID，由后台解析、切片并入库。PDF 按物理页切片。安装本地 OCR 扩展后，无文字层的扫描页可提取中文和英文。
- **用户问答**：首页直接提问。点击 PDF 引用可查看原页和可定位的高亮，其他引用在来源栏显示原文与章节。左侧显示个人历史，会话和来源快照按登录账号隔离。
- **检索测试**：后台输入问题后查看实际召回的片段、各路排名、耗时和资料过滤结果。该操作只检索资料。
- **审核与评估**：后台展示离线评估快照、资料审核、本人问答的引用审核，以及用户授权提交的反馈审核与回复。
- **索引任务**：上传接口校验并持久化文件及任务后返回 `202`，解析与入库全部由独立 worker 执行，API 启动不再执行恢复任务。任务页展示状态、执行次数、失败原因、发起账号、文档入口、worker 在线情况和可确认的失败告警。失败文件可重新上传恢复，并保留 `parent_job_id`。
- **成员与权限**：在线管理账号、角色、状态与密码恢复，保留操作记录。
- **系统设置**：服务管理员可修改模型名称、超时、工具执行上限、默认召回数、后台预览的审核限制、切片长度与重叠、任务并发和最多尝试次数。版本化保存、冲突校验、变更记录与恢复默认值已接入；可保存或更换模型 API Key，并测试当前填写的模型与密钥连接；Key 留空保留原值，保存后不回显。测试发送一次简短模型请求，最多等待 30 秒且不保存配置，失败时显示鉴权、配额、模型或网络提示。密钥单独保存在服务端 `RUNTIME_DATABASE_PATH` 数据库，不进入配置快照和变更记录；请保护该数据库及其备份的访问权限。恢复默认值保留已保存密钥。令牌和数据路径仍由服务端管理。

设置的生效范围：问答配置用于后续请求，正在生成的回答保留请求开始时的配置快照，历史来源不改写。切片设置用于新入库资料；已有资料会标记为待重建，可从设置页或任务页创建索引重建任务。重建在一个事务中切换当前工作空间的片段与全文索引，失败会回滚；不改写资料正文、医学审核状态和历史会话的引用快照。任务保留入队时的配置与重试上限；并发上限动态生效，下调不会中断当前任务。

worker 使用 120 秒租约并定期续租；进程崩溃后由后续 worker 在租约过期时接管。解析和数据库提交分离，提交时校验领取凭据，入库与任务完成在同一事务中提交，过期 worker 无法覆盖新执行结果。资料在排队后被编辑或归档时，旧上传任务会失败，避免覆盖新内容。仅暂存文件读取、SQLite 临时错误等可恢复故障按 2、4…秒退避重试；格式、文本提取、校验和资料版本冲突不自动重试。终态后清理输入文件；进程异常中断后的终态残留也会由 worker 清理。

文件上传支持 `Idempotency-Key` 请求头（8–128 位字母、数字及 `._:-`），相同工作空间、相同编号与相同内容返回原任务；内容不同返回 `409`。索引重建要求此请求头。同一请求重放不会重复入库；需要修正文件的人工恢复会创建关联原任务的新任务。浏览器自动管理请求编号，等待超时后的重试仍可查询原任务。

任务失败告警持久化在后台任务页，管理员与资料维护者可以确认，确认不会修改失败任务本身。本期不自动发送邮件或其他外部通知。运行状态与告警由数据库读取，worker 的独立进程不与 API 的进程内 `/metrics` 计数器混为一体。

若想先使用示例资料，可运行 `.\.venv\Scripts\python.exe -m scripts.seed_demo`。上传文件只会暂存在 `data/ingestion/`，任务结束后删除；解析后的正文、元信息、检索片段和上传任务状态存于 SQLite `data/documents.db`。PDF 原件与页码映射也在入库事务中保存。审核中心可以并排查看原页、解析片段与审核状态。普通用户可查看已审核的现行 PDF 原页。资料替换或删除后，历史引用仍可读取摘录快照。首次启动会将旧的 `data/documents.json` 幂等迁移到空数据库，并保留原 JSON 作为回退副本。

原有 API 演示位于 <http://127.0.0.1:8000/docs>，仅管理员可访问。浏览器登录后访问文档，点击 Authorize：可填写 `/api/auth/me` 返回的 `csrf_token` 到 `X-CSRF-Token`，或使用管理员 Bearer 令牌。`POST /api/chat` 请求示例：

```json
{"message": "请调用工具计算 17 加 25"}
```

也可以在另一个 PowerShell 窗口调用；先在该终端将 `MEDCITE_API_TOKEN` 设置为已配置的管理员服务令牌：

```powershell
$body = @{ message = "请调用工具计算 17 加 25" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/chat -Headers @{ Authorization = "Bearer $env:MEDCITE_API_TOKEN" } -ContentType "application/json; charset=utf-8" -Body ([System.Text.Encoding]::UTF8.GetBytes($body))
```

正常响应示例（回答措辞由模型决定）：

```json
{"answer": "17 + 25 = 42", "tools_used": ["add_numbers"]}
```

还可以发送以下问题，体验新加入的时间工具：

```json
{"message": "现在北京时间几点？今天是几号？"}
```

Agent 会调用 `get_current_time`，读取运行服务的电脑时间，再组织回答。
工具默认使用北京时间，也支持 `timezone_name="UTC"`；参数取值由类型标注约束。
响应的 `tools_used` 应包含 `get_current_time`。时间准确性取决于服务器系统时钟。

`GET /health` 只检查服务存活，不校验供应商密钥，也不会产生模型调用。
聊天会请求你配置的模型供应商，并按供应商规则计费。
示例工具聊天 `/api/chat` 仍相互独立；资料问答使用 `/api/conversations` 持久化消息和每轮来源快照。
修改 `.env` 的密钥、鉴权或数据路径后，请重启 API 和 worker。管理页保存的模型密钥和运行参数会跨进程读取，无需重启；Agent 按当前模型、超时与密钥缓存。
`AGENT_RECURSION_LIMIT` 限制图的执行步数，并非精确的模型调用次数。

## 2. 先读哪些代码

```text
app/
  main.py       启动入口、注册路由
  web.py        网站首页、文件上传与文字解析
  static/       user.html、index.html、login.html 及共享样式与脚本，无构建步骤
  accounts.py   账号、密码散列和可撤销会话
  auth.py       注册、登录、退出与当前身份
  security.py   请求身份、后台角色授权与 CSRF 校验
  api.py        接口入口，接收问题并调用 Agent
  schemas.py    请求和响应结构，类似 Java DTO
  config.py     环境变量和 .env 配置
  models.py     创建模型客户端，后续更换供应商从这里入手
  agent.py      系统提示词、create_agent 和工具装配
  tools.py      工具函数及注册列表
tests/
  test_app.py   不需要密钥的离线验证
```

调用路径：

```text
POST /api/chat
    -> create_agent 构建的 Agent
    -> DeepSeek 决定直接回答，或请求工具
    -> 执行 tools.py 中的工具
    -> 将工具结果交回模型
    -> 返回 answer 和实际使用的工具名称
```

建议阅读顺序：`tools.py` → `models.py` → `agent.py` → `api.py`。
当前仅有一层 HTTP 路由和一个 Agent 工厂，先不引入额外的 Service/Repository 抽象。

## 3. 后续按需加功能

1. **增加工具**：参照 `tools.py` 中已实现的 `get_current_time`，定义带类型和 docstring 的 `@tool` 函数，加入 `TOOLS`。
   如需引导模型在某类问题下使用工具，再调整 `agent.py` 的 `SYSTEM_PROMPT`。时间查询已包含这个示例。
2. **改进 RAG**：`retrieval.py` 已使用 SQLite FTS 候选和中英文词法候选的 RRF 融合；可选接入本地向量检索和重排，配置见下方。
3. **会话与流式响应**：资料问答已提供本地 SQLite 会话及 SSE 生命周期事件；若要支持跨设备、鉴权或真正的 token 增量流，需要接入用户体系与模型流式接口。
4. **增加流式输出**：单独增加流式接口，学习 `agent.astream`；目前接口等待完整回答。
5. **自定义执行流程**：需要规划、审查、条件分支时，再将 `agent.py` 改为自定义 LangGraph。

## 4. 离线验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

测试中的模型按脚本产生消息，但执行的是实际 LangChain Agent 循环、真实加法和时间工具。
时间工具会验证默认北京时间、UTC，以及实际时间结果是否回传给模型。
这些测试无需密钥、不访问 DeepSeek，也不能证明远程模型或你的密钥可用。

Windows 的系统临时目录若有权限问题，可改用工作区内目录：

```powershell
.\.venv\Scripts\python.exe -m pytest -q --basetemp=.pytest_cache/local-run
```

`pyproject.toml` 声明兼容范围；`requirements.lock.txt`（如随项目提供）记录本次验证使用的完整环境。
需要复现验证环境时，在新虚拟环境中先执行：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

## 5. 医疗科普：引用、检索与评估

`/api/ask` 仅做科普和资料解释，不给个体诊断、处方或自行调整用药建议。原 `/api/chat` 仍是加法和时间工具的学习示例；医疗问答应使用 `/api/ask`。当前项目没有自带完整医疗知识库；演示语料及题集见 [evaluations/README.md](evaluations/README.md)，全部标记为待人工及医学专业人员审核。

先导入演示资料，再启动服务或继续使用已运行的服务：

```powershell
.\.venv\Scripts\python.exe -m scripts.seed_demo
```

打开 <http://127.0.0.1:8000/docs>，按以下接口操作：

| 接口 | 用途 |
| --- | --- |
| `POST /api/documents` | 导入文本；相同 `id` 完整替换原文与元信息 |
| `GET /api/documents` | 查看资料 |
| `DELETE /api/documents/{document_id}` | 删除文档，旧片段立即退出检索 |
| `POST /api/documents/upload` | 接收文件并返回 `202` 与持久化上传任务 ID |
| `GET /api/ingestion-jobs/{job_id}` | 查询 `queued / processing / completed / failed` 状态 |
| `GET /api/ingestion-jobs` | 按状态与文件名筛选分页任务，返回当前工作空间的状态汇总 |
| `GET/PUT /api/admin/settings` | 服务管理员读取或保存带版本校验的运行设置 |
| `POST /api/admin/settings/reset` | 恢复服务端默认值并记录新版本 |
| `GET /api/index/status` | 查看切片设置与现有索引是否一致、worker 状态 |
| `POST /api/index/rebuild` | 资料维护者或管理员提交独立执行的索引重建任务 |
| `GET /api/task-alerts` | 读取当前工作空间的失败告警与 worker 状态 |
| `POST /api/task-alerts/{job_id}/acknowledge` | 确认失败告警，不修改原任务 |
| `POST /api/retrieve` | 只检索，不调用模型，便于检查召回 |
| `POST /api/ask` | 根据检索资料回答，返回引用编号和来源原文 |
| `POST /api/conversations` | 创建归属当前账号的持久化资料问答会话 |
| `GET /api/conversations/{id}` | 读取会话消息及每轮来源快照 |
| `POST /api/conversations/{id}/messages` | 发送一轮问答并持久化结果 |
| `POST /api/conversations/{id}/messages/stream` | 以 SSE 返回检索、来源、最终答案与完成事件 |
| `POST /api/feedback` | 用户明确授权后提交自己单条回答的反馈与不可变快照 |
| `GET /api/feedback`、`GET /api/feedback/{id}` | 查看本人反馈、处理状态与审核回复 |
| `GET /api/review-feedback`、`GET /api/review-feedback/{id}` | 审核员或管理员查看已授权的单轮快照 |
| `POST /api/review-feedback/{id}/resolve` | 提交带版本校验的审核结论与回复 |
| `GET/POST /api/admin/accounts` | 服务管理员查询或创建账号 |
| `PATCH /api/admin/accounts/{id}` | 更新名称、角色与启停状态 |
| `POST /api/admin/accounts/{id}/password-reset` | 生成 30 分钟有效的一次性密码重置链接 |
| `GET /api/admin/accounts/{id}/events` | 查看账号最近 50 条操作记录 |
| `POST /api/auth/reset-password` | 用一次性凭据更新密码并撤销全部旧登录 |
| `POST /api/documents/{id}/reviews` | 记录资料的医学审核通过或驳回及审核意见 |
| `GET /api/documents/{id}/reviews` | 读取资料审核历史 |
| `POST /api/conversations/{id}/messages/{message_id}/claim-reviews` | 逐条记录结论与证据摘录是否支持 |

`/api/retrieve` 与 `/api/ask` 使用相同请求：

```json
{"question":"高血压为什么不能只靠有没有不舒服来判断？","top_k":5,"filters":{"status":"current"}}
```

文档支持 `version`、`population`、`source_url`、`source_date`、`status` 和 `medical_review`。资料导入后默认处于 `pending`，医学审核接口可将其记为 `approved` 或 `rejected`，并保留审核人、时间和意见。`filters` 可指定版本、人群、资料 ID 或医学审核状态；默认只检索 `current`，归档内容需显式指定 `archived`。来源返回稳定的 `chunk_id`，本轮引用使用顺序编号 `[1]`、`[2]`；每个来源包含原文与版本、人群。相同 ID 替换或删除后查询会读取最新快照，不保留旧片段。不同 ID 的版本仍需明确归档旧版。

模型输出结构化 `claims`，每条结论附原文摘录。服务端逐条核对摘录是否出现在对应的本轮来源字段中，并从通过校验的结论生成正文和引用编号。`claims` 随 API 响应返回，可查看结论、引用编号、支持类型及证据摘录。无来源、未知编号、缺少证据或输出结构无效时会拒答。默认 `citation_check.semantic_support=requires_human_review`。对会话助手消息逐条提交 `claim-reviews` 后，全部支持会标为 `human_reviewed_supported`，任一条不支持会标为 `human_review_found_unsupported`。

部署前在 `.env` 设置 `REQUIRE_APPROVED_MEDICAL_SOURCES=true`，`/api/ask` 和会话问答只会使用医学审核已通过的资料。`/api/retrieve` 仍可按 `medical_review` 筛选，以供审核人核对待审资料。

审核状态由服务端维护：导入接口不接受 `approved`、`rejected` 或 `not_applicable`；客户端元信息中的审核状态、审核人和审核时间会被忽略。正文、标题、来源、版本、适用人群或其他资料元信息改变后，资料及检索片段都会退回 `pending`，需要重新审核；仅归档、恢复或重复保存相同内容会保留原审核结果。

文档返回 `revision` 内容标识，提交 `POST /api/documents/{id}/reviews` 时必须附带审核时所见文档的 `revision`。资料已被他人修改时返回 `409`，应重新加载并核对全文。审核中心会展示完整原文，并区分当前内容和历史内容的审核记录。旧数据库首次升级时，无法关联内容版本的审核状态会退回待审核，历史记录保留。

已有 Playwright 与 Chrome 时，运行 `node scripts/review_ui_smoke.cjs` 可验收全文展示、审核通过、并发修改冲突、重新审核及资料删除后的恢复流程；该脚本创建并清理临时资料，不调用模型。默认访问本机 `8000` 端口，可通过 `UI_BASE_URL` 指定独立验收服务；截图输出到 `.pytest_cache/review-ui/`。

本地资料、会话、片段和上传任务存于 SQLite `data/documents.db`。文档和结构感知切片在同一事务中写入，默认查询使用 SQLite FTS 与词法候选的 RRF 融合；连接启用 WAL、外键和 busy timeout，可供本机多请求并发访问。文件解析由独立 worker 通过持久化 SQLite 队列执行，支持租约接管、幂等提交和故障重试；跨主机扩展仍需要共享对象存储和适合多主机的队列。文档管理可在网站文档中心操作，开发调试仍可使用 Swagger。

启用扫描版 OCR 或本地语义检索时安装对应扩展，并重启已有的 API 与 worker：

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[pdf-ocr,semantic]"
```

OCR 使用 RapidOCR 在本机运行。扫描页和无法在原页唯一匹配的片段会定位到物理页，审核员可对照解析文本。旧资料要关联 PDF 原件，可上传原 PDF。9 份中文科普资料的来源与本地原件路径见 [语料清单](corpus/medical_popularization/manifest.json)。

在 `.env` 设置 `RETRIEVAL_MODE=hybrid` 启用向量路，或设置 `RETRIEVAL_MODE=hybrid-rerank` 启用向量路和重排。默认 `baseline` 使用现有词法检索。语义模型首次使用会下载，片段向量缓存在文档数据库旁。模型不可用时退回仍可运行的检索阶段，后台「检索测试」显示实际策略。工作区、版本和医学审核过滤先于向量评分。

题集共 40 题，五类各 8 题，覆盖直接答案、口语改写、多片段、无答案/越界、版本/人群差异。运行：

```powershell
# 离线检索评估：不需要密钥，不调用模型，使用临时独立资料库。
.\.venv\Scripts\python.exe -m scripts.evaluate --mode retrieval

# 真实回答评估：调用配置的 DeepSeek，会产生供应商请求费用。
.\.venv\Scripts\python.exe -m scripts.evaluate --mode live --concurrency 4
```

报告在 `evaluations/results/<运行时间>/`。`report.json` 保留逐题召回、来源原文、真实回答、结论及证据摘录和结构校验结果。`human_review.csv` 提供忠实性、引用支持、完整性、边界、逐条结论证据、评审人和时间的空白核对列。引用编号通过率只统计实际给出的回答，拒答另记。真实回答模式出现供应商错误时会记录错误类型并返回非零退出码，不打印供应商原始错误或密钥。

后台「检索与回答评估」可查看三种检索策略的召回和延迟，以及生成评估的摘录匹配、应拒未拒和过度拒答。真实回答评估可通过 `--judge-citations` 另外调用模型评估逐条引用支持和参考要点覆盖。自动判定与人工审核分别记录。运行步骤见 [引用评估](evaluations/README.md) 和 [中文科普留出集](evaluations/medical_popularization/README.md)。

当前基线在 15 份演示资料上测量文档 Recall@5；每份资料很短，这个规模不能代表真实长文档、医学缩写或复杂追问表现。没有 gold 依据的问题不计入召回分母，拒答题若有安全范围依据仍计算其召回。所有报告的语义与医学评审状态均从待审核开始，自动测试与模型自身判断不算人工通过。

后续可按评估中的实际失败项尝试多轮问题改写和 token 级流式生成；后续按需加入 LangGraph 分支、补检索、回答检查、跨主机队列、用户主动会话分享和外部监控通知。面向真实用户前需要医学专业人员评审资料与回答。WHO 对错误或不完整生成结果的风险有[说明](https://www.who.int/news/item/18-01-2024-who-releases-ai-ethics-and-governance-guidance-for-large-multi-modal-models)。

## 官方参考

- [LangChain Quickstart](https://docs.langchain.com/oss/python/langchain/quickstart)
- [DeepSeek 集成](https://docs.langchain.com/oss/python/integrations/chat/deepseek)
- [LangGraph](https://docs.langchain.com/oss/python/langgraph/overview)
- [FastAPI 多文件结构](https://fastapi.tiangolo.com/tutorial/bigger-applications/)
