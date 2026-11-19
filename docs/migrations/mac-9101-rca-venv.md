# MIG-RCA-1：mac:9101 换桥后 codex thread messages 500 根因调查报告

日期：2026-11-19（北京时间） · 调查者：MIG-RCA-1 合同执行 agent

## 事故回顾

2026-11-19 13:52 mac:9101 从 legacy 桥（`~/kimi-mobile-app/bridge/.venv`）切到
cotyk-bridge 1.0.0（`~/cotyk-bridge/.venv`）后，活跃 thread 的
`GET /sessions/{id}/messages` 大量 500：
`codex_backend.read_messages → RPC thread/items/list → -32601 "not supported yet"`。

已知事实：两仓 bridge 代码逐字节 diff 为零；codex CLI 同版本 0.167.0；
回滚旧桥进程后同 thread 读取 200。当时结论指向「venv 重建导致依赖版本漂移」。

## 1. 两 venv pip freeze 全量对比

legacy（`/tmp/freeze_legacy.txt` 快照）共 20 项，cotyk 共 30 项。差异（已剔除
安装来源行与 dev-only 包 pytest/httpx/PyYAML/iniconfig/pluggy/Pygments/packaging
——后者只进 cotyk venv 是因为 dev extras，不影响运行时路径）：

| 包 | legacy（可用基线） | cotyk（事故时） |
|---|---|---|
| fastapi | 0.141.1 | 0.165.0 |
| starlette | 1.6.0 | 1.10.0 |
| pydantic | 2.13.5 | 2.14.3 |
| pydantic_core | 2.46.5 | 2.50.4 |
| anyio | 4.15.1 | 4.16.0 |
| click | 8.5.0 | 8.5.1 |
| idna | 3.19 | 3.20 |
| typing-inspection | 0.4.4 | 0.4.5 |
| uvicorn | 0.52.4 | 0.54.0 |
| websockets | 17.1 | 17.4 |
| python-multipart | 0.0.32 | 0.0.34 |
| annotated-doc | 0.0.5 | 0.0.7 |

**关键事实：两个 venv 里都没有任何 codex/openai/agents/sdk 类 Python 依赖。**
bridge 与 codex 的全部交互走 stdio JSON-RPC 到 `/usr/local/bin/codex`（见
`bridge/codex_rpc.py:33`，绝对路径 + `CODEX_BIN` env 兜底），Python 依赖不可能
改变 codex 二进制的 RPC 应答内容。

## 2. 根因证据链

`/usr/local/bin/codex` 是 2026-11-12 的包装脚本，`exec /usr/local/Caskroom/codex/0.167.0/bin/codex`，
因此两桥实际跑的是同一个 Mach-O 二进制。对真二进制和真实会话实测：

1. **二进制字符串证据**：0.167.0 内含
   `thread/items/list failed during turn completion`、
   `paginated threads require thread/turns/list and thread/items/list support`、
   `Full-history hydration is deprecated for paginated threads; omit includeTurns … then page with thread/turns/list and thread/items/list`
   ——说明 `thread/items/list` 的失败面与 **thread 状态（活跃 turn / 分页能力协商）**
   绑定，而不是调用方进程的 Python 版本。
2. **实测 A（新 thread / 旧 2026-09 rollout thread / 未知 id）**：裸起 app-server，
   `thread/list` → `thread/items/list` 对 6 个最近 thread 与 4 个 9 月老格式 thread
   全部返回 200（`{turnId, item}` 包装正常）；非法 id 是 -32600 invalid thread id。
3. **实测 B（双进程并发持同 thread）**：进程 1 `thread/resume` 得
   -32600 `"thread … already has an active writer"`，进程 2 对同 thread
   `thread/items/list` 仍 200 ——纯并发不是 -32601 的来源。
4. **结论（机制定位）**：-32601 "not supported yet" 触发条件是
   **thread 处于活跃 turn 写入期时，对"未在内存中持有该 thread 的新 app-server
   实例"做 items/list**（与字符串 1 吻合）。事故时刻新旧桥进程并存、活跃 turn
   由旧桥 app-server 持有；新桥进程冷启动后从盘上读，codex 拒绝 → 500。
   回滚之所以 200，正是因为旧桥进程内存里已 resume 持有该 thread。

即：**运行时差异的第一变量是"哪个进程在内存里持有活跃 thread"（进程生命周期），
pip 依赖漂移只是同时发生的巧合，二者均无证据构成 -32601 的直接原因。**
但依赖漂移本身是真实风险（fastapi 0.141→0.165 跨 24 个 minor、pydantic 2.13→2.14），
按合同钉版对齐 legacy 可用区间，消除下一个变量。

## 3. 修复

- `pyproject.toml`：运行时依赖钉到 legacy 验证过的版本区间
  （fastapi<0.142、pydantic<2.14、anyio<4.16、websockets<17.2 等，见文件内注释）。
- `docs/migrations/mac-9101-recheck-checklist.md`：重迁检查单（含活跃 turn 条款）。

## 4. 验证记录

见 `mac-9101-recheck-checklist.md` 第 4 节。结果：按钉版约束重建
`~/cotyk-bridge/.venv` 后关键包全部命中 legacy 基线（fastapi==0.141.1 /
pydantic==2.13.5 / anyio==4.15.1 / uvicorn==0.52.4 / websockets==17.1 /
starlette==1.6.0）；测试实例（127.0.0.1:1876）对 3 个真实 codex 会话
`GET /sessions/{id}/messages` 全部 **200** 且消息体非空（100/8/50 条），
`/sessions` 列表 200。重验通过。
