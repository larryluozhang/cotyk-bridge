# Bridge API 三后端支持矩阵审计（2026-11-21）

审计方法：读 `bridge/api_*.py` 全部路由 × claude/codex/kimi 三后端实现（`backend.py` 分发、`codex_backend.py`、`kimi_backend.py`、`claude_proc.py`、`jsonl_store.py`、`session_meta.py`），逐端点核对存在性 / 语义 / 错误信封。

## 端点 × 后端矩阵

| 端点 | claude | codex | kimi | 结论 |
|---|---|---|---|---|
| GET /healthz /version /meta /info /audit /config PATCH /config /cli-config PATCH /cli-config PUT /cli-config/secrets/{key} | ✅ | ✅ | ✅ | 后端无关 |
| POST /files GET /files/{file_id} | ✅ | ✅ | ✅ | 后端无关（filecache） |
| GET /devices POST /pairing/* POST /devices/{id}/revoke GET/POST/DELETE /grants | ✅ | ✅ | ✅ | 后端无关 |
| GET /{sid}/approvals POST /{sid}/approvals/{id} | ✅ | ✅ (decide_approval) | ✅ (decide_approval) | ✅ parity |
| GET /{sid}/questions POST /{sid}/questions/{id} | ✅ (decide_question) | ✅ | ✅ (decide_question 存在；provider 侧暂无 question 产生源，端点本身可响应) | ✅ |
| POST /{sid}:abort | ✅ (interrupt) | ✅ | ✅ (interrupt: stop+清队列+广播 cancelled) | ✅ parity |
| POST /search | ✅ jsonl 扫描 | ✅ list+读消息补搜 | ❌→✅ **FIX-20261121-6**：此前落 claude jsonl 分支，kimi 会话（无 jsonl）永远搜不到；现走 session_meta 标题 + BRIDGE_DIR/messages 消息档内容 | 已修 |
| GET /sessions | ✅ | ✅ | ✅ FIX-6 独立列表（先例已修） | ✅ |
| POST /sessions | ✅ uuid sid + meta | ✅ 自建 tid + meta 迁移 | ✅ 复用 claude 路径（meta 落库、worktree 支持） | ✅ |
| GET /sessions/{sid}/worktree POST :worktree:close | ✅ | ✅ | ✅ | 后端无关（worktree 模块） |
| GET /sessions/{sid} | ✅ busy+usage | ✅ rpc usage | ⚠️ busy 正确（registry）；usage 恒 (0,0)（jsonl_store 对无 jsonl 会话返回 0）——kimi 无上下文用量数据源，诚实降级 | 可接受 |
| GET /sessions/{sid}/messages | ✅ | ✅ | ✅ 桥存消息档优先，回落 wire 翻译（FIX-9102C） | ✅ |
| POST /sessions/{sid}/prompts | ✅ 排队 | ✅ | ✅ 排队 + 首条自动命名 | ✅ |
| POST /prompts:steer | ✅ | ✅ | ✅ 排队注入语义（steer.queued 回执） | ✅ |
| GET /sessions/{sid}/prompts?status=queued | ✅ queue_state | ✅（FIX-20261121-4） | ❌→✅ **FIX-20261121-5**：KimiSession 缺 queue_state()，已入队时 AttributeError→500；现对齐 codex/claude 形状（queued: prompt_id/content/created_at + active） | 已修 |
| POST :undo | ✅ jsonl 截断 | ✅ | ✅ 显式拒绝 40911（先例） | ✅ |
| POST :fork | ✅ | ✅ | ❌→✅ **FIX-20261121-7a**：此前落 claude jsonl 路径回误导性 40404"会话不存在"；现显式 40911"kimi 会话不支持 fork" | 已修 |
| POST :compact | ✅ headless /compact | ✅ | ❌→✅ **FIX-20261121-7b**：此前回误导性 40910"空历史无法 compact"；现显式 40911"kimi 会话不支持 compact" | 已修 |
| POST :archive / :delete / :restore | ✅ meta | ✅ | ✅ meta（后端无关） | ✅ |
| GET /sessions/{sid}/profile POST profile | ✅ | ✅ | ✅ meta | ✅ |
| GET /models | ✅ settings env | ✅ model/list | ⚠️ 落 claude settings env 路径：kimi 桥上模型名来自 ANTHROPIC_* env——若 kimi 桥与 claude 桥同机共享 settings，列表可用但不精确（kimi CLI 无 model/list RPC，无更好数据源） | 报告级 |
| GET /workspaces | ✅ jsonl cwd 聚合 | ✅ thread/list | ❌→✅ **FIX-20261121-8**：此前 meta 兜底只聚 owner 会话，非 owner kimi 会话 cwd 不计入 → kimi 桥 /workspaces 永远空；现 meta 非 owner cwd 也聚合 | 已修 |

## WS 帧 parity

`bridge/ws.py` 的 ops 广播（turn.upsert / steer.queued / work_changed / 审批卡）三后端统一走 hub，kimi 的 `turn.upsert`（failed/cancelled）与 `steer.queued` 已在 kimi_backend 内对齐 claude/codex 语义。无独立缺口。

## 本次修复（仿 FIX-20261121-3/4 先例）

- **FIX-20261121-5** kimi `queue_state()`：`bridge/kimi_backend.py`（含入队补 `created_at`）
- **FIX-20261121-6** kimi `/search`：`bridge/api_sessions.py` `_search_kimi()`（标题 + 桥存消息档）
- **FIX-20261121-7** kimi `:fork` / `:compact` 显式 40911 拒绝：`bridge/api_sessions.py`
- **FIX-20261121-8** `/workspaces` meta cwd 兜底聚合：`bridge/api_misc.py`
- 回归测试：`tests/test_kimi_parity_fixes.py`（9 用例全过）

## 遗留（报告级，不修）

1. kimi `GET /sessions/{sid}` usage 恒 (0,0)：无数据源，需 kimi CLI 暴露 usage 才能补。
2. kimi `/models` 借用 claude settings env：同机共享 settings 时可用，独立部署 kimi 桥时需按 kimi CLI 实际模型配 env。
3. `api_sessions.list_sessions` 中第 223 行起的第二个 `if backend.is_kimi():` 为不可达死代码（192 行已 return），行为以彼为准，建议后续清理。
4. 本机（macOS py3.9）跑 `tests/test_kimi_listing.py` 因 `tomllib`（py3.11+）ImportError，属环境问题非本次改动引入（stash 验证原样失败）；目标运行环境（Linux 服务 py3.11+）不受影响。

## 验收附录（2026-11-21 复核）

- 交付 commit：09d1b17（分支 bridge/2c159aa6ee4d4a7ea9c859f6c75616ba，已推中心仓 origin）。
- 环境事实：合同路径 /mnt/存储/claude-bridge-worktrees/… 在本机（macOS，无 /mnt 挂载、无 sudo）不存在；实际 worktree 建于 ~/claude-bridge-worktrees/2c159aa6ee4d4a7ea9c859f6c75616ba，与中心仓同一 origin。
- 更正：先前报告所记 api_sessions.py:223 "死代码" 有误——_jsonl_active_after_delete 在 /sessions 过滤路径（:313）实际使用，未改动。
- 复跑证据：tests/test_kimi_parity_fixes.py 9/9 OK；tests/test_kimi_steer.py 10/10 OK（2026-11-21 北京时间）。
- 遗留大缺口（未修，见上表）：kimi usage 无数据源恒 (0,0)；kimi /models 借 claude settings env；二者需 CLI 侧数据通道，超出小修边界。

## FIX-20261121-9（追加，2026-11-21）

- 兼容性缺口：bridge/codex_backend.py 与 bridge/cli_config.py 模块级 import tomllib（py>=3.11 才有）、cli_config 顶层 import tomli_w，py<3.11 解释器上导致依赖链（api_misc → cli_config → …）导入即炸，test_kimi_listing 6 用例全灭。
- 修复：新增 bridge/toml_compat.py（tomllib → tomli → 报错桩三级退化，TOMLDecodeError 继承 ValueError 保持调用方 except 语义）；codex_backend/cli_config 改从兼容层导入；tomli_w 可选化（缺失时 PATCH 回 serialize_failed，GET/读取不受影响）。
- 验证：mac py3.9 复跑 test_kimi_listing 6/6 OK、test_kimi_parity_fixes 9/9 OK、test_kimi_steer 10/10 OK；146（py3.14）import-ok + 两套测试 OK。
