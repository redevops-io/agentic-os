# uninstall.ps1 -Out DIR [-Mode wizard|silent] [-DisplayName REGEX]: remove the app as a user does (Settings > Apps > Uninstall runs the same
# command), then record what is left (installed.ps1 -Tag after-uninstall): install folder, shortcuts, data folders, Credential Manager items,
# firewall rules, processes. In wizard mode the uninstaller's pages are captured and every option stays at its default (the NSIS page's "Delete the
# application data" box is recorded as the user finds it, not ticked, unless -AppData tick|untick sets it). Windows PowerShell 5.1.
#   -AppData default|tick|untick   the NSIS "Delete the application data" box: as found (default), ticked or cleared before Uninstall is pressed
#                                  (wizard mode only; the MSI has no such box)
param([Parameter(Mandatory = $true)][string]$Out, [ValidateSet('wizard', 'silent')][string]$Mode = 'wizard',
      [string]$DisplayName = 'Agentic Apps R0-prime', [int]$TimeoutSec = 600, [ValidateSet('default', 'tick', 'untick')][string]$AppData = 'default')
$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $PSCommandPath
. (Join-Path $here 'wizard.ps1')
New-Item -ItemType Directory -Force -Path $Out | Out-Null
& (Join-Path $here 'installed.ps1') -Out $Out -Tag 'before-uninstall' -DisplayName $DisplayName | Out-Null
$before = Get-Content -LiteralPath (Join-Path $Out 'before-uninstall.json') -Raw | ConvertFrom-Json
$entry = @($before.uninstall_entries)[0]
$result = [ordered]@{ mode = $Mode; app_data = $AppData; started_utc = (Get-Date).ToUniversalTime().ToString('o'); entry = $entry }
if (-not $entry) { $result.error = 'no uninstall entry named ' + $DisplayName }
else {
  $cmd = "$($entry.uninstall)"
  if ($cmd -match '(?i)msiexec') {
    $code = [regex]::Match($cmd, '\{[0-9A-Fa-f-]+\}').Value
    $msiLog = Join-Path $Out 'msi-uninstall.log'
    $argList = @('/x', $code, '/norestart', '/l*v', "`"$msiLog`""); if ($Mode -eq 'silent') { $argList += '/qn' }
    $p = Start-Process msiexec.exe -ArgumentList $argList -PassThru; $names = @('msiexec')
  } else {
    $exe = [regex]::Match($cmd, '^\s*"([^"]+)"|^\s*(\S+)'); $path = if ($exe.Groups[1].Success) { $exe.Groups[1].Value } else { $exe.Groups[2].Value }
    $p = if ($Mode -eq 'silent') { Start-Process -FilePath $path -ArgumentList '/S' -PassThru } else { Start-Process -FilePath $path -PassThru }
    # An NSIS uninstaller copies itself to %TEMP%\~nsu*.tmp (Un.exe; Au_.exe or Un_A.exe in older NSIS), starts the copy and returns at once:
    # the uninstall, its pages and its exit code belong to the copy.
    $names = @([System.IO.Path]::GetFileNameWithoutExtension($path), 'Un', 'Un_A', 'Au_')
  }
  $null = $p.Handle
  $boxes = @{}; if ($AppData -ne 'default') { $boxes['(?i)delete the application data'] = ($AppData -eq 'tick') }
  if ($Mode -eq 'wizard') { $result.wizard = Invoke-UiAuditWizard -Process $p -ProcessNames $names -Out $Out -Prefix 'uninstall' -TimeoutSec $TimeoutSec -TitleMatch "^$([regex]::Escape($DisplayName)) (Uninstall|Setup)" -SetBoxes $boxes }
  elseif ($AppData -ne 'default') { $result.note = '-AppData applies to the wizard only: silent mode uses the uninstaller defaults' }
  [void]$p.WaitForExit($TimeoutSec * 1000)
  $result.exit_code = $p.ExitCode
  # Wait for that temporary copy too (silent mode, or a wizard walk that ended early), so what is left is recorded after the uninstall.
  $session = (Get-Process -Id $PID).SessionId; $t0 = Get-Date; Start-Sleep 3
  while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
    $copy = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { @('Un', 'Un_A', 'Au_') -contains $_.ProcessName -and $_.SessionId -eq $session })
    if (-not $copy) { break }; Start-Sleep 1
  }
  if ($copy) { $result.error = "the uninstaller's temporary copy was still running after $TimeoutSec s" }
}
& (Join-Path $here 'installed.ps1') -Out $Out -Tag 'after-uninstall' -DisplayName $DisplayName | Out-Null
$result.left = Get-Content -LiteralPath (Join-Path $Out 'after-uninstall.json') -Raw | ConvertFrom-Json
$result.finished_utc = (Get-Date).ToUniversalTime().ToString('o')
$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Out 'uninstall.json') -Encoding utf8
Write-Output ($result | ConvertTo-Json -Depth 8)
