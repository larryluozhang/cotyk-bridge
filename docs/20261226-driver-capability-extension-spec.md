# COTYK 多 Harness 接入架构落地方案（Driver + Capability + Native Extension）

> 版本：Rev1 定稿（2026-12-26 北京时间）｜作者：主控（kimi-code）
> 适用范围：正源 `~/cotyk-bridge`（P1/P2/P3/P4 主体），客户端 `~/kimi-desktop`、`~/kimi-mobile-app`、`~/kimi-ios`（仅 P5 各一个小模块）。
> 前置共识（owner 2026-12-26 确认）：必须落实「固定 Driver 归属、不静默丢原生事件、受控 Native Extension」，并补齐「Capability Registry」才能让客户端不靠 `serverType` 特判渲染。

---

## 0. 背景与经代码核实的现状（写死的事实，派工前以此为准）

### 0.1 现有两套「半成品 Driver」，必须收编而非另起第三套
- `bridge/provider/base.py`：`Provider` ABC（`spawn/send/...`）+ `ProviderCapabilities`（`external_cwd/fork/undo/steering/...` 布尔值，无 `compact`），目前主要被 `cli_config.py` 和 `backend.py` 调用。
- `bridge/compact_drivers.py`：compact 专项驱动分派（`run_compact_for_session`、`describe_driver`），内有 `run_kimi_native_compact / run_claude_compact / run_codex_compact / _sdk_unsupported`，本次 compact 专项已验证稳定。

### 0.2 当前分派按「进程」而非「会话」（P0 要根治的病）
- `bridge/backend.py`：`BACKEND = os.environ.get("BRIDGE_BACKEND", "claude")` 为模块加载期常量；`is_kimi() / is_codex()` 都基于它。
- `compact_drivers.describe_driver()`（73-85 行）与 `run_compact_for_session()`（992-1001 行）**第一行就是 `if backend.is_kimi():`**；`OperationManager._driver_for()`（506-517 行）把 `describe_driver` 结果**永久缓存在 `_driver_cache`**。一旦同进程内处理非 `BACKEND` 会话（跨 backend 列表、共享 meta 目录、同进程多 harness），`driver` 判错并被缓存。
- `is_kimi/is_claude/is_codex` 全桥共 65 处，其中 `api_sessions.py` 30 处、`api_interactions.py` 6 处、`api_misc.py` 3 处。
- **实证**：本机 `~/.claude-bridge/sessions/*.json` 663 个 meta 文件中，`backend="codex"` 有 356 个、`backend="claude"` 有 18 个、`backend=""` 有 289 个——**Claude 与 Codex 共用同一 `SESSIONS_META_DIR`**（`config.py`），绝不能按目录或进程 backend 推断归属。

### 0.3 `session_meta` 白名单陷阱（已多次踩坑）
`bridge/session_meta.py`：
- `_DEFAULTS` 是字段白名单；`update(session_id, **fields)` **只写入 `k in _DEFAULTS` 的键**，未声明的键被**静默丢弃**（代码注释里已有 `backend` 被静默丢弃导致 2026-11-18 十连新会话事故的教训）。
- 存储：`SESSIONS_META_DIR / f"{session_id}.json"`，写盘为 `tmp` + `os.replace` 原子替换（**并发读改写非事务**，两个写者同时 `update` 不同字段可能互相覆盖——所以固定归属字段**只允许在创建或首次认领时写入，写后冻结**，见 §1.3）。

### 0.4 WS 能力管道已通，客户端只读了 `busy`
- 桥侧：`OperationManager._status_op` 已在发 `{"op":"session.status", "sessionId":..., "status":..., "busy":..., "driver":..., "capabilities":{compact,steer,cancel,fork,undo,contextUsage}}`，走 `ws.hub.broadcast_session_ops`（分配持久化 `sequence` 后进 `transcript.op` 管道）。
- 客户端侧（已核实）：
  - 桌面 `WsClient.kt:837` 已分发 `"session.status" -> listener.onSessionStatus(op)`；`MainScreen.kt:2521` 的回调**只读 `busy` 和 `status`**，没读 `capabilities`。
  - 安卓 `WsClient.kt:306` 已分发 `session.status`；compact 入口在 `ChatActivity.kt` 斜杠命令 `"/compact" to "压缩当前会话历史"`（1924 行）和 `runCompactAction()`（2017 行）。
  - iOS `WSService.swift:277` 已处理 `session.status` 并回调 `sessionStatus`（`ChatViewModel.swift:1183`）。
  - 桌面 compact 入口：`MainScreen.kt:141` 的 `SlashCommand("/compact", ...)` 与 3261 行的斜杠执行分支。
- **客户端权限/特判现状**：`serverType == "kimi"` 在桌面 `MainScreen.kt`/`ModeBar.kt`、安卓 `SessionsActivity.kt`/`ChatActivity.kt` 大量用于「模型默认值、是否显示删除、权限模式、CLI 配置」判断——**本方案只接管 Driver 能力项（compact/steer/cancel/fork/undo/subagent/nativeCommand），不顺手重写模型与权限模式 UI**（控制爆炸半径）。

### 0.5 现有子代理事件与权限底座
- 子代理 op 已统一为 `subagent.started / subagent.event / subagent.finished / subagent.failed`，经 `hub.broadcast_ops` 广播（`native_subagents.py`、`translate.py` 的 `ClaudeSubagentTracker`、`codex_backend.py:845`）。
- 权限：`main.py` HTTP 中间件对所有 `/api/` 写请求（`WRITE_METHODS`）调 `authz.check_permission(request)`：先做 `required_role(method, path)`（`viewer/operator/owner`），再对 capability token 查 `required_capability` 的 `scopes`、对非 Owner 设备查 `grants_mod.effective_authz`（`grants.py` 的 `_BRIDGES` 目前只认 `claude/codex/kimi` 等固定集合）。
  - **注意**：`grants.py` 校验 `bridge_id must be one of sorted(_BRIDGES)`，Native Extension 的 `required_scope` **不要往 `_BRIDGES` 或全局 `grants.py` 塞每个 provider 的私有字符串**，避免把 grants 校验搞崩（见 §4.3）。

---

## 1. 总体架构与不可违反的四条铁律

```
COTYK Clients（桌面 / 安卓 / iOS）
   │  既有 HTTP 接口（零破坏性变更，只新增可选字段与可选透传端点）
   │  既有 WS transcript.op（新增 provider.event / native.event，扩展 session.status.capabilities）
   ▼
Bridge API 层（api_sessions / api_interactions / api_misc）
   │  只做参数解析、HTTP 状态码映射、authz；不再 import 具体 backend 模块做 if/else
   ▼
SessionDriverRouter（新增 bridge/driver_router.py）
   │  读 session.meta.driver（终身冻结）；未落盘老会话走 §1.2 推断并原子固化
   ▼
ProviderDriver（统一接口 bridge/drivers/base.py，收编 provider/ + compact_drivers/）
   ├── KimiNativeDriver      ("kimi-native")
   ├── KimiSdkDriver         ("kimi-sdk-legacy")   ← 仅存量；明确声明 compact/fork=unsupported
   ├── KimiAcpDriver         ("kimi-acp-legacy")   ← 仅显式 KIMI_CLI_ADAPTER=acp 的存量
   ├── ClaudeStreamJsonDriver("claude-stream-json")
   ├── CodexAppServerDriver  ("codex-app-server")
   └── AcpGenericDriver      ("acp:<agent>")       ← P6 预留接口，本期不实现具体长尾接入
   │
   ├── CapabilityService（bridge/capabilities.py）：按会话动态算能力 + harness 版本
   ├── NativeEventSink（bridge/native_events.py）：未知事件归档 + 白名单转发 + 客户端兜底
   └── ExtensionRegistry（bridge/extensions.py）：白名单 command 声明、Schema 校验、权限映射
```

### 四条铁律（写进合同，违反即 G1.5/G15 打回）
1. **一个 Session 终身绑定一个 `driver` 字符串**，创建或首次认领时写入 `session_meta.driver` 后**任何代码不得修改**；原生连接断开、桥重启、外部 CLI 占用，都不允许切换到别的 Driver 接管该会话。
2. **API 路由按 `session_id` 解析 Driver，绝不按 `backend.BACKEND` 或 `backend.is_*()`**。新建会话（`POST /sessions`）是唯一允许用「目标配置/请求参数」选择初始 Driver 的地方。
3. **原生事件宁可归档/兜底展示，不可静默丢弃**；但归档/透传失败**绝不能阻塞或弄挂主 turn 流程**（异常隔离在 Sink 内部吞掉并打 error 日志）。
4. **Native Extension 命令必须走白名单 + 参数 Schema 校验 + 显式权限检查**；禁止任何形式的「把客户端 JSON 原样转发给任意原生 RPC method」接口。

---

## 2. 机制一：固定 Driver 归属（Session → Driver 绑定）

### 2.1 `session_meta` 新增字段（先改 `_DEFAULTS`，否则 `update()` 会丢！）
在 `bridge/session_meta.py` 的 `_DEFAULTS` 中新增：
```python
    "driver": "",              # 固定归属，如 "kimi-native" / "claude-stream-json"；非空即冻结
    "driver_version": "",      # 首次绑定时观测到的 harness 版本，如 "2.11.0"（仅展示与诊断）
```
- `driver` **不允许通过通用 `session_meta.update()` 二次覆盖**：新增 `session_meta.bind_driver(session_id, driver: str, driver_version: str = "") -> dict`：
  - 用 `fcntl.flock`（macOS/Linux）锁定 `SESSIONS_META_DIR / f"{sid}.json.lock"`（或进程内 `threading.Lock` + `fcntl.flock` 双保险）；
  - 读当前 meta：若 `meta["driver"]` 非空：
    - 若与请求 `driver` **相同** → 直接返回原 meta（幂等）；
    - 若与请求 `driver` **不同** → **抛 `DriverConflictError(existing, requested)`**，调用方转 HTTP `409`、业务码 `code=40914`、`msg="session driver mismatch: bound to <existing>"`（复用 compact 409 段业务码风格，HTTP 层用真 409 或按现有桥 HTTP 约定，见 §2.5）。
  - 若为空 → 写入 `driver`（和 `driver_version` 若给出）后原子落盘。
- **契约关键点**：`update()` 保持对 `driver` 字段忽略非空值（或者只允许空→非空且触发同一 flock 逻辑）。推荐：`session_meta.update()` 里如果 `fields` 带了非空 `driver`，直接调用 `bind_driver` 的冻结逻辑，其他普通字段不受影响，防止旧调用方 `update(session_id, driver=...)` 绕过冻结。

### 2.2 五类 Driver 标识与解析规则（`bridge/driver_router.py`）
| `driver` 标识 | 对应实现类 | 后端归属 |
|---|---|---|
| `kimi-native` | `KimiNativeDriver` | Kimi 原生服务（:58627 或远端原生） |
| `kimi-sdk-legacy` | `KimiSdkDriver` | 桥内嵌 `kimi-agent-sdk`（`origin=bridge_owned`） |
| `kimi-acp-legacy` | `KimiAcpDriver` | 旧 ACP 子进程（`KIMI_CLI_ADAPTER=acp` 的存量） |
| `claude-stream-json` | `ClaudeStreamJsonDriver` | Claude 长驻 CLI `stream-json` |
| `codex-app-server` | `CodexAppServerDriver` | Codex `app-server` JSON-RPC |

解析入口：
```python
# bridge/driver_router.py
def resolve_driver_id(session_id: str, meta: dict | None = None) -> str:
    """返回固定 driver_id。优先级：meta.driver > 存量推断（推断后不自动覆盖非空值）。"""

def get_driver(session_id: str) -> ProviderDriver:
    """按 resolve_driver_id 从 DRIVERS 注册表取实例（按 driver_id 注册单例/工厂）。"""

def bind_new_session_driver(session_id: str, driver_id: str, driver_version: str = "") -> dict:
    """创建新会话时调用，写 session_meta.bind_driver。"""
```

**存量会话（`meta.driver == ""`）推断规则（严格按顺序，首个命中即定）**：
1. `meta["origin"] == "bridge_native"` 或 `meta["native_id"]` 非空 → `kimi-native`。
2. `meta["backend"] == "codex"`（或 `meta["origin"] == "codex"`）→ `codex-app-server`。
   - 判定顺序上 `backend == "codex"` **优先于** `origin == "bridge_owned"`：因为 `~/.claude-bridge/sessions/` 里 codex 会话也有 `origin="bridge_owned"`（47 个实证），但它是 Codex 不是 Kimi SDK！
3. `meta["backend"] == "claude"` → `claude-stream-json`。
4. `meta["backend"] == "kimi"`：
   - `origin == "bridge_native"`（上面已拦）→ 不会到这；
   - `origin == "bridge_owned"` 或 `kimi_adapter` 以 `kimi-agent-sdk` 开头 → `kimi-sdk-legacy`；
   - `kimi_adapter == "acp"` → `kimi-acp-legacy`；
   - 其余（`backend="kimi"` 但 origin 空）→ 检查 `wire_canonical.find_session_dir(sid)` 下是否有 `agents/main/wire.jsonl` 且不在 SDK 目录：有则 `kimi-native`，否则 `kimi-sdk-legacy`。
5. `meta["backend"] == ""`（289 个 Claude 老会话就是这种）：
   - 若 `api_sessions` 的纯磁盘探测确认存在 `~/.kimi-code` 原生 wire（`origin` 为空且有 native wire 目录）且 `cwd` 指向 kimi 项目 → `kimi-native`；
   - 若 `origin == "bridge_owned"`（无 `backend` 字段的极老 SDK 会话）→ `kimi-sdk-legacy`；
   - **默认 → `claude-stream-json`**（`~/.claude-bridge` 主存储的默认归属就是 Claude jsonl，与现有 `api_sessions` 默认分支一致）。
6. 推断出结果后：**如果是本桥负责服务的会话**（比如该会话出现在本桥 `list_sessions` 或被本桥显式打开/prompt），调用 `bind_driver` 固化；**仅做跨后端只读聚合列表时可以不写盘**，但同一 `session_id` 在同一进程内缓存推断结果前必须先再读一次盘（避免把别的桥的会话错绑成本桥 driver）。

> **防串台铁律补充**：`api_sessions.py` 的 `GET /sessions` 跨后端聚合列表逻辑保持不变；但对具体 `session_id` 的操作端点（prompt/steer/undo/fork/compact/cancel/interactions），先调 `get_driver(session_id)`，由 Driver 自己判断「这个会话归不归我管」：若 `driver` 对应的物理存储在本机找不到该会话（如 `claude-stream-json` 在 `~/.claude` 找不到 jsonl），返回**明确错误（`session.not_found` / 404 或 `session.wrong_bridge` / 409）**，**禁止 fallback 到别的 Driver 尝试发送**。

### 2.3 新建会话时的 Driver 选择（唯一允许「选」的地方）
`POST /sessions`（`api_sessions.py:749` `create_session`）：
- 解析优先级：
  1. `body["driver"]`（新增可选字段，显式指定，如 `"kimi-native"`、`"claude-stream-json"`；未在 `DRIVERS` 注册的返回 400 `code=40001`）；
  2. `body["runtime"]` / `body["adapter"]` 若已存在（保持兼容）；
  3. 本桥进程默认 Driver：由 `backend.BACKEND` + Kimi 运行时配置（`runtime_config.kimi_native_first_create()` 等）映射为固定 `driver_id`（`kimi` 桥默认 `kimi-native`，若显式 `KIMI_CLI_ADAPTER=acp` 则 `kimi-acp-legacy`，显式 `BRIDGE_KIMI_RUNTIME=sdk` 则 `kimi-sdk-legacy`——保持现有默认行为不突变，不在本改造里改默认路由策略）。
- 创建成功后**立即** `bind_new_session_driver(sid, driver_id, version)`：
  - 若建会话请求打到 `kimi-native` 但原生服务超时、触发现有 `_reconcile_native_create` 对账：确认原生已建 ID → 绑 `kimi-native`；只有**在尚未产生任何 `native_id` 且确认原生未建成**时，才允许按原有逻辑决定是否走 SDK 新建（此时还没绑 driver）。**一旦拿到 `native_id` 写进 meta，绝不回退 SDK 重发 prompt**。

### 2.4 API Handler 改造映射表（消灭 `api_*` 里的 backend if/else）
`ProviderDriver` 接口（`bridge/drivers/base.py`）本期覆盖以下方法，所有方法第一个参数都是 `session_id: str`（实例本身也可按 driver_id 单例，不绑定固定 cwd）：

```python
@dataclass
class TurnResult:
    ok: bool
    data: dict = field(default_factory=dict)   # 原 backend 返回给客户端的 data 结构原样透传，保兼容
    http_status: int = 200
    code: int = 0
    msg: str = "ok"

class ProviderDriver(abc.ABC):
    driver_id: str                 # 类属性："claude-stream-json" 等
    provider_name: str             # "claude" / "kimi" / "codex"（产品层 provider 名，≠ driver_id）

    @abc.abstractmethod
    def capabilities(self, session_id: str) -> dict: ...   # 见 §3

    @abc.abstractmethod
    async def send_prompt(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def steer(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def cancel(self, session_id: str) -> TurnResult: ...

    @abc.abstractmethod
    async def compact(self, session_id: str, op: dict, emit) -> CompactOutcome: ...

    @abc.abstractmethod
    async def undo(self, session_id: str, body: dict) -> TurnResult: ...

    @abc.abstractmethod
    async def fork(self, session_id: str, body: dict) -> TurnResult: ...

    async def read_messages(self, session_id: str, body: dict) -> TurnResult: ...
    async def read_turns(self, session_id: str, params: dict) -> TurnResult: ...
    async def list_interactions(self, session_id: str, status: str) -> list[dict]: ...
    async def respond_interaction(self, session_id: str, interaction_id: str, body: dict) -> TurnResult: ...
    async def list_models(self, session_id: str | None = None) -> list[dict]: ...
    async def extensions(self, session_id: str) -> dict[str, "ExtensionSpec"]: ...  # 见 §4，默认 {}
    async def execute_extension(self, session_id: str, name: str, params: dict) -> dict: ...
```

API 层替换对照（改造后在对应文件中**禁止新增** `backend.is_kimi()/is_codex()`，并加契约测试断言函数体内不再出现这些调用）：
| 端点（`api_sessions.py` / `api_interactions.py` / `api_misc.py`） | 改后调用 |
|---|---|
| `POST /sessions` | `driver_router.default_create_driver(body)` 选 Driver → `create`（在 Driver 内建会话或代理原生建会话） |
| `GET /sessions/{id}` | 列表详情字段仍由聚合层拼装，但补 `"driver": resolve_driver_id(sid)` 到返回 JSON |
| `GET /sessions/{id}/messages` | `get_driver(sid).read_messages(...)` |
| `POST /sessions/{id}/prompts` | `get_driver(sid).send_prompt(...)`（`KimiNativeDriver` 内部承接现 `_route_native_prompt` 逻辑） |
| `POST /sessions/{id}/prompts:steer` | `get_driver(sid).steer(...)` |
| `POST /sessions/{id}/cancel`、`/{id}:cancel` | `get_driver(sid).cancel()`（`api_interactions.py:379 _cancel_native` 收进 `KimiNativeDriver`） |
| `POST /sessions/{id}:undo` | `get_driver(sid).undo(...)`（不支持时抛/返 `driver.capability_unsupported`） |
| `POST /sessions/{id}:fork` | `get_driver(sid).fork(...)` |
| `POST /sessions/{id}:compact` | 不动现有 HTTP 200 + 业务码 40910/40911/40912/40913/40990-40992 契约！仅把内部 `OperationManager` 调用的 `run_compact_for_session` 改为按 `session_id` 找 Driver 调 `driver.compact(...)` |
| `GET /sessions/{id}/operations/{op_id}` | 不改（通用 OperationManager） |
| `GET/POST interactions`、`approvals`、`questions` | `get_driver(sid).list_interactions / respond_interaction`（Claude/Kimi 原逻辑搬入对应 Driver） |
| `GET /turns`、`/agents/{aid}/turns` | `get_driver(sid).read_turns(...)`（`api_interactions.py:193 _read_history` 按 Driver 拆分） |

**迁移手法（防大改翻车）**：
- **搬运不改逻辑**：把现有 `_route_native_prompt`、`is_native_session`、`run_claude_compact` 的内部调用、`_read_history` 的各分支**原样搬入对应 Driver 的方法**，第一版先不在 Driver 方法内部做行为优化。
- **保留 `compact_drivers.py` 薄兼容层**：`run_compact_for_session` 改为委托 `driver_router.get_driver(session_id).compact(...)`，旧测试里 monkeypatch `compact_drivers.run_kimi_native_compact` 的用例不破——做法是把 `run_kimi_native_compact / run_claude_compact / run_codex_compact` **函数本体留在 `compact_drivers.py`**，`KimiNativeDriver.compact` 内部直接 `await compact_drivers.run_kimi_native_compact(...)`。这样历史测试 monkeypatch 点全部继续生效！

---

## 3. 机制二：Capability Registry（能力注册与协商）

### 3.1 能力字典 Schema（`session.status.capabilities` 扩展，向后兼容）
保留现有 6 个键（`compact / steer / cancel / fork / undo / contextUsage`），新增可选键：

```json
{
  "provider": "kimi",
  "driver": "kimi-native",
  "harness_version": "2.11.0",
  "capabilities": {
    "compact": "supported",
    "steer": "supported",
    "cancel": "supported",
    "fork": "supported",
    "undo": "supported",
    "contextUsage": "degraded",
    "subagent": "supported",
    "interactions": "supported",
    "nativeCommands": {
      "kimi.session.reload_config": {
        "title": "重新加载原生配置",
        "description": "让 Kimi 原生服务重读 config.toml（不影响进行中的 turn）",
        "paramsSchema": {"type": "object", "properties": {}, "additionalProperties": false},
        "minRole": "operator",
        "confirm": false,
        "timeoutMs": 15000
      }
    }
  }
}
```

**取值枚举与铁律（消除 `unknown` 歧义）**：
- 普通能力键取值**只允许三态**：
  - `"supported"`：客户端正常开放入口。
  - `"degraded"`：客户端开放入口，但入口旁/提示文案标明限制（例如 `contextUsage: "degraded"` 表示 token 来自近似估算；`compact: "degraded"` 表示经由外部斜杠命令间接驱动、无细粒度 token 报告）。
  - `"unsupported"`：客户端**隐藏或禁用入口**，tooltip/说明写「当前会话类型不支持此操作」。
  - **新增能力键未下发时**：老客户端本就不显示；新客户端对未声明的键按 `unsupported` 处理（默认关闭新功能，安全）。
  - **`"unknown"` 不再用于能力声明**（把现有 `_status_op` 默认初始化的 `"unknown"` 全部改为按 Driver 默认值填充，未知兜底为 `"unsupported"`）。`unknown` 只保留在 Operation 执行终态（`40992` / `state=="unknown"`），语义为「已执行但结果未确认」——两者彻底分开。

**各 Driver 初始能力矩阵（与真实现状对齐，不写虚高值）**：
| 能力键 | `kimi-native` | `kimi-sdk-legacy` | `kimi-acp-legacy` | `claude-stream-json` | `codex-app-server` |
|---|---|---|---|---|---|
| `compact` | `supported` | `unsupported` | `unsupported` | `degraded`（FIFO `/compact` 驱动） | `supported`（已接 `thread/compact/start` + `contextCompaction` 终态，现 `_status_op` 把 codex 写成 `degraded` 是过时值，本期纠正为 `supported`） |
| `steer` | `supported` | `supported` | 按现状（`supported` 若走 ACP prompt 队列插话已验） | `unsupported`（Claude stream-json 当前是 turn 结束再发新 prompt，若代码里未实现 mid-turn steer 则为 `unsupported`；**派单验收要求核实 `api_sessions.steer_prompts` 对 Claude 的真实现状后如实填写**） | 按 `codex_backend` 现有 steer 能力如实填 |
| `cancel` | `supported` | `supported` | `supported` | `supported` | `supported` |
| `fork` | `supported` | `unsupported` | `unsupported` | 按现有 `backend.fork` 对 Claude 是否支持如实填（核对 `backend.py:undo/fork`） | 按 `codex_backend` 现状如实填 |
| `undo` | `supported` | `unsupported` | `unsupported` | `supported`（`jsonl_store` 截断） | 按现状 |
| `contextUsage` | `degraded`（保留现值）或按 `context.usage` 到达情况标 `supported`（派单时实测核对） | `supported` | `unknown`→`unsupported` | `supported` | `supported` |
| `subagent` | `supported` | `supported` | `unsupported` | `supported` | `supported` |
| `interactions` | `supported` | `supported` | 按现状 | `supported` | `supported` |

> 上表带「按现状如实填」的格子，是规格书刻意留给实现波次的**核实项**——派工时要求先在 `compact`/`steer`/`fork` 现有测试与端点代码里找到证据，不允许拍脑袋写 `supported`；同时提供 Driver 声明覆盖单测。

### 3.2 能力计算服务（`bridge/capabilities.py`）
- `capabilities_for(session_id, busy: bool | None = None) -> dict`：
  - 读 `resolve_driver_id(session_id)` → `get_driver(session_id).capabilities(session_id)`；
  - **动态修正项（不硬编码进类常量）**：
    - 会话不存在/已软删除 `deleted=True`：所有写能力（`steer/cancel/compact/fork/undo`）置 `unsupported`；
    - `harness_version`：从 Driver 缓存或原生 `/api/v1/meta` 只读获取（**禁止每次 WS 心跳同步阻塞 HTTP 拉版本**；内存缓存 TTL 300s，取不到留 `""` 不影响能力判定）；
    - `nativeCommands`：把 `driver.extensions(session_id)` 的白名单声明合并进来（剔除当前请求者无权限查看的项？**注意：`session.status` 是广播给所有订阅者的，广播里包含 `nativeCommands` 元数据没问题，真正执行时的权限在 HTTP 层逐请求拦截**，避免为每个客户端单独定制广播帧）。
- **发送时机**：
  - 沿用现有 `OperationManager` 广播 `session.status` 的路径；把 `_status_op` 中对 `capabilities` 的硬编码改为调用 `capabilities_for(session_id)`。
  - 在 **WS `subscribe_v3` / 订阅会话成功后的首批 snapshot ops** 里**主动下发一次 `session.status`**（现有客户端订阅时若还没跑 compact 可能收不到 `_status_op`），保证客户端一进会话就能拿到 `capabilities` 渲染按钮。派工时检查 `kimi_native_ws.py` / `ws.py` 的 subscribe 分支，在订阅初始化帧序列尾部附上 `_status_op`（若近 5s 内已发过同 driver 且 `busy` 未变的 `session.status` 可去重）。

### 3.3 客户端消费契约（P5 各端只改一个小文件 + 调用点）
三端统一规则：
1. 新增 `SessionCapabilities` 解析器，读取 `session.status` 中的 `capabilities`（兼容 `payload` 嵌套或平铺），**只缓存当前活跃 `sessionId` 的能力**；切换会话时立即清空（`capabilitiesKnown = false`）。
2. **未收到 `session.status.capabilities` 时的兼容兜底**（关键：保证桥没升级或刚连上时行为不劣化）：
   - 若从未收到过当前会话的 `capabilities`，回落到客户端现有的默认行为（例如 `/compact` 命令仍显示，由服务端 40911 兜底）。
   - **一旦收到 `capabilities`**，则按值控制：
     - `compact == "unsupported"` → 斜杠补全列表隐藏 `/compact`（若用户手打 `/compact` 回车，本地提示「当前会话类型不支持压缩历史」并不发请求，或直接发请求由 40911 提示——推荐本地拦截提示，省一次网络往返；`/compact` 在帮助文案中标注「（当前会话不支持）」可选）；
     - `compact == "degraded"` → 允许执行，受理提示语后附「（简化模式）」可选，不强求；
     - `steer/cancel/fork/undo` 若客户端已有对应显式按钮/菜单项 → 按对应 capability 隐藏/禁用；**没有对应 UI 的能力项不新建 UI**（本期不加新按钮）。
3. **不做的事**：不改模型选择逻辑里的 `serverType == "kimi"`、不改权限模式 UI、不改 `SessionsActivity` 删除按钮——那些属于「运行配置与归属隔离」，留待以后单独立项。

---

## 4. 机制三：不静默丢原生事件 + 受控 Native Extension

### 4.1 原生事件分流原则（两层出口，职责分离）
所有 Driver 从原生 Harness 收到帧/事件时，统一走 `EventPipeline`（各 Driver 内部调用，不做全局大重构）：

```
原生帧 (native frame)
   │
   ├── ① 已识别的核心语义（turn/item/frame/tool/usage/compaction/interaction/subagent）
   │      → 现有 translate / native_turn_events / native_subagents 逻辑 → 现有标准 op（不变！）
   │
   ├── ② Driver 声明的「扩展白名单事件」（ExtensionSpec.events 中列出，或已知非核心事件族）
   │      → 包装成 op={"op":"provider.event", "provider":..., "driver":..., "event":..., "data":...}
   │      → 经 ws.hub.broadcast_session_ops 下发给订阅客户端
   │
   └── ③ 未识别的其余原生事件
          → 不默认广播给所有客户端（防止高频流式 token/内部心跳刷屏）
          → 写入「未知原生事件归档环」（ring buffer + 文件审计，见 §4.2），可经 HTTP 查询/回放
```

> **为什么③默认进归档而不是全部推 WS？** 像 Codex app-server 的 reasoning delta、Kimi 原生内部 ping/pong、`wire.jsonl` 高频内部记账行，如果全部广播成 `provider.event`，会瞬间打爆 WS 带宽和手机端 UI 渲染。所以**「不静默丢」的底线保障是「归档可查 + 绝不无记录吞掉」**，而「推给客户端实时看」走②白名单。这个取舍写进合同，避免实现工人把 ③ 无差别塞进 WS 造成事故。

### 4.2 未知原生事件归档（`bridge/native_event_log.py`，新增）
- 存储：SQLite 表（复用桥已有 SQLite 目录，独立库文件 `native_events.db`，WAL 模式，与 `operations.db` 同级）：
  ```sql
  CREATE TABLE IF NOT EXISTS native_events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      session_id TEXT NOT NULL,
      driver TEXT NOT NULL,
      event_type TEXT NOT NULL,      -- 原生事件类型名（如 item/xxx、turn/xxx、hook_result 等）
      payload_json TEXT NOT NULL,    -- 原始 JSON（单条截断上限 32KB，超出标记 _truncated=true）
      created_at REAL NOT NULL
  );
  CREATE INDEX IF NOT EXISTS idx_native_events_sid_id ON native_events(session_id, id);
  ```
- **保留策略**：每会话最多保留最近 **500 条**未识别事件（每次批量插入后异步清理超出部分；单会话插入节流：同一 `event_type` 每秒最多记 10 条，超出的聚合计数写一条 `{"_dropped_repeats": N}` 摘要记录，防错误循环刷爆磁盘）。
- **接入点**（本期只做 3 个真实来源，不试图给所有 JSON 字段加探针）：
  1. `codex_translate.py` / `codex_backend.py`：收到 `codex_translate` 返回空列表（即不认识的方法/notification）或含未映射 item type 时，调 `native_event_log.record(sid, "codex-app-server", method_or_type, raw_payload)`。替换原代码里裸 `return []` 的位置（约 4 处，派工时逐处核对是心跳忽略还是真未识别，心跳 `ping/pong` 除外）。
  2. `claude_proc.py` 读 stream-json 行分发处：对 `translate` 不处理且不属 Claude 已知控制帧（`system.init`、`ping` 等显式列出的控制类型集合）的 `type`，调 `record(..., "claude-stream-json", ...)`。
  3. `kimi_native_ws.py` / `native_turn_events.py`：WS 收到不认识 `type` 的原生 envelope（非 `ping`），调 `record(..., "kimi-native", ...)`。
- **查询接口（Owner/Operator 只读）**：
  `GET /api/v1/sessions/{session_id}/native-events?after_id=0&limit=100`
  - 返回 `{code:0, data:{items:[{id, driver, eventType, payload, createdAt}], nextAfterId}}`；
  - 权限：`viewer` 角色可读（只读排障用途），走 `main.py` 既有 `authz.check_permission`（`/api/v1/sessions/...` 前缀已默认按 `required_role` 判为只读 Viewer/写 Operator）。

### 4.3 受控 Native Extension（白名单命令 + 事件）

**定位**：通用能力（prompt/steer/compact/fork/undo）走统一 HTTP 接口；**只有某个 Harness 独有、且尚无统一抽象的新能力**走 Native Extension。

#### A. 声明结构（`bridge/extensions.py`）
```python
@dataclass(frozen=True)
class ExtensionSpec:
    name: str                       # 必须 "<provider>." 前缀，如 "kimi.session.reload_config"；正则 ^[a-z][a-z0-9_]*\.[a-zA-Z0-9_.]{1,64}$
    title: str
    description: str = ""
    params_schema: dict = field(default_factory=lambda: {"type": "object", "additionalProperties": False})
    min_role: str = "operator"      # 只允许 "operator"（默认）或 "owner"；不允许 "viewer"（原因见下）
    confirm: bool = False           # True 时客户端需弹确认框
    timeout_ms: int = 15000         # 上限钳制在 [1000, 120000]
```

**安全硬约束（违反即拒，代码层强校验，以下均已对照 `authz.py` 源码核实）**：
1. `name` 必须以 `driver.provider_name + "."` 开头（如 Kimi Driver 只能声明 `kimi.*`，防跨 provider 冒充）。
2. **`min_role` 只允许 `"operator"` 或 `"owner"`，拒绝 `"viewer"`（`validate_spec` 直接抛 `ValueError`）**：
   - 已核实 `authz.required_role(method, path)`（162-176 行）：所有非 `_OPEN_AUTH_PATHS` 的 `POST` 请求，只要不在 `_OWNER_WRITE_PREFIXES` 里，**一律返回 `Role.OPERATOR`**；`main.py` 中间件在进入 handler 前就会对 `viewer` 返回 403。
   - 若允许 `ExtensionSpec` 声明 `min_role="viewer"`，客户端会看到「viewer 可用」的声明但实际调用必 403——声明与执行权限不一致，属于设计缺陷，必须在 schema 校验层禁掉。
   - 只读元数据（扩展列表、参数 Schema、`minRole`）通过 **`GET /api/v1/sessions/{id}/extensions`** 暴露（GET 默认 `Role.VIEWER` 可读）；未知事件归档查询也是 GET（`Role.VIEWER` 可读）。因此不需要 `viewer` 级别的 POST Extension 命令。真只读查询类命令（如 `kimi.session.get_raw_state`）也统一标 `min_role="operator"`（查看 Harness 内部原始状态本就需要高于普通只读的信任级别）。
3. `min_role="owner"` 的收紧规则：若 `name` 含 `delete/reset/rotate/revoke/secret` 字样，`min_role` 强制为 `"owner"`；若 `params_schema` 允许任意 shell/命令字符串字段（key 名为 `cmd/command/shell` 且 type 为 string）或 `name` 含 `exec/shell/write/rm/config` 字样，`min_role` 不得低于 `"operator"`（缺省已是 operator，防被显式改低）。
4. **权限执行挂在现有 HTTP 鉴权链上，不改 `authz.py` 默认规则、不改 `grants.py` 的 `_BRIDGES` 常量**：
   - 执行端点：`POST /api/v1/sessions/{session_id}/extensions/{extension_name}`（`APIRouter(prefix="/api/v1/sessions")` 下写 `/{session_id}/extensions/{extension_name}`，body = `params` JSON 对象）。该路径不在 `_OWNER_WRITE_PREFIXES` 里，因此 `main.py` 中间件已先执行了 401 认证检查 + `Role.OPERATOR` 角色下限检查。
   - **中间件放行 ≠ 扩展一定放行，handler 内部必须按顺序再做这 4 道复核**（复用 `authz.actor_from_request(request)` 拿 `(actor, role)`）：
     - **(a) Extension 级角色**：`role.rank < authz.Role(spec.min_role).rank` → HTTP 403 `code=40300`（例如 `operator` 角色调 `minRole="owner"` 的命令）。
     - **(b) Capability token 的 scopes 收窄（重要安全点）**：已核实 `authz.check_permission`（223-239 行）对非 Owner 的 capability token，在非 `_OWNER_WRITE_CAPABILITIES` 路径上**只检查 `role.rank >= need.rank` 就放行，不检查 scopes**。因此 handler 必须显式检查：若 `payload = authz.capability_payload_from_request(request)` 非 None 且 `role` 非 `OWNER`，则要求 `payload.get("scopes")` 包含 `"session.extension"` **或** `"ext:" + extension_name`，否则返回 403 `code=40300`（防止只授权了会话聊天的 token 去调 Harness 扩展命令）。**普通 Bearer 桥 token（payload 为 None）与 Owner 设备 token 不受此限**。
     - **(c) 跨 backend 会话的 grant 归属复核（防串台越权）**：已核实中间件 `grants_mod.effective_authz(dev_id, current_backend())` 用的是进程 `current_backend()`。若本进程被请求操作一个 `driver.provider_name` 不同于 `current_backend()` 的会话，`dev`（`authz.device_from_request(request)` 非 None 且 `dev.get("role") != "owner"`）存在时，handler 内显式再调一次 `grants_mod.effective_authz(dev["device_id"], driver.provider_name)`：若返回值非 None 且 `az["role"]` 为 None 或 `az["role"].rank < authz.Role(spec.min_role).rank` → HTTP 403 `code=40300`（grant 表没给该设备授权这个 provider 后端时，绝不因进程 backend 有 grant 就放行）。
     - **(d) 参数 Schema 校验与执行**：见下。

#### B. 参数校验（不引第三方重依赖）
- 先检查桥 `pyproject.toml` 是否已有 `jsonschema` 依赖：**若有**直接用 `jsonschema.validate`；**若没有（不允许为此新加运行时依赖）**，写一个 60 行内的子集校验器 `_validate_schema(schema, params)`，支持 `type`（object/string/integer/number/boolean/array）、`properties`、`required`、`additionalProperties`、`enum`、`minimum/maximum`、`maxLength`。
- 校验失败 → HTTP `400`、body `{"code": 40020, "msg": "invalid extension params: <原因>", "data": {}}`。
- Extension 未在该 Session 的 Driver 白名单中声明 → HTTP `404`、body `{"code": 40420, "msg": "extension not supported by driver <id>"}`（**注意：不泄露其他 Driver 的扩展名**）。
- 执行超时（`asyncio.wait_for(..., timeout=timeout_ms/1000)`）→ HTTP `504` / 桥约定 envelope，`code=50420`；执行异常 → HTTP `502`，`code=50220`，`msg` 带脱敏后的错误摘要（不带 token/绝对路径敏感段可选，记完整栈到桥日志）。
- **全程审计**：每次调用（无论成败）写 `audit.log_event(event="provider_extension", actor=actor, role=role.value, endpoint=f"{driver.provider_name}:{extension_name}", summary=f"sid={sid} ok={ok}", status=http_status)`。

#### C. 首批落地哪几个真实 Extension？（必须真实可用，不造玩具）
只选 1-2 个低风险、立即有用的真实原生能力作为样板（派单时先核实原生接口存在）：
1. `kimi.session.get_raw_state`（`min_role="operator"`，只读查询，`timeout_ms=10000`）：
   - 参数 `{}`；Driver 内部调 Kimi 原生服务的只读会话状态接口（复用 `kimi_native_proxy` 已有的只读 GET 方法，比如原生 session status / state 查询；派工时先读 `kimi_native_proxy.py` 找现成只读封装，不新造写接口）。
   - 价值：排障时能直接从 HTTP/客户端拿到 Harness 原生状态，验证「白名单命令 + Schema + 权限复核 + 密钥脱敏」全链路。
2. `codex.thread.get_state`（可选第二个样板，`min_role="operator"`，只读）：仅当 `codex_rpc` 有现成只读 `thread/read` 封装时使用；没有则不强造（单测另用临时注册的测试扩展验证 `minRole="owner"` 拒绝 `operator`）。

> **原则**：P4 阶段**只做只读样板**，不碰任何会改会话状态的原生 RPC，把「受控写操作」留到协议跑稳后按具体需求再加。

### 4.4 客户端如何消费 `provider.event` 与 Native Extension（本期范围克制）
- **`provider.event`（白名单实时原生事件）**：
  - 三端 `WsClient` 在 `when (op.optString("op"))` 里新增分支 `"provider.event"`，**不认识时绝不影响后续 op 处理**（走 `else -> Unit` 或新回调空实现）。
  - **桌面端（P5 试点，安卓/iOS 本期只保证收到不崩 + 计数日志）**：把 `provider.event` 渲染成**一条系统提示样式折叠行**（复用现有 `ChatMessage("sys-..." , "assistant", ...)` 或现有系统 notice 样式，文案格式 `🔧 原生扩展事件 · <event>（<provider>）`，点击/展开看格式化 JSON 文本截断前 2000 字）。
    - **视觉纪律**：纯复用现有 `ChatMessage` 的 `"assistant"` 系统文本渲染路径（和现有 `压缩仍在后台执行` 同样的气泡），**不新增颜色、不改布局、不加新 Surface**，因此不触发 `ui-design-system` §10 的新视觉门槛，但仍跑一遍既有检查确认无 `Color.`/`Brush.` 新增。
    - 防刷屏：同一 session 每秒最多插入 3 条 `provider.event` 气泡，超出合并计数到最近一条（`… 另有 N 条原生事件已省略，可在详情查看`），绝不阻塞 Compose 主线程。
  - **推广节奏**：`provider.event` 白名单事件先只开放 1-2 个低频事件做验证（比如子代理扩展状态或 compact 原生阶段详情），不要一上来把 `subagent.*` 既有 op 再包一层 `provider.event` 重发一遍——**既有 `subagent.*` 已经通的链路保持原样**，杜绝双份卡片！

- **客户端触发 Extension 命令（本期只给桌面加一个轻入口或 HTTP 能力预留）**：
  - 为避免为「还没决定给用户看哪个按钮」去改三端 UI，本期客户端侧**只实现解析与显示 `nativeCommands` 能力声明的数据类**（不加入口按钮）； Extension 命令的真实端到端调用验证通过 `curl`/HTTP 集成测试完成（`POST /api/v1/sessions/{id}/extensions/kimi.session.get_raw_state`）。
  - 等后面有真正用户需要的高频原生命令（例如 Claude 的某个专属工作流），再单独立 UI 任务调这个已就绪的 HTTP 端点。**这防止了「为了证明 Extension 可用而硬造一个没人点的按钮」**。

---

## 5. 与现有痛点 / 在途项的关系（不冲突、不重复派单）

| 现有项 | 本方案如何处理 |
|---|---|
| HANDOFF `3g 子代理 UI 断层`（Claude 当普通工具 / Codex 丢 collab 事件 / 原生无 WS 订阅） | **不在本架构专项里重做子代理渲染逻辑**。现状已有 `claude_subagents.py`、`native_subagents.py`、`codex_subagents.py` 部分实现（需先核实进度，可能部分已修）。本方案只为「未识别的 collab/原生子任务事件」提供 §4.2 归档可查能力，**不抢占 3g 的在途代码分支**（若 3g 分支 `bridge/eb3063f6` 等仍活跃，`native_event_log` 接入 `claude_proc.py` / `codex_translate.py` 的改动注意与该分支文件重叠风险，见 §7 派工纪律）。 |
| HANDOFF `3c 桥重启孤儿 turn 静默中断`（桥启动扫中断 turn 补发 `turn.upsert failed` / `llm.failed`） | **独立问题，不捆进本专项**。本方案 Driver 接口预留 `recover_on_startup()` 空钩子（默认 no-op），将来 3c 实现时把扫描恢复逻辑挂进各 Driver，不混在本次验收范围。 |
| HANDOFF `1d 裸 model_id 发不出去` | 独立 bug（`model_pool_cache.check_model_allowed` 归一化），不捆进本专项。 |
| HANDOFF `1e Mac 自更新已修未发版` | owner 已决定累积到下次大更新发。因此 **P5 客户端改动合入 main 后也不单独发版**，除非 owner 另行下令；安卓/iOS 更是只改代码不升版本不发包。 |

---

## 6. 分阶段实施计划（波次、任务拆分、验收门禁、依赖关系）

### 版本与仓库纪律
- 桥版本在 `pyproject.toml`（仓库**没有 VERSION 文件，严禁新建 VERSION**）：桥波次在 Plan 内严格串行，每个桥任务只把 `pyproject.toml` 的 `version` 升为本阶段指定值（从合并后最新 `main` 递增），并在 `CHANGELOG.md` 顶部补 `## [x.y.z] - 2026-12-26` 条目。
- **合同门禁字段**：`contract_overrides.gates` 必须为数组 `["G0", "G1"]`；交付留在 worktree 的 `bridge/<wsid>` 分支并普通 `git commit`，**严禁 `git push` / 严禁 `git push origin main`**。
- 所有桥 MR 因改 `pyproject.toml` 必触发 G1.5 high → 主控按 `g15_delegated_approve`（附 `diff_text`）审批，工人不用管 MR 审批。
- **G0 纪律（实测基线核实，务必遵守）**：
  - `tests/test_native_actions.py`（3 个旧 compact 断言）、`tests/test_native_first_create.py::test_undo_and_compact_route_to_native_for_bridge_native`、`tests/test_title_pin.py::TestLegacyCarry::test_send_carries_transcript_and_names` 在当前基线上**本来就红**——若你的改动使它们变绿属加分，但**合同 G0 命令不包含这些基线已红文件**，不得为通过 G0 去硬改这些未列入 `allowed_paths` 的旧文件；若你的改动导致 `api_sessions.py` 行为变化使它们从红变绿也不影响 G0。
  - 新增测试一律放独立新文件（如 `tests/test_driver_router.py`、`tests/test_driver_isolation.py`、`tests/test_capabilities.py`、`tests/test_native_event_log.py`、`tests/test_extensions.py`），G0 命令用**显式文件列表 + `tests -k <本阶段前缀>`**（不用大杂烩全量 pytest，防 600s 超时假红）。
  - 所有测试用 `tmp_path`/`monkeypatch` 隔离 `SESSIONS_META_DIR`、`CLAUDE_BRIDGE_DIR`、`DATA_DIR` 等目录与单例，**严禁读写真实 `~/.claude-bridge/sessions/`、`~/.kimi-bridge/` 或真实原生 :58627**。
- **客户端发版**：本专项所有客户端代码只合 `main` 不跑 `release-upload.sh`、不 bump 版本（iOS 同样不动版本、不发包；iOS 代码改动按 owner 之前「ios 暂不动（发版）」的语境指不发版，若 owner 要求 iOS 代码也先不改，可把 P5C-iOS 留成不派——**本方案默认 P5 只做桌面 + 安卓，iOS 不动**）。
  - **采纳保守口径**：**iOS 完全不派工、不改代码**（owner 说过「ios 暂不动」），iOS 现有 `WSService` 对未知 `op` 本身忽略（需确认 `default` 分支安全即可，只读核实不改文件）。所以客户端波次只做 **桌面 + 安卓**。

---

### Wave 1：Driver 骨架 + 固定归属持久化 + Driver Router（纯新增模块 + meta 扩展，不改 API 路由）
**目标**：地基先落盘，零行为突变，老接口完全不变。

- **任务 W1-A（`mac:codex` 或 `mac:claude`，桥仓）**：
  1. `session_meta.py`：`_DEFAULTS` 加 `"driver": ""`、`"driver_version": ""`；实现 `bind_driver(session_id, driver, driver_version="")`（flock 串行化、非空异值抛 `DriverConflictError`）；`update()` 对非空 `driver` 参数走 `bind_driver` 冻结逻辑，防绕过。写冲突异常类 `DriverConflictError(existing: str, requested: str)`。
  2. 新建 `bridge/drivers/` 包：
     - `base.py`：`ProviderDriver` ABC + `TurnResult` + `ExtensionSpec`（按 §2.4 / §4.3 定义，`ExtensionSpec` 也可放 `extensions.py` 避免循环 import，`base.py` 仅做 TYPE_CHECKING 引用）；
     - `__init__.py`：注册表 `DRIVERS: dict[str, ProviderDriver]` 与 `register_driver(driver)`、`get_registered(driver_id)`。
  3. 新建 `bridge/driver_router.py`：实现 `resolve_driver_id(session_id, meta=None)`（严格按 §2.2 顺序 1-5）、`get_driver(session_id)`（未注册的 driver_id 抛 `LookupError` → API 映射 409 `code=40914`）、`default_create_driver_id(body)`。
  4. 改 `compact_drivers.describe_driver(session_id)`：第一行先读 `session_meta.get(session_id).get("driver")` 若非空直接返回；为空才走 `driver_router.resolve_driver_id`（替换原 `backend.is_kimi()` 逻辑），**保证在 9101/9102/9100 任何进程里查任意会话都返回真实归属**。
  5. 改 `OperationManager._driver_for`：保留缓存，但缓存键校验——**在 `_broadcast_operation` 每次发 `session.status` 时，若 `session_meta.get(session_id).get("driver")` 与缓存不一致（例如刚被 `bind_driver` 固化），以 meta 为准刷新缓存**（防把旧推断缓存一辈子）。
  6. `pyproject.toml` bump patch + `CHANGELOG.md`。
- **W1-A 验收测试（新增 `tests/test_driver_router.py`）**：
  - `update(sid, driver="x")` 后再次 `update(sid, driver="y")` 抛冲突或保持 `"x"` 不被改；直接写文件模拟重启后 `driver` 不变。
  - 存量回填矩阵单测：覆盖 `backend=codex + origin=bridge_owned` → `codex-app-server`（**这条是本机真实存在的 47 个会话形态，必须有测试**）、`backend="" + origin=""` → `claude-stream-json`、`origin=bridge_native` → `kimi-native`、`backend=kimi + origin=bridge_owned` → `kimi-sdk-legacy`。
  - `OperationManager._status_op` 行为在此波次**暂不改**（留给 Wave 2 接 CapabilityService）。
  - `pytest tests/ -x -q`（或仓库既有全量测试命令）通过。

### Wave 2：收编 4 个主力 Driver + Capability Registry + API 主链路切到按 Session 分派
**依赖**：W1-A `merged`。**同文件串行拆 2 个任务，前一个 merged 再派后一个**：

- **任务 W2-A（收编 Driver 实现 + compact/steer/cancel/fork/undo/interactions 切到 `get_driver`）**：
  1. 在 `bridge/drivers/` 下实现：
     - `kimi_native.py` (`KimiNativeDriver`)：把 `api_sessions._route_native_prompt`、`_route_native_steer`、`is_native_session`（或其对 meta/lock/wire 的探测函数移入本类，保留 `api_sessions.is_native_session` 薄委托以免外部 import 断裂）、`_native_action_call`（undo/fork/compact）、`api_interactions._cancel_native` 的核心逻辑搬入（搬移后 `api_sessions`/`api_interactions` 里原私有函数可保留为 `async def ...: return await get_driver(sid).xxx(...)` 转发壳，防其它模块 import 报错——派工前 grep 确认所有引用点）。
     - `kimi_sdk.py` (`KimiSdkDriver`)：承接 `kimi_sdk_backend` 的 send/steer/cancel/compact(返回 `_sdk_unsupported()`) 等。
     - `claude_stream_json.py` (`ClaudeStreamJsonDriver`)：承接 `backend`/`claude_proc`/`jsonl_store` 的 send/cancel/undo/fork/interactions 路径。
     - `codex_app_server.py` (`CodexAppServerDriver`)：承接 `codex_backend` 对应路径。
  2. **compact 内部 runner 改派**：`compact_drivers.run_compact_for_session` 改为 `return await get_driver(session_id).compact(session_id, op, emit)`（各 Driver 的 `compact` 方法内部调用 `compact_drivers.run_kimi_native_compact` 等原函数，保留 monkeypatch 点）；删除 `run_compact_for_session` 里的 `if backend.is_kimi():` 分支。
  3. **API 切换范围（本波次改这 7 个写/动作端点，不贪多）**：
     - `POST /sessions/{id}/prompts` → `get_driver(sid).send_prompt(sid, body)`（返回 `TurnResult` 映射为原响应 JSON 结构与状态码）。
     - `POST /sessions/{id}/prompts:steer` → `get_driver(sid).steer(...)`
     - `POST /sessions/{id}/cancel` & `/{id}:cancel` → `get_driver(sid).cancel()`
     - `POST /sessions/{id}:undo` → `get_driver(sid).undo(...)`
     - `POST /sessions/{id}:fork` → `get_driver(sid).fork(...)`
     - `:compact` 已通过 `OperationManager` → `run_compact_for_session` 间接到 Driver，无需改 HTTP 契约。
  4. `GET /sessions/{id}` 返回体增加 `"driver": resolve_driver_id(session_id)` 字段（其余字段不动）。
  5. `pyproject.toml` bump + `CHANGELOG.md`。
- **W2-A 验收标准**：
  - 原 `tests/` 全量通过（特别是 `test_compact_*`、`test_native_*`、`test_steer_*`、`test_fork_*` 等既有测试，若 monkeypatch 点失效由实现方适配转发壳或兼容层，**不允许删旧测试断言改成宽松断言**）。
  - 新增 `tests/test_session_driver_isolation.py`：模拟**同一进程内**同时存在 `kimi-native` 会话与 `claude-stream-json` 会话（`meta.backend` 与进程 `backend.BACKEND` 故意设为不一致，例如 `BRIDGE_BACKEND=kimi` 进程里对 `driver=claude-stream-json` 会话发 cancel/compact 分派），断言调用落在 `ClaudeStreamJsonDriver` 而非 `KimiNativeDriver`（用 spy/monkeypatch Driver 方法验证，不打真实外部 CLI）。
  - 跨 Driver 强改绑测试：`bind_driver(sid, "kimi-native")` 后再请求绑 `"kimi-sdk-legacy"` 返回冲突。

- **任务 W2-B（依赖 W2-A）：CapabilityService + 动态 `session.status` + `prompts`/`interactions`/`turns` 残余特判收口 + 新建会话绑 driver**：
  1. 新建 `bridge/capabilities.py`：`capabilities_for(session_id)` 按 §3.1 矩阵与规则返回 `{provider, driver, harness_version, capabilities}`；`compact/steer/cancel/fork/undo/contextUsage/subagent/interactions` 全部按 Driver 声明填，禁 `"unknown"`。
  2. `OperationManager._status_op`：改为调 `capabilities_for(session_id)`，输出的 `session.status` 保留原平铺字段（`sessionId/status/busy/externalActive/driver`）并在顶层加 `capabilities` 的同时，把 `provider`/`harnessVersion` 放顶层平铺（客户端好读，与 compact 平铺约定一致；客户端解析同时兼容嵌套 `payload`）。
  3. WS 订阅后主动推一次 `session.status`：检查 `ws.py` 与 `kimi_native_ws.py` 的订阅处理函数，在订阅成功推送快照 ops 的位置追加一条 `_status_op`（走 `broadcast_session_ops` 或直接发给该订阅连接，**不要无意义地每订阅一次就全房间广播刷屏**——能单发订阅者就单发订阅者；若现有 hub 只支持房间广播，加 2s 同状态去重）。
  4. `POST /sessions` 创建成功后调用 `bind_new_session_driver`（按 §2.3 规则选定，原生建成前不提前绑死）；`create_session` 支持可选 `body["driver"]` 显式指定。
  5. 把剩余读接口特判收口到 Driver：`GET /messages`、`/turns`、`/agents/{aid}/turns`、`interactions`、`approvals`、`questions` 改为 `get_driver(sid)` 分派（注意：`GET /sessions` 跨后端聚合列表**不在此列**，保留聚合函数，但在列表每个 item 里补 `"driver"` 字段）。
  6. 在 `tests/` 加「API 模块无 backend 进程特判」静态契约测试：断言 `api_interactions.py` 中 `backend.is_kimi()` / `backend.is_codex()` 调用次数为 0，`api_sessions.py` 中除 `create_session` 默认选择与聚合列表明确标记的豁免函数外，`is_kimi()/is_codex()` 调用清零（允许在文件顶部设显式 `_LEGACY_AGGREGATE_EXEMPT` 函数白名单，超白名单即测试失败，防回潮）。
  7. `pyproject.toml` bump + `CHANGELOG.md`。

> **Wave 1 + Wave 2 完成后先做一次桥重启与真机冒烟（主控执行，不派工）**：
> 在确认账本**无 `running` 任务**时重启本机 9100/9101/9102，实测：
> - 三桥 `/api/v1/version` 为新版本；
> - 桌面与手机（连本机桥）各开一个 `kimi-native` 会话和已有的 `claude`/`codex` 会话，确认发消息、steer、取消、`/compact`（真压缩一个非空会话 + 空会话回 40910 + SDK 会话回 40911）全部正常；
> - WS 订阅后能收到带完整 `capabilities` 的 `session.status`。
> 冒烟不通过则先回滚/修复，**不带病进入 Wave 3/4**。

### Wave 3：未知原生事件归档（不静默丢机制的底座）
**依赖**：W2-B `merged`（因为 Driver 已定型，`native_event_log` 记录 `driver` 字段准确）。可与 Wave 4 部分并行（不同文件，最多 2 个并行）：
- **任务 W3-A（桥仓）**：
  1. 新建 `bridge/native_event_log.py`：`native_events.db`（WAL，表结构按 §4.2），接口 `record(session_id, driver, event_type, payload)`（异步队列批量写或 `asyncio.to_thread` + 有界 `queue.Queue(maxsize=2000)` 后台单写线程——**绝不在事件循环里直接做同步 SQLite 写阻塞**，队列满时丢弃最老未写计数并在下条日志打 warning）、查询 `query(session_id, after_id=0, limit=100)`、单会话 500 条截断、同类型每秒 10 条聚合防刷、单条 32KB 截断。
  2. 接入三个只读探针点（§4.2）：`codex_translate.py` 未识别分支、`claude_proc.py` 未识别非控制 type、`kimi_native_ws.py` 未识别 envelope type。**每处加 `try: ... except Exception: log.debug(...)` 保护，绝不让归档异常冒泡到 turn 主循环**。
  3. 新端点 `GET /api/v1/sessions/{session_id}/native-events`（挂在 `api_sessions.py` 或新建 `api_native_events.py` 在 `main.py` include_router，避免再碰 `api_sessions.py` 冲突——**强烈建议新建 `api_native_events.py`**）。响应走桥标准 `envelope(...)`（`{"code":0, "msg":"ok", "data":{...}}`）。
  4. `pyproject.toml` bump + `CHANGELOG.md`。
- **W3-A 验收测试（`tests/test_native_event_log.py`）**：
  - 模拟喂入 20 种未知事件类型 → `GET /api/v1/sessions/{id}/native-events` 能查到原始 payload 与 `driver`；
  - 喂入 600 条不同事件 → 落库条数 ≤500（+正在聚合余量）；
  - 喂入同类型 100 条/秒 → 触发节流聚合，不产生 100 行；
  - 模拟 `record` 内部抛异常（monkeypatch 破坏 db 路径）→ 调对应 translate/事件处理函数仍正常返回，不抛异常（证明故障隔离）。

### Wave 4：受控 Native Extension（白名单命令 + Schema + 权限 + 审计）
**依赖**：W2-B `merged`（拿 `capabilities` 管道声明 `nativeCommands`）。与 W3-A 可并行（新建独立文件，仅在 `capabilities.py` 合并一行调用，若有冲突主控解）。
- **任务 W4-A（桥仓）**：
  1. 新建 `bridge/extensions.py`：`ExtensionSpec`（§4.3）、`validate_spec(spec, provider_name)`（前缀/角色安全规则强校验）、`validate_params(schema, params)`（无第三方依赖的 JSON Schema 子集校验器，支持 §4.3 列出的关键字）。
  2. `ProviderDriver` 基类实现默认 `async def extensions(self, session_id) -> dict[str, ExtensionSpec]: return {}` 与 `async def execute_extension(self, session_id, name, params): raise NotImplementedError`。
     - `KimiNativeDriver` 注册并实现只读样板 `kimi.session.get_raw_state`（派工时从 `kimi_native_proxy.py` 现成只读 GET 里选一个稳定的会话状态查询封装；若 `kimi_native_proxy` 没有合适封装，则实现 `kimi.session.get_meta` 返回该会话原生 state.json 的只读脱敏摘要——注意**绝不返回 token/密钥字段**，对返回 JSON 递归剔除 key 名含 `token|secret|password|api_key|authorization` 的字段！）。
     - `CodexAppServerDriver` 若 `codex_rpc` 有现成只读 thread 查询则注册 `codex.thread.get_state`（同样脱敏）；没有则不强造。
  3. 新建 `api_extensions.py`：
     - `GET /api/v1/sessions/{session_id}/extensions`：返回该会话当前可用的扩展列表（含 `title/description/paramsSchema/minRole/confirm/timeoutMs`，**不含内部 handler 信息**）。
     - `POST /api/v1/sessions/{session_id}/extensions/{extension_name}`：实现 §4.3 B 的完整校验与执行链（`(a)` `spec.min_role` 角色检查 + `(b)` capability token `scopes` 检查 + `(c)` 跨 backend grant `effective_authz(provider_name)` 检查 + Schema 校验 + `asyncio.wait_for` 超时 + 脱敏错误 + `audit.log_event`）。Handler 签名必须接收 `request: Request` 以便调用 `authz.actor_from_request(request)` 等函数。
     - 路由在 `bridge/main.py` 注册（`extension_name` 含 `.` 不含 `/`，用普通路径参数 `{extension_name}`，不用 `:path` 以免吞掉后续斜杠）。
  4. `capabilities.py` 的 `capabilities_for` 把 `driver.extensions(sid)` 转成 `capabilities["nativeCommands"]` 声明字典（客户端 `session.status` 里自动带上，仅含 `title/description/paramsSchema/minRole/confirm/timeoutMs`）。
  5. `pyproject.toml` bump + `CHANGELOG.md`。
- **W4-A 验收测试（`tests/test_extensions.py`）**：
  - 非白名单命令名 → 404 `code=40420`；
  - 参数不符合 `additionalProperties:false` / 缺 required → 400 `code=40020`，且 handler 未被调用；
  - `viewer` 设备/角色发 `POST` → 被 `main.py` 中间件直接 403 拦截（不进入 handler）；
  - `operator` 角色（普通非 cap-token 设备 token）调 `minRole="owner"` 的命令 → handler 内 `(a)` 返回 403 `code=40300`，`audit` 有拒绝记录；
  - `operator` 角色的 capability token（`role=operator`）其 `scopes` 为 `["session.prompt"]`（不含 `session.extension` 或 `ext:...`）时调扩展 → 被 `(b)` 拦截 403；在 `scopes` 里补上 `"ext:<name>"` 后放行；
  - 跨 backend 场景：`current_backend()` 为 `"claude"`，设备 grant 只给了 `"claude"`，对 `driver.provider_name="kimi"` 的会话调 `kimi.*` 扩展 → 被 `(c)` 拦截 403；
  - `ExtensionSpec(min_role="viewer", ...)` 或 `min_role="viewer"` 名字含 `"delete"` → `validate_spec` 直接抛 `ValueError`；
  - 正常 Owner（Bearer 桥 token）调 `kimi.session.get_raw_state`（mock 原生只读返回，其中含 `"api_key": "sk-test"` 字段）→ 200 且响应 JSON 里 `"api_key"` 已被脱敏/剔除，且 `session.status` 的 `nativeCommands` 含该扩展声明。

### Wave 5：客户端消费 `capabilities` + 桌面兜底渲染 `provider.event`（只合 main，不发版）
**依赖**：W2-B `merged`（桌面/安卓消费 `capabilities`）。W5-B（桌面 `provider.event` 兜底 UI）依赖 W2-B 即可（WS 框架层支持未知 op 即可测），可与 W4 并行。iOS 不动。

- **跨机 proxy 下的能力获取提醒（安卓实现注意）**：安卓走 `LedgerProxy`（HTTP 代理）时 `session.status` 来自桥的 WS 帧，若部分链路只经 HTTP 轮询，`session.status` 可能只在 WS 订阅时到达。因此安卓在会话打开后若 WS 未及时推 `session.status`，允许回落现有行为（`sessionCapabilities == null` 时不隐藏 `/compact`），**绝不因没收到 `capabilities` 而禁用功能**。可在 `ChatActivity` 现有 HTTP 会话详情返回的 `driver` 字段之外，由桥在 `GET /api/v1/sessions/{session_id}` 响应 `data` 里附带可选 `capabilities` 对象（与 `session.status.capabilities` 同构，**属于向后兼容的可选字段**）——W2-B 顺手在 `GET /sessions/{id}` 的 `data` 里加 `"capabilities"`（读取走 `capabilities_for(sid)`，桥端 test 覆盖），安卓优先在 HTTP 会话详情刷新时更新 `sessionCapabilities`，WS `session.status` 到达时即时覆盖，双通道都安全。

- **任务 W5-Android（`~/kimi-mobile-app`，只改代码不升版本不发 APK）**：
  1. 新增 `SessionCapabilities.kt`：解析 `session.status` 的 `capabilities`（兼容平铺与 `payload` 包裹，取值只认 `supported/degraded/unsupported`，其他视为 `unsupported`）。
  2. 在会话 ViewModel/Activity 状态里保存 `sessionCapabilities: Map<String, String>?`（默认 `null` = 未收到过）和 `sessionCapabilitiesId: String`（切会话清空）。在现有 `onSessionStatus` 回调（`WsClient.kt:306` 已回调）里同时解析并更新它（先读 `WsClient` listener 与 `ChatActivity` 现有实现确定落点）。
  3. `/compact` 入口控制（`ChatActivity.kt` 1924 行斜杠补全列表与 1994 行执行分支）：
     - 仅当 `sessionCapabilities != null && sessionCapabilities["compact"] == "unsupported"` 时：斜杠补全列表过滤掉 `/compact`；用户手动输入 `/compact` 发送时弹 toast/系统提示「当前会话不支持压缩上下文」并 return（不入队、不调接口）。
     - 当 `sessionCapabilities == null` 或值为 `supported` / `degraded` 时：**保持现有行为完全不变**。
     - 若 `ChatActivity` 当前实际未订阅 `WsClient.onSessionStatus` 而是经 `ConnectionManager.Listener.onSessionStatus` 收 busy（已核实 `ConnectionManager.kt:78` 签名只有 `(serverUrl, sessionId, busy)`），不要大改 ConnectionManager 全局接口签名：优先在 `ChatActivity` 拉取/刷新会话详情（HTTP `GET /api/v1/sessions/{id}`）时从返回 JSON 读取 `capabilities` 更新 `sessionCapabilities`，并在现有 `onSessionStatus` 回调处尽力挂接即可——以 G0 单测覆盖「纯函数解析 + 入口过滤/拦截逻辑」为主。允许 `allowed_paths` 含 `app/src/main/java/com/kimi/mobile/Api.kt` 与 `app/src/test/java/com/kimi/mobile/SessionCapabilitiesTest.kt`。
  4. 单测：`SessionCapabilitiesTest`（解析平铺/嵌套/未知值）+ `/compact` 可见性纯函数测试（未收到能力显示；收到 `unsupported` 隐藏且拦截；收到 `supported` 显示）。`./gradlew testDebugUnitTest` 通过。
  5. **不改 `build.gradle.kts` 版本号、不更新 `CHANGELOG.md` 发版段（可在 `CHANGELOG.md` 顶部 `[Unreleased]` 节记一行，若仓库无 Unreleased 习惯则只提交代码）**。

- **任务 W5-Desktop（`~/kimi-desktop`，只改代码不升版本不发 DMG）**：
  1. 新增 `SessionCapabilities.kt`（同上规则）+ `AppState` 增加 `sessionCapabilities: Map<String, String>`（`activeSessionId` 变化时重置为空 map 并记 `capabilitiesLoaded=false`）。
  2. 在 `MainScreen.kt:2521 onSessionStatus` 现有回调里解析并写入 `state.sessionCapabilities`（保留现有 `busy` 更新逻辑不动）。
  3. `/compact` 控制：`MainScreen.kt:141` 斜杠命令列表在展示时若 `capabilitiesLoaded && sessionCapabilities["compact"] == "unsupported"` 则过滤 `/compact`；3261 行执行分支前加同样判断，命中则走现有 `state.messages.add(ChatMessage(..., "assistant", "当前会话类型不支持压缩历史"))` 提示并 return。其余 `steer/cancel/fork/undo` 本期仅在 `capabilities` 值非 `unsupported` 时维持现状（**桌面若已有对应按钮且能明确对应 capability，再按值隐藏；没有就不动**）。
  4. `provider.event` 桌面兜底渲染（§4.4）：
     - `WsClient.kt` 的 `when (op.optString("op"))` 加 `"provider.event" -> listener.onProviderEvent(op)`（接口默认空实现 `fun onProviderEvent(event: JSONObject) {}`）；
     - `MainScreen.kt` 实现 `onProviderEvent`：只处理当前 `activeSessionId` 的事件；格式化为 `原生扩展事件 · ${event.optString("event")}` + 截断 1500 字的 `data` JSON 字符串，用现有 `state.messages.add(ChatMessage("sys-native-" + ..., "assistant", text))` 追加；**加每会话每秒最多 3 条限流**（超出的计数合并到提示文案或静默记 debug 日志，不卡 UI）。
  5. 单测：`SessionCapabilitiesTest` + `provider.event` 限流归约纯函数单测；`./gradlew test --offline` 全绿。**检查 `git diff` 无新增 `Color.` / `Brush.` / `Surface(` 视觉改动**。
  6. **不 bump 版本号**，代码留在 `main` 等下次大更新连同 `e5b2554`（Mac 自更新修复）一起发。

---

## 7. 测试、验收与派工纪律汇总

### 7.1 桥端回归与门禁防坑（吸取 compact P0 教训）
- **测试范围**：`pytest tests/` 全量跑。注意 HANDOFF `0c`：账本 G0 有「全量 pytest 600s SSH 超时（rc=120）被判失败」的已知假红问题——派工时 `gates` 保持 `["G0","G1"]`（合同默认规则），但若工人本地全量 pytest 耗时接近 G0 超时，**主控审批时若遇 G0 environment/timeout 假红，先核实 G1 与分支 HEAD 一致再按既有规程处理，不让工人为此反复改合同绕过门禁**。
- **`pyproject.toml` 必改**：每个桥波次都升 patch + 写 `CHANGELOG.md`，因此都会触发 G1.5 high → 进批 2 由主控 `g15_delegated_approve`（附 `diff_text`）审批。派工合同时把这个写进给工人的说明里，**工人只做交付到 `bridge/<wsid>`，严禁自行合并或推 main**。
- **禁止写入硬编码个人环境**：Driver、Extension、事件日志全部是通用代码。比如 `kimi.session.get_raw_state` 必须走 Driver 已有的原生代理连接配置，严禁写死 `127.0.0.1:58627` 或某台个人机器地址；原生不可达时返回标准 `TurnResult(http_status=503, code=50310, msg="native runtime unavailable")` 而非裸抛栈。

### 7.2 验收「接新 Harness 容易了」到底看什么（可检验的终局标准）
全部波次合并后，用下面 4 个客观测试作为专项 Done 的定义（写进总验收脚本）：
1. **归属不漂移**：在 `BRIDGE_BACKEND=claude` 进程里，对一个 `driver="codex-app-server"` 的会话执行 `steer/cancel/compact/fork` 分派测试，100% 路由到 `CodexAppServerDriver`；`session_meta` 中的 `driver` 在任何操作后不变。
2. **能力驱动 UI**：把某测试 Driver 的 `compact` 声明改为 `unsupported` 并在 WS 发 `session.status`，桌面与安卓的 `/compact` 入口均隐藏；改回 `supported` 重新订阅后恢复显示——全程不改客户端代码。
3. **未知事件可追**：构造一个 Codex 未知 notification / Claude 未知 `type` 帧发给桥，WS 主流 turn 正常完成不受干扰，`GET /api/v1/sessions/{id}/native-events` 能查到该原始帧完整 JSON。
4. **受控命令闭环**：通过 `GET /sessions/{id}/extensions` 或 `session.status` 拿到 `kimi.session.get_raw_state` 声明，调 `POST .../extensions/kimi.session.get_raw_state` 返回脱敏后的原生状态；用 `viewer` token 发 POST 被中间件 403 拒绝，用 `operator` token 调 `minRole=owner` 的测试扩展被 handler `(a)` 403 拒绝并留审计。

### 7.3 派工拓扑图（主控直接按此下 `dispatch_nl.py` 单）

```
W1-A (桥: driver_router + bind_driver + describe_driver 修正)
   │
   ▼
W2-A (桥: 4个主力 Driver 实现 + prompts/steer/cancel/undo/fork/compact 切 get_driver)   ──┐
   │                                                                                    │（同仓同文件严格串行）
   ▼                                                                                    │
W2-B (桥: capabilities.py + 动态 session.status + 订阅推 status + 新建绑 driver + 读端点收口 + 静态契约测试)
   │
   ├──► 主控无 running 任务时重启本机三桥真机冒烟（不派工）◄──
   │
   ├──────────────► W3-A (桥: native_event_log + 3处探针 + GET native-events)
   │
   ├──────────────► W4-A (桥: extensions.py + api_extensions.py + nativeCommands 进 capabilities)
   │                  （W3-A 与 W4-A 可并行，最多 2 并发，文件基本不重叠；main.py 注册 router 各加 1 行由主控解冲突）
   │
   ├──────────────► W5-Android (安卓仓: capabilities 消费 + /compact 按能力控制；不 bump 不发版)
   │
   └──────────────► W5-Desktop (桌面仓: capabilities 消费 + /compact 控制 + provider.event 兜底限流渲染；不 bump 不发版)
                     （W5-Android 与 W5-Desktop 不同仓，可与 W3-A/W4-A 并行，但受「同仓并行上限 2」与整体在途上限约束）
```

**iOS 完全不派工、不改文件、不发版。** Mac 自更新修复（`e5b2554`）与 W5-Desktop 都累积在桌面 `main`，等 owner 下次下令发大版本时统一 bump 打包。

---

## 8. 未决与风险（提前写明，避免工人自由发挥）

1. **`grants.py` 不改 `_BRIDGES` 常量**：扩展权限只走 `authz` 已有角色/token scope + handler 内 `effective_authz` 只读校验。若未来要让第三方设备通过 `grants.json` 精细授权某个 `ext:xxx` scope，单独立项升级 grants schema。
2. **ACP Generic Driver 不在本次实现**：本方案把 `ProviderDriver` 接口定型后，`AcpGenericDriver` 以后只需实现 `ProviderDriver` 并在 `DRIVERS` 注册，天然满足「ACP 作为第 3 优先级长尾接入」的策略，不需要本次提前写一个没人用的空 ACP 类。
3. **`POST /sessions` 默认 Driver 选择不改变现有产品默认行为**：本专项只把「选择结果显式落到 `meta.driver`」做扎实，**不擅自把默认新建从 native 改成 sdk 或反之**。
4. **`provider.event` 桌面兜底渲染的限流与开关**：桌面渲染 `provider.event` 是默认开启的（限流 3 条/秒），因为 Driver 侧白名单只放行低频事件；若后续某个 Driver 声明了高频 `provider.event`（如 delta 流），**契约规定 delta 类流式事件禁止走 `provider.event`**（必须映射成标准 frame op 走合并器），这条写进 `ExtensionSpec` 校验规范。
