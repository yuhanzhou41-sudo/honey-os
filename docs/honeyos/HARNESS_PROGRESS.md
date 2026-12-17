# HoneyOS S6–S8 + Harness 统一计划进度台账

- 计划来源：`HoneyOS_S6-S8_Harness_Unified_Plan_v1.0_2026-12-13.md`
- 记录口径：本文件只记录**本仓库实际可见**的证据；未核验项明确标 `NOT_VERIFIED`。
- 施工基线：2026-12-17，仓库 `honey-os` 默认分支 `main`（本任务分支 `trae/agent-81af85716b7ddfbe`），HEAD `65453c1`，工作区仅有本任务新增文件。

## 2026-12-17 / 交接前状态核对（H0、H1 及前序）

- 状态：H0 `MISSING`；H1 `MISSING`（本轮从零实现）；S5 相关基础设施 `PARTIAL/REUSED`。
- 核对方法：全仓检索 `harness` / `deepseek-harness` / `TaskEnvelope` / `HarnessAdapter` / `S6` / `S7` / `S8` / `U2` / `Understanding`，检查 `honeyos/`、`tests/honeyos/`、`docs/`、`frontend/`、提交记录与工作区状态。
- 结论：
  - 仓库内**没有任何** Harness/DSH 适配、任务信封、检查点契约、收据账本、S6 目标生命周期、S7 待回复消息队列、S8 工作空间/工具箱后端或前端页面。
  - 提交历史为单条压缩提交（`65453c1`），无法用提交记录证明早前 H0/H1 工作；工作区无未提交实现。
  - 因此按计划 §0.2 判定：H0/H1 为 `MISSING`，不存在可复用实现，也没有"已完成到某一步"的断点；本轮从 H1 起按计划重建。
- 可复用的既有能力（未重写）：
  - `honeyos/tools/permission_policy.py`：`Effect` / `RiskTier` / `decide_effect`，用于 Harness 工具调用的事前权限判定（H1/H2 直接复用）。
  - `honeyos/core/constants.py::get_honeyos_home`、`honeyos/core/state.py` 等本地状态约定；Harness 状态独立放 `<HONEYOS_HOME>/harness`，不触碰 live release/记忆库。
  - `honeyos/gateway/*`（会话、消息持久化）、`honeyos/companion/distillation.py`（记忆整理入口）、`honeyos/scheduler/*` 保持不变，本轮未改动，留给接线阶段。
- 与计划冲突/限制：
  - H0 的真实 DSH 安装与隔离验证未执行（未安装第三方 SDK、未联网拉取上游、未验证 Codex transport/暂停语义）。DSH 适配器按 fail-closed 实现，默认不可用。
  - 生产 S5/Enforcement、Credits 与真实模型调用本轮未触碰；所有验收均为 fake/本地。

## 2026-12-17 / H0（Harness 安装与可行性 Gate）

- 状态：`BLOCKED`——官方固定版本已完成隔离安装与离线启动；Codex transport、可持久暂停与真实模型窗口验证**不通过**。
- 上游定点核对（只读）：
  - 官方仓库 `https://github.com/deepseek-ai/deepseek-harness`（MIT，Copyright 2026 DeepSeek）。PyPI 上同名 `deepseek-harness` 为第三方作者（`HenryZ838978`）的协议客户端，**未安装、未使用**。
  - 固定 tag `dsh-v0.3.0-rc.2` = commit `3c8592f5417a5cb74e52832ac656260f3a3b58ee`；固定包 `deepseek-harness-sdk==0.3.0rc2`（wheel sha256 `26539a9fdadfe8bd1335c660603f4f87714dac985fb54ae31fe5bff335138310`）；运行时 `deepseek-harness-runtime-bin==0.3.0rc2`（manylinux x86_64 wheel sha256 前缀 `3f51e90feff92d57…`，约 96.9 MiB）。`requires-python>=3.10`，依赖 `pydantic>=2.12,<3`。
- 隔离安装与启动（已通过）：
  - 独立 venv `/tmp/h0/venv`（Python 3.11.16），独立 `DSH_HOME=/tmp/h0/dsh-home`、workspace `/tmp/h0/workspace`；未写入项目 `.venv`、`uv.lock` 或 `~/.honeyos`。
  - `dsh` 在未显式提供 `DSH_HOME` 时直接拒绝启动（"never uses ~/.dsh implicitly"）。
  - `dsh --profile sdk-minimal --dump-config` 成功，最小 profile 仅含 `bash`、`read_image` 等工具，无生产插件。
  - 无凭据最小任务：SDK 正常启动并生成 session，但在模型请求发出前失败，错误码 `MISSING_CREDENTIAL`（`llm-deepseek: no API key for provider route "deepseek-official"`），会话事件/状态落盘。**未产生模型出站请求**。
- 阻断项（真实证据）：
  1. **凭据缺失**：环境无 `DEEPSEEK_API_KEY`，`~/.honeyos` 无 `.env`/`config.yaml`/`auth.json`，本机无法执行真实模型窗口验证。
  2. **Codex transport 不支持**：`0.3.0rc2` SDK 只接受 DeepSeek-compatible `base_url`/`api_key`（provider 路由 `deepseek-official`），源码与文档中无 Codex/OAuth transport。
  3. **暂停语义不满足**：SDK 仅暴露 `run` / `start_session` / `resume_session` / `close`，无 `pause`/`cancel`。只能做"步骤边界协作式暂停 + 按 session id 恢复"，进行中的请求不可中断。
- 代码证据：
  - `honeyos/harness/adapter.py` 固定 `PINNED_DSH_VERSION` / `PINNED_DSH_TAG` / `PINNED_DSH_COMMIT`；
  - 新增 `probe_dsh()` / `DshCapabilities`，以结构化事实记录 `pause=False`、`cancel=False`、`codex_transport=False`、凭据是否就绪；
  - `DshHarnessAdapter` **保持 fail-closed**，未切换到可用。
- 验证：`tests/honeyos/test_harness_h1.py::test_dsh_probe_records_verified_capability_gaps` 断言上述缺口；H1 测试 20 项通过。
- 最小替代路线（未启用，需用户确认）：
  - 模型：DSH `base_url` 指向 HoneyOS Model Gateway 的本地 OpenAI-compatible 桥，每任务临时凭据，DSH 不持有正式账户；
  - 暂停：适配器在步骤边界停止下发 prompt 并保存 session id，恢复走 `resume_session`；进行中请求标记为不可中断；
  - 必须先用真实凭据在隔离环境跑通一次真实模型路径，才能把适配器切为可用。
- 需要用户决定：提供可用的 `DEEPSEEK_API_KEY`（或确认改用 HoneyOS 现有 provider 桥做等效验证），以及是否接受"步骤边界暂停"替代 SDK 级暂停。

## 2026-12-17 / H1（统一执行适配、上下文与预算边界）

- 状态：`PASS`（fake gate）
- 变更文件（新增）：
  - `honeyos/harness/contracts.py`：`TaskEnvelope` / `Checkpoint` / `ToolOutcome` / `ToolCatalogEntry` / `TaskEvent`、`Lane`/`TaskPurpose`/`TaskState`。
  - `honeyos/harness/identity.py`：服务端 HMAC 任务/动作凭证；子任务继承 owner/lane/root，能力与预算只能收缩。
  - `honeyos/harness/accounting.py`：`ReceiptLedger`（JSONL、按 `(task_id, action_id)` 与幂等键去重、unknown→reconcile）与 `BudgetBook`（按 lane 独立额度，Honey 不占用 User 余额）。
  - `honeyos/harness/checkpoints.py`：检查点持久化 + 恢复前校验（权限/预算版本、撤回 scope、密钥字段拒写）。
  - `honeyos/harness/events.py`：事件日志与按消费者幂等游标（重启不重复消费）。
  - `honeyos/harness/session.py`：工作会话上下文装配、只压缩工作历史并保留真实 message refs、大结果外置到 owner/scope 授权的 `ArtifactStore`。
  - `honeyos/harness/adapter.py`：`HarnessAdapter` 协议、`FakeHarnessAdapter`（确定性 fake gate）、`DshHarnessAdapter`（未启用/SDK 缺失即报错）、`build_isolated_env`（剥离凭据类环境变量）。
  - `honeyos/harness/runtime.py`：唯一顶层调度入口；start/pause/resume/cancel/abandon/step/run、admission（Honey 并发 1、Shared 双同意）、worst-case 事前预算预留、每次模型/工具调用写入收据、unknown 结果暂停并要求对账、重启按检查点恢复。
  - `honeyos/harness/policy.py`：工具调用 → `Effect` 映射；无交互审批的自主/后台工作遇到 CONSENT 级效果一律拒绝。
  - `honeyos/harness/settings.py`：默认全关的开关与按 lane 的保守额度。
  - `honeyos/harness/fakes.py`：`FakeModelGateway` / `FakeToolExecutor`（仍走签名动作凭证、预算与权限门）。
- 测试：`tests/honeyos/test_harness_h1.py`（19 项）覆盖：
  - 伪造/过期/跨 owner 凭证拒绝，子任务提权与超预算拒绝，幂等创建；
  - 合成任务 start→step→checkpoint→complete，收据/事件/检查点一致；
  - pause→resume 不重复计费，cancel 终态不可恢复；
  - Honey 额度耗尽时第二次请求 0 出站且 User 账本为 0；Honey 串行不影响 User lane；
  - Shared 单方同意不执行；未知工具结果暂停、未对账禁止恢复；
  - 进程重启后从检查点续跑、不重放已确认步骤；
  - 未授权外部写 0 调用；压缩保留 message refs、大结果外置、撤回 scope 不再注入、artifact 跨 owner 拒绝；
  - 同任务 baseline 对比指标；DSH 适配器 fail-closed 与环境变量脱敏；Harness 默认关闭。
- 实际模型/工具调用：0 次真实调用；全部 fake。
- 未验证项：真实 provider 桥（Codex/OpenAI 兼容流式、token 计量对接）、真实 DSH 进程、真实暂停语义。

## 2026-12-17 / H2 基础（工具箱适配与能力生命周期）

- 状态：`PASS`（基础闭环；完整 UI 后置）
- 变更文件：`honeyos/harness/catalog.py`
  - 单一 stable ID 目录，DSH/MCP/Skill 三类来源去重；manifest 校验（stable ID、语义版本、license、checksum、禁止通配 scope / admin 能力）。
  - 发现不等于安装；安装需要针对**确切版本指纹**的用户批准；安装与启用分离；升级/扩权自动清空批准并要求重新申请；撤权即时生效。
  - `authorize()` 在每次调用前复核 installed/enabled/批准指纹/scope/能力交集；`invoke()` 把插件异常记为 `failure`，不伪造成功。
  - `HarnessRuntime` 可注入 catalog，工具步调用前统一复核（未安装/未授权 0 调用）。
- 测试：`tests/honeyos/test_harness_h2_catalog.py`（9 项）覆盖三类来源去重、批准/安装/启用分离、撤权即时生效、扩权重新批准、异常非成功、非法 manifest、scope 越界拒绝、运行时 0 调用拒绝、已启用工具正常走目录。
- 未完成：插件搜索界面、隔离 Skill/patch 候选流程（H2-04/H2-05 的 UI 与 worktree 部分）、真实 MCP/DSH 插件接入（需 H0 与用户授权）。

## 2026-12-17 / S6（自主目标与真实经历）

- 状态：`PASS`（fake 链）
- 变更文件：`honeyos/harness/autonomy.py`
  - `GoalState`：candidate/chosen/planned/active/paused/abandoned/completed + 显式"不行动"记录；Honey-owned，来源/scope/预算/时间/版本。
  - 候选生成纯程序化（去重、预算、授权预检），空闲周期 0 模型调用。
  - 活动授权按类别：reading/exploration/plugin_search 只读默认；creation/research/isolated_dev 需用户显式 grant；无授权或额度时保留目标并记录原因，不虚构结果。
  - 执行经 `HarnessRuntime` + Honey lane；回执与活动历史可查；重启不重复执行；模型/供应商切换不影响目标。
  - 经历记录区分 real_activity/fiction/tool_log/subjective；仅"真实活动 + 个人意义"进入记忆候选 sink，虚构不进入。
- 测试：`tests/honeyos/test_harness_s6_autonomy.py`（9 项）覆盖完整阅读链、不行动、未授权不执行、授权后创作、额度耗尽零出站、重启不重复、同名 User/Honey 目标隔离、Shared 单方同意不执行、模型切换后恢复、候选去重。
- 未完成：与既有 Scheduler/Topic Pool/Longing/日记/记忆整理的实际接线（本轮未改这些模块，避免重复第二套调度）；静默时段/运行限制的配置持久化。

## 2026-12-17 / S7（自然中断与消息）

- 状态：`PASS`（核心队列与检查点联动）
- 变更文件：`honeyos/harness/messages.py`
  - 消息原文只保存一次；状态 saved/presented/deferred/replied 区分"已保存/已进入决策上下文/待回复/已回复"。
  - 连续消息在下一个自然检查点一次性批量呈现；重复呈现返回空；回复绑定消息 ID 且幂等。
  - 终态（完成/失败/取消/放弃）对未回复消息提醒恰好一次，sent 标记持久化，重启不重复；提醒由程序产生并写入 `message.reminder` 事件，不调用模型。
  - 立即联系请求以任务级标记暴露，供 UI 显示"申请/已暂停"。
- 测试：`tests/honeyos/test_harness_s7_messages.py`（7 项）覆盖批量呈现、回复幂等、终态一次提醒与重启、重复投递去重、立即联系可见、消息簿记 0 模型调用。
- 未完成：Gateway 入站消息路由到 inbox、SSE/前端忙碌状态与"立即联系/暂停"按钮（S8-UI 范畴）。

## 2026-12-17 / S8-U（用户理解定点核对）

- 状态：`NOT_VERIFIED`（独立待办，不阻塞本轮）
- 事实：本仓库内检索不到 understanding v2 的 producer/injection 实现或开关，也无 R4/R5 冻结夹具。按计划 §9 作为独立待办，不宣称启用成功，也不改普通聊天 U2。

## 2026-12-17 / S8-UI（工作空间、资料库、工具箱界面）

- 状态：`NOT_STARTED`（后端契约已具备，前端未实施）
- 已具备的可复用后端：任务状态/进度（`HarnessRuntime.status`）、收据与脱敏活动（events/tool result）、插件目录与批准（`ToolCatalog`）、个人/共享 artifact（`ArtifactStore`）、消息状态（`MessageInbox.status`）。
- 待办：Workspace 双分区页面、工具箱安装/撤权 UI、个人空间共享/取消共享、预算暂停与失败提示；必须先接后端 HTTP API，再按 Gate UI 用浏览器验证。

## 剩余阻断与建议顺序

1. H0：官方 `dsh-v0.3.0-rc.2` 已隔离安装并可启动，但真实模型验证因缺少 `DEEPSEEK_API_KEY` 阻断；SDK 无 Codex transport 与 pause/cancel API，需用户确认替代路线后再决定是否切换适配器。未通过前 `DshHarnessAdapter` 保持不可用。
2. 接线：Gateway 入站消息 → `MessageInbox`；Scheduler/Topic Pool → `AutonomyService`；既有 model router → `ModelGateway`；既有 Tool Executor/Registry → `ToolExecutor` + `ToolCatalog`。
3. S8-U 定点核对；S8-UI 及端到端浏览器 Gate。
4. 真实费用、生产启用、合并部署需单独审批；本轮未做。
