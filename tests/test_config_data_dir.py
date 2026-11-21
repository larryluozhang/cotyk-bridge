"""MIG-ISO-1R：桥数据目录参数化回归——CLAUDE_BRIDGE_DIR 覆盖与默认行为。

conftest 已把 CLAUDE_BRIDGE_DIR 指向临时目录；本测试用 importlib.reload
分别验证「环境变量覆盖生效」和「无环境变量时默认 ~/.claude-bridge 不变」，
结束后恢复原环境，保证不影响同进程其他测试。
"""
from __future__ import annotations

import importlib
import os
from pathlib import Path

from bridge import config


def _reload_config(env_value: str | None):
    old = os.environ.get("CLAUDE_BRIDGE_DIR")
    if env_value is None:
        os.environ.pop("CLAUDE_BRIDGE_DIR", None)
    else:
        os.environ["CLAUDE_BRIDGE_DIR"] = env_value
    try:
        return importlib.reload(config)
    finally:
        if old is None:
            os.environ.pop("CLAUDE_BRIDGE_DIR", None)
        else:
            os.environ["CLAUDE_BRIDGE_DIR"] = old


def test_env_override_uses_custom_data_dir():
    custom = "/tmp/mig-iso-1r-fake-home/.codex-bridge"
    cfg = _reload_config(custom)
    assert str(cfg.BRIDGE_DIR) == custom
    assert cfg.SESSIONS_META_DIR == Path(custom) / "sessions"
    assert cfg.DATA_DIR == Path(custom) / "data"
    assert cfg.TOKEN_FILE == Path(custom) / "token"
    assert cfg.BRIDGE_ID_FILE == Path(custom) / "bridge_id"
    assert cfg.CONFIG_FILE == Path(custom) / "config.json"


def test_default_data_dir_unchanged_without_env():
    cfg = _reload_config(None)
    expected = Path.home() / ".claude-bridge"
    assert cfg.BRIDGE_DIR == expected
    assert cfg.SESSIONS_META_DIR == expected / "sessions"
    assert cfg.WORKTREE_DIR == expected / "worktrees"


def _restore_default():
    _reload_config(os.environ["CLAUDE_BRIDGE_DIR"])


def teardown_function():
    # 恢复 conftest 的隔离目录，供后续测试使用
    _restore_default()
