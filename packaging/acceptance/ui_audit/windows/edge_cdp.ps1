# edge_cdp.ps1 -Mode on|policy|off [-Port 9222] [-ProfileDir DIR]: let the audit read the app's pages in the user's real Edge, over the DevTools protocol.
# Edge 136 and later ignore --remote-debugging-port on the default profile, so the machine policy UserDataDir points Edge at a separate profile folder
# (and HideFirstRunExperience is set). Edge keeps one process per profile, so the tab the launcher's "Start & open" opens lands in this instance and
# cdp.py can capture it. This changes the machine (a policy and a separate Edge profile): an audit report says so.
#   policy  write the two policy values only. Writing HKLM needs an elevated session.
#   on      start Edge on that profile with the port open on 127.0.0.1 only, as the CURRENT user. When the port already answers, nothing is done.
#           The policy is written first when it is missing or different; that needs elevation. On a machine with UAC, run "-Mode policy" elevated
#           first and "on" (and the whole audit_session.ps1) with the user's normal token: an Edge, or an app, started from an elevated session
#           runs elevated, which is not how a user runs it.
#   off     close that Edge; remove both policy values when elevated, otherwise say that they are left. Windows PowerShell 5.1.
param([ValidateSet('on', 'policy', 'off')][string]$Mode = 'on', [int]$Port = 9222, [string]$ProfileDir = "$env:LOCALAPPDATA\ui-audit-edge-profile")
$ErrorActionPreference = 'Stop'
$key = 'HKLM:\SOFTWARE\Policies\Microsoft\Edge'
$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
$elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
function PolicySet { $p = Get-ItemProperty -Path $key -ErrorAction SilentlyContinue; return ($p -and $p.UserDataDir -eq $ProfileDir -and $p.HideFirstRunExperience -eq 1) }
function WritePolicy {
  if (PolicySet) { Write-Output "edge policy already set: UserDataDir $ProfileDir"; return $true }
  if (-not $elevated) { Write-Output "the Edge policy is not set and this session is not elevated: run edge_cdp.ps1 -Mode policy -ProfileDir `"$ProfileDir`" elevated first"; return $false }
  if (-not (Test-Path -Path $key)) { New-Item -Path $key -Force | Out-Null }
  New-ItemProperty -Path $key -Name UserDataDir -Value $ProfileDir -PropertyType String -Force | Out-Null
  New-ItemProperty -Path $key -Name HideFirstRunExperience -Value 1 -PropertyType DWord -Force | Out-Null
  Write-Output "edge policy set: UserDataDir $ProfileDir"; return $true
}
if ($Mode -eq 'off') {
  Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" | Where-Object { $_.CommandLine -match [regex]::Escape($ProfileDir) -or $_.CommandLine -match "remote-debugging-port=$Port" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  if ($elevated) { Remove-ItemProperty -Path $key -Name UserDataDir, HideFirstRunExperience -ErrorAction SilentlyContinue; Write-Output 'edge closed, policy removed' }
  elseif (Test-Path -Path $key) { Write-Output "edge closed; the policy values are LEFT (not elevated): remove UserDataDir and HideFirstRunExperience under $key elevated" }
  else { Write-Output 'edge closed, no policy' }
  exit 0
}
if ($Mode -eq 'policy') { if (WritePolicy) { exit 0 } else { exit 1 } }
try { $v = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/json/version" -TimeoutSec 2; Write-Output "edge $($v.Browser) already on 127.0.0.1:$Port"; exit 0 } catch {}
if (-not $edge) { Write-Output 'no msedge.exe'; exit 1 }
if (-not (WritePolicy)) { exit 1 }
if ($elevated) { Write-Output 'WARNING: this session is elevated, so Edge (and an app it is asked to open) runs elevated; a user does not' }
$running = @(Get-Process -Name msedge -ErrorAction SilentlyContinue)
if ($running) { Write-Output "closing $($running.Count) running Edge processes (an Edge already open would take the new window and ignore the port)"; $running | Stop-Process -Force; Start-Sleep 2 }
Start-Process -FilePath $edge -ArgumentList @("--remote-debugging-port=$Port", '--remote-debugging-address=127.0.0.1', '--no-first-run', '--no-default-browser-check', 'about:blank')
for ($i = 0; $i -lt 60; $i++) {
  try { $v = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/json/version" -TimeoutSec 2; Write-Output "edge $($v.Browser) on 127.0.0.1:$Port, profile $ProfileDir"; exit 0 } catch { Start-Sleep 1 }
}
Write-Output "edge did not open 127.0.0.1:$Port"; exit 1
