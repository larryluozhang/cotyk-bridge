#!/usr/bin/env python3
"""MIG-ISO-1R：把旧桥数据目录（~/.claude-bridge）的会话元数据迁到新目录。

设计约束（合同 MIG-ISO-1R）：
- 源目录只读：全程不写、不删、不改名源目录任何文件。
- 写前备份：--apply 时先在目标侧建 backups/pre-migrate-<ts>/ 备份将被写入的路径。
- 幂等防重：以「目标已存在且 sha256 相同 → 跳过；存在但不同 → 冲突不覆盖」为键，
  重复执行安全，冲突永不覆盖。
- 默认 dry-run：只输出迁移计划（数量清单），不改任何数据；显式 --apply 才落盘。
- 迁移范围：sessions/*.json（会话元数据）、files/（会话文件档）、
  workspaces/*.jsonl（ops 管理域）。不含 token/bridge_id/config.json/data/
  （新目录身份与配置必须独立，不复制旧身份）。

用法：
  python3 scripts/migrate-codex-bridge-data.py --dry-run        # 只看计划
  python3 scripts/migrate-codex-bridge-data.py --apply          # 实际迁移
  python3 scripts/migrate-codex-bridge-data.py --src X --dst Y --apply
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import time
from pathlib import Path

DEFAULT_SRC = str(Path.home() / ".claude-bridge")
DEFAULT_DST = "/mnt/存储/codex-bridge"

# (源相对项, 类型)；messages 目录历史上为空，存在则一并算入会话档
COPY_DIRS = ["sessions", "messages", "files", "workspaces"]
NEVER_COPY = {"token", "bridge_id", "bridge_ed25519.json", "host_ed25519.json",
              "config.json", "config.bak", "data", "worktrees", "locks",
              "git-work", "scan_cache.json", "migration-snapshots"}


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_plan(src: Path, dst: Path) -> list[dict]:
    """返回迁移计划：每项 {rel, src, dst, action, size}。"""
    plan: list[dict] = []
    for d in COPY_DIRS:
        sdir = src / d
        if not sdir.is_dir():
            continue
        for f in sorted(sdir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(src)
            if rel.parts[0] in NEVER_COPY:
                continue
            target = dst / rel
            if target.exists():
                action = ("skip-same" if sha256_of(target) == sha256_of(f)
                          else "conflict")
            else:
                action = "copy"
            plan.append({"rel": str(rel), "src": f, "dst": target,
                         "action": action, "size": f.stat().st_size})
    return plan


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", default=DEFAULT_SRC, help="旧数据目录（只读）")
    ap.add_argument("--dst", default=DEFAULT_DST, help="新数据目录")
    ap.add_argument("--apply", action="store_true",
                    help="实际执行迁移；缺省为 dry-run（只出计划）")
    args = ap.parse_args(argv)

    src, dst = Path(args.src), Path(args.dst)
    if not src.is_dir():
        print(f"[abort] 源目录不存在：{src}", file=sys.stderr)
        return 2
    if src.resolve() == dst.resolve():
        print("[abort] 源=目标", file=sys.stderr)
        return 2
    dst.mkdir(parents=True, exist_ok=True)

    plan = collect_plan(src, dst)
    counts: dict[str, int] = {}
    for item in plan:
        counts[item["action"]] = counts.get(item["action"], 0) + 1

    print(f"源（只读）: {src}")
    print(f"目标      : {dst}")
    print(f"模式      : {'APPLY' if args.apply else 'DRY-RUN'}")
    print(f"计划      : 共 {len(plan)} 项  " +
          "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for item in plan:
        print(f"  [{item['action']:>9}] {item['rel']}  ({item['size']}B)")

    if not args.apply:
        print("\ndry-run 结束：未写入任何数据。加 --apply 执行。")
        return 0

    touched = [i for i in plan if i["action"] == "copy"]
    if touched:
        bak = dst / "backups" / f"pre-migrate-{time.strftime('%Y%m%d-%H%M%S')}"
        bak.mkdir(parents=True, exist_ok=True)
        for item in touched:
            guard = bak / (item["rel"] + ".absent-marker")
            guard.parent.mkdir(parents=True, exist_ok=True)
            guard.write_text("dst-absent-at-migration-time\n")
        print(f"备份提示目录：{bak}（记录本次写入清单；源目录未动）")

    ok = fail = 0
    for item in touched:
        try:
            item["dst"].parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item["src"], item["dst"])
            ok += 1
        except OSError as exc:
            print(f"[fail] {item['rel']}: {exc}", file=sys.stderr)
            fail += 1
    print(f"\n完成：copy={ok} fail={fail} "
          f"skip-same={counts.get('skip-same', 0)} "
          f"conflict={counts.get('conflict', 0)}（冲突未覆盖）")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
