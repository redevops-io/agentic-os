# install.ps1 -Installer FILE -Sha256 HEX -Out DIR [-Mode wizard|silent]: check the installer is the audited bytes and install it as a user does.
#   wizard (default)  the installer's own dialogs, walked with every default (wizard.ps1): what a user who double-clicks it sees, page by page
#   silent            msiexec /i FILE /qn /norestart, or setup.exe /S: the installer's defaults without its dialogs (say so in the report)
# An .msi always writes a verbose log (DIR\msi-install.log). The result (exit code, pages, installed program, uninstall entry, shortcuts, the
# launcher's Authenticode signature) is DIR\install.json. Refused (exit 1) when the sha256 differs. Windows PowerShell 5.1; a per-machine MSI needs an
# elevated session (a hosted runner is one; on a VM, the UAC prompt a user sees is part of the audit: approve it by hand and say so).
param([Parameter(Mandatory = $true)][string]$Installer, [Parameter(Mandatory = $true)][string]$Sha256, [Parameter(Mandatory = $true)][string]$Out,
      [ValidateSet('wizard', 'silent')][string]$Mode = 'wizard', [int]$TimeoutSec = 900)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $PSCommandPath
. (Join-Path $here 'wizard.ps1')
New-Item -ItemType Directory -Force -Path $Out | Out-Null
$file = (Resolve-Path -LiteralPath $Installer).Path
$got = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLower()
$result = [ordered]@{ installer = (Split-Path -Leaf $file); sha256 = $got; expected_sha256 = $Sha256.ToLower(); mode = $Mode; started_utc = (Get-Date).ToUniversalTime().ToString('o') }
if ($got -ne $Sha256.ToLower()) {
  $result.refused = "sha256 $got is not the audited $Sha256"
  $result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $Out 'install.json') -Encoding utf8
  Write-Output "REFUSED: $($result.refused)"; exit 1
}
$sig = Get-AuthenticodeSignature -LiteralPath $file
$result.installer_signature = [ordered]@{ status = "$($sig.Status)"; subject = "$($sig.SignerCertificate.Subject)"; timestamped = [bool]$sig.TimeStamperCertificate }
$isMsi = $file.ToLower().EndsWith('.msi')
if ($isMsi) {
  $msiLog = Join-Path $Out 'msi-install.log'
  $argList = @('/i', "`"$file`"", '/norestart', '/l*v', "`"$msiLog`"")
  if ($Mode -eq 'silent') { $argList += '/qn' }
  $p = Start-Process msiexec.exe -ArgumentList $argList -PassThru
  $names = @('msiexec')
} else {
  $argList = @(); if ($Mode -eq 'silent') { $argList = @('/S') }
  $p = if ($argList) { Start-Process -FilePath $file -ArgumentList $argList -PassThru } else { Start-Process -FilePath $file -PassThru }
  $names = @([System.IO.Path]::GetFileNameWithoutExtension($file))
}
$null = $p.Handle
if ($Mode -eq 'wizard') { $result.wizard = Invoke-UiAuditWizard -Process $p -ProcessNames $names -Out $Out -Prefix 'install' -TimeoutSec $TimeoutSec -TitleMatch '^Agentic Apps R0-prime Setup' }
$wait = if ($Mode -eq 'wizard') { 60 } else { $TimeoutSec }                 # the wizard walk already waited for the dialogs
if (-not $p.WaitForExit($wait * 1000)) {
  $result.error = "the installer did not finish"
  Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue; $result.stopped = 'the installer process was stopped so that it does not stay running through the rest of the pass'
}
$result.exit_code = $p.ExitCode
$result.finished_utc = (Get-Date).ToUniversalTime().ToString('o')
& (Join-Path $here 'installed.ps1') -Out $Out -Tag 'after-install' | Out-Null
$result.installed = Get-Content -LiteralPath (Join-Path $Out 'after-install.json') -Raw | ConvertFrom-Json
$result | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Out 'install.json') -Encoding utf8
Write-Output ($result | ConvertTo-Json -Depth 8)
if (@(0, 3010) -notcontains $result.exit_code -or $result.error) { exit 1 }
