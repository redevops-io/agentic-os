# installed.ps1 -Out DIR -Tag NAME [-DisplayName REGEX]: what is installed and what is left of the app, as facts -> DIR\NAME.json.
# Uninstall entries (HKCU and HKLM, both views) with their install location and uninstall command, the Start-menu and desktop shortcuts and their
# targets, the launcher's Authenticode signature, the app's data folders (sizes and file counts, no content), its firewall rules, its running
# processes and listening ports, and its Credential Manager items (credman.ps1: never a secret). Windows PowerShell 5.1.
param([string]$Out = '.', [string]$Tag = 'installed', [string]$DisplayName = 'Agentic Apps R0-prime')
$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $PSCommandPath
New-Item -ItemType Directory -Force -Path $Out | Out-Null
$keys = @('HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*',
          'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')
$entries = @(foreach ($k in $keys) { Get-ItemProperty -Path $k -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match $DisplayName } | ForEach-Object {
  [pscustomobject]@{ hive = ($k -split ':')[0]; key = $_.PSChildName; name = $_.DisplayName; version = $_.DisplayVersion; publisher = $_.Publisher
                     location = $_.InstallLocation; uninstall = $_.UninstallString; quiet_uninstall = $_.QuietUninstallString } } })
$shell = New-Object -ComObject WScript.Shell
$lnkDirs = @("$env:ProgramData\Microsoft\Windows\Start Menu\Programs", "$env:APPDATA\Microsoft\Windows\Start Menu\Programs", [Environment]::GetFolderPath('Desktop'),
             "$env:PUBLIC\Desktop")
$links = @(foreach ($d in $lnkDirs) { Get-ChildItem -LiteralPath $d -Recurse -Filter '*.lnk' -ErrorAction SilentlyContinue | Where-Object { $_.BaseName -match $DisplayName } | ForEach-Object {
  $s = $shell.CreateShortcut($_.FullName); [pscustomobject]@{ path = $_.FullName; target = $s.TargetPath; start_in = $s.WorkingDirectory } } })
$exe = @($links | ForEach-Object target | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -Unique)
$sigs = @($exe | ForEach-Object { $g = Get-AuthenticodeSignature -LiteralPath $_
  [pscustomobject]@{ file = $_; sha256 = (Get-FileHash -LiteralPath $_ -Algorithm SHA256).Hash.ToLower(); status = "$($g.Status)"; subject = "$($g.SignerCertificate.Subject)" } })
$dataDirs = @(foreach ($base in @($env:LOCALAPPDATA, $env:APPDATA)) { Get-ChildItem -LiteralPath $base -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^io\.redevops\.|^redevops$|Agentic Apps' } | ForEach-Object {
  $files = @(Get-ChildItem -LiteralPath $_.FullName -Recurse -File -Force -ErrorAction SilentlyContinue)
  [pscustomobject]@{ path = $_.FullName; files = $files.Count; bytes = ($files | Measure-Object Length -Sum).Sum; enc_files = @($files | Where-Object Extension -eq '.enc').Count } } })
# The sidecar's own folders under %LOCALAPPDATA%\io.redevops.agentic-apps (audit, authority, context, credentials, ...): names and counts, no content
$sub = @(foreach ($base in @($env:LOCALAPPDATA, $env:APPDATA)) { $root = Join-Path $base 'io.redevops.agentic-apps'
  if (Test-Path -LiteralPath $root) { Get-ChildItem -LiteralPath $root -Force -ErrorAction SilentlyContinue | ForEach-Object {
    $f = @(if ($_.PSIsContainer) { Get-ChildItem -LiteralPath $_.FullName -Recurse -File -Force -ErrorAction SilentlyContinue } else { $_ })
    [pscustomobject]@{ root = $root; name = $_.Name; folder = [bool]$_.PSIsContainer; files = $f.Count; enc_files = @($f | Where-Object Extension -eq '.enc').Count } } } })
# Every executable in the install folder, by sha256 (the installed bytes, for comparison with a build's payload list)
$locs = @($entries | ForEach-Object { "$($_.location)".Trim('"') } | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -Unique)
$bins = @(foreach ($l in $locs) { Get-ChildItem -LiteralPath $l -Recurse -File -ErrorAction SilentlyContinue | Where-Object Extension -eq '.exe' | ForEach-Object {   # -Include is ignored with -LiteralPath in PS 5.1
  [pscustomobject]@{ file = $_.FullName.Substring($l.TrimEnd('\').Length).TrimStart('\'); bytes = $_.Length; sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLower() } } })
# cmdkey /list: the target NAMES of the app's items only (cmdkey never shows a secret)
$cmdkey = @(& cmdkey.exe /list 2>$null | Where-Object { $_ -match 'io\.redevops' } | ForEach-Object { $_.Trim() })
$procs = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match 'agentic|redevops|rails-mcp' })
$listen = @(foreach ($p in $procs) { Get-NetTCPConnection -State Listen -OwningProcess $p.Id -ErrorAction SilentlyContinue | ForEach-Object { [pscustomobject]@{ process = $p.ProcessName; address = $_.LocalAddress; port = $_.LocalPort } } })
$fw = @(Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -match 'agentic|redevops|rails' } | ForEach-Object { [pscustomobject]@{ name = $_.DisplayName; direction = "$($_.Direction)"; action = "$($_.Action)" } })
$cred = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here 'credman.ps1') | Out-String | ConvertFrom-Json
$doc = [ordered]@{ tag = $Tag; at_utc = (Get-Date).ToUniversalTime().ToString('o'); uninstall_entries = $entries; shortcuts = $links; launcher_signatures = $sigs
                   data_folders = $dataDirs; app_data_entries = $sub; installed_binaries = $bins; cmdkey_targets = $cmdkey; processes = @($procs | ForEach-Object { [pscustomobject]@{ name = $_.ProcessName; id = $_.Id; path = $_.Path } }); listening = $listen
                   firewall_rules = $fw; credential_manager = $cred }
$doc | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Out "$Tag.json") -Encoding utf8
Write-Output (Join-Path $Out "$Tag.json")
