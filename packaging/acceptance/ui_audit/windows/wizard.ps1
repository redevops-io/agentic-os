# wizard.ps1: dot-sourced by install.ps1 and uninstall.ps1. Walks an installer's or uninstaller's own dialogs through UI Automation the way a user
# accepting the defaults does: Next, Install, Finish (and Uninstall, Close), leaving every option at its default except a "Launch/Run" box on the last
# page, which is cleared so the app is first started the way a user starts it (from the Start menu), and an "I accept" licence box, which is ticked
# (a user must tick it to go on; the licence page is captured first). Every new page is dumped (DIR\ax\PREFIX-NN.txt)
# and captured (DIR\shots\PREFIX-NN.png) before anything is pressed, so the auditor sees what a user would have seen.
#
# NSIS dialogs expose their Win32 buttons and check boxes to UI Automation as Pane elements of class "Button", with no Invoke or Toggle pattern.
# Such an element is classed by its window style (BS_CHECKBOX, BS_AUTOCHECKBOX, BS_3STATE, BS_AUTO3STATE: a check box; a group box is skipped;
# anything else: a button); its state is read with BM_GETCHECK. A button is pressed by posting WM_COMMAND/BN_CLICKED with its control id to its
# parent dialog, which is what a click produces and works whether or not the dialog is the active window (BM_CLICK does not: it is ignored by an
# inactive dialog). A check box is set with BM_SETCHECK, then the same notification is posted. The dump marks each element's kind and state.
# A progress page is captured once per message, not once per percentage: digits do not make a page new.
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
if (-not ('UiAudit.Btn' -as [type])) {
  Add-Type -Namespace UiAudit -Name Btn -MemberDefinition @'
[DllImport("user32.dll")] public static extern int GetWindowLong(System.IntPtr h, int i);
[DllImport("user32.dll")] public static extern System.IntPtr SendMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);
[DllImport("user32.dll")] public static extern bool PostMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);
[DllImport("user32.dll")] public static extern int GetDlgCtrlID(System.IntPtr h);
[DllImport("user32.dll")] public static extern System.IntPtr GetParent(System.IntPtr h);
'@
}
function Get-UiAuditKind($e) {
  $ct = $e.Current.ControlType
  if ($ct -eq [System.Windows.Automation.ControlType]::Button) { return 'button' }
  if ($ct -eq [System.Windows.Automation.ControlType]::CheckBox) { return 'checkbox' }
  if ($e.Current.ClassName -eq 'Button' -and $e.Current.NativeWindowHandle) {
    $style = [UiAudit.Btn]::GetWindowLong([IntPtr]$e.Current.NativeWindowHandle, -16) -band 0xF
    if (@(2, 3, 5, 6) -contains $style) { return 'checkbox' }
    if ($style -eq 7) { return 'group' }
    return 'button'
  }
  return ''
}
function Get-UiAuditCheck($e) {
  try { return "$($e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Current.ToggleState)" } catch {}
  if ($e.Current.NativeWindowHandle) {
    $s = [int][UiAudit.Btn]::SendMessage([IntPtr]$e.Current.NativeWindowHandle, 0x00F0, [IntPtr]::Zero, [IntPtr]::Zero)   # BM_GETCHECK
    return @('Off', 'On', 'Indeterminate')[[Math]::Min([Math]::Max($s, 0), 2)]
  }
  return ''
}
function Send-UiAuditClicked([IntPtr]$h) {
  $id = [UiAudit.Btn]::GetDlgCtrlID($h); $parent = [UiAudit.Btn]::GetParent($h)
  if (-not $id -or $parent -eq [IntPtr]::Zero) { return $false }
  return [UiAudit.Btn]::PostMessage($parent, 0x0111, [IntPtr]($id -band 0xFFFF), $h)                    # WM_COMMAND, BN_CLICKED (0) in the high word
}
function Invoke-UiAuditPress($e) {
  try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); return 'invoke' } catch {}
  if ($e.Current.NativeWindowHandle -and (Send-UiAuditClicked ([IntPtr]$e.Current.NativeWindowHandle))) { return 'WM_COMMAND' }
  throw 'no Invoke pattern and no window handle'
}
function Set-UiAuditCheck($e, [string]$want) {
  try { $tp = $e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern); if ("$($tp.Current.ToggleState)" -ne $want) { $tp.Toggle() }; return 'toggle' } catch {}
  if (-not $e.Current.NativeWindowHandle) { throw 'no Toggle pattern and no window handle' }
  $h = [IntPtr]$e.Current.NativeWindowHandle
  [void][UiAudit.Btn]::SendMessage($h, 0x00F1, [IntPtr]$(if ($want -eq 'On') { 1 } else { 0 }), [IntPtr]::Zero)   # BM_SETCHECK
  [void](Send-UiAuditClicked $h)
  return 'BM_SETCHECK'
}
function Invoke-UiAuditWizard {
  param([System.Diagnostics.Process]$Process, [string[]]$ProcessNames, [string]$Out, [string]$Prefix, [int]$TimeoutSec = 900)
  $AE = [System.Windows.Automation.AutomationElement]; $TS = [System.Windows.Automation.TreeScope]; $T = [System.Windows.Automation.Condition]::TrueCondition
  $here = Split-Path -Parent $PSCommandPath
  $axDir = Join-Path $Out 'ax'; New-Item -ItemType Directory -Force -Path $axDir | Out-Null
  $steps = New-Object System.Collections.ArrayList; $seen = @{}; $n = 0; $t0 = Get-Date
  # Only processes of this desktop session: the Windows Installer service (msiexec.exe in session 0) stays running for minutes after the
  # wizard closes, and would otherwise hold the walk until its timeout.
  $session = (Get-Process -Id $PID).SessionId
  $goneSince = $null
  $order = '^(&?Finish|&?Close|&?Uninstall|&?Install|&?Next\s*>?|I &?Agree|&?Yes|&?OK)$'
  while (((Get-Date) - $t0).TotalSeconds -lt $TimeoutSec) {
    $pids = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $ProcessNames -contains $_.ProcessName -and $_.SessionId -eq $session } | ForEach-Object Id)
    if ($Process) { $pids += $Process.Id }
    $wins = @($AE::RootElement.FindAll($TS::Children, $T) | Where-Object { $pids -contains $_.Current.ProcessId -and $_.Current.Name })
    if (-not $wins) {
      # The walk ends only when the started process has exited and none of the named ones has been seen for 10 s: an NSIS uninstaller
      # starts its temporary copy (Un.exe) and exits at once, so for a moment neither exists.
      if ($Process -and $Process.HasExited -and -not (Get-Process -ErrorAction SilentlyContinue | Where-Object { $ProcessNames -contains $_.ProcessName -and $_.SessionId -eq $session })) {
        if (-not $goneSince) { $goneSince = Get-Date } elseif (((Get-Date) - $goneSince).TotalSeconds -ge 10) { break }
      } else { $goneSince = $null }
      Start-Sleep 1; continue
    }
    $goneSince = $null
    $w = $wins[0]
    $els = @($w.FindAll($TS::Descendants, $T))
    $kinds = @{}; foreach ($e in $els) { $kinds[$e] = Get-UiAuditKind $e }
    $sig = (($els | ForEach-Object { $_.Current.ControlType.ProgrammaticName + ':' + ($_.Current.Name -replace '\d+', '#') + ':' + $_.Current.IsEnabled }) -join '|')
    if (-not $seen.ContainsKey($sig)) {
      $seen[$sig] = 1; $n++
      $page = "{0}-{1:D2}" -f $Prefix, $n
      $lines = @("window: $($w.Current.Name)") + @($els | Where-Object { $_.Current.Name } | ForEach-Object {
        $k = $kinds[$_]
        $s = "[$($_.Current.ControlType.ProgrammaticName -replace 'ControlType\.', '')$(if ($k -and $_.Current.ControlType -eq [System.Windows.Automation.ControlType]::Pane) { " $k" })] $($_.Current.Name)"
        if ($k -eq 'checkbox') { $s += " {$(Get-UiAuditCheck $_)}" }
        if (-not $_.Current.IsEnabled) { $s += ' (disabled)' }; $s })
      Set-Content -LiteralPath (Join-Path $axDir "$page.txt") -Value $lines -Encoding utf8
      & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here 'screenshot.ps1') -Out $Out -Name $page | Out-Null
      [void]$steps.Add([pscustomobject]@{ page = $page; window = $w.Current.Name; dump = "ax/$page.txt"; shot = "shots/$page.png" })
    }
    $buttons = @($els | Where-Object { $kinds[$_] -eq 'button' -and $_.Current.IsEnabled -and -not $_.Current.IsOffscreen -and $_.Current.Name -match $order })
    $boxes = @($els | Where-Object { $kinds[$_] -eq 'checkbox' -and $_.Current.IsEnabled })
    if (@($buttons | Where-Object { $_.Current.Name -match '^&?Finish$' })) {
      foreach ($cb in @($boxes | Where-Object { $_.Current.Name -match '(Launch|Run|Start)' })) {
        try { if ((Get-UiAuditCheck $cb) -eq 'On') { $how = Set-UiAuditCheck $cb 'Off'; Start-Sleep -Milliseconds 500; [void]$steps.Add([pscustomobject]@{ action = "cleared '$($cb.Current.Name)' ($how)"; now = (Get-UiAuditCheck $cb) }) } } catch {}
      }
    }
    foreach ($cb in @($boxes | Where-Object { $_.Current.Name -match '^I &?accept' })) {
      try { if ((Get-UiAuditCheck $cb) -eq 'Off') { $how = Set-UiAuditCheck $cb 'On'; Start-Sleep -Milliseconds 500; [void]$steps.Add([pscustomobject]@{ action = "ticked '$($cb.Current.Name)' ($how)"; now = (Get-UiAuditCheck $cb) }) } } catch {}
    }
    $pick = $null
    foreach ($rx in @('^&?Finish$', '^&?Close$', '^&?Uninstall$', '^&?Install$', '^&?Next\s*>?$', '^I &?Agree$', '^&?Yes$', '^&?OK$')) {
      $pick = @($buttons | Where-Object { $_.Current.Name -match $rx })[0]; if ($pick) { break }
    }
    if ($pick) {
      $name = $pick.Current.Name
      try { $how = Invoke-UiAuditPress $pick; [void]$steps.Add([pscustomobject]@{ action = "pressed '$name' ($how)"; window = $w.Current.Name }) }
      catch { [void]$steps.Add([pscustomobject]@{ action = "could not press '$name': $($_.Exception.Message)" }) }
      Start-Sleep 2
    } else { Start-Sleep 1 }
  }
  $timedOut = ((Get-Date) - $t0).TotalSeconds -ge $TimeoutSec
  return [pscustomobject]@{ pages = $n; steps = $steps; timed_out = $timedOut }
}
