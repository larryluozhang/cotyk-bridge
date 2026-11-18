# 迁移附录：native / ad-hoc 桥盘点与迁移（SPLIT-3b）

> 本附录是 `docs/migration-runbook.md`（SPLIT-3）的并卷附录。RFC-001 与 SPLIT-3 按"五座固定端口桥"
> （mac 9100/9101/9102、146 9100/9101）枚举，但实盘还存在**第四类形态：native kimi code 桥**——
> 由 kimi code CLI/桌面进程自带 HTTP API 直接对外服务（Tailscale IP + 动态端口），不经 cotyk-bridge
> 微内核，用户手动注册进 app。迁移后若不覆盖，这类桥即成管理盲区。
>
> 实例：`http://100.73.220.23:58627`（mac 的 Tailscale IP，动态端口，监听进程为 native kimi 进程）。
> 未带 token 请求返回 `{"code":40101,"msg":"Unauthorized"}`，为 kimi code 原生鉴权信封，非 bridge v1 envelope。

---

## 1. 实桥盘点方法

盘点原则：**以"app/设备实际注册的桥"为准做全量枚举，不以固定端口表为全集**。两个来源交叉核对：

### 1.1 来源 A：deck cotyk-registry（联邦目录，权威来源）

注册表服务在 deck `localhost:9400`，数据落在 `~/cotyk-registry/registry.db`。

```bash
# 1) 经 API 按 realm 枚举（realm 可配置，常见：default / local / cotyk）
ssh deck 'for r in default local cotyk; do \
  curl -s "localhost:9400/api/v1/realms/$r/bridges"; echo; done'

# 2) 直接读库（拿全量字段，含未心跳桥）
ssh deck "sqlite3 ~/cotyk-registry/registry.db \
  \"SELECT bridge_id, realm_id, host_name, endpoint, reported_status, \
          datetime(last_seen,'unixepoch','+8 hours') AS last_seen_bj \
   FROM bridges;\""
```

`bridges` 表字段：`bridge_id / realm_id / host_name / endpoint / public_key / capabilities /
reported_status / last_seen / registration_seq / registered_at`。`endpoint` 即 app 侧连接地址
（动态端口桥在这里能看到真实 `host:port`）。

> 注意：目前各 realm 均为空——联邦注册（P3）尚未把实盘五桥+native 桥注册进去。**目录空 ≠ 没有桥**，
> 必须用来源 B 兜底，不能把空目录误报为"没有在线桥"。

### 1.2 来源 B：客户端 app 桥配置（各端 Prefs / 注册表）

app 侧把用户手动添加的桥存在本地偏好里，这是 ad-hoc 桥的唯一登记处：

| 端 | 位置 | 取法 |
|---|---|---|
| Android app | SharedPreferences（如 `shared_prefs/cotyk*.xml`，键含 `bridge_url`/`bridge_id`/`token`） | `adb shell run-as <pkg> cat shared_prefs/*.xml`，或 root 后直接读；导出后 grep `bridge` |
| 桌面 app（Compose 桌面版） | 同构 Prefs 目录（`~/.cotyk/` 或按 `com.kimi.desktop` 命名） | `grep -r "bridge" ~/.cotyk ~/Library/Application\ Support 2>/dev/null` |
| iOS（如有） | UserDefaults plist | 沙盒导出后同上 |

再在桥宿主上做进程级核对（凡有监听即"在服务"，无论注册与否）：

```bash
# mac：枚举 cotyk-bridge uvicorn 实例与 native 桥监听
lsof -nP -iTCP -sTCP:LISTEN | grep -E ':(9100|9101|9102|58627)'
launchctl list | grep -E 'kimi|codex|claude'        # launchd 固定桥
ps -p <PID> -o command=                              # 58627 由 native kimi 进程监听（非 uvicorn）

# deck / 146：
ss -tlnp | grep -E ':(9100|9101)'
```

### 1.3 分类判定

| 判据 | 固定五桥 | ad-hoc native 桥 |
|---|---|---|
| 监听进程 | cotyk-bridge `uvicorn bridge.main:app` | native CLI/桌面进程本体（如 kimi 进程） |
| 端口 | launchd/systemd 固定（9100/9101/9102） | 动态，重启可能漂移 |
| 版本端点 | `GET /api/v1/version`（Bridge 1.0.0 契约） | 无 v1 契约端点，鉴权错误码为原生生信封（如 40101） |
| 注册方式 | launchd/systemd 常驻 + 联邦注册 | 用户手动写进 app Prefs |

### 1.4 台账模板

| bridge_url | 宿主 | 后端类型 | token 来源 | 注册位置 | 类别 | 状态 |
|---|---|---|---|---|---|---|
| `http://127.0.0.1:9100` | mac | cotyk-bridge/claude | launchd plist env | 联邦注册（目标）/app Prefs（现状） | 固定桥 | 迁移对象 |
| `http://127.0.0.1:9101` | mac | cotyk-bridge/codex | launchd plist env（`BRIDGE_BACKEND=codex`） | 同上 | 固定桥 | 迁移对象 |
| `http://127.0.0.1:9102` | mac | cotyk-bridge/kimi | launchd plist env | 同上 | 固定桥 | 迁移对象 |
| `http://146:9100` | deck(146) | cotyk-bridge/claude | systemd unit env | 同上 | 固定桥 | 迁移对象 |
| `http://146:9101` | deck(146) | cotyk-bridge/codex | systemd unit env | 同上 | 固定桥 | 迁移对象 |
| `http://100.73.220.23:58627` | mac（Tailscale IP） | **native kimi code**（native 进程自带 HTTP API） | kimi code 原生鉴权（app Prefs 内配对凭据） | **仅 app Prefs 手动注册** | **ad-hoc native 桥** | 本附录处理对象 |

> 台账样例中的 58627 行为实测行（2026-11-19）：监听进程为 mac 上 native kimi 进程（PID 835），
> 绑定 Tailscale 地址 `100.73.220.23`，端口 58627 为动态分配。每次盘点需重新确认端口。

---

## 2. native kimi code provider 变体专节

native 桥与 cotyk-bridge 三 provider（claude/codex/kimi）的差异清单。**它不是第四个 provider 进程，
而是"没有微内核外壳"的裸后端**——协议即 kimi code 自身 HTTP API。

| 能力 | bridge claude | bridge codex | bridge kimi | native kimi code（58627 型） | OpenAPI v1 覆盖 | 桥侧需补齐 |
|---|---|---|---|---|---|---|
| 端点可用性 | v1 全套（version/sessions/devices/grants/cli-config） | v1 全套 | v1 会话子集（undo/fork/compact 报会话不存在，优雅降级） | **无 v1 端点**；自有 API + 原生错误信封（40101 Unauthorized） | ❌ 未覆盖 | 翻译层：native 信封 ↔ v1 envelope；或保留原样以"native 适配器"接入 |
| steering（会话中插话） | 进程级支持 | RPC 级支持 | ACP 原生支持 | native 自带（其 app 前端在用） | ❌ 契约未建模 | v1 增加 steering 端点或映射到排队 prompt |
| 审批流 | bridge 标准审批通道 | bridge 标准审批通道 | bridge 标准审批通道（manual→approve_always 放权） | **native 自有审批流**，不经 bridge two-party 通道 | ❌ 未覆盖 | 若纳管需把 native 审批事件桥接到 `/api/v1/interact` |
| 会话协议 | JSONL store | codex_rpc 翻译 | ACP JSON-RPC | native 会话存储/协议私有 | ❌ 未覆盖 | 只读镜像（会话列表/状态）最小集即可，不追求全量翻译 |
| 鉴权 | bridge device token（P1b） | 同左 | 同左 | 原生 token（40101 门禁） | 部分（Bearer 兼容） | pairing 流程需兼容 native 凭据类型字段 |
| worktree 派活 | 有 | 有 | 有 | 无（在其自身工作区工作） | — | 不迁移，保持 native 行为 |

结论：v1 契约对 native 变体**尚未覆盖**；桥侧最小补齐集 = native 信封翻译层 + 审批事件映射 +
只读会话镜像。steering 可后置。

---

## 3. 迁移判定决策树

```
native 桥（如 58627）
├─ 是否多设备共享 / 是否需要联邦注册表可见？
│   ├─ 否（单设备自用、地址可随手改） → 路径 A：跟随意宿主 CLI 原生升级
│   └─ 是（手机/桌面多端连它，或要进 deck 目录） → 下一问
├─ 是否依赖 ACP / bridge 专属能力（审批放权、worktree 派活、grants）？
│   ├─ 否 → 路径 A
│   └─ 是 → 路径 B：纳入 Bridge 1.0.0 统一管理
└─ 使用频率：偶发(<1次/周) → 路径 A；高频日常 → 倾向路径 B
```

**路径 A：跟随意宿主 CLI 原生升级（默认，零迁移成本）**

1. 不动：native 桥保持由 native CLI 自升级（brew/自更新），端口漂移由 app 重配流程吸收（见 §4）。
2. 盘点入台账（§1.4），标记类别=ad-hoc native，登记宿主、当前端口、更新渠道。
3. runbook 主文迁移步骤（导出/导入/验证 v1）对本类桥**跳过**，只做连通性巡检
   （带 token 探活，非 40101 即活）。

**路径 B：纳入 Bridge 1.0.0 统一管理**

1. 前置：桥侧已补齐 §2 最小集（信封翻译 + 审批映射 + 会话镜像）。
2. 在宿主上以 `BRIDGE_BACKEND=native-kimi`（或复用 kimi provider 指向 native API）起一座固定端口
   cotyk-bridge 实例（如 mac:9103），launchd/systemd 常驻——**用固定端口微内核包住动态端口 native 后端**。
3. 迁移 app Prefs：原 `bridge_url=100.73.220.23:58627` 条目改为新桥地址；native 直连条目保留为降级通道。
4. 联邦注册到 deck:9400（P3 pairing 流程），registry 里该桥 `endpoint` 固定、动态端口只留在后端配置。
5. 验证：v1 `/api/v1/version` 返回 bridge_id/backend；审批与 steering 冒烟各一例。
6. 回滚：app Prefs 切回 native 直连条目即可，native 桥全程未动。

---

## 4. 动态端口与 Tailscale 场景

**地址漂移源**：① DHCP/重启换 Tailscale IP（低频，Tailscale IP 稳定，主要是 100.x 固定）；
② native 桥重启换动态端口（高频，每次重启端口可能变）；③ Tailscale 离线导致主机名解析失败。

**客户端重连与重配流程（app 侧）**：

1. 连接失败分级：超时（网络/Tailscale 断）→ 提示检查 Tailscale；40101/403（地址活、凭据失效）→ 走重配对；
   连接拒绝（端口漂移）→ 进入端口重发现。
2. 端口重发现：在宿主执行 `lsof -nP -iTCP -sTCP:LISTEN | grep <native进程名>` 得新端口
   （或 `tailscale status` 先核 IP）；更新 app Prefs 的 `bridge_url` 后重连。
3. 减少手动重配：优先用 MagicDNS 主机名（`mac.tail-xxxx.ts.net`）替代裸 Tailscale IP，消掉漂移源①。

**注册表心跳对动态端口桥的适配建议**：

- registry `bridges.endpoint` 由桥侧 heartbeat 携带**当前实际地址**上报（heartbeat 请求体补
  `endpoint` 字段，服务端幂等更新），注册表即成为端口漂移后的唯一权威发现源——app 断连重发现
  可改为"问 registry"，不再逐宿主 lsof。
- 心跳间隔建议动态端口桥 ≤60s；连续 3 次缺席标记 `reported_status=offline` 但**不删除**（桥重启
  后新端口重新上报即可复活）。
- native 桥自身不会说 registry 协议：路径 B 下由包住它的固定端口微内核代发心跳（endpoint 为固定
  端口，天然稳定）；路径 A 下可选在宿主跑一个 30 行的 reporter 脚本（lsof→register/heartbeat），
  默认不做、靠 app 手动重配兜底。

---

## 验收对照

- G0：本文档存在，四节齐全（§1 盘点 / §2 native 变体 / §3 决策树 / §4 动态端口）。
- 实桥台账模板样例含 `100.73.220.23:58627` 实测行（§1.4，2026-11-19 盘点）。
