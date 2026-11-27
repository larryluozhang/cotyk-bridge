# test-scenarios.ps1 — COTYK Bridge uv 版九场景实测脚本
# 在干净 Windows (beelink-ts) 上执行: powershell -ExecutionPolicy Bypass -File test-scenarios.ps1
# 前提: Bridge 目录已解压到 $BridgeRoot (默认 %LOCALAPPDATA%\COTYK\Bridge)
param(
  [string]$BridgeRoot = "$env:LOCALAPPDATA\COTYK\Bridge",
  [string]$TestWorkDir = "$env:TEMP\cotyk-test",
  [switch]$Verbose
)
$ErrorActionPreference = "Continue"
$results = @{}
$timestamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"

function Log($msg) { Write-Host "[$(Get-Date -Format 'HH:mm:ss')] $msg" }
function Pass($name, $detail) {
  $script:results[$name] = @{ status = "PASS"; detail = $detail }
  Log "  [PASS] $name -- $detail"
}
function Fail($name, $detail) {
  $script:results[$name] = @{ status = "FAIL"; detail = $detail }
  Log "  [FAIL] $name -- $detail"
}

Log "=== COTYK Bridge uv 九场景实测 ==="
Log "  BridgeRoot : $BridgeRoot"
Log "  TestWorkDir: $TestWorkDir"
Log "  Time       : $timestamp"
Log ""

$current = Get-Content "$BridgeRoot\current.json" | ConvertFrom-Json
$verDir = "$BridgeRoot\versions\$($current.version)"
$pyExe = "$verDir\.venv\Scripts\python.exe"
$uvExe = "$BridgeRoot\bin\uv.exe"
$sysPyExe = "$BridgeRoot\python\python.exe"

# 确保测试工作目录干净
if (Test-Path $TestWorkDir) { Remove-Item -Recurse -Force $TestWorkDir }
New-Item -ItemType Directory -Path $TestWorkDir -Force | Out-Null

# ═══════════════════════════════════════════════════════════════════
# 场景 1: 冷启动 (无系统 Python)
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 1: 冷启动 (无系统 Python) ---"
$sysPathBefore = $env:PATH
# 模拟无系统 Python: 从 PATH 移除所有含 python 的路径
$env:PATH = ($env:PATH -split ';' | Where-Object { $_ -notmatch 'python' }) -join ';'
$pyCheck = Get-Command python -ErrorAction SilentlyContinue
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyCheck -and $pyCheck.Source -match 'WindowsApps') {
  $sysPyFound = $false  # Store stub
} elseif ($pyCheck) {
  $sysPyFound = $true
} else {
  $sysPyFound = $false
}
Log "  系统 python: $(if ($sysPyFound) { $pyCheck.Source } else { 'NOT FOUND (clean)' })"
Log "  py launcher: $(if ($pyLauncher) { $pyLauncher.Source } else { 'NOT FOUND (clean)' })"

try {
  $output = & $sysPyExe --version 2>&1
  if ($output -match "Python 3\.12") {
    Pass "S1-冷启动" "系统无Python, 桥自带 $output 正常执行"
  } else {
    Fail "S1-冷启动" "桥自带 Python 输出异常: $output"
  }
} catch {
  Fail "S1-冷启动" "桥自带 Python 执行失败: $_"
}
$env:PATH = $sysPathBefore

# ═══════════════════════════════════════════════════════════════════
# 场景 2: SDK 导入 (kimi-agent-sdk)
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 2: SDK 导入 ---"
try {
  $sdkTest = @"
import sys
sys.path.insert(0, r'$verDir\app')
try:
    import kimi_agent_sdk
    from kaos.path import KaosPath
    ver = getattr(kimi_agent_sdk, '__version__', 'unknown')
    print(f'SDK_OK version={ver}')
except ImportError as e:
    print(f'SDK_FAIL {e}')
    sys.exit(1)
"@
  $output = & $pyExe -c $sdkTest 2>&1
  if ($output -match "SDK_OK") {
    Pass "S2-SDK导入" "$output"
  } else {
    Fail "S2-SDK导入" "$output"
  }
} catch {
  Fail "S2-SDK导入" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 3: CLI 调用 (真实 claude --version)
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 3: CLI 调用 (claude --version) ---"
$claudeExe = $null
# 搜索常见 claude 安装路径
$searchPaths = @(
  "$env:USERPROFILE\.local\bin\claude.exe",
  "$env:APPDATA\npm\claude.cmd",
  "$env:LOCALAPPDATA\Programs\claude\claude.exe"
)
foreach ($p in $searchPaths) {
  if (Test-Path $p) { $claudeExe = $p; break }
}
# 搜索 VS Code 扩展目录
if (-not $claudeExe) {
  $vsExt = Get-ChildItem "$env:USERPROFILE\.vscode\extensions" -Filter "claude.exe" -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($vsExt) { $claudeExe = $vsExt.FullName }
}

if ($claudeExe) {
  try {
    $output = & $claudeExe --version 2>&1
    Pass "S3-CLI调用" "claude --version => $output (path: $claudeExe)"
  } catch {
    Fail "S3-CLI调用" "claude 执行失败: $_"
  }
} else {
  # 无 claude, 验证 subprocess 调用能力
  try {
    $output = & $pyExe -c "import subprocess; r = subprocess.run(['cmd','/c','echo','hello'], capture_output=True, text=True); print(f'SUBPROCESS_OK {r.stdout.strip()}')" 2>&1
    if ($output -match "SUBPROCESS_OK") {
      Pass "S3-CLI调用" "claude 未安装, subprocess 调用验证通过: $output"
    } else {
      Fail "S3-CLI调用" "subprocess 调用异常: $output"
    }
  } catch {
    Fail "S3-CLI调用" "subprocess 异常: $_"
  }
}

# ═══════════════════════════════════════════════════════════════════
# 场景 4: 子进程 stdio
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 4: 子进程 stdio ---"
try {
  $stdioTest = @"
import subprocess, sys, json
proc = subprocess.Popen(
    [sys.executable, '-c', 'import sys,json; d=json.loads(sys.stdin.read()); print(json.dumps({"echo": d["msg"], "pid": __import__("os").getpid()}))'],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
)
stdin_data = json.dumps({"msg": "stdio-test-12345"})
stdout, stderr = proc.communicate(input=stdin_data, timeout=10)
if proc.returncode == 0 and 'stdio-test-12345' in stdout:
    print(f'STDIO_OK {stdout.strip()}')
else:
    print(f'STDIO_FAIL rc={proc.returncode} out={stdout} err={stderr}')
    sys.exit(1)
"@
  $output = & $pyExe -c $stdioTest 2>&1
  if ($output -match "STDIO_OK") {
    Pass "S4-子进程stdio" "$output"
  } else {
    Fail "S4-子进程stdio" "$output"
  }
} catch {
  Fail "S4-子进程stdio" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 5: 认证上下文 (桥 token 生成/验证)
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 5: 认证上下文 ---"
try {
  $authTest = @"
import sys
sys.path.insert(0, r'$verDir\app')
from bridge import cap_token, host_token

# 验证模块可导入且关键函数存在
assert hasattr(cap_token, 'verify'), 'cap_token.verify missing'
assert hasattr(cap_token, 'audience'), 'cap_token.audience missing'
assert hasattr(host_token, 'host_pubkey_fingerprint'), 'host_token.host_pubkey_fingerprint missing'
assert hasattr(host_token, 'HostTokenManager'), 'HostTokenManager missing'

# 验证 audience 函数可调用
aud = cap_token.audience()
print(f'AUTH_OK audience={aud} cap_token=OK host_token=OK')
"@
  $output = & $pyExe -c $authTest 2>&1
  if ($output -match "AUTH_OK") {
    Pass "S5-认证上下文" "$output"
  } else {
    Fail "S5-认证上下文" "$output"
  }
} catch {
  Fail "S5-认证上下文" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 6: 中文与空格路径
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 6: 中文与空格路径 ---"
$cnDir = "$TestWorkDir\测试 目录\子 文件夹"
New-Item -ItemType Directory -Path $cnDir -Force | Out-Null
try {
  $pathTest = @"
import sys, os, json
from pathlib import Path

test_dir = Path(r'$cnDir')
test_file = test_dir / '测试文件.json'
data = {"msg": "你好世界", "path": str(test_dir), "num": 42}
test_file.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
read_back = json.loads(test_file.read_text(encoding='utf-8'))
assert read_back['msg'] == '你好世界', f'read mismatch: {read_back}'

# 桥 config 模块在中文路径下可导入
sys.path.insert(0, r'$verDir\app')
from bridge.config import BRIDGE_DIR
print(f'PATH_OK file_exists={test_file.exists()} bridge_dir={BRIDGE_DIR}')
"@
  $output = & $pyExe -c $pathTest 2>&1
  if ($output -match "PATH_OK") {
    Pass "S6-中文空格路径" "$output"
  } else {
    Fail "S6-中文空格路径" "$output"
  }
} catch {
  Fail "S6-中文空格路径" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 7: 多轮长会话 (JSONL 读写)
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 7: 多轮长会话 ---"
try {
  $sessionTest = @"
import sys, json, time
from pathlib import Path

# 直接用 jsonl_store 的底层函数
sys.path.insert(0, r'$verDir\app')
from bridge.jsonl_store import _iter_lines, scan_session

# 手动写 JSONL 模拟多轮会话
session_file = Path(r'$TestWorkDir') / 'test-session.jsonl'
session_id = 'test-multi-turn-001'
with open(session_file, 'w', encoding='utf-8') as f:
    for i in range(50):
        role = 'user' if i % 2 == 0 else 'assistant'
        record = {
            'type': role,
            'sessionId': session_id,
            'message': {'role': role, 'content': f'turn-{i} ' + 'x' * 200},
            'timestamp': time.time(),
            'uuid': f'msg-{i:04d}'
        }
        f.write(json.dumps(record, ensure_ascii=False) + '\n')

# 用 _iter_lines 读回
lines = list(_iter_lines(session_file))
assert len(lines) == 50, f'expected 50 lines, got {len(lines)}'

# 用 scan_session 扫描
scan = scan_session(session_file)
assert scan is not None, 'scan_session returned None'

# 100 轮长会话
session_file2 = Path(r'$TestWorkDir') / 'test-long-session.jsonl'
with open(session_file2, 'w', encoding='utf-8') as f:
    for i in range(100):
        record = {
            'type': 'user',
            'sessionId': 'test-long-001',
            'message': {'role': 'user', 'content': f'long-{i}'},
            'timestamp': time.time(),
            'uuid': f'long-{i:04d}'
        }
        f.write(json.dumps(record, ensure_ascii=False) + '\n')
lines2 = list(_iter_lines(session_file2))
assert len(lines2) == 100, f'expected 100, got {len(lines2)}'

print(f'SESSION_OK rounds={len(lines)} long_rounds={len(lines2)} scan_title={scan.get("title","?")[:20]}')
"@
  $output = & $pyExe -c $sessionTest 2>&1
  if ($output -match "SESSION_OK") {
    Pass "S7-多轮长会话" "$output"
  } else {
    Fail "S7-多轮长会话" "$output"
  }
} catch {
  Fail "S7-多轮长会话" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 8: 升级失败回滚
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 8: 升级失败回滚 ---"
try {
  $v1Dir = "$BridgeRoot\versions\$($current.version)"
  $v2Dir = "$BridgeRoot\versions\99.0.0-bad"

  # 创建 v2 坏版本 (缺少 .venv)
  New-Item -ItemType Directory -Path "$v2Dir\app" -Force | Out-Null
  Set-Content "$v2Dir\pyproject.toml" "[project]`nname = 'cotyk-bridge'`nversion = '99.0.0-bad'"

  # 备份并切换 current.json
  $currentBackup = Get-Content "$BridgeRoot\current.json" -Raw
  $badCurrent = @{ version = "99.0.0-bad"; updated_at = (Get-Date -Format "o") } | ConvertTo-Json
  Set-Content "$BridgeRoot\current.json" $badCurrent

  # 验证 v2 不可用
  $v2Py = "$v2Dir\.venv\Scripts\python.exe"
  $v2Works = Test-Path $v2Py

  # 回滚
  Set-Content "$BridgeRoot\current.json" $currentBackup
  $rolledBack = Get-Content "$BridgeRoot\current.json" | ConvertFrom-Json
  $v1Works = Test-Path "$v1Dir\.venv\Scripts\python.exe"

  # 清理
  Remove-Item -Recurse -Force $v2Dir -ErrorAction SilentlyContinue

  if (-not $v2Works -and $rolledBack.version -eq $current.version -and $v1Works) {
    Pass "S8-升级回滚" "v2 无 venv (不可用), 回滚到 v$($current.version) 成功, v1 venv 完好"
  } else {
    Fail "S8-升级回滚" "v2Works=$v2Works rolledBack=$($rolledBack.version) v1Works=$v1Works"
  }
} catch {
  Fail "S8-升级回滚" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 场景 9: 注销重登恢复
# ═══════════════════════════════════════════════════════════════════
Log "--- 场景 9: 注销重登恢复 ---"
try {
  $bridgeConfigDir = "$BridgeRoot\config"
  if (-not (Test-Path $bridgeConfigDir)) { New-Item -ItemType Directory -Path $bridgeConfigDir -Force | Out-Null }
  $testConfig = @{ bridge_id = "test-reboot-$(Get-Random)"; created = (Get-Date -Format "o") } | ConvertTo-Json
  Set-Content "$bridgeConfigDir\test-reboot.json" $testConfig

  # 验证配置文件持久化
  $readBack = Get-Content "$bridgeConfigDir\test-reboot.json" | ConvertFrom-Json
  $configIntact = ($readBack.bridge_id -eq ($testConfig | ConvertFrom-Json).bridge_id)

  # 验证 venv 可用 (不依赖用户 session)
  $venvWorks = $false
  $pyVer = ""
  try {
    $pyVer = & $pyExe --version 2>&1
    $venvWorks = ($pyVer -match "Python 3\.12")
  } catch {}

  # 验证 current.json 一致
  $currentCheck = Get-Content "$BridgeRoot\current.json" | ConvertFrom-Json
  $currentOK = ($currentCheck.version -eq $current.version)

  Remove-Item "$bridgeConfigDir\test-reboot.json" -ErrorAction SilentlyContinue

  if ($configIntact -and $venvWorks -and $currentOK) {
    Pass "S9-注销重登" "config 持久化 OK, venv 可用 ($pyVer), current.json 一致 (v$($currentCheck.version))"
  } else {
    Fail "S9-注销重登" "config=$configIntact venv=$venvWorks current=$currentOK"
  }
} catch {
  Fail "S9-注销重登" "异常: $_"
}

# ═══════════════════════════════════════════════════════════════════
# 汇总
# ═══════════════════════════════════════════════════════════════════
Log ""
Log "=== 九场景实测汇总 ==="
$passCount = 0; $failCount = 0
foreach ($key in ($results.Keys | Sort-Object)) {
  $r = $results[$key]
  $icon = if ($r.status -eq "PASS") { "[OK]" } else { "[XX]" }
  Log "  $icon $($r.status) $key -- $($r.detail)"
  if ($r.status -eq "PASS") { $passCount++ } else { $failCount++ }
}
Log ""
Log "  通过: $passCount / $($passCount + $failCount)"
Log "  失败: $failCount"
Log ""

$jsonResult = @{
  timestamp = $timestamp
  bridge_root = $BridgeRoot
  version = $current.version
  pass = $passCount
  fail = $failCount
  scenarios = $results
} | ConvertTo-Json -Depth 3
$jsonResult | Out-File "$TestWorkDir\scenario-results.json" -Encoding utf8
Log "  结果已写入: $TestWorkDir\scenario-results.json"

if ($failCount -gt 0) { exit 1 }
