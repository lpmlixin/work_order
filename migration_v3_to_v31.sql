-- ============================================================================
-- 制造业智能工单系统 · V3 → V3.1 增量迁移（幂等，可重复执行）
-- 主题：补齐「AI 起草 → 人工审核 → 客服发送」闭环的对客回复记录
-- 设计纪律：
--   - AI 草稿只能写 tickets.ai_* (pending) 与内部备注(is_draft=true)；
--   - 只有人工闸门 approve/edit Decision 后，客服显式调用 publish 才能发布；
--   - 发布写入 ticket_replies（对客定稿）+ ticket_comments(visibility=customer,is_draft=false)；
--   - 幂等键 = sha256(tenant_id|ticket_no|decision|content)，重复点击不重复发送；
--   - 全程写 audit_events（append-only），证据链可回放。
-- 目标库：PostgreSQL 14+，已在 V2→V3 基础上执行
-- ============================================================================
BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 对客回复记录表
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ticket_replies (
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
CREATE INDEX IF NOT EXISTS idx_ticket_reply_ticket ON ticket_replies (tenant_id, ticket_id, sent_at DESC);
COMMENT ON TABLE ticket_replies IS '对客回复：AI 草稿经人工 approve/edit 审核后由客服显式发布，幂等+审计';
COMMENT ON COLUMN ticket_replies.content IS '定稿内容（人工审核后发布）；AI 原始草稿存 ai_draft 留痕';

-- ---------------------------------------------------------------------------
-- 2. 通知种子：模板 + 规则（回复发布 → 通知报修人）
-- ---------------------------------------------------------------------------
INSERT INTO notification_templates (tenant_id, code, name, channel, title_tmpl, body_tmpl, description)
VALUES (NULL, 'ticket_reply_published', '回复已发布通知', 'in_app',
        '工单 {ticket_no} 已有处理回复',
        '您的工单 {ticket_no} 已发布处理回复：{reply_excerpt}',
        '客服审核发布对客回复后通知报修人')
ON CONFLICT (code) WHERE tenant_id IS NULL DO NOTHING;

INSERT INTO notification_rules
    (tenant_id, code, name, event_type, conditions, recipients, channels, template_id, priority, stop_on_match, enabled, description)
SELECT t.id, 'REPLY-PUBLISHED', '回复发布通知报修人', 'ticket.reply.published',
       '{}'::jsonb,
       '{"dynamic":["creator"]}'::jsonb,
       '["in_app"]'::jsonb,
       (SELECT id FROM notification_templates WHERE code='ticket_reply_published' AND tenant_id IS NULL LIMIT 1),
       100, false, true, '客服发布对客回复后通知报修人'
FROM tenants t
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, code) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 3. 权限码：ticket:reply（发布对客回复）授予客服/主管/管理员
-- ---------------------------------------------------------------------------
INSERT INTO permissions (code, resource, action, description)
VALUES ('ticket:reply', 'ticket', 'reply', '审核后发布对客回复')
ON CONFLICT (code) DO NOTHING;

INSERT INTO role_permissions (role_id, permission_id, effect)
SELECT r.id, p.id, 'allow'
FROM roles r CROSS JOIN permissions p
WHERE r.tenant_id IS NULL AND p.code = 'ticket:reply'
  AND r.code IN ('operator','service_desk','dispatcher','supervisor','sys_admin')
ON CONFLICT DO NOTHING;

COMMIT;

-- ============================================================================
-- 迁移后自检
-- SELECT count(*) FROM ticket_replies;                                   -- 0（空表）
-- SELECT code FROM notification_rules WHERE event_type='ticket.reply.published';  -- REPLY-PUBLISHED
-- SELECT code FROM permissions WHERE code='ticket:reply';                -- ticket:reply
-- ============================================================================
