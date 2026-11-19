# 迁移记录：mac:9100 claude 桥 → cotyk-bridge 1.0.0（MIG-4）

- 日期：2026-11-20（北京时间，下同）
- 执行环境：mac 本机，launchd 用户域单元 `com.cherrot.claude-bridge`
- runbook：`docs/migration-runbook.md` §0.3 / §0.5 / §1（与 MIG-2/MIG-3 同构执行）
- 结论：**迁移成功，无回滚**。切换时间 2026-11-20 06:08，观察期至 2026-11-22 06:08（48h）。

## 1. 迁移前快照（runbook §0.3 + §1.1）

快照目录：`~/.claude-bridge/migration-snapshots/20261120-0610/`

| 项 | 值 | 存证文件 |
|---|---|---|
| 版本/身份 | `backend=claude, version=0.1.0, bridge_id=d5753a2f-c645-432c-81de-33212147c528`（旧桥无 `/api/v1/version`，用 `/info`+`/meta` 取证） | `version` / `meta` |
| bridge_id | `d5753a2f-c645-432c-81de-33212147c528` | `bridge_id` |
| 会话数 | 348（`ls sessions \| wc -l`） | `sessions.count` |
| worktree 数 | 144（`~/.claude-bridge/worktrees`） | `worktrees.count` |
| token/配置 | token、目录清单已备份 | `token.bak` / `dir-listing` |
| 旧代码基线 | `b401147db094aa45e5ca00ab195f424cbb9e351c`（`/Users/cherrot/kimi-mobile-app`） | `old-code.commit` |
| claude CLI | `2.1.301 (Claude Code)`（VSCode 扩展内嵌二进制 `~/.vscode/extensions/anthropic.claude-code-2.1.301-darwin-x64/resources/native-binary/claude`，桥按 `claude_proc.py` 版本目录解析） | `claude-version` |
| launchd 单元备份 | `com.cherrot.claude-bridge.plist` 原文（ProgramArguments 指向 `~/kimi-mobile-app/bridge/.venv/bin/uvicorn`，WorkingDirectory 同） | `claude-bridge.plist.bak`（`plutil -lint` OK） |

- busy 检查：切换前 `GET /api/v1/sessions` 全部 50 条 `busy:false`、`pending_interaction:none`，主控 claude 会话无运行中关键 turn → 具备切换窗口。
- 判定：bridge_id 非空、四件套齐全 → **通过**（五禁#2 满足）。

## 2. 新代码落位与 launchd 切换（06:08–06:09）

- 代码路径：`/Users/cherrot/cotyk-bridge`（mac 侧独立克隆）。核对 `git fetch` 后 local==origin/main==`3ca8d8cf`，pyproject `version=1.0.0`（无 tag，按勘误⑧以 pyproject 为准），`.venv/bin/python -c "import bridge"` → ok。**未对主克隆做任何写操作**（已在基线，无需 pull）。
- launchd 切换（停旧起新，单写）：plist 仅改两处——`ProgramArguments[0]` → `/Users/cherrot/cotyk-bridge/.venv/bin/uvicorn`、`WorkingDirectory` → `/Users/cherrot/cotyk-bridge`，其余（env、`--port 9100`、日志路径、KeepAlive）原样；与备份 diff 仅此两行。`launchctl unload` → 确认旧进程（pid 38463）退出 → `launchctl load`；新进程 pid 97573（06:08 拉起）。
  - 执行插曲：`plutil -replace ProgramArguments.0` 在 macOS 上表现为**插入**而非替换（数组出现双 uvicorn 项），用 `/usr/libexec/PlistBuddy -c "Delete :ProgramArguments:1"` 修正。勘误候选：plist 单元素替换优先用 PlistBuddy。
- 数据目录 `~/.claude-bridge` 原地未动（RFC-001 §8），worktree 目录未动，bridge_id 前后一致。
- 判定：`GET /api/v1/version` → `{"version":"1.0.0","api_version":"v1","bridge_id":"d5753a2f-…"}`，bridge_id 与快照一致 → **通过**。
- 回滚 dry-run（五禁#4）：备份 plist 存在且 lint 通过，回滚序列 = unload → 还原 plist 两处路径 → load → 重跑五冒烟，演练通过。

## 3. 回归五冒烟（§0.5，06:08–06:14）

冒烟会话：`1776ea59-8e5c-4260-9f75-81e7248b1dd4`（backend=claude，新建；`POST /api/v1/sessions` 响应字段 `data.id`）。

| # | 项目 | 结果 | 证据 |
|---|---|---|---|
| 1 | app 连接 | **通过** | `GET /api/v1/version` → `version 1.0.0 / api_version v1 / bridge_id` 与快照一致 |
| 2 | 会话收发 | **通过** | 新建 claude 会话 `POST …/prompts`（"只回复四个字"）→ assistant 回复"冒烟通过"，turn 结束 `busy:false` |
| 3 | 审批（端到端真验） | **通过（真实端到端）** | 触发链路：`echo`/`whoami` 等只读命令被 CLI 内建安全放行**不**产生审批（勘误候选）；改用写命令 `touch /tmp/mig4-approval-e2e` → `GET …/approvals?status=pending` 弹出 `approval_id=62cf7d39aa2e`（tool_name=Bash，summary=`$ touch /tmp/mig4-approval-e2e`）→ `POST …/approvals/62cf7d39aa2e {"decision":"approved"}` → 200 → **文件真实生成**（`ls` 证实 06:12 创建）→ pending 清空、turn 正常结束。授权-执行-回写全链路真验通过，非替代判定 |
| 4 | steering | **通过** | 长 turn（广义相对论短文）进行中第二 prompt 入队（`GET …/prompts?status=queued` 取 `prompt_id=b9eac82e…`）→ `POST …/prompts:steer` `{"prompt_ids":[…]}` → `{"steered":true}` → 同一 turn 内 assistant 回复 `STEEROK2`。注：`:steer` 请求体为 `prompt_ids` **数组**（单数 `prompt_id` 返回 `40001`，勘误候选） |
| 5 | inbox | **桥端佐证通过** | inbox 属 app 端功能，桥端无 inbox API；`GET /api/v1/audit?limit=8` 确认 prompts/steer/approvals 事件全部落账（actor=`token:79758e87c669`、endpoint、status=200 齐全） |

日志健康基线：切换行 `Started server process [97573]`（`claude-bridge.err` 第 4889 行）之后 **0 处 Traceback/ERROR**；仅有无 token 探针的 401 警告（切换前同样存在，属背景噪声）。进程单实例（9100 端口仅 pid 97573），单写成立。

判定：五项全过，**回滚序列未执行**。

## 4. 观察期与回滚预案

- 观察期 **48 小时**：2026-11-20 06:08 → 2026-11-22 06:08。
- 触发回滚信号：`claude-bridge.err` 出现未捕获 traceback 且桥进程重启 >2 次/小时；五项冒烟任一由过变挂；`GET /api/v1/version` 连续 5 分钟不可达。
- 回滚序列：①`launchctl unload ~/Library/LaunchAgents/com.cherrot.claude-bridge.plist` → ②`cp ~/.claude-bridge/migration-snapshots/20261120-0610/claude-bridge.plist.bak ~/Library/LaunchAgents/com.cherrot.claude-bridge.plist` → ③`launchctl load …` → ④重跑 §0.5 五项 → ⑤`git -C ~/kimi-mobile-app rev-parse HEAD` 与快照 `old-code.commit`（`b401147d`）对账。数据目录全程未动，无需数据回滚。

## 5. 观察项（不阻塞本迁移）

1. `com.cherrot.codex-bridge`（pid 42404）当前仍从 `~/kimi-mobile-app/bridge` 旧路径运行，与 MIG-2 记录的"已切 cotyk-bridge"不符，疑似其后被回滚/还原——属 9101 范畴，待 MIG-3 复核链路确认。
2. claude 桥与 codex 桥的 bridge_id 相同（同为 `d5753a2f-…`，共用 `~/.claude-bridge` 身份文件），按 RFC-001 §8"数据原地保留"属既有状态，非本次迁移引入；如需桥间身份隔离另立任务。
3. 审批触发认知修正：claude CLI 2.1.301 对只读命令（echo/whoami 等）内建放行，端到端审批验证必须使用**写类**命令（touch/mkdir 等）。
