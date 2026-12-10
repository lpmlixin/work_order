-- ============================================================================
-- 制造业智能工单系统 · V2 → V3 增量迁移（在已建好的 V2 库上执行，幂等）
-- 目的：RBAC 数据驱动（权限码流转）+ 通用通知规则 + 角色自定义 + 脱敏兜底
-- 前置：V2 DDL 与种子数据已灌入；本脚本全部用 IF NOT EXISTS / ON CONFLICT，可重复执行
-- 执行：psql -U postgres -d ticket_db -f "D:/AI/python/gongdan/migration_v2_to_v3.sql"
-- 配套：执行后需重跑 scripts/gen_models.py 以同步 ORM（--ddl 指向 V3 DDL）
-- ============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. state_transitions：新增 required_permissions（权限码），保留 required_role
-- ---------------------------------------------------------------------------
ALTER TABLE state_transitions
    ADD COLUMN IF NOT EXISTS required_permissions JSONB
        NOT NULL DEFAULT '{"all":[],"any":[]}'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'ck_state_perm_shape'
    ) THEN
        ALTER TABLE state_transitions ADD CONSTRAINT ck_state_perm_shape CHECK (
            jsonb_typeof(required_permissions) = 'object'
            AND jsonb_typeof(required_permissions->'all') = 'array'
            AND jsonb_typeof(required_permissions->'any') = 'array'
        );
    END IF;
END $$;

COMMENT ON COLUMN state_transitions.required_permissions IS
    '{"all":["flow:x"],"any":["flow:a","flow:b"]}：all 全满足 或 any 满足其一（OR，any 为替代/越权通道）；皆空=无权限要求';

-- 回填 12 条流转的权限码（按 from_status/to_status 精确匹配，幂等）
UPDATE state_transitions SET required_permissions =
    CASE
        WHEN from_status='raised'         AND to_status='reviewing'       THEN '{"all":["flow:submit_review"],"any":["flow:admin_override"]}'
        WHEN from_status='reviewing'      AND to_status='assigned'        THEN '{"all":["flow:review_pass"],"any":["flow:admin_override"]}'
        WHEN from_status='reviewing'      AND to_status='raised'          THEN '{"all":["flow:review_reject"],"any":["flow:admin_override"]}'
        WHEN from_status='assigned'       AND to_status='in_progress'     THEN '{"all":["flow:accept"],"any":["flow:admin_override"]}'
        WHEN from_status='in_progress'    AND to_status='awaiting'        THEN '{"all":["flow:suspend"],"any":["flow:admin_override"]}'
        WHEN from_status='in_progress'    AND to_status='completed'       THEN '{"all":["flow:complete"],"any":["flow:admin_override"]}'
        WHEN from_status='awaiting'       AND to_status='in_progress'     THEN '{"all":["flow:resume"],"any":["flow:admin_override"]}'
        WHEN from_status='completed'      AND to_status='pending_review'  THEN '{"all":["flow:enter_acceptance"],"any":["flow:admin_override"]}'
        WHEN from_status='pending_review' AND to_status='closed'          THEN '{"all":["flow:acceptance_pass"],"any":["flow:admin_override"]}'
        WHEN from_status='pending_review' AND to_status='in_progress'     THEN '{"all":["flow:acceptance_reject"],"any":["flow:admin_override"]}'
        WHEN from_status='closed'         AND to_status='reopened'        THEN '{"all":["flow:reopen"],"any":["flow:admin_override"]}'
        WHEN from_status='reopened'       AND to_status='raised'          THEN '{"all":["flow:reopen_enter"],"any":["flow:admin_override"]}'
        ELSE required_permissions
    END::jsonb
WHERE required_permissions = '{"all":[],"any":[]}'::jsonb
   OR required_permissions IS NULL;

-- ---------------------------------------------------------------------------
-- 2. 新增 flow:* 流程动作权限码（资源=flow，动作=具体流转）
-- ---------------------------------------------------------------------------
INSERT INTO permissions (code, resource, action, description) VALUES
    ('flow:submit_review',      'flow', 'submit_review',      '提交复核 raised→reviewing'),
    ('flow:review_pass',        'flow', 'review_pass',        '复核通过并派单 reviewing→assigned'),
    ('flow:review_reject',      'flow', 'review_reject',      '退回补录 reviewing→raised'),
    ('flow:accept',             'flow', 'accept',             '接单开工 assigned→in_progress'),
    ('flow:suspend',            'flow', 'suspend',            '挂起 in_progress→awaiting'),
    ('flow:resume',             'flow', 'resume',             '恢复 awaiting→in_progress'),
    ('flow:complete',           'flow', 'complete',           '提交完工 in_progress→completed'),
    ('flow:enter_acceptance',   'flow', 'enter_acceptance',   '进入验收 completed→pending_review'),
    ('flow:acceptance_pass',    'flow', 'acceptance_pass',    '验收通过 pending_review→closed'),
    ('flow:acceptance_reject',  'flow', 'acceptance_reject',  '复检不通过 pending_review→in_progress'),
    ('flow:reopen',             'flow', 'reopen',             '重开 closed→reopened'),
    ('flow:reopen_enter',       'flow', 'reopen_enter',       '重开进入新一轮 reopened→raised'),
    ('flow:admin_override',     'flow', 'admin_override',     '管理员越权：可满足任意流转 any 条件')
ON CONFLICT (code) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 3. 新增 plant_manager 内置角色（修复 V2 种子里悬空的 'manager' code）
-- ---------------------------------------------------------------------------
INSERT INTO roles (code, name, scope, description)
SELECT 'plant_manager', '生产经理', 'global', '二次升级对象；影响评估与排产决策'
WHERE NOT EXISTS (
    SELECT 1 FROM roles WHERE tenant_id IS NULL AND code = 'plant_manager'
);

-- ---------------------------------------------------------------------------
-- 4. 角色—流程权限矩阵（系统内置角色）
--    原则：谁干哪步就有哪些 flow 码；sys_admin 持 admin_override 越权。
-- ---------------------------------------------------------------------------
INSERT INTO role_permissions (role_id, permission_id, effect)
SELECT r.id, p.id, 'allow'
FROM roles r
CROSS JOIN (
    VALUES
        ('operator',     ARRAY['flow:submit_review','flow:accept','flow:complete','flow:acceptance_pass','flow:acceptance_reject','flow:reopen']),
        ('service_desk', ARRAY['flow:submit_review','flow:review_pass','flow:review_reject']),
        ('engineer',     ARRAY['flow:accept','flow:suspend','flow:resume','flow:complete']),
        ('dispatcher',   ARRAY['flow:review_pass','flow:review_reject','flow:accept','flow:complete','flow:enter_acceptance']),
        ('supervisor',   ARRAY['flow:review_pass','flow:review_reject','flow:accept','flow:suspend','flow:resume','flow:complete','flow:enter_acceptance','flow:acceptance_pass','flow:acceptance_reject','flow:reopen']),
        ('qc',           ARRAY['flow:acceptance_pass','flow:acceptance_reject']),
        ('plant_manager',ARRAY['flow:admin_override']),
        ('sys_admin',    ARRAY['flow:admin_override'])
) AS m(rcode, pnums)
JOIN permissions p ON p.code = ANY(m.pnums)
WHERE r.tenant_id IS NULL AND r.code = m.rcode
ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------------------
-- 5. 通用通知规则：模板 + 规则表
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS notification_templates (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     BIGINT REFERENCES tenants(id) ON DELETE CASCADE,
    code          VARCHAR(64)  NOT NULL,
    name          VARCHAR(128) NOT NULL,
    channel       VARCHAR(32)  NOT NULL DEFAULT 'in_app',
    title_tmpl    VARCHAR(255) NOT NULL,
    body_tmpl     TEXT         NOT NULL,
    description   TEXT,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_notif_tpl_global ON notification_templates (code) WHERE tenant_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_notif_tpl_tenant ON notification_templates (tenant_id, code) WHERE tenant_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS notification_rules (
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
    UNIQUE (tenant_id, code)
);
CREATE INDEX IF NOT EXISTS idx_notif_rule_match ON notification_rules (tenant_id, event_type, enabled, priority);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_notif_rule_conditions') THEN
        ALTER TABLE notification_rules ADD CONSTRAINT ck_notif_rule_conditions CHECK (jsonb_typeof(conditions)='object');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_notif_rule_recipients') THEN
        ALTER TABLE notification_rules ADD CONSTRAINT ck_notif_rule_recipients CHECK (jsonb_typeof(recipients)='object');
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_notif_rule_channels') THEN
        ALTER TABLE notification_rules ADD CONSTRAINT ck_notif_rule_channels CHECK (jsonb_typeof(channels)='array');
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 6. 系统内置通知模板（tenant_id NULL）
-- ---------------------------------------------------------------------------
INSERT INTO notification_templates (tenant_id, code, name, channel, title_tmpl, body_tmpl, description) VALUES
    (NULL, 'sla_escalated',       'SLA 超时升级',   'in_app', 'SLA 超时 L{level}：{ticket_no}', '工单 {ticket_no} 已超时 {overdue_minutes} 工作分钟（策略 {policy_code}）', 'SLA 逐级升级默认文案'),
    (NULL, 'approval_pending',    '审批闸门待办',   'in_app', '待审批：{ticket_no}',            '工单 {ticket_no} 提交审批，请在人工闸门处理', 'interrupt 审批待办'),
    (NULL, 'qc_rework',           '质检返工通知',   'in_app', '质检返工：{ticket_no}',          '工单 {ticket_no} 质检不合格，需返工', '质检双通道不合格'),
    (NULL, 'ticket_reopened',     '工单重开通知',   'in_app', '工单重开：{ticket_no}',          '工单 {ticket_no} 被重开，请重新处理', '重开提醒责任人'),
    (NULL, 'classification_low',  '低置信度预警',   'in_app', '低置信度：{ticket_no}',          '工单 {ticket_no} 分类置信度偏低，建议人工复核', 'LLM 四信号置信度预警')
ON CONFLICT DO NOTHING;

-- ---------------------------------------------------------------------------
-- 7. 演示租户通知规则：把 V2 的 SLA 两级升级 + 审批闸门迁到数据驱动
--    recipients.roles 用角色码；修复 manager → plant_manager
-- ---------------------------------------------------------------------------
INSERT INTO notification_rules
    (tenant_id, code, name, event_type, conditions, recipients, channels, template_id, priority, stop_on_match, enabled, description)
SELECT t.id, v.code, v.name, v.event_type, v.conditions::jsonb, v.recipients::jsonb,
       '["in_app"]'::jsonb,
       (SELECT id FROM notification_templates WHERE tenant_id IS NULL AND code = v.tpl),
       v.prio, v.stop, true, v.memo
FROM tenants t
CROSS JOIN (VALUES
    ('SLA-L1', 'SLA 一级超时通知主管', 'sla.escalated',
     '{"min_level":1,"max_level":1}',
     '{"roles":["supervisor"]}',                      'sla_escalated', 100, false, '一级超时通知主管'),
    ('SLA-L2', 'SLA 二级超时升级生产经理', 'sla.escalated',
     '{"min_level":2}',
     '{"roles":["supervisor","plant_manager"]}',      'sla_escalated', 90,  true, '二次超时附影响评估，升级生产经理（已修复悬空 manager）'),
    ('APPR-PENDING', '审批闸门待办通知', 'approval.pending',
     '{}',
     '{"roles":["supervisor","dispatcher"]}',         'approval_pending', 100, false, '审批申请生成时通知有审批权的角色'),
    ('QC-REWORK', '质检返工通知责任人', 'qc.rework',
     '{}',
     '{"dynamic":["assignee"]}',                      'qc_rework', 100, false, '质检不合格通知当前责任人'),
    ('REOPEN', '工单重开通知', 'ticket.reopened',
     '{}',
     '{"dynamic":["assignee"]}',                      'ticket_reopened', 100, false, '重开通知责任人')
) AS v(code, name, event_type, conditions, recipients, tpl, prio, stop, memo)
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, code) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 8. 修正 sla_escalations 种子的悬空 code：manager → plant_manager
--    （若某项已经是 plant_manager 则不受影响）
-- ---------------------------------------------------------------------------
UPDATE sla_escalations
SET notify_roles = REPLACE(notify_roles::text, '"manager"', '"plant_manager"')::jsonb
WHERE notify_roles::text LIKE '%"manager"%'
  AND notify_roles::text NOT LIKE '%"plant_manager"%';

COMMIT;

-- ============================================================================
-- 迁移后自检
-- SELECT 'required_permissions 非空', count(*) FROM state_transitions WHERE required_permissions <> '{"all":[],"any":[]}'::jsonb;  -- 期望 12
-- SELECT 'flow 权限码', count(*) FROM permissions WHERE resource='flow';  -- 期望 13
-- SELECT '通知规则', count(*) FROM notification_rules;                    -- 期望 5
-- SELECT '通知模板', count(*) FROM notification_templates WHERE tenant_id IS NULL;  -- 期望 5
-- SELECT 'plant_manager 角色', count(*) FROM roles WHERE tenant_id IS NULL AND code='plant_manager';  -- 期望 1
-- SELECT '悬空 manager 残留', count(*) FROM sla_escalations WHERE notify_roles::text LIKE '%"manager"%';  -- 期望 0
-- ============================================================================
