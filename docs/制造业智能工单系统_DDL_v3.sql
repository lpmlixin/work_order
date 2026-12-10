-- ============================================================================
-- 制造业智能工单系统 · 数据库 DDL  V3（RBAC 数据驱动 + 通用通知规则）
-- 依据：《制造业智能工单系统_需求调研报告》V1.0（10 章 + 2 附录）
--       《工单系统_DDL覆盖度核对报告》（2026-11-26）
-- 目标库：PostgreSQL 14+；向量检索需 pgvector；checkpoint 由 LangGraph 官方维护
--
-- V3 相对 V2 的修正（本次）：
--   1) 状态流转从「抽象角色别名 + Python 硬编码」改为「权限码判定」：
--      state_transitions 增 required_permissions JSONB（支持 all/any 组合），
--      required_role 保留仅为兼容，逐步退役；新增 flow:* 流程动作权限码。
--   2) roles 支持前端自定义：tenant_id 非空=租户自定义，系统内置(NULL)禁改；
--      security.load_identity 放开租户角色过滤（代码层，见 gongdan 项目）。
--   3) 新增通用通知规则：notification_rules + notification_templates，
--      「什么问题通知谁」由数据配置，SLA 升级只是其中一种事件；
--      修正 V2 种子里悬空的 'manager' code → 新增 plant_manager 内置角色。
--   4) 字段脱敏改为「默认全脱敏、白名单放行」：代码层 SENSITIVE_FIELDS 默认
--      PII 正则脱敏，field_mask_policies 中 mask_rule='none' 表示显式放行明文。
--
-- V2 相对 V1 的修正：
--   1) 删除手写的 langgraph_checkpoints / langgraph_checkpoint_writes，
--      改为 LangGraph PostgresSaver 官方 4 表 + 业务侧 ticket_run_state 投影表
--   2) 全表补 tenant_id，附 RLS 策略模板（默认注释，启用前须设置应用租户上下文）
--   3) 补齐 RBAC 10 表、业务主数据 6 表、SLA 与规则 7 表、评测回流 7 表、
--      协同与生命周期 6 表（V1 这些整块缺失）
--   4) tickets 的 creator/assignee/asset/customer 改为真外键；
--      approvals.approver_id、audit_events.actor_id 接 users
--   5) tickets 补 confidence_detail / downtime_minutes / first_response_at /
--      resolved_at / stage；各表补 embedding 版本、重试时间、双人复核等字段
--   6) 增加 SLA、评测、租户用量视图
--
-- 重要口径：SLA 时限、置信度阈值（0.85 / 0.6）、金额阈值（300 / 2000）、
--           指标目标均为报告中的行业样例值，上线前须与业务方标定。
-- 执行说明：若尚未安装 pgvector，请注释掉第 0 节 vector 扩展、knowledge_documents
--           的 embedding 列及对应 HNSW / 全文索引后再执行本脚本。
-- ============================================================================

BEGIN;

-- ===========================================================================
-- 0. 扩展与枚举
-- ===========================================================================
CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS vector;     -- pgvector：知识库向量检索
CREATE EXTENSION IF NOT EXISTS pgroonga;   -- 关键词召回：TokenBigram 词频 BM25（代码默认引擎）

-- 工单状态：对应状态机图 9 态
CREATE TYPE ticket_status AS ENUM (
    'raised',         -- 已创建
    'reviewing',      -- 待审核（人工闸门：分类/优先级复核）
    'assigned',       -- 已派单
    'in_progress',    -- 处理中
    'awaiting',       -- 挂起（等备件/停机窗口/客户，SLA 暂停计时）
    'completed',      -- 已完成
    'pending_review', -- 待验收（人工闸门：报修人/质检复检）
    'closed',         -- 已关闭（终态）
    'reopened'        -- 重开（引用原单号，原单保持关闭）
);
CREATE TYPE ticket_priority AS ENUM ('P1', 'P2', 'P3', 'P4');

CREATE TYPE actor_type AS ENUM (
    'customer', 'agent', 'admin', 'supervisor', 'qc', 'system', 'ai_agent', 'tool'
);
CREATE TYPE risk_level AS ENUM ('low', 'medium', 'high', 'critical');
CREATE TYPE approval_status AS ENUM ('pending', 'approved', 'rejected', 'expired');
CREATE TYPE execution_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'skipped');

-- V2 新增枚举
CREATE TYPE tenant_status AS ENUM ('active', 'suspended', 'archived');
CREATE TYPE org_unit_type AS ENUM ('group', 'factory', 'department', 'team', 'position');
CREATE TYPE user_status AS ENUM ('active', 'frozen', 'resigned');
CREATE TYPE grant_effect AS ENUM ('allow', 'deny');
CREATE TYPE mask_rule AS ENUM ('none', 'mask_phone', 'mask_id', 'mask_email', 'full', 'custom');
CREATE TYPE inventory_direction AS ENUM ('in', 'out', 'return');
CREATE TYPE run_status AS ENUM ('pending', 'running', 'succeeded', 'failed', 'interrupted', 'waiting_human');
CREATE TYPE feedback_kind AS ENUM ('correct', 'incorrect');
CREATE TYPE call_status AS ENUM ('success', 'failed', 'timeout', 'degraded');

-- ===========================================================================
-- 1. 租户、组织与身份（报告 7.1 / 8）
-- ===========================================================================
CREATE TABLE tenants (
    id                BIGSERIAL PRIMARY KEY,
    tenant_no         VARCHAR(32)  NOT NULL UNIQUE,
    name              VARCHAR(128) NOT NULL,
    status            tenant_status NOT NULL DEFAULT 'active',
    token_quota       BIGINT,                       -- 报告 6.4 / 9.1：按租户 token 预算
    llm_gateway_config JSONB       NOT NULL DEFAULT '{}'::jsonb,  -- 网关/限流配置，密钥不入库
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now()
);
COMMENT ON TABLE tenants IS '集团/租户主表：数据逻辑隔离边界；token 预算与网关配置';
COMMENT ON COLUMN tenants.llm_gateway_config IS '仅存非敏感配置；API 密钥由环境变量管理，禁止硬编码入库';

CREATE TABLE org_units (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    parent_id   BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,
    type        org_unit_type NOT NULL,
    name        VARCHAR(128)  NOT NULL,
    code        VARCHAR(64),
    created_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, code)
);
COMMENT ON TABLE org_units IS '集团→工厂→部门→班组→岗位五级组织；权限绑定岗位/组织，调岗即回收';

CREATE TABLE users (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    org_unit_id    BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,
    username       VARCHAR(64)  NOT NULL,
    display_name   VARCHAR(64),
    email_masked   VARCHAR(128),                   -- 非必要场景只存掩码
    phone_masked   VARCHAR(64),
    password_hash  TEXT,                            -- SSO 场景可为空
    mfa_enabled    BOOLEAN      NOT NULL DEFAULT false,
    status         user_status  NOT NULL DEFAULT 'active',
    last_login_at  TIMESTAMPTZ,
    frozen_at      TIMESTAMPTZ,                    -- 离职/外包到期一键冻结
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, username)
);
COMMENT ON TABLE users IS '账号主表：MFA、离职冻结、闲置登出依据；联系方式默认掩码存储';

CREATE TABLE roles (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT REFERENCES tenants(id) ON DELETE CASCADE,  -- NULL=系统内置角色
    code         VARCHAR(64)  NOT NULL,
    name         VARCHAR(64)  NOT NULL,
    scope        VARCHAR(32)  NOT NULL DEFAULT 'tenant',
    description  TEXT,
    archived_at  TIMESTAMPTZ,              -- 不可物理删除：归档时间（NULL=生效）
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_roles_global ON roles (code) WHERE tenant_id IS NULL;
CREATE UNIQUE INDEX uq_roles_tenant ON roles (tenant_id, code) WHERE tenant_id IS NOT NULL;
COMMENT ON TABLE roles IS '10 类角色（报告 7.2）：系统内置 + 租户自定义';

CREATE TABLE permissions (
    id           BIGSERIAL PRIMARY KEY,
    code         VARCHAR(64)  NOT NULL UNIQUE,
    resource     VARCHAR(64)  NOT NULL,            -- ticket / knowledge / audit / report ...
    action       VARCHAR(32)  NOT NULL,            -- view/edit/approve/export/delete/report
    description  TEXT
);
COMMENT ON TABLE permissions IS '六类操作权限：查看/编辑/审批/导出/删除/报表';

CREATE TABLE user_roles (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role_id      BIGINT NOT NULL REFERENCES roles(id) ON DELETE RESTRICT,
    org_unit_id  BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,  -- 权限绑定岗位/组织
    granted_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    revoked_at   TIMESTAMPTZ,
    granted_by   BIGINT REFERENCES users(id),
    CONSTRAINT ck_user_roles_time CHECK (revoked_at IS NULL OR revoked_at >= granted_at)
);
CREATE INDEX idx_user_roles_active ON user_roles (tenant_id, user_id) WHERE revoked_at IS NULL;

CREATE TABLE role_permissions (
    role_id       BIGINT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    permission_id BIGINT NOT NULL REFERENCES permissions(id) ON DELETE CASCADE,
    effect        grant_effect NOT NULL DEFAULT 'allow',
    PRIMARY KEY (role_id, permission_id)
);
COMMENT ON TABLE role_permissions IS '角色—权限矩阵；deny 优先于 allow（应用层须显式实现）';

CREATE TABLE field_mask_policies (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT REFERENCES tenants(id) ON DELETE CASCADE,
    role_id      BIGINT NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
    table_name   VARCHAR(64) NOT NULL,
    column_name  VARCHAR(64) NOT NULL,
    mask_rule    mask_rule   NOT NULL,
    need_audit   BOOLEAN     NOT NULL DEFAULT true, -- 每次查看完整字段留痕
    description  TEXT,
    UNIQUE (role_id, table_name, column_name)
);
COMMENT ON TABLE field_mask_policies IS '字段级脱敏：联系方式/内部严重度/成本 BOM；仅审批等必要场景可见完整';

CREATE TABLE login_sessions (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id         BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash      VARCHAR(128) NOT NULL UNIQUE,
    ip_address      INET,
    device          VARCHAR(128),
    location        VARCHAR(128),
    login_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_active_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ,
    revoked_at      TIMESTAMPTZ
);
CREATE INDEX idx_sessions_active ON login_sessions (tenant_id, user_id) WHERE revoked_at IS NULL;
COMMENT ON COLUMN login_sessions.last_active_at IS '闲置 15 分钟自动登出；由应用定时比对并置 revoked_at';

-- ===========================================================================
-- 2. 业务主数据（报告 2.1 / 3.2 / 4.1）
-- ===========================================================================
CREATE TABLE assets (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    asset_no      VARCHAR(64)  NOT NULL,
    parent_id     BIGINT REFERENCES assets(id) ON DELETE RESTRICT,
    name          VARCHAR(128),
    model         VARCHAR(64),
    serial_no     VARCHAR(64),
    status        VARCHAR(32)  NOT NULL DEFAULT 'active',
    location      VARCHAR(128),
    org_unit_id   BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,
    installed_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, asset_no)
);
COMMENT ON TABLE assets IS '资产台账与层级；工单禁止自由文本填写资产编号，必须引用本表';

CREATE TABLE customers (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    customer_no    VARCHAR(64)  NOT NULL,
    name           VARCHAR(128) NOT NULL,
    level          VARCHAR(32),
    contract_no    VARCHAR(64),
    sla_tier       VARCHAR(32),
    contact_masked VARCHAR(128),
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, customer_no)
);
COMMENT ON TABLE customers IS '客户主数据：客户等级与合同 SLA，对应售后现场服务场景';

CREATE TABLE spare_parts (
    id                BIGSERIAL PRIMARY KEY,
    tenant_id         BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    part_no           VARCHAR(64)  NOT NULL,
    name              VARCHAR(128) NOT NULL,
    compatible_models JSONB        NOT NULL DEFAULT '[]'::jsonb,
    stock_qty         INTEGER      NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
    safety_stock      INTEGER      NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    unit_cost         NUMERIC(12,2),
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, part_no)
);

CREATE TABLE inventory_transactions (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    part_id      BIGINT NOT NULL REFERENCES spare_parts(id) ON DELETE RESTRICT,
    ticket_id    BIGINT,                            -- FK 见第 8 节统一补齐
    direction    inventory_direction NOT NULL,
    qty          INTEGER NOT NULL CHECK (qty > 0),
    operator_id  BIGINT REFERENCES users(id),
    occurred_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE inventory_transactions IS '备件出入库与来料退换货；ticket_id 关联工单便于成本归集';

CREATE TABLE user_skills (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    skill_tag    VARCHAR(64) NOT NULL,              -- 设备型号/资质标签
    proficiency  SMALLINT CHECK (proficiency BETWEEN 1 AND 5),
    certified    BOOLEAN NOT NULL DEFAULT false,
    UNIQUE (tenant_id, user_id, skill_tag)
);
COMMENT ON TABLE user_skills IS '智能派单的技能依据（报告 4.2 / 5.8）';

CREATE TABLE work_schedules (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    org_unit_id  BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,
    shift_date   DATE NOT NULL,
    shift_start  TIMESTAMPTZ NOT NULL,
    shift_end    TIMESTAMPTZ NOT NULL,
    on_duty      BOOLEAN NOT NULL DEFAULT true,
    load_count   INTEGER NOT NULL DEFAULT 0,        -- 当前工单负载，负载派单依据
    CONSTRAINT ck_shift_time CHECK (shift_end > shift_start),
    UNIQUE (tenant_id, user_id, shift_date)
);

-- ===========================================================================
-- 3. SLA 与流程规则配置（报告 2.3 / 4.2 / 7.2）
-- ===========================================================================
CREATE TABLE work_calendars (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name        VARCHAR(64) NOT NULL,
    timezone    VARCHAR(64) NOT NULL DEFAULT 'Asia/Shanghai',
    work_start  TIME NOT NULL DEFAULT '08:30'::time,
    work_end    TIME NOT NULL DEFAULT '17:30'::time,
    workdays    SMALLINT[] NOT NULL DEFAULT '{1,2,3,4,5}', -- 1=周一
    config      JSONB NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (tenant_id, name)
);
COMMENT ON TABLE work_calendars IS '工作时间与时区；SLA 按工作时间计算，挂起暂停、恢复续计';

CREATE TABLE holidays (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    calendar_id   BIGINT NOT NULL REFERENCES work_calendars(id) ON DELETE CASCADE,
    holiday_date  DATE NOT NULL,
    name          VARCHAR(64),
    is_workday    BOOLEAN NOT NULL DEFAULT false,    -- 调休上班日
    UNIQUE (calendar_id, holiday_date)
);

CREATE TABLE sla_policies (
    id                BIGSERIAL PRIMARY KEY,
    tenant_id         BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code              VARCHAR(64) NOT NULL,
    name              VARCHAR(128),
    priority          ticket_priority NOT NULL,
    ticket_type       VARCHAR(32) NOT NULL DEFAULT '*',
    response_minutes  INTEGER NOT NULL CHECK (response_minutes > 0),
    resolve_minutes   INTEGER NOT NULL CHECK (resolve_minutes > 0),
    work_hours_only   BOOLEAN NOT NULL DEFAULT true,
    calendar_id       BIGINT REFERENCES work_calendars(id) ON DELETE RESTRICT,
    active            BOOLEAN NOT NULL DEFAULT true,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, code, priority, ticket_type)
);
COMMENT ON TABLE sla_policies IS 'P1–P4 响应/解决目标分级；工作时间与非工作时间可配不同 SLA';

CREATE TABLE sla_escalations (
    id               BIGSERIAL PRIMARY KEY,
    tenant_id        BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    policy_id        BIGINT NOT NULL REFERENCES sla_policies(id) ON DELETE CASCADE,
    level            SMALLINT NOT NULL,
    trigger_minutes  INTEGER NOT NULL,              -- 超时后触发分钟数
    notify_roles     JSONB    NOT NULL DEFAULT '[]'::jsonb,
    attach_impact    BOOLEAN  NOT NULL DEFAULT false, -- 二次超时附影响评估供排产决策
    action           VARCHAR(64) NOT NULL DEFAULT 'notify',
    UNIQUE (policy_id, level)
);
COMMENT ON TABLE sla_escalations IS '一级超时通知主管、二次超时升级生产经理；围绕状态—时间—负责人动态升级';

CREATE TABLE workflow_definitions (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code         VARCHAR(64)  NOT NULL,
    name         VARCHAR(128) NOT NULL,
    version      INTEGER      NOT NULL DEFAULT 1,
    ticket_type  VARCHAR(32),
    definition   JSONB        NOT NULL,             -- 节点/边/条件分支/子流程/闸门位置
    active       BOOLEAN      NOT NULL DEFAULT false,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, code, version)
);
COMMENT ON TABLE workflow_definitions IS '可配置工作流与版本管理；四类工单走各自必填字段与审批闸门';

CREATE TABLE routing_rules (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code         VARCHAR(64) NOT NULL,
    name         VARCHAR(128),
    strategy     VARCHAR(32) NOT NULL DEFAULT 'rule', -- rule/skill/load/nearest/sla/weighted
    conditions   JSONB NOT NULL DEFAULT '{}'::jsonb,
    weights      JSONB NOT NULL DEFAULT '{}'::jsonb,
    priority     INTEGER NOT NULL DEFAULT 100,
    active       BOOLEAN NOT NULL DEFAULT true,
    UNIQUE (tenant_id, code)
);
COMMENT ON TABLE routing_rules IS '规则/技能/负载/就近/SLA 加权派单配置（报告 4.2）';

CREATE TABLE form_schemas (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_type  VARCHAR(32) NOT NULL,
    version      INTEGER NOT NULL DEFAULT 1,
    schema       JSONB NOT NULL,                    -- 必填字段、类型、校验规则
    active       BOOLEAN NOT NULL DEFAULT false,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, ticket_type, version)
);
COMMENT ON TABLE form_schemas IS '场景化表单：故障维修/生产异常/质量缺陷/售后服务各有不同必填字段';

-- ===========================================================================
-- 4. 工单核心与状态机
-- ===========================================================================
CREATE TABLE tickets (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    org_unit_id         BIGINT REFERENCES org_units(id) ON DELETE RESTRICT,

    ticket_no           VARCHAR(32)  NOT NULL UNIQUE,
    parent_ticket_id    BIGINT       REFERENCES tickets(id) ON DELETE RESTRICT,

    -- 来源与对象：关联主数据，禁止自由文本（报告 4.1）
    source_channel      VARCHAR(32)  NOT NULL,
    asset_id            BIGINT       REFERENCES assets(id) ON DELETE RESTRICT,
    customer_id         BIGINT       REFERENCES customers(id) ON DELETE RESTRICT,
    product_model       VARCHAR(64),
    serial_no           VARCHAR(64),

    -- 分类与优先级
    ticket_type         VARCHAR(32)  NOT NULL,
    fault_phenomenon    TEXT,
    priority            ticket_priority NOT NULL DEFAULT 'P3',
    impact_scope        SMALLINT     CHECK (impact_scope BETWEEN 1 AND 5),

    -- 过程
    status              ticket_status NOT NULL DEFAULT 'raised',
    stage               VARCHAR(64),                 -- LangGraph 当前节点/阶段
    assignee_id         BIGINT       REFERENCES users(id) ON DELETE RESTRICT,
    creator_id          BIGINT       NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_by_role     VARCHAR(64),
    sla_policy_id       BIGINT       REFERENCES sla_policies(id) ON DELETE RESTRICT,
    sla_deadline        TIMESTAMPTZ,
    first_response_at   TIMESTAMPTZ,                  -- 9.2 首响达标率口径
    resolved_at         TIMESTAMPTZ,                  -- MTTR 口径
    downtime_minutes    INTEGER      CHECK (downtime_minutes >= 0), -- 2.1 关键记录：停机时长
    suspend_reason      TEXT,

    -- 结果：关闭前必填（由约束兜底）
    root_cause          TEXT,
    solution            TEXT,
    spare_parts         JSONB        DEFAULT '[]'::jsonb,
    work_hours          NUMERIC(6,2) CHECK (work_hours >= 0),
    acceptance_result   TEXT,

    -- 智能字段：与人工结论分离，便于评测与审计（报告 4.1 / 5.1）
    ai_category         VARCHAR(64),
    ai_confidence       NUMERIC(4,3) CHECK (ai_confidence BETWEEN 0 AND 1),
    confidence_detail   JSONB        NOT NULL DEFAULT '{}'::jsonb,
    ai_evidence         JSONB        DEFAULT '[]'::jsonb,
    ai_review_status    VARCHAR(16)  DEFAULT 'pending',

    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    closed_at           TIMESTAMPTZ,

    CONSTRAINT ck_ticket_suspend_reason CHECK (status <> 'awaiting' OR suspend_reason IS NOT NULL),
    CONSTRAINT ck_ticket_close_fields   CHECK (
        status <> 'closed' OR (root_cause IS NOT NULL AND solution IS NOT NULL)
    ),
    CONSTRAINT ck_ticket_reopen_parent  CHECK (status <> 'reopened' OR parent_ticket_id IS NOT NULL)
);
COMMENT ON TABLE  tickets IS '工单主表：原文、分类、方案、结果、置信度与评测字段分离存储';
COMMENT ON COLUMN tickets.ai_confidence IS '业务级综合置信度（意图匹配/槽位完整/规则命中/历史一致 加权），非 softmax 概率';
COMMENT ON COLUMN tickets.confidence_detail IS '四信号分项得分与权重明细，支持决策可解释与评测归因';
COMMENT ON COLUMN tickets.ai_evidence IS '引用知识片段的文档ID+版本+相似度、命中规则、置信度计算明细';
COMMENT ON COLUMN tickets.parent_ticket_id IS '重开工单引用原单号；原单保持 closed，统计不失真';

CREATE INDEX idx_tickets_tenant       ON tickets (tenant_id, status);
CREATE INDEX idx_tickets_org          ON tickets (tenant_id, org_unit_id);
CREATE INDEX idx_tickets_status       ON tickets (status);
CREATE INDEX idx_tickets_assignee     ON tickets (assignee_id) WHERE assignee_id IS NOT NULL;
CREATE INDEX idx_tickets_priority     ON tickets (priority, sla_deadline);
CREATE INDEX idx_tickets_created      ON tickets (created_at DESC);
CREATE INDEX idx_tickets_parent       ON tickets (parent_ticket_id) WHERE parent_ticket_id IS NOT NULL;
CREATE INDEX idx_tickets_ai_review    ON tickets (ai_review_status) WHERE ai_review_status <> 'confirmed';
CREATE INDEX idx_tickets_evidence_gin ON tickets USING GIN (ai_evidence);

CREATE TABLE state_transitions (
    from_status           ticket_status NOT NULL,
    to_status             ticket_status NOT NULL,
    guard_expr            VARCHAR(200),
    required_role         VARCHAR(32),             -- V3 兼容字段，逐步退役，勿再新增依赖
    required_permissions  JSONB         NOT NULL DEFAULT '{"all":[],"any":[]}'::jsonb,
    need_approval         BOOLEAN       NOT NULL DEFAULT false,
    description           VARCHAR(120),
    PRIMARY KEY (from_status, to_status),
    CONSTRAINT ck_state_perm_shape CHECK (
        jsonb_typeof(required_permissions) = 'object'
        AND jsonb_typeof(required_permissions->'all') = 'array'
        AND jsonb_typeof(required_permissions->'any') = 'array'
    )
);
COMMENT ON TABLE state_transitions IS '全局状态机白名单：接口层据此校验（权限码 all 全满足 + any 满足其一），非法流转拒绝并写入审计事件';
COMMENT ON COLUMN state_transitions.required_permissions IS '{"all":["flow:x"],"any":["flow:a","flow:b"]}：all 全部满足 或 any 满足其一（OR，any 为替代/越权通道）；两者皆空表示无权限要求';

-- V3：required_role 保留兼容；required_permissions.all 为主权限码，any 含越权兜底码。
-- 角色通过 role_permissions 获得 flow:* 码即可参与流转；sys_admin 持 flow:admin_override 越权。
INSERT INTO state_transitions (from_status, to_status, guard_expr, required_role, required_permissions, need_approval, description) VALUES
 ('raised',        'reviewing',      '描述非空且已关联资产/客户', 'agent',          '{"all":["flow:submit_review"],"any":["flow:admin_override"]}',       false, '提交进入复核'),
 ('reviewing',     'assigned',       '分类与优先级复核通过',     'supervisor',      '{"all":["flow:review_pass"],"any":["flow:admin_override"]}',         false, '复核通过并派单'),
 ('reviewing',     'raised',         '信息不全退回补充',         'supervisor',      '{"all":["flow:review_reject"],"any":["flow:admin_override"]}',        false, '退回补录'),
 ('assigned',      'in_progress',    '责任人已接单',             'agent',           '{"all":["flow:accept"],"any":["flow:admin_override"]}',              false, '接单开工'),
 ('in_progress',   'awaiting',       '挂起原因必填',             'agent',           '{"all":["flow:suspend"],"any":["flow:admin_override"]}',             false, '等备件/窗口/客户'),
 ('in_progress',   'completed',      '修复并自测通过',           'agent',           '{"all":["flow:complete"],"any":["flow:admin_override"]}',            false, '提交完工报告'),
 ('awaiting',      'in_progress',    '等待条件解除',             'agent',           '{"all":["flow:resume"],"any":["flow:admin_override"]}',              false, '恢复处理'),
 ('completed',     'pending_review', '完工报告已提交',           'system',          '{"all":["flow:enter_acceptance"],"any":["flow:admin_override"]}',    false, '进入验收'),
 ('pending_review','closed',         '报修人/质检复检通过',      'customer,qc',     '{"all":["flow:acceptance_pass"],"any":["flow:admin_override"]}',     false, '验收通过并归档'),
 ('pending_review','in_progress',    '复检不通过',               'customer,qc',     '{"all":["flow:acceptance_reject"],"any":["flow:admin_override"]}',  false, '第二轮处理'),
 ('closed',        'reopened',       '同一问题再次反馈',         'customer,agent',  '{"all":["flow:reopen"],"any":["flow:admin_override"]}',              true,  '关联新单引用原单'),
 ('reopened',      'raised',         '已关联原单号',             'system',          '{"all":["flow:reopen_enter"],"any":["flow:admin_override"]}',       false, '进入新一轮生命周期');

CREATE TABLE task_grants (
    id               BIGSERIAL PRIMARY KEY,
    tenant_id        BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    user_id          BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticket_id        BIGINT NOT NULL,               -- FK 见第 8 节；外包按任务临时授权
    permission_code  VARCHAR(64) NOT NULL,
    expires_at       TIMESTAMPTZ NOT NULL,
    revoked_at       TIMESTAMPTZ,
    granted_by       BIGINT REFERENCES users(id),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_task_grants_active ON task_grants (tenant_id, user_id, ticket_id)
    WHERE revoked_at IS NULL;
COMMENT ON TABLE task_grants IS '外包/第三方任务级最小授权：工单有效期内临时授予，关闭即回收，远程操作全程留痕';

-- ===========================================================================
-- 5. 证据链与可审计（报告 5.3 / 5.4 / 5.5）
-- ===========================================================================
CREATE TABLE knowledge_documents (
    id                  BIGSERIAL PRIMARY KEY,
    tenant_id           BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    doc_no              VARCHAR(64)  NOT NULL,
    title               VARCHAR(255) NOT NULL,
    content             TEXT,
    doc_type            VARCHAR(32),
    category            VARCHAR(64),
    source_uri          TEXT,
    source_version      VARCHAR(32),
    chunk_index         INTEGER      DEFAULT 0,
    chunk_text          TEXT,
    embedding           vector(1536),
    embedding_model     VARCHAR(64),               -- 同一模型才可比（报告 4.3）
    embedding_version   VARCHAR(32),
    similarity_threshold NUMERIC(4,3),
    retrieval_count     INTEGER      NOT NULL DEFAULT 0,
    sensitivity         VARCHAR(16)  DEFAULT 'internal',
    masked              BOOLEAN      NOT NULL DEFAULT false,
    status              VARCHAR(16)  NOT NULL DEFAULT 'active',
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, doc_no, source_version, chunk_index)
);
COMMENT ON TABLE  knowledge_documents IS '政策/手册全文、分类、来源、向量——用于证明 RAG 检索依据';
COMMENT ON COLUMN knowledge_documents.masked IS '是否已完成脱敏；未脱敏文档禁止进入检索索引';
COMMENT ON COLUMN knowledge_documents.similarity_threshold IS '低于阈值判为无依据，触发拒答或转人工，禁止编造';

CREATE INDEX idx_kb_tenant        ON knowledge_documents (tenant_id, category, status);
CREATE INDEX idx_kb_version       ON knowledge_documents (tenant_id, doc_no, source_version);
CREATE INDEX idx_kb_embedding     ON knowledge_documents USING HNSW (embedding vector_cosine_ops);
CREATE INDEX idx_kb_chunk_fts     ON knowledge_documents USING GIN (to_tsvector('simple', coalesce(chunk_text, '')));
-- pgroonga：app/services/hybrid.py 默认关键词引擎依赖此索引，缺失会触发降级
CREATE INDEX idx_kb_chunk_pgroonga ON knowledge_documents USING pgroonga (chunk_text);

CREATE TABLE audit_events (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    event_id        UUID         NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    ticket_id       BIGINT       REFERENCES tickets(id) ON DELETE RESTRICT,
    thread_id       VARCHAR(64),
    checkpoint_id   VARCHAR(64),
    actor_type      actor_type   NOT NULL,
    actor_id        BIGINT       REFERENCES users(id) ON DELETE RESTRICT, -- V2：接 users 主表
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

CREATE INDEX idx_audit_tenant   ON audit_events (tenant_id, occurred_at);
CREATE INDEX idx_audit_ticket   ON audit_events (ticket_id, occurred_at);
CREATE INDEX idx_audit_thread   ON audit_events (thread_id, occurred_at);
CREATE INDEX idx_audit_actor    ON audit_events (actor_type, occurred_at);
CREATE INDEX idx_audit_failure  ON audit_events (ticket_id) WHERE failure_reason IS NOT NULL;
CREATE INDEX idx_audit_detail   ON audit_events USING GIN (detail);

-- 追加写保护：禁止 UPDATE / DELETE；TRUNCATE 权限须另行回收（见下方 REVOKE）
CREATE RULE audit_no_update AS ON UPDATE TO audit_events DO INSTEAD NOTHING;
CREATE RULE audit_no_delete AS ON DELETE TO audit_events DO INSTEAD NOTHING;
REVOKE TRUNCATE ON audit_events FROM PUBLIC;
COMMENT ON TABLE audit_events IS '防篡改：UPDATE/DELETE 由 RULE 拦截，TRUNCATE 已对 PUBLIC 回收；DBA 仍可操作，需配合备份与 Walsh 链外校验';

CREATE TABLE approvals (
    id                 BIGSERIAL PRIMARY KEY,
    tenant_id          BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    ticket_id          BIGINT NOT NULL REFERENCES tickets(id) ON DELETE RESTRICT,
    action_type        VARCHAR(64)  NOT NULL,
    risk_level         risk_level   NOT NULL,
    amount             NUMERIC(14,2),
    status             approval_status NOT NULL DEFAULT 'pending',
    approver_id        BIGINT       REFERENCES users(id) ON DELETE RESTRICT,
    approver_role      VARCHAR(64),
    second_approver_id BIGINT       REFERENCES users(id) ON DELETE RESTRICT, -- 极高风险双人复核
    second_opinion     TEXT,
    second_decided_at  TIMESTAMPTZ,
    opinion            TEXT,
    interrupt_payload  JSONB        NOT NULL DEFAULT '{}'::jsonb,
    thread_id          VARCHAR(64)  NOT NULL,
    checkpoint_id      VARCHAR(64),
    requested_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    decided_at         TIMESTAMPTZ,
    expires_at         TIMESTAMPTZ,

    CONSTRAINT ck_approval_approver CHECK (status <> 'approved' OR approver_id IS NOT NULL),
    CONSTRAINT ck_approval_decided  CHECK (
        status IN ('pending', 'expired') OR decided_at IS NOT NULL
    ),
    -- 双人复核只在批准生效时强制；pending 阶段第二审核人可为空
    CONSTRAINT ck_approval_dual CHECK (
        status <> 'approved' OR risk_level <> 'critical' OR
        (second_approver_id IS NOT NULL AND second_decided_at IS NOT NULL)
    )
);
COMMENT ON TABLE  approvals IS '高风险动作、金额、审批状态、审批人、意见——对应 LangGraph interrupt 卡点';
COMMENT ON COLUMN approvals.interrupt_payload IS '传给 interrupt 的 JSON 载荷：动作、草稿、依据；审核文案必须取自此载荷';
COMMENT ON COLUMN approvals.expires_at IS '超时策略：自动批准/升级上级/带原因失败，杜绝静默挂起';

CREATE INDEX idx_approval_tenant  ON approvals (tenant_id, requested_at DESC);
CREATE INDEX idx_approval_ticket  ON approvals (ticket_id, requested_at DESC);
CREATE INDEX idx_approval_pending ON approvals (status, expires_at) WHERE status = 'pending';
CREATE INDEX idx_approval_thread  ON approvals (thread_id);

CREATE TABLE tool_executions (
    id               BIGSERIAL PRIMARY KEY,
    tenant_id        BIGINT NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    ticket_id        BIGINT REFERENCES tickets(id) ON DELETE RESTRICT,
    approval_id      BIGINT REFERENCES approvals(id) ON DELETE RESTRICT,
    tool_name        VARCHAR(64)  NOT NULL,
    tool_args        JSONB        NOT NULL DEFAULT '{}'::jsonb,
    thread_id        VARCHAR(64)  NOT NULL,
    node_name        VARCHAR(64)  NOT NULL,
    idempotency_key  VARCHAR(160) NOT NULL UNIQUE,
    status           execution_status NOT NULL DEFAULT 'pending',
    result           JSONB,
    error            TEXT,
    retry_count      SMALLINT     NOT NULL DEFAULT 0,
    scheduled_retry_at TIMESTAMPTZ,
    duration_ms      INTEGER,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);
COMMENT ON TABLE  tool_executions IS '写工具参数、审批关联、幂等状态、执行结果；失败也入证据链';
COMMENT ON COLUMN tool_executions.idempotency_key IS '由 sha256(thread_id|node_name|canonical_json(args))[:64] 生成；含参数哈希避免同节点不同参数误判重放，命中即 no-op';

CREATE INDEX idx_tool_tenant   ON tool_executions (tenant_id, created_at);
CREATE INDEX idx_tool_ticket   ON tool_executions (ticket_id, created_at);
CREATE INDEX idx_tool_approval ON tool_executions (approval_id) WHERE approval_id IS NOT NULL;
CREATE INDEX idx_tool_status   ON tool_executions (status, created_at);
CREATE INDEX idx_tool_thread   ON tool_executions (thread_id, node_name);

-- ---------------------------------------------------------------------------
-- 5.1 LangGraph 官方 checkpoint 表（由 PostgresSaver.setup() 创建/迁移）
--     V1 手写 langgraph_checkpoints 是错的：PostgresSaver 不读写那两张表。
--     下面 4 表结构与官方对齐，用 IF NOT EXISTS 保证幂等；应用启动时仍须调用
--     PostgresSaver.setup() 完成版本迁移，若包版本升级以 setup() 结果为准。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id             TEXT NOT NULL,
    checkpoint_ns         TEXT NOT NULL DEFAULT '',
    checkpoint_id         TEXT NOT NULL,
    parent_checkpoint_id  TEXT,
    type                  TEXT,
    checkpoint            JSONB NOT NULL,
    metadata              JSONB NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

-- 官方 PostgresSaver MIGRATIONS 对齐（2026-11-30 核实 langgraph/checkpoint/postgres/base.py）：
--   checkpoint_writes.type 可空、列名为 blob、新增 task_path；
--   checkpoint_blobs 列名为 blob；
--   checkpoint_migrations 列名为 v（不是 version）。
CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id      TEXT NOT NULL,
    checkpoint_ns  TEXT NOT NULL DEFAULT '',
    checkpoint_id  TEXT NOT NULL,
    task_id        TEXT NOT NULL,
    idx            INTEGER NOT NULL,
    channel        TEXT NOT NULL,
    type           TEXT,
    blob           BYTEA NOT NULL,
    task_path      TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

CREATE TABLE IF NOT EXISTS checkpoint_blobs (
    thread_id      TEXT NOT NULL,
    checkpoint_ns  TEXT NOT NULL DEFAULT '',
    channel        TEXT NOT NULL,
    version        TEXT NOT NULL,
    type           TEXT NOT NULL,
    blob           BYTEA,
    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
);

CREATE TABLE IF NOT EXISTS checkpoint_migrations (
    v INTEGER PRIMARY KEY
);

CREATE INDEX idx_ckpt_thread_time ON checkpoints (thread_id, checkpoint_id);
COMMENT ON TABLE checkpoints IS 'LangGraph 官方状态快照；get_state_history 时间旅行、Command(resume) 断点续跑均依赖此表';
COMMENT ON TABLE checkpoint_writes IS '官方增量表：哪个节点改了哪个通道；与 checkpoints 共同构成回放证据';

-- 业务侧投影表：不伪造 checkpoint，仅提供 waiting_human 等可查询状态
CREATE TABLE ticket_run_state (
    tenant_id          BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    thread_id          VARCHAR(64) NOT NULL,          -- 通常为工单号
    ticket_no          VARCHAR(32),
    stage              VARCHAR(64),
    waiting_human      BOOLEAN NOT NULL DEFAULT false,
    interrupt_node     VARCHAR(64),
    last_checkpoint_id VARCHAR(64),
    run_status         run_status NOT NULL DEFAULT 'pending',
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, thread_id)
);
COMMENT ON TABLE ticket_run_state IS '业务视图投影：状态由应用层在每次 checkpoint/interrupt 时同步；checkpoint 真值仍在官方表';

-- ===========================================================================
-- 6. 评测与数据回流（报告 5.7 / 9.2）
-- ===========================================================================
CREATE TABLE eval_datasets (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code         VARCHAR(64) NOT NULL,
    name         VARCHAR(128) NOT NULL,
    domain       VARCHAR(64),                        -- 分类/槽位抽取/方案质检
    version      INTEGER NOT NULL DEFAULT 1,
    description  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, code, version)
);

CREATE TABLE eval_samples (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    dataset_id    BIGINT NOT NULL REFERENCES eval_datasets(id) ON DELETE CASCADE,
    input_payload JSONB NOT NULL,
    expected      JSONB NOT NULL,                    -- 金标答案
    tags          JSONB NOT NULL DEFAULT '[]'::jsonb,
    source        VARCHAR(32) NOT NULL DEFAULT 'manual', -- manual / correction_pool
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_eval_samples_ds ON eval_samples (dataset_id);

CREATE TABLE eval_runs (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    dataset_id     BIGINT NOT NULL REFERENCES eval_datasets(id) ON DELETE RESTRICT,
    run_no         VARCHAR(64) NOT NULL,
    model_version  VARCHAR(64),
    prompt_version VARCHAR(64),
    metrics        JSONB NOT NULL DEFAULT '{}'::jsonb, -- 端到端成功率/接管率/成本/准确率
    status         run_status NOT NULL DEFAULT 'running',
    started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at    TIMESTAMPTZ,
    UNIQUE (tenant_id, run_no)
);
COMMENT ON TABLE eval_runs IS '换模型/改提示词后的离线回归；新版本进标注集回归通过后才发布';

CREATE TABLE feedback_corrections (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id      BIGINT NOT NULL,                  -- FK 见第 8 节
    target         VARCHAR(64) NOT NULL,             -- category / priority / solution
    kind           feedback_kind NOT NULL,
    corrected_value JSONB,
    operator_id    BIGINT REFERENCES users(id),
    absorbed       BOOLEAN NOT NULL DEFAULT false,   -- 是否已回流金标集/规则库
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE feedback_corrections IS '✓ 记为正样本；✗ 弹正确标签写入纠错池，定期回流检索/分类模型与规则库';

CREATE TABLE llm_calls (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id      BIGINT,                           -- FK 见第 8 节
    thread_id      VARCHAR(64),
    node_name      VARCHAR(64),
    model          VARCHAR(64) NOT NULL,
    model_version  VARCHAR(64),
    prompt_version VARCHAR(64),
    input_tokens   INTEGER NOT NULL DEFAULT 0,
    output_tokens  INTEGER NOT NULL DEFAULT 0,
    latency_ms     INTEGER,
    status         call_status NOT NULL DEFAULT 'success',
    cost_estimate  NUMERIC(12,6),
    called_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE llm_calls IS '统一网关按租户记录 token/延迟/模型版本；超限降级到规则或小模型';

CREATE TABLE rollback_snapshots (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id      BIGINT,                           -- FK 见第 8 节
    scope          VARCHAR(64) NOT NULL,             -- state / threshold / config
    before_value   JSONB NOT NULL,
    after_value    JSONB,
    reason         TEXT,
    operator_id    BIGINT REFERENCES users(id),
    rolled_back_at TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE rollback_snapshots IS '执行前记录原状态/原阈值/原配置；异常时快速回退（报告 5.2）';

CREATE TABLE retry_queue (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id      BIGINT,                           -- FK 见第 8 节
    target         VARCHAR(64) NOT NULL,             -- ERP / 知识库 / 通知网关
    payload        JSONB NOT NULL,
    attempt        INTEGER NOT NULL DEFAULT 0,
    max_attempts   INTEGER NOT NULL DEFAULT 5,
    backoff_sec    INTEGER NOT NULL DEFAULT 60,
    next_retry_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error     TEXT,
    status         execution_status NOT NULL DEFAULT 'pending',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_retry_due ON retry_queue (status, next_retry_at) WHERE status = 'pending';
COMMENT ON TABLE retry_queue IS '失败按退避重试；确定性故障修输入后续跑，原样重试必然再失败';

-- ===========================================================================
-- 7. 协同、附件与生命周期（报告 4.4 / 5.6 / 8）
-- ===========================================================================
CREATE TABLE ticket_comments (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id    BIGINT NOT NULL,                    -- FK 见第 8 节
    author_id    BIGINT REFERENCES users(id),
    author_type  actor_type NOT NULL DEFAULT 'agent',
    content      TEXT NOT NULL,
    visibility   VARCHAR(16) NOT NULL DEFAULT 'internal', -- internal / customer
    is_draft     BOOLEAN NOT NULL DEFAULT false,     -- 质检不通过的原稿不写入客户对话
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON COLUMN ticket_comments.is_draft IS '业务失败时保留原稿但不写入客户对话（报告 5.6）';

CREATE TABLE ticket_replies (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id       BIGINT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    ticket_no       VARCHAR(64) NOT NULL,
    content         TEXT NOT NULL,                       -- 定稿内容（人工审核后）
    ai_draft        TEXT,                                -- AI 原始草稿（留痕对比）
    human_decision  VARCHAR(16) NOT NULL,                -- approve / edit
    reviewer_id     BIGINT REFERENCES users(id),         -- 审核/发送人
    reviewer_note   TEXT,
    channel         VARCHAR(32) NOT NULL DEFAULT 'in_app', -- in_app / sms / email / im
    status          VARCHAR(16) NOT NULL DEFAULT 'sent',  -- sent / failed
    idempotency_key VARCHAR(128) NOT NULL,
    evidence        JSONB NOT NULL DEFAULT '[]'::jsonb,   -- 证据链快照
    sent_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ticket_reply_idem UNIQUE (tenant_id, idempotency_key),
    CONSTRAINT ck_ticket_reply_decision CHECK (human_decision IN ('approve','edit')),
    CONSTRAINT ck_ticket_reply_status CHECK (status IN ('sent','failed'))
);
CREATE INDEX idx_ticket_reply_ticket ON ticket_replies (tenant_id, ticket_id, sent_at DESC);
COMMENT ON TABLE ticket_replies IS '对客回复：AI 草稿经人工 approve/edit 审核后由客服显式发布，幂等+审计';
COMMENT ON COLUMN ticket_replies.content IS '定稿内容（人工审核后发布）；AI 原始草稿存 ai_draft 留痕';

CREATE TABLE notifications (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id    BIGINT,                             -- FK 见第 8 节
    recipient_id BIGINT REFERENCES users(id),
    channel      VARCHAR(32) NOT NULL,               -- im / sms / email / in_app
    title        VARCHAR(128),
    content      TEXT,
    status       execution_status NOT NULL DEFAULT 'pending',
    sent_at      TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE notifications IS '通知投递记录（结果层）；规则在 notification_rules，模板在 notification_templates';

-- ---------------------------------------------------------------------------
-- V3 新增：通用通知规则（「什么问题通知谁」由数据配置，前端可维护）
-- 设计要点：
--   - event_type 是稳定的事件码（sla.escalated / approval.pending / qc.rework /
--     qc.failed / ticket.reopened / classification.low_confidence 等），由代码埋点触发。
--   - conditions 为 JSONB 匹配条件（如 {"priority":["P1","P2"],"min_level":2,
--     "ticket_type":["故障维修"]}）；空对象 {} 表示命中所有该事件。
--   - recipients 描述通知对象，支持 role / user / dynamic 三类：
--     {"roles":["supervisor"],"users":[12],"dynamic":["assignee","creator","ticket_creator_manager"]}
--     dynamic 受益人由代码按事件上下文解析（派单人、报修人、报修人主管等）。
--   - 角色/用户以「码 / id」存储而非 JSON 硬编码，前端改角色名不影响规则（见 resolve）。
--   - priority 小的先匹配；stop_on_match=true 时命中即停，便于做互斥/分级路由。
--   - template_id 关联模板，NULL 时用内置默认文本。
-- ---------------------------------------------------------------------------
CREATE TABLE notification_templates (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT REFERENCES tenants(id) ON DELETE CASCADE, -- NULL=系统内置模板
    code          VARCHAR(64)  NOT NULL,
    name          VARCHAR(128) NOT NULL,
    channel       VARCHAR(32)  NOT NULL DEFAULT 'in_app',
    title_tmpl    VARCHAR(255) NOT NULL,             -- 可含 {ticket_no}/{level} 等占位符
    body_tmpl     TEXT         NOT NULL,
    description   TEXT,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_notif_tpl_global ON notification_templates (code) WHERE tenant_id IS NULL;
CREATE UNIQUE INDEX uq_notif_tpl_tenant ON notification_templates (tenant_id, code) WHERE tenant_id IS NOT NULL;
COMMENT ON TABLE notification_templates IS '通知文案模板：系统内置(tenant_id NULL)+租户自定义；占位符由规则触发时填充';

CREATE TABLE notification_rules (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    code           VARCHAR(64)  NOT NULL,
    name           VARCHAR(128) NOT NULL,
    event_type     VARCHAR(64)  NOT NULL,
    conditions     JSONB        NOT NULL DEFAULT '{}'::jsonb,
    recipients     JSONB        NOT NULL DEFAULT '{}'::jsonb,
    channels       JSONB        NOT NULL DEFAULT '["in_app"]'::jsonb,
    template_id    BIGINT       REFERENCES notification_templates(id) ON DELETE SET NULL,
    priority       INTEGER      NOT NULL DEFAULT 100,
    stop_on_match  BOOLEAN      NOT NULL DEFAULT false,
    enabled        BOOLEAN      NOT NULL DEFAULT true,
    description    TEXT,
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, code),
    CONSTRAINT ck_notif_rule_conditions CHECK (jsonb_typeof(conditions) = 'object'),
    CONSTRAINT ck_notif_rule_recipients CHECK (jsonb_typeof(recipients) = 'object'),
    CONSTRAINT ck_notif_rule_channels CHECK (jsonb_typeof(channels) = 'array')
);
CREATE INDEX idx_notif_rule_match ON notification_rules (tenant_id, event_type, enabled, priority);
COMMENT ON TABLE notification_rules IS '通用通知路由规则：什么事件(event_type)+条件(conditions)→通知谁(recipients)+渠道；前端可增删改';
COMMENT ON COLUMN notification_rules.recipients IS '{"roles":[角色码],"users":[用户id],"dynamic":[受益人关键字]}; 角色码按租户自定义角色动态解析';

CREATE TABLE attachments (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id     BIGINT,                            -- FK 见第 8 节
    file_name     VARCHAR(255) NOT NULL,
    object_key    VARCHAR(512) NOT NULL,             -- MinIO / OSS 对象键
    mime_type     VARCHAR(128) NOT NULL,
    size_bytes    BIGINT,
    scan_status   VARCHAR(16) NOT NULL DEFAULT 'pending', -- pending / clean / infected
    scan_at       TIMESTAMPTZ,
    uploaded_by   BIGINT REFERENCES users(id),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE attachments IS '附件存对象存储，库内只存键；上传即扫描，按 MIME 拦截可执行文件';

CREATE TABLE qc_inspections (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    ticket_id      BIGINT,                           -- FK 见第 8 节
    inspector_id   BIGINT REFERENCES users(id),
    batch_no       VARCHAR(64),
    result         VARCHAR(32) NOT NULL,             -- pass / rework / scrap
    defect_category VARCHAR(64),
    conclusion     TEXT,
    inspected_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
COMMENT ON TABLE qc_inspections IS '质检复检结论与不合格品评审；批次追溯与返工/报废判定';

CREATE TABLE data_retention_policies (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    resource      VARCHAR(64) NOT NULL,              -- tickets / audit_events / checkpoints ...
    retention_days INTEGER NOT NULL,
    action        VARCHAR(32) NOT NULL DEFAULT 'archive', -- archive / delete / anonymize
    active        BOOLEAN NOT NULL DEFAULT true,
    UNIQUE (tenant_id, resource)
);

CREATE TABLE cleanup_logs (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    policy_id     BIGINT REFERENCES data_retention_policies(id) ON DELETE SET NULL,
    resource      VARCHAR(64) NOT NULL,
    deleted_count INTEGER NOT NULL DEFAULT 0,
    executed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    status        execution_status NOT NULL DEFAULT 'succeeded',
    detail        JSONB NOT NULL DEFAULT '{}'::jsonb
);
COMMENT ON TABLE cleanup_logs IS '按保留期自动清理并记录执行；定期恢复演练留痕';

-- ===========================================================================
-- 8. 统一补齐 ticket_id 外键（建表顺序导致延后）
-- ===========================================================================
ALTER TABLE inventory_transactions ADD CONSTRAINT fk_inv_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE RESTRICT;
ALTER TABLE task_grants ADD CONSTRAINT fk_grant_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE;
ALTER TABLE feedback_corrections ADD CONSTRAINT fk_feedback_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE RESTRICT;
ALTER TABLE llm_calls ADD CONSTRAINT fk_llmcall_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE SET NULL;
ALTER TABLE rollback_snapshots ADD CONSTRAINT fk_rollback_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE RESTRICT;
ALTER TABLE retry_queue ADD CONSTRAINT fk_retry_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE;
ALTER TABLE ticket_comments ADD CONSTRAINT fk_comment_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE;
ALTER TABLE notifications ADD CONSTRAINT fk_notify_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE;
ALTER TABLE attachments ADD CONSTRAINT fk_attach_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE;
ALTER TABLE qc_inspections ADD CONSTRAINT fk_qc_ticket
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE RESTRICT;

-- ===========================================================================
-- 9. updated_at 自动维护
-- ===========================================================================
CREATE OR REPLACE FUNCTION set_updated_at() RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at := now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_tenants_updated       BEFORE UPDATE ON tenants            FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_org_units_updated     BEFORE UPDATE ON org_units          FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_users_updated         BEFORE UPDATE ON users              FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_assets_updated        BEFORE UPDATE ON assets             FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_customers_updated     BEFORE UPDATE ON customers          FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_spare_parts_updated   BEFORE UPDATE ON spare_parts        FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_sla_updated           BEFORE UPDATE ON sla_policies       FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_workflow_updated      BEFORE UPDATE ON workflow_definitions FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_tickets_updated       BEFORE UPDATE ON tickets            FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_kb_updated            BEFORE UPDATE ON knowledge_documents FOR EACH ROW EXECUTE FUNCTION set_updated_at();
CREATE TRIGGER trg_runstate_updated      BEFORE UPDATE ON ticket_run_state   FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ===========================================================================
-- 10. 行级安全（RLS）策略模板 —— 默认不启用
--     上线前：先由应用在每个请求设置 SET LOCAL app.tenant_id = '<租户ID>'，
--     再逐表执行 ALTER TABLE <表> ENABLE ROW LEVEL SECURITY;
--     启用后必须有 BYPASSRLS 的运维账号做初始化与备份。
-- ===========================================================================
-- CREATE POLICY p_tenant_isolation ON tickets
--     USING (tenant_id = current_setting('app.tenant_id')::bigint);
-- ALTER TABLE tickets ENABLE ROW LEVEL SECURITY;
-- 其余含 tenant_id 的业务表比照建立同名策略。

-- ===========================================================================
-- 11. 汇总视图
-- ===========================================================================
CREATE VIEW v_ticket_evidence AS
SELECT
    t.ticket_no,
    t.tenant_id,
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
LEFT JOIN checkpoints         c ON c.thread_id = t.ticket_no AND c.checkpoint_ns = ''
GROUP BY t.id, t.ticket_no, t.tenant_id, t.status, t.priority,
         t.ai_category, t.ai_confidence, t.ai_review_status;
COMMENT ON VIEW v_ticket_evidence IS '单工单证据链汇总；checkpoint_count 来自 LangGraph 官方表，支持按工单/时间/角色导出';

CREATE VIEW v_ticket_sla AS
SELECT
    t.tenant_id,
    t.ticket_no,
    t.priority,
    t.status,
    t.created_at,
    t.first_response_at,
    t.resolved_at,
    t.suspend_reason IS NOT NULL AS suspended,
    t.first_response_at <= t.sla_deadline AS response_met
FROM tickets t;
COMMENT ON VIEW v_ticket_sla IS 'SLA 达标口径：首响与解决时限；挂起期间须由应用按工作日历暂停计时';

CREATE VIEW v_eval_overview AS
SELECT
    r.tenant_id,
    d.code AS dataset_code,
    r.run_no,
    r.model_version,
    r.prompt_version,
    r.metrics,
    r.status,
    r.started_at,
    r.finished_at
FROM eval_runs r
JOIN eval_datasets d ON d.id = r.dataset_id;

CREATE VIEW v_tenant_usage AS
SELECT
    l.tenant_id,
    date_trunc('day', l.called_at) AS usage_day,
    l.model,
    COUNT(*) AS call_count,
    SUM(l.input_tokens + l.output_tokens) AS total_tokens,
    SUM(l.cost_estimate) AS estimated_cost
FROM llm_calls l
GROUP BY l.tenant_id, date_trunc('day', l.called_at), l.model;
COMMENT ON VIEW v_tenant_usage IS '按租户/日/模型统计调用量与 token；与 tenants.token_quota 对照做限流降级';

COMMIT;

-- ============================================================================
-- 落地提示（V2）
-- 1. 执行顺序：本脚本 → 应用启动调用 PostgresSaver.setup() → 灌入 RBAC 种子数据
--    （系统角色、六类权限、管理员账号、默认 SLA 策略、工作日历）。
-- 2. checkpoint 真值只在官方 4 表；ticket_run_state 是应用层同步的查询投影，
--    不要反向把投影表当检查点源。
-- 3. interrupt 前移到不可逆动作之前；resume 用同一 thread_id（工单号）；
--    禁止 try/except 吞掉暂停信号；条件分支不得跳过已声明的 interrupt。
-- 4. 副作用工具以 thread_id + node_name 作幂等键，重放时 no-op。
-- 5. RLS 默认未启用；启用前必须确认应用已设置 app.tenant_id，并保留 BYPASSRLS 运维账号。
-- 6. 阈值、权重、时限、金额均为报告样例值，须用影子模式 + ROC 曲线与业务方标定。
-- 7. 审计表已拒 UPDATE/DELETE/TRUNCATE；生产应再配置备份、异地留存与外部校验。
-- ============================================================================
