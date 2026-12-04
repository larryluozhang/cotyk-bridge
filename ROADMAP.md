# Bridge 演进清单（2026-11-10 起）

> 决策背景：T3 Code 实测对 CC-Switch/FreeLLMAPI 定制环境接入成本过高（app-server 托管不兼容），
> 按回退条款放弃其作为产品，不 fork、不自造框架。以下是从 T3 源码调研中沉淀的、值得在我们自己
> bridge 上落地的小件，按价值排序。

## E1 · git worktree 闭环（T3 唯一不可替代能力的吸收）
- **做什么**：agent 派任务时自动 `git worktree add <branch>`，每个会话/子任务在隔离分支干活；
  完成后生成 diff 供人审，一键开 PR
- **落点**：bridge 增加 worktree 模块（派任务时建、settle 时清）
- **工作量**：几百行，先做最小版（建/拆/diff 三个操作）
- **前提**：无；可独立做

### E1 设计冻结（2026-11-12，两轮 ChatGPT 评审；全文在 memos "E1 git worktree 闭环设计冻结"）
- **锚点模型**：会话 cwd 所在仓库即 anchor；cwd 为 bare 仓时自动 hub clone 作 anchor
  （中心 bare 仓保持纯推送端点，worktree/分支元数据零污染——实测 refs 集合前后一致）
- **状态机**：creating/ready/failed/removing/removed/orphaned；JSON 原子写（tmp+os.replace），
  ops.jsonl 放 bridge 管理域（不放 worktree 目录内），启动三方对账（meta×git×fs），
  恢复以 git 真实状态为准；分支 bridge/<wsid>（完整 uuid），base SHA 创建时固化
- **安全红线**：close 默认拒绝销毁"有改动/untracked/未汇流提交"的工作区（git 原生 dirty
  保护拦不住"干净但有新提交"，由本模块判定）；force 强拆；分支是业务成果，仅已 push 才删；
  CLI busy 时 API 层拒拆；仓库级 fcntl 短锁只包 git 元数据操作
- **ledger 预留**：ws_id 独立于 session_id + task_id/parent_ws_id/host_id/owner_agent_id
- **端点**：`metadata.worktree=true` 建会话即开；`GET /sessions/{id}/worktree`（inspect+diff，
  patch 超 200KB 不回半截、truncated 后按 file 单取）；`POST .../worktree:close {force,push}`
- **多 CLI**：cwd 级透明（claude ensure_proc 与 codex create_session 都已接入）；
  后端特有坑（claude 原生 worktree 双重隔离/codex sandbox .git 只读/kimi --add-dir
  跨 worktree 突破）见 E1c 任务，待实测
- **本期不做**：PR 自动化（gh 留 push 之后）、GC cron（E1b 另立项）、危险 git 命令审批

## E2 · provider 微内核化
- **做什么**：`claude_proc` / `codex_backend` 抽成统一 `provider-*` 接口（T3 的 packages/provider-* 模式）；
  接新 CLI 只加一个 provider 文件 + 能力声明（fork/rollback/steering/subagent 支持度）
- **落点**：bridge 重构（claude_proc.py、codex_backend.py、codex_rpc.py 归拢到 provider/ 下）
- **工作量**：中；等确有接新 CLI 的需求再动（不要为不存在的扩展性提前付架构税）
- **前提**：OpenClaw acpx 冒烟验证结果出来后定优先级

## E3 · 结构化交接件（跨 CLI 接续）
- **做什么**：`handoff` 工具：从源会话提取"原始任务/已完成步骤/git diff/下一步/坑"打包成固定格式
  落盘（可回查），派给目标 CLI 时作为首条上下文注入
- **落点**：凯云 wrapper（delegate-to-claude.sh）升级，或 OpenClaw 技能
- **工作量**：小（几十行脚本 + 模板）
- **前提**：无；可与 E1 联用（接续靠 git 现场而非对话历史）

## 明确不做
- fork/克隆 T3 Code
- 引入 LangGraph / Temporal
- 自研 Memory Engine / 项目管理 SaaS / 计费平台

## 状态
- [x] E1 立项（2026-11-10）
- [x] E1 最小版实施（2026-11-12）：worktree.py 全流程落地——8 项单元测试通过
      （建/幂等/dirty diff/拒拆/强拆/bare+hub 零污染/recover/并发 8 会话零碰撞），
      Mac bridge 重启后 API 冒烟实测通过（建→ready→dirty 拒拆 40911→force 拆+分支保留）；
      部署：Mac + 146 均已生效（146 经 central commit 72e62ae + systemd drop-in 落存储盘）
- [x] E1b GC cron（2026-11-12）：bridge/gc_worktree.py 五道门槛+两阶段宽限（7 天），
      分支一律保留；7 项单测全过；commit 5839268 推送 146；Mac/146 crontab 每日 03:17 --apply；
      存量测试残留已清，dry-run 全静默
- [x] E1c 多 CLI 后端适配实测（2026-11-12）：claude/codex 双后端写文件+git 操作实测通过
      （修复 codex tid meta 迁移 + turn 级 sandboxPolicy 两 bug）；kimi 走 acpx 层不在 bridge 范围
- [x] 附带战果：Mac 审批卡死根因修复（settings env 加 ANTHROPIC_SMALL_FAST_MODEL=
      gemini-3.5-flash-lite，CLI 自读 settings 全进程生效，端到端 2/2）
- [ ] E2 待 acpx 验证后评估
- [ ] 待办小件见 `BACKLOG.md`（B1 /version 版本号脱节、B2 auto:kimi 网关 429）
- [x] E3 立项 + 实施（2026-11-11）：`deck:/home/deck/.openclaw/workspace-yunxia-technician/scripts/handoff.py`，
      实测 create 生成含 git diff_stat 的交接件落盘 `~/.openclaw/handoffs/`
