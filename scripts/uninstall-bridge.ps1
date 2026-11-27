# uninstall-bridge.ps1 — COTYK Bridge Windows 卸载
#
# 用法:
#   powershell -ExecutionPolicy Bypass -File uninstall-bridge.ps1
#   powershell -ExecutionPolicy Bypass -File uninstall-bridge.ps1 -KeepData
#
# 清理: 停止桥进程 → 删 Startup 自启 vbs → 删防火墙规则 (需管理员/UAC)
#   → 删 %LOCALAPPDATA%\COTYK\Bridge 安装目录
# 数据目录 ~/.claude-bridge (token/会话/审计) 默认保留, -KeepData 显式声明;
# 加 -RemoveData 才删除。
[CmdletBinding()]
param(
  [string]$BridgeRoot = "$env:LOCALAPPDATA\COTYK\Bridge",
  [int]$Port = 9100,
  [switch]$RemoveData,      # 连同 ~/.claude-bridge 数据目录一起删
  [switch]$KeepData         # 显式保留 (默认行为, 仅为可读性)
)
$ErrorActionPreference = "Continue"

function Log([string]$msg) { Write-Host "[uninstall] $msg" }
function Warn([string]$msg) { Write-Host "[uninstall] WARN: $msg" -ForegroundColor Yellow }

$DataDir = "$env:USERPROFILE\.claude-bridge"
$StopFlag = "$DataDir\.stop-requested"
$VbsPath = Join-Path ([Environment]::GetFolderPath("Startup")) "cotyk-bridge.vbs"
$FwRuleName = "COTYK Bridge (TCP $Port)"

Log "=== COTYK Bridge uninstaller ==="

# ── 1. 停止桥进程与守护循环 ──────────────────────────────────────────
# 先落停止旗标 (vbs 守护循环见到即退出), 再杀进程, 避免被自动拉起
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
Set-Content -Path $StopFlag -Value "stop" -Encoding ascii
Log "已落停止旗标 (守护循环将退出)"

# 杀掉 vbs 守护 (wscript 运行 cotyk-bridge.vbs) 与桥 python 进程
$stopped = 0
Get-CimInstance Win32_Process -Filter "Name='wscript.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -and $_.CommandLine.Contains('cotyk-bridge.vbs') } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped++ }
Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
  Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($BridgeRoot, [StringComparison]::OrdinalIgnoreCase) } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped++ }
if ($stopped -gt 0) { Log "已停止 $stopped 个桥相关进程" } else { Log "无运行中的桥进程" }
Start-Sleep -Seconds 1

# ── 2. 删用户级自启动 ────────────────────────────────────────────────
if (Test-Path $VbsPath) {
  Remove-Item -Force $VbsPath
  Log "已删除自启动: $VbsPath"
} else {
  Log "自启动项不存在 (跳过)"
}

# ── 3. 删防火墙规则 (需要管理员; 无权限时 UAC 提权一次) ──────────────
$fwExists = $false
try {
  $fwExists = [bool](Get-NetFirewallRule -DisplayName $FwRuleName -ErrorAction SilentlyContinue)
} catch {}
if ($fwExists) {
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  if ($isAdmin) {
    Remove-NetFirewallRule -DisplayName $FwRuleName -ErrorAction SilentlyContinue
    Log "已删除防火墙规则: $FwRuleName"
  } else {
    Log "防火墙规则需管理员删除, 尝试一次 UAC 提权 ..."
    try {
      $proc = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden `
        -ArgumentList "-NoProfile","-ExecutionPolicy","Bypass","-Command",
        "Remove-NetFirewallRule -DisplayName '$FwRuleName'"
      if ($proc.ExitCode -eq 0) {
        Log "已删除防火墙规则 (UAC): $FwRuleName"
      } else {
        Warn "防火墙规则删除失败 (exit $($proc.ExitCode)); 请管理员手工执行:"
        Warn "  Remove-NetFirewallRule -DisplayName '$FwRuleName'"
      }
    } catch {
      Warn "UAC 被取消; 请管理员手工删除规则: Remove-NetFirewallRule -DisplayName '$FwRuleName'"
    }
  }
} else {
  Log "防火墙规则不存在 (跳过)"
}

# ── 4. 删安装目录 ────────────────────────────────────────────────────
if (Test-Path $BridgeRoot) {
  # 释放可能的文件占用后删除
  Remove-Item -Recurse -Force $BridgeRoot -ErrorAction SilentlyContinue
  if (Test-Path $BridgeRoot) {
    Warn "安装目录部分文件被占用, 未能完全删除: $BridgeRoot (重启后可手工删除)"
  } else {
    Log "已删除安装目录: $BridgeRoot"
  }
} else {
  Log "安装目录不存在 (跳过)"
}

# ── 5. 数据目录 (默认保留) ───────────────────────────────────────────
if ($RemoveData) {
  if (Test-Path $DataDir) {
    Remove-Item -Recurse -Force $DataDir
    Log "已删除数据目录: $DataDir (token/会话/审计已清除)"
  }
} else {
  if (Test-Path $StopFlag) { Remove-Item -Force $StopFlag -ErrorAction SilentlyContinue }
  Log "数据目录保留: $DataDir (如需清除加 -RemoveData)"
}

Log "=== 卸载完成 ==="
