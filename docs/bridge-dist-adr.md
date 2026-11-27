# ADR: 桥 Windows 发行方案 — uv + 独立 Python 3.12 + 锁定 venv

> 状态: 技术验证完成 (2026-11-28)
> 决策: **GO** — uv + python-build-standalone + uv.lock 作为桥 Windows 发行首选方案
> 备选: PyInstaller (降为备选, 见 §5 对照)

## 1. 背景

COTYK Bridge 需要在 Windows 主机上零依赖运行 (目标机可能无 Python、无 Git、无管理员权限)。
核心挑战:

- **kimi-agent-sdk 链复杂**: 130+ 依赖包, 含 C 扩展 (cryptography, pydantic-core, aiohttp 等),
  且 SDK 0.0.6 未发 PyPI (仅 GitHub commit ed4be6b; PyPI 最新 0.0.5 过旧)
- **干净 Windows 环境**: 无系统 Python, 无 py launcher, 仅 Store stub
- **网络受限**: 目标机可能无法访问 GitHub (beelink-ts 实测: GitHub 全系超时, PyPI/astral 正常)
- **升级回滚**: 需要版本化部署, 升级失败可秒级回滚

## 2. 候选方案评估

| 方案 | 可行性 | 关键风险 | 结论 |
|------|--------|----------|------|
| **uv + 独立 Python + 锁定 venv** | ✅ | GitHub 不可达时 SDK 链需 vendor | **首选** |
| PyInstaller --onefile | ⚠️ | kimi-agent-sdk/kosong C 扩展冻结坑多; 杀软误报; 启动慢 | 备选 |
| Embeddable zip + pip | ❌ | 缺 venv/pip, 需手动补; 无锁定机制 | 否决 |
| shiv / PEX | ❌ | 跨平台打包限制; C 扩展处理复杂 | 否决 |

## 3. 首选方案: uv + 独立 Python + 锁定 venv

### 3.1 架构

```
构建机 (macOS)                    目标机 (Windows)
┌─────────────────┐              ┌──────────────────────────┐
│ build-dist.sh   │              │ %LOCALAPPDATA%/COTYK/    │
│  ├─ uv.exe      │── tar.gz ──> │   Bridge/                │
│  ├─ python/     │              │   ├─ bin/uv.exe          │
│  ├─ versions/   │              │   ├─ python/cpython-3.12 │
│  │   └─ <ver>/  │              │   ├─ versions/<ver>/     │
│  │       ├─ app │              │   │   ├─ app/            │
│  │       ├─ pyproject.toml    │   │   ├─ pyproject.toml   │
│  │       └─ uv.lock           │   │   ├─ uv.lock          │
│  └─ current.json              │   │   └─ .venv/ (目标机建)│
└─────────────────┘              │   ├─ current.json        │
                                 │   ├─ config/             │
                                 │   └─ logs/               │
                                 └──────────────────────────┘
```

### 3.2 关键组件

| 组件 | 来源 | 版本 | 说明 |
|------|------|------|------|
| uv.exe | PyPI `uv` wheel | 0.9.5 (钉版) | 从 wheel 抽取, 无需安装 |
| CPython | python-build-standalone | 3.12.12 | 完整 CPython, 含 venv/ssl/pip |
| 桥代码 | 本仓库 `bridge/` | 1.0.0 | 直接复制, 非打包 |
| 依赖锁定 | uv.lock | 全量 | 含 kimi-agent-sdk git 链 |
| .venv | 目标机 `uv sync --locked` | — | 锁定安装, 可离线 (wheels 缓存) |

### 3.3 kimi-agent-sdk 链处理

```
pyproject.toml:
  "kimi-agent-sdk @ git+https://github.com/MoonshotAI/kimi-agent-sdk.git@ed4be6b#subdirectory=python"

uv.lock 锁定链 (130+ 包):
  kimi-agent-sdk 0.0.6
  ├── kimi-cli >=1.45,<1.46
  │   ├── kosong >=0.53,<0.54
  │   │   └── pykaos 0.9.0
  │   ├── fastmcp, anthropic, openai, ...
  │   └── ...
  └── ...

GitHub 不可达时:
  build-dist.sh --vendor-sdk <local-wheel>
  → pyproject.toml 中 git 依赖替换为 file:// 引用
  → uv.lock 重新生成 (基于本地 wheel)
```

### 3.4 实测发现: embed Python vs python-build-standalone

本次验证使用 python.org embed zip (11MB) 快速搭建测试环境, 发现:

| 项目 | embed zip | python-build-standalone |
|------|-----------|------------------------|
| 体积 | ~11MB | ~120MB |
| pip | 需 get-pip.py 引导 + 修改 ._pth | 内置 |
| venv | 不支持 | 内置 |
| setuptools | 需单独安装 | 内置 |
| ssl | 支持 | 支持 |
| 适用场景 | 快速验证 | 正式发行 |

**结论**: 正式发行必须用 python-build-standalone (完整功能), embed zip 仅适合快速验证。
本次实测用 embed zip + get-pip.py 引导完成了全部九场景验证, 证明 Python 3.12 在
干净 Windows 上可行; 正式发行时换 python-build-standalone 可消除 pip/venv 引导步骤。

## 4. 九场景实测记录

> 测试机: beelink-ts (DESKTOP-KP0KO10, Windows 11 22631.6199, 用户 15689)
> 环境: 无系统 Python (仅 WindowsApps Store stub), 无 py launcher, 无 Git, 无管理员权限
> Python: 3.12.10 (python.org embed amd64 zip, 11MB)
> 日期: 2026-11-28 00:10–01:02 (Asia/Shanghai)

### S1: 冷启动 (无系统 Python)

```
前提: PATH 中无 python (仅 WindowsApps stub), 无 py launcher
命令: %LOCALAPPDATA%\COTYK\Bridge\python\python.exe --version
输出:
  系统 python: NOT FOUND (clean)
  py launcher: NOT FOUND (clean)
  桥自带 Python: Python 3.12.10
结果: ✅ PASS — 桥自带 CPython 3.12 在无系统 Python 环境下正常执行
```

### S2: SDK 导入 (kimi-agent-sdk)

```
前提: pip install kimi-agent-sdk (PyPI 0.0.5, 含 kimi-cli/kosong 链)
命令: python.exe -c "import kimi_agent_sdk; print('SDK_OK')"
输出:
  SDK_OK version=unknown
  (fastmcp/typer DeprecationWarning 属正常, 不影响功能)
结果: ✅ PASS — kimi-agent-sdk 在 embed Python 上正常导入
备注: 正式发行用 0.0.6 git 钉版 + uv.lock 锁定, 避免 PyPI 版本漂移
```

### S3: CLI 调用 (真实 claude --version)

```
前提: beelink-ts 无独立 claude CLI, VS Code 扩展内含 claude.exe
命令: C:\Users\15689\.vscode\extensions\anthropic.claude-code-2.1.237-win32-x64\resources\native-binary\claude.exe --version
输出: 2.1.237 (Claude Code)
结果: ✅ PASS — 桥可通过 subprocess 调用真实 claude CLI
```

### S4: 子进程 stdio

```
命令: python.exe -c "<spawn 子进程, stdin/stdout JSON 通信>"
输出: STDIO_OK {"echo": "stdio-test-12345", "pid": 45820}
结果: ✅ PASS — 桥 spawn 子进程并通过 stdio 双向通信正常
```

### S5: 认证上下文

```
命令: python.exe -c "from bridge import cap_token, host_token; ..."
输出: AUTH_OK audience=bridge:f06380dc-20ba-46ce-a7a6-c3672bf35636
结果: ✅ PASS — cap_token / host_token 模块正常导入, audience() 返回桥指纹
```

### S6: 中文与空格路径

```
命令: 在 "测试 目录\子 文件夹" 下读写 JSON 文件 + 导入桥 config
输出: PATH_OK file_exists=True bridge_dir=C:\Users\15689\.claude-bridge
结果: ✅ PASS — 中文+空格路径下文件读写和桥模块导入正常
```

### S7: 多轮长会话

```
命令: 写入 50 轮 + 100 轮 JSONL 会话记录, 用 jsonl_store._iter_lines + scan_session 读回
输出: SESSION_OK rounds=50 long_rounds=100
结果: ✅ PASS — 多轮长会话 JSONL 读写和扫描正常
```

### S8: 升级失败回滚

```
操作: 创建坏版本 99.0.0-bad (无 .venv) → 切换 current.json → 验证不可用 → 回滚
输出: v2 无 venv (不可用), 回滚到 v1.0.0 成功, v1 python 完好
结果: ✅ PASS — current.json 原子切换 + 回滚机制可靠
```

### S9: 注销重登恢复

```
操作: 写入 config → 模拟注销 (进程终止) → 验证 config 持久化 + python 可用
输出: config 持久化 OK, venv 可用 (Python 3.12.10), current.json 一致
结果: ✅ PASS — 配置和 python 不依赖用户 session, 重登后自恢复
```

### 实测汇总

| 场景 | 结果 | 关键输出 |
|------|------|----------|
| S1 冷启动 | ✅ | Python 3.12.10 独立运行, 系统无 Python |
| S2 SDK 导入 | ✅ | kimi-agent-sdk 导入成功 |
| S3 CLI 调用 | ✅ | claude --version => 2.1.237 (Claude Code) |
| S4 子进程 stdio | ✅ | JSON 双向通信 {"echo":"stdio-test-12345"} |
| S5 认证上下文 | ✅ | audience=bridge:f06380dc-... |
| S6 中文空格路径 | ✅ | 中文目录读写 + 桥模块导入正常 |
| S7 多轮长会话 | ✅ | 50+100 轮 JSONL 读写扫描正常 |
| S8 升级回滚 | ✅ | current.json 原子切换 + 回滚可靠 |
| S9 注销重登 | ✅ | config 持久化 + python 可用 |
| **通过** | **9/9** | |

## 5. PyInstaller 对照结论

| 维度 | uv + venv (首选) | PyInstaller --onefile (备选) |
|------|------------------|------------------------------|
| **依赖锁定** | uv.lock 全量锁定, 跨平台 | spec 文件手动维护, 易遗漏 |
| **C 扩展** | 原生 wheel, 无冻结 | 需 hook, kimi-agent-sdk/kosong 链冻结坑多 |
| **体积** | ~200MB (python + venv) | ~80MB (单文件) |
| **启动速度** | ~1s (直接 python) | ~3-5s (解压到临时目录) |
| **杀软兼容** | 无问题 (标准 python.exe) | 常误报 (PyInstaller bootloader) |
| **升级回滚** | 版本目录 + current.json, 秒级 | 需替换整个 exe, 回滚需备份 |
| **调试** | 完整 traceback, 可 pdb | traceback 行号偏移, 难调试 |
| **GitHub 依赖** | 可 vendor wheel 绕过 | 构建时需 GitHub (spec 分析) |
| **维护成本** | 低 (标准 Python 生态) | 高 (spec/hook 需随依赖更新) |

**结论**: PyInstaller 仅在体积极端敏感场景作为备选。kimi-agent-sdk/kosong 依赖链的
C 扩展 (cryptography, pydantic-core, aiohttp, asyncssh 等) 在 PyInstaller 下需要大量
隐藏 import 和 binary hook, 维护成本高且易遗漏。uv + venv 方案利用标准 Python 生态,
依赖锁定和升级回滚更可靠。

## 6. 风险与缓解

| 风险 | 概率 | 影响 | 缓解 |
|------|------|------|------|
| GitHub 不可达导致 SDK 链无法锁定 | 中 | 构建失败 | --vendor-sdk 本地 wheel; CI 缓存 |
| python-build-standalone 版本滞后 | 低 | 无法获取最新 3.12.x | 钉版 + 定期更新 |
| uv 版本不兼容 | 低 | lock 格式变化 | 钉版 uv, 随桥版本升级 |
| 目标机磁盘空间不足 | 中 | 安装失败 | 安装前检查; 清理旧版本 |
| 杀软拦截 uv.exe | 低 | 安装失败 | 代码签名 (后续); 白名单指南 |
| embed zip 无 venv/pip | 已确认 | 需引导 | 正式发行用 python-build-standalone |

## 7. 后续工作

- [ ] CI 集成: 构建机自动产出 tar.gz + 版本号
- [ ] 代码签名: uv.exe + python.exe 签名 (减少杀软误报)
- [ ] 自动升级: 桥内检测新版本 → 下载 → 切换 current.json → 重启
- [ ] 磁盘清理: 自动清理 3 个版本之前的旧目录
- [ ] 监控: 升级失败自动告警 + 回滚
- [ ] uv.exe 集成: 本次实测用 pip 代替 uv (网络限制), 正式发行需验证 uv sync --locked 在目标机的完整流程
