# Changelog

本仓变更记录（SemVer，桥运行时版本见 `GET /api/v1/version`）。

## Unreleased

### kimi 桥归一（2026-11-24）

- **同店双视图**：SDK/ACP 桥会话与 native kimi-code 会话同落
  `~/.kimi-code/sessions/`，`GET /api/v1/sessions` 扫描档案求并集并按 meta
  `origin`（`bridge_owned`/`kimi-agent-sdk*` → bridge，其余 → native）去重端出，
  app 档案可见 native 存量（ebbc31f）。
- **SOP 入库**：`docs/kimi-bridge-unify-sop.md`——活跃会话迁移流程（native 侧
  收尾 → 9102 同 session_id 续聊、会话锁冲突处理）、回退预案（KIMI_CLI_ADAPTER=acp
  回退档仍可用；native 档案加回方法）、:58627 服务说明（随 kimi code 自带保留，
  app 不再直连，不占桥配置）+ 回归实测记录。
- **回归基线**：mac:9102 新会话五链路（建/发/收/史/忙态）+ 跨轮记忆全通
  （ACP 回落态 6–7s/轮，实测 2026-11-24）；native 续聊（R2）步骤待 9102 重启
  同店并集生效后执行。
