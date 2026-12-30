# edge_cdp.ps1 -Mode on|off [-Port 9222] [-ProfileDir DIR]: let the audit read the app's pages in the user's real Edge, over the DevTools protocol.
# Edge 136 and later ignore --remote-debugging-port on the default profile, so "on" sets the machine policy UserDataDir to a separate profile folder
# (and HideFirstRunExperience), then starts Edge on that profile with the port open on 127.0.0.1 only. Edge keeps one process per profile, so the
# tab the launcher's "Start & open" opens lands in this instance and cdp.py can capture it. "off" closes that Edge and removes both policy values.
# This changes the machine (a policy and a separate Edge profile): an audit report says so. Needs an elevated session (HKLM). Windows PowerShell 5.1.
param([ValidateSet('on', 'off')][string]$Mode = 'on', [int]$Port = 9222, [string]$ProfileDir = "$env:LOCALAPPDATA\ui-audit-edge-profile")
$ErrorActionPreference = 'Stop'
$key = 'HKLM:\SOFTWARE\Policies\Microsoft\Edge'
$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if ($Mode -eq 'off') {
  Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" | Where-Object { $_.CommandLine -match [regex]::Escape($ProfileDir) -or $_.CommandLine -match "remote-debugging-port=$Port" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Remove-ItemProperty -Path $key -Name UserDataDir, HideFirstRunExperience -ErrorAction SilentlyContinue
  Write-Output 'edge policy off'; exit 0
}
if (-not $edge) { Write-Output 'no msedge.exe'; exit 1 }
$running = @(Get-Process -Name msedge -ErrorAction SilentlyContinue)
if ($running) { Write-Output "closing $($running.Count) running Edge processes (an Edge already open would take the new window and ignore the port)"; $running | Stop-Process -Force; Start-Sleep 2 }
New-Item -Path $key -Force | Out-Null
New-ItemProperty -Path $key -Name UserDataDir -Value $ProfileDir -PropertyType String -Force | Out-Null
New-ItemProperty -Path $key -Name HideFirstRunExperience -Value 1 -PropertyType DWord -Force | Out-Null
Start-Process -FilePath $edge -ArgumentList @("--remote-debugging-port=$Port", '--remote-debugging-address=127.0.0.1', '--no-first-run', '--no-default-browser-check', 'about:blank')
for ($i = 0; $i -lt 60; $i++) {
  try { $v = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/json/version" -TimeoutSec 2; Write-Output "edge $($v.Browser) on 127.0.0.1:$Port, profile $ProfileDir"; exit 0 } catch { Start-Sleep 1 }
}
Write-Output "edge did not open 127.0.0.1:$Port"; exit 1
