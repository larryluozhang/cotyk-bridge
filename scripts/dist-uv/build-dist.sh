#!/usr/bin/env bash
# build-dist.sh — 构建 COTYK Bridge uv 版 Windows 发行目录
#
# 产物布局（tar.gz 根 = %LOCALAPPDATA%/COTYK/Bridge/）:
#   bin/uv.exe                        uv 包管理器 (win amd64, 从 PyPI uv wheel 抽取)
#   python/cpython-3.12/              独立 CPython 3.12 (python-build-standalone 或 embed)
#   versions/<ver>/app/               桥代码 (cotyk-bridge 包)
#   versions/<ver>/pyproject.toml     钉版依赖声明
#   versions/<ver>/uv.lock            全量锁定 (含 kimi-agent-sdk git 链)
#   versions/<ver>/.venv/             锁定 venv (Scripts/python.exe)
#   current.json                      {"version":"<ver>","updated_at":"..."}
#   config/                           运行时配置 (空模板)
#   logs/                             日志目录 (空)
#
# 用法:
#   ./scripts/dist-uv/build-dist.sh <version> [--skip-download] [--output <dir>]
#
# 依赖: macOS 构建机, uv>=0.5, curl, unzip, git
# 网络: 需访问 PyPI + GitHub (SDK git 链); GitHub 不可达时走 --vendor-sdk 本地 wheel
set -euo pipefail

VERSION="${1:?usage: build-dist.sh <version> [--skip-download] [--output <dir>]}"
shift
SKIP_DOWNLOAD=false
OUTPUT_DIR="dist-uv-out"
VENDOR_SDK_WHEEL=""
UV_VERSION="0.9.5"          # 钉版, 从 PyPI uv wheel 抽 uv.exe
PYTHON_BUILD_TAG="20261110"  # python-build-standalone release tag（原 20251110 为幻觉 tag，仓库不存在——首装即 404 实证修正）
CPYTHON_VER="3.12.16"        # python-build-standalone 内 CPython 版本（随 tag 20261110）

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
cp "${REPO_ROOT}/pyproject.toml" "${DIST_ROOT}/versions/${VERSION}/app/pyproject.toml"
echo "  -> versions/${VERSION}/app/ OK"

# ── 4. uv.lock (锁定依赖含 kimi-agent-sdk 链) ─────────────────────
echo "[4/6] generating uv.lock ..."
cat > "${DIST_ROOT}/versions/${VERSION}/pyproject.toml" <<PYEOF
[project]
name = "cotyk-bridge"
version = "${VERSION}"
description = "COTYK Host Execution Service"
requires-python = ">=3.12,<3.13"
dependencies = [
    "fastapi>=0.141.1,<0.142",
    "starlette>=1.6.0,<1.7",
    "pydantic>=2.13.5,<2.14",
    "pydantic-core>=2.46.5,<2.47",
    "anyio>=4.15.1,<4.16",
    "click>=8.5.0,<8.6",
    "idna>=3.19,<3.20",
    "typing-inspection>=0.4.4,<0.4.5",
    "uvicorn>=0.52.4,<0.53",
    "websockets>=17.1,<17.2",
    "python-multipart>=0.0.32,<0.0.33",
    "pynacl>=1.5",
    "tomli-w>=1.0",
    "kimi-agent-sdk @ git+https://github.com/MoonshotAI/kimi-agent-sdk.git@ed4be6be5280d02191da88bbafb3f828dcd33d72#subdirectory=python",
]

[tool.setuptools]
packages = ["bridge", "bridge.provider"]
PYEOF

if [[ -n "${VENDOR_SDK_WHEEL}" ]]; then
  # GitHub 不可达时: 用本地 SDK wheel 替换 git 依赖
  SDK_WHEEL_NAME="$(basename "${VENDOR_SDK_WHEEL}")"
  cp "${VENDOR_SDK_WHEEL}" "${DIST_ROOT}/versions/${VERSION}/"
  sed -i '' "s|\"kimi-agent-sdk @ git+.*\"|\"kimi-agent-sdk @ file://./${SDK_WHEEL_NAME}\"|" \
    "${DIST_ROOT}/versions/${VERSION}/pyproject.toml"
  echo "  using vendored SDK wheel: ${SDK_WHEEL_NAME}"
fi

cd "${DIST_ROOT}/versions/${VERSION}"
# 生成跨平台 lock (macOS 上锁 win amd64)
# uv 0.9.x：lock 默认全域解析（覆盖 win），--python-platform 非 lock 参数（原写法
# 从未跑通实证）；解释器用构建机已有的 3.12（kimi-sdk venv）
uv lock --python "${UV_LOCK_PYTHON:-3.12}" 2>&1 | tail -5
echo "  -> uv.lock OK ($(grep -c 'name = ' uv.lock 2>/dev/null || echo '?') packages)"

# ── 5. .venv (win amd64, 离线安装) ────────────────────────────────
echo "[5/6] building .venv for win amd64 ..."
# 下载 win amd64 wheels
mkdir -p "${BUILD_DIR}/wheels"
uv pip download \
  --python-platform x86_64-pc-windows-msvc \
  --python-version 3.12 \
  --dest "${BUILD_DIR}/wheels" \
  -r <(uv export --format requirements-txt --no-hashes 2>/dev/null) 2>&1 | tail -3 || true

# 创建 venv (用构建机的 uv, 但指向目标 python)
# 注意: venv 内的 python.exe 是 Windows 二进制, 在 macOS 上无法执行
# 因此 .venv 在 Windows 侧首次启动时由 install.ps1 用 uv sync 重建
# 这里只准备 wheels 缓存
cp -R "${BUILD_DIR}/wheels" "${DIST_ROOT}/versions/${VERSION}/wheels" 2>/dev/null || true
echo "  -> wheels cached ($(ls "${BUILD_DIR}/wheels" 2>/dev/null | wc -l | tr -d ' ') files)"

# ── 6. current.json + 打包 ────────────────────────────────────────
echo "[6/6] finalizing ..."
cat > "${DIST_ROOT}/current.json" <<CEOF
{
  "version": "${VERSION}",
  "updated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "python": "${CPYTHON_VER}",
  "uv": "${UV_VERSION}",
  "sdk_source": "$( [[ -n "${VENDOR_SDK_WHEEL}" ]] && echo 'vendored-wheel' || echo 'github-git' )"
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
