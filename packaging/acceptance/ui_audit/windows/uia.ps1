# uia.ps1: UI Automation on one top-level window of the audited user's desktop (the launcher window, an installer dialog, Edge). Windows PowerShell 5.1.
# Run it in the interactive session of the account that installed the app (UIPI: an elevated window, such as a per-machine MSI wizard, needs an
# elevated caller). The launcher's web view (WebView2) exposes its page through UI Automation, so its buttons and fields are found by their names.
#
#   uia.ps1 -Out DIR -Tag NAME [-Title REGEX] -Do dump|invoke|toggle|set|setfile|select|expand|focus|keys|close|wait [-Name REGEX] [-Value TEXT] [-ValueFile F] [-Nth N] [-Wait S]
#
#   dump     every named element (control type, name, value, toggle/selection state, enabled, offscreen) -> DIR\ax\NAME.txt
#   invoke   InvokePattern (or SelectionItem; or, for a Win32 dialog button without patterns, WM_COMMAND to its parent) on the Nth element
#            whose name is NAME (exact match first, then regex)
#   toggle | select | expand   the matching pattern;  close   WindowPattern.Close on the window (what the title bar's X does)
#   set      ValuePattern.SetValue(-Value) on the Nth edit or combo box named NAME; the value is never written to the log
#   setfile  the same with the content of -ValueFile (a key: never on a command line, never logged)
#   focus    SetFocus on the element; keys: SendKeys -Value to the window after bringing it to the foreground (and focusing NAME if given)
#   wait     until an element named NAME exists (up to -Wait seconds)
# One-time launch codes (#lc=, #tx=) are redacted in every line written. Output lines also go to stdout.
param([string]$Out = '.', [string]$Tag = 'uia', [string]$Title = '^Agentic Apps R0-prime$', [string]$Do = 'dump', [string]$Name = '',
      [string]$Value = '', [string]$ValueFile = '', [int]$Nth = 0, [int]$Wait = 30)
$ErrorActionPreference = 'Continue'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$axDir = Join-Path $Out 'ax'; New-Item -ItemType Directory -Force -Path $axDir | Out-Null
$log = Join-Path $axDir "$Tag.txt"; Remove-Item $log -ErrorAction SilentlyContinue
$secret = $null
if ($Do -eq 'setfile') { $secret = (Get-Content -LiteralPath $ValueFile -Raw).Trim() }
function L($s) {
  $t = ($s -replace '#(lc|tx)=[A-Za-z0-9_-]+', '#$1=<redacted>')
  if ($secret) { $t = $t.Replace($secret, '<value>') }
  if ($Value -and $Do -eq 'set') { $t = $t.Replace($Value, '<value>') }
  Add-Content -LiteralPath $log -Value $t -Encoding utf8; Write-Output $t
}
$AE = [System.Windows.Automation.AutomationElement]; $TS = [System.Windows.Automation.TreeScope]; $TRUE_ = [System.Windows.Automation.Condition]::TrueCondition
$w = $null
for ($i = 0; $i -lt [Math]::Max($Wait, 1); $i++) {
  $all = $AE::RootElement.FindAll($TS::Children, $TRUE_)
  foreach ($x in $all) { if ($x.Current.Name -match $Title) { $w = $x; break } }
  if ($w) { break }; Start-Sleep 1
}
if (-not $w) { L "no window matching '$Title'; top-level windows: $((($all | ForEach-Object { $_.Current.Name }) | Where-Object { $_ }) -join ' || ')"; exit 3 }
L "window: $($w.Current.Name) pid=$($w.Current.ProcessId) class=$($w.Current.ClassName)"
function Els() { $w.FindAll($TS::Descendants, $TRUE_) }
function Desc($e) {
  $c = $e.Current; $t = $c.ControlType.ProgrammaticName -replace 'ControlType\.', ''; $s = "[$t] $($c.Name)"
  try { $v = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value; if ($v) { if ($c.IsPassword) { $s += " = <password field, $($v.Length) chars>" } else { $s += " = '$v'" } } } catch {}
  try { $tg = $e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Current.ToggleState; $s += " {$tg}" } catch {}
  try { if ($e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Current.IsSelected) { $s += ' {selected}' } } catch {}
  if (-not $c.IsEnabled) { $s += ' (disabled)' }; if ($c.IsOffscreen) { $s += ' (offscreen)' }
  $r = $c.BoundingRectangle; if (-not $r.IsEmpty) { $s += " @$([int]($r.X + $r.Width / 2)),$([int]($r.Y + $r.Height / 2))" }
  return $s
}
function Match() {
  $m = @(Els | Where-Object { $_.Current.Name -eq $Name })
  if (-not $m) { $m = @(Els | Where-Object { $_.Current.Name -match $Name }) }
  return $m
}
switch ($Do) {
  'dump' { foreach ($e in Els) { $n = $e.Current.Name; $ct = $e.Current.ControlType.ProgrammaticName; if ($n -or $ct -match 'Edit|CheckBox|Button|ComboBox') { L (Desc $e) } }; exit 0 }
  'close' {
    try { $w.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Close(); L 'closed (WindowPattern)'; exit 0 } catch { L "no WindowPattern: $($_.Exception.Message)" }
    # what the title bar's X sends: WM_SYSCOMMAND SC_CLOSE to the top-level window
    Add-Type -Namespace UiAudit -Name Close -MemberDefinition '[DllImport("user32.dll")] public static extern bool PostMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);'
    $h = [IntPtr]$w.Current.NativeWindowHandle
    if ($h -eq [IntPtr]::Zero -or -not [UiAudit.Close]::PostMessage($h, 0x0112, [IntPtr]0xF060, [IntPtr]::Zero)) { L 'ERR the window has no handle or refused WM_SYSCOMMAND'; exit 1 }
    L 'closed (WM_SYSCOMMAND SC_CLOSE)'; exit 0
  }
  'wait' { for ($i = 0; $i -lt $Wait; $i++) { $m = Match; if ($m) { L ('found: ' + (Desc $m[0])); exit 0 }; Start-Sleep 1 }; L "no element '$Name' after $Wait s"; exit 1 }
  'keys' {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -Namespace UiAudit -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr h); [DllImport("user32.dll")] public static extern System.IntPtr GetForegroundWindow(); [DllImport("user32.dll")] public static extern void keybd_event(byte v, byte s, uint f, System.UIntPtr e);'
    $h = [IntPtr]$w.Current.NativeWindowHandle; [UiAudit.U]::SetForegroundWindow($h) | Out-Null; Start-Sleep -Milliseconds 300
    if ([UiAudit.U]::GetForegroundWindow() -ne $h) { [UiAudit.U]::keybd_event(0x7E, 0, 0, [UIntPtr]::Zero); [UiAudit.U]::keybd_event(0x7E, 0, 2, [UIntPtr]::Zero); [UiAudit.U]::SetForegroundWindow($h) | Out-Null; Start-Sleep -Milliseconds 400 }
    if ([UiAudit.U]::GetForegroundWindow() -ne $h) { L 'NOT in the foreground; keys not sent'; exit 1 }
    if ($Name) { $m = Match; if ($m) { $m[$Nth].SetFocus(); L ('focused: ' + (Desc $m[$Nth])) } }
    [System.Windows.Forms.SendKeys]::SendWait($Value); L "keys sent ($($Value.Length) characters)"; exit 0
  }
}
# The element is looked for until -Wait seconds have passed: a window that has just opened (WebView2 at first start) can show a blank
# page for some seconds before its content exists.
for ($i = 0; $i -lt [Math]::Max($Wait, 1); $i++) {
  $m = Match
  if ($Do -in @('set', 'setfile')) { $m = @($m | Where-Object { $_.Current.ControlType.ProgrammaticName -match 'Edit|ComboBox' }) }
  if ($m.Count -gt $Nth) { break }
  Start-Sleep 1
}
if ($m.Count -le $Nth) { L "no element '$Name' (#$Nth) after $Wait s; found $($m.Count)"; exit 1 }
$e = $m[$Nth]; L ('target: ' + (Desc $e))
try {
  switch ($Do) {
    'invoke' {
      try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); L 'invoked' }
      catch {
        $h = [IntPtr]$e.Current.NativeWindowHandle
        if ($h -ne [IntPtr]::Zero) {
          # A Win32 dialog button (Windows Installer, NSIS) is exposed as a Pane with no patterns: send its parent the click
          # notification (WM_COMMAND / BN_CLICKED), which is what a mouse click on the button produces.
          Add-Type -Namespace UiAudit -Name W -MemberDefinition '[DllImport("user32.dll")] public static extern int GetDlgCtrlID(System.IntPtr h); [DllImport("user32.dll")] public static extern System.IntPtr GetParent(System.IntPtr h); [DllImport("user32.dll")] public static extern bool PostMessage(System.IntPtr h, uint m, System.IntPtr w, System.IntPtr l);'
          $id = [UiAudit.W]::GetDlgCtrlID($h)
          [UiAudit.W]::PostMessage([UiAudit.W]::GetParent($h), 0x0111, [IntPtr]$id, $h) | Out-Null; L 'pressed (WM_COMMAND)'
        } else { $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); L 'selected' }
      }
    }
    'toggle' { $e.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Toggle(); L ('after: ' + (Desc $e)) }
    'set' { $e.SetFocus(); $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($Value); L ('after: ' + (Desc $e)) }
    'setfile' { $e.SetFocus(); $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($secret); L ('after: ' + (Desc $e)) }
    'select' { $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); L 'selected' }
    'expand' { $e.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Expand(); L 'expanded' }
    'focus' { $e.SetFocus(); L 'focused' }
    default { L "unknown -Do $Do"; exit 2 }
  }
} catch { L "ERR $($_.Exception.Message)"; exit 1 }
exit 0
