# COTYK Bridge uv 版发行目录规范

> 版本: 0.1.0-prototype | 日期: 2026-11-28 | 状态: 技术验证

## 1. 目录布局

```
%LOCALAPPDATA%/COTYK/Bridge/
├── bin/
│   └── uv.exe                    # uv 包管理器 (win amd64, 钉版)
├── python/
│   └── cpython-3.12/             # 独立 CPython 3.12 (python-build-standalone)
│       ├── python.exe
│       ├── python312.dll
│       ├── Lib/
│       └── DLLs/
├── versions/
│   └── <ver>/                    # 例: 1.0.0/
│       ├── app/                  # 桥代码 (cotyk-bridge 包)
│       │   ├── bridge/
│       │   └── pyproject.toml
│       ├── pyproject.toml        # 钉版依赖声明 (含 kimi-agent-sdk 链)
│       ├── uv.lock               # 全量锁定 (跨平台, win amd64)
│       ├── .venv/                # 锁定 venv (由 install.ps1 在目标机创建)
│       │   └── Scripts/
│       │       └── python.exe
│       └── wheels/               # 离线 wheel 缓存 (可选, 加速安装)
├── current.json                  # 当前版本指针
├── config/                       # 运行时配置
│   └── config.json               # 桥配置 (token, 端口等)
├── logs/                         # 日志目录
│   └── bridge.log
└── install.ps1                   # 安装/升级脚本
```

## 2. current.json 格式

```json
{
  "version": "1.0.0",
  "updated_at": "2026-11-28T00:00:00Z",
  "python": "3.12.12",
  "uv": "0.9.5",
  "sdk_source": "github-git"
}
```

| 字段 | 说明 |
|------|------|
| `version` | 当前激活版本, 对应 `versions/<version>/` |
| `updated_at` | 最后更新时间 (ISO 8601) |
| `python` | 独立 CPython 版本 |
| `uv` | uv 版本 |
| `sdk_source` | `github-git` (git 链) 或 `vendored-wheel` (本地 wheel) |

## 3. 版本升级流程

### 3.1 正常升级

```
1. 下载新版本包 cotyk-bridge-uv-<new-ver>-win-amd64.tar.gz
2. 解压到临时目录
3. 运行 install.ps1:
   a. 复制 versions/<new-ver>/ 到 %LOCALAPPDATA%/COTYK/Bridge/versions/
   b. 用 bin/uv.exe + python/ 创建 versions/<new-ver>/.venv/
   c. uv sync --locked 安装锁定依赖
   d. 验证 .venv/Scripts/python.exe -c "import bridge" 成功
   e. 原子更新 current.json (写临时文件 + rename)
4. 重启桥进程
5. 验证新版本正常运行
6. 保留旧版本目录 (用于回滚)
```

### 3.2 升级失败回滚

```
1. 检测到新版本启动失败 (进程退出码非 0 / 健康检查超时)
2. 恢复 current.json 到升级前备份
3. 重启桥进程 (使用旧版本 .venv)
4. 记录失败原因到 logs/upgrade-failure.log
5. 保留失败版本目录供排查 (标记 .failed)
```

### 3.3 回滚规范

| 项目 | 规范 |
|------|------|
| 触发条件 | 新版本启动失败 / 健康检查不通过 / 人工指令 |
| 回滚操作 | 恢复 current.json → 重启进程 |
| 回滚时间 | < 5 秒 (仅需恢复 JSON + 重启) |
| 数据兼容性 | 新旧版本共享 config/ 和 logs/, 不迁移数据 |
| 保留策略 | 保留最近 3 个版本, 更旧版本可清理 |

## 4. 关键设计决策

### 4.1 为什么 .venv 在目标机创建而非构建机打包

- venv 内的 `python.exe` 是平台相关二进制, macOS 构建机无法生成 Windows 可执行文件
- `uv sync --locked` 在目标机执行, 利用 `wheels/` 缓存实现秒级安装
- 好处: 构建产物跨平台通用, 目标机仅需 PyPI 可达 (或用缓存离线)

### 4.2 为什么用 python-build-standalone 而非 embeddable zip

| 方案 | 优点 | 缺点 |
|------|------|------|
| python-build-standalone | 完整 CPython, 含 pip/venv/ssl, 与 uv 完美配合 | 体积较大 (~120MB) |
| embeddable zip | 体积小 (~30MB) | 缺 venv/pip, 需手动补, 坑多 |
| NuGet Python | 官方渠道 | 版本滞后, 无 3.12 |

选择 python-build-standalone: uv 官方推荐, 完整功能, 一次到位。

### 4.3 kimi-agent-sdk 链锁定策略

- SDK 未发 PyPI (最新 0.0.5 过旧, 需要 0.0.6 @ ed4be6b)
- 通过 `git+https://github.com/MoonshotAI/kimi-agent-sdk.git@ed4be6b#subdirectory=python` 钉版
- uv.lock 锁定全量依赖树 (含 kimi-cli, kosong, pykaos 等 130+ 包)
- GitHub 不可达时: 用 `--vendor-sdk` 传入本地 wheel, 替换 git 依赖为 `file://` 引用

## 5. 构建与部署

### 5.1 构建 (macOS 构建机)

```bash
# 标准构建 (需 GitHub 可达)
./scripts/dist-uv/build-dist.sh 1.0.0

# 离线构建 (GitHub 不可达, 用本地 SDK wheel)
./scripts/dist-uv/build-dist.sh 1.0.0 \
  --vendor-sdk ~/.cache/pip/wheels/.../kimi_agent_sdk-0.0.6-py3-none-any.whl

# 跳过下载 (vendor 目录已有缓存)
./scripts/dist-uv/build-dist.sh 1.0.0 --skip-download
```

产物: `dist-uv-out/cotyk-bridge-uv-1.0.0-win-amd64.tar.gz`

### 5.2 部署 (Windows 目标机)

```powershell
# 解压
tar xzf cotyk-bridge-uv-1.0.0-win-amd64.tar.gz

# 安装 (默认目标 %LOCALAPPDATA%\COTYK\Bridge)
powershell -ExecutionPolicy Bypass -File Bridge\install.ps1

# 自定义路径
powershell -ExecutionPolicy Bypass -File Bridge\install.ps1 -BridgeRoot "D:\COTYK\Bridge"
```

### 5.3 验证

```powershell
# 运行九场景实测
powershell -ExecutionPolicy Bypass -File scripts\dist-uv\test-scenarios.ps1
```
