# cotyk-bridge

COTYK Host Execution Service —— 多主机、多 CLI（Claude / Codex / Kimi）的 Agent 执行与会话控制服务。

从 kimi-mobile-app 的 `bridge/` 经 git-filter-repo 抽取历史独立建仓（RFC-001，任务 SPLIT-1）。

## 安装

### Windows（一行命令，推荐）

普通用户 PowerShell 执行（无需管理员；防火墙步骤会弹一次 UAC，拒绝则仅 localhost 可用）：

```powershell
powershell -ExecutionPolicy Bypass -File install-bridge.ps1
```

脚本自动完成：下载 GitHub release 签名发行包（内置 uv + Python 3.12 + 锁定依赖）→
sha256 校验 → 装到 `%LOCALAPPDATA%\COTYK\Bridge` → 用户级自启动（Startup 文件夹
vbs 静默方案）→ 防火墙精确放行（TCP 9100，仅 Tailscale 网段 100.64.0.0/10）→
启动桥 → 连通性自检 → 显示配对 token。重复执行幂等（已下载跳过、已装版本跳过、
规则先查后建）。卸载：`uninstall-bridge.ps1`（清规则/清目录/清自启，数据目录默认保留）。

无 GitHub 可达时：手工下载 `cotyk-bridge-uv-<ver>-win-amd64.zip` 与 `.sha256`，
用 `-PackagePath` 指定本地包；`-Version` 可钉版本。脚本与发行包构建见
`scripts/install-bridge.ps1`、`scripts/dist-uv/build-dist.sh`、`docs/dist-uv/README.md`。

### macOS / Linux（开发机手工流）

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

## 运行

```bash
.venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100
```

Windows 由 Startup vbs 守护自动拉起（日志 `%LOCALAPPDATA%\COTYK\Bridge\logs\bridge.log`）。
服务定义模板见 `deploy/launchd/`（macOS）与 `deploy/systemd/`（Linux）。

## 配置

环境变量（与拆仓前完全一致，原地保留数据与身份）：

- `CLAUDE_BRIDGE_DIR`：桥数据/身份目录（默认 `~/.claude-bridge`），含 token、bridge_id、sessions、audit
- `CLAUDE_BRIDGE_PORT`：监听端口
- `CLAUDE_BRIDGE_WORKTREE_DIR`：worktree 根目录
- `CLAUDE_BRIDGE_HUB_DIR`：bare 仓 anchor 克隆目录

可选：`pip install '.[mdns]'` 启用联邦 P4 mDNS 发现。

## 联邦接入

1. 桥首次启动在 `CLAUDE_BRIDGE_DIR/bridge_id` 生成独立身份（Ed25519 指纹用于设备配对 P1b）。
2. 设备配对（REALM-P2 意图锁定）：Owner 调 `POST /api/v1/pairing/start`，请求体可带
   `intended_role`（缺省 viewer）与 `intended_hosts`（"host:backend" 清单，如
   `["mac:kimi","146:codex"]`；缺省空 = 按角色默认），生成 5 分钟一次性配对码；
   设备调 `POST /api/v1/pairing/complete` 完成注册——**角色与主机清单强制采用配对
   记录里的意图值**，complete 请求体传的 `role` 一律忽略（兼容期接受但记告警审计）。
   首台设备强制 Owner。设备记录含 `allowed_hosts`（可见主机清单）、`granted_by`
   （批准配对的 Owner 设备 id）与 `user_id`（身份层预留，团队版/SSO 启用后填）。
3. 主机授权矩阵：设备 token 访问 `allowed_hosts` 清单外的 host:backend 一律 403+审计；
   空清单 = 按角色默认（本桥放行，写权限仍由三角色 ACL 管住）。App 端经
   `GET /api/v1/server-info` 获取本桥 `host_backend` 标识与该设备 `visible_hosts`
   可见主机清单；`GET /api/v1/devices` 输出各设备 `allowed_hosts`。
4. 注册到联邦注册表（deck:9400）：见 `bridge/registry.py`；授权管理 `GET/POST/DELETE /api/v1/grants`。

## 版本

独立 SemVer，当前 **1.0.0**（RFC-001 §6）。运行时版本：`GET /api/v1/version` →
`{version, api_version: "v1", bridge_id}`。

API 契约：`contracts/openapi.yaml`（v1，骨架，待精化）。

## 测试

```bash
.venv/bin/pytest tests/ -v
```

## RC-02 交付报告提取（ADR-RECOVERY-v1 §3 第二层）

- 模块：`bridge/delivery_report.py`（纯函数解析 + 桥侧存储）；端点：
  `GET /api/v1/sessions/{session_id}/turns/{turn_id}/delivery-report`
  （turn_id 为起始 user 消息 id 或 `latest`），契约见 `contracts/openapi.yaml`。
- 结果落盘 `CLAUDE_BRIDGE_DIR/delivery_reports/{session_id}.{turn_id}.json`，
  调度器（146）可重复拉取；parse_status 六态与 raw_excerpt（PARSE_FAILED 保留
  前 2KB 供 RC-06 二次提取）语义见模块 docstring。
- 标记串与 ledger/delivery_protocol.py（RC-01）逐字对齐，改一侧必改另一侧。
- **部署（不自动重启）**：本单改动为纯增量（新模块 + api_sessions 追加端点 +
  契约/文档），无 schema 迁移；上线时在 146 上 `git pull` 后重启桥服务
  （deploy/systemd/ 模板）即可生效。测试：`python3 -m pytest tests/test_delivery_report.py`。

## 部署：API27 端点（2026-11-21，/interactions /turns /cancel）

kimi code 2.7.0 客户端新增依赖（API27-A）：`GET /api/v1/sessions/{id}/interactions?status=pending`、
`GET /api/v1/sessions/{id}/agents/main/turns`（`/turns` 为别名，before_ordinal 翻页）、
`POST /api/v1/sessions/{id}/cancel`（幂等）。三端点实现在 `bridge/api_interactions.py`
（claude/codex/kimi 三后端共享一份，路由注册于 `bridge/main.py`）。

146 侧部署步骤（Owner 执行）：

```bash
cd /mnt/存储/cotyk-bridge && git pull
systemctl --user restart claude-bridge.service codex-bridge.service
```

注意：重启后调度器会留 `STALE_SCHEDULER` 尾巴（已知现象），由巡逻清 session_blocks 即可。
mac 9102（kimi）桥已自带该端点，无需操作。

## kimi 桥归一（2026-11-24）

app 侧 kimi 会话统一走 **mac:9102**（cotyk-bridge 门面，
`BRIDGE_BACKEND=kimi`）；native kimi code 自带 HTTP API（如
`100.73.220.23:58627`）随 CLI 保留但 **app 不再直连、不占桥配置**。
桥会话与 native 存量同落 `~/.kimi-code/sessions/`，会话列表按
`origin`（bridge/native）双视图端出。

- 迁移流程 / 会话锁冲突处理 / 回退预案 / :58627 说明：
  `docs/kimi-bridge-unify-sop.md`
- 三桥能力对照与 `KIMI_CLI_ADAPTER` 回退开关：`docs/kimi-sdk-bridge.md`
- 变更记录：`CHANGELOG.md`

## 运维：kimi SDK venv 补丁（2026-12-08，FIX-SELECT-TOOLS-400）

mac 原生 daemon 2.9.0 会注入动态工具加载工具 `select_tools`，其参数 schema
顶层缺 `type:"object"`。kosong（`kosong>=0.53,<0.54`，装于 SDK venv
`~/.venvs/kimi-sdk`）的 `ensure_property_types` 原设计只补嵌套 property 的
type、不碰顶层，导致该 schema 原样透传给 Kimi → HTTP 400
`tools.function.parameters.type is required and must be "object"`。

`scripts/patch-kosong-toptype.py` 为幂等补丁脚本，给外层 schema 缺 `type`
时补 `"type": "object"`（只在外层缺 type 时补，不破坏既有语义）。**venv 被
pip 升级覆盖后需重跑**。

```bash
python3 scripts/patch-kosong-toptype.py            # 自动探测 ~/.venvs/kimi-sdk
python3 scripts/patch-kosong-toptype.py --venv /path/to/venv
```

- 已自动在 `~/.venvs/kimi-sdk` 生效（kosong 0.53.0，备份
  `jsonschema.py.bak-0.53.0` / `jsonschema.py.bak-toptype`）。
- 桥（9102）重启后 SDK 路径即免疫；上游 issue 跟踪见
  MoonshotAI/kimi-code（root-cause 根治，select_tools 注入处补顶层 type）。
- 关停开关结论见 `docs/kimi-select-tools-toggle.md`（若上游无开关）。
