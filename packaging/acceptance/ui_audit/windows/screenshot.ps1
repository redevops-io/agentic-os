# screenshot.ps1 -Out DIR -Name NAME [-Title REGEX | -Handle N]: the whole desktop of the interactive session (every monitor) -> DIR\shots\NAME.png.
# With -Title (a top-level window whose title matches) or -Handle (a window handle), that window is also captured by itself -> DIR\shots\NAME-window.png,
# with PrintWindow(PW_RENDERFULLCONTENT): the window's own content, including a WebView2's, whatever is in front of it on the screen. A fresh hosted
# runner can keep a full-screen Windows first-run page in front of every window; the desktop shot then shows that page, the window shot the window.
# What the user sees: run it in the audited account's session (a service session or a disconnected desktop captures black; that is a harness defect).
# Windows PowerShell 5.1.
param([string]$Out = '.', [string]$Name = 'shot', [string]$Title = '', [long]$Handle = 0)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type -Namespace UiAudit -Name Shot -MemberDefinition @'
[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
[DllImport("user32.dll")] public static extern bool PrintWindow(System.IntPtr h, System.IntPtr hdc, uint flags);
[StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left, Top, Right, Bottom; }
[DllImport("user32.dll")] public static extern bool GetWindowRect(System.IntPtr h, out RECT r);
'@
[UiAudit.Shot]::SetProcessDPIAware() | Out-Null
$dir = Join-Path $Out 'shots'; New-Item -ItemType Directory -Force -Path $dir | Out-Null
$b = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
$path = Join-Path $dir "$Name.png"
$bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
Write-Output $path
if ($Title -and -not $Handle) {
  $p = Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -match $Title } | Select-Object -First 1
  if ($p) { $Handle = [long]$p.MainWindowHandle } else { Write-Output "no window titled '$Title' for a window shot"; exit 0 }
}
if ($Handle) {
  $h = [IntPtr]$Handle; $r = New-Object UiAudit.Shot+RECT
  if (-not [UiAudit.Shot]::GetWindowRect($h, [ref]$r) -or $r.Right -le $r.Left -or $r.Bottom -le $r.Top) { Write-Output "window $Handle has no area"; exit 0 }
  $wb = New-Object System.Drawing.Bitmap ($r.Right - $r.Left), ($r.Bottom - $r.Top)
  $wg = [System.Drawing.Graphics]::FromImage($wb); $hdc = $wg.GetHdc()
  $ok = [UiAudit.Shot]::PrintWindow($h, $hdc, 2)
  $wg.ReleaseHdc($hdc); $wg.Dispose()
  $wpath = Join-Path $dir "$Name-window.png"
  if ($ok) { $wb.Save($wpath, [System.Drawing.Imaging.ImageFormat]::Png); Write-Output $wpath } else { Write-Output "PrintWindow refused window $Handle" }
  $wb.Dispose()
}
