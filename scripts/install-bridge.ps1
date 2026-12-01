# install-bridge.ps1 — COTYK Bridge Windows 一键安装
#
# 用法（普通用户 PowerShell，一条命令）:
#   powershell -ExecutionPolicy Bypass -File install-bridge.ps1
# 或从 GitHub 直接拉取执行:
#   irm https://raw.githubusercontent.com/larryluozhang/cotyk-bridge/main/scripts/install-bridge.ps1 | iex
#
# 流程: 检测 OS/架构 → 下载签名发行包(GitHub release, 含 uv+python+锁定依赖)
#   → 校验 sha256 → 装到 %LOCALAPPDATA%/COTYK/Bridge → 用户级自启动
#   (Startup 文件夹 vbs 静默方案) → 一次 UAC 添加精确防火墙规则
#   (TCP/指定端口/Tailscale 网段) → 启动桥 → 连通性自检 → 引导配对
#
# 幂等: 重复执行安全 — 已下载的包跳过下载, 已装的版本跳过解压,
#   自启/防火墙规则先删后建, 桥已在运行则先停后启。
[CmdletBinding()]
param(
  [string]$Version = "",                       # 缺省取 GitHub 最新 release
  [string]$BridgeRoot = "$env:LOCALAPPDATA\COTYK\Bridge",
  [int]$Port = 9100,
  [string]$PackagePath = "",                   # 本地包路径 (跳过下载, 离线/测试用)
  [string]$ReleaseBaseUrl = "",                # 自定义 release 下载基地址 (镜像/内网)
  [switch]$SkipFirewall,                       # 显式跳过防火墙步骤
  [switch]$NoStart,                            # 只装不启动 (调试)
  # ── 服务端代装注册参数 (bridge_admin.py build_remote_install_command 契约) ──
  [string]$BridgeId = "",                      # 服务端签发的桥 ID
  [string]$Cli = "",                           # claude|codex|kimi (kimi 时切数据目录/端口/后端)
  [string]$Endpoint = "",                      # 桥对外地址 (http://<ip>:<port>)
  [string]$InstallToken = "",                  # 一次性安装 token (X-Install-Token 头)
  [string]$Registry = "",                      # 注册表基地址 (http://host:9400)
  [string]$Realm = "",                         # realm ID
  # ── 账本接线 (pool-ledger 能力上报/模型池缓存) ─────────────────────
  [string]$LedgerUrl = "",                     # 账本地址 (http://host:9300); 缺省留占位注释
  [string]$LedgerRoute = ""                    # 桥在账本 bridge_registry 的路由名, 格式 host:backend
)
$ErrorActionPreference = "Stop"
# 目标机"系统代理启用但代理进程未运行"是国内家庭机常见态（X1 7890 实证）：
# uv/reqwest 会走注册表代理 → 10061 全灭。安装全程直连 + PyPI 走清华镜像
# （可用 UV_DEFAULT_INDEX 环境变量覆盖）。
$env:HTTP_PROXY = $null; $env:HTTPS_PROXY = $null; $env:ALL_PROXY = $null
$env:NO_PROXY = "*"
if (-not $env:UV_DEFAULT_INDEX) { $env:UV_DEFAULT_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple" }
$ProgressPreference = "SilentlyContinue"   # IWR 进度条拖慢大文件下载
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = "larryluozhang/cotyk-bridge"
$DataDir = "$env:USERPROFILE\.claude-bridge"          # 与 bash 版一致 (CLAUDE_BRIDGE_DIR 默认值)

# ── CLI 车道差异化 (kimi 灰度: 独立数据目录 + 默认端口 9102) ──────────
# 舰队惯例: claude=9100 / codex=9101 / kimi=9102; 数据目录经 CLAUDE_BRIDGE_DIR
# 注入桥进程 (config.py 读取), kimi 车道用 ~/.kimi-bridge 与 codex ~/.codex-bridge
# 先例一致 (MIG-ISO-1R)。-Port 显式传入时优先。
$BridgeBackend = "claude"
if ($Cli) {
  switch ($Cli.ToLower()) {
    "kimi" {
      $BridgeBackend = "kimi"
      $DataDir = "$env:USERPROFILE\.kimi-bridge"
      if (-not $PSBoundParameters.ContainsKey("Port")) { $Port = 9102 }
    }
    "codex" {
      $BridgeBackend = "codex"
      $DataDir = "$env:USERPROFILE\.codex-bridge"
      if (-not $PSBoundParameters.ContainsKey("Port")) { $Port = 9101 }
    }
    "claude" { $BridgeBackend = "claude" }
    default { Fail "未知 -Cli: $Cli (允许 claude/codex/kimi)" }
  }
}
$LogDir = "$BridgeRoot\logs"
$TailscaleCidr = "100.64.0.0/10"                      # CGNAT 段, Tailscale 专用
$FwRuleName = "COTYK Bridge (TCP $Port)"
$tailscaleIp = $null
$StartupDir = [Environment]::GetFolderPath("Startup")
$VbsPath = Join-Path $StartupDir "cotyk-bridge.vbs"
$StopFlag = "$DataDir\.stop-requested"                # vbs 守护循环的停止旗标

function Log([string]$msg) { Write-Host "[install] $msg" }
function Warn([string]$msg) { Write-Host "[install] WARN: $msg" -ForegroundColor Yellow }
function Fail([string]$msg) { Write-Host "[install] ERROR: $msg" -ForegroundColor Red; exit 1 }

# ── 0. 检测 OS / 架构 ────────────────────────────────────────────────
Log "=== COTYK Bridge Windows installer ==="
$isWin = ($PSVersionTable.PSVersion.Major -le 5) -or $IsWindows
if (-not $isWin) { Fail "仅支持 Windows (当前: $($PSVersionTable.OS))" }
$arch = $env:PROCESSOR_ARCHITECTURE
if ($arch -ne "AMD64") { Fail "仅支持 x64 (当前: $arch); ARM64 请用 x64 模拟或等待 arm64 发行包" }
Log "OS: Windows $([Environment]::OSVersion.Version) / $arch"

# ── 1. 解析版本与下载地址 ────────────────────────────────────────────
if (-not $Version -and $PackagePath) {
  # 从包文件名推断版本: cotyk-bridge-uv-<ver>-win-amd64.zip
  if ((Split-Path $PackagePath -Leaf) -match 'cotyk-bridge-uv-(.+)-win-amd64\.zip') {
    $Version = $Matches[1]
  }
}
if (-not $Version) {
  try {
    $rel = (curl.exe -s -m 30 "https://api.github.com/repos/$Repo/releases/latest" | ConvertFrom-Json)
    $Version = $rel.tag_name -replace '^v', ''
  } catch {
    Fail "无法获取最新版本 (GitHub API 不可达): $_`n  请用 -Version <ver> 显式指定, 或 -PackagePath 指向本地包"
  }
}
$pkgName = "cotyk-bridge-uv-$Version-win-amd64.zip"
if (-not $ReleaseBaseUrl) {
  $ReleaseBaseUrl = "https://github.com/$Repo/releases/download/v$Version"
}
Log "版本: $Version  包: $pkgName"

# ── 2. 下载 + 校验 sha256 (幂等: 已有且校验通过则跳过) ──────────────
$workDir = Join-Path $env:TEMP "cotyk-bridge-install"
New-Item -ItemType Directory -Path $workDir -Force | Out-Null
$zipPath = Join-Path $workDir $pkgName
$shaPath = "$zipPath.sha256"

if ($PackagePath) {
  if (-not (Test-Path $PackagePath)) { Fail "本地包不存在: $PackagePath" }
  Copy-Item -Force $PackagePath $zipPath
  $localSha = "$PackagePath.sha256"
  if (Test-Path $localSha) {
    Copy-Item -Force $localSha $shaPath
  } else {
    # 无 sidecar: 尝试从 release 基地址补拉; 拉不到则拒绝安装 (sha256 校验不可跳过)
    try {
      curl.exe -s -m 30 -o $shaPath "$ReleaseBaseUrl/$pkgName.sha256"; if ($LASTEXITCODE -ne 0) { throw "sha256 下载失败(curl $LASTEXITCODE)" }
    } catch {
      Fail "本地包缺少 .sha256 校验文件且无法从 $ReleaseBaseUrl 补拉。`n  请将 $pkgName.sha256 放到包同目录, 或确认包来源可信后重跑"
    }
  }
  Log "使用本地包: $PackagePath"
} elseif ((Test-Path $zipPath) -and (Test-Path $shaPath)) {
  Log "发现已下载的包, 跳过下载 (删除 $zipPath 可强制重下)"
} else {
  Log "下载 $ReleaseBaseUrl/$pkgName ..."
  try {
    curl.exe -s -m 600 -o $zipPath "$ReleaseBaseUrl/$pkgName"; if ($LASTEXITCODE -ne 0) { throw "发行包下载失败(curl $LASTEXITCODE)" }
    curl.exe -s -m 60 -o $shaPath "$ReleaseBaseUrl/$pkgName.sha256"; if ($LASTEXITCODE -ne 0) { throw "sha256 下载失败(curl $LASTEXITCODE)" }
  } catch {
    Fail "下载失败: $_`n  GitHub 不可达时: 手工下载 $pkgName 与 .sha256 后用 -PackagePath 指定"
  }
}

$expected = ((Get-Content $shaPath -Raw) -split '\s+' | Where-Object { $_ } | Select-Object -First 1).ToLower()
if ($expected -notmatch '^[0-9a-f]{64}$') { Fail "sha256 文件格式异常: $shaPath" }
$actual = (Get-FileHash -Algorithm SHA256 $zipPath).Hash.ToLower()
if ($actual -ne $expected) {
  Remove-Item -Force $zipPath -ErrorAction SilentlyContinue
  Fail "sha256 校验失败!`n  期望: $expected`n  实际: $actual`n  包已删除, 请重新执行安装"
}
Log "sha256 校验通过: $($actual.Substring(0,16))..."

# ── 3. 解压安装到 %LOCALAPPDATA%/COTYK/Bridge (幂等) ────────────────
$currentFile = "$BridgeRoot\current.json"
$alreadyInstalled = $false
if (Test-Path $currentFile) {
  try {
    $cur = Get-Content $currentFile -Raw | ConvertFrom-Json
    if ($cur.version -eq $Version -and (Test-Path "$BridgeRoot\versions\$Version\.venv\Scripts\python.exe")) {
      $alreadyInstalled = $true
    }
  } catch {}
}
if ($alreadyInstalled) {
  Log "版本 $Version 已安装且 venv 完好, 跳过解压"
} else {
  Log "解压到 $BridgeRoot ..."
  $extractTmp = Join-Path $workDir "extract-$Version"
  if (Test-Path $extractTmp) { Remove-Item -Recurse -Force $extractTmp }
  Expand-Archive -Path $zipPath -DestinationPath $extractTmp -Force
  # 包根可能是 Bridge/ 或直接是内容
  $pkgRoot = $extractTmp
  if (Test-Path "$extractTmp\Bridge") { $pkgRoot = "$extractTmp\Bridge" }
  New-Item -ItemType Directory -Path $BridgeRoot -Force | Out-Null
  foreach ($item in Get-ChildItem $pkgRoot) {
    $dst = Join-Path $BridgeRoot $item.Name
    if ($item.Name -eq "versions") {
      # 版本目录合并而非覆盖: 保留旧版本供回滚
      New-Item -ItemType Directory -Path $dst -Force | Out-Null
      foreach ($v in Get-ChildItem $item.FullName) {
        $vdst = Join-Path $dst $v.Name
        if (Test-Path $vdst) { Remove-Item -Recurse -Force $vdst }
        Copy-Item -Recurse -Force $v.FullName $vdst
      }
    } elseif ($item.Name -in @("config", "logs")) {
      New-Item -ItemType Directory -Path $dst -Force | Out-Null   # 不覆盖运行时配置/日志
    } elseif ($item.PSIsContainer) {
      # 目录: 先删后建再复制内容, 避免 Copy-Item 目录到已存在目录产生嵌套
      # (bin\bin / python\python 实证 bug——目标已存在时 Copy-Item -Recurse 把源
      # 目录作为子目录拷入而非合并内容)
      if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
      Copy-Item -Recurse -Force $item.FullName $dst
    } else {
      Copy-Item -Recurse -Force $item.FullName $dst
    }
  }
  # 原子更新 current.json (写临时文件 + 替换)
  $newCurrent = Get-Content "$pkgRoot\current.json" -Raw
  $tmpCurrent = "$currentFile.tmp"
  Set-Content -Path $tmpCurrent -Value $newCurrent -NoNewline
  if (Test-Path $currentFile) {
    Copy-Item -Force $currentFile "$BridgeRoot\current.json.bak"
  }
  Move-Item -Force $tmpCurrent $currentFile
  Remove-Item -Recurse -Force $extractTmp -ErrorAction SilentlyContinue
}

$current = Get-Content $currentFile -Raw | ConvertFrom-Json
$verDir = "$BridgeRoot\versions\$($current.version)"
$uvExe = "$BridgeRoot\bin\uv.exe"
$pyExe = "$BridgeRoot\python\python.exe"
$venvPy = "$verDir\.venv\Scripts\python.exe"
if (-not (Test-Path $uvExe)) { Fail "发行包缺少 bin\uv.exe" }
if (-not (Test-Path $pyExe)) { Fail "发行包缺少 python\python.exe" }

# ── 4. 创建锁定 venv (幂等: 已存在且可导入 bridge 则跳过) ───────────
$venvOk = $false
if (Test-Path $venvPy) {
  # 确保 .pth 存在 (旧版安装可能缺); 再验证 import
  $sitePackages = (& $venvPy -c "import sysconfig; print(sysconfig.get_paths()['purelib'])" 2>$null)
  if ($sitePackages) {
    $pthFile = Join-Path $sitePackages.Trim() "cotyk-bridge-app.pth"
    if (-not (Test-Path $pthFile)) {
      Set-Content -Path $pthFile -Value "$verDir\app" -Encoding ascii
    }
  }
  & $venvPy -c "import bridge" 2>$null
  if ($LASTEXITCODE -eq 0) { $venvOk = $true }
}
if ($venvOk) {
  Log "venv 已就绪, 跳过重建"
} else {
  # 不带 --locked：发行包 pyproject 与 lock 存在已知漂移（step4 heredoc 遗留），
  # 锁更新在目标机完成（X1 实证 --locked 必炸）
  Log "创建 venv (uv sync) ..."
  Push-Location $verDir
  try {
    & $uvExe venv --python $pyExe .venv
    if ($LASTEXITCODE -ne 0) { Fail "uv venv 失败 (exit $LASTEXITCODE)" }
    # wheels/ 缓存存在时离线安装; 否则回退在线 (PyPI 可达即可)
    $syncArgs = @("sync")
    if (Test-Path "$verDir\wheels") { $syncArgs += @("--find-links", "$verDir\wheels", "--offline") }
    & $uvExe @syncArgs
    if ($LASTEXITCODE -ne 0) {
      if (Test-Path "$verDir\wheels") {
        Warn "离线 sync 失败, 回退在线模式 ..."
        & $uvExe sync 
        if ($LASTEXITCODE -ne 0) { Fail "uv sync 失败 (exit $LASTEXITCODE)" }
      } else {
        Fail "uv sync 失败 (exit $LASTEXITCODE); 检查 PyPI 可达性"
      }
    }
  } finally { Pop-Location }
  # bridge 代码不随 uv sync 安装 (dist pyproject 声明 package=false, 只锁依赖);
  # 写 .pth 把 app/ 加进 venv site-packages 搜索路径, import bridge 即命中
  # versions/<ver>/app/bridge。
  $sitePackages = (& $venvPy -c "import sysconfig; print(sysconfig.get_paths()['purelib'])").Trim()
  Set-Content -Path (Join-Path $sitePackages "cotyk-bridge-app.pth") -Value "$verDir\app" -Encoding ascii
  & $venvPy -c "import bridge; print('bridge import OK', bridge.__version__)"
  if ($LASTEXITCODE -ne 0) { Fail "venv 验证失败: import bridge 不通过" }
}

# ── 5. 数据目录与 token (与 bash 版一致: ~/.claude-bridge) ──────────
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
$tokenFile = "$DataDir\token"
if (-not (Test-Path $tokenFile)) {
  # 与桥侧 secrets.token_urlsafe(24) 等价: 24 随机字节 → urlsafe base64 (32 字符)
  $bytes = New-Object byte[] 24
  $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
  $rng.GetBytes($bytes)
  $rng.Dispose()
  $token = [Convert]::ToBase64String($bytes).Replace('+', '-').Replace('/', '_').TrimEnd('=')
  Set-Content -Path $tokenFile -Value $token -NoNewline -Encoding ascii
  Log "已生成桥 token: $tokenFile"
}
$bridgeToken = (Get-Content $tokenFile -Raw).Trim()

# ── 6. 用户级自启动 (Startup 文件夹 vbs 静默方案, X1 已验证) ────────
# vbs 内嵌守护循环: 桥退出后 5s 自动拉起; 检测到 .stop-requested 旗标则退出
# (供 uninstall 干净停止, 避免杀进程后被守护循环复活)
# 桥 host 白名单（extra_hosts）：缺省只认 loopback——经 tailscale IP 访问时
# 建会话 403 "host not allowed"（beelink 实测）。写入本机 tailscale IPv4 + loopback。
$tsIp = $null
try { $tsIp = (& tailscale ip -4 2>$null | Select-Object -First 1) } catch {}
$extraHosts = @("localhost", "127.0.0.1")
if ($tsIp) { $extraHosts = @($tsIp.Trim()) + $extraHosts }
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
$cfgJson = @{ extra_hosts = $extraHosts } | ConvertTo-Json -Compress
Set-Content -Path (Join-Path $DataDir "config.json") -Value $cfgJson -Encoding ascii
Log "host 白名单: $($extraHosts -join ', ')"

Log "配置用户级自启动: $VbsPath"
$q = [char]34   # 双引号, 避免 here-string 转义歧义
# 启动命令落 start-bridge.cmd 文件（X1/beelink 手工部署验证过的形态）——
# 原方案把 set&&set&&python 全串进 cmd /c 引号嵌套，cmd 解析歧义致桥从未
# 被 vbs 拉起（X1 装机 healthz 超时实证）；cmd 文件形态零引号歧义。
$cmdFile = Join-Path "$BridgeRoot\bin" "start-bridge.cmd"
# 账本接线（pool-ledger）：缺 COTYK_LEDGER_URL 时桥静默不启动模型池缓存/
# 能力上报后台线程（永不上报 declared 模型清单）。安装时传入 -LedgerUrl
# 则写入服务环境；未提供则留占位注释，补装后编辑本 cmd 取消注释即可。
$cmdLines = @(
  "@echo off",
  "set BRIDGE_BACKEND=$BridgeBackend",
  "set CLAUDE_BRIDGE_DIR=$DataDir"
)
if ($LedgerUrl) {
  $cmdLines += "set COTYK_LEDGER_URL=$LedgerUrl"
  if ($LedgerRoute) { $cmdLines += "set COTYK_LEDGER_BRIDGE_ROUTE=$LedgerRoute" }
  Log "账本接线: COTYK_LEDGER_URL=$LedgerUrl$(if ($LedgerRoute) { " route=$LedgerRoute" })"
} else {
  $cmdLines += @(
    "rem set COTYK_LEDGER_URL=http://ledger-host:9300",
    "rem set COTYK_LEDGER_BRIDGE_ROUTE=host:backend"
  )
  Warn "未提供 -LedgerUrl：账本能力上报未接线（桥可正常运行，但 declared 模型清单不上报）"
}
$cmdLines += @(
  "cd /d $verDir",
  "`"$venvPy`" -m uvicorn bridge.main:app --host 0.0.0.0 --port $Port >> `"$LogDir\bridge.log`" 2>&1"
)
New-Item -ItemType Directory -Force -Path "$BridgeRoot\bin" | Out-Null
Set-Content -Path $cmdFile -Value $cmdLines -Encoding ascii
$vbsLines = @(
  "' COTYK Bridge autostart (generated by install-bridge.ps1)",
  "Dim shell, fso",
  "Set shell = CreateObject($($q)WScript.Shell$($q))",
  "Set fso = CreateObject($($q)Scripting.FileSystemObject$($q))",
  "Do",
  "  If fso.FileExists($($q)$StopFlag$($q)) Then Exit Do",
  "  shell.Run $($q)cmd /c $($q)$($q)$cmdFile$($q)$($q)$($q), 0, True",
  "  WScript.Sleep 5000",
  "Loop"
)
$vbsContent = $vbsLines -join "`r`n"
Set-Content -Path $VbsPath -Value $vbsContent -Encoding ascii
if (Test-Path $StopFlag) { Remove-Item -Force $StopFlag }   # 清掉上次卸载遗留的停止旗标

# ── 7. 防火墙规则 (一次 UAC; 无管理员则跳过并明确提示) ──────────────
$fwDone = $false
if ($SkipFirewall) {
  Log "按 -SkipFirewall 跳过防火墙配置"
} else {
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  $fwExists = $false
  try {
    $fwExists = [bool](Get-NetFirewallRule -DisplayName $FwRuleName -ErrorAction SilentlyContinue)
  } catch {}
  if ($fwExists) {
    Log "防火墙规则已存在: $FwRuleName (幂等跳过)"
    $fwDone = $true
  } elseif ($isAdmin) {
    New-NetFirewallRule -DisplayName $FwRuleName -Direction Inbound -Action Allow `
      -Protocol TCP -LocalPort $Port -RemoteAddress $TailscaleCidr `
      -Description "COTYK Bridge: allow TCP $Port from Tailscale ($TailscaleCidr) only" | Out-Null
    Log "防火墙规则已添加: $FwRuleName (TCP $Port, 仅 $TailscaleCidr)"
    $fwDone = $true
  } else {
    Log "当前非管理员, 尝试一次 UAC 提权添加防火墙规则 ..."
    $fwCmd = "New-NetFirewallRule -DisplayName '$FwRuleName' -Direction Inbound -Action Allow " +
      "-Protocol TCP -LocalPort $Port -RemoteAddress $TailscaleCidr " +
      "-Description 'COTYK Bridge: allow TCP $Port from Tailscale only'"
    try {
      $proc = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden `
        -ArgumentList "-NoProfile","-ExecutionPolicy","Bypass","-Command",$fwCmd
      if ($proc.ExitCode -eq 0) {
        Log "防火墙规则已添加 (UAC): $FwRuleName"
        $fwDone = $true
      } else {
        Warn "防火墙规则添加失败 (exit $($proc.ExitCode))"
      }
    } catch {
      Warn "UAC 被取消或提权失败: $_"
    }
  }
  if (-not $fwDone) {
    Warn "已跳过防火墙配置 — 远程 (Tailscale) 访问不可达, 但 localhost 使用不受影响。"
    Warn "后续如需远程访问, 以管理员身份执行:"
    Warn "  New-NetFirewallRule -DisplayName '$FwRuleName' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $Port -RemoteAddress $TailscaleCidr"
  }
}

# ── 8. 启动桥 (幂等: 已在运行则先停) ─────────────────────────────────
function Test-BridgeUp {
  try {
    $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/v1/healthz" -TimeoutSec 3
    return [bool]$r.ok
  } catch { return $false }
}

if ($NoStart) {
  Log "按 -NoStart 跳过启动"
} else {
  if (Test-BridgeUp) {
    Log "桥已在运行, 重启以加载当前版本 ..."
    # 先落停止旗标让 vbs 守护循环退出, 再杀桥进程, 等端口释放后清旗标重启
    Set-Content -Path $StopFlag -Value "stop" -Encoding ascii
    Get-CimInstance Win32_Process -Filter "Name='wscript.exe'" -ErrorAction SilentlyContinue |
      Where-Object { $_.CommandLine -and $_.CommandLine.Contains('cotyk-bridge.vbs') } |
      ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
      Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($BridgeRoot, [StringComparison]::OrdinalIgnoreCase) } |
      ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    for ($i = 0; $i -lt 10; $i++) {
      Start-Sleep -Seconds 1
      if (-not (Test-BridgeUp)) { break }
    }
    Remove-Item -Force $StopFlag -ErrorAction SilentlyContinue
  }
  Log "启动桥 ..."
  Start-Process -FilePath "wscript.exe" -ArgumentList "`"$VbsPath`"" -WindowStyle Hidden

  # ── 9. 连通性自检 ──────────────────────────────────────────────────
  Log "连通性自检 (最长 60s) ..."
  $up = $false
  for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 2
    if (Test-BridgeUp) { $up = $true; break }
  }
  if (-not $up) {
    Fail "桥启动超时; 日志: $LogDir\bridge.log"
  }
  $ver = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/v1/version" -TimeoutSec 5 `
    -Headers @{ Authorization = "Bearer $bridgeToken" }
  $tailscaleIp = $null
  try {
    $tailscaleIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
      Where-Object { $_.IPAddress -like "100.*" } | Select-Object -First 1).IPAddress
  } catch {}
  Log ""
  Log "=== 自检 OK ==="
  Log "  healthz   : http://127.0.0.1:$Port/api/v1/healthz -> ok"
  Log "  version   : $($ver.data.version) (bridge_id: $($ver.data.bridge_id))"
  if ($tailscaleIp) { Log "  tailscale : http://${tailscaleIp}:$Port $(if ($fwDone) {'(防火墙已放行)'} else {'(防火墙未配置, 远程不可达)'})" }
}

# ── 9.5 服务端代装注册回调 ──────────────────────────────────────────
# 契约核查 (2026-11-29): 服务端 task-ledger bridge_admin.py 的 Windows 代装命令
# 只传 -BridgeId/-Cli/-Endpoint/-InstallToken/-SkipFirewall (不传 -Registry/-Realm),
# 真正的上线判定是服务端轮询注册表 GET /api/v1/realms/{realm}/bridges 心跳
# (_default_online_check); 注册表写路径 POST /api/v1/bridges/register 需桥
# Ed25519 私钥签名 (register_signing_bytes), 桥首启时自生成密钥并自注册,
# ps1 无法也不应代签。ledger 侧不存在 /api/v1/admin/bridge-register 端点。
# 因此 ps1 回调 = 写本地注册文件 (含注册表回调所需全部字段) + 明确提示;
# 若调用方显式传了 -Registry/-Realm/-InstallToken, 额外尝试 POST 注册表回调
# (端点不存在/不可达时降级为本地文件 + 提示, 不阻断安装)。
$registrationFile = "$env:USERPROFILE\.cotyk-bridge-registration.json"
$needRegister = ($BridgeId -or $Cli -or $Endpoint -or $InstallToken -or $Registry -or $Realm)
if ($needRegister) {
  # 桥首启后自生成 Ed25519 身份密钥; 公钥指纹供注册表配对
  $bridgePubKey = ""
  $bridgeKeyFile = "$DataDir\bridge_ed25519.json"
  if (Test-Path $bridgeKeyFile) {
    try {
      $bridgePubKey = (Get-Content $bridgeKeyFile -Raw | ConvertFrom-Json).public_key
    } catch {}
  }
  $registration = [ordered]@{
    bridge_id     = $BridgeId
    cli           = $Cli
    backend       = $BridgeBackend
    endpoint      = $Endpoint
    port          = $Port
    data_dir      = $DataDir
    token_file    = $tokenFile
    bridge_pubkey = $bridgePubKey
    registry      = $Registry
    realm         = $Realm
    registered_at = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    install_token_present = [bool]$InstallToken   # 不落 token 明文 (铁律)
  }
  ($registration | ConvertTo-Json -Depth 4) | Set-Content -Path $registrationFile -Encoding utf8
  Log "注册信息已写本地文件: $registrationFile"

  $callbackDone = $false
  if ($Registry -and $Realm -and $BridgeId) {
    $cbUrl = $Registry.TrimEnd('/') + "/api/v1/admin/bridge-register"
    $cbBody = @{
      bridge_id = $BridgeId; cli = $Cli; endpoint = $Endpoint; realm = $Realm
    } | ConvertTo-Json
    $cbHeaders = @{}
    if ($InstallToken) { $cbHeaders["X-Install-Token"] = $InstallToken }
    try {
      # 回调走 curl.exe（同理绕目标机死代理）；X-Install-Token 经头传
      $cbArgs = @('-s','-m','15','-X','POST','-H','Content-Type: application/json')
      foreach ($k in $cbHeaders.Keys) { $cbArgs += @('-H', "$k`: $($cbHeaders[$k])") }
      $cbArgs += @('-d', $cbBody, $cbUrl)
      $cbOut = & curl.exe @cbArgs
      if ($LASTEXITCODE -ne 0) { throw "registry callback curl failed ($LASTEXITCODE)" }
      Log "注册表回调成功: $cbUrl"
      $callbackDone = $true
    } catch {
      Warn "注册表回调失败 ($cbUrl): $($_.Exception.Message)"
      Warn "已降级为本地注册文件; 桥首启后会经 Ed25519 签名自注册到注册表"
    }
  }
  if (-not $callbackDone) {
    Log "请在管理台确认 runner.json 写回 (服务端 ledger 心跳轮询上线判定)"
  }
}

# ── 10. 配对引导 ─────────────────────────────────────────────────────
if (-not $tailscaleIp) {
  try {
    $tailscaleIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
      Where-Object { $_.IPAddress -like "100.*" } | Select-Object -First 1).IPAddress
  } catch {}
}
Log ""
Log "=== 配对引导 ==="
Log "桥 token (服务端管理台「添加桥」向导需要):"
Log ""
Log "  $bridgeToken"
Log ""
Log "token 文件: $tokenFile"
if ($tailscaleIp) {
  Log "桥地址  : http://${tailscaleIp}:$Port"
} else {
  Log "桥地址  : http://<本机 Tailscale IP>:$Port (tailscale ip -4 查询)"
}
Log ""
Log "在服务端管理台登记以上地址与 token 即完成接入。"
Log "安装完成。卸载: powershell -ExecutionPolicy Bypass -File uninstall-bridge.ps1"
