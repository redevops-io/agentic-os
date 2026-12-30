# wizard.ps1: dot-sourced by install.ps1 and uninstall.ps1. Walks an installer's or uninstaller's own dialogs through UI Automation the way a user
# accepting the defaults does: Next, Install, Finish (and Uninstall, Close), leaving every option at its default except a "Launch/Run" box on the last
# page, which is cleared so the app is first started the way a user starts it (from the Start menu), and an "I accept" licence box, which is ticked
# (a user must tick it to go on; the licence page is captured first). Every new page is dumped (DIR\ax\PREFIX-NN.txt)
# and captured (DIR\shots\PREFIX-NN.png) before anything is pressed, so the auditor sees what a user would have seen.
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
function Invoke-UiAuditWizard {
  param([System.Diagnostics.Process]$Process, [string[]]$ProcessNames, [string]$Out, [string]$Prefix, [int]$TimeoutSec = 900)
  $AE = [System.Windows.Automation.AutomationElement]; $TS = [System.Windows.Automation.TreeScope]; $T = [System.Windows.Automation.Condition]::TrueCondition
  $here = Split-Path -Parent $PSCommandPath
  $axDir = Join-Path $Out 'ax'; New-Item -ItemType Directory -Force -Path $axDir | Out-Null
  $steps = New-Object System.Collections.ArrayList; $seen = @{}; $n = 0; $t0 = Get-Date; $idle = 0
  $order = '^(&?Finish|&?Close|&?Uninstall|&?Install|&?Next\s*>?|I &?Agree|&?Yes|&?OK)$'
  while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
   # A dialog closes between finding it and reading it at every page change (ElementNotAvailableException): such a pass is skipped, not fatal.
   try {
    $pids = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $ProcessNames -contains $_.ProcessName } | ForEach-Object Id)
    if ($Process) { $pids += $Process.Id }
    $wins = @($AE::RootElement.FindAll($TS::Children, $T) | Where-Object { try { $pids -contains $_.Current.ProcessId -and $_.Current.Name } catch { $false } })
    if (-not $wins) {
      # Done when the started process has exited and no window of the named processes is seen for 15 s. The named processes themselves
      # are not awaited: the Windows Installer service (msiexec) stays running for minutes after an install, idle and windowless.
      if ($Process -and $Process.HasExited) { $idle++; if ($idle -ge 15) { break } }
      Start-Sleep 1; continue
    }
    $idle = 0
    $w = $wins[0]
    $els = @($w.FindAll($TS::Descendants, $T))
    $sig = (($els | ForEach-Object { $_.Current.ControlType.ProgrammaticName + ':' + $_.Current.Name }) -join '|')
    if (-not $seen.ContainsKey($sig)) {
      $seen[$sig] = 1; $n++
      $page = "{0}-{1:D2}" -f $Prefix, $n
      $lines = @("window: $($w.Current.Name)") + @($els | Where-Object { $_.Current.Name } | ForEach-Object {
        $s = "[$($_.Current.ControlType.ProgrammaticName -replace 'ControlType\.', '')] $($_.Current.Name)"
        try { $s += " {$($_.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Current.ToggleState)}" } catch {}
        if (-not $_.Current.IsEnabled) { $s += ' (disabled)' }; $s })
      Set-Content -LiteralPath (Join-Path $axDir "$page.txt") -Value $lines -Encoding utf8
      & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here 'screenshot.ps1') -Out $Out -Name $page | Out-Null
      [void]$steps.Add([pscustomobject]@{ page = $page; window = $w.Current.Name; dump = "ax/$page.txt"; shot = "shots/$page.png" })
    }
    $buttons = @($els | Where-Object { $_.Current.ControlType -eq [System.Windows.Automation.ControlType]::Button -and $_.Current.IsEnabled -and $_.Current.Name -match $order })
    if (@($buttons | Where-Object { $_.Current.Name -match '^&?Finish$' })) {
      foreach ($cb in @($els | Where-Object { $_.Current.ControlType -eq [System.Windows.Automation.ControlType]::CheckBox -and $_.Current.Name -match '(Launch|Run|Start)' })) {
        try { $tp = $cb.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern); if ($tp.Current.ToggleState -eq 'On') { $tp.Toggle(); [void]$steps.Add([pscustomobject]@{ action = "cleared '$($cb.Current.Name)'" }) } } catch {}
      }
    }
    foreach ($cb in @($els | Where-Object { $_.Current.ControlType -eq [System.Windows.Automation.ControlType]::CheckBox -and $_.Current.Name -match '^I &?accept' })) {
      try { $tp = $cb.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern); if ($tp.Current.ToggleState -eq 'Off') { $tp.Toggle(); [void]$steps.Add([pscustomobject]@{ action = "ticked '$($cb.Current.Name)'" }) } } catch {}
    }
    $pick = $null
    foreach ($rx in @('^&?Finish$', '^&?Close$', '^&?Uninstall$', '^&?Install$', '^&?Next\s*>?$', '^I &?Agree$', '^&?Yes$', '^&?OK$')) {
      $pick = @($buttons | Where-Object { $_.Current.Name -match $rx })[0]; if ($pick) { break }
    }
    if ($pick) {
      $name = $pick.Current.Name
      try { $pick.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); [void]$steps.Add([pscustomobject]@{ action = "pressed '$name'"; window = $w.Current.Name }) }
      catch { [void]$steps.Add([pscustomobject]@{ action = "could not press '$name': $($_.Exception.Message)" }) }
      Start-Sleep 2
    } else { Start-Sleep 1 }
   } catch { [void]$steps.Add([pscustomobject]@{ note = "a pass skipped: $($_.Exception.Message)" }); Start-Sleep 1 }
  }
  $timedOut = ((Get-Date) - $t0).TotalSeconds -ge $TimeoutSec
  return [pscustomobject]@{ pages = $n; steps = $steps; timed_out = $timedOut }
}
