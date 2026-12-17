# honey-os Harness 只读审计报告

- 审计时间：2026-12-17（Asia/Shanghai）
- 审计范围：honey-os 仓库真实状态、分支 `trae/agent-81af85716b7ddfbe` 的 Harness 改动、`docs/honeyos/HARNESS_PROGRESS.md` 记录一致性、H0–S8 阶段进度
- 审计方式：只读。未修改仓库代码，未提交、未推送、未合并。全部写操作仅发生在 `/tmp` 临时副本
- 审计对象 HEAD：`65453c1c464e8ea74093df064e05a9b1dc5468e2`（main == 团队分支基点）

## 1. 结论摘要

1. **仓库当前没有可运行的 Harness 集成**。main 与远端 8 个分支中，`honeyos/harness/` 只存在于 `trae/agent-81af85716b7ddfbe`，且该包没有被任何 `honeyos/runtime|gateway|scheduler|tools|agent` 代码 import，普通聊天路径零改动。
2. **团队分支是纯新增（17 个新文件 + 1 个附件），与现有源码没有文字级冲突**；唯一确定的冲突点是它把用户附件 `.attachments/...Harness_Unified_Plan....md` 提交进了仓库，与工作区中同路径的未跟踪附件文件会冲突。
3. **用户转述的"最新实际进度"在本仓库任何远端 ref 上都不存在**：`fd4fa83e` 不存在、H1-14 不存在、DSH worker/宿主 runner 接线不存在、`H1 冻结清单`文件不存在。这些证据目前只存在于另一个环境（本地 worktree），本审计无法核验，也无法判断与团队分支的文件级重叠。
4. **`HARNESS_PROGRESS.md` 与代码大体自洽（新模块确实存在，45 个 fake 测试全通过），但存在计数不一致、门禁顺序违规与"已在 runtime 生效"的过度表述**。
5. **在 fake 前提下发现 5 个可复现缺陷**（跨 owner 幂等泄漏、子任务 lane/purpose 与签名 token 脱钩、崩溃重启后 Honey lane 永久阻塞、同内容 artifact 跨 owner 索引覆盖、provider 异常不留收据），均未被现有测试覆盖。
6. **建议：保留分支、暂不合入**；作为"契约与 fake 门禁参考实现"保留，先取回 `fd4fa83e` 做文件级对照，再决定是 rebase 复用还是仅保留审计结论。

## 2. 仓库真实状态

| 项目 | 实际情况 |
|---|---|
| 工作区路径 | `/workspace/honey-os-b1wpon0f` |
| 当前分支 | `trae/agent-9c142ef55a462734`（非 `trae/agent-81af85716b7ddfbe`） |
| HEAD | `65453c1` "docs: align email guide screenshots"（2026-08-24, nicole） |
| 本地分支 | `main`、`trae/agent-9c142ef55a462734`，两者都指向 `65453c1` |
| 克隆形态 | **浅克隆**（`.git/shallow` 只含 `65453c1`），历史被压缩为单条可读提交 |
| worktree | 仅 `/workspace/honey-os-b1wpon0f` 一个，无额外 worktree |
| 未提交修改 | 仅 `?? .attachments/`（用户上传附件），无代码改动、无暂存内容 |
| 远端 | `origin = github.com/yuhanzhou41-sudo/honey-os.git` |
| `fd4fa83e` | **不存在**（`git cat-file` 失败；对全部 9 个远端 head 做 `fetch --depth=300` 后 `git log --all` 也检索不到） |
| 其它远端分支 | `codex/story-character-session-fix`、`feat/imessage-local-life-demo`、`feat/s4-5-user-understanding-graph`、`feat/story-mode-pm-test-20260825`、`feature/chat-message-batching`、`review/1b3caa6e-test-fixes`、`trae/agent-910566df7ca9759a`、`trae/agent-81af85716b7ddfbe` |

远端 `trae/agent-81af85716b7ddfbe` = `b3d4c043`，比 main 多两条提交，提交信息都是 `feat: update workspace`：

- `74766e2`：新增 `honeyos/harness/*`(16 个模块) + 4 个测试模块 + `docs/honeyos/HARNESS_PROGRESS.md` + 附件计划文档
- `b3d4c04`：`adapter.py` 增加 `probe_dsh()`/`DshCapabilities`（+62 行）、进度台账 +28 行、H1 测试 +1

即：团队改动**已经推到远端分支**，与"此前均未提交"的表述不符（内容一致，但已提交并 push，工作区不再有未跟踪实现）。

## 3. 团队分支内容与既有代码的关系

差异面（`git diff --name-status 65453c1 origin/trae/agent-81af85716b7ddfbe`）**全部是 `A`（新增）**，合计 22 文件 / 6542 行，删除 0 行。

### 3.1 独立新增（无冲突）

- `honeyos/harness/{contracts,identity,accounting,checkpoints,events,session,adapter,runtime,policy,settings,store,catalog,messages,autonomy,fakes,__init__}.py`
- `tests/honeyos/test_harness_h1.py`、`test_harness_h2_catalog.py`、`test_harness_s6_autonomy.py`、`test_harness_s7_messages.py`
- `docs/honeyos/HARNESS_PROGRESS.md`

`frontend/`、`honeyos/runtime/`、`honeyos/gateway/`、`honeyos/scheduler/`、`honeyos/tools/`、`pyproject.toml`、`uv.lock` **零改动**。包发现规则 `include = ["honeyos", "honeyos.*"]` 会自动收编新包，不需要改打包配置。

### 3.2 复用（正确，非重复造轮子）

- `honeyos/tools/permission_policy.py` 的 `Effect / RiskTier / decide_effect` 被 `honeyos/harness/policy.py:15` 直接引用，未重写权限语义。
- `honeyos/core/constants.py::get_honeyos_home` 作为状态根（`honeyos/harness/store.py:30-33`），状态落在 `<HONEYOS_HOME>/harness`，不触碰 live release / 记忆库。

### 3.3 概念重复（不冲突，但会在接线时形成"第二套权威"）

| Harness 新增 | 既有实现 | 风险 |
|---|---|---|
| `harness/accounting.py` 的 `BudgetBook` / `ReceiptLedger` | `honeyos/agent/credits_tracker.py`（真实 credits 头解析）、`honeyos/agent/account_usage.py`、`honeyos/tools/budget_config.py` | 两套"预算"概念：前者是 lane token 上限，后者是真实余额/工具结果字符预算；目前未打通，接线时需明确谁是权威 |
| `harness/autonomy.py` 的 `GoalStore/Goal/GoalState` | `honeyos/runtime/goals.py`（会话目标 Ralph loop）、`honeyos/companion/topic_pool.py`、`topic_scout.py`、`activity.py` | "goal" 命名与存储重叠，S6 目标生命周期若不接 topic pool/scheduler，会形成第二套目标库 |
| `harness/messages.py` 的 `MessageInbox` | `honeyos/gateway/*` 会话与消息持久化 | 见 §6.7：把消息正文再存一份，与计划 §7 "原文只保存一次、不建第二聊天历史" 直接冲突 |
| `harness/store.py` 的 JSON/JSONL 状态 | `SessionDB`（`state_meta`）等既有持久化 | 第三套状态存储，重启一致性需另行验证 |

### 3.4 确定的冲突点

1. **`.attachments/file_aqsz7anvr78cth-1e3122ef/file_aqsz7anvr78cth_HoneyOS_S6-S8_Harness_Unified_Plan_v1.0_2026-12-13.md`**
   该文件被提交进仓库，但 `git status` 显示工作区同路径已是用户上传的未跟踪文件。合入任何含该附件的环境时，Git 会报 `untracked working tree file would be overwritten`。同时它也不应作为产品文档进入版本库（应在 `docs/honeyos/` 且与附件分离）。
2. **未来同路径冲突（高风险、当前不可验证）**：用户描述的"最新进度"（H1-14、DSH worker、宿主 runner 接线）必然也位于 `honeyos/harness/`。如果那套实现同样新增 `honeyos/harness/runtime.py` 等文件，与本分支是**同名文件双实现**，合并时无法自动合并，只能人工择一。

## 4. `HARNESS_PROGRESS.md` 与代码的一致性

自洽部分（已核验）：

- 台账列出的 16 个模块全部存在，职责描述与代码一致（identity/accounting/checkpoints/events/session/runtime/policy/settings/catalog/messages/autonomy/fakes）。
- `DshHarnessAdapter` 确为 fail-closed 占位：`honeyos/harness/adapter.py:298-340`，未传 `allow=True` 或缺 SDK 即抛 `HarnessUnavailable`。
- 固定版本常量与台账一致：`adapter.py:223-225`（`0.3.0rc2` / `dsh-v0.3.0-rc.2` / `3c8592f...`）。
- `probe_dsh()` 确实只读探测、不启动 runtime（`adapter.py:379-396`）。
- 测试实测：`pytest tests/honeyos/test_harness_*.py` → **45 passed in 0.99s**（20 + 9 + 10 + 6）。

不一致 / 过度表述：

| 台账表述 | 实际 |
|---|---|
| H1 "19 项"、S7 "7 项"、S6 "9 项"（合计 44） | 实际 20 / 6 / 10（合计 45）；同一文件 H0 段又写"H1 测试 20 项"，自相矛盾 |
| H1 `policy.py`："无交互审批的自主/后台工作遇到 CONSENT 级效果一律拒绝" | 该 gate **只在 `FakeToolExecutor` 内调用**（`fakes.py:103-110`）。真实路径 `runtime._tool_step`（`runtime.py:682-696`）直接调用注入的 `ToolExecutor`，**没有** effect gate。测试 `test_permission_boundary_blocks_unattended_external_write` 证明的是 fake 的行为，不是 runtime 的行为 |
| "H1 PASS（fake gate）" 与 "H0 BLOCKED" 并存 | 计划 §4 明确 "H0 完成才开始后续接线"、Gate H0 全部是阻断项；台账在阻断 Gate 之上直接宣布 H1 PASS，违反计划门禁顺序 |
| 顶部"交接前状态核对：H0 MISSING；H1 MISSING" 与后文 "H0 BLOCKED（已隔离安装并启动）" | 两轮记录混排，未标注时间/序号，读者无法判断哪条是当前状态 |
| "S5 相关基础设施 PARTIAL/REUSED" | main 中不存在 S5 的 `ActionContext`/admission/事前 enforcement（全仓 `ActionContext` 检索为 0 命中），只有通用 `permission_policy.py`。称"PARTIAL"缺少依据 |

台账**没有**记录的部分：本次审计发现的 5 个缺陷、`.attachments` 误提交、测试仅依赖 pytest 即可运行（说明未与真实应用栈发生任何接触）。

## 5. 阶段进度图

| 阶段 | 状态 | 证据 | 说明 |
|---|---|---|---|
| **H0.1 上游定点核对** | PARTIAL | `adapter.py:216-225` 常量；台账记录 tag/commit/wheel sha256 | 代码只固定了版本字符串，**没有**依赖锁/哈希校验入口（`pyproject.toml`、`uv.lock` 未改）；`/tmp/h0` 安装证据不在仓库内，NOT_VERIFIED |
| **H0.2 隔离安装与最小 fake 验证** | NOT_VERIFIED / 仓库内 MISSING | 仓库无 `dsh` 安装产物、无 sdk-minimal dump、无隔离 home 证据 | 只有台账文字；`build_isolated_env()`（`adapter.py:253-282`）存在但无调用方 |
| **Gate H0** | BLOCKED | 台账三项阻断：无凭据、无 Codex transport、SDK 无 pause/cancel | 与计划要求一致地标为阻断，Dsh 适配器保持不可用（正确） |
| **H1-01 身份** | 部分（有缺陷） | `identity.py` HMAC 签名、子 token 收缩、action token；测试 2 项 | 缺陷①跨 owner 幂等泄漏、②子任务 lane/purpose 与 token 脱钩 |
| **H1-02 模型/工具回执** | 部分 | `runtime._model_step/_tool_step` 写 receipt；`ToolStatus.UNKNOWN` 对账流程 | 缺陷⑤provider 异常不留收据；无真实 provider 桥，token 计量未对接真实 usage |
| **H1-03 会话隔离/压缩/外置** | 部分 | `session.py` 压缩保留 message_refs、大结果外置；测试 4 项 | 缺陷④同内容 artifact 跨 owner 覆盖；`messages.py` 重复保存正文 |
| **H1-04 checkpoint/恢复** | 部分 | `checkpoints.py` + `runtime.resume()` 恢复前校验 | 缺陷③崩溃后 RUNNING 任务成为孤儿，永久占满 Honey 并发 1；无启动扫描/回收 |
| **H1-05 预算与审计** | 部分 | `BudgetBook` 按 lane、worst-case 预留、幂等键 | 缺陷⑥`_reserved()` 忽略 owner；lane 额度是自拟数字（`settings.py:70-77`、`runtime.py:241-243`），违反计划 §12"不自拟新额度" |
| **Gate H1** | fake-only PASS / 真实链路 BLOCKED | 45 tests passed（本机复跑） | 未验证：真实 provider 桥、真实 DSH、pause 语义、旧聊天/Study 回归（本环境无法跑全量） |
| **H2 基础（目录/批准/撤权）** | 部分 | `catalog.py`：stable ID 去重、版本指纹批准、撤权、scope 校验；9 tests | 无真实安装、无 checksum 校验（只校验格式）、无 MCP/DSH 适配、无隔离沙箱 |
| **H2-04/H2-05 隔离 Skill / patch** | 缺失 | 无相关代码 | 台账已承认未完成 |
| **S6 自主目标** | 部分 | `autonomy.py` GoalState 全生命周期、候选程序化过滤、经历分类；10 tests | 未接 Scheduler/Topic Pool/Longing/日记/记忆整理；无静默时段；无 UI |
| **S7 自然中断** | 部分 | `messages.py` saved/presented/deferred/replied、批量呈现、终态一次提醒；6 tests | 未接 Gateway 入站、无 SSE/UI、无"立即联系"实际中断逻辑；正文二次存储 |
| **S8-U 用户理解** | 缺失 / NOT_VERIFIED | main 中无 understanding v2 producer/injection 或开关（检索仅命中无关文件） | 台账标 NOT_VERIFIED，未宣称启用（正确） |
| **S8-H/UI** | 未开始 | `frontend/` 零 diff | 无 Workspace 双分区、无工具箱 UI、无预算暂停提示 |
| **联合 Gate G1–G10** | 未开始 | — | 只有单元/fake 级证据 |

一句话：**当前是"可运行于 fake 的契约骨架 + 45 个单测"，不是可交付的 Harness 功能**；任何"接入 S5/生产启用"的说法在本仓库都没有证据。

## 6. 缺陷清单（可复现）

复现脚本在 `/tmp/repro_harness.py`、`/tmp/repro2.py`（仓库外），运行环境为 `/tmp/hyau-wt`（分支 worktree 副本）+ 仅安装 pytest 的 venv。

### 6.1 跨 owner 幂等键泄漏（P0，安全/数据）

`create_task()` 先按 `idempotency_key` 全库查重（`runtime.py:274-276`、`336-340`），命中即原样返回，**不校验 owner/lane/purpose**。

```
user  task : task_3d71...  owner=user   lane=user
honey task : task_3d71...  owner=user   lane=user   # 用同一 idempotency_key 创建 Honey 任务
CROSS-OWNER LEAK: True
```

后果：Honey/Shared 调用方可以拿到并驱动 User 的任务记录；反向亦成立，直接破坏计划 §3"DSH 不能替代 HoneyOS owner"与 Gate H1"跨主体验证 0 执行"。
建议：幂等键作用域改为 `(owner, lane, idempotency_key)`，命中后校验 envelope 一致，不一致抛错。

### 6.2 子任务 lane/purpose 与签名 token 脱钩（P0，权限/计费）

`create_task()` 的 child 分支用 `derive_child()` 继承父 token 的 lane/purpose（`runtime.py:286-292`），但 envelope 用的是调用方传入的 `lane/purpose`（`runtime.py:313`、`317`）。

```
envelope lane: honey | token lane: user
envelope purpose: honey_autonomy | token purpose: user_work
```

后果：USER 任务的子任务可声明 `lane=HONEY` → 绕过 Honey 并发 1 的准入、把消耗记到 Honey 账本，而签名身份仍是 USER；Shared 双同意也可用同样方式规避。现有测试 `test_child_task_cannot_escalate_scope_or_budget` 只覆盖 owner/capability/budget，未覆盖 lane/purpose。
建议：child 的 lane/purpose 必须取自 `derive_child` 返回值，调用方传入不同值即拒绝。

### 6.3 崩溃重启后 Honey lane 永久阻塞（P1，可用性）

`_admit()` 统计磁盘上所有 `state == RUNNING` 的 Honey 任务（`runtime.py:360-373`，`list_tasks` 从磁盘加载 `342-346`），但启动时没有把"上次进程遗留的 RUNNING"降级为 PAUSED/NEEDS_RECHECK。

```
t1 state before crash: running
second Honey task admitted: False -> Honey lane already has an active task
ORPHANED RUNNING TASKS: [(task_8842..., 'running'), (task_8a14..., 'pending')]
```

后果：WSL/Launcher 重启（计划 H1-04 明确要求覆盖）后 Honey 自主活动永久停摆，只能人工 cancel。
建议：`__init__`/`list_tasks` 时做一次 reconcile：无存活 adapter 的 RUNNING → PAUSED + `pause_reason="recovered after restart"`，并写事件。

### 6.4 同内容 artifact 跨 owner 覆盖索引（P1，隔离）

`ArtifactStore.put()` 用内容哈希当 ref（`session.py:119`），并以 ref 为 key 覆写索引（`session.py:124-135`），**不含 owner/task 维度**。

```
refs equal: True | index owner: honey
user re-read after honey write: DENIED -> artifact belongs to another owner
```

后果：User 与 Honey 产出相同内容时，先写者失去自己的 artifact（拒绝读取），或反之形成越权读写窗口；`shared_with`、`revoked scope` 也随之被覆盖。现有 `test_artifact_access_is_owner_scoped` 用了不同内容，测不出来。
建议：ref 改为 `art_<owner-hash>_<content-hash>`，或索引 key 用 `(owner, task_id, content_hash)`。

### 6.5 provider 异常不留收据（P1，成本审计）

`_model_step` 捕获 provider 异常后 `release` 并 `_fail` 返回（`runtime.py:603-606`），receipt 在其后才追加（`608`），异常路径永远没有收据。

```
step: failed model gateway error: RuntimeError
provider calls attempted: 1 | receipts: 0
```

后果：真实付费请求失败（超时/5xx/流中断）仍可能计费，但账本记 0，与计划 §3"未知结果不记零"、H1-05"含每次 fallback/子代理调用计数"冲突。
建议：异常路径也写 `ToolStatus.UNKNOWN` 收据并标记 `needs_reconcile`，而不是静默丢弃。

### 6.6 预算 owner 过滤失效（P2）

`BudgetBook._reserved(lane, owner=...)` 完全忽略 `owner`（`accounting.py:298-306`）：`spent()` 按 owner 过滤、`_reserved()` 不过滤，两者口径不一致。当前 runtime 调用未传 owner，所以尚未触发；一旦按 owner 分配额度就会串账。

### 6.7 消息正文二次存储（P2，与计划冲突）

`MessageInbox.save()` 把完整 `text` 写入 `<HONEYOS_HOME>/harness/messages/<task>.json`（`messages.py:115-123`）。计划 §7 S7-01 要求"原文只保存一次，不建第二聊天历史"，这里等于在 Gateway 之外再存一份，且没有脱敏/保留期策略。

### 6.8 终态可被 cancel 覆写（P2，审计完整性）

`cancel()` 没有终态保护（`runtime.py:496-508`）：已完成任务再次 cancel 会把状态改成 `canceled`、并在检查点写 `terminal`。

```
state after complete: completed
state after cancel(completed): canceled
```

### 6.9 开关未被强制执行（P2）

`settings.harness_enabled()`/`dsh_enabled()` 只有测试引用，没有任何运行时代码检查（全仓 grep 仅 `settings.py` 定义 + 测试断言）。"默认全关"目前只是约定，`HarnessRuntime` 构造后即可创建任务；计划要求的"新增入口默认禁用/独立 fail-closed"没有落实。

## 7. 风险与建议

### 7.1 与"既有开发进程"的重叠判断

- **可以确定的**：以本仓库远端为准，既有开发（main 及其余 7 个分支）**没有任何 Harness/DSH/S5 事前控制代码**，团队分支的 22 个文件全部是新增，不存在文本冲突。它也没有改动普通聊天、Gateway、Scheduler、前端、依赖锁，因此"不打扰既有进程"这一点当前成立。
- **无法确定的**：`fd4fa83e`、H1-14、DSH worker、宿主 runner 接线、H1 冻结清单都不在远端，只在另一处工作区。若那套实现也创建 `honeyos/harness/*`，则与团队分支是**同名文件双实现**，合入必然手工择一。这不是文字冲突，而是"两个并行 Harness 版本"的结构性冲突。
- **已量化的冲突**：`.attachments/...md` 同路径未跟踪文件（见 §3.4）。

### 7.2 合入路径建议（按推荐顺序）

1. **保留分支，暂不合入**（推荐）。分支是纯新增、默认不启用、不改变任何现有行为，保留成本低；作为"契约 + fake 门禁参考实现"有价值。
2. **先取回另一条线的证据再决策**：让对应环境提供 `fd4fa83e` 的 commit（或 `git diff 65453c1..<their-head>`），对 `honeyos/harness/` 做文件级对照。只有在确认没有同名双实现后，才考虑合入。
3. 若最终要合入，必须先做的清理（不改业务逻辑）：
   - 从提交历史移除 `.attachments/` 计划文档，计划文本改放 `docs/honeyos/`；
   - 把两条 `feat: update workspace` 拆成可追溯的提交（H0 probe / H1 契约 / H1 runtime / H2 catalog / S6 / S7）；
   - 台账改为严格追加式，标注轮次时间，删除"当前状态"混排。
4. **不要以"合并分支"的方式推进接线**：接线需要改 `honeyos/gateway`、`honeyos/scheduler`、`honeyos/tools` 与真实 model router，属于跨层改动，应由持有既有 Harness 主线的开发角色在其 worktree 中做，团队这边只提供契约与测试。

### 7.3 最安全的下一步

1. **先修复 §6.1/§6.2（P0）并补 4 个定向测试**（跨 owner 幂等、child lane 提升、崩溃重启回收、同内容 artifact 归属）。这四项都是纯函数级、可 fake 验证、不依赖任何外部资源。
2. **把 effect gate 从 fake 上移到 runtime**：在 `_tool_step` 里对 `action.capability` + 工具参数调用 `gate_tool_effect()`，让"无人值守拒绝 CONSENT"成为 runtime 的不变量，而不是 fake 的属性；同时补一条用"裸 executor"（不带内建 gate）的测试。
3. **把"已在真实链路生效"的说法全部降级**：在 `HARNESS_PROGRESS.md` 明确写"未接线、无真实 provider、无真实 DSH"，避免上层据此认为 H1 已交付。
4. **暂停 H0 真实化**：在用户给出 `DEEPSEEK_API_KEY` 或确认改用 HoneyOS provider 桥之前，`DshHarnessAdapter` 保持不可用是正确选择；不要为了"能跑"而切到 DeepSeek 官方账户（违反计划 §2.1）。
5. **不要在本环境尝试全量回归**：见 §8，依赖解析被索引元数据阻断，`uv sync --locked` 与前端 `pnpm` 均未能执行。

## 8. 未验证项与审计边界

| 项目 | 原因 |
|---|---|
| 全量 pytest（1929+ 用例基线） | `uv sync --locked --extra honeyos --extra mcp` 无法解析：镜像索引缺少上传时间，`exclude-newer` 把所有版本过滤掉（`certifi==2026.5.20 has no publish time`）。已实测：harness 4 个模块可用仅装 pytest 的环境跑通，既有模块（如 `test_branding.py`）因缺 `yaml` 等运行时依赖无法收集 |
| 前端 `pnpm test` / `typecheck` | 未安装 pnpm 依赖；且分支对 `frontend/` 零改动，风险面为 0 |
| DSH 真实安装、Codex transport、pause 语义 | 仓库内无安装产物；`/tmp/h0` 证据不在版本库，属台账自述，本次未复现 |
| `fd4fa83e`、H1-14、DSH worker、宿主 runner 接线、H1 冻结清单 | 全部远端 ref 检索不到，仅存在于另一环境 |
| S5 事前控制 / Enforcement / Credits | main 中无对应实现，无法"接入"；生产启用状态不在本仓库可观测范围 |
| 真实模型调用与费用 | 本次审计 0 次真实调用，全部 fake |

审计未写入仓库任何文件、未 commit、未 push；工作区仍只有用户上传的 `?? .attachments/`。
