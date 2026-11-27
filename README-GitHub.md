# cotyk-bridge

COTYK 桥：把本机的代码 CLI（Claude Code / Codex / Kimi Code）包装为 HTTP 微内核，供 [cotyk-ledger](https://github.com/larryluozhang/cotyk-ledger) 服务端远程驱使。

## 5 分钟启动

**Windows**（普通用户 PowerShell，一行命令）：

```powershell
powershell -ExecutionPolicy Bypass -File install-bridge.ps1
```

自动下载签名发行包（内置 Python，无需装环境）→ 校验 → 安装 → 自启动 →
防火墙放行 → 自检 → 显示 token。卸载用 `uninstall-bridge.ps1`。

**macOS / Linux**：

```bash
git clone https://github.com/larryluozhang/cotyk-bridge.git
cd cotyk-bridge
python3.11 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/uvicorn bridge.main:app --host 0.0.0.0 --port 9100
```

装完后在服务端管理台「添加桥」向导里登记地址与 token 即可。

## 关系

- 桥不存任务状态——状态全在服务端
- 一台机器可跑多个桥（不同端口对应不同 CLI）
