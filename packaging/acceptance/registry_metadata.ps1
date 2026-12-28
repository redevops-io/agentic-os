# The installation metadata a Windows installer writes to the registry, checked on the installers the candidate acceptance run is given.
# Called by .github/workflows/desktop-candidate-acceptance.yml (Windows candidate job); Windows PowerShell 5.1 or PowerShell 7.
#
#   registry_metadata.ps1 -Mode Identity                                   read the publisher and product name from tauri.conf.json (fails when either is empty)
#   registry_metadata.ps1 -Mode Present -InstallDir <dir> [-Label <text>] [-CheckDefault] [-IdentityFrom Installed|InstalledAndConf] [-Installer <file>]
#                                                                          the product key must exist now (so the later check cannot pass vacuously); print its (default);
#                                                                          with -CheckDefault (the NSIS setups) it must equal the install folder.
#                                                                          The key names come from the INSTALLED product's own Uninstall entry (Publisher, DisplayName). With
#                                                                          InstalledAndConf (the candidate) they must also equal tauri.conf.json: a mismatch fails and shows both
#                                                                          with the source of each; with Installed (the previous version, whose identity may be older) they are used as found.
#                                                                          The identity is the same for the old and the new version, so with InstalledAndConf the Uninstall entry's DisplayVersion must also be the
#                                                                          candidate's version: taken from the installer file name (-Installer, `..._0.1.11_x64-setup.exe`), else tauri.conf.json `version`. The
#                                                                          comparison is numeric (components as integers, trailing zero components dropped: an MSI's 0.1.11.0 equals 0.1.11).
#                                                                          DisplayVersion is printed for the previous install too.
#   registry_metadata.ps1 -Mode Removed -InstallDir <dir> [-WaitSeconds 120]
#                                                                          after the uninstall: the product key must be gone (and must have been seen); the vendor key must be
#                                                                          gone unless it still holds another subkey or value; lists what is left of the install folder (INFO)
#
# The key is Software\<publisher>\<productName>, as the Tauri NSIS template writes it. Pass a switch with the colon form (-CheckDefault:($x -notlike '*.msi')): an array of
# strings that start with a dash is bound by position, not by name.
param(
  [Parameter(Mandatory = $true)][ValidateSet('Identity', 'Present', 'Removed')][string]$Mode,
  [string]$InstallDir,
  [string]$Label = 'install',
  [switch]$CheckDefault,
  [string]$Installer,
  [ValidateSet('InstalledAndConf', 'Installed')][string]$IdentityFrom = 'InstalledAndConf',
  [int]$WaitSeconds = 120,
  [string]$Conf = (Join-Path $PSScriptRoot '..\..\deploy\launcher\src-tauri\tauri.conf.json')
)
$ErrorActionPreference = 'Stop'

function Get-ConfIdentity {
  $c = Get-Content -LiteralPath $Conf -Raw -Encoding UTF8 | ConvertFrom-Json
  $publisher = [string]$c.bundle.publisher
  $product = [string]$c.productName
  if (-not $publisher) { throw "bundle.publisher is empty in $Conf" }
  if (-not $product) { throw "productName is empty in $Conf" }
  $version = [string]$c.version
  $commit = 'unknown'
  try { $g = (& git -C (Split-Path -Parent (Resolve-Path -LiteralPath $Conf).Path) rev-parse HEAD 2>$null); if ($LASTEXITCODE -eq 0 -and $g) { $commit = [string]$g } } catch { }
  # the command exits non-zero outside a repository (or on 'dubious ownership'): the step wrapper ends with `exit $LASTEXITCODE`, which would fail a step whose script succeeded
  $global:LASTEXITCODE = 0
  [pscustomobject]@{ Publisher = $publisher; Product = $product; Version = $version; Source = "tauri.conf.json ($Conf) of the checkout at commit $commit" }
}

# The product the installer says it installed: its own entry under Uninstall (NSIS: DisplayName = productName, Publisher = publisher; MSI: the same from the package).
function Get-InstalledIdentity([string]$Dir, [string]$ProductHint) {
  $roots = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'
  $all = @()
  foreach ($r in $roots) {
    if (-not (Test-Path -LiteralPath $r)) { continue }
    foreach ($k in @(Get-ChildItem -LiteralPath $r -ErrorAction SilentlyContinue)) {
      $p = Get-ItemProperty -LiteralPath $k.PSPath -ErrorAction SilentlyContinue
      if (-not $p) { continue }
      $all += [pscustomobject]@{ Path = $k.Name; DisplayName = [string]$p.DisplayName; Publisher = [string]$p.Publisher; Version = [string]$p.DisplayVersion; Locations = ((@([string]$p.InstallLocation, [string]$p.UninstallString, [string]$p.DisplayIcon)) -join '|').ToLowerInvariant() }
    }
  }
  $needle = $Dir.TrimEnd('\').ToLowerInvariant()
  $hits = @($all | Where-Object { $needle -and $_.Locations.Contains($needle) })
  if ($hits.Count -eq 0) { $hits = @($all | Where-Object { $ProductHint -and $_.DisplayName -ceq $ProductHint }) }
  $ids = @($hits | ForEach-Object { "$($_.Publisher)|$($_.DisplayName)" } | Sort-Object -Unique)
  if ($ids.Count -ne 1) { throw "expected exactly one installed product entry for '$Dir' under Uninstall, found $($ids.Count): [$($hits | ForEach-Object { $_.Path + ' (' + $_.DisplayName + ' / ' + $_.Publisher + ')' })]" }
  if (-not $hits[0].Publisher) { throw "the Uninstall entry $($hits[0].Path) has no Publisher" }
  if (-not $hits[0].DisplayName) { throw "the Uninstall entry $($hits[0].Path) has no DisplayName" }
  $vers = @($hits | ForEach-Object { $_.Version } | Sort-Object -Unique)
  if ($vers.Count -ne 1) { throw "the Uninstall entries of '$($hits[0].DisplayName)' carry different DisplayVersions: [$($hits | ForEach-Object { $_.Path + ' = ' + $_.Version })]" }
  [pscustomobject]@{ Publisher = $hits[0].Publisher; Product = $hits[0].DisplayName; Version = $vers[0]; Source = "the installed product's own Uninstall entry ($($hits[0].Path))" }
}

# Components as integers, trailing zero components dropped (an MSI's 0.1.11.0 equals 0.1.11); not dotted integers: compared as trimmed text.
function Normalize-Version([string]$V) {
  $parts = @()
  foreach ($x in ($V.Trim() -split '\.')) { $n = 0; if (-not [int]::TryParse($x, [ref]$n)) { return $V.Trim() }; $parts += $n }
  while ($parts.Count -gt 1 -and $parts[$parts.Count - 1] -eq 0) { $parts = @($parts[0..($parts.Count - 2)]) }
  return ($parts -join '.')
}

# The version the installer FILE says it is (`..._0.1.11_x64-setup.exe`), else the version in tauri.conf.json.
function Get-ExpectedVersion([string]$InstallerPath, [string]$ConfVersion) {
  if ($InstallerPath) {
    $leaf = Split-Path -Leaf $InstallerPath
    $m = [regex]::Match($leaf, '_(\d+(?:\.\d+){1,3})_')
    if ($m.Success) { return [pscustomobject]@{ Version = $m.Groups[1].Value; Source = "the installer file name '$leaf'" } }
  }
  if (-not $ConfVersion) { throw "no version to compare with: the installer file name has none and version is empty in $Conf" }
  [pscustomobject]@{ Version = $ConfVersion; Source = "the version in tauri.conf.json" }
}

function Get-Keys([string]$Publisher, [string]$Product) {
  [pscustomobject]@{ Publisher = $Publisher; Product = $Product; Vendor = "HKCU:\Software\$Publisher"; ProductKey = "HKCU:\Software\$Publisher\$Product" }
}

# The key as an object, or $null when it does not exist. Anything else that goes wrong reading it (not ItemNotFound) is an error, never "absent".
# The key may be in the middle of being deleted: a read that fails, or on which Test-Path and Get-Item disagree, is tried again a few times first.
function Get-RegKey([string]$Path) {
  for ($try = 1; $true; $try++) {
    $exists = Test-Path -LiteralPath $Path
    $item = $null
    try { $item = Get-Item -LiteralPath $Path -ErrorAction Stop }
    catch [System.Management.Automation.ItemNotFoundException] { $item = $null }
    catch {
      if ($try -lt 5) { Start-Sleep -Milliseconds 300; continue }
      throw "cannot read ${Path}: $($_.Exception.GetType().Name): $($_.Exception.Message)"
    }
    if ($exists -eq [bool]$item) { return $item }
    if ($try -ge 5) { throw "Test-Path ($exists) and Get-Item disagree about $Path" }
    Start-Sleep -Milliseconds 300
  }
}

function Add-Summary([string]$Line) {
  Write-Host $Line
  if ($env:GITHUB_STEP_SUMMARY) { Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $Line -Encoding utf8 }
}

function Same-Dir([string]$A, [string]$B) { return ($A.TrimEnd('\').ToLowerInvariant() -eq $B.TrimEnd('\').ToLowerInvariant()) }

$confId = Get-ConfIdentity
switch ($Mode) {
  'Identity' {
    "identity from $($confId.Source): publisher '$($confId.Publisher)', product '$($confId.Product)'"
  }
  'Present' {
    if (-not $InstallDir) { throw '-InstallDir is required' }
    $inst = Get-InstalledIdentity $InstallDir ($confId.Product)
    "identity from $($confId.Source): publisher '$($confId.Publisher)', product '$($confId.Product)'"
    "identity from $($inst.Source): publisher '$($inst.Publisher)', product '$($inst.Product)'"
    if ($IdentityFrom -eq 'InstalledAndConf') {
      if ($inst.Publisher -cne $confId.Publisher -or $inst.Product -cne $confId.Product) {
        throw "identity mismatch: $($confId.Source) says publisher '$($confId.Publisher)', product '$($confId.Product)'; $($inst.Source) says publisher '$($inst.Publisher)', product '$($inst.Product)'"
      }
    }
    $expected = Get-ExpectedVersion $Installer ($confId.Version)
    "DisplayVersion of $($inst.Source): '$($inst.Version)'; the version expected from $($expected.Source): '$($expected.Version)'"
    if ($IdentityFrom -eq 'InstalledAndConf') {
      if ((Normalize-Version ($inst.Version)) -ne (Normalize-Version ($expected.Version))) {
        throw "version mismatch: $($inst.Source) says DisplayVersion '$($inst.Version)'; $($expected.Source) says '$($expected.Version)': the candidate did not write this installation"
      }
    }
    $id = Get-Keys ($inst.Publisher) ($inst.Product)
    $k = Get-RegKey $id.ProductKey
    if (-not $k) { throw "$($id.ProductKey) does not exist after the $Label (the installer writes the install location there)" }
    $default = [string]$k.GetValue('')
    $names = @($k.GetValueNames()) -join ', '
    "after the ${Label}: $($id.ProductKey) exists; (default) = '$default'; value names: [$names]"
    if ($CheckDefault -and -not (Same-Dir $default $InstallDir)) { throw "the (default) value '$default' is not the install folder '$InstallDir'" }
    if ($IdentityFrom -eq 'InstalledAndConf') {
      "REG_PRODUCT_SEEN=1" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
      "REG_PUBLISHER=$($inst.Publisher)" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
      "REG_PRODUCT=$($inst.Product)" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
    }
  }
  'Removed' {
    if (-not $InstallDir) { throw '-InstallDir is required' }
    if ($env:REG_PRODUCT_SEEN -ne '1' -or -not $env:REG_PUBLISHER -or -not $env:REG_PRODUCT) { throw "the product key was never seen after an install in this job: this check would pass vacuously" }
    $id = Get-Keys ($env:REG_PUBLISHER) ($env:REG_PRODUCT)
    # the NSIS uninstaller copies itself to %TEMP% and returns at once, and removes the keys at the end of its run: wait for the copy to finish
    $end = (Get-Date).AddSeconds($WaitSeconds)
    do {
      $running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { ($_.Path -and ($_.Path -like '*\~nsu*')) -or ($_.ProcessName -like 'Un_*') })
      $k = Get-RegKey $id.ProductKey
      if (-not $running -and -not $k) { break }
      Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $end)
    $k = Get-RegKey $id.ProductKey
    if ($k) { throw "$($id.ProductKey) still exists after the uninstall (its (default) is '$([string]$k.GetValue(''))'): the uninstaller must remove its own installation metadata" }
    "after the uninstall: $($id.ProductKey) is gone"
    $v = Get-RegKey $id.Vendor
    if (-not $v) { "after the uninstall: $($id.Vendor) is gone" }
    else {
      $sub = @($v.GetSubKeyNames()); $val = @($v.GetValueNames())
      if ($sub.Count -eq 0 -and $val.Count -eq 0) { throw "$($id.Vendor) still exists and is empty after the uninstall: it must be removed when nothing else lives under it" }
      "after the uninstall: $($id.Vendor) is kept because it is not empty: subkeys [$($sub -join ', ')], values [$($val -join ', ')]"
    }
    # INFO only: what an old version installed and a later one dropped shows up here, with the real payload
    if (Test-Path -LiteralPath $InstallDir) {
      $left = @(Get-ChildItem -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName.Substring($InstallDir.TrimEnd('\').Length) })
      Add-Summary ("INFO left under the install folder after the uninstall ({0}): {1} item(s): {2}" -f $InstallDir, $left.Count, ($left -join ' | '))
    } else {
      Add-Summary ("INFO nothing left under the install folder after the uninstall ({0}): the folder is gone" -f $InstallDir)
    }
  }
}
