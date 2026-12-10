# Rerank 模型探测与接入说明

> 日期：2026-11-30 ｜ 网关：阿里云 MaaS（LLM_BASE_URL）

## 一、探测过程（实测，非文档推测）

### 1. 发现模型
`GET {LLM_BASE_URL}/models` 返回 200，共 **191 个模型**，筛选 rerank/rank/gte/bge 命中：
```
qwen3.7-text-rerank
```
当前网关**只有这一个 rerank 模型**。`qwen3-rerank / bge-reranker-v2-m3 / gte-rerank` 等候选均不在列表。

### 2. 端点探测（关键坑）
OpenAI 兼容路径**全部 404**：
```
/rerank          → 404
/v1/rerank       → 404
/api/v1/rerank   → 404
/compatible-mode/v1/rerank → 404
```

正确端点是 **dashscope 原生路径**：
```
https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank
```
或复用 MaaS 网关（把 `LLM_BASE_URL` 的 `/compatible-mode/v1` 去掉后拼原生路径）：
```
https://ws-jc9...cn-beijing.maas.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank
```
两者用**同一把 API key** 都返回 200，结果一致。

### 3. body 结构（另一个坑）
标准 OpenAI 格式（query/documents 平铺）报 400：
```
Field required: input.query & Field required: input.documents
```
正确结构必须包在 `input` 里：
```json
{
  "model": "qwen3.7-text-rerank",
  "input": {
    "query": "机床异响怎么处理",
    "documents": ["正确答案文本", "干扰项1", "干扰项2"],
    "top_n": 3,
    "return_documents": false
  }
}
```

### 4. 效果实测（首次样例）
```
query: 机床异响怎么处理
  doc0 "主轴轴承损坏导致机床异响，断电检查" → 0.9455  ✅
  doc1 "今日天气晴朗"                        → 0.0006  ✅
  doc2 "3号机床的生产厂家和采购价格"          → 0.0009  ✅
```
区分度极高，远优于纯余弦（纯向量下 doc2 相似度 0.62）。

### 5. 工业金标集上的分数分布（15 文档 / 60 query）
| 类别 | rerank 分 |
|---|---|
| 真相关（45 条） | **0.98 ~ 1.0** |
| stress 难负例（8 条） | 0.0047 ~ **0.77** |

- 相关最低 0.98，无关最高 0.77 → **阈值 0.85 可完全分开**；
- 最难的一个：H02「注塑机HTF160X设备说明书PDF下载」得 0.77，因为共享完整型号和主题词；
- 即使如此，rerank 仍把它从"纯向量 0.62 误召"拉到可被 0.85 阈值拒绝。

---

## 二、接入方式

### 配置（`.env`，留空自动回退 `LLM_*`）
```ini
RERANK_ENABLED=true
RERANK_MODEL=qwen3.7-text-rerank
RERANK_TOP_N=10
RERANK_THRESHOLD=0.85
# RERANK_BASE_URL=   ← 留空，代码自动从 LLM_BASE_URL 推导原生端点
# RERANK_API_KEY=    ← 留空，复用 LLM_API_KEY
```

### 代码
- `app/services/rerank.py`：`_resolve_rerank()` 推导端点 + `rerank()` 调用；
- 失败（网络/额度/格式错）时返回 `None`，检索层**降级保留原排序**并标注 `degraded=true`，不阻断主流程；
- `app/services/knowledge.py`：hybrid 模式 RRF 融合后，取 Top-N 送 rerank，按 relevance 重排并过滤。

### 为什么需要 rerank
纯稠密向量只衡量"主题相近"，不衡量"答案是否存在"——这是难负例误召的根因。
rerank（cross-encoder）同时看 query 和 document，能识别"问的是采购价格，文档讲的是维修 SOP"。
**结论：需要，且当前网关有可用模型、效果达标。**

---

## 三、成本提示
- rerank 单条约 **1.4s**（向量 0.5s），60 条约 2 分钟；
- 生产建议：只对 Top-N（10）重排，不要全库；`RERANK_TOP_N` 控制；
- 若延迟敏感，可对高频 query 结果做缓存（后续优化项）。
