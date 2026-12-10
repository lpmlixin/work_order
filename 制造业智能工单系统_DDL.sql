-- ============================================================================
-- 制造业智能工单系统 · 数据库 DDL
-- 依据：《制造业智能工单系统_需求调研报告》2.2 状态机 / 4.1 工单主数据 /
--       5.3 人工闸门 / 5.4 状态持久化 / 5.5 证据链与可审计
-- 目标库：PostgreSQL 14+（向量检索需安装 pgvector 扩展）
-- 说明：所有金额、阈值、时限均为报告中的行业样例值，上线前需与业务方标定。
-- ============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- 0. 扩展与枚举类型
-- ---------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector：知识库向量检索（如未安装可跳过类型）

-- 工单状态：对应状态机图 9 态
CREATE TYPE ticket_status AS ENUM (
    'raised',        -- 已创建
    'reviewing',     -- 待审核（人工闸门：分类/优先级复核）
    'assigned',      -- 已派单
    'in_progress',   -- 处理中
    'awaiting',      -- 挂起（等备件/停机窗口/客户，SLA 暂停计时）
    'completed',     -- 已完成
    'pending_review',-- 待验收（人工闸门：报修人/质检复检）
    'closed',        -- 已关闭（终态）
    'reopened'       -- 重开（引用原单号，原单保持关闭）
);

CREATE TYPE ticket_priority AS ENUM ('P1', 'P2', 'P3', 'P4');
CREATE TYPE actor_type AS ENUM (
    'customer', 'agent', 'admin', 'supervisor', 'qc', 'system', 'ai_agent', 'tool'
);
CREATE TYPE risk_level AS ENUM ('low', 'medium', 'high', 'critical');
CREATE TYPE approval_status AS ENUM ('pending', 'approved', 'rejected', 'expired');
CREATE TYPE execution_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'skipped');

-- ---------------------------------------------------------------------------
-- 1. tickets —— 工单主表（业务主数据 + AI 建议字段分离存储）
-- ---------------------------------------------------------------------------
CREATE TABLE tickets (
    id                  BIGSERIAL PRIMARY KEY,
    ticket_no           VARCHAR(32)  NOT NULL UNIQUE,
    parent_ticket_id    BIGINT       REFERENCES tickets(id) ON DELETE RESTRICT,

    -- 来源与对象：关联主数据，禁止自由文本（报告 4.1）
    source_channel      VARCHAR(32)  NOT NULL,
    asset_id            VARCHAR(64),
    customer_id         BIGINT,
    product_model       VARCHAR(64),
    serial_no           VARCHAR(64),

    -- 分类与优先级
    ticket_type         VARCHAR(32)  NOT NULL,
    fault_phenomenon    TEXT,
    priority            ticket_priority NOT NULL DEFAULT 'P3',
    impact_scope        SMALLINT     CHECK (impact_scope BETWEEN 1 AND 5),

    -- 过程
    status              ticket_status NOT NULL DEFAULT 'raised',
    assignee_id         BIGINT,
    creator_id          BIGINT       NOT NULL,
    sla_deadline        TIMESTAMPTZ,
    suspend_reason      TEXT,

    -- 结果：关闭前必填（由约束兜底）
    root_cause          TEXT,
    solution            TEXT,
    spare_parts         JSONB        DEFAULT '[]'::jsonb,
    work_hours          NUMERIC(6,2) CHECK (work_hours >= 0),
    acceptance_result   TEXT,

    -- 智能字段：与人工结论分离，便于评测与审计（报告 4.1）
    ai_category         VARCHAR(64),
    ai_confidence       NUMERIC(4,3) CHECK (ai_confidence BETWEEN 0 AND 1),
    ai_evidence         JSONB        DEFAULT '[]'::jsonb,
    ai_review_status    VARCHAR(16)  DEFAULT 'pending',

    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    closed_at           TIMESTAMPTZ,

    -- 业务规则硬约束
    CONSTRAINT ck_ticket_suspend_reason CHECK (status <> 'awaiting' OR suspend_reason IS NOT NULL),
    CONSTRAINT ck_ticket_close_fields   CHECK (
        status <> 'closed' OR (root_cause IS NOT NULL AND solution IS NOT NULL)
    ),
    CONSTRAINT ck_ticket_reopen_parent  CHECK (status <> 'reopened' OR parent_ticket_id IS NOT NULL)
);

COMMENT ON TABLE  tickets IS '工单主表：工单原文、分类、方案、回复、置信度、评估结果';
COMMENT ON COLUMN tickets.ai_confidence IS '业务级综合置信度（意图匹配/槽位完整/规则命中/历史一致 加权），非 softmax 概率';
COMMENT ON COLUMN tickets.ai_evidence   IS '引用知识片段的文档ID+版本+相似度、命中规则、置信度计算明细';
COMMENT ON COLUMN tickets.parent_ticket_id IS '重开工单引用原单号；原单保持 closed，统计不失真';

CREATE INDEX idx_tickets_status       ON tickets (status);
CREATE INDEX idx_tickets_assignee     ON tickets (assignee_id) WHERE assignee_id IS NOT NULL;
CREATE INDEX idx_tickets_priority     ON tickets (priority, sla_deadline);
CREATE INDEX idx_tickets_created      ON tickets (created_at DESC);
CREATE INDEX idx_tickets_parent       ON tickets (parent_ticket_id) WHERE parent_ticket_id IS NOT NULL;
CREATE INDEX idx_tickets_ai_review    ON tickets (ai_review_status) WHERE ai_review_status <> 'confirmed';
CREATE INDEX idx_tickets_evidence_gin ON tickets USING GIN (ai_evidence);

-- ---------------------------------------------------------------------------
-- 2. state_transitions —— 状态机合法流转白名单（把状态机图落成数据）
-- ---------------------------------------------------------------------------
CREATE TABLE state_transitions (
    from_status    ticket_status NOT NULL,
    to_status      ticket_status NOT NULL,
    guard_expr     VARCHAR(200),
    required_role  VARCHAR(32),
    need_approval  BOOLEAN       NOT NULL DEFAULT false,
    description    VARCHAR(120),
    PRIMARY KEY (from_status, to_status)
);

COMMENT ON TABLE state_transitions IS '状态机白名单：接口层据此校验，非法流转拒绝并写入审计事件';

INSERT INTO state_transitions (from_status, to_status, guard_expr, required_role, need_approval, description) VALUES
 ('raised',        'reviewing',      '描述非空且已关联资产/客户', 'agent',          false, '提交进入复核'),
 ('reviewing',     'assigned',       '分类与优先级复核通过',     'supervisor',      false, '复核通过并派单'),
 ('reviewing',     'raised',         '信息不全退回补充',         'supervisor',      false, '退回补录'),
 ('assigned',      'in_progress',    '责任人已接单',             'agent',           false, '接单开工'),
 ('in_progress',   'awaiting',       '挂起原因必填',             'agent',           false, '等备件/窗口/客户'),
 ('in_progress',   'completed',      '修复并自测通过',           'agent',           false, '提交完工报告'),
 ('awaiting',      'in_progress',    '等待条件解除',             'agent',           false, '恢复处理'),
 ('completed',     'pending_review', '完工报告已提交',           'system',          false, '进入验收'),
 ('pending_review','closed',         '报修人/质检复检通过',      'customer,qc',     false, '验收通过并归档'),
 ('pending_review','in_progress',    '复检不通过',               'customer,qc',     false, '第二轮处理'),
 ('closed',        'reopened',       '同一问题再次反馈',         'customer,agent',  true,  '关联新单引用原单'),
 ('reopened',      'raised',         '已关联原单号',             'system',          false, '进入新一轮生命周期');

-- ---------------------------------------------------------------------------
-- 3. knowledge_documents —— 知识库文档与分块（证据链检索引擎）
-- ---------------------------------------------------------------------------
CREATE TABLE knowledge_documents (
    id               BIGSERIAL PRIMARY KEY,
    doc_no           VARCHAR(64)  NOT NULL UNIQUE,
    title            VARCHAR(255) NOT NULL,
    content          TEXT,
    doc_type         VARCHAR(32),
    category         VARCHAR(64),
    source_uri       TEXT,
    source_version   VARCHAR(32),
    chunk_index      INTEGER      DEFAULT 0,
    chunk_text       TEXT,
    embedding        vector(1536),
    sensitivity      VARCHAR(16)  DEFAULT 'internal',
    masked           BOOLEAN      NOT NULL DEFAULT false,
    status           VARCHAR(16)  NOT NULL DEFAULT 'active',
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE  knowledge_documents IS '政策/手册全文、分类、来源、向量——用于证明 RAG 检索依据';
COMMENT ON COLUMN knowledge_documents.masked IS '是否已完成脱敏；未脱敏文档禁止进入检索索引';
COMMENT ON COLUMN knowledge_documents.embedding IS 'pgvector 向量；维度按所选嵌入模型调整';

CREATE INDEX idx_kb_category_status ON knowledge_documents (category, status);
CREATE INDEX idx_kb_version         ON knowledge_documents (doc_no, source_version);
CREATE INDEX idx_kb_embedding       ON knowledge_documents USING HNSW (embedding vector_cosine_ops);
CREATE INDEX idx_kb_chunk_fts       ON knowledge_documents USING GIN (to_tsvector('simple', coalesce(chunk_text, '')));

-- ---------------------------------------------------------------------------
-- 4. audit_events —— 审计事件日志（append-only，防篡改）
-- ---------------------------------------------------------------------------
CREATE TABLE audit_events (
    id              BIGSERIAL PRIMARY KEY,
    event_id        UUID         NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    ticket_id       BIGINT       REFERENCES tickets(id) ON DELETE RESTRICT,
    thread_id       VARCHAR(64),
    checkpoint_id   VARCHAR(64),
    actor_type      actor_type   NOT NULL,
    actor_id        VARCHAR(64),
    action          VARCHAR(64)  NOT NULL,
    detail          JSONB        NOT NULL DEFAULT '{}'::jsonb,
    ip_address      INET,
    user_agent      TEXT,
    failure_reason  TEXT,
    retry_count     SMALLINT     NOT NULL DEFAULT 0,
    degraded        BOOLEAN      NOT NULL DEFAULT false,
    occurred_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE  audit_events IS '全量留痕：谁/何时/何IP/查看或修改了什么/失败原因/重试次数；仅追加不可改';
COMMENT ON COLUMN audit_events.detail IS '决策依据、引用片段、置信度、前后值等结构化载荷';
COMMENT ON COLUMN audit_events.degraded IS '是否处于降级状态；依赖不可用必须显式标记，禁止伪装成正常调用';

CREATE INDEX idx_audit_ticket   ON audit_events (ticket_id, occurred_at);
CREATE INDEX idx_audit_thread   ON audit_events (thread_id, occurred_at);
CREATE INDEX idx_audit_actor    ON audit_events (actor_type, occurred_at);
CREATE INDEX idx_audit_failure  ON audit_events (ticket_id) WHERE failure_reason IS NOT NULL;
CREATE INDEX idx_audit_detail   ON audit_events USING GIN (detail);

-- 追加写保护：禁止 UPDATE / DELETE（合规要求：关键日志防篡改）
CREATE RULE audit_no_update AS ON UPDATE TO audit_events DO INSTEAD NOTHING;
CREATE RULE audit_no_delete AS ON DELETE TO audit_events DO INSTEAD NOTHING;

-- ---------------------------------------------------------------------------
-- 5. approvals —— 人工闸门审批记录
-- ---------------------------------------------------------------------------
CREATE TABLE approvals (
    id                BIGSERIAL PRIMARY KEY,
    ticket_id         BIGINT       NOT NULL REFERENCES tickets(id) ON DELETE RESTRICT,
    action_type       VARCHAR(64)  NOT NULL,
    risk_level        risk_level   NOT NULL,
    amount            NUMERIC(14,2),
    status            approval_status NOT NULL DEFAULT 'pending',
    approver_id       BIGINT,
    opinion           TEXT,
    interrupt_payload JSONB        NOT NULL DEFAULT '{}'::jsonb,
    thread_id         VARCHAR(64)  NOT NULL,
    checkpoint_id     VARCHAR(64),
    requested_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    decided_at        TIMESTAMPTZ,
    expires_at        TIMESTAMPTZ,

    CONSTRAINT ck_approval_approver CHECK (status <> 'approved' OR approver_id IS NOT NULL),
    CONSTRAINT ck_approval_decided  CHECK (status = 'pending' OR decided_at IS NOT NULL)
);

COMMENT ON TABLE  approvals IS '高风险动作、金额、审批状态、审批人、意见——对应 LangGraph interrupt 卡点';
COMMENT ON COLUMN approvals.interrupt_payload IS '传给 interrupt 的 JSON 载荷：动作、草稿、依据；审核文案必须取自此载荷';
COMMENT ON COLUMN approvals.expires_at IS '超时策略：自动批准/升级上级/带原因失败，杜绝静默挂起';

CREATE INDEX idx_approval_ticket  ON approvals (ticket_id, requested_at DESC);
CREATE INDEX idx_approval_pending ON approvals (status, expires_at) WHERE status = 'pending';
CREATE INDEX idx_approval_thread  ON approvals (thread_id);

-- ---------------------------------------------------------------------------
-- 6. tool_executions —— 工具执行记录（幂等键防重放）
-- ---------------------------------------------------------------------------
CREATE TABLE tool_executions (
    id              BIGSERIAL PRIMARY KEY,
    ticket_id       BIGINT       REFERENCES tickets(id) ON DELETE RESTRICT,
    approval_id     BIGINT       REFERENCES approvals(id) ON DELETE RESTRICT,
    tool_name       VARCHAR(64)  NOT NULL,
    tool_args       JSONB        NOT NULL DEFAULT '{}'::jsonb,
    thread_id       VARCHAR(64)  NOT NULL,
    node_name       VARCHAR(64)  NOT NULL,
    idempotency_key VARCHAR(160) NOT NULL UNIQUE,
    status          execution_status NOT NULL DEFAULT 'pending',
    result          JSONB,
    error           TEXT,
    retry_count     SMALLINT     NOT NULL DEFAULT 0,
    duration_ms     INTEGER,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT now()
);

COMMENT ON TABLE  tool_executions IS '写工具参数、审批关联、幂等状态、执行结果；失败也入证据链';
COMMENT ON COLUMN tool_executions.idempotency_key IS '由 sha256(thread_id|node_name|canonical_json(args))[:64] 生成；含参数哈希避免同节点不同参数误判重放，命中即 no-op';

CREATE INDEX idx_tool_ticket   ON tool_executions (ticket_id, created_at);
CREATE INDEX idx_tool_approval ON tool_executions (approval_id) WHERE approval_id IS NOT NULL;
CREATE INDEX idx_tool_status   ON tool_executions (status, created_at);
CREATE INDEX idx_tool_thread   ON tool_executions (thread_id, node_name);

-- ---------------------------------------------------------------------------
-- 7. langgraph_checkpoints / writes —— 状态快照与回放证据
--    语义对齐 LangGraph PostgresSaver：thread_id 定位会话，checkpoint 可时间旅行
-- ---------------------------------------------------------------------------
CREATE TABLE langgraph_checkpoints (
    checkpoint_id        VARCHAR(64)  NOT NULL,
    thread_id            VARCHAR(64)  NOT NULL,
    parent_checkpoint_id VARCHAR(64),
    state_snapshot       JSONB        NOT NULL DEFAULT '{}'::jsonb,
    next_nodes           JSONB        DEFAULT '[]'::jsonb,
    pending_tasks        JSONB        DEFAULT '[]'::jsonb,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (thread_id, checkpoint_id)
);

COMMENT ON TABLE langgraph_checkpoints IS 'LangGraph 状态快照（StateSnapshot）；get_state_history 时间旅行与分支重放依据';
COMMENT ON COLUMN langgraph_checkpoints.pending_tasks IS 'interrupt 暂停时的待审任务；waiting_human 状态由此恢复';

CREATE TABLE langgraph_checkpoint_writes (
    thread_id      VARCHAR(64) NOT NULL,
    checkpoint_id  VARCHAR(64) NOT NULL,
    task_id        VARCHAR(64) NOT NULL,
    channel        VARCHAR(64) NOT NULL,
    value          JSONB       NOT NULL,
    idx            INTEGER     NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, checkpoint_id, task_id, channel, idx),
    FOREIGN KEY (thread_id, checkpoint_id)
        REFERENCES langgraph_checkpoints (thread_id, checkpoint_id) ON DELETE CASCADE
);

CREATE INDEX idx_ckpt_thread_time ON langgraph_checkpoints (thread_id, created_at DESC);
CREATE INDEX idx_ckpt_parent      ON langgraph_checkpoints (parent_checkpoint_id) WHERE parent_checkpoint_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 8. updated_at 自动维护
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_tickets_updated
    BEFORE UPDATE ON tickets
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

CREATE TRIGGER trg_kb_updated
    BEFORE UPDATE ON knowledge_documents
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ---------------------------------------------------------------------------
-- 9. 证据链视图：按工单聚合全生命周期（便于导出与稽核）
-- ---------------------------------------------------------------------------
CREATE VIEW v_ticket_evidence AS
SELECT
    t.ticket_no,
    t.status,
    t.priority,
    t.ai_category,
    t.ai_confidence,
    t.ai_review_status,
    COUNT(DISTINCT e.id)  AS audit_event_count,
    COUNT(DISTINCT a.id)  FILTER (WHERE a.status = 'approved') AS approval_count,
    COUNT(DISTINCT x.id)  FILTER (WHERE x.status = 'succeeded') AS tool_success_count,
    COUNT(DISTINCT x.id)  FILTER (WHERE x.status = 'failed')   AS tool_failed_count,
    COUNT(DISTINCT c.checkpoint_id) AS checkpoint_count,
    MAX(e.occurred_at)    AS last_event_at
FROM tickets t
LEFT JOIN audit_events        e ON e.ticket_id = t.id
LEFT JOIN approvals           a ON a.ticket_id = t.id
LEFT JOIN tool_executions     x ON x.ticket_id = t.id
LEFT JOIN langgraph_checkpoints c ON c.thread_id = t.ticket_no
GROUP BY t.id, t.ticket_no, t.status, t.priority, t.ai_category, t.ai_confidence, t.ai_review_status;

COMMENT ON VIEW v_ticket_evidence IS '单工单证据链汇总；支持按工单/时间/角色导出，满足等保与年度稽核';

COMMIT;

-- ============================================================================
-- 落地提示
-- 1. 生产建议按 thread_id 做分区（audit_events / langgraph_checkpoints 数据增长快）。
-- 2. 检查点须设保留策略与定期清理；跨会话长期事实写入独立 Store，不放在 Thread 记忆。
-- 3. interrupt 前移到不可逆动作之前；resume 用同一 thread_id，禁止 try/except 吞掉暂停信号。
-- 4. 阈值（0.85 / 0.6 / 300 元 / 2000 元）为报告样例值，须用影子模式 + ROC 曲线标定。
-- ============================================================================
