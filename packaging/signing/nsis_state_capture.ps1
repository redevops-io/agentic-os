# The person's capture tool for the manual verification of the NSIS setup (NSIS-MANUAL-VERIFICATION.md). Windows PowerShell 5.1 or PowerShell 7.
# The MAIN run is ELEVATED (an administrator's PowerShell: only then are all fifteen categories listed); the STANDARD-USER run is NOT elevated (the administrator-only categories come back empty and the
# snapshot says so in machine.elevated).
# Read-only: it lists, it does not change the machine.
#
#   .\nsis_state_capture.ps1 -Mode State    -Out unsigned_before.json [-InstallDir "$env:LOCALAPPDATA\Agentic Apps R0-prime"]
#   .\nsis_state_capture.ps1 -Mode Identity -Setup .\setup.exe -Out identity_signed.json
#   .\nsis_state_capture.ps1 -Mode Network  -Seconds 60 -Processes agentic-r0prime,redevops-sidecar -Out network_runtime.json
#
# State: a JSON snapshot (schema redevops.nsis-state/1) of the 15 categories the criteria need: files (size and sha256 for profile, ProgramData and Program Files; size only for the Windows folders),
# the registry places an installer writes, services, drivers, scheduled tasks, firewall rules, environment variables and PATH (user and machine), the ACL of the install folder, WMI permanent event
# subscriptions, BITS jobs, certificate stores, file associations, Startup folders, the other users' hives and the Default and Public profiles.
param(
  [Parameter(Mandatory = $true)][ValidateSet('State', 'Identity', 'Network')][string]$Mode,
  [Parameter(Mandatory = $true)][string]$Out,
  [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Agentic Apps R0-prime'),
  [string]$Setup,
  [int]$Seconds = 60,
  [string[]]$Processes = @('agentic-r0prime', 'redevops-sidecar')
)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'
# powershell -File passes -Processes a,b as the one string 'a,b': split it
$Processes = @($Processes | ForEach-Object { $_ -split ',' } | Where-Object { $_ })

function Hash-File($p) {
  $sha = [Security.Cryptography.SHA256]::Create()
  try { $fs = [IO.File]::Open($p, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete); try { ([BitConverter]::ToString($sha.ComputeHash($fs)) -replace '-', '').ToLower() } finally { $fs.Dispose() } }
  catch { '' }
  finally { $sha.Dispose() }
}

# Walks a folder without following links or junctions (Windows PowerShell 5.1 follows them with -Recurse -Force, through "Application Data" and the like, for a very long time) and
# without stopping at a folder it cannot read. $skip is one regular expression on the lower-cased path.
function Add-Files($map, $root, [string]$hashPrefix, [string[]]$skip) {
  if (-not (Test-Path -LiteralPath $root)) { return }
  $skipRe = [regex]::new((($skip | ForEach-Object { [regex]::Escape($_) }) -join '|'))
  $stack = New-Object 'System.Collections.Generic.Stack[string]'
  $stack.Push($root)
  while ($stack.Count -gt 0) {
    $d = New-Object IO.DirectoryInfo $stack.Pop()
    try { foreach ($sub in $d.EnumerateDirectories()) { if (-not ($sub.Attributes -band [IO.FileAttributes]::ReparsePoint)) { $stack.Push($sub.FullName) } } } catch { }
    try {
      foreach ($f in $d.EnumerateFiles()) {
        if ($f.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        $p = $f.FullName.ToLower()
        if ($skipRe.IsMatch($p)) { continue }
        $map[$p] = "$($f.Length)|" + $(if ($hashPrefix -and $p.StartsWith($hashPrefix) -and $f.Length -lt 200MB) { Hash-File $f.FullName } else { '' })
      }
    } catch { }
  }
}

function Add-RegTree($map, $path, [int]$depth) {
  if (-not (Test-Path -LiteralPath $path)) { return }
  $keys = @(Get-Item -LiteralPath $path -ErrorAction SilentlyContinue)
  if ($depth -gt 0) { $keys += @(Get-ChildItem -LiteralPath $path -Recurse -ErrorAction SilentlyContinue) }
  foreach ($k in $keys) {
    $name = $k.Name
    $map["$name\"] = ''
    foreach ($v in $k.GetValueNames()) {
      $label = if ($v -eq '') { '(default)' } else { $v }
      try { $map["$name\$label"] = [string]$k.GetValue($v, $null, 'DoNotExpandEnvironmentNames') } catch { $map["$name\$label"] = '<unreadable>' }
    }
  }
}

function Add-RegNames($map, $path) {
  if (-not (Test-Path -LiteralPath $path)) { return }
  Get-ChildItem -LiteralPath $path -ErrorAction SilentlyContinue | ForEach-Object { $map[$_.Name] = '' }
}

if ($Mode -eq 'Identity') {
  if (-not $Setup -or -not (Test-Path -LiteralPath $Setup)) { throw 'give -Setup <the installer file>' }
  $sig = Get-AuthenticodeSignature -LiteralPath $Setup
  $o = [ordered]@{
    schema = 'redevops.nsis-identity/1'; name = (Split-Path $Setup -Leaf); sha256 = (Hash-File $Setup); size = (Get-Item -LiteralPath $Setup).Length
    signature = [ordered]@{ status = [string]$sig.Status; signer = $(if ($sig.SignerCertificate) { $sig.SignerCertificate.Subject } else { '' }); issuer = $(if ($sig.SignerCertificate) { $sig.SignerCertificate.Issuer } else { '' })
                            timestamped = [bool]$sig.TimeStamperCertificate; timestamper = $(if ($sig.TimeStamperCertificate) { $sig.TimeStamperCertificate.Subject } else { '' }) }
    taken = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
  }
  $o | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Out -Encoding UTF8
  "identity written: $Out ($($o.name) $($o.sha256))"
  return
}

if ($Mode -eq 'Network') {
  $samples = 0; $seen = @{}; $names = $Processes | ForEach-Object { $_.ToLower() }
  $end = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $end) {
    $samples++
    $pids = @{}
    Get-Process -ErrorAction SilentlyContinue | Where-Object { $names -contains $_.ProcessName.ToLower() } | ForEach-Object { $pids[$_.Id] = $_.ProcessName }
    Get-NetTCPConnection -ErrorAction SilentlyContinue | Where-Object { $pids.ContainsKey([int]$_.OwningProcess) } | ForEach-Object {
      $k = "$($pids[[int]$_.OwningProcess])|tcp|$($_.LocalAddress):$($_.LocalPort)|$($_.RemoteAddress)|$($_.RemotePort)|$($_.State)"
      $seen[$k] = $true
    }
    Get-NetUDPEndpoint -ErrorAction SilentlyContinue | Where-Object { $pids.ContainsKey([int]$_.OwningProcess) } | ForEach-Object {
      $seen["$($pids[[int]$_.OwningProcess])|udp|$($_.LocalAddress):$($_.LocalPort)|||"] = $true
    }
    Start-Sleep -Milliseconds 1000
  }
  $conns = @($seen.Keys | Sort-Object | ForEach-Object { $f = $_.Split('|'); [ordered]@{ process = $f[0]; proto = $f[1]; local = $f[2]; remote = $f[3]; remote_port = $f[4]; state = $f[5] } })
  $bad = @($conns | Where-Object { $_.remote -and $_.remote -notmatch '^(127\.\d+\.\d+\.\d+|::1|0\.0\.0\.0|::)$' } | ForEach-Object { "$($_.process) $($_.remote):$($_.remote_port)" })
  $o = [ordered]@{ schema = 'redevops.nsis-network/1'; seconds = $Seconds; samples = $samples; processes = @($Processes); connections = $conns; unexpected_remote = $bad; taken = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') }
  $o | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $Out -Encoding UTF8
  "network capture written: $Out ($samples samples, $($conns.Count) distinct connections, $($bad.Count) non-loopback)"
  return
}

# ── Mode State ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
$sw = [Diagnostics.Stopwatch]::StartNew()
function Mark($what) { Write-Host ("[{0,5:n0} s] {1}" -f $sw.Elapsed.TotalSeconds, $what) }
$c = [ordered]@{}
foreach ($k in 'files', 'registry', 'services', 'drivers', 'tasks', 'firewall', 'env', 'wmi', 'bits', 'certs', 'classes', 'hives', 'profiles', 'startup', 'acl') { $c[$k] = @{} }

# files: name and size of every file under ProgramData, the user's profile, Default, Public, Program Files, System32, SysWOW64 and drivers (links and junctions are not followed; Windows' own churn and the
# user's Temp folder are left out); the sha256 only of the files in the product's install folder (-InstallDir). A new or removed file anywhere is a difference; a file that changed without changing
# its size is seen only in the install folder, and the process capture is the second line for the rest.
$noiseWin = @('\winevt\', '\config\', '\logfiles\', '\sru\', '\catroot2\', '\spool\', '\wdi\', '\driverstore\filerepository\', '\prefetch\', '\appcompat\', '\servicing\', '\winsxs\', '\softwaredistribution\', '\windows defender\')
$noiseUser = @('\ntuser.dat', '\usrclass.dat', '\inetcache\', '\microsoft\windows\webcache\', '\microsoft\windows\notifications\', '\crashdumps\', '\microsoft\windows\powershell\', '\microsoft\windows\recent\', '\appdata\local\temp\', '\appdata\local\packages\', '\appdata\local\microsoft\windows\caches\', '\appdata\local\microsoft\powershell\')
$hashPrefix = $InstallDir.ToLower()
foreach ($r in @($env:ProgramData, $env:LOCALAPPDATA, $env:APPDATA, 'C:\Users\Default', 'C:\Users\Public', $env:ProgramFiles, ${env:ProgramFiles(x86)})) { Add-Files $c.files $r $hashPrefix ($noiseWin + $noiseUser); Mark "files under $r" }
Add-Files $c.files (Join-Path $env:SystemRoot 'System32\drivers') '' $noiseWin
Mark 'files under drivers'
Add-Files $c.files (Join-Path $env:SystemRoot 'System32') '' ($noiseWin + @('\drivers\'))
Mark 'files under System32'
Add-Files $c.files (Join-Path $env:SystemRoot 'SysWOW64') '' $noiseWin
Mark 'files listed'
# profiles (other users' folders) and their hives
Get-ChildItem 'C:\Users' -Force -ErrorAction SilentlyContinue | ForEach-Object { $c.profiles[$_.FullName.ToLower()] = '' }
Get-ChildItem 'Registry::HKEY_USERS' -ErrorAction SilentlyContinue | ForEach-Object { $c.hives[$_.Name] = '' }
# startup folders
foreach ($s in @((Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'), (Join-Path $env:ProgramData 'Microsoft\Windows\Start Menu\Programs\StartUp'))) {
  Get-ChildItem -LiteralPath $s -Force -ErrorAction SilentlyContinue | ForEach-Object { $c.startup[$_.FullName.ToLower()] = [string]$_.Length }
}
# registry: the places an installer writes
foreach ($p in @('HKCU:\Software', 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Run', 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce', 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall',
                 'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths', 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon',
                 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options', 'HKLM:\SOFTWARE\Microsoft\Active Setup\Installed Components',
                 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies', 'HKLM:\SOFTWARE\Policies', 'HKLM:\SYSTEM\CurrentControlSet\Control\Session Manager\Environment', 'HKCU:\Environment')) {
  Add-RegTree $c.registry $p 1
}
Add-RegTree $c.registry 'HKLM:\SYSTEM\CurrentControlSet\Services' 0
Add-RegNames $c.registry 'HKLM:\SOFTWARE'
foreach ($p in @('HKLM:\SOFTWARE\Classes', 'HKCU:\Software\Classes')) { if (Test-Path $p) { Get-ChildItem -LiteralPath $p -ErrorAction SilentlyContinue | ForEach-Object { $c.classes[$_.Name] = [string]$_.GetValue('') } } }
Mark 'registry listed'
# services and drivers
Get-CimInstance Win32_Service -ErrorAction SilentlyContinue | ForEach-Object { $c.services[$_.Name] = "$($_.PathName)|$($_.StartMode)|$($_.StartName)" }
Get-CimInstance Win32_SystemDriver -ErrorAction SilentlyContinue | ForEach-Object { $c.drivers[$_.Name] = "$($_.PathName)|$($_.StartMode)" }
Mark 'services and drivers listed'
# scheduled tasks
Get-ScheduledTask -ErrorAction SilentlyContinue | ForEach-Object {
  $a = ($_.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join ';'
  $c.tasks["$($_.TaskPath)$($_.TaskName)"] = $a
}
# firewall rules
Get-NetFirewallRule -ErrorAction SilentlyContinue | ForEach-Object { $c.firewall[$_.Name] = "$($_.Enabled)|$($_.Direction)|$($_.Action)|$($_.DisplayName)" }
# environment, PATH (user and machine)
foreach ($scope in 'User', 'Machine') {
  $vars = [Environment]::GetEnvironmentVariables($scope)
  foreach ($k in $vars.Keys) { $c.env["$($scope.ToLower()):$k"] = [string]$vars[$k] }
}
Mark 'tasks and firewall listed'
# WMI permanent event subscriptions, BITS jobs
foreach ($cls in '__EventFilter', 'CommandLineEventConsumer', 'ActiveScriptEventConsumer', '__FilterToConsumerBinding') {
  Get-CimInstance -Namespace 'root\subscription' -ClassName $cls -ErrorAction SilentlyContinue | ForEach-Object { $c.wmi["$cls\$($_.Name)"] = ($_ | Out-String).Trim().Substring(0, [Math]::Min(300, ($_ | Out-String).Trim().Length)) }
}
try { Get-BitsTransfer -AllUsers -ErrorAction Stop | ForEach-Object { $c.bits[[string]$_.JobId] = "$($_.DisplayName)|$($_.JobState)" } } catch { }
# certificate stores
foreach ($st in 'Cert:\LocalMachine\Root', 'Cert:\LocalMachine\CA', 'Cert:\LocalMachine\TrustedPublisher', 'Cert:\LocalMachine\TrustedPeople', 'Cert:\CurrentUser\Root', 'Cert:\CurrentUser\TrustedPublisher') {
  Get-ChildItem -LiteralPath $st -ErrorAction SilentlyContinue | ForEach-Object { $c.certs["$($st.Substring(5))\$($_.Thumbprint)"] = $_.Subject }
}
Mark 'wmi, bits and certificates listed'
# the ACL of the install folder
if ($InstallDir -and (Test-Path -LiteralPath $InstallDir)) { try { $c.acl[$InstallDir.ToLower()] = (Get-Acl -LiteralPath $InstallDir).Sdd } catch { $c.acl[$InstallDir.ToLower()] = '<unreadable>' } }
elseif ($InstallDir) { }

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$admin = (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$o = [ordered]@{
  schema = 'redevops.nsis-state/1'
  machine = [ordered]@{ os_build = [string][Environment]::OSVersion.Version; user = $id.Name; computer = $env:COMPUTERNAME; elevated = [bool]$admin; taken = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'); locale = (Get-Culture).Name }
  categories = $c
}
$o | ConvertTo-Json -Depth 6 -Compress | Set-Content -LiteralPath $Out -Encoding UTF8
"state written: $Out ($(($c.GetEnumerator() | ForEach-Object { "$($_.Key)=$($_.Value.Count)" }) -join ' '))"
