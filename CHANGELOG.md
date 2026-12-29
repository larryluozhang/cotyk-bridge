## [1.7.44] - 2026-12-30

### Changed
- 统一三后端（claude/codex/kimi-sdk）模型口径：新增 `bridge/request_model.py`，会话创建与 `send_prompt` 共用单一解析优先级 `body.model > body.metadata.model > 会话存储模型（model/last_model）> 默认`，空值视为未设置。
- 会话创建（claude/codex/kimi-sdk）现持久化 `body.metadata.model`，后续不带显式模型的 prompt 继续沿用该会话模型。

### Fixed
- Claude `--model` 与 codex `turn/start` 不再对模型名做 `split("/")[-1]` 截断，含 provider/backend/网关命名空间前缀的模型名原样透传（后端各自的规范化仍留在 dispatch 边界）。
- kimi ACP 不再写死默认模型，空 model 请求按统一优先级回退到会话模型。
- `send_prompt` 响应 `data` 回显实际采纳的 `model` / `effective_model`（不覆盖调用方已提供的值），状态字段保持不变。

### Tests
- 新增 `tests/test_request_model_unify.py` 覆盖统一解析（197 行）；因契约 allowed_paths 限制，等价覆盖并入 `tests/test_session_runtime_state.py` 后移除独立文件（d5be07b）。
- `tests/test_kimi_sdk_backend.py` 增补真实 config 回归用例并移除扫描器字面量（bb6b121，+606 行测试）。

## [1.7.43] - 2026-12-29

### Fixed
- 修复 Kimi SDK 会话发送消息报 HTTP 500 的问题：当 native `config.toml` 中存在未填写 `api_key` 的手动预设 provider（例如 `Kimi For Coding` 及其引用模型）时，桥生成的 `sdk-share/config.toml` 会触发 SDK 1.45 `LLMProvider` 全表 `api_key` 必填校验失败（`ConfigError`），即使目标模型走其它正常网关也一并报错。现统一在 `filter_capabilities` / `build_sdk_config` 净化：无可用凭证（既无 `api_key` 又无 `oauth`）的 provider 连同引用它的 models 一并从桥 SDK 隔离配置剔除（不改用户原配置文件）；有 `oauth` 缺 `api_key` 的补 `api_key=""` 兼容并保留；`effective_sdk_model_keys()` 与默认模型选择只引用清洗后真实存在的有效模型。
- SDK `Session.resume` / `Session.create` 配置或初始化异常不再裸抛 HTTP 500：包装为脱敏的 `SDKConfigInvalidError`（重置 `spawn_pending` 并关闭半初始化会话），`/prompts` 返回 HTTP 400（业务码 `40001`）并附带脱敏后的具体原因，避免密钥泄露且支持失败后重试。

## [1.7.42] - 2026-12-29

### Fixed
- 修复 Kimi SDK 会话子代理列表与详情 `model` 为空、客户端不显示子代理模型名的问题：统一按 `launch_spec.effective_model` → `launch_spec.model_override` → `meta.model` → `wire.jsonl` 头部 → 父会话模型（`session_meta.model`/`last_model` 及内存会话 `_last_model`/`model`）优先级解析，原样透传模型名并附带 `model_source`（`override`/`meta`/`wire`/`parent`）。
- 覆盖 REST `/subagents`、`/agents/{agent_id}/turns` 的 `data.meta` 以及 WS `subagent.started`/`subagent.event`（每个子代理首次缺模型时最多做一次磁盘/父会话兜底，后续事件自带 `model` 优先）；非 Kimi 驱动保持原行为，全空时不编造默认模型名。

## [1.7.41] - 2026-12-28

修复 Kimi SDK 孪生会话发消息 409（40913）、Codex 长会话历史只显示开头 100 条且顺序颠倒，以及子代理 `model` 字段与列表接口缺失：

- **修复 SDK 孪生 ID 归一与列表去重（治 HTTP 40913）**：旧 SDK 布局裸 `<uuid>`（`origin=bridge_owned`）与重命名产生的 `session_<uuid>` 壳 meta（`origin=""`）并存时，`_canon_sid` 现将非原生壳 ID 归一到桥属裸 ID，并把壳上的自定义标题（含 `title_pinned`）幂等合并回裸 ID meta；`/sessions` 在 meta 合并与 `native_by_id` 目录扫描并集之后双重去重（确凿原生 `session_<uuid>` 绝不归一，`deleted`/`archived` 过滤语义不变），根治「华硕笔记本检修」一类会话发消息报 HTTP 409/code=40913 及列表双胞胎。`GET /messages` 等读取端点同步接入 `_canon_sid`。
- **修复 Codex 历史读取分页与排序**：`thread/items/list` 原生默认时间正序且单页上限 100 条，旧实现不翻页并误做 reverse 导致长会话只看到前 100 条倒序片段。现 `codex_backend.read_messages` 使用 `sortDirection="desc"` 直接按「最新在前」游标翻页（设安全页数上限防死循环），正确对齐 `aggregate_turns` 与客户端 `/turns` 顺序契约；`before_id` 正确切取锚点之后更旧的记录，长会话可完整看到测试、commit 与最终交付报告且「加载更早」正常。
- **子代理透出 `model` 与 REST 列表接口**：
  - `subagent.started/event/finished` 顶层统一携带 `model`（未知默认 `""`），覆盖 Kimi SDK/原生、Claude、Codex 各 tracker 与 watcher；各后端从 wire/meta/tool 事件提取真实模型标识原样透传，不剥前缀、不写死映射。
  - `GET /api/v1/sessions/{session_id}/agents/{agent_id}/turns` 的 `data.meta` 补充 `model` 与归一化 `status`（`running`/`completed`/`failed`）。
  - 新增 `GET /api/v1/sessions/{session_id}/subagents`：返回 `data.subagents[]`（`agent_id/subagent_type/description/model/status/usage`），支持 Kimi（SDK/原生）、Claude、Codex；无子代理返回 `200` + 空数组，会话不存在返回 `40404`；只读当前会话一层子代理目录与 wire 首尾片段，不全量递归读大文件。契约 `contracts/openapi.yaml` 同步声明。
- **测试**：新增/扩充孪生 ID 归一、列表去重、`/subagents` 接口、子代理 `model` 透传、Codex 分页与 `before_id` 回归测试；全量 `pytest tests/` 909 passed, 1 skipped。

## [1.7.40] - 2026-12-28

修复设备直连桥 WebSocket 的握手鉴权与配对二维码元数据：

- WebSocket 握手现在兼容静态桥 token、`X-Device-Key` 设备 token 和 Bearer 设备 token；未知或已吊销 token 仍返回 `4401`。
- 配对二维码 `qr_payload` 携带 `pairing_id`，使 `/pairing/complete` 可直接使用二维码中的完整凭据。

## [1.7.39] - 2026-12-28

### Fixed
- Native turn and subagent watchers now keep independent incremental cursors per wire path, preventing duplicate sessions in multiple working directories from repeatedly re-reading full `wire.jsonl` files.
- Native subagent path checks cache resolved roots and avoid full path resolution unless a symlink escape check is required.
- Native turn and subagent watcher default polling intervals increased from 1.5s to 5.0s while preserving environment variable overrides.

## [1.7.38] - 2026-12-28

修复旧 SDK 布局会话在桥重启后被误归一为原生 session_ id、最终返回 HTTP 502 的问题：

- **收紧 `_canon_sid` 原生判定**：裸 uuid 仅在严格命中原生 `session_<uuid>` 目录且存在 `state.json`/原生 wire 档案，或 `session_meta` 明确标为 native 时才归一；`origin=bridge_owned` 的裸 id 直接短路保持原 id，旧 SDK `sessions/<cwd-hash>/<uuid>/context.jsonl` 不再被当成原生目录。
- **新增严格原生目录判定**：`wire_canonical.is_native_session_dir` 同时校验目录前缀与原生档案特征；通用 `find_session_dir` 保持兼容，不影响其他 SDK/native 查找调用方。
- **安全回填 SDK `meta.cwd`**：当 `origin=bridge_owned` 且 `cwd` 为空时，仅在旧 `context.jsonl` 存在明确 cwd 且与父目录 hash 校验一致时补全，无法确认则保持原逻辑。
- 补充回归测试覆盖：旧 SDK 裸 uuid 不转发原生、真实 `session_<uuid>` 原生目录保持归一、`bridge_owned` meta 不被孪生 id 劫持。

## [1.7.37] - 2026-12-28

修复 13 条基线测试失败（OpenAPI 契约 + list_prompts 回落 + wire 节流 + 测试环境隔离）：

- **list_prompts 进程级回落修复（代码修复）**：`bridge/api_sessions.py` 的 `list_prompts`
  守卫由 `resolve_driver_id(session_id) == KIMI_NATIVE` 改为
  `_process_driver_id(session_id) in (KIMI_NATIVE, KIMI_SDK_LEGACY, KIMI_ACP_LEGACY)`。
  `v1.7.31`（`f8c7ecc`）引入的按会话解析使 kimi 桥下无 meta 的存量/裸 id 会话被解析成
  `kimi-sdk-legacy` 而跳过原生回落，违反 HOTFIX 2026-11-28「registry 查不到回落原生」
  的合同。现与 `session_info` NATIVE-BUSY 同口径：无 meta 存量会话恢复原生回落。
- **wire_activity 5s 节流/尾帧合并/重试豁免落地（代码补齐）**：`bridge/wire_activity.py`
  补齐文档承诺而此前未实现的合同——同会话 `THROTTLE_S`（5s）窗口内只推首帧、窗口内
  连续写合并为尾帧在窗口结束后补发；worker 重投帧（带 `retry_after`）豁免节流，
  会话已有 pending 更新帧时旧重投帧作废；`retry_after` 为队列内部标记，不随 payload
  上送账本。
- **OpenAPI 契约补齐 13 个已实现路由声明**：`contracts/openapi.yaml` 补上已实现但
  未声明的端点，契约测试对齐实际路由面。
- **compact 异步终态测试对齐 + 测试环境隔离**：`tests/test_native_actions.py`、
  `tests/test_native_first_create.py`、`tests/test_title_pin.py` 对齐 COMPACT-P0
  异步受理合同；测试桩 `ksc.native_sessions_root`/`ksb._sdk_sessions_root` 指向
  临时目录，消除对本机真实 `~/.kimi-code/sessions` 的测试环境污染。
- 13 条基线失败清零；全量 pytest 通过。

## 1.7.36（2026-12-28 北京时间）

修复「已删除的会话仍出现在列表里，客户端把它当有效会话继续发消息」（手机端会话漂移事故）：

- **native 并集分支补 `deleted`/`archived` 统一过滤**：`GET /sessions` 合并 `~/.kimi-code`
  原生档案时，此前只判 `archived` 并绕过 `_filter`。而 `:delete` 是桥软删除（只写
  `meta.deleted`，原生 wire/state 保留、`:restore` 可恢复），于是已删会话照常整店端出。
  2026-12-28 实测：`mac:kimi`(9102) 列表里有 11 个 `meta.deleted=true` 却仍在列；
  `deleted_only=true` 还混入 `null` id 行。手机端择中这些「看似正常」的会话继续发 prompt，
  表现为「新建的对话跑进了别的会话」。现按 `_filter(archived, deleted)` 同口径过滤，
  `deleted_only` 也只回真正软删的会话。
- **并集分支 `workspace_id`/`dispatch_id` 取 meta**：此前硬编码 `""`，与同函数注释
  「meta 优先（信息更全：workspace_id/dispatch/title 覆盖）」相悖，导致只出现在原生
  档案侧的会话在客户端分组/工作区归属恒空。现按 meta 的 `owner_agent_id` →
  `__agent_dispatch__`、否则 `meta.workspace_id` 回填。
- `tests/test_native_first_create.py` 新增 2 条回归：软删会话不出现在主列表但出现在
  `deleted_only`；并集分支行携带 meta 的 `workspace_id`。

## 1.7.35（2026-12-27 北京时间）

修复手机/桌面经账本代理（`proxy://`）访问时「重命名 HTTP 405」与「上下文 token 用量不显示」：

- **kimi-native 会话 `GET /sessions/{id}` 返回真实上下文用量**：`ProviderDriver` 新增 `read_context_usage` hook（默认 `(0, 0)`），`KimiNativeDriver` 实现为优先读 WS 实时缓存（`operation_manager` / `kimi_native_ws` 的 `context.usage`），未命中再兜底调原生 2.11+ 只读接口 `GET /api/v1/sessions/{id}/context/summary` 的 `tokens.used/max`（经 `asyncio.to_thread` 不堵事件循环）。此前 `get_session` 只读 `jsonl_store` 与旧 SDK `context.jsonl`，kimi-native 恒返回 `context_tokens: 0`；代理档案无 WS 只能轮询该接口，导致客户端「上下文」标签恒不显示。
- **重命名统一并同步原生**：新增 `ProviderDriver.rename_title` hook，`KimiNativeDriver` 调原生 `POST /sessions/{id}/profile {"title": ...}` 同步非空标题。桥 `PATCH /sessions/{id}/title` 与 `POST /sessions/{id}/profile`（带 `title`）统一走 `_rename_session_common`：写本地 `meta` 并置 `title_pinned=True`（此前 `POST /profile` 不置 pin）、`title_lock_set`，再经 Driver 尽力同步原生。本地 pin 已保证标题不被覆盖，原生同步结果以 `native_synced`（失败附 `native_sync_error`）如实回执；端点保持同步 `def` 兼容既有直接调用方。
- 未改任何 `is_kimi`/`is_codex` 端点特判（通过 `test_capabilities` 白名单架构护栏）。

## [1.7.34] - 2026-12-27

W4-A：受控 Native Extension 白名单、Schema、权限复核、审计与脱敏。

- 新增 `bridge/extensions.py`：`ExtensionSpec`、声明校验、参数 Schema 子集
  校验及递归敏感字段脱敏；扩展名强制 provider 前缀，敏感名强制 owner。
- Driver 基类提供同步 `extensions()` 与 `execute_extension()`；Kimi Native
  注册只读 `kimi.session.get_raw_state`，复用现有原生代理配置返回脱敏状态。
- `capabilities_for` 将有效扩展声明转成 `nativeCommands`，坏声明跳过。
- 新增扩展列表与执行端点：逐请求复核角色、Capability scope、跨后端 grant、
  参数 Schema；成功/失败均审计，超时映射 504，异常与结果脱敏。

## [1.7.33] - 2026-12-27

W3-A：未知原生事件归档与只读回放。

- 新增 `bridge/native_event_log.py`：独立 `native_events.db`（WAL），有界内存
  队列 + 后台守护线程批量写 SQLite；单条 32K 截断、每会话保留最近 500 条、
  同会话同事件类型每秒 10 条并聚合 dropped repeats、队列溢出记录 summary；
  归档故障不阻塞或抛出到原生事件主循环。
- Codex 未翻译通知、Claude 非已知 stream-json 类型（compact 隔离帧除外）、
  Kimi 原生 WS 未识别 envelope 均归档，且不新增 WS 广播。
- 新增只读 `GET /api/v1/sessions/{id}/native-events`，复用现有 authz 与标准
  envelope；`limit` 钳制 1..500，`after_id` 支持续读。
- 测试覆盖 roundtrip、截断、保留上限、节流聚合、异步 flush、故障隔离、
  API 鉴权与三处探针；版本升级至 `1.7.33`。
- 返工修复：后台批量写队列控制哨兵不再混入业务记录（避免单批真实事件被吞与
  `flush` 悬挂），并补批次落盘/异常保留回归；Codex 未知事件探针改用 0.167.0
  官方 `ServerNotification` 全部 86 个已知 method 忽略集，已知高频 delta 不再
  挤占每会话 500 条归档额度。


## [1.7.32] - 2026-12-27

W2-B：能力注册表、动态 `session.status`、新建会话绑定 Driver、读端点按会话归属收口。

- 新增 `bridge/capabilities.py`：按 `resolve_driver_id` / `get_driver` 汇总
  `driver/provider/harnessVersion/capabilities`，能力值只允许
  `supported/degraded/unsupported`；软删除会话强制关闭写能力；`nativeCommands`
  预留空表并兼容未实现 `extensions` 的 Driver；harness 版本仅读本地 meta 缓存
  （TTL 300s），不阻塞 WS 广播。
- `OperationManager._status_op` 改为能力服务组装，保留平铺
  `sessionId/status/busy/externalActive/driver` 并新增
  `provider/harnessVersion/capabilities`；Codex compact 纠正为 `supported`，
  不再输出能力态 `unknown`。
- WS 订阅成功快照尾部单连接补发 `session.status`（v2 reset 后、v3 回放完成后），
  不改既有 reset/subscribed 帧形；仅真实会话触发，避免房间广播刷屏。
- `POST /sessions` 支持可选 `driver`，统一走 `default_create_driver_id`；原生
  确认 `native_id` 才绑 `kimi-native`，原生未发出回落 SDK 绑
  `kimi-sdk-legacy`，Claude/Codex 分别绑对应 Driver；绑定失败只记录日志。
- `GET /sessions/{id}` 附带 `capabilities`；`GET /messages`、turns/子代理 turns、
  interactions、approvals/questions 改为先按会话 Driver 分派，保留原返回结构；
  `GET /sessions` 列表项补准确 `driver`。
- 新增 `tests/test_capabilities.py`：能力矩阵/三态归一/删除态、状态帧平铺字段、
  详情能力字段、建会话绑定、订阅补发与 `api_interactions.py` 零
  `backend.is_*` 静态契约。

## [1.7.31] - 2026-12-27

`GET /api/v1/workspaces` 把任务级 worktree 当成独立工作区（app 工作区下拉框
堆出几十个三十二位十六进制名）：

- 根因：`/workspaces` 靠会话 meta 的 `owner_agent_id` 判定调度器机器会话并
  折算进「🤖 调度任务」，但 meta 按 `CLAUDE_BRIDGE_DIR` 分区。Kimi 桥扫到
  Claude 桥的 jsonl 会话（`jsonl_store` 固定扫 `~/.claude/projects`）时本桥
  meta 全缺失，于是每个 `<worktree 根>/<wsid>` 都成了一条独立工作区
  （9102 实测 44 条里 30 条为 wsid，与 30 个 worktree 会话目录一一对应）。
- 新增 `bridge/workspace_scope.py`：按路径形状判定任务 worktree（落在
  `WORKTREE_DIR` 之下，或任一段是 32 位十六进制 wsid），与后端/provider
  无关，不在 API 层新增 `is_kimi()/is_codex()` 分支。
- `api_misc.list_workspaces`（claude/kimi 共用）与
  `codex_backend.list_workspaces` 接入该判定：命中者折算进调度虚拟工作区，
  不再单独成条。
- 实测：`mac:kimi`(9102) 44→13 条、wsid 条目 30→0；`mac:claude`(9100)
  31→11 条、wsid 条目 19→0。
- `tests/test_workspace_scope.py` 覆盖 wsid 形状、worktree 根之下、普通项目
  目录不被误判。


## [1.7.30] - 2026-12-26

W2-A 第二次返工（owner 亲验 4 处缺陷增量修复，保留 driver_router / 5 Driver 架构）：

- `_turn_result` 假成功信封：委托 `drivers/_compat.result_from_response`，正确解析
  Starlette `JSONResponse.body`（此前只看 `.content`，模型池拒绝 40001、adopt_legacy
  50001 等错误被吞成 `code=0,msg=ok`）。消除两套重复实现。
- 显式 `driver="kimi-native"` 叠加 `dispatch_id`/`worktree` 时不再冻结错绑：
  该组合只能走 SDK/worktree 实体路径，现在明确拒绝 HTTP 400 + code=40001；
  SDK/worktree 实建路径的默认 driver 解析改为 `allow_native=False`，绝不出
  「SDK 会话 meta 绑 kimi-native」。
- 未注册 `body["driver"]` 现抛 `ValueError`，`create_session` 统一映射
  code 40001（规格书 §2.3），不再静默回落进程默认 driver。
- Claude / Codex Driver 的 `steer` 改 `queued_hint=False`，恢复非 kimi 原有
  响应语义（仅 kimi 系 Driver 回落 `_steer_registry` 保留 queued hint）。

`tests/test_driver_isolation.py` 新增对应 4 点回归。

## [1.7.29] - 2026-12-26

W2-A 返工（owner 亲验 3+1 处缺陷增量修复，架构不变）：

- 新建会话不再硬绑 `claude-stream-json`：删除三处 `default_driver_id` 硬编码，
  改由 `default_create_driver_id(body)` 按本桥真实后端解析；Kimi SDK/
  worktree 创建路径显式 `allow_native=False` 绑 `kimi-sdk-legacy`，避免
  普通客户端在 Kimi 桥新建的会话被冻结绑成 `claude-stream-json` 造成
  compact/driver 归属全错。
- 存量无 `backend`/`origin` 标记的 Kimi 会话不再误判为 `claude-stream-json`：
  `driver_router` 先查原生/wire 证据，再按 `SESSIONS_META_DIR` 所在桥目录
  （`~/.kimi-bridge` vs `~/.claude-bridge`）判定归属，Kimi 桥目录兜底
  `kimi-sdk-legacy`。
- `POST /sessions/{id}:compact` 恢复统一 `OperationManager` 契约：删除
  `KIMI_NATIVE` 直调 `driver.compact_action` 绕过端点，native 会话同样走
  `op_manager.get_or_create_compact` → `run_compact_for_session` →
  `driver.compact`，同步 25s 窗口 / 异步 operationId / 幂等语义不变。
- `default_create_driver_id` 对显式 `body["driver"]` 校验 harness 归属，
  跨 harness 请求抛 `ValueError`，`create_session` 映射 HTTP 400 + code
  40001，严禁静默跨 harness 绑定；未知值保持原回落行为。

`tests/test_driver_isolation.py` 新增：跨 harness 建会话拒绝、Kimi 桥
默认 SDK 绑定、无标存量 Kimi meta 归属、native compact 走
OperationManager 回归。

## [1.7.27] - 2026-12-26

## [1.7.28] - 2026-12-26

收编主力 Driver 实现并把 prompts / steer / cancel / undo / fork / compact
切到按会话归属分派（原分支内 `1.7.27` 交付并入 main 后按合同规则递增至 `1.7.28`），
保留 main 已合入的 codex `willRetry` 不误终结 turn 修复（原 `1.7.27` 变更详见下节）。

收编主力 Driver 实现并把 prompts / steer / cancel / undo / fork / compact
切到按会话归属分派：新增 `kimi-native`、`kimi-sdk-legacy`、
`kimi-acp-legacy`、`claude-stream-json`、`codex-app-server` 五个 Driver
并注册；`run_compact_for_session` 改为委托 `get_driver(session_id).compact`
（ACP/SDK 显式 capability_unsupported，不再误走 Claude compact）；原生
helper 保留为薄转发点以兼容既有 monkeypatch；`GET /sessions/{id}` 返回
`driver` 字段。新增 `tests/test_driver_isolation.py` 覆盖同进程跨 Driver
compact 分派、存量 meta 默认归属与 compact 业务码契约。

修复 codex 桥把 `error` 通知带 `willRetry=True`（codex 当前 turn 内自动重试）
误当 turn 终结的 bug：桥此前不看 `willRetry`，一律 `turn_open=False` +
`busy_changed=False` + `turn_done=True`，导致 `CodexSession.busy` 被误置
`False`、并向外广播 turn 失败终态，而 codex 实际仍在同一 turn（turn_id
不变）干活，后续状态彻底错乱。

- `bridge/codex_translate.py`：`error` 分支先查 `willRetry`。`willRetry=True`
  时保持 `turn_open=True`，不写 `busy_changed`、不置 `turn_done`、不 emit
  终结性 `turn.upsert(failed)`（仅 debug log），让调用方维持 busy / running；
  `willRetry=False` 或缺省（老版本 codex 不带该字段）保持原有终结逻辑不变。
- `bridge/codex_backend.py`：`_CodexCompactWaiter` 的 `error` 分支在
  `willRetry=True` 时不再把进行中的 compact 误判失败（codex 重试后 compact
  仍可能成功）。
- 新增 `tests/test_codex_will_retry.py` 覆盖三态语义与 `CodexSession` 消费链。

## [1.7.26] - 2026-12-26

新增 Driver 骨架与会话固定归属地基：session meta 支持 `driver` /
`driver_version`，首次绑定后冻结；新增五类 Driver 标识解析、注册表与
默认创建 Driver 推断。compact 的展示归属和 operation 缓存改为优先读取
meta，本阶段不改现有 API 执行路径。

## [1.7.25] - 2026-12-26

修复 W2B（1.7.24）在 main.py `_startup` 引用未导入的 `backend` 导致的
`NameError: name 'backend' is not defined` —— 9102 kimi 桥启动即崩、
launchd 无限重启（~22:40 起 mac:kimi 对 146 账本/客户端断联），
9100/9101（仍在跑 1.7.21 旧代码）不受影响。补 `from . import backend`。

- `bridge/main.py`：`_startup` 内 `if backend.is_kimi()` 前显式导入
- 实证：146 侧 bridge-proxy `GET mac:kimi /api/v1/sessions` →
  `ConnectError: All connection attempts failed`；本机
  `~/.claude-bridge/logs/kimi-bridge.log` 末尾 NameError + startup failed
## [1.7.24] - 2026-12-25

P0 Wave 2B：Claude 长驻进程 `/compact` 真实终态接入 + Codex `contextCompaction`
item 终态接入，替换 W1 过渡桩（不再另起一次性 `claude -p /compact`，不再吞 Codex 异常）。

- `bridge/claude_proc.py`：
  - 新增 `ClaudeCompactCollector`（严格由唯一 `_reader` 协程调用 `feed(ev)`，绝不另读
    `proc.stdout`）：`result` 仅作栅栏，失败证据（`compact_result=="failed"` /
    `compact_error` / `is_error=True` / `subtype` error 前缀）优先于成功证据；
    成功证据仅认 `compact_result in ("success","succeeded")` 或 `compact_boundary`
    （兼容 `system.subtype` 与顶层 `type` 两种布局），禁止用 `num_turns` 兜底；
    无成功证据判 `failed`（`compact.unconfirmed`），历史不足判 `compact.no_work`；
    其它所有事件（`init`/`assistant`/`user` 等）全部隔离消费，不产 `frame.upsert`/
    `turn.upsert`、不污染 `translator.turn_open`。
  - `ClaudeSession` 普通 prompt 与 compact 共用 `self.queue` FIFO + `_pump_next`
    严格串行派发（Prompt A → Compact → Prompt B 顺序执行，不插队）；compact 期间
    `operation_busy=True`（`busy = turn_busy or operation_busy`）并广播
    `work.changed`；同一时刻同 session compact 单飞复用 Future；下一命令写入 stdin
    后原子解绑 collector，避免新旧事件串流。
  - compact 总超时默认 180s（`_CLAUDE_COMPACT_TIMEOUT_S` 可 monkeypatch）；超时、
    进程在 `result` 栅栏前退出均判 `unknown`（`compact.unknown_timeout`）并回收长驻
    进程（`terminate` → 5s → `kill`，清理 `self.proc=None`），回收完成前后续 prompt
    排队等待，恢复后经 `--resume` 在新长驻进程拉起。
- `bridge/compact_drivers.py`：
  - `run_claude_compact` 通过 `backend.registry()`（与 `api_sessions` 同一注册表入口）
    获取 `ClaudeSession` 并调用 `sess.run_compact()`，复用原进程与原实例；无活跃进程
    且无磁盘 jsonl 的会话返回 `compact.empty_history`（HTTP 40910）。
  - `run_codex_compact` 调用 `codex_backend.compact` 并等待 `contextCompaction` 终态；
    RPC 异常经 `_exc_to_compact_error` 分类映射（`session.occupied`→40913、
    `compact.conflict`/`session.busy`→40912、`compact.no_work`→40910、其余失败→
    `provider.compaction_failed`→40991），超时/unknown→40992。
- `bridge/codex_backend.py`：
  - `compact(thread_id, timeout=None)` 删除 `except RuntimeError: pass`，RPC 错误原样
    抛出；调用 `thread/compact/start` 前注册一次性 `_CodexCompactWaiter`，在
    `_on_notification` 统一入口拦截分发。
  - 核实 Codex 0.167.0 二进制协议：`ThreadItemPayload` 内部标签 `contextCompaction`
    （兼容 `context-compaction`），`ContextCompactionItem.status` 取值为
    `in_progress/completed/failed`，通知字段 `{item, threadId, turnId, ...}`，另有
    `thread/compacted` 通知；兼容 `item/completed` 与 `turn/completed` 任意先后顺序及
    0.5s 宽限期；item/turn 失败→`failed`、取消→`cancelled`、无终态超时（240s）→
    `unknown`；集中判定函数 `is_codex_compact_done_event`；finally 清理 Future、
    grace task 与注册项防泄漏。
- 测试与版本：新增 `tests/test_compact_clc.py`（25 个 `test_clc_` 隔离单测，覆盖上述
  全部路径与 HTTP 200 数字 code 信封）；`pyproject.toml` 增加 pytest `pythonpath=["."]`
  确保测试导入当前工作区代码；版本升级至 `1.7.24`。

## [1.7.23] - 2026-12-25

P0 Wave 2A Rev2：Kimi 原生新协议 WS 常驻订阅、`context.usage`/`meta.merge` 用量推送，
以及 Kimi native compact「WS 结构化事件为主 + wire 增量兜底」真实终态 Driver。

- 新增 `bridge/kimi_native_ws.py`：复用 `kimi_native_proxy.base_url()`/`_load_token()`
  推导 `ws(s)://.../api/v1/ws`，`websockets` 缺包优雅降级（仅 warning，退回 wire 兜底），
  握手兼容 `additional_headers`/`extra_headers`；新协议 `subscribe`（唯一 `request_id`，
  `response code!=0` 记 warning）、`ping`→`pong`、断线指数退避重连（2s~30s 带抖动）并重订阅。
  按需订阅 `ensure_subscribed(session_id)` 与 `start()`/`stop()` 后台任务生命周期。
  `context` 帧双发平铺 `context.usage`（未知/非正值给 `None`）与旧版兼容
  `meta.merge`（`meta.agent.contextTokens`/`maxContextTokens`，仅有效正值，二者皆无则不发）；
  `agent` 帧更新缓存并仅在 `compacting` 翻转时发 `session.status`；解析 `item`/
  `item.started`/`item.ended`/`turns`/`turn` 的 `kind:"compaction"` item 与
  `notice`（`compaction.cancelled` 与 `level:error`）进入每 session 事件总线（多订阅者
  广播队列 + 最近 100 条历史缓存）。
- `bridge/native_turn_events.py`：新增 `read_compaction_window`（按 inode/offset0 读完整行，
  标记 `inconsistent`）与 `evaluate_compact_records`（配对 begin→complete/cancel、
  第二 begin 判 `pairing_ambiguous`、合并 `context.apply_compaction` token 统计）。
- `bridge/compact_drivers.py`：`run_kimi_native_compact(session_id, op, emit)`（保持三参数
  签名）升级为 WS 事件 + wire 增量并发观察：记录基线 item_ids/inode/offset0 到 meta；
  透传 `prompt_id=operation_id`（仅 meta 指定时带 `instruction`）；区分同步拒绝码
  `compact.no_work`(40910)/`compact.conflict`(40912)/`session.occupied`(40913)/
  `session.busy`(40912)；提交网络异常（status=None）进入 60s 不确定观察窗口；
  2.11 `accepted_as=="queue"` 监听 `pending_compaction` 清空且 2s 未开压判 `cancelled`；
  成功凭基线外新 item `outcome=="completed"`（映射 camelCase token 字段，允许 token 反增），
  `compaction.cancelled` warning 后 2.0s 汇聚窗口内见 error notice / failed item /
  wire error 判 `failed`，否则判 `cancelled`；新增 `recover_kimi_native_compact` 恢复函数。
- `bridge/main.py` / `bridge/api_sessions.py` / `bridge/ws.py`：startup 仅 `backend.is_kimi()`
  时后台启动原生 WS（异常只记日志），shutdown 干净 `stop()`；`:compact` 与 transcript
  WS 订阅按需触发 `ensure_subscribed`；reset 快照补发缓存 `context.usage`；启动恢复接入
  `recover_kimi_native_compact`。

## [1.7.22] - 2026-12-25

P0 Wave 1：桥 Compact Operation 基础设施（operation_manager / compact_drivers /
api_sessions / ws）。旧客户端原样可用；不再凭 HTTP 200 判压缩成功。

- 新增 `bridge/operation_manager.py`：SQLite `operations`/`session_seq`（跨重启
  持久化）、严格状态机（accepted→queued→running→终态；终态不跳回 running；
  `unknown` 仅凭可靠取证改判终态）、同 session compact 幂等/单飞（Idempotency-Key
  严格幂等；活跃复用；unknown 未解决时复用且不启动新任务）、terminal_future、
  后台 task 包装与异常兜底 `operation.internal_error`、启动恢复
  `recover_on_startup`。
- 新增 `bridge/compact_drivers.py`：统一 `run_compact_for_session` 分派。Kimi
  native 用 wire.jsonl 增量观察 `full_compaction.begin→complete/cancel` 得真实终态
  （cancel 提取 error.message/providerCode；240s 无证据 → unknown）；Kimi SDK
  `bridge_owned` 显式 `driver.capability_unsupported`（不再假成功）；Claude/Codex
  过渡实现（wait_for + returncode 检查，Wave 2 替换为长驻栅栏/item 终态）。
- `bridge/api_sessions.py`：`:compact` 支持 `Prefer: respond-async` / body
  `{"async":true}` / `Idempotency-Key`；旧客户端 25s `asyncio.shield` 窗口
  （超时 HTTP 200 + 40990，后台不取消）；失败统一 HTTP 200 + 数字业务码
  （40910 空历史、40911 不支持、40912 忙碌/冲突、40913 外部占用、
  40991 失败、40992 unknown）。新增
  `GET /sessions/{id}/operations/{opid}`（会话归属校验，40404）。
- `bridge/ws.py`：`broadcast_session_ops` 为每 op 分配持久化递增 `sequence` 并走
  `transcript.ops` 管道；`transcript.reset` 后补发未终结 operation +
  session.status/context.usage 快照（不改原 reset 字段）。
- `bridge/main.py`：startup 恢复未终结 operation（wire offset0 续读；无证据 →
  unknown），shutdown 干净取消后台 task。
- 测试：`test_opmgr_*` 覆盖状态机/幂等/unknown 拦截/异步立即返回/25s 超时后台
  续跑/数字错误码/sequence 与 v2 帧形/native wire 观察器。

## [1.7.21] - 2026-12-25

**FIX-NATIVE-SUBAGENT-BROADCAST：子代理 watcher 同源 never-awaited 丢事件。**

1.7.20 修了 `native_turn_events` 的广播缺陷，但同类问题仍在
`bridge/native_subagents.py`：`_run` 用 `asyncio.to_thread(scan_once)` 扫盘，
工作线程无运行中事件循环，`_dispatch` 里 `get_running_loop()` 抛
`RuntimeError` 被吞 → 广播协程 never awaited，**原生子代理事件实际全部丢弃**
（12-25 重启后日志仍有 3 条 `coroutine
'NativeSubagentWatcher._default_broadcast' was never awaited`）。

修法同 1.7.20：`scan_once` 只读盘返回 batches（默认不广播，`dispatch=True`
保留旧式同步调用）；`_run` 回到事件循环 `await self.dispatch(batches)`。

新增回归测试 `test_run_loop_awaits_async_broadcast`（已验证：改回旧行为该测试
必红）。`tests/test_native_subagents.py` + `test_native_turn_events.py` 13 项全过。

## [1.7.20] - 2026-12-24

**FIX-NATIVE-TURN-EVENTS-BROADCAST：1.7.19 的广播在线程里被静默丢弃。**

1.7.19 重启后桥日志出现 `RuntimeWarning: coroutine 'NativeTurnEventWatcher._default_broadcast' was never awaited`：`_run` 用 `asyncio.to_thread(scan_once)` 扫盘，工作线程没有运行中的事件循环，`_dispatch` 里 `get_running_loop()` 抛 `RuntimeError` 被 `except RuntimeError: pass` 吞掉，广播协程从未 await——功能实际未生效。

修法：`scan_once` 只读盘返回 batches（默认不广播）；`_run` 里回到事件循环 `await self.dispatch(batches)`。新增回归测试 `test_run_loop_awaits_async_broadcast` 断言异步广播确实被 await。

测试：`tests/test_native_turn_events.py` 7 项全过。

## [1.7.19] - 2026-12-24

**FIX-NATIVE-TURN-EVENTS：native 会话失败时客户端无限转圈（~11 分半才报错）。**

背景（owner 12-24 实证 `session_8c960a94`）：选 `unwalled/deepseek-aideepseek-v4.1-flash-1214`
发送后客户端一直转圈、无任何错误提示。wire 实测：原生 CLI 对 429/5xx 内部
反复重试（两次尝试间隔恰好 600s，整轮 689s/700s），期间 prompt 一直报
`running`；成功 turn 仅 4s。

根因：native 会话走 `kimi_native_proxy`，桥只做 HTTP 透传，**没有任何 WS
广播**；客户端只能靠 15-30s 一次 `/prompts` 轮询，而原生侧 prompt 在重试
期间始终 `running`。SDK 路径不同：`kimi_sdk_backend._turn` 失败会直接
`broadcast_ops(llm.failed + turn.upsert failed)`。

修法：新增 `bridge/native_turn_events.py`，按字节偏移增量 tail 各 native
会话的 `agents/main/wire.jsonl`（排除 SDK/bridge_owned 会话，避免重复）：
- `step.end` finishReason=error → 立即广播 `llm.failed`（提前结束转圈，
  不等重试耗尽）
- `turn.ended` reason=failed → `llm.failed` + `turn.upsert{state:failed,error}`
- `turn.ended` completed/cancelled → `turn.upsert{state:completed|cancelled}`

帧形与 SDK 路径一致，客户端 `WsClient.kt`（`llm.failed` / `turn.upsert`）
零改动可直接消费。启动基线：历史 wire 内容不补发；半行缓冲 + 事件去重。

测试：`tests/test_native_turn_events.py` 6 项全过；桥全量 644 passed
（11 failed 为既有基线红，stash 对照一致，与本改动无关）。

## [1.7.18] - 2026-12-24

**FIX-POOL-CACHE-REVISION：后台新授模型后桥一直报 MODEL_NOT_ALLOWED。**

背景（owner 12-24 实证）：在账本后台给 `kimi:deepseek-aideepseek-v4.1-flash-1214`
授了 allow，客户端会话 `session_8c960a94` 发送仍返回
`model 不在本 realm 允许集（MODEL_NOT_ALLOWED）`。账本侧授权正常，桥的
`_fetch_pool('kimi')` 直连账本也能拿到该模型——问题在桥内存缓存。

根因在 `bridge/model_pool_cache.py:_version_changed()`：TTL 窗口内做
「cheap 对账」时只比 `policy_version`，而 `policy_version` 只在 realm
策略模式（OPEN/ALLOWLIST）切换时才 +1，**增删授权行不改它**。于是 TTL
内的每次校验都认为「没变化」返回旧快照，新授权要等进程重启才生效。
（且因为 `refresh_if_due` 的 TTL 内分支比 version 不符就提前 `return snap`，
后半段的 `revision` 比对路径根本走不到。）

修法：`_version_changed()` 改为 `policy_version` 或 `revision` 任一变化即
刷新。`revision` 覆盖 catalog/grants/policy 三表时间戳水位，是授权变更的
正确信号。

新增回归测试 `test_grant_change_same_policy_version_refreshes`：同一
`policy_version` 下仅 `revision` 前进（新授权），校验必须立刻放行。

测试：`tests/test_model_pool_cache.py` 42 项全过。

## [1.7.17] - 2026-12-21

- **FIX-NATIVE-MODEL-PREFLIGHT：发送前模型可用性校验，明确 400 替代 502**
  （owner 实测会话 `session_c23780c9` 选 `unwalled/auto:cc-main` 报 502 且
  不落盘）：`bridge/api_sessions.py` 在原生代理 `_model_gate` 之后、
  `kimi_native_proxy.send_prompt` / `create_session` 之前校验显式 model
  是否在 `kimi_sdk_config.kimi_declared_model_keys()`（native config +
  kimi overlay）内；不存在直接 HTTP 400 + `code=40012`、
  `data.status="model_not_on_host"`，msg 指明目标机与模型，不再转发原生
  产生 502。裸 `auto:*` 保持由 `kimi_native_proxy` 剥离走默认路由；
  declared 返回 `None`（配置不可读）时宽松放行。
- **FEAT-CRED-SYNC-NATIVE：授权 kimi 模型自动增量同步进原生 `config.toml`**
  （`bridge/cred_sync.py`）：kimi overlay 收尾后把本桥已授权且 enabled 的
  provider/model 增量合并进 `kimi_sdk_config.native_config_file()`，本机已有
  同名 `[providers.*]`/`[models.*]` 绝不覆盖；撤销授权仅移除本桥此前写入且
  未被用户改动的表（`DATA_DIR/kimi_native_sync.json` 记录 managed 键摘要）；
  写前 `config.toml.bak-credsync-<ts>` 备份、tmp + `os.replace` 原子写入、
  0600；TOML 损坏时备份后跳过，绝不覆盖。合并后调用
  `ensure_sdk_share_dir()` 保持 SDK share 同步。默认开启，可用
  `KIMI_CRED_SYNC_NATIVE=0` 关闭。

## [1.7.16] - 2026-12-21

- **FIX-HOOK-RESULT-USER-ECHO：修复桌面端用户消息总排在最尾部**：
  Kimi Code 原生 `wire.jsonl` 会把 `UserPromptSubmit` / `SessionStart` hook 的
  `<hook_result>…</hook_result>` 拼在用户 prompt 前，并把后台任务 `<notification>`、
  `<skill-loaded>` 技能注入当 `role=user` 落盘。桥原样透传导致客户端历史文本与本地
  回显（echo）永远匹配不上，未确认回显被排序逻辑堆到列表末尾并误标「未送达」。
  - `wire_canonical.py` 新增 `clean_user_display_text`：剥离开头的 `<hook_result>` 块，
    过滤纯 hook / notification / skill-loaded 注入项；`context.append_message` 与
    `agent.message.appended` 双通道统一清洗。
  - `api_interactions.py`：`aggregate_turns` 对 canonical / SDK / Codex / Claude 历史
    同样剥离 `<hook_result>` 并跳过清洗后为空的纯注入 user 项，防止空 user 项撑出空 turn。
  - `wire_warmup.py`：磁盘解析缓存 `_PERSIST_VERSION` 1 → 2，旧格式缓存自动失效重扫。
  - 回归测试：`test_wire_canonical.py`、`test_api27_interactions.py` 各 +1 用例。

## [1.7.15] - 2026-12-19

- **FEAT-UNIFIED-SUBAGENTS：全 CLI 子代理统一接入（桌面端零改动消费）**：
  此前仅 Kimi SDK 发射 `subagent.started/event/finished`，原生 Kimi、Claude Code、
  Codex CLI 均缺失。新增通用状态机 `SubagentOpsTracker`（`bridge/claude_subagents.py`），三条链路统一产出
  与 Kimi SDK 完全同构的 `subagent.*` WS ops 与只读 `/agents/{aid}/turns`：
  - **原生 Kimi（`:58627`）**：新增 `bridge/native_subagents.py`，挂到
    `kimi_native_watcher` 启停生命周期；按字节偏移增量 tail
    `<session_dir>/agents/<aid>/wire.jsonl`（含半行缓冲、inode/截断检测、
    符号链接防逃逸），兼容 v1.1 `{"timestamp","message"}` 与 v1.5 扁平
    `context.append_loop_event` / `turn.ended` 两种方言，元数据回退读 `state.json`；
    REST 只读转录复用 `kimi_native_proxy.list_agent_turns`（不可达回退本地 wire）。
  - **Claude Code（`:9100`）**：`translate.py` 识别 `Task` / `Agent` 工具，
    摘要取 `input.description`（不再截断原始 JSON）；`toolUseResult.status`
    为 `async_launched` 时工具帧保持 `running`，在 `Translator` 内按 stream-json
    `session_id` 自动绑定 tracker 并自起有界后台轮询
    `<sid>/subagents/agent-<aid>.jsonl`（`.meta.json` 的 `finished:true` 或
    末行 `end_turn`）直至发出 `subagent.finished`（无需改动 `claude_proc.py`）；
    同步 `completed` 直接闭合生命周期。新增 `bridge/claude_subagents.py`
    归一子代理转录供 `/turns` 分页。
  - **Codex CLI（`:9101`）**：`CodexTranslator` 与 `codex_backend._on_notification`
    处理 `collabAgentToolCall` / `subAgentActivity` 及 `thread/started.parentThreadId`
    （含 rollout `thread_spawn` 兜底），建立子 `threadId → 主 threadId` 路由；
    子线程 `turn/*`、`item/*`、`tokenUsage` 全部归入父会话 `subagent.*`，**不再
    把子线程内容广播进主对话，也不在会话列表中生成独立子会话**；补全
    `_item_to_message` 对 `commandExecution`、`reasoning`、`collabAgentToolCall`
    的映射。新增 `bridge/codex_subagents.py` 经 `thread/items/list`（或 rollout
    jsonl 回退）提供子代理 turns。
  - **异步子代理状态机加固（二审回归修复）**：
    - Claude 后台轮询绑定 `_turn_epoch` 与 `turn_open`（含真实 user prompt 回显
      即时推进代际）：子代理运行期间用户发起新主轮次或 30min 轮询超时时，
      仅发 `subagent.*`，绝不广播 `turn.upsert(completed)` 或 `work_changed(False)`
      覆盖新主轮次；绑定前的 `Agent`/`Task` `tool_use` 暂存并在 `session_id`
      绑定时回灌；`meta.finished` 时冲刷 `buf` 中无换行末行 JSON（幂等去重），
      最终报告与 usage 不丢失。
    - Codex 主轮次 `turn/completed(completed)` 不再 `flush()` 终结异步子代理
      （仅 `failed`/`cancelled` 按中断语义终结）；支持同一 `agent_id` 经
      `sendInput`/`resumeAgent`/`followupTask` 或新 `turn/started` 多轮续跑
      （`SubagentOpsTracker.restart` 重新发 `subagent.started`，忽略迟到旧轮次
      `turn/completed`）；`register_child` 保留首次 spawn 的 `parent_tool_call_id`，
      嵌套 `wait`/`sendInput` 不再覆盖主会话原始工具帧外键。
  - 测试：新增 `tests/test_native_subagents.py`、`tests/test_claude_subagents.py`、
    `tests/test_codex_subagents.py`（含上述跨主轮次、多轮续跑、无换行末行等回归）。

## [1.7.14] - 2026-12-19

- **产品化：codex 桥模型策略去私货（PRODUCTIZE-CODEX-MODEL-POLICY）**：
  移除 v1.7.13 应急热修中的私有路由别名、促销时段硬编码与 FreeLLMAPI `/v1/models` 探测。
  - 模型解析顺序固定为：**显式 `model` > `runtime_config.model_routing` > 不传 `model`（跟随 CLI `config.toml`）**；
    默认空配置完全不干预，源码不含任何私有模型名。
  - 新增通用纯函数引擎 `bridge/model_routing.py`：支持 `timezone` / `days` / 跨午夜小时窗，
    非法配置记 warning 并安全回落为不干预。
  - 模型被上游拒绝（model not found / invalid model 等）时：明确上报模型来源与原始错误、
    复位 `busy` 并广播 `turn.upsert failed`，绝不静默切换硬编码模型。
  - `list_models()` 跟随 `model_routing.default` 或 CLI `config.toml`，不再编造私有 provider。
  - 测试：`tests/test_offpeak_model.py` 改为通用路由与拒绝语义测试（不再断言私有模型名）。

## [1.7.13] - 2026-12-19

- **修复 codex 夜间/周末窗口盲发已下线模型 `auto:146codex` 致工人空交付**：
  FreeLLMAPI 网关已下线 `auto:146codex` 路由组，但 `_offpeak_model()` 在每日 23:00-09:00
  及周末仍强制指定该模型，导致 `turn/start` 报 `Profile '146codex' not found` → `empty_delivery`。
  新增 `_available_offpeak_model()`：经网关 `/v1/models`（60s 缓存）确认候选模型存在才使用，
  缺失时回退 `auto:codex`；`list_models()` 同步返回实际可用模型。回归测试 3 条。

## [1.7.12] - 2026-12-18

- **BACKLOG B1 修复：`/api/v1/version` 不再永远报 1.0.0**（`bridge/__init__.py`）：
  去掉手写静态常量 `__version__ = "1.0.0"`，改 `_resolve_version()`——优先读同仓
  `pyproject.toml` 的 `[project].version`（避免被仓库残留旧 `cotyk_bridge.egg-info`
  的 1.0.0 污染），读不到再退 `importlib.metadata`，再不行 `0.0.0+unknown`。
  `/api/v1/version`、`/api/v1/server-info` 同步正确。回归测试 2 条。
- **用户手动新建 kimi 会话优先走原生服务（NATIVE-FIRST-CREATE，方案 A）**：
  1. **原生优先创建**（`bridge/api_sessions.py`、`bridge/kimi_native_proxy.py`）：
     `POST /api/v1/sessions` 在 kimi 后端且无 `metadata.dispatch_id`、非
     `metadata.worktree=true` 时，优先调原生 `:58627` `POST /api/v1/sessions`
     （新增 `kimi_native_proxy.create_session`：只传 `workspace_root`，不传桥侧
     sha1 `workspace_id`；透传非空 `title`、`model`（剥 `auto:*` 别名）、
     `permission_mode`、`plan_mode`）。原生建档成功后写桥 meta
     `origin="bridge_native"`、`native_id`、`native_workspace_id`（`wd_*`），
     对外列表/详情 `origin` 统一归一为 `"native"`。
  2. **严格防双 ID / 防空壳回落**：仅连接未建立、请求未发出
     （`NativeProxyError(status=None, request_sent=False)`，如 ECONNREFUSED）
     才回落原 SDK 路径（`origin="bridge_owned"`）；原生 4xx 参数拒绝直接透传
     错误不回落；5xx / 网关超时 / 读取超时（`request_sent=True`）先经
     `kimi_native_proxy.list_sessions` 按 `workspace_root` + `created_at` 对账，
     命中已建档则采用原生 ID，未查到或对账失败一律返回 502/503（`50201`/`50302`），
     绝不静默新建 SDK 会话造成双 ID。
  3. **全链路原生路由**：`is_native_session` / `_route_native_prompt` 对
     `bridge_native` 直接短路认定为原生会话（原生暂时不可达也回 503，绝不跌回
     SDK）；`prompts`/`steer`/`abort`/`undo`/`fork`/`compact`/`archive`/`restore`
     全部走原生代理；`kimi_sdk_backend._SdkHandle.ensure` 新增 `bridge_native`
     空壳防御。存量 `bridge_owned`（`context.jsonl` 布局）与派工/worktree 会话
     保持 SDK 路径不变。
  4. **列表合并与去重**：`GET /api/v1/sessions` 对 `bridge_native` 合并原生
     `activity`/`pending_interaction`/`last_turn_outcome`/`last_prompt`，保留桥侧
     `title`/`dispatch_id` 等 meta，meta 与原生档案扫描按 ID 去重。
  5. **灰度开关**：`bridge/runtime_config.py` 新增 `kimi_native_first_create`
     （默认 `True`，支持 `config.json` / PATCH；env `KIMI_NATIVE_FIRST_CREATE=0`
     优先关闭）。`contracts/openapi.yaml` 补充 `origin` 行为说明。
  6. **测试**：新增 `tests/test_native_first_create.py`（15 例，覆盖原生建会话、
     prompt/undo/compact 原生路由、派工/worktree 保持 SDK、env 开关、连接拒绝回落、
     5xx/超时防双 ID 与对账采用、4xx 透传、列表去重合并、存量 `bridge_owned` 隔离、
     SDK 空壳防御）。

## [1.7.11] - 2026-12-18

- **kimi 子代理事件解析修复 + 只读子代理 turns 端点**（FIX-SUBAGENT-TURNS）：
  1. **`_subagent_ops` 内层事件类型/usage 修复**（`bridge/kimi_sdk_backend.py`）：
     kimi-agent-sdk 0.0.6 `SubagentEvent` 的 `model_dump()` 经 `field_serializer`
     输出无 `type` 的裸 payload（`StatusUpdate` 只剩 `context_usage` 等键，
     `TurnEnd` 为 `{}`），且首条事件在 `subagent.started` 后提前 return，导致
     `subagent.event` 的 `event_type` 恒 `""`、首条 `StatusUpdate` 的 usage 丢失、
     嵌套 `TurnEnd` 无法即时收尾。现优先取 `type(msg.event).__name__` 作为
     `inner_type`（dict/无名才回落 `inner["type"]`），首条事件在发
     `subagent.started` 后继续发 `subagent.event` 并累积 usage；嵌套 `TurnEnd`
     即时发 `subagent.finished`（若为首条则先发 `started`），`flush_subagents()`
     不重复补发。
  2. **只读子代理 turns 端点** `GET /api/v1/sessions/{session_id}/agents/{agent_id}/turns`
     （`bridge/api_interactions.py`、`bridge/kimi_native_proxy.py`）：
     对齐原生 kimi-web 点开子代理卡片的只读交互。`agent_id=main` 委托
     `get_turns`（`/agents/main/turns` 行为不变）；`agent_id` 白名单
     `[A-Za-z0-9_-]{1,64}` + `resolve()` 目录约束（拒绝路径穿越，非法 40001）；
     native 会话经 `kimi_native_proxy.list_agent_turns` 转发原生（不可达回落
     本地 wire，原生 HTTP 错误透传）；桥/SDK 会话直读
     `<session_dir>/subagents/<aid>/wire.jsonl`（无 wire 回退 `context.jsonl`，
     兼容 `<session_dir>/agents/<aid>/wire.jsonl`），复用 `aggregate_turns`
     与条数 + 600KB 字节双上限 / `before_ordinal` 分页，turn 附
     `agent_id` / `readonly: true`，`meta.json` 透传至 `data.meta`；
     不存在返回 `code=40404`。`contracts/openapi.yaml` 已登记。
  3. **SDK wire/context 消息帧解析**：新增 `_sdk_message_file_to_records` /
     `read_subagent_turns`（`bridge/kimi_sdk_backend.py`），把 kimi-cli SDK
     协议帧（`TurnBegin`/`ContentPart`/`ToolCall`/`ToolResult`）与 OpenAI
     消息行 `context.jsonl` 归一为 canonical 记录（user/assistant/thinking/tool）。

## [1.7.10] - 2026-12-18

- **工作区可新建（在主机目录上登记）**：客户端「新建到」选择器原来只能选已有会话聚合出的
  cwd（`/workspaces` 从会话 meta/jsonl 的 cwd 聚合），无法在主机上选一个新目录建工作区，
  导致「一个项目一个工作区」做不到。新增 `POST /api/v1/workspaces {path}`：把主机上
  已存在的绝对路径登记进桥配置 `config.json.workspaces` 清单（runtime_config 新字段
  `workspaces`，PATCH 白名单放行；幂等）；`GET /api/v1/workspaces` 把该清单并入列表
  （`session_count` 可为 0）。之后在该目录建会话时 `workspace_id=workspace_id_of(cwd)`
  自然归入同一工作区。`GET /api/v1/workspaces` 的 codex 分支（thread/list 聚合）暂未并入清单。
  openapi.yaml 补 `POST /api/v1/workspaces`；契约测试 test_workspaces_create_registers_dir。

## [1.7.9] - 2026-12-18

- **kimi SDK 后端 turn 失败可观测 + 状态自愈**（2026-12-18 排查：桥 9102
  kimi-agent-sdk in-process 后端，会话 9557653c-61e7-46e5-89dc-542999120a96
  实证——00:47:59 最后一轮正常输出后，08:54/08:55/08:59 三次
  `POST /prompts` 全部返回 HTTP 200，`audit.jsonl` 只有 `write` 事件、
  **没有任何 `turn_end_audit`**，`wire_activity.jsonl` 只有 size=0 的 running，
  `context.jsonl` 只追加 user 行、零 assistant/零 tool/零日志，客户端表现为
  "发消息没反应"。根因三处，均在 `bridge/kimi_sdk_backend.py`）：
  1. **失败可观测**：`_turn()` 异常路径（非取消）此前只 broadcast
     `turn.upsert failed`，不写日志、不落 audit、不落 jsonl——SDK 抛任何
     `SessionStateError`/`LLMNotSet`/provider 异常客户端与运维都查不到。
     现补 `log.exception("kimi turn failed sid=%s")` 写 uvicorn 日志 +
     `audit.log_event(event="kimi_turn_failed", ...)`（参考 `kimi_turn_timeout`
     写法，全 try/except 不阻断收尾）；异常路径同样由 `_turn` 收尾执行
     `turn_end_audit`。
  2. **SDK 状态自愈**：`_SdkHandle` 新增 `session_unavailable()`（session
     `_closed`/不可用）与 `_ensure_args` 记账；`_consume()` 消费 SDK wire 流时，
     若 `Session.prompt()` 抛 `SessionStateError`（类名 SessionStateError 且
     msg 含 "already running"/"closed"）或 session 已关闭 → 关闭旧 Session
     （`handle.close()`）+ `ensure_proc` 重建 + 重试 prompt **一次**；重试仍
     失败才向上抛走第 1 条可观测失败路径。`_SdkHandle.ensure()` 记录
     `_ensure_args` 供自愈重建复用。
  3. **send() 失同步自愈**：`KimiSdkSession.send()` 此前只看内存 `self.busy`
     决定 running/queued。现 `busy=True` 但 `self._task is None or
     self._task.done()`（进程内状态失同步）时复位 `busy=False` 直接起新轮，
     而不是把 prompt 排进永远没人消费的 queue。
  4. **LLM 重试/失败可见**（A4，wire 类型实证自
     `kimi_cli/wire/types.py`）：`_MessageAggregator.feed()` 新增
     `StepRetry` 分支 → 结构化 `{"op":"llm.retry","attempt":n,"max":m,
     "step":…,"wait_s":…,"reason":<error_type>,"status_code":…}` op 广播
     （step 内 LLM 重试客户端可见）；turn 级终态 LLM 异常（provider 错误/
     429/超时等 SDK 未发 StepRetry 的信号）在 `_turn` 失败路径补
     `{"op":"llm.failed","reason":<ExcType>,"error":…}` op + 既有
     `kimi_turn_failed` 审计——ws 断线重连后可从 transcript/状态接口查到。
  5. **子代理可见**（A5）：`SubagentEvent` 除原样 `{"op":"subagent"}` 转发
     （兼容旧客户端）外，新增结构化 `subagent.started`/`subagent.event`/
     `subagent.finished` op（带 agent_id/subagent_type/
     parent_tool_call_id/状态）。**子代理 token 窗口用量 wire 可见**：
     子代理嵌套事件流含 `StatusUpdate`（context_usage/context_tokens/
     max_context_tokens/token_usage），随 op 的 `usage` 字段按 agent_id
     累积带出，客户端可显示每个子代理"分窗口"。数据源限制：SDK wire 的
     `TurnEnd` 无负载、无法区分主/子代理轮次，未收到子代理 TurnEnd 的实例
     由 `_turn` 收尾统一补发 `subagent.finished`。
  6. **busy 一致性**（A3）：`_turn` 失败/队列续跑失败分支在 broadcast
     `turn.upsert failed` 前先复位 `busy=False`/`_task=None`——广播与
     `GET /sessions/{id}` 读到的 busy 不再有失同步窗口；busy 只在 `_turn`
     真正结束时复位。
  HTTP 契约不变（仍 `200 {"status": "running"|"queued"}`），新增 op 仅
  WS/transcript 追加，无新依赖。
  新增 `tests/test_kimi_sdk_backend.py` 8 项单测：失败落
  `kimi_turn_failed` 审计并复位 busy/不残留队列、SessionStateError 自愈重试
  成功、busy+done 任务直接起新轮、正常轮仍产生 `turn_end_audit`（不回归）、
  StepRetry→llm.retry、终态异常→llm.failed、子代理结构化 op（含 token
  窗口）、嵌套 TurnEnd→即时 subagent.finished。

# Changelog

## [1.7.7] - 2026-12-16

- **账本凭证下发 → 桥落地 → CLI 生效全链修复**（2026-12-16 排查：管理台给
  kimi 提供方勾选授权主机后，桥每 5 分钟拉到 1 条凭证但不生效，六处根因）：
  1. **字段名不匹配**：账本 GET `/bridges/{route}/llm-credentials` 明文键是
     `auth_token`，且不返回 `token`/`env_key`/`updated_at`；`cred_sync` 此前
     只读 `cred.get("token")`（永远空）。统一 `_cred_token()` 取
     `auth_token or token`；`_digest()` 加入 token 的 sha256 摘要（绝不存
     原文），凭证轮换（含环境变量形态）必触发重新落地。
  2. **kimi 配置对 SDK 非法**：此前写的 provider 缺必填 `type`、model 缺
     `max_context_size` 且多写 SDK 不认的 `base_url`。`_apply_kimi` 现输出
     合法字段：provider 含 `type`（`extra.type` 优先，否则 wire_api 映射
     responses→openai_responses、缺省/chat→openai_legacy）；model 条目含
     `provider/model/max_context_size`（缺省 1048576）与 `capabilities`
     （过滤到 SDK 枚举，缺省 thinking）。
  3. **kimi 配置被覆盖**：`ensure_sdk_share_dir()` 每会话 spawn 从 native 重建
     冲掉 cred 写入。cred_sync 现把凭证定义的 providers/models 写 overlay
     清单（`DATA_DIR/kimi_cred_overlay.json`，0600），按当前授权集重算
     （取消授权/删除即移除对应 key）；`kimi_sdk_config` 的
     `build_sdk_config()`/`ensure_sdk_share_dir()`/`kimi_declared_model_keys()`
     合并 overlay（覆盖/追加 native）。
  4. **codex 配置路径**：`cli_config.CODEX_CONFIG_PATH` 忽略 `CODEX_HOME`
     （146 设 CODEX_HOME=/mnt/存储/codex/home 却写错位置）。新增
     `cli_config.codex_config_path()` 优先 `CODEX_HOME`，`_apply_codex` 改走
     该函数，测试仍可 monkeypatch `CODEX_CONFIG_PATH`。
  5. **codex env_key 确定性生成 + 重启载回**：账本不下发 env_key → 生成
     `CRED_<BACKEND>_<cred_id 去非字母数字前8>_API_KEY`；token 落
     `data/secrets.env`（0600）+ 进程 env。新增 `cli_config.load_secrets_env()`
     启动/spawn 载回 secrets.env，重启后 codex/claude 凭证不丢。
  6. **spawn 注入没接线**：codex_rpc/claude_proc/api_sessions/execution_registry
     四个 spawn 点此前直接用 `scrub_credentials_env()`（会删掉 `*_API_KEY`）。
     统一改走 `cred_sync.spawn_cli_env()`（配置值优先、桥凭证仍剔除、CLI key
     与 secrets.env 回注、claude overrides 叠加）。

## [1.7.6] - 2026-12-14

- **codex 会话 updated_at 活性真源转正**（task 8ed5a493）：`_find_rollout_path`
  档基目录三档兜底（`CODEX_SESSIONS_DIR` → `$CODEX_HOME/sessions` →
  `~/.codex/sessions`），146 只设 `CODEX_HOME` 时不再找错目录；`get_session`
  的 codex 分支返回 `updated_at` = rollout 档 mtime，并在异常时降级为 null
  而非 500。此前该分支不返回 updated_at，调度器活性判定只剩 worktree 兜底，
  读多写少的工人会话被 `attempt_silent` 误杀。

- **compact 独立 turn 语义（B 档）**（task d87656c7）：`/compact` 是独立 turn，
  压缩后不自动续接被打断的工作。压缩前若有活跃工作（原生 activity=turn 或
  桥 registry busy），响应 data 带 `prior_work_interrupted` / `prior_instruction`
  / `notice`（「压缩已完成，此前的工作未继续——请重新指示。」），并落审计
  事件 `session_compact_prior_work_interrupted`。此前该链静默中断，用户以为
  压缩完会接着跑。不注入隐式「继续：xxx」prompt。

## [1.7.5] - 2026-12-13

- **模型池下发链路两处断点**（客户端「模型池里没有 Auto Kimi、选什么都
  被拒」根因，服务端侧同步 v0.12.7）。

1. `_parse_grants` 只读 `model_id`/`model`，而账本 `/model-pool` 的
   `grants[]` 下发的是 `{realm_id, model_key, decision, enabled}`——
   **没有 `model_id` 字段**，于是每行都被丢弃，ALLOWLIST 读到空 allow 集，
   池里明确授权的模型反被判 `MODEL_NOT_ALLOWED`。新增 `_grant_model_id()`
   归一：`model_id` → `model` → `model_key` 去 backend 前缀。

2. 池条目/授权行未按本桥后端过滤。账本 `/model-pool` 是 realm 全量视图，
   `mac:kimi` 的 `/models` 因此混进 claude 的 `auto:cc-main`（选中 502）、
   以及同名模型借别的后端授权误放行。新增 `_filter_for_backend()`，
   在 `_parse_grants` 之前按 `model_key` 前缀过滤（解析会折叠掉后端信息）；
   缺 backend 字段的旧条目一律保留。

- 背景：服务端 `GET /model-pool` 此前只挂 `_authenticate`（账本 audience），
  桥短 token（aud=cotyk-bridge）一律 401，桥侧策略缓存永远为空，每次都
  走「无缓存且账本不可达，过渡期放行」——授予与 Deny 在发送路径上形同
  虚设。服务端 v0.12.7 改为桥感知依赖后，上述两处解析缺陷才暴露出来。
3. `/models` 池条目展示名改取 catalog `display_name`（人工别名如
   「Auto Kimi」），为空回落模型名——此前一律用模型名，账本里配好的别名
   到不了客户端下拉。
- tests：`tests/test_model_pool_cache.py` 新增 7 例（model_key 形态 allow/
  deny、后端过滤、旧格式兼容与优先级、展示名与回落）。

## [1.7.3] - 2026-12-07

- kimi SDK 桥 turn 看门狗按会话来源分流（owner 2026-12-08 裁定）：只看守
  **账本派工会话**（session meta `dispatch_id` 非空），默认 600s
  （`KIMI_SDK_TURN_TIMEOUT_S` 可调）——12-05 LEGACY_CARRY 僵死 8h 事故
  的防护保留在工人 lane。owner 手开普通对话默认**不设限**
  （`KIMI_SDK_USER_TURN_TIMEOUT_S`，<=0 关闭）：昨夜重活对话（整树重建+
  全量 pytest）单轮超 600s 被误杀 3 刀（审计 6ff5c4a9×2、2559b361×1），
  普通对话有人盯着、僵死可手动取消。超时事件审计 summary 增
  kind/dispatch_id 便于统计。tests 5 例（env 默认/路由/用户豁免/工人对照）。

- native 会话排队/详情会话 id 归一（FIX-PROMPTS-QUEUE-CANON）：`GET
  /sessions/{id}/prompts?status=queued` 与 `GET /sessions/{id}` 此前未
  像 `POST /prompts` 那样 `_canon_sid`（裸 uuid → session_ 前缀）。裸 id
  访问 native 会话时：registry 查无此键 + 转发原生 GET 404 → 队列空 /
  active null / busy false，客户端 reconcile 把实际已入原生队列的 prompt
  误标「未送达（服务端已丢弃）」，调度器/详情页误判空闲。归一同 _canon_sid
  后与 POST 端、与直连原生一致。tests/test_prompts_queue_canon.py 4 例。
- 已知边界（上游 kimi-code #3127）：native 会话「子代理跑任务中发消息被
  标已丢弃」根因在原生服务——`POST /prompts` 忙时入队（原生写
  `prompt.steered` 并回 `queued`），但该待处理 prompt 不出现在原生
  `GET /prompts?status=queued` 的 `queued[]`，仅当活跃 turn 结束才转为
  `turn.prompt` 进历史（本会话实测排队 55 分钟、3 条批量在 turn 结束后
  才执行）。客户端 reconcile 因「不在历史、不在队列、超 60s」误报
  「未送达」。桥如实透传原生队列视图，无法由桥侧修复；规避：忙时等待
  「工作中」信号（activity=turn）结束再发。详见 ~/task-ledger/backlog/
  upstream-kimi-3127-steered-prompt-dropped.md。

## [1.7.1] - 2026-12-07

### Fixed
- 桌面端「中断会话」HTTP 405（`{"detail":"Method Not Allowed"}`）根治：
  桌面 Api.abortSession 先 POST `:cancel`（v2.7.0 首选），仅 404 回退
  `:abort`、405 直接抛错；桥此前无 `:cancel` 会话级路由，Starlette 把
  路径按 `GET /api/v1/sessions/{session_id}`（路径参数 `[^/]+` 吞冒号
  后缀）部分匹配，方法不符回 405（Allow: GET 实测锁定，与 :abort 幸存
  无关注册顺序——FULL 命中恒胜 PARTIAL）。修复：`cancel_turn` 同函数
  挂 `/{session_id}/cancel` 与 `/{session_id}:cancel` 两式（同 handler
  同语义）；native 会话先行判定并代理转发原生 `:cancel`
  （`kimi_native_proxy.cancel_session` 内部对老版 CLI 回退原生
  `:abort`），错误映射与 `:abort` 端点同构（不可达 503/50301、5xx
  透传 HTTP+50201、原生拒绝透传原生 code+msg，绝不假成功）；bridge/SDK
  会话保持 registry interrupt 原语义——修复前 `/cancel` 对 native 会话
  恒 `ok:false` 的假成功一并根治。
- 冒号动作覆盖审计：App 会调的 `:compact`/`:fork`/`:undo`/`:archive`/
  `:restore`/`:delete` 六动作桥侧路由齐全（TestClient 实证无 405），
  仅 `:cancel` 缺失，已补齐。
- tests/test_session_cancel_routes.py：11 例——两式 openapi 共存、
  `:cancel` 不再 405 且与 `/cancel` 同响应、busy 桥会话双式真 interrupt、
  native 转发成功/不可达 503/5xx 透传/业务错误码透传。

## [1.7.0] - 2026-12-07

### Fixed
- NATIVE-ACTIONS：kimi native 会话动作端点按 :abort 模式（581fec8）补
  代理转发，根治 owner 实测「/compact 都不行」——修复前 :compact/:fork/
  :undo 对 native 一律 40911「kimi 会话不支持」，:archive/:restore 只写
  桥 meta 半生效（桥列表消失但原生/CLI 侧依旧）。原生（kimi-code CLI
  2.7.x，openapi+探针会话实测）支持 :compact（wire 落
  full_compaction.begin/complete + context.apply_compaction）、:fork、
  :undo（只收 turn_id，桥 count 映射为倒数第 N 轮）、:archive 与
  /sessions:restore（幂等），现全部转发真生效；原生拒绝（HTTP 200 包
  业务错误码，如 compact 空历史 40910、undo 越 compaction 边界 40911）
  透传原生 code+msg，绝不假成功。:delete 原生为硬删除（不可恢复）与桥
  软删除语义不同构，刻意不转发（代码注释记档）。SDK bridge_owned 会话
  保持显式 40911 拒绝不变。
- 新增 bridge/kimi_native_proxy.py：run_session_action / restore_sessions
  （逐项 ok:false 折叠为错误）/ list_turns / _checked 统一错误语义；
  bridge/api_sessions.py：_native_action_call 共享转发+错误映射
  （503/50301、5xx→50201、4xx 与 200 包错误码透传原生 code）。
- tests/test_native_actions.py：25 例覆盖转发/拒绝/映射/回退/meta 一致性。

## [1.6.5] - 2026-12-06

### Fixed
- zcode 套餐/授权拒绝（`Start Plan package does not include …` /
  `active grant covers` / `Start Plan balance is insufficient`）此前被
  shim 包装成 assistant 文本（error=None），codex 与桥都当正常完成，账本
  判 empty_delivery 白烧 attempt（1831755f 508 次实证）。现判为
  turn 失败：不自动续跑（同模型重试必然再失败，与 429 冷却不同），
  log.error 明确报原因并发射 model_auth_rejected 事件交人工处置。
  网关侧 auto:codex / auto:146codex fallback 经实测正常（落到
  Qwen4-35B-A3B），本修的是「假成功」而非回退链。

## [1.6.4] - 2026-12-05

### Changed
- codex 桥默认模型由网关 `auto:codex` 链切换为 `auto:146codex` 链：
  夜间/周末免费窗口（`_offpeak_model`）与 app 模型下拉唯一选项
  （`list_models`）同步切换。146 的 codex CLI 默认模型
  （CODEX_HOME/config.toml）已先行改为 `auto:146codex` 并实测通过
  （路由 zcode146-5.4）。

## [1.6.3] - 2026-12-05

### Changed
- codex 桥夜间/周末窗口（东八区 23:00–09:00 + 周末）默认模型改走网关
  `auto:codex` 路由组，不再直指单路由。实证：`zcode-glm-5.3-flash` 不在
  grant 内（shim 报 "active grant covers: GLM-5.4"，且以 error=null 假成功，
  工人零交付烧 attempts）；`glm_grant_broken` 开关的降级目标
  `kimi-for-coding` 为周额度，耗尽后 429 整周不恢复（146 全部 codex 工人
  503 停摆）。路由组首选仍是 zcode 免费额度，异常时由网关自动回退。

## [1.6.2] - 2026-12-05

### Fixed
- 9102 桥对「ACP 时代裸 UUID 桥自建会话」发消息续聊 500：路由漏到
  SDK 适配的旧会话，`messages/<sid>.jsonl` 旧档迁为 `.legacy.jsonl`，
  转录（预算内）前置进首条 prompt 携带进新上下文；读消息时旧档与新
  轮次合并、分页连续；会话自动命名取用户原文，不被整段历史污染。
  auto-name 断言收窄为仅对有原生证据的会话生效。

## [1.6.1] - 2026-12-04

### Fixed
- kimi SDK 路径 LLMNotSet 复发根治（第三方 provider 别名被误改写）：
  `_SdkHandle.ensure` 的模型名正典化旧口径为「名字无 `/` 一律补
  `kimi-code/` 前缀」（1.6.0 前 X1 初修）。第三方 provider 别名如
  `auto:kimi` 含冒号不含斜杠，被改写成 `kimi-code/auto:kimi`——
  `config.models` 无此键 → `create_llm` 回落空 `LLMModel` → 返回 None →
  `KimiSoul._turn` 首行 `raise LLMNotSet()`，桥侧报
  「kimi turn 失败: LLM not set」。用户侧表现为「明明配好了 LLM 却提示
  没设置」，且首轮（空 model 走 default 命中）正常、后续每轮带显式
  model 必失败。
  新增 `kimi_sdk_config.canonical_model_key`：**先在 native config 声明键
  里精确命中，命中不到才试官方命名空间补前缀**；两者都无则原样透传，
  交由 SDK 报明确错误。`kimi-for-coding` → `kimi-code/kimi-for-coding`
  初修语义保留。

### Validation（2026-12-04 本机实测）
- 直调桥 `_SdkHandle.ensure` 复现：`auto:kimi` 修复前 llm=None（LLMNotSet），
  修复后 llm=OK(model_name=auto:kimi)；`kimi-code/auto:kimi` 修复后不再被
  构造（原名已精确命中）。
- 端到端 `Session.prompt`：`auto:kimi` 修复后正常发出请求（返回网关 429
  限流，属网关 key 容量问题，非本 bug）。
- `python -m pytest tests/test_kimi_sdk_backend.py` → 23 passed（新增 5 条
  canonical_model_key 回归用例）。

## [1.6.0] - 2026-12-01

### Fixed
- X1 kimi 桥 SDK turn 零产出根治：Windows 下 sdk-share/sessions 的
  junction/符号链接对 pathlib mkdir/stat 抛 WinError 448「路径不受
  信任」，`Session.create` 在 sessions_dir 下建目录即炸、turn 从未
  真正执行（日志仅见「引擎选择=SDK」无任何 spawn/turn 记录，
  context_tokens 恒 0）。`_link_sessions` 按平台分流——POSIX 保留
  符号链接同店；Windows 用真实目录（SDK 转录落 sdk-share 自有
  sessions，native 档案读径 wire_canonical/kimi_native_listing 直扫
  ~/.kimi-code/sessions 不受影响），并先摘除历史坏 junction。
- `GET /sessions/{id}/messages` 对 shim 未链 native 的会话 500：
  `find_session_dir` 返回 None 时先算 `_dir / "agents" / ...` 触发
  TypeError——改为 None 安全，回落 SDK 转录/空页。
- `GET /sessions/{id}` usage.context_tokens 对 kimi SDK 会话恒 0：
  真源是 SDK 转录 context.jsonl 的 `_usage` 簿记行（新增
  `sdk_context_usage`），jsonl_store（claude 转录）取不到时回落。
- `read_sdk_context` 丢 user 消息：SDK 转录 user 行 content 为纯
  字符串（assistant 为块列表），原只按块列表解析整体丢弃——补
  字符串归一，user/assistant 双侧消息均可见。

### Validation（X1 端到端，2026-12-01）
- POST /sessions（metadata.cwd）→ POST prompts
  （model=kimi-code/kimi-for-coding）→ context_tokens=9217/9218、
  messages 含真实 user/assistant 回复（"1+1等于2"/"你好"）。

[1.6.0] - 2026-11-30

### Added
- 模型池三态策略（对齐服务端 OPEN/ALLOWLIST/Deny 新政策，ChatGPT 评审
  定稿）：`model_pool_cache` 缓存扩展存 policy_mode / policy_version /
  grants(decision)；`check_model_allowed` 三态——OPEN 放行（显式 Deny
  仍拒 MODEL_DENIED）、ALLOWLIST 仅 enabled allow 集（否则
  MODEL_NOT_ALLOWED）、model 空不干预；Deny 优先于一切。旧账本未下发
  policy 字段时由 models 列表合成 allow 集按 ALLOWLIST 校验（v1.5.0
  语义兼容）。交互聊天 app→桥直连，桥是唯一执行前校验点（服务端仍是
  派单链权威，桥管交互链，此偏离评审"桥不承担授权"系有意）。
- policy_version 变化即刷新：60s 缓存窗口内每次校验先 cheap 对账版本，
  变了立刻整池重拉生效，不等 60s 周期；对账失败静默沿用缓存。
- `/models` 合并清单：池（policy_mode 标注、Deny 项不下发）+ 桥自报
  能力 + CLI 原生回落（codex model/list、claude/kimi settings env）；
  空池/OPEN 未配置时以 CLI 原生清单为主，池不可得回落纯原生清单
  （v1.5.1 前现状）。
- 能力上报 payload 带 backend 字段（各后端分别上报自己的 CLI 原生
  清单）；上报失败只记日志，不阻断桥启动（既有行为保留）。

## [1.5.1] - 2026-11-30

### Fixed
- native 会话 `:abort` 假成功修复：桥 abort 原先只查 registry，native
  会话（kimi-code CLI 原生服务）sess=None 直接返回 200 空信封，原生
  turn 继续跑、APP 停止按钮无效（owner 实测）。现先经
  `api_sessions.is_native_session` 判定（自 v1.4.1 `_route_native_steer`
  提取为 steer/abort 共用，避免复制漂移）并经
  `kimi_native_proxy.cancel_session` 转发原生
  `POST /sessions/{sid}:cancel`（kimi-code CLI 2.7.0+；原生 404 时回退
  `:abort`，与 app 端 isRouteUnsupported 回退语义一致）。
  响应映射：原生受理→aborted:true；不可达→503/50301；5xx→50201；
  4xx→40001 透传原生 msg。bridge/SDK registry 会话 interrupt 行为不变，
  非 native 未命中保持空成功。

## [1.5.0] - 2026-11-30

### Added
- 模型池缓存（pool-ledger）：`bridge/model_pool_cache.py` 每 60s + 按需拉
  账本 `GET /api/v1/model-pool`（revision 比对，未变续期免重建），缓存
  {realm→允许集}；账本不可达用最后缓存，无缓存则放行并 warn（过渡期
  宽松，代码标 tighten-later）。
- send 池校验：prompts 显式 model 不在本 realm 允许集 → 400
  MODEL_NOT_ALLOWED（native 代理与 SDK 两路径共用 `_model_gate`）；
  空 model 不干预（走默认链）。
- runner 能力上报：启动 + 每日把本桥 /models 清单（source=declared）
  POST 到账本 `/api/v1/runners/{runner_id}/model-capabilities`，
  runner_id=桥 route 名（仅配置 COTYK_LEDGER_URL 才启动后台线程）。
- `GET /models` 优先回账本池（本 realm 允许集）；池不可得回落现有
  settings.json env 实现（兼容旧 app）。
- 单测 `tests/test_model_pool_cache.py` 13 例：revision 比对、池外拒放、
  不可达回落、无缓存宽松过渡、能力上报 URL/body、/models 优先池与回落。

### Verified
- 2026-11-30（北京时间）：新增 13 passed；test_ledger_token/
  kimi_steer/kimi_native_proxy/kimi_parity_fixes 62 passed；
  contract 套件 11 failed 31 passed——基线 8e898e9 同样 11 failed
  （既有问题，与本次改动无关）。

## [1.4.2] - 2026-11-30

### Fixed
- native 代理路径权限模式记账改 keep-last：body 未带 permission_mode 时
  保持既有真值（旧规则空记 manual——诊断 curl/watcher 等无 mode 发送者
  把用户所选模式踩回每步确认，owner 多次改自动失效实证）；与 SDK 路径
  eff_mode 语义对齐。last_model 同理。

## [1.4.1] - 2026-11-29

### Added
- native 会话 steer 代理：`POST /sessions/{id}/prompts:steer` 在 registry
  未命中且会话为 native 时转发原生服务 `prompts:steer`（此前 native 会话
  一律回 40001 "no active turn to steer"，实时注入退化为排队提示）。
  200 包业务错误码不假成功（同 send_prompt 口径）；原生拒绝透传 msg；
  SDK 会话路径维持现状。真注入实证（kimi-code CLI 2.7.2）：busy 回合
  steer 后 wire.jsonl 出现 `prompt.steered`（activePromptId=当前回合
  prompt），回合结束即连续消费。

### Verified
- 2026-11-29 返工复验（北京时间）：proxy 23 passed、kimi_steer+steer
  16 passed；test_kimi_steer 三文件组合下 5 例 event loop 污染失败与
  全量 3 处 collection errors 均在基线 40d1d37 复现，属既有问题。

## [1.3.1] - 2026-11-29

### Fixed
- 图片发送'服务端已丢弃'双bug：①转发原生服务时 image 块方言翻译
  （source.type=base64→source.kind=base64，原生只认 kind，实测 40001）；
  ②原生 HTTP 200 包业务错误码（code!=0）时不再假成功——抛错透传 app，
  杜绝'桥说成功、消息实际没落地'。

本仓变更记录（SemVer，桥运行时版本见 `GET /api/v1/version`）。

## Unreleased

## 1.4.0 (2026-11-29)

### Added
- 桥→账本短期 capability token（ADR-REALM-v1 M4 桥侧落地，对接 p1-ledger
  `POST /api/v1/bridges/{route}/token:refresh`）：桥持 bootstrap 凭证
  （config.json `ledger_bootstrap_token` → 回落 `~/.claude-bridge/token`
  静态现状）首次对账本调用即换发 TTL≤900s 短期 token，之后对账本调用
  一律持短期 token（`bridge/ledger_token.py`）。
- 自动轮换：剩余寿命 < 1/3 TTL（按上次签发 expires_in 实测）主动刷新；
  刷新失败固定 30s 退避重试，旧 token 在服务端并存窗口内继续可用
  （过期后再宽限 10min），不断联、不熔断。
- 兼容期回落：账本未开 M4（refresh 404）→ 回落 bootstrap 静态 token
  现状不炸；404 状态缓存 5min 自动重探，账本升级无需重启桥。
- 凭证纪律：桥启动复核凭证文件 0600（token/bridge_id/host_ed25519.json，
  偏宽即收紧并审计 `credential_file_perm_fixed`）；token 永不落日志/审计；
  子进程（CLI agent）环境统一 scrub 桥凭证（`scrub_credentials_env`，
  ChatGPT 供应链项）——claude/codex/kimi ACP/managed exec/compact
  headless 五个 spawn 点全部接入，CLI 子进程 env 无桥凭证。

### Changed
- `host_token.HostTokenManager` 旧 token 回落路径改经 token:refresh 换短期
  token（原直读静态 token）；register 404 特判为"账本未开 M4"并同步
  兼容期缓存，避免注册风暴。

## 1.3.0 (2026-11-29)

### Added
- 会话级运行方式真源（session-runtime-state-01）：权限模式/模型不再是各客户端
  本地 Prefs 各说各话——每次 `POST /sessions/{id}/prompts` 被受理时把本次实际
  生效值写入 `session_meta`（`last_permission_mode`/`last_model`，默认空串=未知），
  `GET /sessions` 列表项与 `GET /sessions/{id}` 详情统一下发 `permission_mode`/`model`
  两字段（空串原样下发=未知，客户端自行回落）。claude/codex/kimi SDK 发送与
  kimi native 代理转发两条受理路径同口径记录；native 存量会话（桥从未代理过
  prompt）保持空值不臆测回填；旧格式 meta 档（无 last_* 键）读出空串、经 update
  回写自动补齐。

### Fixed
- kimi 防污染断言误炸：存量 native 会话经桥代理续聊后（meta 已建、origin 未打标、
  不在 SDK 注册表），第二条 prompt 被 auto-name 防污染断言误判 native 漏判而
  assert 失败、无法续聊——`last_permission_mode` 非空即"桥已代理过"铁证，豁免断言。

## 1.2.0 (2026-11-29)
- native 忙闲 watcher：原生 activity 翻面合成 claude 同款 WS work_changed 推送——app 目录徽章秒级实时（native-ws-watch-01，app 端零改动）
- turns 聚合保留 thinking/tool_call 类型（操作过程与正文分层渲染）
- interactions/prompts 原生透传（native 审批卡/活跃 prompt app 可见）
- kimi 裸 uuid 归一 session_ 正典 id（孪生会话消息黑洞根治）
- dist 构建链四处实证修复

### Added
- native 会话忙闲 watcher（kimi-native-watcher-01）：桥启动后台 asyncio 任务
  （仅 backend.is_kimi() 时启用）每 3~5s 取原生全量 activity 快照，与上一
  快照 diff，会话 activity 翻面（idle↔非 idle）即经 hub.work_changed 合成
  与 claude 款逐字段一致的 WS work_changed 推送——app 目录徽章实时翻面，
  修复"对话显示思考中了，目录还是空闲"（native 忙闲原由原生守护进程持有，
  桥只是旁观者，目录徽章只能靠列表轮询最长 5 分钟翻面）。原生不可达指数
  退避（3s 起步翻倍，上限 60s）+ warn 日志节流（每分钟至多 1 条），恢复
  自动回正常节奏；桥关闭 stop() 干净取消。app 端零改动。

## 1.1.0 (2026-11-28)

### Added
- native 会话续聊代理（kimi_native_proxy：转发 :58627，路由权威判定=档案目录存在）
- 列表/详情合并原生忙闲与待交互（双端"运行中"标识根治）
- /prompts 透传原生 active/queued（app 外部 turn 发现链）
- 会话标题首锁 + PATCH /sessions/{id}/title 重命名 API
- 权限模式三态（permission_mode_set：未设置/显式manual/显式放权），未设置不再强灌 manual
- Windows claude.exe 三级路径解析；install-bridge.ps1/uninstall + uv 发行目录（九场景 9/9）

### Fixed
- wire_canonical 三层性能根治：tool.result 回填就地 mutation（废整表重建 9.4s/次）、
  挂起工具卡队列有界化（6483 张积压致 finalize 10.4s/轮询）、turns 端点接缓存（10-15s→毫秒）
- get_messages/turns 解析挪 asyncio.to_thread（事件循环冻结致发送 30s 超时）
- 解析缓存上限 32→64（预热 50 曾被首个 miss 全清）

### Managed Exec（2026-11-24）

- **execution 注册表**：`bridge/execution_registry.py`——executions 表（文件持久化）：
  execution_id（幂等键）、attempt/turn 归属、command 指纹、
  status（queued/running/completed/failed/cancelled/lost）、pid/进程引用、
  started_at/last_output_at/finished_at/exit_code/result_ref、
  超时（max_runtime_s）与无输出超时（no_output_timeout_s）策略、
  awaited（显式阻塞 turn 完成）、events（退出事件只发一次）。
- **受管后台执行通道**：worker 经桥启动长命令（`POST /api/v1/executions`，
  幂等重试），桥监控生命周期、退出时采集结果落盘
  `execution_results/{execution_id}.json`；worker 裸用 `&`/`nohup` 的逃逸在桥侧
  可见即标记（codex `item/commandExecution` 带异步标记 → unmanaged_bg 上报，
  不强行杀）。
- **Turn Ended 钩子**：claude/codex/kimi 三后端 `_turn_done` 均调用
  `on_turn_done`——该会话有未完成 awaited executions 时上报
  `turn_completed_with_running_execution`（{task,attempt,turn,execution}），
  会话进等待态而非"完成"；无 awaited 残留进程 → 允许完成
  （残留非 awaited 进程不阻止完成，解决"残留进程卡任务"反向坑）。
- **超时哨兵**：卡死进程（no_output_timeout_s 无输出）→ 先告警
  （execution_no_output_timeout），告警后再等仍不结束 → 判 stall 解除
  awaited（execution_no_output_stall），不无限等；整体超时（max_runtime_s）
  → 标记 timeout 解除 awaited，不杀进程。
- **桥重启恢复**：`recover()` 把 running 且 pid 存活的执行 relink（继续监控），
  pid 已死且无法采集的显式标 lost（bridge_restart_lost）。
- **API**：`bridge/api_executions.py`——POST/GET /executions、
  GET /executions/{eid}/result、POST /executions/{eid}/cancel、
  GET /executions/waiting-sessions。
- **幂等**：上报/退出事件用 events 标记去重（只发一次）；execution 启动
  支持调用方指定 execution_id（Idempotency-Key），重试返回已有记录。
- **单测**：`tests/test_execution_registry.py`（10 例）、
  `tests/test_api_executions.py`（4 例）、`tests/test_managed_exec_hooks.py`
  （8 例）——后台 pytest→完成→结果交接、卡死→超时告警不无限等、残留非
  awaited 进程→不阻止完成、桥重启→找回或显式标丢失、幂等去重。

### kimi 桥归一（2026-11-24）

- **同店双视图**：SDK/ACP 桥会话与 native kimi-code 会话同落
  `~/.kimi-code/sessions/`，`GET /api/v1/sessions` 扫描档案求并集并按 meta
  `origin`（`bridge_owned`/`kimi-agent-sdk*` → bridge，其余 → native）去重端出，
  app 档案可见 native 存量（ebbc31f）。
- **SOP 入库**：`docs/kimi-bridge-unify-sop.md`——活跃会话迁移流程（native 侧
  收尾 → 9102 同 session_id 续聊、会话锁冲突处理）、回退预案（KIMI_CLI_ADAPTER=acp
  回退档仍可用；native 档案加回方法）、:58627 服务说明（随 kimi code 自带保留，
  app 不再直连，不占桥配置）+ 回归实测记录。
- **回归基线**：mac:9102 新会话五链路（建/发/收/史/忙态）+ 跨轮记忆全通
  （ACP 回落态 6–7s/轮，实测 2026-11-24）；native 续聊（R2）步骤待 9102 重启
  同店并集生效后执行。
