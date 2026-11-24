# kimi SDK 桥：能力对照 · 已知降级 · 回退开关（验收 checklist）

> 状态：2026-11-24 验收基线（bridge 1.0.0，kimi-agent-sdk 0.0.6 @ ed4be6b）。
> 适用范围：cotyk-bridge 三后端（claude / codex / kimi）× 三 lane
> （mac:9100/9101/9102、146:9100/9101/9102）。kimi 车道默认走 SDK 适配器
> （`bridge/kimi_sdk_backend.py`），旧 ACP 适配器（`bridge/kimi_backend.py` +
> `bridge/provider/kimi.py`）已标 **DEPRECATED**——保留仅为回退，新功能不再投放。

## 1. 部署事实（双线）

| lane | host:port | 数据目录 | 单元 | 适配器 |
|---|---|---|---|---|
| mac:kimi | mac:9102 | `~/.kimi-bridge` | `~/Library/LaunchAgents/com.cherrot.kimi-bridge.plist`（BRIDGE_BACKEND=kimi） | SDK（默认） |
| 146:kimi | 146:9102 | `/mnt/存储/kimi-bridge` | `~/.config/systemd/user/kimi-bridge.service`（BRIDGE_BACKEND=kimi，KIMI_CLI_ADAPTER=sdk） | SDK |
| 146 代码 | — | — | `/mnt/存储/cotyk-bridge`（2026-11-24 已合并 origin/main 至 5dc6efa，含 kimi_sdk_backend） | — |

- SDK 依赖未随桥 venv 强装：SDK venv 独立（146：`~/.venvs/kimi-sdk`，py3.12，
  kimi-agent-sdk 0.0.6 + `pip install -e /mnt/存储/cotyk-bridge[dev]`），桥 venv
  无 SDK 时自动回落 ACP 并打日志。
- 146 `kimi` 二进制：`~/.kimi-code/bin/kimi`（0.35.0），软链 `/usr/local/bin/kimi`
  供 ACP 回退路径 `PATH` 解析。

## 2. 能力对照表（spawn/resume/history/approval/steer/cancel/undo/compact × 三桥）

| 能力 | claude (9100) | codex (9101) | kimi (9102, SDK) | kimi 备注 / 降级 |
|---|---|---|---|---|
| spawn | ✅ `claude -p` 子进程 | ✅ app-server spawn | ✅ SDK `Session.create`（in-process） | 会话句柄常驻进程语义 |
| resume | ✅ `--resume` 读 jsonl | ✅ app-server resume | ✅ SDK `Session.resume`（fallback create） | resume 失败自动新建并记账 |
| history | ✅ 桥 jsonl 直读 | ✅ rollout 文件 | ✅ wire.jsonl 直读 + 桥 jsonl 重建 | 工具调用折叠为单行摘要 |
| approval | ✅ can_use_tool 审批通道 | ✅ turn/item approval | ✅ SDK approval → 桥 pending_approvals | manual 模式走标准通道 |
| steer | ✅ 原生 mid-turn | ✅ 原生 mid-turn | ✅ SDK `KimiSoul.steer()` step 边界注入 | ACP 回退态降级为排队注入 |
| cancel | ✅ interrupt 进程 | ✅ app-server cancel | ✅ SDK `Session.cancel()` 事件 | ACP 回退态为 `:abort`（杀进程） |
| undo | ✅ jsonl truncate_undo | ✅ backend.undo | ❌ 40911 显式拒绝（FIX-20261121-7） | 无协议语义 |
| compact | ✅ headless `/compact` | ✅ backend.compact | ❌ 40911 显式拒绝（FIX-20261121-7） | 无协议语义 |

ACP 回退态（`KIMI_CLI_ADAPTER=acp`）的 steer 为诚实排队语义（当前轮结束后自动
续发，api 层回 `status:queued` + `position`）；SDK 态 steer 为真 mid-turn。

## 3. 已知降级 / 缺口

- **kimi undo/compact**：两桥都支持，kimi 会话不支持（两态均显式拒绝）（40911），
  app 端需隐藏入口或容忍该错误码。
- **ACP 态正文落盘**：ACP 协议 assistant 不落 wire.jsonl，桥靠
  `agent_message_chunk` 回调落盘（FIX-9102C）；SDK 态无此问题。
- **ACP 态无 mid-turn**：协议级 `turn.agent_busy` 拒绝，无 cancel 方法
  （`Method not found: session/cancel`）；SDK 态补齐。
- **kimi 模型选择**：ACP 态恒 k3，需 `session/set_model` 显式指定
  （FIX-9102M）；SDK 态随 spawn 配置记账。
- **kimi fork**：三桥中 claude/codex 支持，kimi 显式拒绝（40911）。
- **SDK 依赖钉版**：kimi-agent-sdk 0.0.6 未发 PyPI，从 GitHub commit ed4be6b
  安装（requires kimi-cli>=1.45,<1.46、kosong>=0.53,<0.54、Python>=3.12）。
- **146:kimi 首启时序**（2026-11-24 实测）：SDK 态 dispatch→session 立即返回
  但首轮执行需约 60s 冷启动（无 wire/sessions 落盘属正常）；等待期间 busy=false
  是 SDK 惰性 spawn 的预期行为，非故障。

## 4. 回退开关

| 开关 | 取值 | 作用域 | 说明 |
|---|---|---|---|
| `KIMI_CLI_ADAPTER`（env，优先） | `sdk`（默认）/ `acp` | 单进程 | 显式指定 kimi 适配器；`acp` = 回退旧适配器 |
| `kimi_cli_adapter`（config.json，其次） | `sdk` / `acp` | 单桥 | runtime_config 白名单字段，env 未设时生效 |
| SDK import 失败 | 自动 | 单进程 | `SDK_AVAILABLE=False` 时自动回落 ACP 并打 stderr 日志 |

灰度观察（2026-11-24）：146 各数据目录 config.json 均未设 `kimi_cli_adapter`；
KIMI_CLI_ADAPTER 环境变量仅存在于 kimi-bridge.service（sdk）。旧 ACP 适配器
保留并标 DEPRECATED，确认连续两个发布周期无 `acp` 流量后删除
（含 `bridge/kimi_backend.py`、`bridge/provider/kimi.py` 及对应测试）。

## 5. 验收 checklist

- [x] 146 桥同步升级：`/mnt/存储/cotyk-bridge` 合并 origin/main（5dc6efa），
      `.venv` 重装依赖，kimi 相关测试 24/24 通过（py3.14 venv）。
- [x] 146:kimi 车道 systemd 单元 active，`/api/v1/version` 200（bridge_id
      20b48906-…独立身份）。
- [x] 146:kimi 端到端单：POST /sessions → POST prompts → GET messages 返回
      assistant「ok」+ user 记录（ACP 基线 2026-11-24 16:25）。
- [x] mac:kimi 车道在线：launchd com.cherrot.kimi-bridge（BRIDGE_BACKEND=kimi）
      监听 9102，`/api/v1/version` 401（服务存活，需 token——lane 在架）。
- [x] dispatch→session→交付→G0/G1→MR：本单即按该链路执行，MR 以本分支
      bridge/62270332a5084041b29ff6675eb8653e 提交为准。
- [ ] mac:kimi SDK 态首轮延迟实测（本单未跑，mac 侧 SDK venv 状态见 §1）。
- [ ] ACP 适配器物理删除（待灰度归零，见 §4）。

## 6. 146:kimi 操作命令速查

```bash
systemctl --user status kimi-bridge
journalctl --user -u kimi-bridge -f
TK=$(cat /mnt/存储/kimi-bridge/token)
curl -s -H "Authorization: Bearer $TK" http://127.0.0.1:9102/api/v1/version
# 回退 ACP：sed -i 's/KIMI_CLI_ADAPTER=sdk/KIMI_CLI_ADAPTER=acp/' \
#   ~/.config/systemd/user/kimi-bridge.service && systemctl --user daemon-reload \
#   && systemctl --user restart kimi-bridge
```
