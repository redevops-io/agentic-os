# The installation metadata a Windows installer writes to the registry, checked on the installers the candidate acceptance run is given.
# Called by .github/workflows/desktop-candidate-acceptance.yml (Windows candidate job); Windows PowerShell 5.1 or PowerShell 7.
#
#   registry_metadata.ps1 -Mode Identity                                   read the publisher and product name from tauri.conf.json (fails when either is empty)
#   registry_metadata.ps1 -Mode Present -InstallDir <dir> [-Label <text>] [-CheckDefault]
#                                                                          the product key must exist now (so the later check cannot pass vacuously); print its (default);
#                                                                          with -CheckDefault (the NSIS setups) it must equal the install folder; records that it was seen
#   registry_metadata.ps1 -Mode Removed -InstallDir <dir>                  after the uninstall: the product key must be gone (and must have been seen); the vendor key must be
#                                                                          gone unless it still holds another subkey or value; lists what is left of the install folder (INFO)
#
# The key names come from deploy/launcher/src-tauri/tauri.conf.json (bundle.publisher, productName): Software\<publisher>\<productName>, as the Tauri NSIS template writes it.
param(
  [Parameter(Mandatory = $true)][ValidateSet('Identity', 'Present', 'Removed')][string]$Mode,
  [string]$InstallDir,
  [string]$Label = 'install',
  [switch]$CheckDefault,
  [string]$Conf = (Join-Path $PSScriptRoot '..\..\deploy\launcher\src-tauri\tauri.conf.json')
)
$ErrorActionPreference = 'Stop'

function Get-Identity {
  $c = Get-Content -LiteralPath $Conf -Raw -Encoding UTF8 | ConvertFrom-Json
  $publisher = [string]$c.bundle.publisher
  $product = [string]$c.productName
  if (-not $publisher) { throw "bundle.publisher is empty in $Conf" }
  if (-not $product) { throw "productName is empty in $Conf" }
  [pscustomobject]@{ Publisher = $publisher; Product = $product; Vendor = "HKCU:\Software\$publisher"; ProductKey = "HKCU:\Software\$publisher\$product" }
}

# The key as an object, or $null when it does not exist. Anything else that goes wrong reading it (not ItemNotFound) is an error, never "absent".
function Get-RegKey([string]$Path) {
  $exists = Test-Path -LiteralPath $Path
  $item = $null
  try { $item = Get-Item -LiteralPath $Path -ErrorAction Stop }
  catch [System.Management.Automation.ItemNotFoundException] { $item = $null }
  catch { throw "cannot read ${Path}: $($_.Exception.GetType().Name): $($_.Exception.Message)" }
  if ($exists -ne [bool]$item) { throw "Test-Path ($exists) and Get-Item disagree about $Path" }
  return $item
}

function Add-Summary([string]$Line) {
  Write-Host $Line
  if ($env:GITHUB_STEP_SUMMARY) { Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $Line -Encoding utf8 }
}

function Same-Dir([string]$A, [string]$B) { return ($A.TrimEnd('\').ToLowerInvariant() -eq $B.TrimEnd('\').ToLowerInvariant()) }

$id = Get-Identity
switch ($Mode) {
  'Identity' {
    "publisher '$($id.Publisher)', product '$($id.Product)'; product key $($id.ProductKey); vendor key $($id.Vendor)"
  }
  'Present' {
    if (-not $InstallDir) { throw '-InstallDir is required' }
    $k = Get-RegKey $id.ProductKey
    if (-not $k) { throw "$($id.ProductKey) does not exist after the $Label (the installer writes the install location there)" }
    $default = [string]$k.GetValue('')
    $names = @($k.GetValueNames()) -join ', '
    "after the ${Label}: $($id.ProductKey) exists; (default) = '$default'; value names: [$names]"
    if ($CheckDefault -and -not (Same-Dir $default $InstallDir)) { throw "the (default) value '$default' is not the install folder '$InstallDir'" }
    "REG_PRODUCT_SEEN=1" | Out-File -FilePath $env:GITHUB_ENV -Append -Encoding utf8
  }
  'Removed' {
    if (-not $InstallDir) { throw '-InstallDir is required' }
    if ($env:REG_PRODUCT_SEEN -ne '1') { throw "the product key was never seen after an install in this job: this check would pass vacuously" }
    # the NSIS uninstaller copies itself to %TEMP% and returns at once, and removes the keys at the end of its run: wait for the copy to finish (up to 2 minutes)
    $end = (Get-Date).AddSeconds(120)
    do {
      $running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and ($_.Path -like "$env:TEMP\~nsu*") })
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
