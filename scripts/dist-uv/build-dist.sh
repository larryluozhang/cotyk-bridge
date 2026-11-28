#!/usr/bin/env bash
# build-dist.sh — 构建 COTYK Bridge uv 版 Windows 发行目录
#
# 产物布局（zip 根 = Bridge/，解压即 %LOCALAPPDATA%/COTYK/Bridge/）:
#   bin/uv.exe                        uv 包管理器 (win amd64, 从 PyPI uv wheel 抽取)
#   python/                           独立 CPython 3.12 (python-build-standalone)
#   versions/<ver>/app/               桥代码 (cotyk-bridge 包)
#   versions/<ver>/pyproject.toml     钉版依赖声明（真源=根 pyproject.toml）
#   versions/<ver>/uv.lock            全量锁定 (含 kimi-agent-sdk 本地 wheel 链)
#   versions/<ver>/wheels/            win amd64 wheels 缓存 (离线 uv sync 用)
#   current.json                      {"version":"<ver>","updated_at":"..."}
#   config/                           运行时配置 (空模板)
#   logs/                             日志目录 (空)
#
# 用法:
#   ./scripts/dist-uv/build-dist.sh <version> [--skip-download] [--output <dir>]
# 环境变量:
#   DIST_VENDOR_DIR    预置 vendor 目录 (uv win wheel / cpython tarball / SDK wheel)
#   VENDOR_SDK_WHEEL   本地 kimi-agent-sdk wheel 路径 (GitHub 不可达时注入)
#   UV_BIN             构建机 uv 二进制路径 (缺省 PATH 里的 uv)
#
# 依赖: macOS 构建机, uv>=0.9, curl, unzip, git, python3, zip
# 网络: PyPI 必需; kimi-agent-sdk 0.0.6 未发 PyPI, 必须经 vendor wheel 注入
set -euo pipefail

VERSION="${1:?usage: build-dist.sh <version> [--skip-download] [--output <dir>]}"
shift
SKIP_DOWNLOAD=false
OUTPUT_DIR="dist-uv-out"
VENDOR_SDK_WHEEL="${VENDOR_SDK_WHEEL:-}"
UV_VERSION="0.9.5"          # 钉版, 从 PyPI uv wheel 抽 uv.exe
PYTHON_BUILD_TAG="20261110"  # python-build-standalone release tag（原 20251110 为幻觉 tag，仓库不存在——首装即 404 实证修正）
CPYTHON_VER="3.12.16"        # python-build-standalone 内 CPython 版本（随 tag 20261110）
UV_BIN="${UV_BIN:-uv}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-download) SKIP_DOWNLOAD=true; shift ;;
    --output) OUTPUT_DIR="$2"; shift 2 ;;
    --vendor-sdk) VENDOR_SDK_WHEEL="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
BUILD_DIR="$(mktemp -d /tmp/cotyk-dist-uv-XXXXXX)"
DIST_ROOT="${BUILD_DIR}/Bridge"
VENDOR_DIR="${DIST_VENDOR_DIR:-${BUILD_DIR}/vendor}"  # 环境变量可注入预下载（网络受限环境）
mkdir -p "${DIST_ROOT}"/{bin,python,versions/"${VERSION}"/app,config,logs} "${VENDOR_DIR}"

echo "=== COTYK Bridge uv dist builder ==="
echo "  version : ${VERSION}"
echo "  build   : ${BUILD_DIR}"
echo "  output  : ${OUTPUT_DIR}"
echo "  uv      : ${UV_BIN} ($(${UV_BIN} --version 2>/dev/null || echo MISSING))"
echo ""

# ── 1. uv.exe (win amd64) ──────────────────────────────────────────
echo "[1/6] fetching uv ${UV_VERSION} win_amd64 ..."
UV_WHEEL="uv-${UV_VERSION}-py3-none-win_amd64.whl"
if [[ ! -f "${VENDOR_DIR}/${UV_WHEEL}" ]]; then
  if [[ "${SKIP_DOWNLOAD}" == true ]]; then
    echo "  SKIP_DOWNLOAD: place ${UV_WHEEL} in ${VENDOR_DIR}" >&2; exit 1
  fi
  UV_URL=$(curl -sf -m 60 "https://pypi.org/pypi/uv/${UV_VERSION}/json" \
    | python3 -c "import json,sys; d=json.load(sys.stdin); print([f['url'] for f in d['urls'] if 'win_amd64' in f['filename']][0])")
  curl -sfL -m 120 -o "${VENDOR_DIR}/${UV_WHEEL}" "${UV_URL}"
fi
unzip -o -q "${VENDOR_DIR}/${UV_WHEEL}" -d "${VENDOR_DIR}/uv-extract"
# uv.exe 在 wheel 的 <ver>.data/scripts/ 子目录，不在根（原路径从未跑通实证）
UV_EXE=$(find "${VENDOR_DIR}/uv-extract" -name "uv.exe" | head -1)
[[ -n "${UV_EXE}" ]] || { echo "  uv.exe not found in wheel" >&2; exit 1; }
cp "${UV_EXE}" "${DIST_ROOT}/bin/uv.exe"
echo "  -> bin/uv.exe OK"

# ── 2. CPython 3.12 standalone (win amd64) ─────────────────────────
echo "[2/6] fetching CPython ${CPYTHON_VER} win amd64 ..."
PY_TARBALL="cpython-${CPYTHON_VER}+${PYTHON_BUILD_TAG}-x86_64-pc-windows-msvc-install_only.tar.gz"
if [[ ! -f "${VENDOR_DIR}/${PY_TARBALL}" ]]; then
  if [[ "${SKIP_DOWNLOAD}" == true ]]; then
    echo "  SKIP_DOWNLOAD: place ${PY_TARBALL} in ${VENDOR_DIR}" >&2; exit 1
  fi
  PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_BUILD_TAG}/${PY_TARBALL}"
  curl -sfL -m 300 -o "${VENDOR_DIR}/${PY_TARBALL}" "${PY_URL}"
fi
tar xzf "${VENDOR_DIR}/${PY_TARBALL}" -C "${VENDOR_DIR}/"
cp -R "${VENDOR_DIR}/python/"* "${DIST_ROOT}/python/"
echo "  -> python/ OK ($(du -sh "${DIST_ROOT}/python" | cut -f1))"

# ── 3. app 代码 ────────────────────────────────────────────────────
echo "[3/6] copying app code ..."
cp -R "${REPO_ROOT}/bridge" "${DIST_ROOT}/versions/${VERSION}/app/bridge"
find "${DIST_ROOT}/versions/${VERSION}/app" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
cp "${REPO_ROOT}/pyproject.toml" "${DIST_ROOT}/versions/${VERSION}/app/pyproject.toml"
echo "  -> versions/${VERSION}/app/ OK"

# ── 4. uv.lock (锁定依赖; 钉版真源 = 根 pyproject.toml) ───────────
# 根 pyproject 钉版与生产 venv (~/.venvs/kimi-sdk, pydantic 2.12.5 基线) 对齐。
# 原 step4 heredoc 整段钉版是幻觉版本 (fastapi>=0.141.1/starlette>=1.6/
# click>=8.5/idna>=3.19/uvicorn>=0.52.4/websockets>=17.1 的区间端点与根
# pyproject 漂移且高版本号在 PyPI 不存在——lock 必炸实证), 废弃 heredoc,
# 直接复用根 pyproject 作为唯一钉版真源。
echo "[4/6] generating uv.lock ..."
VER_DIR="${DIST_ROOT}/versions/${VERSION}"
cp "${REPO_ROOT}/pyproject.toml" "${VER_DIR}/pyproject.toml"
# 发行包 Python 钉 3.12（打包的 standalone CPython）；根 pyproject >=3.11
# 兼容生产 3.11 venv，dist 收窄到与打包解释器一致
sed -i '' 's/^requires-python = .*/requires-python = ">=3.12,<3.13"/' \
  "${VER_DIR}/pyproject.toml"

# SDK 依赖: kimi-agent-sdk 0.0.6 未发 PyPI (PyPI 最高 0.0.5 且依赖链
# kimi-cli<1.13/kosong<0.43 与生产 kimi-cli 1.45/kosong 0.53 冲突),
# GitHub git 链在构建/目标机均可能不可达——必须经本地 wheel 注入。
# 注入: VENDOR_SDK_WHEEL 显式指定, 或 DIST_VENDOR_DIR 内自动发现。
if [[ -z "${VENDOR_SDK_WHEEL}" && -f "${VENDOR_DIR}/kimi_agent_sdk-0.0.6-py3-none-any.whl" ]]; then
  VENDOR_SDK_WHEEL="${VENDOR_DIR}/kimi_agent_sdk-0.0.6-py3-none-any.whl"
fi
if [[ -z "${VENDOR_SDK_WHEEL}" ]]; then
  echo "  ERROR: kimi-agent-sdk 无可用 PyPI 版本且未提供本地 wheel" >&2
  echo "         请置 VENDOR_SDK_WHEEL=<path> 或将 kimi_agent_sdk-0.0.6-py3-none-any.whl" >&2
  echo "         放入 DIST_VENDOR_DIR (${VENDOR_DIR})" >&2
  exit 1
fi
[[ -f "${VENDOR_SDK_WHEEL}" ]] || { echo "  VENDOR_SDK_WHEEL 不存在: ${VENDOR_SDK_WHEEL}" >&2; exit 1; }
cp "${VENDOR_SDK_WHEEL}" "${VER_DIR}/"
SDK_WHEEL_NAME="$(basename "${VENDOR_SDK_WHEEL}")"
echo "  using vendored SDK wheel: ${SDK_WHEEL_NAME}"

# dist 的 pyproject 只用于 uv lock 解析依赖——bridge 代码在 app/ 子目录,
# [tool.setuptools] packages=["bridge"] 会让 setuptools 尝试构建并因找不到
# 包目录报错 (package directory 'bridge' does not exist 实证)。删除该段并声明
# 非包项目, lock 只取依赖元数据, 不构建。
#
# SDK 依赖用 [tool.uv.sources] 相对路径注入（实证唯一可行方案）:
# - file://绝对路径: lock 烧入构建机 /tmp/... , Windows 侧 sync 必炸;
# - file://./ 或 ./ 相对路径: uv 0.9.5 报 "relative path without a working
#   directory" 拒绝解析;
# - [tool.uv.sources] { path = "./x.whl" }: 相对 project root 解析, lock 记录
#   为 { path = "kimi_agent_sdk-...whl" } 相对路径, Windows 侧 uv sync 在同
#   目录找到 wheel 即可离线/在线安装。
DIST_PYPROJECT="${VER_DIR}/pyproject.toml" SDK_WHEEL_NAME="${SDK_WHEEL_NAME}" \
python3 - <<'PYEOF'
import os, re
path = os.environ["DIST_PYPROJECT"]
wheel_name = os.environ["SDK_WHEEL_NAME"]
text = open(path, encoding="utf-8").read()
# 1. 删除 [tool.setuptools] 整段（避免 dist 目录触发包构建）
text, n = re.subn(r"\n\[tool\.setuptools\]\npackages = \[[^\n]*\]\n", "\n", text)
if n != 1:
    raise SystemExit("[tool.setuptools] block not found in dist pyproject")
# 2. 注入 kimi-agent-sdk 依赖声明（版本由 sources 指向的 wheel 决定）
dep = "    \"kimi-agent-sdk\",\n"
text, n = re.subn(r"(\[project\][^\[]*?dependencies = \[\n)",
                  lambda m: m.group(1) + dep, text, count=1)
if n != 1:
    raise SystemExit("dependencies block not found in dist pyproject")
# 3. 追加 [tool.uv] 非包声明 + [tool.uv.sources] 相对路径
text += ("\n[tool.uv]\npackage = false\n"
         "\n[tool.uv.sources]\n"
         "kimi-agent-sdk = { path = \"./" + wheel_name + "\" }\n")
open(path, "w", encoding="utf-8").write(text)
PYEOF

cd "${VER_DIR}"
# 生成跨平台 lock (macOS 上锁 win amd64)
# uv 0.9.x：lock 默认全域解析（覆盖 win），--python-platform 非 lock 参数（原写法
# 从未跑通实证）；解释器用构建机已有的 3.12（kimi-sdk venv）
"${UV_BIN}" lock --python "${UV_LOCK_PYTHON:-3.12}" 2>&1 | tail -5
echo "  -> uv.lock OK ($(grep -c 'name = ' uv.lock 2>/dev/null || echo '?') packages)"

# ── 5. .venv (win amd64, 离线安装) ────────────────────────────────
echo "[5/6] wheels 缓存策略说明 ..."
# 历史教训（2026-11-29 实证）:
# 1. uv 0.9.x 无 `pip download` 子命令, 原写法被 `|| true` 吞掉导致 wheels/ 为空;
# 2. 改 `pip install --target` 预热 win amd64 wheels 需要 ~2GB 磁盘（kimi_cli 等
#    大包解包）, intel mac 构建机磁盘不足直接 No space left。
# 决策: 发行包不内嵌 wheels/ 缓存。install-bridge.ps1 的 venv 创建走
# `uv sync --locked`（在线, PyPI 可达即可; 锁文件保证版本一致）; ps1 已有
# wheels/ 缺失时跳过 --find-links/--offline 的分支, 无需改动。
# 离线/内网部署场景: 手工在有网机器执行
#   uv pip install --target wheels-target --python-platform x86_64-pc-windows-msvc \
#     --python-version 3.12 -r <(uv export --format requirements-txt --no-hashes)
# 再把 wheels-target 作为 wheels/ 放入 versions/<ver>/ 即可（ps1 检测到 wheels/
# 存在会自动走 --find-links --offline）。此路径不在默认构建内。
echo "  -> 跳过 wheels/ 内嵌 (uv sync --locked 在线安装; 见脚本注释)"

# ── 6. current.json + 打包 ────────────────────────────────────────
echo "[6/6] finalizing ..."
cat > "${DIST_ROOT}/current.json" <<CEOF
{
  "version": "${VERSION}",
  "updated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "python": "${CPYTHON_VER}",
  "uv": "${UV_VERSION}",
  "sdk_source": "vendored-wheel"
}
CEOF

# install.ps1 — Windows 侧安装脚本
cat > "${DIST_ROOT}/install.ps1" <<'PSEOF'
# install.ps1 — COTYK Bridge uv 版安装/升级脚本
# 在 Windows 上执行: powershell -ExecutionPolicy Bypass -File install.ps1
param(
  [string]$BridgeRoot = "$env:LOCALAPPDATA\COTYK\Bridge"
)
$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "=== COTYK Bridge uv installer ==="
Write-Host "  source : $ScriptDir"
Write-Host "  target : $BridgeRoot"

# 复制发行内容到 %LOCALAPPDATA%/COTYK/Bridge/
if ($ScriptDir -ne $BridgeRoot) {
  Write-Host "Copying to $BridgeRoot ..."
  Copy-Item -Recurse -Force "$ScriptDir\*" $BridgeRoot
}

$current = Get-Content "$BridgeRoot\current.json" | ConvertFrom-Json
$verDir = "$BridgeRoot\versions\$($current.version)"
$uvExe = "$BridgeRoot\bin\uv.exe"
$pyExe = "$BridgeRoot\python\python.exe"

# 用 uv 创建锁定 venv
Write-Host "Creating venv for version $($current.version) ..."
Push-Location $verDir
& $uvExe venv --python $pyExe .venv 2>&1 | Write-Host
& $uvExe sync --locked --python .venv\Scripts\python.exe 2>&1 | Write-Host
Pop-Location

Write-Host "=== Install complete ==="
Write-Host "  Bridge root : $BridgeRoot"
Write-Host "  Version     : $($current.version)"
Write-Host "  Python      : $pyExe"
Write-Host "  Venv        : $verDir\.venv\Scripts\python.exe"
Write-Host ""
Write-Host "Start bridge:"
Write-Host "  $verDir\.venv\Scripts\python.exe -m bridge.main"
PSEOF

# 打包 (zip: Windows Expand-Archive 原生支持, install-bridge.ps1 直接消费;
# 附 sha256 sidecar 供安装脚本校验)
mkdir -p "${OUTPUT_DIR}"
ZIPBALL="${OUTPUT_DIR}/cotyk-bridge-uv-${VERSION}-win-amd64.zip"
mkdir -p "$(dirname "${ZIPBALL}")"
ZIPBALL_ABS="$(cd "$(dirname "${ZIPBALL}")" && pwd)/$(basename "${ZIPBALL}")"
rm -f "${ZIPBALL_ABS}" "${ZIPBALL_ABS}.sha256"
# zip 根固定为 Bridge/ 前缀 (install-bridge.ps1 兼容有/无前缀)
(cd "${BUILD_DIR}" && zip -q -r -X "${ZIPBALL_ABS}" Bridge)
( cd "$(dirname "${ZIPBALL_ABS}")" && shasum -a 256 "$(basename "${ZIPBALL_ABS}")" > "$(basename "${ZIPBALL_ABS}").sha256" )
echo ""
echo "=== DONE ==="
echo "  package : ${ZIPBALL} ($(du -sh "${ZIPBALL}" | cut -f1))"
echo "  sha256  : ${ZIPBALL}.sha256"
echo "  layout  :"
find "${DIST_ROOT}" -maxdepth 3 -type f | sed "s|${DIST_ROOT}|  Bridge|" | head -30
echo ""
echo "  GitHub release 上传 ${ZIPBALL} + ${ZIPBALL}.sha256 后, Windows 一键安装:"
echo "    powershell -ExecutionPolicy Bypass -File install-bridge.ps1 -Version ${VERSION}"
echo ""
echo "  手工部署 (无 release):"
echo "    scp ${ZIPBALL} ${ZIPBALL}.sha256 beelink-ts:C:/Users/<user>/"
echo "    ssh beelink-ts 'powershell -ExecutionPolicy Bypass -File install-bridge.ps1 -PackagePath C:\\Users\\<user>\\$(basename "${ZIPBALL}")'"

# 清理
rm -rf "${BUILD_DIR}"
