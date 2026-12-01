"""部署模板静态检查（2026-12-01 实证修复）：三个装机模板必须带
COTYK_LEDGER_URL / COTYK_LEDGER_BRIDGE_ROUTE——缺这两个 env 时桥
start_background() 静默不启动，declared 模型清单永不上报，无 AI
辅助的客户无从发现。"""
from __future__ import annotations

import plistlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_launchd_plist_has_ledger_env():
    raw = (ROOT / "deploy/launchd/cotyk-bridge.plist").read_text(
        encoding="utf-8")
    # 模板顶部有 # 安装说明注释（launchd 容忍），提取 XML 部分解析
    plist = plistlib.loads(raw[raw.index("<?xml"):].encode("utf-8"))
    env = plist.get("EnvironmentVariables") or {}
    assert "COTYK_LEDGER_URL" in env
    assert "COTYK_LEDGER_BRIDGE_ROUTE" in env


def test_systemd_unit_documents_ledger_env():
    text = (ROOT / "deploy/systemd/cotyk-bridge.service").read_text(
        encoding="utf-8")
    assert "COTYK_LEDGER_URL" in text
    assert "COTYK_LEDGER_BRIDGE_ROUTE" in text
    assert "host:backend" in text  # 路由名格式注释


def test_install_ps1_wires_ledger_env():
    text = (ROOT / "scripts/install-bridge.ps1").read_text(
        encoding="utf-8-sig")
    # 参数 + 写入服务环境（start-bridge.cmd）+ 未提供时的占位注释
    assert "[string]$LedgerUrl" in text
    assert "[string]$LedgerRoute" in text
    assert "set COTYK_LEDGER_URL=" in text
    assert "set COTYK_LEDGER_BRIDGE_ROUTE=" in text
    assert "rem set COTYK_LEDGER_URL=" in text
