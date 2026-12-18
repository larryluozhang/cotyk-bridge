"""cotyk-bridge：COTYK Host Execution Service（多主机、多 CLI 的 Agent 执行与会话控制服务）。"""
from pathlib import Path as _Path


def _resolve_version() -> str:
    """运行时版本号：唯一事实源是 pyproject.toml。

    历史 bug（BACKLOG B1）：这里曾是手写静态常量 "1.0.0"，发版只改 pyproject，
    导致 /api/v1/version、/server-info 永远报 1.0.0。现改为：
    1. 先读同仓 pyproject.toml 的 [project].version（源码直跑 / 本地仓库运行都准）；
    2. 读不到（如安装到 site-packages 无 pyproject）才退 importlib.metadata；
    3. 再不行退 "0.0.0+unknown"（绝不假报 1.0.0）。
    注意：仓库里残留的旧 cotyk_bridge.egg-info（Version: 1.0.0）会被
    importlib.metadata 命中，所以 pyproject 必须优先。
    """
    try:
        import tomllib
        pp = _Path(__file__).resolve().parent.parent / "pyproject.toml"
        with open(pp, "rb") as f:
            return tomllib.load(f)["project"]["version"]
    except Exception:
        pass
    try:
        from importlib.metadata import version as _v
        return _v("cotyk-bridge")
    except Exception:
        return "0.0.0+unknown"


__version__ = _resolve_version()
