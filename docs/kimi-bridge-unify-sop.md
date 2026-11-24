# SOP：kimi 桥归一（app → cotyk-bridge 唯一门面，2026-11-24）

> 背景：kimi 生态存在两条桥路径——app 直连的 **native kimi code 自带 HTTP API**
> （如 `http://100.73.220.23:58627`，kimi code 进程本体监听）与 **cotyk-bridge
> mac:9102**（`BRIDGE_BACKEND=kimi`，统一 OpenAPI v1 门面）。归一目标：app 会话
> 全部走 9102；:58627 保留为 native 侧自带服务（随 kimi code 升级存活），app 不再直连。
>
> 代码前提：`kimi_native_listing.py`（ebbc31f）已实现同店双视图——SDK/ACP 桥会话
> 与 native 会话同落 `~/.kimi-code/sessions/`，`GET /api/v1/sessions` 求并集并按
> meta `origin` 字段去重（`bridge_owned` / `kimi-agent-sdk*` → bridge，其余 → native）。

## 0. 现状基线（2026-11-24 实测，写 SOP 时复核一遍再动手）

| 项目 | 实测值 | 复核命令 |
|---|---|---|
| 9102 桥进程 | PID 35798，uvicorn 主克隆 `.venv`（HEAD 21c655c），launchd `com.cherrot.kimi-bridge` | `ps -p $(lsof -t -iTCP:9102 -sTCP:LISTEN) -o command=` |
| 9102 数据/身份 | `~/.kimi-bridge`（bridge_id `e0e4d9e7-769f-46ac-8c0f-ff938d252717`） | `cat ~/.kimi-bridge/bridge_id` |
| 适配器 | **ACP 回落态**（mac 桥 venv 无 kimi-agent-sdk，import 失败自动回落） | 见桥 stderr 日志 `回落 ACP 适配器`；`launchctl print gui/$UID/com.cherrot.kimi-bridge \| rg KIMI_CLI_ADAPTER`（无该 env = 回落） |
| 会话列表 | `GET /api/v1/sessions` 返回 15 条桥侧会话（无 `origin` 字段——同店并集代码在 HEAD 但进程重启前未生效） | `curl -s -H "Authorization: Bearer $(cat ~/.kimi-bridge/token)" "http://127.0.0.1:9102/api/v1/sessions?page_size=50"` |
| :58627 | kimi code 2.7.2 进程（PID 794）监听 `100.73.220.23:58627`（动态端口，**重启必复核**）；无 token 请求回原生信封 `{"code":40101,"msg":"Unauthorized"}`（无 v1 `/api/v1/version`） | `lsof -nP -iTCP:58627 -sTCP:LISTEN`；`curl -s http://100.73.220.23:58627/api/v1/version` |
| native 存量档案 | `~/.kimi-code/sessions/wd_*/{session_,ses_}*/`（多工作区目录，规模数十级） | `ls ~/.kimi-code/sessions` |

> 注意区分两层锁：① **桥级锁** `~/.kimi-bridge/locks/<repo路径>.lock`（fcntl 仓库
> 锁，`bridge/config.py:33` LOCKS_DIR）——桥服务自身使用，迁移期间只读观察，**不是**
> 会话级锁冲突源；② **会话级占用**——native kimi 进程（:58627）持有的 in-memory
> 会话/网关状态。下文"锁冲突处理"指后者。

## 1. 活跃会话迁移流程（会话级）

适用：app 里**正在用**的会话（无论原生还是桥侧），目标是收编到 9102 同一档案库。

原则：SDK/ACP 桥会话与 native 会话**同店**（`~/.kimi-code/sessions/`，同
session_id 同一目录），所以"迁移"不是搬数据，而是：native 侧收尾释放会话占用 →
app 改连 9102 → 9102 按同 session_id 续聊。原会话不复制、不改档。

### 步骤

1. **快照并确认 session_id**：在 native 侧（:58627 或 kimi 桌面/TUI）确认目标会话
   的 session_id（`~/.kimi-code/sessions/wd_*/session_<id>/` 目录名即 id），记录
   到迁移台账。
2. **native 侧收尾**：在 native 界面结束该会话的当前 turn（等 busy 消失），随后
   **退出 native 前台会话/TUI**。收尾判定：
   ```bash
   # 该 session_id 的 wire.jsonl 已写到最后一条 assistant 消息，无未决 turn
   tail -1 ~/.kimi-code/sessions/wd_*/session_<SID>/agents/main/wire.jsonl \
     | python3 -c "import json,sys; d=json.loads(sys.stdin.read()); \
print('type:', d.get('type'))"
   # 预期最后一行 type 为 assistant.message（或 event/tool.result），非 user.message 挂起态
   ```
3. **锁冲突处理**（续聊时报会话被占用/锁冲突时执行）：
   - 确认 :58627 进程不再占用该会话：
     ```bash
     lsof -nP -iTCP:58627 -sTCP:LISTEN          # 记 PID
     ps -p <PID> -o command=                     # 应为 kimi code 进程
     lsof -p <PID> 2>/dev/null | grep -i "<SID>" # 有输出 = 仍占用
     ```
   - 轻处置：native 界面归档/关闭该会话窗口，等 5s 复查占用。
   - 重处置：`kill <PID>`（native kimi 进程退出会释放全部会话锁；其档案已落盘，
     重启无损）。处置后回到步骤 2 判收尾。
   - 若 9102（SDK/ACP）侧报错 `40911`/`40404` 等"会话存在/不存在"语义混乱：
     桥进程内存 registry 与 meta 不同步，重启桥服务：`launchctl kickstart -k
     gui/$UID/com.cherrot.kimi-bridge`，再续聊。
4. **9102 开同 session_id 续聊**：app 切换桥地址到 9102 后，对同 session_id 发
   prompt。ACP 态（当前 mac 实况）由 provider 经 ACP `session/load` 按 resume_id
   接续（见 `bridge/provider/kimi.py` spawn 的 resume_id 机制，mac-9102 迁移记录
   修复 #3）；SDK 态走 `Session.resume(fallback create)`（
   `bridge/kimi_sdk_backend.py:253`）。两种形态都**不需要**事先在桥侧建会话——
   续聊首条 prompt 会自动落 meta 并把 `origin` 标为 bridge。
5. **验证**：`GET /api/v1/sessions` 里该会话出现且 `origin=bridge`（或桥侧 meta
   有档）；`GET /api/v1/sessions/{sid}/messages` 能看到 native 时代的历史 + 新轮
   记录；app 端消息正常回流。

### 判定与中止

- 任一步失败 → 停在原状（app 仍走原路径），记录现场（命令 + 输出）到
  `~/.kimi-bridge/migration-snapshots/` 后排查，不带病继续。
- 续聊后模型上下文对不上（不记得 native 时代内容）→ 说明 resume 未接续而是
  新建了会话：检查桥侧 meta 的 resume_id/acp sidecar（`~/.kimi-bridge/messages/
  <sid>.acpid`），必要时回退原路径并修 resume 链。

## 2. 回退预案

### 2.1 适配器回退（SDK → ACP）

`KIMI_CLI_ADAPTER` 回退档**当前可用且就是 mac:9102 的现状**（mac 桥 venv 无
kimi-agent-sdk，自动回落 ACP）。显式切换方法（146 为 systemd，命令见
`docs/kimi-sdk-bridge.md` §6）：

```bash
# mac（launchd）：在 ~/Library/LaunchAgents/com.cherrot.kimi-bridge.plist 的
# EnvironmentVariables 加 <key>KIMI_CLI_ADAPTER</key><string>acp</string>，然后：
launchctl unload ~/Library/LaunchAgents/com.cherrot.kimi-bridge.plist
launchctl load   ~/Library/LaunchAgents/com.cherrot.kimi-bridge.plist
```

ACP 回退态的已知降级（app 端需容忍或隐藏入口）：无 mid-turn steer（排队注入，
回 `status:queued`）、无 `session/cancel`（`:abort` 杀进程兜底）、undo/fork/compact
显式拒绝（40911）、模型恒 k3（`session/set_model` 显式指定）。能力全表见
`docs/kimi-sdk-bridge.md` §2。

### 2.2 native 会话档案加回方法

误删/误隔离 native 会话时，**档案不搬家**——同店架构下 native 会话本来就在
`~/.kimi-code/sessions/`，9102 的列表端点（同店并集）重启后自然重新扫到：

1. 确认档案完好：`ls ~/.kimi-code/sessions/wd_*/session_<SID>/{state.json,agents/main/wire.jsonl}`（两文件齐才算存活档，残骸目录会被扫描器跳过）。
2. 若 meta 里误打了 `origin=bridge_owned` / 会话被误标 deleted：改
   `~/.kimi-bridge/sessions/<SID>.json` 的 `origin`/`deleted` 字段，或直接删除该
   meta 档（native 会话本就不该有桥 meta）。
3. 重启桥进程刷新 5s TTL 扫描缓存：`launchctl kickstart -k gui/$UID/com.cherrot.kimi-bridge`。
4. 验证：`GET /api/v1/sessions` 该会话以 `origin=native` 出现，消息可读。

若需要把已收编会话"退回" native 专用：桥侧删除 meta 档 + `~/.kimi-bridge/messages/<SID>.jsonl`，档案仍在 ~/.kimi-code，native 侧照常可用。

## 3. :58627 服务说明

- **是什么**：kimi code CLI/桌面进程**自带**的 HTTP API（Kimi Code Web 前端同源，
  实测根路径返回其 Web UI HTML）。监听进程 = native kimi 本体（2026-11-24 实测
  PID 794，kimi code 2.7.2），端口动态分配（本次 58627，重启必复核），绑定
  Tailscale 地址 `100.73.220.23`。
- **归一定位**：**随 kimi code 自带保留，app 不再直连**。归一后 app 只连
  mac:9102（cotyk-bridge 门面）；:58627 是 kimi code 自身的 web/API 入口，
  不归 cotyk-bridge 管理，也不需要进 launchd/systemd 或联邦注册。
- **不占桥配置**：不需要桥 token、不进 `~/.kimi-bridge` 数据目录、不参与
  worktree/审批/联邦任何桥机制。桥侧唯一与之的耦合是**同店档案**
  （`~/.kimi-code/sessions/`）：native 会话被 9102 列表端出为 `origin=native`，
  app 据此与桥自建会话合并展示。
- **不要做的事**：不要在 app Prefs 里保留/新增 :58627 直连条目（漂移源）；不要
  用桥 token 去探它（它认 kimi code 原生 token，实测回 40101）；不要 kill 它
  来"释放 9102"——9102 是独立进程，两者互不依赖。仅在 §1 步骤 3 会话锁冲突时
  才按流程处置 native 进程。
- **盘点**：迁移台账里把 :58627 标记为"native 自带服务（路径 A，见
  `docs/migration-appendix-native-bridges.md` §3），app 不直连"；每次 kimi code
  升级后用 `lsof -nP -iTCP -sTCP:LISTEN \| grep kimi` 复核端口漂移即可，app 无感。

## 4. 回归实测记录（2026-11-24，mac:9102 基线）

环境：mac:9102 ACP 回落态（桥 venv 无 SDK），桥 HEAD 21c655c，bridge_id
`e0e4d9e7-769f-46ac-8c0f-ff938d252717`；kimi code 2.7.2 持有 :58627。

### R1 新会话全链路（等价"走 SDK"契约：POST /sessions → 列表可见 → 发消息 → 历史可见）

| 步 | 操作 | 实测输出 | 判定 |
|---|---|---|---|
| R1.1 | `POST /api/v1/sessions`（body `{"metadata":{"title":"SOP-R1-归一回退","cwd":"/tmp"}}`） | `{"code":0,"data":{"id":"2dd75818-c137-4e78-8a0b-71e1d1e96b26",...}}` | ✅ |
| R1.2 | `GET /api/v1/sessions` | 返回 16 条（含新会话，置顶）；**均无 `origin` 字段** | ⚠️ 部分（见注） |
| R1.3 | `POST /sessions/2dd75818…/prompts`（"记住数字 4242"） | `{"code":0,"data":{"status":"ok"}}`，**6s** 返回 | ✅ |
| R1.4 | `GET /sessions/2dd75818…/messages` | 4 条：user「记住数字 4242」+ assistant 回复含「4242」（含思考折叠行） | ✅ |
| R1.5 | `GET /sessions/2dd75818…` | `busy:false`，usage 字段存在（`context_tokens:0`） | ✅ |
| R1.6 | `POST /sessions/2dd75818…/prompts`（"我让你记的数字？"） | `status:ok`，7s | ✅ |
| R1.7 | `GET messages` | 新 assistant 消息复述「4242」——**ACP resume 接续成功**（会话级 `session/load` 语义，等价 SDK `Session.resume` 契约） | ✅ |

注：R1.2 的 `origin` 字段缺失是因为运行进程是切换同店并集代码（ebbc31f）**之前**
拉起的；HEAD 已含该字段（`bridge/api_sessions.py:300+`）。**本 SOP 的 R2 步骤
依赖 origin 区分桥/native，执行 R2 前需 `launchctl kickstart -k
gui/$UID/com.cherrot.kimi-bridge` 让新代码生效**。

### R2 native 存量会话续聊

> 前置：先按注重启 9102 使同店并集生效，再执行。以下为应执行的步骤与预期
> （每步留实测输出）；本单回归时因未重启进程，R2 的 origin 断言以桥 meta 路径完成。

| 步 | 操作 | 预期 | 实测 |
|---|---|---|---|
| R2.0 | `launchctl kickstart -k gui/$UID/com.cherrot.kimi-bridge`，再 `GET /sessions` | 每条会话带 `origin`（bridge/native） | 执行后 native 存量可见（待跑） |
| R2.1 | 从 `~/.kimi-code/sessions/` 选最近 native 会话（meta 无档的 `session_*`/`ses_*` 目录），记 `$NSID` | 档案 `state.json` + `agents/main/wire.jsonl` 齐全 | 待跑 |
| R2.2 | `GET /sessions` 中该会话 `origin=native` 且消息可读 | `GET /sessions/$NSID/messages` 返回 native 历史（wire 翻译） | 待跑 |
| R2.3 | `POST /sessions/$NSID/prompts` 续聊一句 | `status:ok`，首条响应 ≤120s（ACP 冷启动） | 待跑 |
| R2.4 | 复查 `GET /sessions` | 该会话转为 `origin=bridge`（meta 已建档），native 档案仍完好 | 待跑 |
| R2.5 | 若报占用/锁冲突 | 按 §1 步骤 3 处置（确认 :58627 进程释放该 SID 后重试） | 待跑 |

### R1 实测定论

- 新会话建/发/收/史/忙态五链路全通，prompt 往返 6–7s（ACP 态，非 146 文档中
  SDK 态的 60s 冷启动）。
- 跨轮上下文记忆有效（4242 用例），与 mac-9102 迁移记录（bda257d 修复 #3
  session/load 续接）一致。
- 缺项：origin 字段与 native 整店并集需重启进程后生效，R2 据此列为待跑。
