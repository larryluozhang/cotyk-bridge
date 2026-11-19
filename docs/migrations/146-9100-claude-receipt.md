# MIG-3 迁移回执：146:9100（claude 桥）

日期：2026-11-20（北京时间）。完整记录见 `docs/migrations/146-9100-claude.md`。

- **结论：迁移成功，无回滚**
- **G0 验收**：`docs/migrations/146-9100-claude.md` 存在，含审批端到端证据（批准/驳回双路径实证）
- 代码落点：cotyk-bridge 1.0.0（commit 2b25f21 + 修复 1725e01，146 侧 `/mnt/存储/cotyk-bridge` 已部署同 HEAD）
- 五项冒烟：全过。审批项为首个端到端实证——claude 真实发起 Bash → 审批卡 pending → 批准后文件真实落盘、turn 结束（busy:false）；驳回路径 tool_result「用户拒绝」、文件未创建、turn 正常结束
- 迁移回归缺陷（已修复）：`bridge/ws.py` `broadcast_ops` 空列表分支调用不存在的 `_send_raw` → AttributeError 杀死审批 handler → 批准后 control_response 回不去、turn 卡死。修复 commit `1725e01`，146 重验 7 tests passed
- 数据目录：`CLAUDE_BRIDGE_WORKTREE_DIR=/mnt/存储/claude-bridge-worktrees` 原地未动；环境变量全套保留
- 观察期：2026-11-20 00:15 → 2026-11-22 00:15（北京时间）
- 回滚预案（dry-run 备妥）：
  ```bash
  cp ~/.claude-bridge/migration-snapshots/20261119-1528.claude-bridge.service.bak \
     ~/.config/systemd/user/claude-bridge.service
  systemctl --user daemon-reload && systemctl --user restart claude-bridge
  ```
- 遗留：mac:9100/9102 同代码需 pull `1725e01` 修复并补真实审批端到端复验
