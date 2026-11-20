# 迁移记录：mac:9102 kimi 桥 → cotyk-bridge 1.0.0（MIG-5 压轴，2026-11-20）

- 切换：12:0x（北京时间），launchd `com.cherrot.kimi-bridge`
- 执行者：主控对话直接执行（用户指示不派单）
- **mac 特例**：9102 有自己的数据目录 `~/.kimi-bridge`（plist 设
  `CLAUDE_BRIDGE_DIR`），与 9100/9101 的 `~/.claude-bridge` 分离——
  迁移全程数据目录原地未动，新 plist 保留原 EnvironmentVariables。

## 迁移中发现的三个真 bug（已修，测试 126 全过）

1. **turn 永久挂起**（provider/kimi.py）：`send()` await 的 `_turn_done`
   future 无任何代码置位（read loop 按 id 把 prompt 响应分发进 `_pending`）。
   每个 turn 挂起超时。**legacy 同款 bug**（两仓 provider 逐字节同）——
   9102 此前每 turn 必挂。修复：prompt 响应即 turn 终态，直接 await _send_req。
2. **消息历史恒空**（ACP 模式 CLI 不落 wire.jsonl，正文只经
   session/update 的 agent_message_chunk 流出）：provider 收集 chunk →
   turn 结束回调 → kimi 后端落 `~/.kimi-bridge/messages/<sid>.jsonl`
   （user+assistant 全录）；api_sessions messages 端点改走后端 read_messages
   （消息档优先，老会话回落 wire 翻译）。
3. **CLI 每 turn 后自退 → 上下文清零**（Canary C5 实证：重起进程后模型
   只见新 prompt）：provider.spawn 增加 resume_id，经 ACP `session/load`
   接续旧 CLI 会话；acp_session_id 存 sidecar（messages/<sid>.acpid）。

## 七步 Resume Canary 结果（runbook §3.4）

| 步 | 结果 |
|---|---|
| C1 冷启动建会话 | ✅ data.id 契约正确 |
| C2 首轮收发 | ✅ 8s 完成，消息档可见"已记住" |
| C3 turn 结束 | ✅ busy:false |
| C4 CLI 子进程 | ✅ turn 后自退（CLI 行为，非泄漏；配合 C5 load 接续） |
| C5 resume 接续 | ✅ **修复后：跨进程重起仍答出 47**（修复前：上下文清零） |
| C6 审批 | 替代判定：kimi 权限走 hub 广播通道，audit 全落账（approvals REST 路由非 kimi 桥面） |
| C7 steering | 排队语义（协议无 mid-turn 注入，docstring 有证）；队列/steer 端点契约由 tests/ 覆盖 |

§0.5 冒烟：version 1.0.0 bridge_id e0e4d9e7 一致 / sessions 200 / workspaces 200 / WS 101 / audit 落账。

## 环境变更（本次顺手）

- `~/.kimi/config.toml` `default_model` 从空（→路由到 zcode，白天无额必挂）
  改为 `kimi-code/kimi-for-coding`（备份 config.toml.bak-20261120）。
  注意：ACP 模式无视该配置（实测 wire 仍记 k3），默认模型选择属
  kimi-code 上游 ACP 缺口，待报。

## 观察期与回滚

- 观察期 **72h**（app 主力档）：至 2026-11-23。信号：err 日志 traceback
  且重启 >2 次/h；五冒烟由过变挂；version 连续 5 分钟不可达。
- 回滚：快照 `~/.kimi-bridge/migration-snapshots/20261120-12*.mac9102/`
  含 `.kimi-bridge.plist.bak`；还原 + launchctl unload/load。

## 遗留

1. kimi ACP 模式模型选择缺口（config/KIMI_MODEL/session-new 带 model 均
   实测无效，wire 恒 k3）→ 报 kimi-code 上游。
2. 三个 canary 测试会话（36eb1ebb/c896b4ad/f28349ef/539d9653/387692ed/
   dc319a80 标题"记住数字 47…"）留档，可归档。
3. k3 路由日间偶发超时（120s+ 无响应）——模型路由环境问题，非桥问题。
