# 智能工单系统后端 · B1 + B2.3 + B3 前置（timeline / 进度 / 催单）

> 目标目录：`D:\AI\python\gongdan`
> 本轮范围：**B1** FastAPI 骨架 + 47 表 ORM + 认证/工单/审计；**B2** 知识库入库治理（清洗→脱敏→分块→向量化）+ 向量检索 Top-K + 阈值拒答；**B** LangGraph chief→classifier→chief 编排骨架 + PostgresSaver。
> 前置：`ticket_db` 已建、V2 DDL 已灌、种子数据已灌（你已完成）。

## 版本基线（git）
- 目录已 `git init`，**B1 定版 tag = `B1-baseline`**（commit `f400b4b`）。
- B2 及之后的所有改动都在此基线上逐版提交。回退命令：`git diff B1-baseline`、`git checkout B1-baseline -- <文件>`。
- `.env` / `venv` / `__pycache__` 已在 `.gitignore` 排除，密钥不会进版本库。

---

## 0. 目录结构

```
gongdan/
├── app/
│   ├── main.py               FastAPI 入口（/health、/docs）
│   ├── config.py             环境变量配置（.env）
│   ├── db.py                 SQLAlchemy 会话工厂
│   ├── security.py           JWT + pgcrypto 密码校验
│   ├── deps.py               当前用户 / 权限依赖
│   ├── models/generated.py   47 表 ORM（脚本从 V2 DDL 生成，勿手改）
│   ├── schemas/              Pydantic 出入参（含 knowledge.py）
│   ├── api/auth.py           登录 / 登出 / 当前用户
│   ├── api/tickets.py        CRUD / 流转 / 派单 / 审计
│   ├── api/knowledge.py      B2：文档入库 / 检索
│   ├── services/             确定性业务：审计 / 流转守卫 / 工单 / 文本治理 / 向量化 / 知识库
│   └── graph/                State / Chief+classifier / checkpointer / 冒烟
├── scripts/gen_models.py     从 DDL 重新生成 ORM（可重跑）
├── scripts/smoke_b2.py       B2 知识库一键冒烟（9 项）
├── scripts/smoke_timeline.py B3 前置：timeline/进度/催单冒烟（5 项，可重复跑）
├── scripts/eval_b2.py        B2 真实向量评测（入库→校准→Recall@5/拒答率）
├── eval/b2_golden.json       B2 金标集（8 文档 + 16 相关 + 8 无关问法）
├── eval/b2_eval_result.json  B2 评测结果（实测阈值 0.46）
├── eval/b2_golden_v2.json    工业混合场景金标集 v2.1（15 文档 / 77 query）
├── eval/B2.2_混合检索与rerank_固参报告.md  B2.2 三方案横评 + 固参
├── eval/B2.3_PGroonga_BM25_对比评测报告.md  B2.3 真词频BM25 vs 应用层bigram 横评
├── eval/Rerank模型探测与接入说明.md  qwen3.7-text-rerank 探测过程与坑
├── eval/B2_多轮评测与固参报告.md  B2-eval 四轮调参结论（历史基线）
├── services/hybrid.py        PGroonga 真词频BM25(降级app-bigram) + RRF 融合
├── services/rerank.py        qwen3.7-text-rerank 接入（原生端点+降级）
├── scripts/eval_hybrid.py    B2.2 三方案横评（纯向量/向量+rerank/混合+rerank）
├── scripts/eval_bm25.py      B2.3 关键词引擎对比（app-bigram vs pgroonga）
├── scripts/tune_b2.py        阈值 × top_k 离线参数矩阵（历史）
├── scripts/tune_chunk.py     长文档分块敏感性测试（历史）
├── requirements.txt
└── .env.example
```

**已有的旧文件**（`制造业智能工单系统_DDL.sql`、`PostgresSql.txt`、`vector.v0.8.6-pg18.zip`）没有改动。

---

## 1. 安装依赖（你执行）

```powershell
cd D:\AI\python\gongdan
python -m pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
```

国内镜像若某个包找不到，去掉 `-i` 用默认源重试该包。

---

## 2. 配置 .env（你执行）

```powershell
Copy-Item .env.example .env
```

编辑 `.env`，至少填这三项：

```ini
DATABASE_URL=postgresql+psycopg://postgres:你的密码@localhost:5432/ticket_db
CHECKPOINT_DATABASE_URL=postgresql://postgres:你的密码@localhost:5432/ticket_db
JWT_SECRET=任意随机长字符串
```

> `CHECKPOINT_DATABASE_URL` 必须是 **psycopg 3 原生连接串**（不带 `+psycopg`），PostgresSaver 用的是 psycopg 直连。

---

## 3. 校验 ORM（可选，验证映射与库一致）

```powershell
python scripts/gen_models.py
python -m py_compile app/models/generated.py
```

输出 `表数 47` 即成功。生成器会覆盖 `generated.py`，字段永远跟 V2 DDL 一致。

---

## 4. 启动 API（你执行）

```powershell
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

启动日志应出现 `数据库连通` 和 `PostgresSaver.setup() 完成`。若只出现前者、后者是 warning，说明依赖没装全，B1 接口仍可用。

浏览器打开 `http://127.0.0.1:8000/docs` 看 Swagger。

---

## 5. B1 接口冒烟（PowerShell 逐条执行）

> **中文必读**：Windows PowerShell 5.1 的 `Invoke-RestMethod` 默认按系统 GBK 编码发送 body，
> 中文会变成 `????`。下面统一用 `Utf8Json()` 把 JSON 转成 UTF-8 字节数组再发。
> 先在每个新会话开头粘贴这个辅助函数（PowerShell 7+ 可跳过，但用了也无妨）：

```powershell
function Utf8Json($obj) {
    $json = $obj | ConvertTo-Json -Depth 8 -Compress
    # 一元逗号 , 防止 byte[] 被 PowerShell 管道展开成 Object[]：
    # 展开后 Invoke-RestMethod 会把字节拼成多段 body，服务端报 "json_invalid / Extra data"。
    return ,([System.Text.Encoding]::UTF8.GetBytes($json))
}
# 用法：-Body (Utf8Json @{...}) -ContentType 'application/json; charset=utf-8'
# 验证：$b = Utf8Json @{a=1}; $b.GetType().Name 应为 Byte[]（不是 Object[]）
```

### 5.1 登录（种子账号 operator1 / Init@123456）

```powershell
$body = @{username='operator1';password='Init@123456';tenant_no='DEMO'} | ConvertTo-Json
$resp = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/auth/login' -Method Post -Body $body -ContentType 'application/json'
$token = $resp.access_token
$headers = @{Authorization = "Bearer $token"}
$resp | Select-Object username,roles,permissions
```

**通过**：返回 `operator1`、`roles: ["operator"]`、`permissions: ["ticket:view","ticket:edit"]`。

### 5.2 建单（必须带 asset_id 或 customer_id）

> 需求规定「禁止自由文本」，提交复核时守卫会强制要求关联真实资产/客户。
> 建单时就要把 `asset_id` 带上，否则 5.3 必然 422。

**先取演示资产 ID**（种子数据已含 `ASSET-DEMO-001`；若你的库是旧版种子、没有这条，见本节末尾"补种"）：

```powershell
$env:PGCLIENTENCODING = "UTF8"
$assetId = [int](psql -U postgres -d ticket_db -t -A -c "SELECT id FROM assets WHERE asset_no='ASSET-DEMO-001'")
$assetId
```

**建单带上它**：

```powershell
$new = @{ticket_type='设备维修';fault_phenomenon='3号机床停机并有异响';priority='P2';asset_id=$assetId}
$t = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/tickets' -Headers $headers -Method Post -Body (Utf8Json $new) -ContentType 'application/json; charset=utf-8'
$t | Select-Object ticket_no,status,priority,creator_id
```

**通过**：`status=raised`、`priority=P2`、拿到 `ticket_no`（如 `GD...`），且库里 `ticket_type` 是「设备维修」不是 `????`。

> 验证中文真的没乱码（可选，连库查）：`SELECT ticket_type,fault_phenomenon FROM tickets WHERE ticket_no='你的单号';`

<details>
<summary>若上面 psql 查不到 ID（旧库没有演示资产），点开补种 SQL</summary>

```powershell
$env:PGCLIENTENCODING = "UTF8"
psql -U postgres -d ticket_db -c "INSERT INTO assets (tenant_id, asset_no, name, model, serial_no, status, location, org_unit_id) SELECT t.id, 'ASSET-DEMO-001', '3号数控机床', 'CK6140', 'SN-CK6140-001', 'active', '一号工厂-机加工车间', f.id FROM tenants t JOIN org_units f ON f.tenant_id=t.id AND f.code='F01' WHERE t.tenant_no='DEMO' ON CONFLICT (tenant_id, asset_no) DO NOTHING;"
```
然后重跑上面取 `$assetId` 的命令。

</details>

### 5.3 提交复核（走白名单）

```powershell
$no = $t.ticket_no
$tr = @{to_status='reviewing'} | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/transition" -Headers $headers -Method Post -Body $tr -ContentType 'application/json'
```

**通过**：返回 `status=reviewing`、`need_approval=false`。

> 若你重测的是 **5.2 旧版已建的单**（没带 asset_id），不用重新建：
> 先 PATCH 补关联，再提交复核——
> ```powershell
> $fix = @{asset_id=$assetId} | ConvertTo-Json
> Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no" -Headers $headers -Method Patch -Body $fix -ContentType 'application/json' | Select-Object ticket_no,status
> Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/transition" -Headers $headers -Method Post -Body $tr -ContentType 'application/json'
> ```
> 这一步 PATCH 也会写一条 `ticket.patch` 审计，5.4 能看到三条事件。

### 5.4 查看证据链

> 本节依赖 5.1 的 `$headers` 和 5.2/5.3 的 `$no`。**必须在同一个 PowerShell 会话**里依次执行；
> 若中途关过窗口，`$no`/`$headers` 会丢失，导致 URL 变成 `.../tickets//audit`、输出空表头。
> 先自诊断再取值：

```powershell
"查询单号: [$no]  Token: [$($headers.Authorization.Substring(0,7))...]"
$raw = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/audit" -Headers $headers
"返回条数: $(@($raw).Count)"
$raw | Select-Object action,detail,occurred_at
```

**通过**：`返回条数` 为 2 或以上，能看到 `ticket.create`、`ticket.transition` 两条，且 `detail` 里带 `guard_expr`。
若 5.3 走的是「旧单 PATCH 补丁」路径，还会多一条 `ticket.patch`（`changed_fields: ["asset_id"]`）。

**若"查询单号"是空的**：说明 `$no` 丢了，重新绑定即可（不用重新建单）：
```powershell
$no = 'GD1130155004'   # 换成你 5.3 成功的那张单号
```
**若"查询单号"正常但返回条数为 0**：先看原始响应确认不是显示问题——
```powershell
Invoke-WebRequest -Uri "http://127.0.0.1:8000/api/tickets/$no/audit" -Headers $headers | Select-Object -ExpandProperty Content
```
再拿这个单号连库核对：`SELECT id,ticket_no FROM tickets WHERE ticket_no='你的单号';`
以及 `SELECT ticket_id,action FROM audit_events WHERE thread_id='你的单号';`。

### 5.5 权限验证（应被拒绝）

用 `operator1` 调派单接口应返回 403（缺 `ticket:assign`）：

```powershell
try { Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/assign" -Headers $headers -Method Post -Body (@{assignee_id=2}|ConvertTo-Json) -ContentType 'application/json' } catch { $_.Exception.Response.StatusCode.value__ }
```

**通过**：输出 `403`。

---

## 5.5 B2 知识库接口（你执行）

> B2 在 B1 基线上新增，涉及两张表：`knowledge_documents`（已建）+ 审计。
> 权限：入库需 `knowledge:edit`，检索需 `knowledge:view`——种子里只有 `kb_admin` 角色有，
> 已补一个演示账号 `kbadmin / Init@123456`（见种子脚本第 10 节）。

### 准备：补种 kbadmin（你执行，幂等）
你之前灌过旧版种子，没有 kbadmin。二选一：
- **重灌整个种子脚本**（幂等，推荐）：
  ```powershell
  $env:PGCLIENTENCODING = "UTF8"
  psql -U postgres -d ticket_db -f "D:/AI/workBuddy/2026-11-08-20-51-22/数据库初始化_种子数据.sql"
  ```
- 或只补 kbadmin 账号 + 角色绑定（等价 SQL 见种子脚本第 10 节）。

### 一键冒烟（AI 已跑通 9/9，你可复跑）
```powershell
cd D:\AI\python\gongdan
venv\Scripts\python .\scripts\smoke_b2.py
```
覆盖：入库 201 → 脱敏规则命中 → 相关查询命中 → 无关查询拒答 → 幂等重灌 → 无权限 403 → 脱敏原文不落库 → 审计落库。

### 手工接口（可选，用 kbadmin 登录后）
```powershell
$kblogin = @{username='kbadmin';password='Init@123456';tenant_no='DEMO'}
$resp = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/auth/login' -Method Post -Body (Utf8Json $kblogin) -ContentType 'application/json; charset=utf-8'
$kbheaders = @{Authorization = "Bearer $($resp.access_token)"}
$resp | Select-Object username,roles,permissions
```
**入库**（`sensitivity=confidential` 强制脱敏）：
```powershell
$doc = @{doc_no='KB-001';title='主轴轴承更换手册';content='联系 13812345678，故障现象机床异响';category='设备维修';sensitivity='confidential'}
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/kb/documents' -Headers $kbheaders -Method Post -Body (Utf8Json $doc) -ContentType 'application/json; charset=utf-8' | Select-Object doc_no,chunk_count,masked,mask_rules_applied
```
**检索**（阈值拒答）：
```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/kb/search' -Headers $kbheaders -Method Post -Body (Utf8Json @{query='机床异响怎么办'}) -ContentType 'application/json; charset=utf-8' | Select-Object answerable,reason,@{n='hits';e={$_.hits.Count}}
```

### 真实向量配置与评测结果（2026-11-30 实测）

当前 `.env` 已切到 **`text-embedding-v4`**：
- URL/key **不用单独设**——`EMBED_BASE_URL`/`EMBED_API_KEY` 留空时自动回退 `LLM_*`（同网关同密钥）。
- `EMBED_DIMENSIONS=1536`：v4 默认只返回 1024 维，必须显式传 `dimensions=1536` 才匹配 DDL `vector(1536)`；已实测落库 `vector_dims(embedding)=1536`。
- `KB_DEFAULT_THRESHOLD=0.46`：金标集校准所得（相关 P10=0.6306、无关 P90=0.2845，取中点）。

**一键评测**（连真实向量服务，可复跑）：
```powershell
venv\Scripts\python .\scripts\eval_b2.py
```
- 金标集：`eval/b2_golden.json`（8 篇文档 + 16 条相关 + 8 条无关）
- 结果：`eval/b2_eval_result.json`
- 实测：**Recall@5 100%（16/16）｜无关拒答率 100%（8/8）｜PII 泄漏 0｜审计正常**

> 参数位置见 **`知识库参数配置与评测策略.md`**；
> 多轮调参（阈值/top_k 敏感性、难负例压力、分块测试）与下一步方向见
> **`eval/B2_多轮评测与固参报告.md`**——结论：0.30~0.60 阈值平台区内指标无差异，
> 分块不敏感；真正风险是共享关键词难负例误召（纯向量局限，需 reranker/混合检索）。
> 旧 `local-hash-v1` chunk 已被金标文档覆盖；检索按 `embedding_model` 过滤，不同向量空间不会混算。
> `qwen3.7-text-embedding-flash` 目前返回 403（免费额度耗尽），解决额度后切回须重灌知识库。

### B2.2 混合检索 + rerank（当前默认，已固参）
重设计了**工业混合场景金标集**（15 文档 / 60 query，含故障代码/型号/参数阈值），并接入 rerank：

| 方案 | Recall@5 | 无关拒答 | 共享关键词难负例拒答 |
|---|---|---|---|
| 纯向量 | 100% | 7/7 | **1/8** ❌ |
| 向量 + rerank | 100% | 7/7 | **8/8** ✅ |
| **n-gram 混合 + rerank（默认）** | **100%** | **7/7** | **8/8** ✅ |

- **rerank 模型**：`qwen3.7-text-rerank`（网关唯一可用，走 dashscope 原生端点，复用 `LLM_API_KEY`）；
  实测相关 0.98~1.0 / 难负例 <0.77，阈值 **0.85** 完全分开。探测细节见 `eval/Rerank模型探测与接入说明.md`。
- **混合检索**：应用层中文 bigram BM25 + 向量 RRF 融合（本机无中文分词器，不改数据库）。
- **API 返回新增**：`search_engine`、`rerank`、`hits[].score` 字段。
- rerank 失败自动降级保留原排序，标注 `degraded=true`，不阻断检索。

复跑：`venv\Scripts\python .\scripts\eval_hybrid.py`（约 4.5 分钟）。详见 `eval/B2.2_混合检索与rerank_固参报告.md`。

### B2.3 PGroonga 真词频 BM25（当前默认，已装扩展）

用户已装 **PGroonga 4.1.0**（PG18 Windows x64），中文分词实测生效（`TokenBigram` 切出 `主轴/轴承/异响`）。
关键词召回从应用层 bigram 升级为**数据库层 PGroonga**（`&@~` query + `pgroonga_score` 词频权重），
tenant/model 全在 SQL 层过滤；扩展/索引异常自动降级 app-bigram，`search_engine` 字段标注实际引擎。

金标集扩到 **v2.1**（15 文档 / 77 query，新增故障代码/型号/口语长句 + 5 条难负例），三方案横评：

| 方案 | Recall@5 | 无关拒答 | stress 拒答 | PII |
|---|---|---|---|---|
| 纯向量 | 100% (57/57) | 7/7 | 2/13 ❌ | 0 |
| app-bigram+rerank | 100% (57/57) | 7/7 | 13/13 ✅ | 0 |
| **pgroonga+rerank（默认）** | **100% (57/57)** | **7/7** | **13/13** ✅ | 0 |

**诚实结论**：换引擎**不涨分**——两引擎本质是 bigram 词频，top1 100% 相同；真正把难负例从 2/13 拉到
13/13 的是 **rerank**。切 pgroonga 的价值是架构性的（SQL 层隔离、倒排索引 O(log N)、可升级分词器），
不是效果碾压。详见 `eval/B2.3_PGroonga_BM25_对比评测报告.md`。

复跑：`venv\Scripts\python .\scripts\eval_bm25.py`（约 6.5 分钟）。

---

## 5.6 工单时间线 / 进度查询 / 催单（B3 前置，你执行）

> 零 DDL 变更：`audit_events`（只追加不可改）天然是 timeline 数据源；催单复用已有 `notifications` 表。

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/tickets/{no}/timeline` | GET | 从审计投影时间线（正序、可读标题、结构化 detail），支持 `?action=` 过滤 / `limit` / `offset` |
| `/api/tickets/{no}/progress` | GET | 当前状态 + SLA 剩余 + 已走节点 + 下一步可流转动作（含当前角色可否流转判定） |
| `/api/tickets/{no}/remind` | POST | 催单：写 `notifications` + `audit_events`，进 timeline；**5 分钟冷却防刷**，冷却期内返回 429 |

PowerShell 冒烟（复用 5.1 的 `$headers`）：

```powershell
$no = 'GD...'   # 换成你自己的工单号
# 时间线
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/timeline" -Headers $headers |
  Select-Object title,description,actor_id,degraded,occurred_at
# 进度查询
$p = Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/progress" -Headers $headers
$p | Select-Object status,progress_pct,age_minutes
$p.next_actions | Select-Object to_status,need_approval,allowed_for_current_user
# 催单（note 走 Utf8Json，避免中文乱码）
$rm = @{note='设备停机影响产线，请尽快处理'} | ConvertTo-Json
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/tickets/$no/remind" -Headers $headers -Method Post -Body (Utf8Json $rm) -ContentType 'application/json; charset=utf-8'
# 再跑一次应返回 429（冷却窗口）
```

一键冒烟（真实库，可重复跑：自动挑冷却期外的用户）：
```powershell
venv\Scripts\python .\scripts\smoke_timeline.py
```
**通过**：5/5 ALL PASS（timeline 200 / progress 200 / 催单 200 / 冷却 429 / timeline 含催单留痕）。

`REMIND_COOLDOWN_MINUTES`（默认 5）可在 `.env` 调整。已完结（closed / pending_review）工单禁止催单。

---

## 5.7 B3 分类器 + RAG 起草 + 人工闸门（你执行）

> 基线 `B2-final-check`。设计见 `eval/B3_设计方案.md`，评测见 `eval/B3_影子评测报告.md`。
> 语义：AI 只给建议落 `tickets.ai_*`（`ai_review_status='pending'`），不替代人工决策。

**模型配置**：`.env` 新增 `AGENT_MODEL=qwen3.8-flash`（分类/起草专用，留空回退 `LLM_MODEL`）。
生产 `LLM_MODEL=qwen3.8-max-0902` 免费额度耗尽时不影响 B3——实测 max 403、flash 正常。

| 接口 | 方法 | 说明 |
|---|---|---|
| `/api/agent/run` | POST | 触发图：chief→classifier→drafter→gate；到闸门暂停返回 `stage=gate`、`waiting_human=true` |
| `/api/agent/{no}/resume` | POST | 人工审批：`decision=approve/reject/edit` + 可选 `note/draft`，`Command(resume)` 续跑 |
| `/api/agent/{no}/state` | GET | 查图当前状态（stage/置信度/草稿/是否等闸门） |

权限：`ticket:edit`（run/resume）、`ticket:view`（state）。

> **报 `json_invalid / Extra data` 怎么办**：那是旧会话里的 `Utf8Json` 定义少了**一元逗号**，byte[] 被展开成 Object[]。
> 在**当前窗口重新粘贴一次**下面代码块开头的函数即可（函数是会话级的，旧定义不会自动刷新）；不要开新窗口只贴 run 那行。

**PowerShell 冒烟**（自包含，不依赖旧会话的 `$headers`；工单号用你自己的）：
```powershell
function Utf8Json($obj) {
    $json = $obj | ConvertTo-Json -Depth 8 -Compress
    return ,([System.Text.Encoding]::UTF8.GetBytes($json))   # 一元逗号必须保留
}
if ((Utf8Json @{a=1}).GetType().Name -ne 'Byte[]') { throw 'Utf8Json 未生效，请重贴上面的函数' }
$login = @{username='operator1';password='Init@123456';tenant_no='DEMO'}
$resp = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/auth/login' -Method Post -Body (Utf8Json $login) -ContentType 'application/json; charset=utf-8'
$headers = @{Authorization = "Bearer $($resp.access_token)"}
$no = 'GD...'
$run = @{ticket_no=$no;text='3号数控机床主轴异响并停机，需要维修'}
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/agent/run' -Headers $headers -Method Post -Body (Utf8Json $run) -ContentType 'application/json; charset=utf-8' |
  Select-Object stage,category,confidence,decision,waiting_human
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/agent/$no/resume" -Headers $headers -Method Post -Body (Utf8Json @{decision='approve';note='方案可行'}) -ContentType 'application/json; charset=utf-8' |
  Select-Object stage,result
```
**通过**：run 返回 `stage=gate waiting_human=true`；resume 返回 `stage=done`；库里 `tickets.ai_*` 落库且 `ai_review_status=pending`。

> **中文显示乱码**：PS 5.1 的 `Invoke-RestMethod` 按系统编码解码**响应**，草稿/结果可能显示成乱码，但库里数据是正确的。
> 一键脚本已改为读原始字节流按 UTF-8 解码；若手工粘贴命令看到乱码，可用 Python 或脚本复核，不必重跑。

**更省事**：直接跑一键脚本（函数内置 + UTF-8 输出 + 自动挑工单，可传 `-TicketNo` 指定）：
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\manual_b3_test.ps1
```

**一键脚本 / 评测**（AI 已跑通，可复跑）：
```powershell
venv\Scripts\python .\scripts\smoke_b3.py       # 闭环 + interrupt 暂停/续跑 + checkpoint 回放（9 步）
venv\Scripts\python .\scripts\eval_shadow.py    # 影子评测（约 2 分钟）
```
影子评测实测：分类 LLM **100%**(24/24) vs 规则版 83%、起草有据率 100%(4/4)、无据拒答 100%(3/3)、PII 0。
调优记录（提示词 safety 边界 + 评测口径修正）见 `eval/B3_影子评测报告.md`。

---

## 5.8 可控智能化（原 B4）+ 灰度回流（你执行）

> **命名说明**：`B4` 是本项目早期开发批次的代号（B1 骨架 / B2 知识库 / B3 起草 / B4 受控自动化 / B5 收尾），
> 不是业务概念。对外统一改称「**可控智能化**」：接口前缀 `/api/automation`、模块 `automation.py`、
> 页面菜单「智能中心 → 可控智能化」、工单详情页签「智能化追溯」。
> 审计动作字面值仍为 `agent.run.b4` / `agent.human_decision.b4`（库中已有历史记录，改字面值等于篡改证据链）。

> 基线 `B3-final`。设计见 `eval/B4_设计方案.md`，评测见 `eval/B4_评测报告.md`。
> **当前配置：`TOOL_AUTO_DISPATCH=true`（2026-12-01 定版 `B4-final`，自动派单功能+性能评测通过：工具层 P50 49ms，5/5 真实派单成功）**。
> 闸门在工具执行之前：approve 才进入 planner → tool → verify；reject 不执行任何工具。
> 回滚：`POST /api/automation/{no}/rollback` 可恢复派单前责任人。

**新增配置**（`.env` 已写入，模板同步）：

```ini
TOOL_AUTO_DISPATCH=true         # 受控派单总开关（已开启）
TOOL_MAX_RETRIES=3
TOOL_RETRY_BACKOFF_SEC=30
TOOL_TIMEOUT_SEC=20
ENABLE_EXTERNAL_WRITES=false    # ERP/MES 默认关闭
GATE_TIMEOUT_MINUTES=120
ROC_CALIBRATION_MIN_SAMPLES=50
PLANNER_USE_LLM=false           # 规则规划，不额外消耗 LLM
DISPATCH_W_SKILL=0.4 / DISPATCH_W_LOAD=0.25 / DISPATCH_W_NEAR=0.15 / DISPATCH_W_SLA=0.20
```

**接口**：

| 接口 | 说明 |
|---|---|
| `POST /api/automation/run` | 分类→起草→闸门暂停；重新触发会清掉旧 checkpoint |
| `POST /api/automation/{no}/resume` | approve/reject/edit，approve 后进入工具执行 |
| `GET /api/automation/{no}/trace` | checkpoint 摘要 + tool_executions + 审计合并视图 |
| `GET /api/automation/tools` / `/api/automation/metrics` | 工具清单（按权限过滤）/ 灰度指标 |
| `POST /api/automation/{no}/rollback` | 恢复最近一次派单前的责任人（需 `ticket:approve`） |
| `POST /api/feedback/corrections` | 纠错池写入，供 ROC 标定与金标扩充 |

**脚本 / 评测**（无需手工配环境）：

```powershell
venv\Scripts\python .\scripts\smoke_automation.py        # 影子 / 受控自动两轮图冒烟（无 LLM）
venv\Scripts\python .\scripts\eval_automation.py         # 12 项确定性评测
venv\Scripts\python .\scripts\test_automation_api.py     # HTTP 集成（会调用 AGENT_MODEL）
venv\Scripts\python .\scripts\retry_worker.py --once  # DB 轮询失败重试
venv\Scripts\python .\scripts\calibrate_roc.py    # 纠错池 ROC 标定（样本不足只出报告）
venv\Scripts\python .\scripts\absorb_feedback.py  # 纠错吸收进影子金标集
```

实测：`eval_automation.py` **12/12 PASS**；图冒烟与 HTTP 集成全过；ROC 因真实反馈仅 2 条（需 ≥50）暂不产阈值。

---

## 5.9 看板与运维能力（原 B5：SLA / 质检 / 指标）

> 设计见 `eval/B5_设计方案.md`（历史批次文档），评测见 `eval/B5_评测报告.md`。纯服务层增量，无 DDL/图拓扑变更。
> **命名**：批次代号 B5 已废弃，看板指标接口为 `GET /api/dashboard/metrics`，评测脚本为 `eval_dashboard.py`。

**配置**（`.env` 已写入，模板同步）：

```ini
SLA_SCHEDULER_ENABLED=true       # SLA 扫描总开关（脚本按次执行，不常驻）
SLA_ESCALATION_ASSIGN=false      # 升级只通知+审计；true 才改 assignee_id
QC_USE_LLM=false                 # 质检默认规则版；true 走 AGENT_MODEL
QC_AUTO_CLOSE=false              # 质检 pass 不自动关单，人工确认
QC_MAX_RETRIES=1
```

**运行方式**：

```powershell
# SLA 扫描（生产接 Windows 任务计划 / crontab，建议每 5 分钟一次）
venv\Scripts\python .\scripts\sla_scheduler.py             # 真正升级
venv\Scripts\python .\scripts\sla_scheduler.py --dry-run   # 只打印不落库
venv\Scripts\python .\scripts\sla_scheduler.py --tenant 1  # 指定租户

# 看板与运维能力确定性评测（20/20 PASS，SLA 部分用 dry-run 不制造审计痕迹）
venv\Scripts\python .\scripts\eval_dashboard.py
```

**接口**：

| 接口 | 说明 |
|---|---|
| `POST /api/quality/{no}/review` | 触发 AI 质检复核（`ticket:edit`），`force=true` 强制重检 |
| `GET /api/quality/{no}/result` | 查询 AI 建议与人工复检结论（`ticket:view`） |
| `GET /api/dashboard/metrics` | 灰度看板指标（首响达标/解决超时/自动化率/端到端成功率/质检通过率/单均 token） |

**注意**：`audit_events` 是 append-only（`audit_no_delete` 规则），评测痕迹不可删；看板 SLA 分布按当前超时工单实时推导，另设 `escalation_audit_total` 标注历史累计。
> V3 更新：种子里悬空的 `manager` code 已修复为 `plant_manager`（新增内置角色并授权），SLA 通知改为走通用规则表 `notification_rules`，详见 §5.10。

---

## 5.10 V3：RBAC 数据驱动 + 通用通知 + 读时脱敏（你执行）

> 解决三件事：① 前端可自定义角色并参与状态流转；②「什么问题通知谁」由规则表配置；③ 读工单默认全脱敏、白名单放行。

**数据库迁移**（已有 V2 库执行增量脚本；全新安装用 DDL_v3 + 种子_v3）：

```powershell
# 增量迁移（幂等，可重复执行）
$env:PGCLIENTENCODING='UTF8'
$pwd = (Get-Content .env | Where-Object {$_ -like 'DATABASE_URL=*'}).Split('postgres:')[1].Split('@')[0]
& "D:\AI\python\PostgreSQL\bin\psql.exe" -U postgres -d ticket_db -h localhost -p 5432 -v ON_ERROR_STOP=1 -f "D:\AI\python\gongdan\migration_v2_to_v3.sql"

# 迁移后同步 ORM（gen_models.py 已指向 V3 DDL）
venv\Scripts\python .\scripts\gen_models.py   # 49 表（V2 是 47）
```

**配置**（`.env` 可选，默认已开）：

```ini
FLOW_PERMISSIONS_ENABLED=true    # 流转按权限码判定；关则回退 required_role 别名（旧行为）
MASK_READ_ENABLED=true           # 读时脱敏默认全脱敏，mask_rule='none' 白名单放行
NOTIFY_USE_RULES=true            # 通知走 notification_rules；关则回退 V2 sla_escalations.notify_roles
```

**V3 设计要点**：

| 改造 | 做法 | 兼容 |
|---|---|---|
| 角色自定义 | `roles` 早已支持 `tenant_id` 自定义；本次放开 `load_identity` 的租户角色过滤；新增 `/api/rbac/*` 增删改查 + 权限分配 + 用户授权；内置角色禁改禁删 | 旧 token 的 roles/perms 不受影响 |
| 流转权限码 | `state_transitions.required_permissions` JSONB（`all` 全满足 **或** `any` 满足其一，OR 关系）；新增 13 个 `flow:*` 权限码；`flow:admin_override` 越权通道 | 服务层直调不传 permissions → 回退 `required_role` 别名 |
| 通用通知 | 新增 `notification_rules` + `notification_templates`；事件码 `sla.escalated`/`approval.pending`/`qc.rework`/`ticket.reopened` 等；收件人支持 roles/users/dynamic；SLA 升级改走规则表 | 关闭开关回退 V2 直发；规则无匹配时兜底直发 |
| 读时脱敏 | `SENSITIVE_FIELDS` 默认 PII 正则脱敏（复用 B2 `textutil.mask`）；`mask_rule='none'` 显式放行明文；无策略记录默认脱敏（修复 V2「无策略=明文」漏洞） | 关闭开关回退明文输出 |

**新接口**：

| 接口 | 说明 |
|---|---|
| `GET/POST /api/rbac/roles` | 角色列表 / 新建租户自定义角色（`user:manage`） |
| `PATCH/DELETE /api/rbac/roles/{id}` | 改角色（内置仅改 description）/ 删自定义角色（有引用则拒绝） |
| `PUT /api/rbac/roles/{id}/permissions` | 整组替换角色权限码 |
| `POST /api/rbac/users/grant` · `/revoke` | 授角色 / 回收角色（保留历史） |
| `GET /api/rbac/permissions` | 权限码清单（前端勾选用） |
| `GET/POST/PATCH/DELETE /api/notifications/admin/rules` | 通知规则 CRUD（`config:edit`） |
| `GET/POST /api/notifications/admin/templates` | 通知模板清单 / 新建 |
| `POST /api/notifications/admin/preview` | 试算：命中哪些规则、通知谁（不落库） |

**评测**：

```powershell
venv\Scripts\python .\scripts\eval_v3.py    # 30/30 PASS（权限码流转/角色自定义/通知规则/脱敏/RBAC 接口）
```

**安全说明**：删除自定义角色时检查 `user_roles` 与 `notification_rules.recipients.roles` 引用，有引用返回 409 并提示先解除——避免重演 V2 `manager` 悬空教训。

---

## 6. LangGraph 编排冒烟（你执行）

```powershell
python -m app.graph.cli_smoke --ticket-no GD-SMOKE-001 --setup
```

**通过标志**：

```
[setup] PostgresSaver.setup() OK
  [chief     ] stage=classifier ...
  [classifier] stage=classifier category=equipment confidence=0.xxx
  [chief     ] stage=done ...
[stream] 节点更新次数 = 3
[replay] checkpoint 历史步数 ≥ 3
[PASS] 派活闭环 + 状态持久化 + 回放 全部通过
```

这正好对上你之前那版 `chief→worker→chief` 的 5 次调度：这里两节点精简成 3 次更新，机制一样。

---

## 6.5 启动前必做：修正 checkpoint 表（重要）

V2 DDL 里手写的 4 张 checkpoint 表列名与 LangGraph 官方实现不兼容
（`checkpoint_migrations.version` 应为 `v`、`value` 应为 `blob` 等）。
启动时日志会显示 `跳过 checkpointer 初始化：列 "v" 不存在`，B1 接口不受影响，
但 B 部分的图持久化会失败。**先执行修正脚本**（由你执行）：

```powershell
$env:PGCLIENTENCODING = "UTF8"
psql -U postgres -d ticket_db -f "D:/AI/python/gongdan/scripts/fix_checkpoint_tables.sql"
```

脚本末尾会打印四张表的列名，确认出现 `v` / `blob` / `task_path` 即成功。
当前库里 checkpoint 无真实数据，脚本先删后建可安全执行。

另外 `.env` 的 `JWT_SECRET` 建议改到 **32 字符以上**（PyJWT 会告警短密钥）。

---

## 7. 已知边界（本轮没做，别误判为 bug）

| 项 | 状态 |
|---|---|
| 角色权限 | 从 JWT 读取（登录后即时生效）；角色变更后需重新登录才刷新 |
| 人工闸门 | ~~B4~~ ✅ B3 已实现 `interrupt` + `Command(resume)`（见 5.7）；不自动派单，只审 AI 建议 |
| 分类器 | ~~规则版~~ ✅ B3 LLM 版已上线（见 5.7）；规则版保留作影子评测对照与降级兜底 |
| RLS | 未启用，靠应用层 `tenant_id` 过滤；启用前需全请求设 `app.tenant_id` 并留 BYPASSRLS 账号 |
| 知识库 | B2.3：PGroonga 真词频BM25(降级app-bigram) + 向量 RRF + qwen3.7-text-rerank；工业 v2.1 金标集 77 query，Recall@5 100%、难负例拒答 13/13、PII 零泄漏 |
| 进度 / timeline / 催单 | 已实现（见 5.6）；timeline 从 audit_events 派生，零 DDL 变更；催单写 notifications + 5 分钟冷却 |
| 评测 / 通知 | ~~评测接口未写~~ ✅ B3 影子评测已完成（见 5.7）；通知仅催单场景写入，SLA 自动升级未接调度器 |
| B3 置信度阈值 | 0.85/0.60 是需求报告样例值，影子期须用真实人工反馈 ROC 复核，未做最终标定 |

---

## 8. 下一步候选

- ~~**B2**：知识库接口~~ ✅ 已完成（见第 5.5 节）
- ~~**B2.2**：混合检索 + rerank + 工业金标集~~ ✅ 已完成（见 5.5 节 B2.2）
- ~~**B2.3**：PGroonga 真词频 BM25 替换应用层 bigram~~ ✅ 已完成（见 5.5 节 B2.3）
- ~~**B3 前置**：timeline / 进度查询 / 催单接口~~ ✅ 已完成（见 5.6）
- ~~**B3**：分类器接 LLM 四信号 + RAG 起草 + 影子评测~~ ✅ 已完成（见 5.7）
- ~~**B4**~~ ✅ 已完成（见 5.8）：ToolNode + 幂等键 + 失败路径重试 + 自动派单工具层（权限校验）；灰度回流脚本已就绪——**ROC 标定需真实反馈 ≥50 条**（当前仅 2 条，未改 `.env`），金标集从纠错池扩充入口已接通
- ~~**B5**：SLA 自动升级调度器 + 质检智能体复核 + 监控指标接口补齐~~ ✅ 已完成（见 5.9）：`eval_dashboard.py` 20/20 PASS，纯服务层增量、无 DDL/图拓扑变更
- **前端阶段（B-Frontend）**：**所有后端与智能体功能开发、评测完成后**，统一做页面设计与开发——登录、工单列表 / 详情、催单、人工审核闸门、纠错反馈、监控看板——并做端到端集成测试。**B5 定版后先出前端设计方案供拍板，确认后再开发**（用户 2026-12-01 拍板）
- **A+**：把 47 表 ORM 补 relationship、加 Alembic baseline、补 pytest 用例

回字母继续，照旧产出文件由你审阅执行。

---

## 9. 前端阶段（B-Frontend）✅ 已完成

Vue 3 + Vite 单页应用，位于 `frontend/`。设计微调按 Boss 要求：微软雅黑无衬线、轻量动效（toast 滑入 / 按钮按压 / 页面淡入）、工单列表高密度表格、无 emoji 与无技术栈字样（侧边栏用 SVG 线性图标）。

### 9.1 页面
| 页面 | 路由 | 对接接口 |
|---|---|---|
| 登录 | `/login` | `POST /api/auth/login`（租户 DEMO / admin / Init@123456） |
| 工单列表 | `/tickets` | `GET /api/tickets`（高密度表格、状态/优先级筛选、分页） |
| 工单详情 | `/tickets/:no` | detail + progress + timeline + remind + transition |
| 审核闸门 | `/review` | `agent/run` → `agent/{no}/resume`（approve/edit/reject）→ `replies/{no}/publish` → 查询记录 |
| 纠错反馈 | `/feedback` | `POST /api/feedback/corrections` |
| 数据看板 | `/dashboard` | `GET /api/dashboard/metrics` + `GET /api/automation/metrics` |

### 9.2 启动与构建
```bash
# 后端（已在运行则跳过）
cd D:/AI/python/gongdan
venv/Scripts/python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
npm --prefix frontend run dev
# 前端开发
cd frontend
npm install
npm run dev        # http://127.0.0.1:5173，/api 经 Vite proxy 转发到后端，无需 CORS
npm run build      # 产物 frontend/dist
```

### 9.3 端到端验证（2026-12-01）
- 真实 API 全链路 **11/11 PASS**：登录 → /me → 工单列表 → 详情 → 进度 → 时间线 → 回复查询 → 催单 → 看板 → 纠错。
- 浏览器无头截图核验 5 页（登录/列表/详情/审核闸门/看板）全渲染正常、无错位、无 emoji。
- **联调中修复**：`sys_admin` 角色种子缺 `ticket:view/edit/assign/approve/export/report`，导致管理员登录后列表/看板/纠错全 403（服务层评测绕过 HTTP RBAC 未暴露）。已补种子 `数据库初始化_种子数据_v3.sql` + 本机库增量补齐 6 项权限。
- 看板"待人工复核/纠错累计"原取看板接口不存在的顶层字段，改为并取可控智能化 metrics（`ai_pending` / `feedback`）。

### 9.4 风险纪律（前端层已体现）
- 审核闸门页面明示"AI 起草，人工编辑审核后发送，AI 不会直接对客发送"；
- 只有 `approve` / `edit` 决策后才出现"发送给客户"按钮，`reject` 显示未发送；
- 发布接口需 `ticket:reply` 权限（AI 角色无此权限 → 403），服务端再校验 checkpoint 闸门双保险；
- 重复点击幂等重放不重复发送。

### 9.5 完整工单流程补全（第二轮，13 页）

Boss 指出首轮只做了 6 页、功能覆盖不足，本轮按需求报告的完整生命周期与八项智能体专项补齐到 **13 页**：

| 新增/增强 | 页面 | 对接接口 |
|---|---|---|
| 新增 | 新建工单 `/tickets/new` | `POST /tickets` + 资产/客户下拉 |
| 增强 | 工单详情 `/tickets/:no` | 加编辑(PATCH)/派单/审计/质检/智能化追溯/对客回复 五个 Tab |
| 新增 | 受控自动化 `/automation` | `/automation/run` `/trace` `/tools` `/rollback` |
| 新增 | 知识库 `/knowledge` | `/kb/documents` 入库 + `/kb/search` 检索（含拒答可视化） |
| 新增 | 质检中心 `/quality` | `/quality/{no}/review` + `/result` |
| 新增 | 角色与权限 `/roles` | `/rbac/*` 角色CRUD/权限勾选/用户授权回收 |
| 新增 | 通知规则 `/notifications` | `/notifications/admin/*` 规则CRUD/模板/preview试算 |
| 新增 | 审计中心 `/audit` | `GET /audit` 全局审计查询 + CSV 导出 |

**后端配套新增 4 个只读/查询接口**（前端表单数据源）：`GET /rbac/users`（人员）、`GET /tickets/meta/assets`、`GET /tickets/meta/customers`、`GET /audit`（全局审计）。侧边栏重构为四分组菜单，按 JWT 权限显示。

**端到端 35/35 PASS**：登录→建单(关联资产客户)→详情/进度/时间线→编辑→复核→派单→处理中→催单→AI起草→质检→审计→智能化追溯→纠错→知识库入库/检索→RBAC→通知规则→看板→登出。

**联调修复真实 bug**：`sys_admin` 角色第二轮又暴露缺 `knowledge:view/edit`、`qc:approve` 等 6 项权限（知识库页 403）——已补种子（sys_admin 现 19 项）+ 本机库增量补齐。

**视觉核验**：Edge 无头截图 6 页（知识库/角色/通知/建单/审计等）全通过，绿色极简、微软雅黑、无 emoji、真实数据、无错位。
