# 迁移记录：mac:9101 codex 桥 → cotyk-bridge 1.0.0（MIG-2 重迁，第二次执行）

- 日期：2026-11-20（北京时间 11:44 切换）
- 执行者：主控对话直接执行（用户指示不派单）
- 前史：2026-11-19 13:52 首次迁移成功，后因活跃 turn 持锁根因
  （见 mac-9101-rca-venv.md）回滚 legacy。本次按 mac-9101-recheck-checklist.md 重迁。

## 切换前检查单（逐条）

| # | 条款 | 结果 |
|---|---|---|
| 1 | 无活跃 turn（rollout 5 分钟无写入 + 日志无未完成 turn） | ✅ `~/.codex/sessions` 近 5 分钟零写入 |
| 3 | venv 按钉版区间（重建于 2026-11-19 验证基线） | ✅ fastapi==0.141.1/pydantic==2.13.5/anyio==4.15.1/uvicorn==0.52.4/websockets==17.1/starlette==1.6.0，与 legacy 基线一致 |
| 4 | 代码基线 | ✅ ~/cotyk-bridge @ 6cfd3d1（main 最新） |
| — | 快照 | ✅ `~/.claude-bridge/migration-snapshots/20261120-1144.mac9101/`（plist/token/双端 commit） |

## 切换动作

plist 仅改 ProgramArguments[0]→`~/cotyk-bridge/.venv/bin/uvicorn`、WorkingDirectory→`~/cotyk-bridge`；launchctl unload（旧进程确认退出）→ load。新进程 pid 20427。数据目录 `~/.claude-bridge` 原地未动（9102 kimi 桥并行不受干扰）。

## 切换后冒烟（检查单全过）

1. `GET /version` → 1.0.0，bridge_id `d5753a2f…` 与快照一致 ✅
2. `/sessions` 200、`/workspaces` 200 ✅
3. **事故端点复测**：`GET /sessions/01a1f675-536a…/messages` → **200 带消息体**（RCA 的 -32601 未复现，根因条款生效）✅
4. WS 握手 → **101 Switching Protocols** ✅
5. 测试 turn：prompt 提交→running→busy:false 完整收尾（assistant 回复为 zcode 白天 quota shim error——模型额度环境问题，非桥回归；turn 生命周期/审计落账正常）✅
6. 日志：`codex-bridge.err` 切换后 0 Traceback ✅

## 观察期与回滚

- 观察期至 2026-11-22 11:44；回滚 = 还原 `.codex-bridge.plist.bak` + launchctl unload/load（已 dry-run 过两次，同前次记录）。
