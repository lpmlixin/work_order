# V3 改造报告：RBAC 数据驱动 + 通用通知 + 读时脱敏

日期：2026-12-01　基线：B5（tag fef7323）　评测：30/30 PASS + B1/B2/B4/B5 全量回归通过

## 一、问题起点

Boss 提出三点：① roles 表的 code 应能在前端自定义；② 升级通知应有地方配置「什么问题通知谁」；③ 审视数据库设计是否要改。

诊断结论：
- `roles` 表结构本身已支持自定义（`tenant_id` NULL=内置 / 非空=租户自定义，双唯一索引），**但代码层 `load_identity` 写死 `r.tenant_id IS NULL`，前端建的角色登录拿不到**。
- 状态流转 `state_transitions.required_role` 存抽象别名（agent/supervisor/customer/qc/system），靠 `transitions.py` 的 `ROLE_ALIASES` 硬编码翻译——新增角色永远进不去。
- 通知只有 `sla_escalations.notify_roles`（SLA 专用），且种子二级含悬空 `manager` code（roles 表无此角色）。
- 脱敏是「有策略才脱敏」——新角色没配策略即看明文，是安全漏洞。

## 二、方案决策（与 Boss 确认）

| 决策点 | 选择 | 理由 |
|---|---|---|
| 通知规则 | B 档：通用 `notification_rules` 表 | 覆盖所有事件，SLA 只是其一；前端可视化配「什么问题通知谁」 |
| 流转授权 | 权限码（非能力标签） | 复用已有 permissions 体系，不搞双轨；`flow:*` 码语义贴近业务动作 |
| 授权机制数量 | 1 内核 + 3 判定点 | 接口层/流转层/脱敏层共用权限码内核，非三套独立体系 |
| 脱敏 | A 档：默认全脱敏、白名单放行 | 安全默认；`mask_rule='none'` 显式放行 |

## 三、改造清单

### 数据库（DDL_v3 + migration_v2_to_v3.sql + 种子_v3）
1. `state_transitions` 增 `required_permissions JSONB`（CHECK 形状约束），12 条流转回填权限码；`required_role` 保留兼容。
2. 新增 13 个 `flow:*` 权限码；新增 `plant_manager` 内置角色；角色—流程权限矩阵 32 条授权。
3. 新建 `notification_templates`（系统内置 5 条模板）+ `notification_rules`（演示租户 5 条规则）。
4. 修复悬空 `manager` → `plant_manager`（迁移 UPDATE 4 条 + 种子改写）。
5. `gen_models.py` 修复 DEFAULT 表达式含双引号的语法 bug（改用 `repr()`），ORM 从 47 → 49 表。

### 代码
- `security.py::load_identity`：放开租户角色过滤（`(r.tenant_id IS NULL OR r.tenant_id = :tid)`）。
- `transitions.py`：`check_role(rule, roles, permissions=None)` 优先走权限码（`all` 全满足 **或** `any` 满足其一，OR 关系）；`permissions=None` 回退旧别名逻辑。`flow:admin_override` 为越权通道。
- `timeline.py::get_progress`：下一步可流转判定同步改权限码。
- `masking.py`（新）：`SENSITIVE_FIELDS` 默认 PII 正则脱敏（复用 B2 `textutil.mask`），`none` 放行 / `full` 整段隐藏；无策略记录默认脱敏。
- `notification.py`（新）：`dispatch_event` 事件→匹配规则→解析收件人（roles/users/dynamic）→模板渲染→投递 + 审计；`stop_on_match` 分级路由。
- `sla.py`：升级改走 `dispatch_event`（`notify_use_rules` 开关），无规则匹配时兜底 V2 直发；加固角色租户隔离。
- `api/tickets.py`：详情/列表读时脱敏；流转/进度传 permissions。

### 接口
- `/api/rbac/*`：角色 CRUD（内置禁改 code/name、删角色查引用防悬空）、权限整组替换、用户授权/回收。
- `/api/notifications/admin/*`：规则 CRUD、模板 CRUD、`preview` 试算（不落库）。

### 开关（灰度可切回）
- `FLOW_PERMISSIONS_ENABLED=true` / `MASK_READ_ENABLED=true` / `NOTIFY_USE_RULES=true`

## 四、关键设计决策记录

1. **all 与 any 是 OR 关系**：最初实现成 AND，导致 `flow:admin_override` 越权码不生效（评测 28/30 暴露）。修正为：all 全满足即放行，否则 any 满足其一也放行。真实 RBAC 语义——超级权限/二选一审批应能替代主权限。
2. **删角色防悬空**：`delete_role` 检查 `user_roles` 和 `notification_rules.recipients.roles` 引用，有引用返回 409——直接针对 V2 `manager` 教训。
3. **脱敏修复点**：V2 是「无策略=明文」，改为「无策略=默认脱敏」，只有显式 `none` 放行。API 详情/列表统一走 `mask_ticket_dict`。
4. **通知绝不静默丢**：SLA 走规则表时若 `matched=0`（规则被误删），回退 V2 直发 recipients。

## 五、评测结果

| 评测 | 结果 |
|---|---|
| `eval_v3.py`（V3 专项） | **30/30 PASS** |
| `eval_b5.py` | 20/20 PASS |
| `eval_b4.py` | 12/12 PASS |
| `eval_b2.py` | PASS（Recall@5 100%，拒答 100%，PII 0） |
| `smoke_b3.py` | 图闭环 + interrupt + checkpoint 回放 PASS |

V3 专项覆盖：权限码允许/拒绝/越权/兼容回退、租户自定义角色可加载与清理、条件匹配器、收件人解析（含悬空 manager 验证）、plant_manager 存在与 SLA-L2 规则、preview 试算、PII 正则脱敏、白名单/全隐藏/默认兜底、RBAC 接口鉴权。

## 六、已知边界

- `permissions` 表的 `deny` effect 未在应用层实现（DDL 注释已注明「deny 优先须应用层显式实现」），当前只用 allow。
- 通知渠道目前只落 `in_app` 记录，IM/短信/邮件为预留（channels 已支持数组，投递执行器未接）。
- 能力标签方案未采用（避免与权限码双轨），若未来有多角色复合场景再评估。
- 前端页面尚未开发（Boss 既定：全部后端与智能体完成后再做前端）。本批已备好前端所需的 RBAC/通知规则接口。
