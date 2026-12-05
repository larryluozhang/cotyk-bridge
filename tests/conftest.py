"""P0 安全测试：隔离 CLAUDE_BRIDGE_DIR 到临时目录，避免污染真实桥数据。

必须在导入 bridge.* 之前设置环境变量（config.py 在 import 时求值路径）。
"""
import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="claude-bridge-test-")
os.environ["CLAUDE_BRIDGE_DIR"] = _TMP
os.environ["CLAUDE_BRIDGE_PORT"] = "9199"
# 后端钉死 claude（backend.py 文档缺省值）。宿主 shell 或个别测试模块的
# setdefault("BRIDGE_BACKEND", "codex") 会在 import 期决定 backend.BACKEND，
# 使 grant/host 授权类断言按错误后端裁决（no grant for backend 'codex'）。
os.environ["BRIDGE_BACKEND"] = "claude"
