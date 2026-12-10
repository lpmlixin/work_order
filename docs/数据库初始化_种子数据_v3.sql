-- ============================================================================
-- 制造业智能工单系统 · 初始化种子数据
-- 前置：制造业智能工单系统_DDL_v2.sql 已执行成功
-- 特性：全部 INSERT 带存在性判断，可重复执行（幂等）
-- 重要：初始密码 Init@123456 仅供初始化，首次登录后必须修改
-- ============================================================================

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. 演示租户与组织（集团→工厂）
-- ---------------------------------------------------------------------------
INSERT INTO tenants (tenant_no, name, status, token_quota, llm_gateway_config)
VALUES ('DEMO', '演示工厂', 'active', 1000000, '{"gateway":"default","daily_limit":50000}'::jsonb)
ON CONFLICT (tenant_no) DO NOTHING;

INSERT INTO org_units (tenant_id, parent_id, type, name, code)
SELECT t.id, NULL, 'group', '演示集团', 'GRP'
FROM tenants t WHERE t.tenant_no = 'DEMO'
AND NOT EXISTS (SELECT 1 FROM org_units o WHERE o.tenant_id = t.id AND o.code = 'GRP');

INSERT INTO org_units (tenant_id, parent_id, type, name, code)
SELECT t.id, g.id, 'factory', '一号工厂', 'F01'
FROM tenants t
JOIN org_units g ON g.tenant_id = t.id AND g.code = 'GRP'
WHERE t.tenant_no = 'DEMO'
AND NOT EXISTS (SELECT 1 FROM org_units o WHERE o.tenant_id = t.id AND o.code = 'F01');

INSERT INTO org_units (tenant_id, parent_id, type, name, code)
SELECT t.id, f.id, 'department', '维修部', 'MAINT'
FROM tenants t
JOIN org_units f ON f.tenant_id = t.id AND f.code = 'F01'
WHERE t.tenant_no = 'DEMO'
AND NOT EXISTS (SELECT 1 FROM org_units o WHERE o.tenant_id = t.id AND o.code = 'MAINT');

-- ---------------------------------------------------------------------------
-- 2. 系统内置角色（报告 7.2 的 10 类角色，tenant_id 为 NULL 表示全局）
-- ---------------------------------------------------------------------------
INSERT INTO roles (code, name, scope, description)
SELECT v.code, v.name, 'global', v.description
FROM (VALUES
    ('operator',    '操作工/报修人',     '提交报修与现场验收'),
    ('service_desk','受理/客服',         '统一入口、初判分类与首响'),
    ('engineer',    '维修工程师',        '诊断、维修、记录根因工时备件'),
    ('dispatcher',  '班组长/调度',       '复核分类、派单、负载均衡、升级把关'),
    ('supervisor',  '主管/流程所有者',   '规则版本、例外审批、复盘'),
    ('qc',          '质检员',            '质量判定、复检、不合格品评审'),
    ('finance',     '财务',              '涉费工单、退款金额审批'),
    ('kb_admin',    '知识库管理员',      '内容审核与复用率提升'),
    ('sys_admin',   '系统/安全管理员',   '集成、权限、报表、审计、网关'),
    ('vendor',      '外包工程师',        '任务级最小授权，关闭即回收'),
    ('plant_manager','生产经理',         '二次升级对象；影响评估与排产决策')
) AS v(code, name, description)
WHERE NOT EXISTS (
    SELECT 1 FROM roles r WHERE r.tenant_id IS NULL AND r.code = v.code
);

-- ---------------------------------------------------------------------------
-- 3. 六类操作权限（查看/编辑/审批/导出/删除/报表，按资源细分）
-- ---------------------------------------------------------------------------
INSERT INTO permissions (code, resource, action, description) VALUES
    ('ticket:view',      'ticket',    'view',    '查看工单'),
    ('ticket:edit',      'ticket',    'edit',    '编辑与处理工单'),
    ('ticket:assign',    'ticket',    'assign',  '派单'),
    ('ticket:approve',   'ticket',    'approve', '审批与升级'),
    ('ticket:export',    'ticket',    'export',  '导出工单'),
    ('ticket:delete',    'ticket',    'delete',  '删除工单'),
    ('ticket:report',    'ticket',    'report',  '工单报表'),
    ('knowledge:view',   'knowledge', 'view',    '查看知识库'),
    ('knowledge:edit',   'knowledge', 'edit',    '知识审核入库'),
    ('knowledge:approve','knowledge', 'approve', '知识发布审批'),
    ('audit:view',       'audit',     'view',    '查看审计日志'),
    ('audit:export',     'audit',     'export',  '导出审计日志'),
    ('config:edit',      'config',    'edit',    '系统配置修改'),
    ('user:manage',      'user',      'manage',  '用户与权限管理'),
    ('qc:approve',       'qc',        'approve', '质量判定'),
    ('finance:approve',  'finance',   'approve', '退款金额审批'),
    ('report:export',    'report',    'export',  '全量报表导出'),
    -- V3：流程动作权限码（状态流转判定用，替代硬编码角色别名）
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
    ('flow:admin_override',     'flow', 'admin_override',     '管理员越权：可满足任意流转 any 条件'),
    ('ticket:reply',            'ticket','reply',             '审核后发布对客回复（人工闸门后的发送动作）'),
    -- 超级通配：sys_admin 专属，持有一切权限（应用层 has()/'*' 判定）
    ('*',                       '*',    '*',                  '超级通配：持有一切权限（仅 sys_admin）')
ON CONFLICT (code) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 4. 角色—权限矩阵
--    注意：数据范围（仅本人/本组/全量）由应用层按 org_unit_id 过滤，
--          RLS 启用后由 app.tenant_id + 应用策略共同收口。
-- ---------------------------------------------------------------------------
INSERT INTO role_permissions (role_id, permission_id, effect)
SELECT r.id, p.id, 'allow'
FROM roles r
CROSS JOIN (VALUES
    ('operator',     ARRAY['ticket:view','ticket:edit','ticket:reply']),
    ('service_desk', ARRAY['ticket:view','ticket:edit','ticket:reply']),
    ('engineer',     ARRAY['ticket:view','ticket:edit']),
    ('dispatcher',   ARRAY['ticket:view','ticket:edit','ticket:reply','ticket:assign','ticket:approve','ticket:report']),
    ('supervisor',   ARRAY['ticket:view','ticket:edit','ticket:reply','ticket:assign','ticket:approve','ticket:export','ticket:report']),
    ('qc',           ARRAY['ticket:view','qc:approve','ticket:report']),
    ('finance',      ARRAY['ticket:view','finance:approve','ticket:export']),
    ('kb_admin',     ARRAY['knowledge:view','knowledge:edit','knowledge:approve']),
    ('sys_admin',    ARRAY['*','ticket:view','ticket:edit','ticket:reply','ticket:assign','ticket:approve','ticket:export','ticket:report','ticket:delete','audit:view','audit:export','config:edit','user:manage','report:export','knowledge:view','knowledge:edit','knowledge:approve','qc:approve','finance:approve']),
    ('vendor',       ARRAY['ticket:view','ticket:edit'])
) AS m(rcode, perms)
JOIN permissions p ON p.code = ANY(m.perms)
WHERE r.tenant_id IS NULL AND r.code = m.rcode
ON CONFLICT DO NOTHING;

-- 4b. V3：角色—流程权限矩阵（状态流转判定；谁干哪步就有哪些 flow 码）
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
-- 5. 字段级脱敏策略（报告 7.3）
-- ---------------------------------------------------------------------------
INSERT INTO field_mask_policies (tenant_id, role_id, table_name, column_name, mask_rule, need_audit, description)
SELECT t.id, r.id, v.table_name, v.column_name, v.mask_rule::mask_rule, v.need_audit, v.description
FROM tenants t
CROSS JOIN roles r
CROSS JOIN (VALUES
    ('tickets',    'fault_phenomenon', 'mask_phone', true,  '工单正文手机号脱敏'),
    ('tickets',    'solution',         'mask_id',    true,  '方案中的证件号脱敏'),
    ('customers',  'contact_masked',   'mask_phone', true,  '客户联系方式按角色脱敏'),
    ('tickets',    'work_hours',       'full',       false, '系统/安全管理员不查看业务明文')
) AS v(table_name, column_name, mask_rule, need_audit, description)
WHERE t.tenant_no = 'DEMO'
  AND r.tenant_id IS NULL
  AND (
        (r.code IN ('operator','service_desk','qc','vendor') AND v.column_name IN ('fault_phenomenon','solution','contact_masked'))
     OR (r.code = 'finance' AND v.column_name = 'contact_masked')
     OR (r.code = 'sys_admin' AND v.column_name = 'work_hours')
      )
AND NOT EXISTS (
    SELECT 1 FROM field_mask_policies f
    WHERE f.tenant_id = t.id AND f.role_id = r.id
      AND f.table_name = v.table_name AND f.column_name = v.column_name
);

-- ---------------------------------------------------------------------------
-- 6. 演示账号（密码统一 Init@123456，首次登录必须修改）
-- ---------------------------------------------------------------------------
INSERT INTO users (tenant_id, org_unit_id, username, display_name, password_hash, mfa_enabled, status)
SELECT t.id, g.id, 'admin', '系统管理员',
       crypt('Init@123456', gen_salt('bf', 10)), true, 'active'
FROM tenants t
JOIN org_units g ON g.tenant_id = t.id AND g.code = 'GRP'
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, username) DO NOTHING;

INSERT INTO users (tenant_id, org_unit_id, username, display_name, password_hash, mfa_enabled, status)
SELECT t.id, d.id, m.uname, m.dname,
       crypt('Init@123456', gen_salt('bf', 10)), false, 'active'
FROM tenants t
JOIN org_units d ON d.tenant_id = t.id AND d.code = 'MAINT'
CROSS JOIN (VALUES
    ('manager',  '维修主管'),
    ('dispatch1','调度员'),
    ('engineer1','维修工程师'),
    ('qc1',      '质检员'),
    ('operator1','操作工')
) AS m(uname, dname)
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, username) DO NOTHING;

-- 角色绑定
INSERT INTO user_roles (tenant_id, user_id, role_id, org_unit_id)
SELECT t.id, u.id, r.id, u.org_unit_id
FROM tenants t
CROSS JOIN (VALUES
    ('admin','sys_admin'),
    ('manager','supervisor'),
    ('dispatch1','dispatcher'),
    ('engineer1','engineer'),
    ('qc1','qc'),
    ('operator1','operator')
) AS m(uname, rcode)
JOIN users u ON u.tenant_id = t.id AND u.username = m.uname
JOIN roles r ON r.tenant_id IS NULL AND r.code = m.rcode
WHERE t.tenant_no = 'DEMO'
AND NOT EXISTS (
    SELECT 1 FROM user_roles ur
    WHERE ur.tenant_id = t.id AND ur.user_id = u.id
      AND ur.role_id = r.id AND ur.revoked_at IS NULL
);

-- ---------------------------------------------------------------------------
-- 7. 工作日历与 SLA 策略（报告 2.3，样例值需业务方标定）
-- ---------------------------------------------------------------------------
INSERT INTO work_calendars (tenant_id, name, timezone, work_start, work_end, workdays, config)
SELECT t.id, '默认工作日', 'Asia/Shanghai', '08:30'::time, '17:30'::time,
       '{1,2,3,4,5}'::smallint[], '{"note":"法定节假日见 holidays 表"}'::jsonb
FROM tenants t WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, name) DO NOTHING;

INSERT INTO sla_policies
    (tenant_id, code, name, priority, ticket_type,
     response_minutes, resolve_minutes, work_hours_only, calendar_id, active)
SELECT t.id, 'SLA-P' || v.p, v.name, ('P' || v.p)::ticket_priority, '*',
       v.resp, v.res, true, c.id, true
FROM tenants t
CROSS JOIN (VALUES
    ('1', 'P1 紧急·设备停机',  120,  1440),
    ('2', 'P2 重要·降级使用',  240,  4320),
    ('3', 'P3 一般·单用户',   1440,  7200),
    ('4', 'P4 咨询',          1440, 10080)
) AS v(p, name, resp, res)
JOIN work_calendars c ON c.tenant_id = t.id AND c.name = '默认工作日'
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, code, priority, ticket_type) DO NOTHING;

-- 两级自动升级：一级通知主管，二次升级生产经理并附影响评估
-- V3：二次升级对象 manager → plant_manager（V2 的 manager 是不存在的悬空 code）
INSERT INTO sla_escalations (tenant_id, policy_id, level, trigger_minutes, notify_roles, attach_impact, action)
SELECT s.tenant_id, s.id, v.lvl, v.trig, v.roles::jsonb, v.impact, 'notify'
FROM sla_policies s
CROSS JOIN (VALUES
    (1, 30,  '["supervisor"]'::text,                    false),
    (2, 120, '["supervisor","plant_manager"]'::text,    true)
) AS v(lvl, trig, roles, impact)
WHERE s.tenant_id IN (SELECT id FROM tenants WHERE tenant_no = 'DEMO')
ON CONFLICT (policy_id, level) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 8. 默认工作流定义（supervisor 模式：Command 派活 + 静态回边）
-- ---------------------------------------------------------------------------
INSERT INTO workflow_definitions (tenant_id, code, name, version, ticket_type, definition, active)
SELECT t.id, 'default_ticket_flow', '默认工单编排', 1, '*',
    '{
      "mode": "supervisor",
      "nodes": ["chief","classifier","retriever","diagnosis","dispatcher","qc"],
      "edges": ["writer->chief","worker->chief"],
      "interrupt_nodes": ["reviewing","pending_review"],
      "checkpointer": "PostgresSaver",
      "thread_id": "ticket_no"
    }'::jsonb,
    true
FROM tenants t WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, code, version) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 9. 演示资产与客户（提交复核守卫要求关联主数据，报告 4.1「禁止自由文本」）
--    幂等：ON CONFLICT 保证重复执行不会重复插入
-- ---------------------------------------------------------------------------
INSERT INTO assets (tenant_id, asset_no, name, model, serial_no, status, location, org_unit_id)
SELECT t.id, 'ASSET-DEMO-001', '3号数控机床', 'CK6140', 'SN-CK6140-001',
       'active', '一号工厂-机加工车间', f.id
FROM tenants t
JOIN org_units f ON f.tenant_id = t.id AND f.code = 'F01'
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, asset_no) DO NOTHING;

INSERT INTO customers (tenant_id, customer_no, name, level, contract_no, sla_tier, contact_masked)
SELECT t.id, 'CUST-DEMO-001', '示范客户有限公司', 'A', 'CT-DEMO-001', 'P2', '138****0000'
FROM tenants t
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, customer_no) DO NOTHING;

-- ---------------------------------------------------------------------------
-- 10. 知识库管理员演示账号（B2 入库/检索需要 knowledge:* 权限，仅 kb_admin 角色有）
-- ---------------------------------------------------------------------------
INSERT INTO users (tenant_id, org_unit_id, username, display_name, password_hash, mfa_enabled, status)
SELECT t.id, g.id, 'kbadmin', '知识库管理员',
       crypt('Init@123456', gen_salt('bf', 10)), false, 'active'
FROM tenants t
JOIN org_units g ON g.tenant_id = t.id AND g.code = 'GRP'
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, username) DO NOTHING;

INSERT INTO user_roles (tenant_id, user_id, role_id, org_unit_id)
SELECT t.id, u.id, r.id, u.org_unit_id
FROM tenants t
JOIN users u ON u.tenant_id = t.id AND u.username = 'kbadmin'
JOIN roles r ON r.tenant_id IS NULL AND r.code = 'kb_admin'
WHERE t.tenant_no = 'DEMO'
AND NOT EXISTS (
    SELECT 1 FROM user_roles ur
    WHERE ur.tenant_id = t.id AND ur.user_id = u.id
      AND ur.role_id = r.id AND ur.revoked_at IS NULL
);

-- ---------------------------------------------------------------------------
-- 11. V3 通用通知规则（什么问题通知谁，前端可维护）
--     系统内置模板 + 演示租户路由规则
-- ---------------------------------------------------------------------------
INSERT INTO notification_templates (tenant_id, code, name, channel, title_tmpl, body_tmpl, description) VALUES
    (NULL, 'sla_escalated',       'SLA 超时升级',   'in_app', 'SLA 超时 L{level}：{ticket_no}', '工单 {ticket_no} 已超时 {overdue_minutes} 工作分钟（策略 {policy_code}）', 'SLA 逐级升级默认文案'),
    (NULL, 'approval_pending',    '审批闸门待办',   'in_app', '待审批：{ticket_no}',            '工单 {ticket_no} 提交审批，请在人工闸门处理', 'interrupt 审批待办'),
    (NULL, 'qc_rework',           '质检返工通知',   'in_app', '质检返工：{ticket_no}',          '工单 {ticket_no} 质检不合格，需返工', '质检双通道不合格'),
    (NULL, 'ticket_reopened',     '工单重开通知',   'in_app', '工单重开：{ticket_no}',          '工单 {ticket_no} 被重开，请重新处理', '重开提醒责任人'),
    (NULL, 'classification_low',  '低置信度预警',   'in_app', '低置信度：{ticket_no}',          '工单 {ticket_no} 分类置信度偏低，建议人工复核', 'LLM 四信号置信度预警'),
    (NULL, 'ticket_reply_published', '回复已发布通知', 'in_app', '工单 {ticket_no} 已有处理回复', '您的工单 {ticket_no} 已发布处理回复：{reply_excerpt}', '客服审核发布对客回复后通知报修人'),
    (NULL, 'ticket_assigned', '派单通知', 'in_app', '新派单：{ticket_no}', '工单 {ticket_no} 已派给您，请及时处理', '派单后通知责任人本人'),
    (NULL, 'review_pending', '待复核通知', 'in_app', '待复核：{ticket_no}', '工单 {ticket_no} 已提交复核，请及时审核（通过派单或退回补录）', '提交复核后通知有复核权限的角色')
ON CONFLICT DO NOTHING;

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
     '{"roles":["supervisor","plant_manager"]}',      'sla_escalated', 90,  true, '二次超时附影响评估，升级生产经理'),
    ('APPR-PENDING', '审批闸门待办通知', 'approval.pending',
     '{}',
     '{"roles":["supervisor","dispatcher"]}',         'approval_pending', 100, false, '审批申请生成时通知有审批权的角色'),
    ('QC-REWORK', '质检返工通知责任人', 'qc.rework',
     '{}',
     '{"dynamic":["assignee"]}',                      'qc_rework', 100, false, '质检不合格通知当前责任人'),
    ('REOPEN', '工单重开通知', 'ticket.reopened',
     '{}',
     '{"dynamic":["assignee"]}',                      'ticket_reopened', 100, false, '重开通知责任人'),
    ('REPLY-PUBLISHED', '回复发布通知报修人', 'ticket.reply.published',
     '{}',
     '{"dynamic":["creator"]}',                       'ticket_reply_published', 100, false, '客服发布对客回复后通知报修人',
    ('ASSIGN-NOTIFY', '派单通知责任人', 'ticket.assigned',
     '{}',
     '{"dynamic":["assignee"]}',                      'ticket_assigned', 100, false, '派单落库后通知责任人本人'),
    ('REVIEW-PENDING', '待复核通知审核人', 'review.pending',
     '{}',
     '{"roles":["supervisor","dispatcher","service_desk","sys_admin"]}', 'review_pending', 100, false, '提交复核后通知有复核权限的角色（含系统管理员）')
) AS v(code, name, event_type, conditions, recipients, tpl, prio, stop, memo)
WHERE t.tenant_no = 'DEMO'
ON CONFLICT (tenant_id, code) DO NOTHING;

COMMIT;

-- ============================================================================
-- 初始化后自检（手工执行）
-- SELECT 'tenants' t, count(*) FROM tenants
-- UNION ALL SELECT 'org_units', count(*) FROM org_units
-- UNION ALL SELECT 'roles', count(*) FROM roles
-- UNION ALL SELECT 'permissions', count(*) FROM permissions
-- UNION ALL SELECT 'role_permissions', count(*) FROM role_permissions
-- UNION ALL SELECT 'users', count(*) FROM users
-- UNION ALL SELECT 'user_roles', count(*) FROM user_roles
-- UNION ALL SELECT 'sla_policies', count(*) FROM sla_policies
-- UNION ALL SELECT 'sla_escalations', count(*) FROM sla_escalations
-- UNION ALL SELECT 'workflow_definitions', count(*) FROM workflow_definitions
-- UNION ALL SELECT 'assets', count(*) FROM assets
-- UNION ALL SELECT 'customers', count(*) FROM customers
-- UNION ALL SELECT 'notification_templates', count(*) FROM notification_templates
-- UNION ALL SELECT 'notification_rules', count(*) FROM notification_rules;
-- 预期：1 / 3 / 11 / 30 / 53 / 6 / 6 / 4 / 8 / 1 / 1 / 1 / 5 / 5
-- 说明：roles 10→11(+plant_manager)；permissions 17→30(+13 flow码)；
--       role_permissions 33→53(+20 flow授权)；通知模板 5、通知规则 5。
-- ============================================================================
