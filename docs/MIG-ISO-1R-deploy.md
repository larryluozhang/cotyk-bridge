# MIG-ISO-1R 部署 SOP：146:9101 codex 桥独立数据目录

> 目的：根治 9100（claude）/9101（codex）两桥共享 `~/.claude-bridge` 数据目录导致的会话跨车道串台（attempt host 标注对账错乱、App 调度区 codex 单显示在 claude 栏）。
> 执行权归 Owner；本文档为完整命令清单 + 验证 + 回滚。时间均为北京时间。
> 前置事实（2026-11-21 调研）：隔离**已在生产生效**——9101 进程环境已含 `CLAUDE_BRIDGE_DIR=/mnt/存储/codex-bridge`，新目录有独立 bridge_id（`76ab7bc3-…`≠旧 `98421787-…`），旧目录最后写入 2026-11-20 23:47，新会话均落新目录。本 SOP 因此分「状态验证 / 历史回填 / 观察期 / 清理」四段。

## 0. 代码事实（评审用）

- 数据目录参数化：`bridge/config.py` 的 `BRIDGE_DIR = Path(os.environ.get("CLAUDE_BRIDGE_DIR", ~/.claude-bridge))`，所有派生路径（sessions/files/token/bridge_id/data/config.json/worktrees 等）均从其派生；首启自生成 token/bridge_id（新身份，不复制）。回归单测：`tests/test_config_data_dir.py`（覆盖=自定义目录生效；默认=~/.claude-bridge 行为不变）。
- `runtime_config.py` 白名单管理的是热改用户配置（refresh_interval 等），数据目录属重启级路径常量，走 systemd `Environment` 注入（与 mac:9102 `~/.kimi-bridge` 先例一致），**不进热改白名单**——这是有意决策。
- systemd drop-in：`deploy/systemd/codex-bridge.service.d/10-data-dir.conf`。

## 1. 状态验证（只读，随时可跑）

```bash
# 1) 运行进程实际环境（决定性证据）
pid=$(systemctl --user show -p MainPID --value codex-bridge)
tr '\0' '\n' < /proc/$pid/environ | grep CLAUDE_BRIDGE_DIR
# 期望：CLAUDE_BRIDGE_DIR=/mnt/存储/codex-bridge

# 2) 单元配置来源
systemctl --user cat codex-bridge | grep Environment

# 3) 新身份独立（两值必须不同）
sudo cat /mnt/存储/codex-bridge/bridge_id; cat ~/.claude-bridge/bridge_id

# 4) 新会话落新目录
stat -c '%y %n' /mnt/存储/codex-bridge/sessions/* | tail -3
stat -c '%y %n' ~/.claude-bridge/sessions/* | tail -3   # 旧目录不应再有新写入

# 5) App 端调度区显示：codex 单应出现在 codex 栏（bridge_id 隔离后自动正确）
```

## 2. 历史会话元数据回填（可选，一次性）

旧目录 91 条会话元数据不在新目录，App 检索历史 codex 会话会缺。回填使观察期内可统一检索。**默认 dry-run，不加 --apply 不写任何数据。**

```bash
cd /mnt/存储/cotyk-bridge   # 或新 release 目录
python3 scripts/migrate-codex-bridge-data.py            # dry-run：输出计划清单
python3 scripts/migrate-codex-bridge-data.py --apply    # 实际执行（源只读、目标写入、冲突不覆盖）
# 重跑 --apply 验证幂等：第二次应全部 skip-same，copy=0
```

要点：迁移范围为 sessions/、files/、workspaces/；**token、bridge_id、config.json、data/ 明确不迁**（新身份独立）。写前在目标侧生成 `backups/pre-migrate-<ts>/` 清单目录。

## 3. drop-in 规范化（消除配置漂移）

当前 `Environment=CLAUDE_BRIDGE_DIR` 写在主单元 `~/.config/systemd/user/codex-bridge.service` 内联处。规范化为 drop-in（可选，但建议，避免下次重装主单元时丢配置）：

```bash
mkdir -p ~/.config/systemd/user/codex-bridge.service.d
cp deploy/systemd/codex-bridge.service.d/10-data-dir.conf ~/.config/systemd/user/codex-bridge.service.d/
# drop-in 同名变量在主单元之后合并、以 drop-in 为准；确认无歧义后可把主单元内联行删除（Owner 手工编辑）
systemctl --user daemon-reload
systemctl --user restart codex-bridge
```

## 4. 观察期（7 天）

- 每日抽查 §1.4 两条 stat：旧目录 mtime/内容零增长；新目录持续写入。
- 抽查 App 调度区：codex 会话归属 codex 栏、attempt host=146:codex 的工人 worktree 在 `/mnt/存储/claude-bridge-worktrees`。
- 任何异常：按 §5 回滚。

## 5. 回滚（Owner 手工执行）

```bash
# 1) 摘除 drop-in（或把主单元 Environment=CLAUDE_BRIDGE_DIR 行删除）
rm -f ~/.config/systemd/user/codex-bridge.service.d/10-data-dir.conf
systemctl --user daemon-reload
systemctl --user restart codex-bridge   # 回到 ~/.claude-bridge 旧目录（旧数据未删，无损）

# 2) 若做过历史回填且要撤销：新目录 sessions/ 下 2026-11-21 之后回填的文件可按
#    backups/pre-migrate-<ts>/ 清单逐个删除；桥重启后 App 侧恢复旧视图。
```

## 6. 清理（观察期 7 天无异常后，Owner 决策日期执行）

```bash
# 归档而非删除（保守）：
mv ~/.claude-bridge ~/.claude-bridge.retired-$(date +%Y%m%d)
systemctl --user restart codex-bridge    # 9100 claude-bridge 若仍用旧目录则勿动，见下
```

⚠️ 9100（claude-bridge）的数据目录是 `~/.claude-bridge` 本体——清理前必须确认 9100 已迁移或该目录仍被 9101 回滚路径引用。若 9100 仍在用，**只清理 codex 语义的脏文件（回填冲突项）**，目录本体保留。清理属单向操作，执行前建议再做一次 `tar` 快照到 `/mnt/存储/backup/`。

## 7. 验收对照

| 验收项 | 状态 |
|---|---|
| 数据目录参数化 + 单测（默认行为不变） | `bridge/config.py` 既有 + `tests/test_config_data_dir.py` |
| 新目录独立身份（不复制旧 token/bridge_id） | 已生效（§1.3 验证） |
| systemd drop-in | `deploy/systemd/codex-bridge.service.d/10-data-dir.conf` |
| 迁移脚本 dry-run 出计划、幂等、源只读 | `scripts/migrate-codex-bridge-data.py` |
| SOP 完整命令清单 + 回滚 | 本文档 |
| 桥测试套件全绿 | 交付 commit 内跑测记录 |
