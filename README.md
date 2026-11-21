# cotyk-bridge

COTYK Host Execution Service —— 多主机、多 CLI（Claude / Codex / Kimi）的 Agent 执行与会话控制服务。

从 kimi-mobile-app 的 `bridge/` 经 git-filter-repo 抽取历史独立建仓（RFC-001，任务 SPLIT-1）。

## 安装

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

## 运行

```bash
.venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100
```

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
2. 设备配对：`POST /api/v1/pairing/start` → 二维码 → `POST /api/v1/pairing/complete`。
3. 注册到联邦注册表（deck:9400）：见 `bridge/registry.py`；授权管理 `GET/POST/DELETE /api/v1/grants`。

## 版本

独立 SemVer，当前 **1.0.0**（RFC-001 §6）。运行时版本：`GET /api/v1/version` →
`{version, api_version: "v1", bridge_id}`。

API 契约：`contracts/openapi.yaml`（v1，骨架，待精化）。

## 测试

```bash
.venv/bin/pytest tests/ -v
```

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
