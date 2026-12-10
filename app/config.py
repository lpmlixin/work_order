"""全局配置：仅从环境变量/.env 读取，不硬编码任何密钥。"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/ticket_db"
    checkpoint_database_url: str = "postgresql://postgres:postgres@localhost:5432/ticket_db"

    jwt_secret: str = "dev-only-change-me"
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 480

    default_tenant_no: str = "DEMO"

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    # B3 智能体专用模型（分类/起草）：留空则回退 llm_model。
    # 与生产 LLM_MODEL 分离，便于在 max 额度耗尽时单独切 flash 模型而不动全局配置。
    agent_model: str = ""

    checkpointer_auto_setup: bool = True

    # ===== B2 知识库 / 向量模型 =====
    # 向量模型独立配置：与大模型(LLM_*)通常是不同端点/密钥，勿混用。
    # 留空则回退到 LLM_*；再留空则用本地 hash（仅骨架验证，语义弱）。
    embed_base_url: str = ""
    embed_api_key: str = ""
    embed_model: str = ""
    # 部分模型（如 text-embedding-v4）默认 1024 维，必须显式传 dimensions 才匹配 DDL 1536。
    # 0 = 不传该参数，使用模型默认维度（切回 qwen3.7 等不支持 dimensions 的模型时设 0）。
    embed_dimensions: int = 0

    kb_chunk_size: int = 500          # 每块字符数（真实向量按模型 max_seq_len 调）
    kb_chunk_overlap: int = 80        # 相邻块重叠字符数（约 16%）
    kb_top_k: int = 5                 # RAG 上下文预算，过多引入噪声
    # 本地 hash：相关 0.23~0.75 / 无关 <0.05 → 0.15
    # 真实 embedding：相关约 0.6~0.85 / 无关约 0.2~0.45 → 起步 0.55，须用金标集校准
    kb_default_threshold: float = 0.15
    kb_embedding_model: str = "local-hash-v1"  # 兜底标识；真实模型取 embed_model
    kb_embedding_dim: int = 1536      # 与 DDL vector(N) 一致；可由 KB_EMBEDDING_DIM 覆盖

    # ===== B2.2 混合检索 + rerank =====
    # 检索模式：vector（纯向量，B2-eval 默认）/ hybrid（n-gram 关键词 + 向量 RRF 融合）
    kb_search_mode: str = "vector"
    kb_rrf_k: int = 60                # RRF 融合常数，越大越平滑
    kb_keyword_top_k: int = 30        # 关键词召回候选数（与向量候选融合）
    kb_ngram_n: int = 2               # 中文 n-gram 阶数（2=bigram）
    # 关键词召回引擎：pgroonga（数据库层真词频，默认）/ app-bigram（应用层降级）
    kb_keyword_engine: str = "pgroonga"
    kb_hybrid_weight_vector: float = 0.5   # RRF 中向量通道权重
    kb_hybrid_weight_keyword: float = 0.5  # RRF 中关键词通道权重
    # rerank：dashscope 原生端点，body 包 input；留空 base_url/api_key 回退 LLM_*
    rerank_enabled: bool = False
    rerank_base_url: str = ""
    rerank_api_key: str = ""
    rerank_model: str = "qwen3.7-text-rerank"
    rerank_top_n: int = 10            # 送 rerank 的候选数
    rerank_threshold: float = 0.85    # rerank 相关性分阈值（实测相关 0.98~1.0 / 难负例 0.005~0.77）

    # ===== B3 工单进度 / 催单 =====
    remind_cooldown_minutes: int = 5   # 同一用户对同一工单的催单冷却窗口（防刷）

    # ===== 可控智能化 =====
    # 默认影子：只产出派单计划不落库；灰度确认后再打开。
    tool_auto_dispatch: bool = False
    tool_max_retries: int = 3          # 瞬时失败最大重试次数
    tool_retry_backoff_sec: int = 30   # 退避基数（秒），按 2^n 递增并封顶
    tool_timeout_sec: int = 20         # 单个工具执行超时
    enable_external_writes: bool = False  # ERP/MES 对外回写默认关闭
    gate_timeout_minutes: int = 120    # 审批超时：升级/带原因失败，杜绝静默挂起
    roc_calibration_min_samples: int = 50  # ROC 标定最少真实反馈样本数
    planner_use_llm: bool = False      # 规划默认规则版（不额外消耗 LLM）；开则接 AGENT_MODEL
    # 派单加权评分权重（合计应为 1.0）
    dispatch_w_skill: float = 0.4
    dispatch_w_load: float = 0.25
    dispatch_w_near: float = 0.15
    dispatch_w_sla: float = 0.20

    # ===== 看板与运维：SLA 调度 / 质检 / 指标 =====
    sla_scheduler_enabled: bool = True       # SLA 扫描总开关（脚本按次执行，不常驻）
    # 升级默认只通知+审计；改 true 才会真改 assignee_id（需组织角色映射）
    sla_escalation_assign: bool = False
    qc_use_llm: bool = False                 # 质检默认规则版；改 true 走 AGENT_MODEL
    qc_auto_close: bool = False              # 质检 pass 不自动关单，人工确认
    qc_max_retries: int = 1                  # 质检失败回灌重生成上限

    # ===== V3：RBAC 数据驱动 + 通用通知 + 读时脱敏 =====
    mask_read_enabled: bool = True           # 读时脱敏总开关（默认全脱敏，白名单放行）
    notify_use_rules: bool = True            # 通知走 notification_rules；关则回退 V2 sla_escalations.notify_roles
    flow_permissions_enabled: bool = True    # 流转按权限码判定（API 层）；关则回退 required_role 别名

    # ===== V3.1：AI 草稿 → 人工审核 → 客服发送闭环 =====
    reply_publish_enabled: bool = True       # 对客回复发布总开关；关则任何 publish 拒绝


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
