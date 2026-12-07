# 20261207 kimi 桥 ACP 会话 memos 回忆注入 —— 阶段一实测 + 阶段二实现报告

- 日期：2026-12-07
- 桥：kimi 9102（launchd `com.cherrot.kimi-bridge`，工作目录 `/Users/cherrot/cotyk-bridge`，
  `BRIDGE_BACKEND=kimi`，适配器=SDK（kimi-agent-sdk in-process），SDK 底层子进程驱动 kimi CLI）。
- hook：`~/.kimi-code/hooks/memos-sync.mjs`，配置 `MEMOS_HOOK_DEBUG=1`，
  每触发一次会把 stdin 追加到 `$TMPDIR/memos-hook-stdin.jsonl`。

## 阶段一 实测定性：kimi ACP 模式是否触发 memos hook

### 方法
1. 通过桥 API（`http://127.0.0.1:9102`，Bearer 桥 token）创建测试会话。
2. 向会话发一条含明确检索词的消息（询问 memos 里 FreeLLMAPI 部署位置）。
3. 等待 turn 完成。
4. 检查 `$TMPDIR/memos-hook-stdin.jsonl` 是否新增该会话的
   `SessionStart` / `UserPromptSubmit` 记录。
5. 测试会话用完删除。

### 实测证据（日志行）

基线（发送前）：
```
$ wc -l $TMPDIR/memos-hook-stdin.jsonl
     157
```

创建测试会话（POST /api/v1/sessions）：
```
{"code":0,"msg":"","data":{"id":"495fa048-099e-48fe-9ab1-0ce576089408","title":"acp-memos-recall-g0",...}}
```

发消息（POST /api/v1/sessions/{id}/prompts）：
```
{"code":0,"msg":"","data":{"status":"running"}}
```

turn 完成（busy=True→False，轮询日志）：
```
poll 8 17:10:18 busy=True  hook=     157
poll 9 17:10:38 busy=False hook=     157
```

会话消息（确认真实 kimi 会话，assistant 给出正确检索答案）：
```
--- assistant ---
FreeLLMAPI 部署在 **work-memos 服务器（146）**：内网地址是 192.168.2.146，
Tailscale 地址是 100.111.255.71，**端口为 3001**；...
```

发送前后 hook 文件条目核查：
```
$ grep -c "495fa048" $TMPDIR/memos-hook-stdin.jsonl
0
$ wc -l $TMPDIR/memos-hook-stdin.jsonl
     157
$ tail -4 $TMPDIR/memos-hook-stdin.jsonl | python3 -c "import sys,json; [print(json.loads(l).get('event'),'sid=',(json.loads(l).get('input') or {}).get('session_id')) for l in sys.stdin]"
DeliverPending sid= None
UserPromptSubmit sid= abc123
UserPromptSubmit sid= abc123
DeliverPending sid= None
```

### 结论
**kimi ACP 模式不触发 hooks。**
桥会话（ACP/SDK 子进程驱动的 kimi CLI）`SessionStart` 与 `UserPromptSubmit`
hook 均未触发：测试会话 `495fa048` 全程（建会话→发消息→turn 完成）hook 文件
行数恒为 157、无任何该会话条目；文件末条仍是更早 codex 测试的 `abc123` 条目。
与任务背景“已实证 ACP 会话不触发 SessionStart hook”一致。

## 阶段二 实现 memos 检索注入（fail-open）

按结论走 B 分支：不触发 hooks → 在 cotyk-bridge 桥代码实现首条 prompt 前的
memos 检索注入。

### 改动
- 新增 `bridge/memos_recall.py`：`parse_hits` / `format_block` / `recall_block`。
  - POST `http://192.168.2.146:8000/product/search`
  - Header `Authorization: Bearer <token>`（token 读 `~/.claude/mcp/.memos_token`）
  - body：`user_id=daike-user`、`query=<用户消息>`、`mode=fast`、`top_k=6`、
    `readable_cube_ids=["daike-user","shared","daike"]`
  - 超时 8 秒；任何异常/无命中/超时一律 fail-open 返回 `""`，绝不阻塞对话。
  - 命中按 `metadata.relativity` 降序取前 6，拼「记忆速览·memos」文本块
    （格式对齐 `~/.claude/hooks/memos-sync.mjs` 的 `emitSearchContext`）。
- `bridge/api_sessions.py` `send_prompt`：kimi 分支内，首条 prompt
  （`session_meta.last_permission_mode` 尚空）在转发给 kimi 前，
  `await asyncio.to_thread(memos_recall.recall_block, _first_txt)`，
  命中则前置进 prompt 首部。ACP（`KimiSession`）与 SDK（`KimiSdkSession`）
  两路径共用此注入点（都汇聚到 `send_prompt`）。
- 版本：`pyproject.toml` `1.7.1 → 1.7.2`；`CHANGELOG.md` 补 `[1.7.2] Added`。
- 新增 `tests/test_memos_recall.py`：9 例覆盖 `parse_hits`/`format_block`/
  `top_k` 截断/去重/fail-open（不可达、短查询、缺 token）。

### 验证
- `python3 -m pytest tests/test_memos_recall.py -q` → `9 passed`
- 与既有 kimi 套件并跑：`test_kimi_sdk_backend.py`/`test_kimi_steer.py`/
  `test_session_runtime_state.py`/`test_session_cancel_routes.py` → `74 passed`
- 模块级自测：真实 `recall_block("FreeLLMAPI 部署在哪个主机、哪个端口？")`
  返回含 `【记忆速览·memos】` 锚点的注入块（命中 `FreeLLMAPI 项目…部署在
  work-memos 服务器…`）；不可达地址/缺 token/短查询均 `""` fail-open。
- 部署：`origin main` 与 `github main` 双推（`4513209` → `337eba4`）；146
  `kimi-bridge.service` 已重启（Main PID 276536→2602651，version=1.7.2）。
- 禁区遵守：未改审批通道与权限逻辑；未碰 zcode-shim；未碰 ZCode app 配置；
  检索注入 fail-open。

## 说明
- 检索注入仅对 kimi 桥会话生效（claude/codex 由既有 hook 负责，不做二次注入）。
- memos fast 检索稳态约 8–13s（hook 注释）；实测 mac 本机 3.5–7.4s 可命中、
  146 需 ~19s。8s 超时下 146 会常态超时即 fail-open 放行（不阻塞对话）——
  符合任务“超时 8 秒、任何异常直接放行不阻塞对话”的显式约定；mac 侧可正常
  命中注入。若需 146 更可靠命中，可调 `MEMOS_RECALL_TIMEOUT_S` 环境变量。
- 146 部署验证：`kimi-bridge.service`（port 9102，BRIDGE_BACKEND=kimi）重启后
  memos_recall 导入 OK、version=1.7.2、`/product/search` 从 146 可达（HTTP 200）。
  本机 146 测试会话 `8a1cf5ea-61e3-47bc-9163-0a483aa9770d` 已删。
- 本机 mac main clone（`/Users/cherrot/cotyk-bridge`）为合同主克隆、禁改，
  本任务未改动其工作树；mac launchd `com.cherrot.kimi-bridge` 已单独重启
  （PID 57873→83797），但其工作目录（主克隆工作树）停在新代码提交前的
  版本，需后续在主克隆正常 `git pull` 后才加载 memos_recall 注入。
