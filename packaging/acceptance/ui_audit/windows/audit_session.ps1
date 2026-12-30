# audit_session.ps1: one scripted pass over a Windows installer for a real-build UI audit, capturing what an auditor needs to review.
# It does not judge the product: it installs the exact bytes, drives the real launcher window and the app's pages in the user's real Edge, makes the app
# write, read back and remove a model key through Windows Credential Manager, connects an MCP agent, uninstalls, and keeps screenshots, UI Automation
# dumps, page text and a JSON log of every step. The auditor then looks at every screenshot, explores further by hand where needed, and writes the
# findings and the report (README.md). Windows PowerShell 5.1, in the interactive session of the account that installs the app.
# On a machine with UAC, run it with that account's normal token, not elevated (an app it starts would run elevated), after an elevated
# `edge_cdp.ps1 -Mode policy` has set the Edge policy the 'edge' step needs. A per-machine MSI then asks for UAC consent, which the person
# watching approves (say so in the report). A hosted runner is elevated and has no UAC prompt.
#
#   audit_session.ps1 -Installer FILE -Sha256 HEX -Out DIR [-InstallMode wizard|silent] [-Python python] [-SecretDir DIR] [-KeepInstalled]
#                     [-AppData default|tick|untick]   (the NSIS uninstaller's "Delete the application data" box; uninstall.ps1)
#
# Steps (each recorded in DIR\session.json with ok/error and its evidence; a failing step is recorded and the pass goes on):
#   environment         OS, architecture, WebView2 runtime (evergreen, from the registry) and Edge versions, elevation, screen size
#   desktop             windows left in front by the runner image (first-run privacy page, System Properties, a wsl console) closed and recorded
#   credman-before      Credential Manager items of the app before install (expected: none)
#   install             install.ps1 (sha256 checked first: a mismatch stops the pass, exit 1)
#   standin             a stand-in model server on 127.0.0.1 that requires a random dummy key (kept in -SecretDir, outside DIR, never printed)
#   edge                edge_cdp.ps1 on: the user's Edge, on a separate profile, with DevTools on 127.0.0.1
#   launch              the app started from its Start-menu shortcut; the launcher window captured and dumped
#   start-open          "Start & open" pressed in the launcher; the app's tab in Edge captured; Credential Manager read
#   sweep               every page and tab of the app captured (cdp.py sweep)
#   device-check-empty  launcher main view: "Check this device" before any model is saved (the nothing-configured wording, kept verbatim)
#   routes              from the app's own tab: the HTTP status and content type of a native route and of the product / interactive-view routes
#                       (whether the installed sidecar mounts them), and the served UI asset names
#   key-save            launcher Model view: the stand-in's address, model and the dummy key typed, Save pressed; data folders, .enc records,
#                       Credential Manager and a plaintext search for the key recorded (the key must be in no file)
#   restart-readback    the launcher closed with its window's X, started again from the shortcut, Start & open, the saved model tested: the
#                       stand-in's log must show the key's fingerprint after the restart (the key was read back through the credential store)
#   device-check        launcher main view: "Check this device" with the keyed model in use; the Result text kept verbatim
#   agent               launcher AI agents view: an agent connected; the bundled rails-mcp helper lists its tools with that agent's token file
#   key-remove          the model removed in the launcher (its key record deleted); Credential Manager read again
#   quit                the launcher closed; what is left running recorded
#   uninstall           uninstall.ps1 (skipped with -KeepInstalled); what is left recorded, Credential Manager included
#   cleanup             Edge policy removed, stand-in stopped, DIR indexed (SHA256SUMS) and checked for the key and launch codes
param([Parameter(Mandatory = $true)][string]$Installer, [Parameter(Mandatory = $true)][string]$Sha256, [Parameter(Mandatory = $true)][string]$Out,
      [ValidateSet('wizard', 'silent')][string]$InstallMode = 'wizard', [string]$Python = 'python', [string]$SecretDir = "$env:TEMP\ui-audit-secret",
      [int]$StandinPort = 18443, [int]$CdpPort = 9222, [string]$Title = '^Agentic Apps R0-prime$', [string]$DisplayName = 'Agentic Apps R0-prime',
      [switch]$KeepInstalled, [ValidateSet('default', 'tick', 'untick')][string]$AppData = 'default')
$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $PSCommandPath
$common = Join-Path (Split-Path -Parent $here) 'common'
New-Item -ItemType Directory -Force -Path $Out, (Join-Path $Out 'steps'), $SecretDir | Out-Null
$Out = (Resolve-Path -LiteralPath $Out).Path
$keyFile = Join-Path $SecretDir 'standin-model.key'
$steps = New-Object System.Collections.ArrayList
$facts = [ordered]@{ installer = (Split-Path -Leaf $Installer); sha256 = $Sha256.ToLower(); install_mode = $InstallMode }
$script:n = 0

# PS1 SCRIPT -Opt value ...: the driver SCRIPT in this folder, in a child Windows PowerShell. No declared parameter, so no option the caller passes
# (-Name, -Out, ...) can bind to this function itself: every argument after the script name is handed on as plain text.
function PS1 { $script_ = $args[0]; $rest = @($args | Select-Object -Skip 1 | ForEach-Object { "$_" })
  & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $here $script_) @rest }
function Py([string]$path) { & $Python -I $path @args }
function Shot([string]$name) { PS1 'screenshot.ps1' -Out $Out -Name $name -Title $Title | Out-Null }   # the desktop, and the launcher window by itself
function Uia([string]$tag, [string]$do, [string]$name = '', [string]$value = '', [string]$valueFile = '', [int]$nth = 0, [int]$wait = 30, [string]$title = $Title) {
  # Windows PowerShell 5.1 drops an empty argument to a program: only the options that have a value are passed
  $a = @('-Out', $Out, '-Tag', $tag, '-Title', $title, '-Do', $do, '-Nth', $nth, '-Wait', $wait)
  if ($name) { $a += @('-Name', $name) }; if ($value) { $a += @('-Value', $value) }; if ($valueFile) { $a += @('-ValueFile', $valueFile) }
  $o = PS1 'uia.ps1' @a
  $code = $LASTEXITCODE; $o | Out-String | Write-Output
  if ($code -ne 0) { throw "uia $do '$name' failed ($code): see ax/$tag.txt" }
}
function Step([string]$name, [scriptblock]$body) {
  $script:n++; $file = Join-Path $Out ("steps\{0:D2}-{1}.txt" -f $script:n, $name); $t0 = Get-Date
  $rec = [ordered]@{ n = $script:n; step = $name; ok = $true; log = ("steps/{0:D2}-{1}.txt" -f $script:n, $name) }
  $lines = New-Object System.Collections.ArrayList                          # kept as they come, so a failing step keeps what it printed before failing
  try { & $body *>&1 | ForEach-Object { [void]$lines.Add($_) } }
  catch { $rec.ok = $false; $rec.error = "$($_.Exception.Message)"; [void]$lines.Add("ERROR: $($_.Exception.Message)") }
  $lines | Out-String -Width 400 | Set-Content -LiteralPath $file -Encoding utf8
  $rec.seconds = [int]((Get-Date) - $t0).TotalSeconds
  [void]$steps.Add([pscustomobject]$rec)
  Write-Output ("[{0}] {1} {2}" -f $(if ($rec.ok) { 'ok ' } else { 'ERR' }), $name, $(if ($rec.error) { $rec.error } else { '' }))
}
# the app's own executables only: an installer's process name ("Agentic Apps R0-prime_..._setup") also contains "agentic"
function AppProcs { @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match '^(agentic-r0prime|redevops-sidecar|rails-mcp)$' }) }
function Launch([string]$tag) {
  $inst = Get-Content -LiteralPath (Join-Path $Out 'after-install.json') -Raw | ConvertFrom-Json
  $lnk = @($inst.shortcuts | Where-Object { $_.path -match 'Start Menu' } | ForEach-Object path) + @($inst.shortcuts | ForEach-Object path) | Select-Object -First 1
  if (-not $lnk) { throw 'no shortcut of the app was installed' }
  "starting from the shortcut $lnk"
  Invoke-Item -LiteralPath $lnk
  Uia "$tag-launcher-ready" 'wait' 'Start & open' -wait 90                  # the window exists before its page has loaded
  Uia "$tag-launcher" 'dump'
  Start-Sleep 3; Shot "$tag-launcher"
}
function StartOpen([string]$tag) {
  Uia "$tag-start" 'invoke' 'Start & open'
  Py (Join-Path $here 'cdp.py') --out $Out --port $CdpPort wait-tab --timeout 180
  if ($LASTEXITCODE -ne 0) { throw "the app's tab did not open in Edge" }
  Start-Sleep 5; Shot "$tag-desktop"
  Py (Join-Path $here 'cdp.py') --out $Out --port $CdpPort shot "$tag-app"
  Uia "$tag-launcher-after" 'dump'
}
function Quit([string]$tag) {
  Uia "$tag-close" 'close'
  for ($i = 0; $i -lt 60 -and (AppProcs); $i++) { Start-Sleep 1 }
  Py (Join-Path $here 'cdp.py') --out $Out --port $CdpPort close-tabs      # the app's old tab, so the next "Start & open" is not confused with it
  $left = AppProcs
  if ($left) { "still running 60 s after the window closed: $(($left | ForEach-Object ProcessName) -join ', ')"; $left | Stop-Process -Force; throw 'the app did not exit when its window was closed' }
  'the app exited when its window was closed'
}
function KeyScan([string]$tag) {
  $key = (Get-Content -LiteralPath $keyFile -Raw).Trim()
  $roots = @(Get-ChildItem -LiteralPath $env:LOCALAPPDATA, $env:APPDATA -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^io\.redevops\.|^redevops$|Agentic Apps' } | ForEach-Object FullName)
  $hits = @($roots | ForEach-Object { Get-ChildItem -LiteralPath $_ -Recurse -File -Force -ErrorAction SilentlyContinue } | Where-Object { $_.Length -lt 64MB } |
    Where-Object { Select-String -LiteralPath $_.FullName -SimpleMatch $key -Quiet -ErrorAction SilentlyContinue })
  $facts["plaintext_key_files_$tag"] = $hits.Count
  "files holding the dummy key in plaintext: $($hits.Count) $(($hits | ForEach-Object Name) -join ', ')"
}
function CredFacts([string]$tag) {
  $c = PS1 'credman.ps1' -Out (Join-Path $Out "credman-$tag.json") | Out-String | ConvertFrom-Json
  $facts["credential_manager_items_$tag"] = $c.count
  "Credential Manager items (target contains 'redevops'): $($c.count) $(($c.items | ForEach-Object target) -join ', ')"
}

Step 'environment' {
  $os = Get-CimInstance Win32_OperatingSystem
  $wv = foreach ($k in @('HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
                         'HKLM:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}',
                         'HKCU:\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')) { (Get-ItemProperty -Path $k -ErrorAction SilentlyContinue).pv }
  $edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe", "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  Add-Type -AssemblyName System.Windows.Forms
  $env_ = [ordered]@{ os_caption = $os.Caption; os_version = $os.Version; os_build = $os.BuildNumber; os_architecture = $os.OSArchitecture
                      processor_architecture = $env:PROCESSOR_ARCHITECTURE; webview2_runtime = @($wv | Where-Object { $_ }) -join ', '
                      edge = $(if ($edge) { (Get-Item -LiteralPath $edge).VersionInfo.ProductVersion } else { 'not installed' })
                      elevated = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
                      screen = "$([System.Windows.Forms.SystemInformation]::VirtualScreen.Width)x$([System.Windows.Forms.SystemInformation]::VirtualScreen.Height)"
                      hosted_runner_image = "$env:ImageOS $env:ImageVersion".Trim() }
  $facts.environment = $env_
  $env_ | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $Out 'environment.json') -Encoding utf8
  $env_ | ConvertTo-Json
  if (-not $env_.webview2_runtime) { throw 'no evergreen WebView2 runtime is registered' }
}
Step 'desktop' {
  # A fresh hosted runner's session can show windows left by its image build in front of everything: the Windows first-run "Choose privacy
  # settings" page (window "Microsoft account"), "System Properties" and a wsl console. They hide the dialogs being captured, so they are closed
  # (what was closed, and whose it was, is recorded). Nothing of the app's is touched: it is not installed yet.
  Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
  $AE = [System.Windows.Automation.AutomationElement]
  $list = { @($AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition) | ForEach-Object {
    $c = $_.Current; $pn = (Get-Process -Id $c.ProcessId -ErrorAction SilentlyContinue).ProcessName
    [pscustomobject]@{ name = $c.Name; class = $c.ClassName; process = $pn; pid = $c.ProcessId; el = $_ } }) }
  Shot 'desktop-before'
  $before = & $list
  'top-level windows before: ' + (($before | ForEach-Object { "'$($_.name)' [$($_.class)] $($_.process)" }) -join '; ')
  $stray = @($before | Where-Object { $_.name -match '^(Microsoft account|System Properties)$' -or ($_.class -eq 'ConsoleWindowClass' -and $_.name -match 'wsl\.exe$') })
  foreach ($x in $stray) {
    try { $x.el.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern).Close(); "closed '$($x.name)' ($($x.process))" }
    catch { "could not close '$($x.name)' by its window pattern: $($_.Exception.Message)" }
  }
  # The first-run page itself is drawn above every ordinary window by its own host processes; closing its proxy window does not remove it.
  foreach ($pr in @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -match '^(WWAHost|CloudExperienceHostBroker|UserOOBEBroker)$' })) {
    Stop-Process -Id $pr.Id -Force -ErrorAction SilentlyContinue; "stopped $($pr.ProcessName) (pid $($pr.Id)), a host of the Windows first-run page"
  }
  Start-Sleep 3
  foreach ($x in @(& $list | Where-Object { $stray.pid -contains $_.pid -and $_.process -notmatch '^(explorer|Runner\..*|hosted-compute-agent|powershell|pwsh|python)$' })) {
    Stop-Process -Id $x.pid -Force -ErrorAction SilentlyContinue; "stopped $($x.process) (pid $($x.pid)) whose window '$($x.name)' stayed open"
  }
  # The image's "press any key to install WSL" console comes back when its window alone is closed: its wsl.exe is stopped. Stopping the
  # first-run page leaves the Start menu open in front of everything: Escape closes it, as it would for a user.
  foreach ($pr in @(Get-Process -Name wsl -ErrorAction SilentlyContinue)) { Stop-Process -Id $pr.Id -Force -ErrorAction SilentlyContinue; "stopped wsl (pid $($pr.Id)), the WSL install prompt" }
  Add-Type -Namespace UiAudit -Name Key -MemberDefinition '[DllImport("user32.dll")] public static extern void keybd_event(byte v, byte s, uint f, System.UIntPtr e);'
  Start-Sleep 2; [UiAudit.Key]::keybd_event(0x1B, 0, 0, [UIntPtr]::Zero); [UiAudit.Key]::keybd_event(0x1B, 0, 2, [UIntPtr]::Zero); 'pressed Escape (the Start menu)'
  Start-Sleep 2
  'top-level windows after: ' + ((& $list | ForEach-Object { "'$($_.name)' [$($_.class)] $($_.process)" }) -join '; ')
  Shot 'desktop-after'
}
Step 'credman-before' { CredFacts 'before' }
Step 'install' {
  PS1 'install.ps1' -Installer $Installer -Sha256 $Sha256 -Out $Out -Mode $InstallMode
  if ($LASTEXITCODE -ne 0) { throw "install.ps1 failed ($LASTEXITCODE): see install.json" }
}
if (-not (Test-Path -LiteralPath (Join-Path $Out 'install.json')) -or ((Get-Content -LiteralPath (Join-Path $Out 'install.json') -Raw | ConvertFrom-Json).refused)) {
  $steps | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $Out 'session.json') -Encoding utf8
  Write-Output 'REFUSED: the installer is not the audited bytes'; exit 1
}
Step 'standin' {
  Py (Join-Path $common 'standin_model.py') make-key $keyFile
  $script:standin = Start-Process -FilePath $Python -ArgumentList @('-I', "`"$(Join-Path $common 'standin_model.py')`"", '--port', $StandinPort, '--key-file', "`"$keyFile`"",
                                                                  '--log', "`"$(Join-Path $Out 'standin.log')`"") -PassThru -WindowStyle Hidden
  for ($i = 0; $i -lt 20; $i++) { try { Invoke-WebRequest -Uri "http://127.0.0.1:$StandinPort/v1/models" -UseBasicParsing -TimeoutSec 2 | Out-Null } catch { if ($_.Exception.Response) { break } }; Start-Sleep 1 }
  $facts.standin_key_fingerprint = (Py (Join-Path $common 'standin_model.py') fingerprint $keyFile | Out-String).Trim()
  "stand-in on 127.0.0.1:$StandinPort, key fingerprint $($facts.standin_key_fingerprint)"
}
Step 'edge' { PS1 'edge_cdp.ps1' -Mode on -Port $CdpPort; if ($LASTEXITCODE -ne 0) { throw 'Edge did not open its DevTools port' } }
Step 'launch' { Launch 'first' }
Step 'start-open' { StartOpen 'first'; CredFacts 'after-start' }
Step 'sweep' { Py (Join-Path $here 'cdp.py') --out $Out --port $CdpPort sweep 'web' }
Step 'device-check-empty' {
  Uia 'device-empty-check' 'invoke' 'Check this device'
  for ($i = 0; $i -lt 24; $i++) { Start-Sleep 5; Uia 'device-check-empty-result' 'dump'; if ((Get-Content -LiteralPath (Join-Path $Out 'ax\device-check-empty-result.txt') -Raw) -notmatch 'Working') { break } }
  Shot 'device-check-empty-result'
  Get-Content -LiteralPath (Join-Path $Out 'ax\device-check-empty-result.txt') | Where-Object { $_ -match '^\[(StatusBar|Text)\]' }
}
Step 'routes' {
  # same-origin requests from the app's own tab (its session): a native route, the products list and an interactive view, and the UI's assets
  $js = "(async()=>{const o={};for(const u of ['/api/projects','/api/products','/api/products/interactive/ui-audit-probe']){try{const r=await fetch(u,{credentials:'same-origin'});const t=await r.text();o[u]={status:r.status,type:r.headers.get('content-type'),head:t.slice(0,160)}}catch(e){o[u]={error:String(e)}}};o.assets=[...document.querySelectorAll('script[src],link[rel=stylesheet][href]')].map(e=>e.src||e.href).map(x=>new URL(x).pathname);return JSON.stringify(o)})()"
  $o = Py (Join-Path $here 'cdp.py') --out $Out --port $CdpPort eval $js | Out-String
  Set-Content -LiteralPath (Join-Path $Out 'routes.json') -Value $o.Trim() -Encoding utf8
  $o
}
Step 'key-save' {
  Uia 'model-open' 'invoke' 'Model'; Start-Sleep 3
  Uia 'model-before' 'dump'; Shot 'model-before'
  Uia 'model-url' 'set' 'Address' "http://127.0.0.1:$StandinPort"
  Uia 'model-name' 'set' 'Model name' 'audit-standin-1'
  Uia 'model-key' 'setfile' 'API key' -valueFile $keyFile
  Uia 'model-save' 'invoke' 'Save'; Start-Sleep 10
  Uia 'model-saved' 'dump'; Shot 'model-saved'
  PS1 'installed.ps1' -Out $Out -Tag 'after-key-save' -DisplayName $DisplayName | Out-Null
  CredFacts 'after-key-save'; KeyScan 'after-key-save'
  $facts.enc_records_after_key_save = ((Get-Content -LiteralPath (Join-Path $Out 'after-key-save.json') -Raw | ConvertFrom-Json).data_folders | Measure-Object enc_files -Sum).Sum
  "key records (.enc) after Save: $($facts.enc_records_after_key_save)"
}
Step 'restart-readback' {
  Quit 'restart'
  $since = (Get-Date).ToString('yyyy-MM-dd\THH:mm:ss')
  Launch 'second'; StartOpen 'second'
  Uia 'model-reopen' 'invoke' 'Model'; Start-Sleep 3
  Uia 'model-after-restart' 'dump'; Shot 'model-after-restart'
  Uia 'model-test' 'invoke' '^Test '; Start-Sleep 15
  Uia 'model-tested' 'dump'; Shot 'model-tested'
  $after = @(Get-Content -LiteralPath (Join-Path $Out 'standin.log') -ErrorAction SilentlyContinue | ForEach-Object { $_ | ConvertFrom-Json } | Where-Object { $_.t -ge $since })
  $ok = @($after | Where-Object { $_.auth_fp -eq $facts.standin_key_fingerprint -and $_.code -eq 200 })
  $facts.key_read_back_after_restart = ($ok.Count -gt 0)
  "stand-in requests after the restart: $($after.Count); with the saved key's fingerprint and answered: $($ok.Count)"
  if (-not $ok) { throw 'the stand-in never received the saved key after the restart' }
}
Step 'device-check' {
  # "Check this device" with the keyed model saved, tested and in use: the Result text is kept verbatim (ax/device-check-result.txt)
  Uia 'device-back' 'invoke' 'Back$' -wait 5
  Uia 'device-check' 'invoke' 'Check this device'
  for ($i = 0; $i -lt 24; $i++) { Start-Sleep 5; Uia 'device-check-result' 'dump'; if ((Get-Content -LiteralPath (Join-Path $Out 'ax\device-check-result.txt') -Raw) -notmatch 'Working') { break } }
  Shot 'device-check-result'
  Get-Content -LiteralPath (Join-Path $Out 'ax\device-check-result.txt') | Where-Object { $_ -match '^\[(StatusBar|Text)\]' }
}
Step 'agent' {
  try { Uia 'agents-back' 'invoke' 'Back$' -wait 5 } catch { 'already on the main view' }
  Uia 'agents-open' 'invoke' 'AI agents'; Start-Sleep 2
  Uia 'agents-name' 'set' 'Name' 'audit agent'
  Uia 'agents-connect' 'invoke' 'Connect'; Start-Sleep 8
  Uia 'agents-connected' 'dump'; Shot 'agents-connected'
  $roots = @(Get-ChildItem -LiteralPath $env:LOCALAPPDATA, $env:APPDATA -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^io\.redevops\.' } | ForEach-Object FullName)
  $token = @($roots | ForEach-Object { Get-ChildItem -LiteralPath $_ -Recurse -File -Filter '*.token' -Force -ErrorAction SilentlyContinue } |
    Where-Object { $_.Directory.Name -eq 'tokens' }) | Sort-Object LastWriteTime | Select-Object -Last 1
  $inst = Get-Content -LiteralPath (Join-Path $Out 'after-install.json') -Raw | ConvertFrom-Json
  # NSIS writes InstallLocation in quotes
  $dirs = @($inst.uninstall_entries | ForEach-Object { "$($_.location)".Trim('"') }) + @($inst.launcher_signatures | ForEach-Object { Split-Path -Parent $_.file }) | Where-Object { $_ }
  $helper = $dirs | ForEach-Object { Join-Path $_ 'rails-mcp.exe' } | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  if (-not $token -or -not $helper) { throw "no agent token file ($([bool]$token)) or no rails-mcp.exe ($([bool]$helper))" }
  "helper: $helper; token file: $($token.Name) (content not read)"
  $tools = Py (Join-Path $common 'mcp_call.py') $helper $token.FullName list | Out-String
  Set-Content -LiteralPath (Join-Path $Out 'mcp-tools.txt') -Value $tools -Encoding utf8
  $tools
  Uia 'agents-done' 'invoke' 'Back$' -wait 5
}
Step 'key-remove' {
  Uia 'model-open-remove' 'invoke' 'Model'; Start-Sleep 3
  Uia 'model-remove' 'invoke' '^Remove http'; Start-Sleep 5
  Uia 'model-removed' 'dump'; Shot 'model-removed'
  PS1 'installed.ps1' -Out $Out -Tag 'after-key-remove' -DisplayName $DisplayName | Out-Null
  CredFacts 'after-key-remove'
  $facts.enc_records_after_key_remove = ((Get-Content -LiteralPath (Join-Path $Out 'after-key-remove.json') -Raw | ConvertFrom-Json).data_folders | Measure-Object enc_files -Sum).Sum
  "key records (.enc) after Remove: $($facts.enc_records_after_key_remove) (the credential store's master key stays in Credential Manager by design)"
}
Step 'quit' { Quit 'final'; PS1 'installed.ps1' -Out $Out -Tag 'after-quit' -DisplayName $DisplayName | Out-Null }
if (-not $KeepInstalled) {
  Step 'uninstall' {
    PS1 'uninstall.ps1' -Out $Out -Mode $InstallMode -DisplayName $DisplayName -AppData $AppData | Out-Null
    CredFacts 'after-uninstall'
    $left = (Get-Content -LiteralPath (Join-Path $Out 'uninstall.json') -Raw | ConvertFrom-Json).left
    "left after uninstall (app data box: $AppData): $(@($left.uninstall_entries).Count) uninstall entries, $(@($left.shortcuts).Count) shortcuts, $(@($left.data_folders).Count) data folders, $(@($left.processes).Count) processes"
    "data folders left: $((@($left.data_folders) | ForEach-Object { "$($_.path) ($($_.files) files)" }) -join '; ')"
    "entries left under io.redevops.agentic-apps: $((@($left.app_data_entries) | ForEach-Object { "$($_.name) ($($_.files) files, $($_.enc_files) .enc)" }) -join '; ')"
    "cmdkey targets left: $(@($left.cmdkey_targets) -join '; ')"
  }
}
Step 'cleanup' {
  PS1 'edge_cdp.ps1' -Mode off -Port $CdpPort
  if ($script:standin) { Stop-Process -Id $script:standin.Id -Force -ErrorAction SilentlyContinue }
  $facts | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $Out 'facts.json') -Encoding utf8
  $steps | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Join-Path $Out 'session.json') -Encoding utf8
  Py (Join-Path $common 'evidence_index.py') $Out --secret-file $keyFile
  if ($LASTEXITCODE -ne 0) { throw 'the evidence holds the key or a launch code: do not publish it' }
}
$doc = [ordered]@{ schema = 'redevops.ui-audit-session/1'; facts = $facts; steps = $steps; note = 'Evidence for an auditor to review; not a verdict and not an audit record.' }
$doc | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $Out 'session.json') -Encoding utf8
# session.json was just rewritten with the cleanup step: index the folder again, so SHA256SUMS matches every file
Py (Join-Path $common 'evidence_index.py') $Out --secret-file $keyFile | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Output 'the evidence holds the key or a launch code: do not publish it' }
if ($env:GITHUB_STEP_SUMMARY) {
  $md = @('| # | step | ok | error |', '|---|---|---|---|') + @($steps | ForEach-Object { "| $($_.n) | $($_.step) | $($_.ok) | $($_.error) |" })
  $md += ''; $md += '```'; $md += ($facts | ConvertTo-Json -Depth 4); $md += '```'
  Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY -Value $md -Encoding utf8
}
Write-Output ($doc | ConvertTo-Json -Depth 8)
exit 0
