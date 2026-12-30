# wizard.ps1: dot-sourced by install.ps1 and uninstall.ps1. Walks an installer's or uninstaller's own dialogs through UI Automation the way a user
# accepting the defaults does: Next, Install, Finish (and Uninstall, Close), leaving every option at its default except a "Launch/Run" box on the last
# page, which is cleared so the app is first started the way a user starts it (from the Start menu), and an "I accept" licence box, which is ticked
# (a user must tick it to go on; the licence page is captured first). Every new page is dumped (DIR\ax\PREFIX-NN.txt)
# and captured (DIR\shots\PREFIX-NN.png, and the dialog by itself in PREFIX-NN-window.png) before anything is pressed, so the auditor sees what a user would have seen.
#
# MSI (WiX) and NSIS dialogs are plain Win32 controls. Through the .NET UI Automation client on Windows 11 on Arm they come back as [Pane]
# with no Invoke or Toggle pattern, so a control is recognised by its Win32 class ("Button") and button style as well as by its control type,
# and pressed with InvokePattern/TogglePattern when it has one, else with BM_CLICK posted to its own window (what a mouse click on it sends).
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
if (-not ('UiAudit.Win' -as [type])) {
  Add-Type -Namespace UiAudit -Name Win -MemberDefinition @'
[DllImport("user32.dll")] public static extern int GetWindowLong(System.IntPtr h, int i);
[DllImport("user32.dll")] public static extern System.IntPtr SendMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);
[DllImport("user32.dll")] public static extern bool PostMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);
[DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr h);
[DllImport("user32.dll")] public static extern System.IntPtr GetParent(System.IntPtr h);
[DllImport("user32.dll")] public static extern int GetDlgCtrlID(System.IntPtr h);
'@
}
function Get-UiAuditKind($e) {
  # 'button', 'checkbox' or '', from the UIA control type, else from the Win32 class and button style (BS_CHECKBOX 2, BS_AUTOCHECKBOX 3, 3-state 5/6)
  $c = $e.Current
  if ($c.ControlType -eq [System.Windows.Automation.ControlType]::CheckBox) { return 'checkbox' }
  if ($c.ControlType -eq [System.Windows.Automation.ControlType]::Button) { return 'button' }
  if ($c.NativeWindowHandle -ne 0 -and $c.ClassName -eq 'Button') {
    $style = [UiAudit.Win]::GetWindowLong([IntPtr]$c.NativeWindowHandle, -16) -band 0x0F
    if (@(2, 3, 5, 6) -contains $style) { return 'checkbox' }
    if (@(0, 1, 11) -contains $style) { return 'button' }
  }
  return ''
}
function Get-UiAuditChecked($e) {
  try { return ($e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Current.ToggleState -eq 'On') } catch {}
  $h = [IntPtr]$e.Current.NativeWindowHandle
  if ($h -ne [IntPtr]::Zero) { return ([UiAudit.Win]::SendMessage($h, 0x00F0, [IntPtr]::Zero, [IntPtr]::Zero).ToInt64() -eq 1) }   # BM_GETCHECK
  return $null
}
function Invoke-UiAuditPress($e, $top, [switch]$Command) {
  # presses the control; returns how. -Command: WM_COMMAND/BN_CLICKED to the button's parent dialog, what the dialog receives when the button is
  # clicked; unlike BM_CLICK it does not depend on the dialog being the active window (used when a press left the page unchanged)
  if ($Command) {
    $h = [IntPtr]$e.Current.NativeWindowHandle; $parent = [UiAudit.Win]::GetParent($h); $id = [UiAudit.Win]::GetDlgCtrlID($h)
    if ($h -eq [IntPtr]::Zero -or $parent -eq [IntPtr]::Zero -or $id -le 0) { throw 'no window handle, parent or control id for WM_COMMAND' }
    [void][UiAudit.Win]::PostMessage($parent, 0x0111, [IntPtr]$id, $h)                                                               # WM_COMMAND, BN_CLICKED (0) << 16 | id
    return "WM_COMMAND id $id"
  }
  try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); return 'InvokePattern' } catch {}
  try { $e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Toggle(); return 'TogglePattern' } catch {}
  $h = [IntPtr]$e.Current.NativeWindowHandle
  if ($h -eq [IntPtr]::Zero) { throw 'no pattern and no window handle' }
  if ($top) { [void][UiAudit.Win]::SetForegroundWindow([IntPtr]$top.Current.NativeWindowHandle) }
  [void][UiAudit.Win]::PostMessage($h, 0x00F5, [IntPtr]::Zero, [IntPtr]::Zero)                                                        # BM_CLICK
  return 'BM_CLICK'
}
function Invoke-UiAuditWizard {
  # -TitleMatch: windows whose title matches are followed whatever their process (an NSIS uninstaller re-launches itself from a temporary copy)
  # -SetBoxes: @{ 'REGEX' = $true|$false }: an enabled checkbox whose name matches REGEX is set to that state before a button is pressed on its page
  # (e.g. the NSIS uninstaller's "Delete the application data" box); its state is read back and recorded
  param([System.Diagnostics.Process]$Process, [string[]]$ProcessNames, [string]$Out, [string]$Prefix, [int]$TimeoutSec = 900, [string]$TitleMatch = '',
        [hashtable]$SetBoxes = @{})
  $AE = [System.Windows.Automation.AutomationElement]; $TS = [System.Windows.Automation.TreeScope]; $T = [System.Windows.Automation.Condition]::TrueCondition
  $here = Split-Path -Parent $PSCommandPath
  $axDir = Join-Path $Out 'ax'; New-Item -ItemType Directory -Force -Path $axDir | Out-Null
  $steps = New-Object System.Collections.ArrayList; $seen = @{}; $n = 0; $t0 = Get-Date; $idle = 0; $tries = @{}
  while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
   # A dialog closes between finding it and reading it at every page change (ElementNotAvailableException): such a pass is skipped, not fatal.
   try {
    $pids = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $ProcessNames -contains $_.ProcessName } | ForEach-Object Id)
    if ($Process) { $pids += $Process.Id }
    $wins = @($AE::RootElement.FindAll($TS::Children, $T) | Where-Object { try { $_.Current.Name -and ($pids -contains $_.Current.ProcessId -or ($TitleMatch -and $_.Current.Name -match $TitleMatch)) } catch { $false } })
    if (-not $wins) {
      # Done when the started process has exited and no window of the named processes is seen for 15 s. The named processes themselves
      # are not awaited: the Windows Installer service (msiexec) stays running for minutes after an install, idle and windowless.
      if ($Process -and $Process.HasExited) { $idle++; if ($idle -ge 30) { break } }
      Start-Sleep 1; continue
    }
    $idle = 0
    $w = $wins[0]
    $els = @($w.FindAll($TS::Descendants, $T))
    $kind = @($els | ForEach-Object { Get-UiAuditKind $_ })
    $idx = 0..($els.Count - 1)
    $sig = (($idx | ForEach-Object { "$($kind[$_]):$($els[$_].Current.Name -replace '\d+', '#'):$($els[$_].Current.IsEnabled)" }) -join '|')   # digits do not make a page new (a progress page's percentage)
    if (-not $seen.ContainsKey($sig)) {
      $seen[$sig] = 1; $n++
      $page = "{0}-{1:D2}" -f $Prefix, $n
      $lines = @("window: $($w.Current.Name)") + @($idx | Where-Object { $els[$_].Current.Name } | ForEach-Object {
        $e = $els[$_]; $s = "[$($e.Current.ControlType.ProgrammaticName -replace 'ControlType\.', '')] $($e.Current.Name)"
        if ($kind[$_]) { $s += " <$($kind[$_])>" }
        if ($kind[$_] -eq 'checkbox') { $s += " {checked=$(Get-UiAuditChecked $e)}" }
        if (-not $e.Current.IsEnabled) { $s += ' (disabled)' }; $s })
      Set-Content -LiteralPath (Join-Path $axDir "$page.txt") -Value $lines -Encoding utf8
      & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here 'screenshot.ps1') -Out $Out -Name $page -Handle $w.Current.NativeWindowHandle | Out-Null
      [void]$steps.Add([pscustomobject]@{ page = $page; window = $w.Current.Name; dump = "ax/$page.txt"; shot = "shots/$page.png" })
    }
    $buttons = @($idx | Where-Object { $kind[$_] -eq 'button' -and $els[$_].Current.IsEnabled } | ForEach-Object { $els[$_] })
    $boxes = @($idx | Where-Object { $kind[$_] -eq 'checkbox' -and $els[$_].Current.IsEnabled } | ForEach-Object { $els[$_] })
    if (@($buttons | Where-Object { $_.Current.Name -match '^&?Finish$' })) {
      foreach ($cb in @($boxes | Where-Object { $_.Current.Name -match '(Launch|Run|Start)' })) {
        if ((Get-UiAuditChecked $cb) -eq $true) { $how = Invoke-UiAuditPress $cb $w; Start-Sleep -Milliseconds 700
          [void]$steps.Add([pscustomobject]@{ action = "cleared '$($cb.Current.Name)' ($how); now checked=$(Get-UiAuditChecked $cb)" }) }
      }
    }
    foreach ($cb in @($boxes | Where-Object { $_.Current.Name -match '^I &?accept' })) {
      if ((Get-UiAuditChecked $cb) -eq $false) { $how = Invoke-UiAuditPress $cb $w; Start-Sleep -Milliseconds 700
        [void]$steps.Add([pscustomobject]@{ action = "ticked '$($cb.Current.Name)' ($how); now checked=$(Get-UiAuditChecked $cb)" }) }
    }
    foreach ($rxBox in @($SetBoxes.Keys)) {
      foreach ($cb in @($boxes | Where-Object { $_.Current.Name -match $rxBox })) {
        $want = [bool]$SetBoxes[$rxBox]
        if ((Get-UiAuditChecked $cb) -ne $want) { $how = Invoke-UiAuditPress $cb $w; Start-Sleep -Milliseconds 700
          [void]$steps.Add([pscustomobject]@{ action = "set '$($cb.Current.Name)' to checked=$want ($how); now checked=$(Get-UiAuditChecked $cb)" }) }
        elseif (-not $tries.ContainsKey("box|$rxBox|$sig")) { $tries["box|$rxBox|$sig"] = 1
          [void]$steps.Add([pscustomobject]@{ action = "'$($cb.Current.Name)' already checked=$want; left as it is" }) }
      }
    }
    $pick = $null
    foreach ($rx in @('^&?Finish$', '^&?Close$', '^&?Uninstall$', '^&?Install$', '^&?Next\s*>?$', '^I &?Agree$', '^&?Yes$', '^&?OK$')) {
      $pick = @($buttons | Where-Object { $_.Current.Name -match $rx })[0]; if ($pick) { break }
    }
    if ($pick) {
      $name = $pick.Current.Name
      $key = "$sig|$name"; $tries[$key] = 1 + [int]$tries[$key]
      try { $how = if ($tries[$key] -le 2) { Invoke-UiAuditPress $pick $w } else { Invoke-UiAuditPress $pick $w -Command }; [void]$steps.Add([pscustomobject]@{ action = "pressed '$name' ($how)"; window = $w.Current.Name }) }
      catch { [void]$steps.Add([pscustomobject]@{ action = "could not press '$name': $($_.Exception.Message)" }) }
      Start-Sleep 3
    } else { Start-Sleep 1 }
   } catch { [void]$steps.Add([pscustomobject]@{ note = "a pass skipped: $($_.Exception.Message)" }); Start-Sleep 1 }
  }
  $timedOut = ((Get-Date) - $t0).TotalSeconds -ge $TimeoutSec
  $started = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { try { $_.StartTime -ge $t0 } catch { $false } } | ForEach-Object ProcessName | Sort-Object -Unique)
  [void]$steps.Add([pscustomobject]@{ note = "processes started since the wizard began and still running: $($started -join ', ')" })
  return [pscustomobject]@{ pages = $n; steps = $steps; timed_out = $timedOut }
}
