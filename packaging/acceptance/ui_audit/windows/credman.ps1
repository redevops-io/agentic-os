# credman.ps1 [-Filter TEXT] [-Out FILE]: the Windows Credential Manager items of the CURRENT user whose target contains TEXT (default "redevops").
# Lists target, type, persistence, user name, last written time and the SIZE of the secret: never the secret (CredentialBlob is not read).
# The launcher's item: target io.redevops.agentic-apps.r0prime.credentials/credential-store-master-key-v1 (Generic). Windows PowerShell 5.1.
# Exit 0 when at least one item matches, 1 when none does.
param([string]$Filter = 'redevops', [string]$Out = '')
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class UiAuditCred {
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  struct CREDENTIAL { public uint Flags; public uint Type; public string TargetName; public string Comment; public System.Runtime.InteropServices.ComTypes.FILETIME LastWritten;
    public uint CredentialBlobSize; public IntPtr CredentialBlob; public uint Persist; public uint AttributeCount; public IntPtr Attributes; public string TargetAlias; public string UserName; }
  [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)] static extern bool CredEnumerateW(string filter, uint flags, out uint count, out IntPtr creds);
  [DllImport("advapi32.dll")] static extern void CredFree(IntPtr buffer);
  public static List<string[]> List() {
    var rows = new List<string[]>(); uint n; IntPtr p;
    if (!CredEnumerateW(null, 0, out n, out p)) return rows;
    try {
      for (int i = 0; i < n; i++) {
        var c = (CREDENTIAL)Marshal.PtrToStructure(Marshal.ReadIntPtr(p, i * IntPtr.Size), typeof(CREDENTIAL));
        long ft = ((long)(uint)c.LastWritten.dwHighDateTime << 32) | (uint)c.LastWritten.dwLowDateTime;
        rows.Add(new string[] { c.TargetName, c.Type.ToString(), c.Persist.ToString(), c.UserName ?? "", DateTime.FromFileTimeUtc(ft).ToString("o"), c.CredentialBlobSize.ToString() });
      }
    } finally { CredFree(p); }
    return rows;
  }
}
'@
$types = @{ '1' = 'Generic'; '2' = 'DomainPassword'; '3' = 'DomainCertificate'; '4' = 'DomainVisiblePassword'; '5' = 'GenericCertificate'; '6' = 'DomainExtended' }
$persist = @{ '1' = 'Session'; '2' = 'LocalMachine'; '3' = 'Enterprise' }
$rows = @([UiAuditCred]::List() | Where-Object { $_[0] -like "*$Filter*" } | ForEach-Object {
  [pscustomobject]@{ target = $_[0]; type = $types[$_[1]]; persist = $persist[$_[2]]; user_name_set = [bool]$_[3]; last_written_utc = $_[4]; secret_bytes = [int]$_[5] } })
$doc = [pscustomobject]@{ filter = $Filter; at_utc = (Get-Date).ToUniversalTime().ToString('o'); count = $rows.Count; items = $rows }
$json = $doc | ConvertTo-Json -Depth 4
if ($Out) { New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Out) | Out-Null; Set-Content -LiteralPath $Out -Value $json -Encoding utf8 }
Write-Output $json
if ($rows.Count -gt 0) { exit 0 } else { exit 1 }
