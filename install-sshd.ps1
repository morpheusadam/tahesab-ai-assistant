# Run elevated on the tutor PC (the PC that runs Claude Code).
# Installs OpenSSH Server from a Microsoft-signed MSI (if sshd is missing), opens
# TCP 22 to the local subnet only and lets ONLY the client's key in, locked to
# bridge.py (no shell, no port/agent/X11 forwarding, no pty).
#
# Example:
#   .\install-sshd.ps1 -PublicKeyFile .\client_ed25519.pub -MsiPath .\OpenSSH-Win64.msi
#
# Note: administrators_authorized_keys is REPLACED (a .bak copy is kept). Paths
# in the forced command must not contain spaces.
param(
  [Parameter(Mandatory = $true)][string]$PublicKeyFile,
  [string]$MsiPath = '',
  [string]$PythonExe = '',
  [string]$BridgePath = (Join-Path $PSScriptRoot 'bridge.py'),
  [string]$LogPath = (Join-Path $PSScriptRoot 'install-sshd.log')
)
$ErrorActionPreference = 'Continue'
Start-Transcript -Path $LogPath -Force | Out-Null
if (-not $PythonExe) { $PythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $PythonExe -or -not (Test-Path $PythonExe)) { Write-Host 'python.exe not found: pass -PythonExe'; Stop-Transcript | Out-Null; exit 1 }
if (-not (Test-Path $BridgePath)) { Write-Host "bridge.py not found: $BridgePath"; Stop-Transcript | Out-Null; exit 1 }
if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) {
  if (-not $MsiPath) { Write-Host 'sshd is not installed: pass -MsiPath (OpenSSH-Win64 MSI from github.com/PowerShell/Win32-OpenSSH)'; Stop-Transcript | Out-Null; exit 1 }
  $sig = Get-AuthenticodeSignature $MsiPath
  if ($sig.Status -eq 'Valid' -and $sig.SignerCertificate.Subject -like '*Microsoft Corporation*') {
    Start-Process msiexec.exe -ArgumentList '/i', "`"$MsiPath`"", '/qn' -Wait
  } else { Write-Host 'MSI signature check failed' }
}
Set-Service sshd -StartupType Automatic
Start-Service sshd
Get-NetFirewallRule -DisplayName 'OpenSSH*' -ErrorAction SilentlyContinue | Set-NetFirewallRule -RemoteAddress LocalSubnet
if (-not (Get-NetFirewallRule -DisplayName 'sshd-lan' -ErrorAction SilentlyContinue)) {
  New-NetFirewallRule -DisplayName 'sshd-lan' -Direction Inbound -Protocol TCP -LocalPort 22 -RemoteAddress LocalSubnet -Profile Any -Action Allow | Out-Null
}
New-Item -ItemType Directory -Force (Join-Path $env:ProgramData 'ssh') | Out-Null
$k = Join-Path $env:ProgramData 'ssh\administrators_authorized_keys'
if (Test-Path $k) { Copy-Item $k "$k.bak" -Force }
$pub = (Get-Content -Path $PublicKeyFile -Raw).Trim()
$line = "command=`"$PythonExe $BridgePath`",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty $pub"
Set-Content -Path $k -Value $line -Encoding ascii
icacls $k /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null
Get-Service sshd | Format-Table Name, Status, StartType
Get-NetFirewallRule -DisplayName 'sshd-lan', 'OpenSSH*' -ErrorAction SilentlyContinue | Get-NetFirewallAddressFilter | Select-Object -ExpandProperty RemoteAddress
Stop-Transcript | Out-Null
