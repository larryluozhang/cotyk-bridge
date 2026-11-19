# mac:9101 codex 桥重迁检查单（MIG-RCA-1 增补，2026-11-19）

适用：任何一次在 mac:9101 上切换/重启 codex 桥（legacy ↔ cotyk-bridge 或版本升级）。
根因背景见 `mac-9101-rca-venv.md`。

## 切换前（必须逐条过）

1. **确认桥上无活跃 turn**（MIG-RCA-1 新增条款）：切换前检查所有 codex 会话
   无进行中的 turn（app 列表页无转圈 / `~/.codex/sessions` 当日最新 rollout
   5 分钟内无增量写入 / 旧桥日志无 turn 未完成记录）。活跃 turn 未收尾就切
   会让新进程冷启动读盘触发 `thread/items/list` -32601 "not supported yet"。
2. 如必须带活跃 turn 切换：先在旧桥上 interrupt/等收尾，或切换后由新桥先对
   该 thread 执行 `thread/resume` 再暴露 messages。
3. venv 按 `pyproject.toml` 钉版区间重建（rm -rf 后全新 `pip install -e .`），
   不要复用预建 venv；重建后 `pip freeze` 与 legacy 基线比对（关键包
   fastapi/pydantic/anyio/uvicorn/websockets 必须落在钉版区间内）。
4. 旧桥进程确认已退出（`pgrep -f "uvicorn.*bridge"`），避免双 app-server
   并存期出现 active writer 争用。

## 切换后冒烟（全过才算迁移完成）

1. `GET /sessions/{活跃thread_id}/messages` 返回 **200** 且带消息体（MIG-RCA-1
   新增冒烟项，直接复现事故端点）。
2. `GET /sessions` 列表 200；`GET /workspaces` 200。
3. WS 连接握手成功（掉线横幅不常显）。
4. 发一条测试消息确认 turn 可完整收尾。

## 本次验证记录（2026-11-19，北京时间）

- `~/cotyk-bridge/.venv` 按钉版约束重建：pip freeze 关键包
  fastapi==0.141.1 / pydantic==2.13.5 / anyio==4.15.1 / uvicorn==0.52.4 /
  websockets==17.1 / starlette==1.6.0 —— 与 legacy 基线一致（仅 click 8.5.1，
  区间内，与 RPC 路径无关）。
- 测试实例（127.0.0.1:1876）实测 `GET /sessions/{id}/messages`，真实 codex 会话：
  4837aeed…→200（100 条）、f7a69b07…→200（8 条）、0aa6972c…→200（50 条），
  /sessions 列表 200。实测时间 2026-11-19 约 23:0x 北京时间。
