# Writes every table of an MSI (columns and rows, as text) and its summary information to a JSON file, through the Windows Installer COM object.
# Read-only (the database is opened read-only). Stream columns (Binary.Data, Icon.Data, the cabinets) are not read here: windows_msi_tables.py hashes them with 7-Zip.
param([Parameter(Mandatory = $true)][string]$Msi, [Parameter(Mandatory = $true)][string]$Out)
$ErrorActionPreference = 'Stop'
trap { Write-Error ("msi_tables_dump.ps1 failed: $($_.Exception.Message) at line $($_.InvocationInfo.ScriptLineNumber): $($_.InvocationInfo.Line.Trim())"); exit 1 }
function Call($o, $name, $a) { $o.GetType().InvokeMember($name, 'InvokeMethod', $null, $o, $a) }
function Prop($o, $name, $a) { $o.GetType().InvokeMember($name, 'GetProperty', $null, $o, $a) }
$path = (Resolve-Path -LiteralPath $Msi).Path
$wi = New-Object -ComObject WindowsInstaller.Installer
$db = Call $wi 'OpenDatabase' @($path, 0)          # 0 = msiOpenDatabaseModeReadOnly
$names = @()
$view = Call $db 'OpenView' @('SELECT `Name` FROM `_Tables`')
Call $view 'Execute' @() | Out-Null
while ($true) { $r = Call $view 'Fetch' @(); if ($null -eq $r) { break }; $names += [string](Prop $r 'StringData' @(1)) }
Call $view 'Close' @() | Out-Null
$tables = [ordered]@{}
foreach ($t in ($names | Sort-Object)) {
  $v = Call $db 'OpenView' @("SELECT * FROM ``$t``")
  Call $v 'Execute' @() | Out-Null
  $ci = Prop $v 'ColumnInfo' @(0)                   # a property with a parameter: 0 = msiColumnInfoNames
  $n = [int](Prop $ci 'FieldCount' @())
  $cols = @(); for ($i = 1; $i -le $n; $i++) { $cols += [string](Prop $ci 'StringData' @($i)) }
  $rows = @()
  while ($true) {
    $r = Call $v 'Fetch' @(); if ($null -eq $r) { break }
    $row = @(); for ($i = 1; $i -le $n; $i++) { try { $row += [string](Prop $r 'StringData' @($i)) } catch { $row += '<stream>' } }
    $rows += , $row
  }
  Call $v 'Close' @() | Out-Null
  $tables[$t] = [ordered]@{ columns = $cols; rows = $rows }
}
$si = Prop $db 'SummaryInformation' @(0)
$summary = [ordered]@{}
foreach ($k in 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 19) { try { $summary["$k"] = [string](Prop $si 'Property' @($k)) } catch { $summary["$k"] = '<none>' } }
[ordered]@{ tables = $tables; summary = $summary } | ConvertTo-Json -Depth 8 -Compress | Set-Content -LiteralPath $Out -Encoding UTF8
