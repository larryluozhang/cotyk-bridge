# COTYK Bridge 独立化 · 逐台迁移 Runbook（RFC-001 队列第三刀）

> 适用范围：五座桥逐台从 kimi-mobile-app `bridge/` 原地运行态，切换到独立仓 `cotyk-bridge`（SemVer 1.0.0）运行态。
> 决策依据：`docs/rfc-001-bridge-independence.md`（RFC-001）：渐进拆仓（§2）、桥独立 SemVer 1.0.0（§6）、OpenAPI v1 唯一契约（§4）、数据与身份原地保留（§8）、五禁（§3）、7 步 Resume Canary（§7）。
> 纪律：每步都有命令 + 预期输出 + 判定标准 + 回滚点；不存在"视情况而定"分支。任何一步判定失败，立即执行该步回滚点，不得带病继续。

---

## 0. 全局约定（五座桥通用）

### 0.1 环境变量与目录（RFC-001 §8：数据/身份原地保留）

桥运行所需环境变量与拆仓前完全一致：

| 变量 | 含义 | 默认 |
|---|---|---|
| `CLAUDE_BRIDGE_DIR` | 桥数据/身份目录（token、bridge_id、sessions、audit） | `~/.claude-bridge` |
| `CLAUDE_BRIDGE_PORT` | 监听端口 | `9100` |
| `CLAUDE_BRIDGE_WORKTREE_DIR` | worktree 根目录 | 桥目录下 |
| `CLAUDE_BRIDGE_HUB_DIR` | bare 仓 anchor 克隆目录 | 桥目录下 |
| `CLAUDE_BRIDGE_WORKSPACES_DIR` / `CLAUDE_BRIDGE_LOCKS_DIR` | 工作区/锁目录 | 桥目录下 |

迁移只切换**代码路径**（release 目录），数据目录、bridge_id、端口全部不变（RFC-001 §8）。

### 0.2 五禁（RFC-001 §3，迁移全程有效）

1. 禁并行双写：同一时刻同一桥只有一个代码版本在写 `CLAUDE_BRIDGE_DIR`。
2. 禁无快照切换：切代码前必须完成 §0.3 快照。
3. 禁跳过 Canary：mac:9102（kimi，app 主力）必须完成 §4.4 七步 Resume Canary 后才可切换。
4. 禁回滚预案缺失：每座桥的回滚序列必须在切换前演练过命令（dry-run 即可）。
5. 禁账本 API 穿透：迁移期间不得让 task-ledger 直接调桥的内部 API 绕过契约（一切走 OpenAPI v1，`contracts/openapi.yaml`）。

### 0.3 迁移前快照清单（每座桥通用模板）

在**旧代码运行态**下执行并落盘到 `$CLAUDE_BRIDGE_DIR/migration-snapshots/<日期>.txt`：

```bash
SNAP="$CLAUDE_BRIDGE_DIR/migration-snapshots/$(date +%Y%m%d-%H%M)"
mkdir -p "$(dirname "$SNAP")"

# 1) 版本与身份（旧桥 kimi-mobile-app 运行态无 /api/v1/version，用 /info + /meta 取证；新版 cotyk-bridge 才有 /version）
curl -s http://127.0.0.1:$CLAUDE_BRIDGE_PORT/api/v1/info | tee "$SNAP.version"
curl -s http://127.0.0.1:$CLAUDE_BRIDGE_PORT/api/v1/meta | tee "$SNAP.meta"
cat "$CLAUDE_BRIDGE_DIR/bridge_id" > "$SNAP.bridge_id"

# 2) 会话数 / worktree 数
ls "$CLAUDE_BRIDGE_DIR"/sessions | wc -l | tee "$SNAP.sessions.count"
find "$CLAUDE_BRIDGE_WORKTREE_DIR" -maxdepth 1 -mindepth 1 -type d | wc -l | tee "$SNAP.worktrees.count"

# 3) token / 配置
ls -la "$CLAUDE_BRIDGE_DIR" | tee "$SNAP.dir-listing"
cp -p "$CLAUDE_BRIDGE_DIR"/token* "$SNAP" 2>/dev/null || true

# 4) 旧代码基线
git -C <旧代码目录> rev-parse HEAD | tee "$SNAP.old-code.commit"
```

**判定标准**：`.version` 中 `bridge_id` 非空；`.sessions.count` 与 `.worktrees.count` 为切换后对账基准；快照目录写入成功即视为通过。
**回滚点**：快照本身只读，无回滚；快照缺失则禁止进入下一步（五禁第 2 条）。

### 0.4 配置导出与 cotyk-bridge 新仓布局对照表

| 旧位置（kimi-mobile-app `bridge/` 运行态） | cotyk-bridge 新位置 | 说明 |
|---|---|---|
| `bridge/` Python 包（原地） | `bridge/`（新仓根） | 包名不变，import 无感 |
| `bridge/config.py` 环境变量 | 不变（`bridge/config.py`） | 环境变量语义逐项一致（§0.1） |
| `deploy/launchd/cotyk-bridge.plist` | `deploy/launchd/cotyk-bridge.plist` | mac 桥改 `ProgramArguments` 代码路径 |
| `deploy/systemd/cotyk-bridge.service` | `deploy/systemd/cotyk-bridge.service` | 146 桥改代码路径 |
| `CLAUDE_BRIDGE_DIR` 数据目录 | **原地不动** | token/bridge_id/sessions/audit 不迁移 |
| `contracts/openapi.yaml` | `contracts/openapi.yaml` | 唯一契约（RFC-001 §4） |
| kimi-mobile-app 仓内 pytest | `tests/` | 运行 `.venv/bin/pytest tests/ -v` |

### 0.5 迁移后回归冒烟五项（每座桥通用，切完即跑）

| # | 项目 | 命令 / 操作路径 | 通过标准 |
|---|---|---|---|
| 1 | app 连接 | app 端选择该桥设备（或 `curl -s http://127.0.0.1:$PORT/api/v1/version -H "Authorization: Bearer $(cat $CLAUDE_BRIDGE_DIR/token)"`） | 返回 `{version:"1.0.0", api_version:"v1", bridge_id}` |
| 2 | 会话收发 | app 新建会话发一句 "ping"（API 直测见 §3.4 C2：发消息走 `POST /api/v1/sessions/{id}/prompts`，content blocks 数组；`GET …/messages` 只读） | 收到模型回复文本 |
| 3 | 审批 | 在会话中触发一个需审批的工具调用。**可达性说明**：端到端审批卡依赖模型真实发起 exec 工具调用；若后端模型（如 freellmapi GLM 系）从不发起 exec，无法端到端触发。**替代判定**：桥端审批路由存活且鉴权/信封正常——`POST /api/v1/sessions/$SID/approvals/nonexistent-id` 返回业务错误（如 `40404 "approval 不存在或已处理"`）即视为桥端链路正常，端到端待换用可发起工具调用的模型后补验 | app 弹审批卡，批准后工具执行；或替代判定通过 |
| 4 | steering | 会话 turn 进行中从 app 发插话 | 消息入队并在当前 turn 生效 |
| 5 | inbox | inbox 属 **app 端**功能，桥端无 inbox API；桥端通知源用 `curl -s "http://127.0.0.1:$PORT/api/v1/audit?limit=8" -H "Authorization: Bearer $(cat $CLAUDE_BRIDGE_DIR/token)"` 佐证事件落账 | app 端 inbox 页正常加载、可标记已读；桥端 audit 有对应事件记录 |

**判定标准**：五项全过才允许进入观察期；任一项失败立即执行 §观察期回滚序列。
**回滚点**：见各桥"观察期与回滚预案"。

---

## 1. mac:9100（claude 桥）

### 1.1 迁移前快照
按 §0.3 执行，端口变量设 `export CLAUDE_BRIDGE_PORT=9100`。另记录 claude 桥特有项：

```bash
which claude && claude --version | tee "$SNAP.claude-version"
ls "$CLAUDE_BRIDGE_WORKTREE_DIR" | wc -l | tee "$SNAP.worktrees.count"
```

**判定**：快照四件套（version/bridge_id/counts/dir-listing）齐全。

### 1.2 分步迁移

**Step 1 — 新代码落位**
```bash
git clone ssh://<146仓>/cotyk-bridge.git /opt/cotyk-bridge/releases/1.0.0
cd /opt/cotyk-bridge/releases/1.0.0
# 版本以 pyproject version + git describe 为准（仓内可能无 tag，checkout 不可假设 v1.0.0 存在；可补 tag）：
python3 -c "import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])"   # 预期 1.0.0
git describe --tags --always   # 有 tag 输出 vX.Y.Z，无 tag 输出 commit 短哈希
# 解释器按 pyproject requires-python（>=3.11）自动选择，不硬编码版本号：
for v in 3.14 3.13 3.12 3.11; do command -v python$v && PY=python$v && break; done
$PY -m venv .venv && .venv/bin/pip install -e '.[dev]'
```
- 预期输出：`pip install -e` 末行 `Successfully installed ...`
- 判定：`.venv/bin/python -c "import bridge; print('ok')"` 输出 `ok`。
- 回滚点：不动旧目录，删除 `/opt/cotyk-bridge/releases/1.0.0` 即回滚。

**Step 2 — launchd 指向新代码**
```bash
cp deploy/launchd/cotyk-bridge.plist ~/Library/LaunchAgents/com.cotyk.bridge.plist
# 确认 ProgramArguments 中 WorkingDirectory=/opt/cotyk-bridge/releases/1.0.0、--port 9100
launchctl unload ~/Library/LaunchAgents/com.cotyk.bridge.plist
launchctl load ~/Library/LaunchAgents/com.cotyk.bridge.plist
```
- 预期输出：`launchctl load` 无报错；`tail -5 /opt/cotyk-bridge/log/bridge.err.log` 无 traceback。
- 判定：`curl -s http://127.0.0.1:9100/api/v1/version` 返回 `api_version:"v1"` 且 `bridge_id` 与快照一致。
- 回滚点：把 plist 的 WorkingDirectory/uvicorn 路径改回旧目录，`launchctl unload && launchctl load`，回到旧代码运行态（数据目录未动，会话无损）。

**Step 3 — 回归冒烟**
执行 §0.5 五项。
- 判定：五项全过。
- 回滚点：Step 2 的 plist 回改。

### 1.3 观察期与回滚预案
- 观察期 **48 小时**。
- 触发回滚信号：`bridge.err.log` 出现未捕获 traceback 且桥进程重启 >2 次/小时；五项冒烟任一项由过变挂；`GET /api/v1/version` 连续 5 分钟不可达。
- 回滚序列：①`launchctl unload` → ②plist 路径改回旧目录 → ③`launchctl load` → ④重跑 §0.5 五项 → ⑤`git -C 旧目录 rev-parse HEAD` 与快照 commit 对账一致。数据目录全程未动，无需数据回滚。

---

## 2. mac:9101（codex 桥）

与 §1 完全同构，仅以下差异，其余步骤照 §1.1–§1.3 执行：

### 2.1 快照差异
```bash
export CLAUDE_BRIDGE_PORT=9101
which codex && codex --version | tee "$SNAP.codex-version"
# 会话落盘为 sessions/<id>.json（含 backend 字段），无 meta.json；用 jq 解析统计 codex 会话数
jq -r --slurp '[.[] | select(.backend=="codex")] | length' "$CLAUDE_BRIDGE_DIR"/sessions/*.json | tee "$SNAP.codex-sessions.count"
```
**判定**：`.codex-version` 非空。

### 2.2 迁移差异
- Step 1、Step 2 命令与 §1 相同，但 plist 端口改 `--port 9101`。
- Step 3 冒烟：会话收发必须**新建 codex backend 会话**验证（backend 为 codex 的会话走 `codex_backend.py` 的 thread/resume 路径）；审批与 steering 用该会话操作。

### 2.3 观察期与回滚
与 §1.3 相同（48h、同信号、同序列），回滚仅涉及 plist 路径与端口 9101。

---

## 3. mac:9102（kimi 桥，app 主力，压轴）

> 五禁第 3 条：9102 切换前必须完成 §3.4 七步 Resume Canary（RFC-001 §7）。压轴 = 前四座桥全部稳定进入观察期后才开始。

### 3.1 迁移前快照
```bash
export CLAUDE_BRIDGE_PORT=9102
# §0.3 全量快照，另加 kimi 特有项：
ls "$CLAUDE_BRIDGE_DIR"/sessions | wc -l | tee "$SNAP.kimi-sessions.count"
tail -50 /opt/cotyk-bridge/log/bridge.err.log > "$SNAP.pre-err-tail"   # 基线噪声
```
**判定**：快照齐全，且 `bridge_id` 与 app 中"当前主力桥"显示一致。

### 3.2 配置导出对照
照 §0.4 对照表执行；kimi 桥额外确认 `bridge/kimi_backend.py`、`bridge/kimi_messages.py` 已随包迁入新仓：
```bash
ls /opt/cotyk-bridge/releases/1.0.0/bridge/kimi_backend.py /opt/cotyk-bridge/releases/1.0.0/bridge/kimi_messages.py
```
- 判定：两文件均存在。
- 回滚点：文件缺失则使用上一 tag release，不上线。

### 3.3 分步迁移（步骤 1–2 与 §1 相同，端口 9102）

**Step 1 — 新代码落位**：同 §1 Step 1，目录 `/opt/cotyk-bridge/releases/1.0.0`（kimi 桥主机）。
- 判定/回滚点：同 §1 Step 1。

**Step 2 — 停旧、切新（单写，五禁第 1 条）**
```bash
launchctl unload ~/Library/LaunchAgents/com.cotyk.bridge.plist   # 停旧代码
# 改 plist WorkingDirectory/uvicorn 路径为新 release、--port 9102
launchctl load ~/Library/LaunchAgents/com.cotyk.bridge.plist
```
- 预期输出：桥进程拉起，`curl -s http://127.0.0.1:9102/api/v1/version` 返回 `version:"1.0.0"`。
- 判定：`bridge_id` 与快照一致。
- 回滚点：plist 改回旧路径，reload。

> 注意：切换后先跑 §3.4 Canary，Canary 通过才放 app 流量。

### 3.4 七步 Resume Canary（RFC-001 §7 摘录并展开）

Canary 用一个**专用 kimi 会话**（非 app 主力会话）走完整 resume 链路。会话创建后记录其 session_id 为 `$SID`。

**C1 会话冷启动**
```bash
curl -s -X POST http://127.0.0.1:9102/api/v1/sessions -H "Authorization: Bearer $(cat $CLAUDE_BRIDGE_DIR/token)" -d '{"backend":"kimi","title":"resume-canary"}'
```
- 预期输出：envelope 含新会话 id，字段为 **`data.id`**（非 `data.session_id`）：`SID=$(… | jq -r '.data.id')`。
- 通过标准：HTTP 200，`code:0`，`$SID` 非空。
- 中止条件：非 200 或 `code != 0` → 中止 Canary，回滚 Step 2。

**C2 首轮收发**
```bash
curl -s -X POST http://127.0.0.1:9102/api/v1/sessions/$SID/prompts \
  -H "Authorization: Bearer $(cat $CLAUDE_BRIDGE_DIR/token)" \
  -H 'Content-Type: application/json' \
  -d '{"content":[{"type":"text","text":"记住数字 47"}]}'
# 回复只读拉取：curl -s http://127.0.0.1:9102/api/v1/sessions/$SID/messages -H "Authorization: Bearer …"
```
- 通过标准：回复文本含对"47"的确认（模型复述数字）。
- 中止条件：超时 >120s 或回复为空 → 中止。

**C3 turn 结束确认**
```bash
sleep 3 && curl -s http://127.0.0.1:9102/api/v1/sessions/$SID | grep -o '"status": *"[^"]*"'
```
- 通过标准：status 为空闲态（非 running/streaming）。
- 中止条件：60s 后仍 running → 中止（进程残留，先手动 kill 残留 CLI 进程再中止）。

**C4 CLI 子进程销毁**
```bash
ps aux | grep -c "[kimi]"   # 或按桥实现的 CLI 进程名匹配
```
- 通过标准：该会话对应 CLI 子进程已退出（无活跃进程行）。
- 中止条件：进程仍存活 → kill 后 5s 复查，仍在则中止。

**C5 resume 接续（核心步）**
```bash
curl -s -X POST http://127.0.0.1:9102/api/v1/sessions/$SID/prompts \
  -H "Authorization: Bearer $(cat $CLAUDE_BRIDGE_DIR/token)" \
  -H 'Content-Type: application/json' \
  -d '{"content":[{"type":"text","text":"我刚才让你记住的数字是多少？"}]}'
```
- 通过标准：回复文本含 **47**（证明 jsonl 历史 `--resume` 接续成功，见 `bridge/claude_proc.py:105` 的 resume 语义在 kimi 后端等效生效）。
- 中止条件：回复不含 47 / resume 失败（`bridge.err.log` 出现 resume 错误）→ **中止 Canary，禁止切换**。

**C6 审批链路**
在 `$SID` 中触发需审批的工具调用。**可达性说明**：端到端审批依赖模型真实发起 exec 工具调用，模型不发起 exec 时无法触发（见 §0.5 第 3 项替代判定）。
- 通过标准：app/审批接口弹出审批卡 → 批准 → 工具执行并回写结果；或替代判定（审批路由存活 + audit 落账）通过。
- 中止条件：审批路由本身不可用（非模型侧原因）→ 中止。

**C7 steering + inbox 并发**
turn 进行中发一条 steering 插话，随后查 inbox。
- 通过标准：插话生效于当前 turn；inbox 收到该会话通知。
- 中止条件：任一失败 → 中止。

**Canary 总判定**：C1–C7 全过 → 解除流量限制，进入 §3.5；任一步中止 → 执行 Step 2 回滚点，旧代码继续承载 app，Canary 结果记入快照目录 `canary-result.txt`，修复后从 C1 重跑。

### 3.5 回归冒烟 + 观察期与回滚
- §0.5 五项全过。
- 观察期 **72 小时**（app 主力，比其他桥多 24h）。信号与序列同 §1.3，回滚仅涉及 plist 路径与端口 9102；因 app 主力切换，回滚后需在 app 端重新验证连接（§0.5 第 1 项）。

---

## 4. 146:9100（claude 桥）

与 §1 同构，差异仅运行环境（Linux systemd）：

### 4.1 快照
同 §1.1，`export CLAUDE_BRIDGE_PORT=9100`，主机为 146。

### 4.2 分步迁移
**Step 1 — 新代码落位**：同 §1 Step 1，路径 `/opt/cotyk-bridge/releases/1.0.0`（146 上）。
**Step 2 — systemd 指向新代码**
systemd 有两套部署形态，先确认既有单元在哪一级：
- **系统级**（`/etc/systemd/system/cotyk-bridge.service`，需 sudo）：
```bash
cp deploy/systemd/cotyk-bridge.service /etc/systemd/system/cotyk-bridge.service
# 确认 service 文件 WorkingDirectory=/opt/cotyk-bridge/releases/1.0.0、--port 9100
sudo systemctl daemon-reload && sudo systemctl restart cotyk-bridge
systemctl status cotyk-bridge --no-pager | head -5
```
- **--user 级**（`~/.config/systemd/user/cotyk-bridge.service`，无需 sudo；146:9101 实际为此形态）：
```bash
cp deploy/systemd/cotyk-bridge.service ~/.config/systemd/user/cotyk-bridge.service
# 确认 service 文件 WorkingDirectory 与 --port 9101
systemctl --user daemon-reload && systemctl --user restart codex-bridge
systemctl --user status codex-bridge --no-pager | head -5
```
单元名以既有单元为准（如 `codex-bridge.service`），不必改名为 `cotyk-bridge`。
- 预期输出：`Active: active (running)`。
- 判定：`curl -s http://127.0.0.1:9100/api/v1/version` 返回 `api_version:"v1"`，`bridge_id` 与快照一致。
- 回滚点：service 文件路径改回旧目录，`daemon-reload && restart`。

**Step 3 — 回归冒烟**：§0.5 五项。
- 判定：五项全过。回滚点：Step 2。

### 4.3 观察期与回滚
48 小时；信号同 §1.3；回滚序列把 launchctl 换成 `systemctl restart`。

---

## 5. 146:9101（codex 桥）

与 §4 同构，差异仅端口与 backend：

### 5.1 快照
同 §2.1（146 主机，`export CLAUDE_BRIDGE_PORT=9101`）。

### 5.2 分步迁移
- Step 1 同 §4 Step 1。
- Step 2：systemd service 端口改 `--port 9101`，其余同 §4 Step 2；判定标准中 curl 端口为 9101。
- Step 3：冒烟同 §2.2（必须新建 codex backend 会话验证）。

### 5.3 观察期与回滚
48 小时；信号同 §1.3；回滚 = service 路径改回旧目录 + restart，端口 9101。

---

## 6. 迁移顺序总表（RFC-001 §2 渐进拆仓）

| 顺位 | 桥 | Canary | 观察期 | 通过门槛 |
|---|---|---|---|---|
| 1 | mac:9100 (claude) | 不需要 | 48h | 五项冒烟 |
| 2 | mac:9101 (codex) | 不需要 | 48h | 五项冒烟 |
| 3 | 146:9100 (claude) | 不需要 | 48h | 五项冒烟 |
| 4 | 146:9101 (codex) | 不需要 | 48h | 五项冒烟 |
| 5 | mac:9102 (kimi，压轴) | 七步必过 | 72h | Canary + 五项冒烟 |

五座桥全部通过观察期后，旧仓 `bridge/` 运行态退役，拆仓完成（RFC-001 §2 收尾条件）。
