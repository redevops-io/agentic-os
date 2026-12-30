# screenshot.ps1 -Out DIR -Name NAME: the whole desktop of the interactive session (every monitor) -> DIR\shots\NAME.png. Windows PowerShell 5.1.
# What the user sees: run it in the audited account's session (a service session or a disconnected desktop captures black; that is a harness defect).
param([string]$Out = '.', [string]$Name = 'shot')
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing, System.Windows.Forms
Add-Type -Namespace UiAudit -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();'
[UiAudit.Dpi]::SetProcessDPIAware() | Out-Null
$dir = Join-Path $Out 'shots'; New-Item -ItemType Directory -Force -Path $dir | Out-Null
$b = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
$path = Join-Path $dir "$Name.png"
$bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose(); $bmp.Dispose()
Write-Output $path
