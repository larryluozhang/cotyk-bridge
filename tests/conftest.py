"""P0 安全测试：隔离 CLAUDE_BRIDGE_DIR 到临时目录，避免污染真实桥数据。

必须在导入 bridge.* 之前设置环境变量（config.py 在 import 时求值路径）。
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="claude-bridge-test-")
os.environ["CLAUDE_BRIDGE_DIR"] = _TMP
os.environ["CLAUDE_BRIDGE_PORT"] = "9199"
