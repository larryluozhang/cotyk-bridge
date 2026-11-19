# 迁移记录：mac:9101 codex 桥 → cotyk-bridge 1.0.0（MIG-2）

- 日期：2026-11-19（北京时间，下同）
- 执行环境：mac 本机，launchd 用户域单元 `com.cherrot.codex-bridge`
- runbook：`docs/migration-runbook.md` §0.3 / §2（MIG-1 八条勘误已修入正文后首次执行 mac 节）
- 结论：**迁移成功，无回滚**。切换时间 2026-11-19 13:52，观察期至 2026-11-21 13:52。

## 0. 执行说明（两个会话的分工）

本迁移由同一任务（MIG-2）的两次派发接力完成：

1. **执行**（13:47–13:55，worktree `717da041`）：完成迁移前快照、新代码落位、launchd 停旧起新切换、首轮五冒烟，迁移记录草稿 commit `b14c020`（分支 `bridge/717da0417dbf4d4da67faf6b40ea7d0c`，未合入 main）。
2. **独立核验**（14:38–14:42，worktree `f98e5c4b`，本文档）：未重复执行切换（单写铁律下旧代码已停、新代码健康运行，重切无意义且徒增风险），按 runbook 全量核验执行结果并**独立复测五冒烟**，全部通过。本文档为正式迁移记录。

## 1. 迁移前快照（runbook §0.3 + §2.1）

快照目录：`mac:~/.claude-bridge/migration-snapshots/20261119-1347*`

| 项 | 值 | 存证文件 |
|---|---|---|
| 版本/身份 | `backend=codex, version=0.1.0, bridge_id=d5753a2f-c645-432c-81de-33212147c528`（旧桥无 `/api/v1/version`，用 `/info`+`/meta` 取证） | `.version` / `.meta` |
| bridge_id | `d5753a2f-c645-432c-81de-33212147c528` | `.bridge_id` |
| 会话数 | 328（与 claude:9100 合并基线，见 §2 勘误候选 3） | `.sessions.count` |
| worktree 数 | 125（`~/.claude-bridge/worktrees`） | `.worktrees.count` |
| codex 后端会话数 | 46（jq 解析 `sessions/*.json` 的 `backend` 字段） | `.codex-sessions.count` |
| token/配置 | token、config.json 已备份 | `.token` / `.config.json` / `.dir-listing` |
| 旧代码基线 | `6d860bfbc002d0b7b39417893cbe18f6c4aea943`（`/Users/cherrot/kimi-mobile-app`） | `.old-code.commit` |
| codex CLI | `codex-cli 0.167.0`（`/usr/local/bin/codex`） | `.codex-version` |
| launchd 单元备份 | `com.cherrot.codex-bridge.plist` 原文（ProgramArguments 指向 `~/kimi-mobile-app/bridge/.venv/bin/uvicorn`） | `.codex-bridge.plist.bak` |

判定：bridge_id 非空、基准齐全 → **通过**（五禁#2 满足）。
核验对账（14:38）：当前 sessions 329（+1 为执行会话的冒烟会话）、codex 会话 47（同因）、worktrees 125（不变）；旧代码目录 commit 与快照一致。

## 2. 新代码落位与 launchd 切换（13:47–13:52 执行）

- 代码：`~/cotyk-bridge`（mac 侧独立克隆），`git pull --ff-only origin main` → HEAD=`e7003c5`（main，pyproject version=1.0.0；无 tag，按勘误⑧以 pyproject + git describe 为准）。
- venv：`python3.11 -m venv .venv && pip install -e ".[dev]"` → 成功；`.venv/bin/python -c "import bridge"` → ok。
  **执行插曲（勘误候选 1）**：目标目录已存在当日 02:46 预建的陈旧 `.venv`（entry-point 脚本 shebang 指向已删除路径），`venv`/`pip install -e` 均不修复既有脚本，导致 uvicorn 无法 exec（launchd 退出码 78）；`rm -rf .venv` 全量重建后恢复。
- 切换（停旧起新，单写）：plist 仅改 `ProgramArguments[0]` → `/Users/cherrot/cotyk-bridge/.venv/bin/uvicorn`、`WorkingDirectory` → `/Users/cherrot/cotyk-bridge`，其余字段原样（env `BRIDGE_BACKEND=codex`、`--port 9101`、日志 `~/.claude-bridge/logs/codex-bridge.err`、KeepAlive）。`launchctl unload` → 确认旧进程（pid 77758）完全退出 → `launchctl load`；新进程 pid 34644（13:52 拉起）。
- 数据目录 `~/.claude-bridge` 原地未动（RFC-001 §8）。
- 回滚 dry-run（五禁#4）：`.codex-bridge.plist.bak` 存在且 `plutil -lint` 通过，回滚命令演练通过。

## 3. 回归五冒烟（§0.5，独立复测 14:39–14:42）

复测会话：`01a1f288-115a-7fa2-83e1-5c83a648a66c`（backend=codex，标题 mig2-smoke；`POST /api/v1/sessions` 响应字段 `data.id`，符合勘误⑦）。

| # | 项目 | 结果 | 证据 |
|---|---|---|---|
| 1 | app 连接 | **通过** | `GET /api/v1/version` → `{"version":"1.0.0","api_version":"v1","bridge_id":"d5753a2f-…"}`，bridge_id 与快照一致 |
| 2 | 会话收发 | **通过** | 新建 codex 会话两轮 `POST …/prompts` → assistant 正常回复（"1+1 等于 2"），`GET …/sessions/{id}` turn 结束 `busy:false` |
| 3 | 审批 | **替代判定通过** | `POST …/approvals/nonexistent-id` → `40404 "approval 不存在或已处理"`（路由/鉴权/信封正常）。端到端审批卡依赖模型真实发起 exec，本次未触发（同 MIG-1 遗留项，非迁移回归） |
| 4 | steering | **通过** | 长 turn（量子纠缠 500 字）进行中第二 prompt 入队 → `GET …/prompts?status=queued` 取 `prompt_id=1d5d43ab…` → `POST …/prompts:steer` → `{"steered":true}`；同一 turn 的 assistant 回复（1051 字符）结尾带插话要求的 `STEEROK` 标记，证明注入当前 turn 生效 |
| 5 | inbox | **桥端佐证通过** | inbox 属 app 端功能，桥端无 inbox API；`GET /api/v1/audit?limit=8` 确认 prompts/steer/approvals 事件全部落账（actor/endpoint/status 齐全） |

切换后日志健康基线：`codex-bridge.err` 全部 624 处 traceback 均位于新进程启动行（`Started server process [34644]`，第 46201 行）之前，属旧代码关停噪声；切换后仅见 WS 连接与无 token 探针的 401 警告，无异常。进程单实例、单写成立。

判定：五项全过，**回滚序列未执行**。

## 4. 观察期与回滚预案

- 观察期 **48h**：2026-11-19 13:52 → 2026-11-21 13:52。
- 回滚触发信号（runbook §1.3）：`~/.claude-bridge/logs/codex-bridge.err` 出现未捕获 traceback 且桥进程重启 >2 次/小时；五冒烟任一由过变挂；`/api/v1/version` 连续 5 分钟不可达。
- 回滚序列（已 dry-run）：
  ```bash
  cp ~/.claude-bridge/migration-snapshots/20261119-1347.codex-bridge.plist.bak \
     ~/Library/LaunchAgents/com.cherrot.codex-bridge.plist
  launchctl unload ~/Library/LaunchAgents/com.cherrot.codex-bridge.plist
  launchctl load   ~/Library/LaunchAgents/com.cherrot.codex-bridge.plist
  # 对账：git -C /Users/cherrot/kimi-mobile-app rev-parse HEAD == 6d860bfb…；数据目录全程未动，无需数据回滚
  ```

## 5. runbook 勘误候选（本次新增，走修复单）

1. **复用既有 venv 的 shebang 陷阱**：§1 Step 1 假设全新克隆；目标目录若已存在陈旧 `.venv`（脚本 shebang 指向失效路径），`python -m venv` 与 `pip install -e` 均不修复。建议增补判定：复用既有 venv 时校验 `head -1 .venv/bin/uvicorn` 的 shebang 指向本 venv，否则 `rm -rf .venv` 重建（§2 执行插曲实证，launchd 退出码 78）。
2. **mac 部署路径与单元名**：§1/§2 的 `/opt/cotyk-bridge/releases/1.0.0` 与 `com.cotyk.bridge.plist` 与 mac 实际部署（`~/cotyk-bridge`、`~/Library/LaunchAgents/com.cherrot.<backend>-bridge.plist`，日志 `~/.claude-bridge/logs/<backend>-bridge.err`）不符，建议正文注明"路径/单元名以既有部署为准"（与 §4.2 systemd 的既有约定对齐）。
3. **mac 数据目录共享**：mac:9100 与 mac:9101 的 plist 均未设 `CLAUDE_BRIDGE_DIR`（已核实，两 plist 均无该键），两桥共用 `~/.claude-bridge`（bridge_id/token/sessions/worktrees 相同）。含义：§0.3 快照的会话数/worktree 数为两桥合并基线；"停旧起新"只针对目标桥单元，另一桥保持运行不受干扰。

## 6. 遗留项

1. **审批链路端到端未验证**：依赖模型真实发起 exec 工具调用（同 MIG-1 遗留项 1），本次以桥端替代判定通过；待模型侧可触发后补验审批卡→批准→回写。
2. **冒烟会话残留**：`01a1f288-115a-7fa2-83e1-5c83a648a66c`（复测）、`01a1f25b-f498-7c23-8513-09773daa5e5b`（执行轮）留存在 sessions 中，需要时可 `:archive`/`:delete`。
3. **`/api/v1/info`、`/api/v1/meta` 硬编码 `0.1.0`**：cotyk-bridge 新代码遗留字符串（MIG-1 遗留项 3 同款，本次复测确认仍存在），以 `/api/v1/version` 为准，待修复单处理。
4. §5 勘误候选 3 项 → 需开修复单修正 runbook 正文。
