# The uninstaller of THIS product, after its NSIS setup ran: found through the product's own entry in the Windows uninstall registry (the one the NSIS script writes under
# the product name), not by searching Program Files for any file called uninstall.exe (that finds 7-Zip's first). It must sit next to the product's sidecar.
# Prints the full path. Fails (non-zero) when there is not exactly one such entry, or the file is not where it says, or is not called uninstall.exe, or the sidecar is not beside it.
param([Parameter(Mandatory = $true)][string]$ProductName, [string]$Sidecar = 'redevops-sidecar.exe')
$ErrorActionPreference = 'Stop'
$roots = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall', 'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'
$found = @()
foreach ($r in $roots) {
  $k = Join-Path $r $ProductName
  if (Test-Path -LiteralPath $k) {
    $p = Get-ItemProperty -LiteralPath $k
    if ($p.UninstallString) { $found += [pscustomobject]@{ Key = $k; Path = ($p.UninstallString.Trim() -replace '^"([^"]+)".*$', '$1') } }
  }
}
if ($found.Count -ne 1) { throw "expected one uninstall entry for '$ProductName', found $($found.Count): $($found.Key -join ', ')" }
$un = $found[0].Path
if (-not (Test-Path -LiteralPath $un -PathType Leaf)) { throw "the uninstall entry names $un, which is not a file" }
if ((Split-Path $un -Leaf) -ne 'uninstall.exe') { throw "the uninstall entry names $un, which is not uninstall.exe" }
if (-not (Test-Path -LiteralPath (Join-Path (Split-Path $un) $Sidecar) -PathType Leaf)) { throw "${Sidecar} is not beside ${un}: this is not the product's installation" }
Write-Output $un
