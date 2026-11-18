# AND-RT-01 报告：Bridge 实时订阅协议 v2——晚订阅 Replay+Cursor

日期：2026-11-19（北京时间）
分支：`bridge/aaf5bedeee944aa4b7913999f0b95d33`（基线 origin/main，SPLIT-2 OpenAPI v1 之上）
状态：**完成，G0 通过**

## 改动清单

| 文件 | 内容 |
|---|---|
| `bridge/ws.py` | 订阅协议 v2 核心实现（详见下） |
| `contracts/openapi.yaml` | `/api/v1/ws` 描述增补 v2 协议序；新增 6 个 schema：`WsSubscribeV3` / `WsSubscribedAck` / `WsTranscriptOpFrame` / `WsSessionEventFrame` / `WsSnapshotRequired` / `WsTranscriptResetPayload` |
| `tests/contract/test_ws_cursor_v2_contract.py` | 7 个契约测试（真实 uvicorn WS 服务 + websockets 客户端） |
| `tests/contract/late_subscribe_probe.py` | G0 验收脚本：起桥 + 模拟 turn 流 + 晚订阅实测 |

## 协议语义（供 AND-RT-02 ConnectionManager 消费）

1. **per-session 事件 seq**：每会话单调递增（`bridge/ws.py` `SessionEventLog`），turn 事件（`transcript.op`）与状态事件（`session.event`，如 work.changed）统一编号；每帧带 `seq` + `event_id`（格式 `{session_id}:{seq}`）；服务端维护 `high_watermark`。
2. **订阅握手 v2**：客户端发 `subscribe_v3{session_id, after_seq?}`（缺省=从最新开始）；服务端应答 `subscribed{replay_from, high_watermark, cursor, live_turn_supported:true, replay_supported:true}`，随后补发 `after_seq+1..high_watermark`。
3. **原子性**：应答前同步捕获 watermark 与回放集；回放期间新事件进 per-sub outbox，回放发送完毕先 flush outbox 再置 live——无竞态窗口。
4. **transcript.op 帧**：`{type:"transcript.op", session_id, turn_id, seq, event_id, op}`；cursor 超窗（环形日志 `REPLAY_WINDOW=500` 条之外）回 `snapshot_required{latest_seq}`，客户端走 HTTP 快照后从 `latest_seq` 续订。
5. **delta 合并**：150ms 窗口按 frameId 合并字符级 append（`DeltaCoalescer`，同帧 offset=首条 offset、text 顺序拼接；非 append op 先 flush 保序）；30 秒 3370 字实测压到 122 个事件帧。重连走 `transcript.reset`（增补 `snapshot_seq` 字段）返回累计帧快照，不重放逐字符。
6. **向后兼容（硬约束）**：旧版 `subscribe_v2` 帧形完全不变——仍收单个 `transcript.ops` 批帧（无 seq 包裹）、旧 `event.session.work_changed` 帧、`transcript.reset`（`snapshot_seq` 为纯增补字段）。契约测试 `test_v2_clients_unchanged` 逐字段断言。

## 验收（G0）

- **契约测试**：`tests/contract`+`tests/unit` 全量 **126 passed, 1 skipped**（Python 3.11, uv python cpython-3.11.18；全量 `tests/` 同样全绿）。
- **晚订阅 30 秒实测**（`python tests/contract/late_subscribe_probe.py --wait 30`，2026-11-19 07:13 北京时间）：
  ```
  [07:12:43.221] 桥已启动 :58415，turn 开始流式输出（共 3370 字）
  [07:12:43.221] 客户端等待 30 秒后晚订阅……
  [07:13:13.224] 客户端连接（turn 仍在进行中: True）
  [07:13:13.256] subscribed: replay_from=0 high_watermark=120 cursor=120 live_turn_supported=True replay_supported=True
  [07:13:13.444] 共收到 122 个事件帧（150ms 合并后），seq 连续 1..122
  [07:13:13.444] 拼接文本与源输出逐字一致（3370 字）✓
  PASS
  ```
  覆盖两种晚订阅场景：订阅时 turn 已产生 120 个事件（补发）+ turn 仍在进行（live 接续），最终输出逐字完整。

## 已知边界 / 后续

- 事件日志为内存环形（500 条/会话），进程重启即清空；客户端重连时拿 `snapshot_required` 走 HTTP 快照路径，语义自洽。
- delta 合并窗口固定 150ms（合同 100~250ms 取中），如需自适应再开小任务。
- HTTP 快照端点沿用现有 transcript 接口，未新增 REST 路由。
