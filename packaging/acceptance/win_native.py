"""What Windows itself says about a running program: its processor (native or emulated), its windows, its children, the ports it listens
on, which files of a folder are held open, and how to ask it to close. Standard library only (ctypes and bounded PowerShell); every function
answers on any OS with an empty or "not Windows" value, so that the harness and its tests import it anywhere.

Used by native_start.py (the app starts as a native ARM64 or x64 program, without WebDriver) and installer_lifecycle.py (an upgrade or a
downgrade with the app running or stopped)."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys

IMAGE_FILE_MACHINE = {0x0000: "unknown", 0x014C: "x86", 0x01C4: "arm", 0x8664: "x64", 0xAA64: "arm64"}
#: the processes the evidence names (the app, its web view, the installers)
APP_IMAGES = ("agentic-r0prime.exe", "redevops-sidecar.exe", "rails-mcp.exe", "msedgewebview2.exe", "msiexec.exe")
ProcessMachineTypeInfo = 9        # PROCESS_INFORMATION_CLASS (Windows 11 / Server 2022 and later)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WM_CLOSE = 0x0010


def ps(script: str, timeout: int = 60) -> str:
    """A bounded PowerShell answer (stdout and stderr); never raises."""
    try:
        with io.open(os.devnull, "rb") as nul:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], stdin=nul, capture_output=True,
                               text=True, timeout=timeout)
        return (r.stdout + r.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return f"(could not run PowerShell: {type(e).__name__}: {e})"


def processes(images=APP_IMAGES) -> list:
    """[{pid, ppid, name, path, started}] of the running processes whose image is one of `images` (Windows; [] elsewhere)."""
    if sys.platform != "win32":
        return []
    names = ",".join("'" + n.replace("'", "''") + "'" for n in images)
    out = ps("$n = @(" + names + "); Get-CimInstance Win32_Process | Where-Object { $n -contains $_.Name.ToLower() } | "
             "Select-Object @{n='pid';e={$_.ProcessId}}, @{n='ppid';e={$_.ParentProcessId}}, @{n='name';e={$_.Name}}, "
             "@{n='path';e={$_.ExecutablePath}}, @{n='started';e={$_.CreationDate.ToString('o')}} | ConvertTo-Json -Compress")
    try:
        got = json.loads(out) if out.startswith(("[", "{")) else []
    except ValueError:
        return [{"error": out[-400:]}]
    return got if isinstance(got, list) else [got]


def descendants(root: int, table: list) -> list:
    """The processes of `table` below `root` (children, their children, ...)."""
    out, frontier = [], {root}
    while frontier:
        kids = [p for p in table if p.get("ppid") in frontier and p.get("pid") not in {q.get("pid") for q in out}]
        out += kids
        frontier = {p.get("pid") for p in kids}
    return out


def process_machine(pid: int) -> dict:
    """{"process": x64|arm64|x86|..., "native": ..., "how": ...}: the processor a running process executes as, and the machine's own.
    ProcessMachineTypeInfo (Windows 11) says it directly, also for an x64 program emulated on ARM64; IsWow64Process2 is the fallback (it
    tells only 32-bit WOW64 apart: an emulated x64 process reads "unknown" there, so the answer then names that limit)."""
    if sys.platform != "win32":
        return {"process": "not Windows", "native": "not Windows", "how": ""}
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return {"process": "unreadable", "native": "unreadable", "how": f"OpenProcess failed ({ctypes.get_last_error()})"}
    try:
        pm, nm = wintypes.USHORT(), wintypes.USHORT()
        native = "unknown"
        if hasattr(k32, "IsWow64Process2") and k32.IsWow64Process2(h, ctypes.byref(pm), ctypes.byref(nm)):
            native = IMAGE_FILE_MACHINE.get(nm.value, hex(nm.value))

        class PMI(ctypes.Structure):
            _fields_ = [("ProcessMachine", wintypes.USHORT), ("Res0", wintypes.USHORT), ("MachineAttributes", wintypes.DWORD)]
        info = PMI()
        if hasattr(k32, "GetProcessInformation") and k32.GetProcessInformation(h, ProcessMachineTypeInfo, ctypes.byref(info), ctypes.sizeof(info)):
            return {"process": IMAGE_FILE_MACHINE.get(info.ProcessMachine, hex(info.ProcessMachine)), "native": native,
                    "how": "GetProcessInformation(ProcessMachineTypeInfo)"}
        wow = IMAGE_FILE_MACHINE.get(pm.value, hex(pm.value))
        return {"process": native if wow == "unknown" else wow, "native": native,
                "how": "IsWow64Process2 (not WOW64: the process runs as the machine's own type, or as emulated x64, which it cannot tell apart)"}
    finally:
        k32.CloseHandle(h)


def windows_of(pid: int) -> list:
    """[{hwnd, title, visible, rect}] of the top-level windows of a process."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    found = []
    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def each(hwnd, _):
        owner = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == int(pid):
            n = u32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            u32.GetWindowTextW(hwnd, buf, n + 1)
            r = wintypes.RECT()
            u32.GetWindowRect(hwnd, ctypes.byref(r))
            found.append({"hwnd": int(hwnd or 0), "title": buf.value, "visible": bool(u32.IsWindowVisible(hwnd)),
                          "rect": [r.left, r.top, r.right, r.bottom]})
        return True
    u32.EnumWindows(PROC(each), 0)
    return found


def close_window(hwnd: int) -> bool:
    """Ask a window to close, as its close button does (WM_CLOSE)."""
    if sys.platform != "win32":
        return False
    import ctypes
    return bool(ctypes.WinDLL("user32").PostMessageW(int(hwnd), WM_CLOSE, 0, 0))


def listening_ports(pid: int) -> list:
    if sys.platform != "win32":
        return []
    out = ps(f"Get-NetTCPConnection -State Listen -OwningProcess {int(pid)} -ErrorAction SilentlyContinue | "
             "Where-Object { $_.LocalAddress -in @('127.0.0.1','::1') } | ForEach-Object { $_.LocalPort }")
    return sorted({int(x) for x in out.split() if x.isdigit()})


#: the loopback ports the app listens on for connected agents (agentic_os/local_agents.py AGENT_PORTS): not the app's own server
AGENT_PORTS = (47615, 47616, 47617)


def server_answers(status: object) -> bool:
    """The desktop sidecar's /healthz sits behind its session gate: 401 is the app's own server answering (up, and refusing without the
    person's session); 200 is a build that exempts it. Anything else (no answer, 404 of another listener, 5xx) is not the app answering."""
    return status in (200, 401)


def tree_ports(pid: int, table: "list | None" = None) -> list:
    """The loopback ports `pid` OR a process below it listens on. A PyInstaller one-file program (the sidecar) is two processes: the
    bootloader that was started and the Python child it unpacks and runs, and the CHILD is the one that listens."""
    table = processes() if table is None else table
    ports = set(listening_ports(pid))
    for p in descendants(pid, table):
        ports.update(listening_ports(int(p["pid"])))
    return sorted(ports)


def main_window(pid: int) -> "dict | None":
    """The window a person sees and closes: the largest visible top-level window of `pid` that has a title (a Tauri launcher also owns
    small untitled helper windows and the IME windows, which are not its window and must not be sent WM_CLOSE)."""
    titled = [w for w in windows_of(pid) if w["visible"] and w["title"] and not w["title"].startswith(("Default IME", "MSCTFIME"))]
    area = lambda w: max(0, w["rect"][2] - w["rect"][0]) * max(0, w["rect"][3] - w["rect"][1])  # noqa: E731
    return max(titled, key=area) if titled else None


def held_files(folder: str) -> list:
    """The executables and libraries under `folder` that cannot be opened for writing now (a running program holds its image): what a
    files-in-use condition of an installer is about."""
    held = []
    for d, _, fs in os.walk(folder or ""):
        for f in fs:
            if f.lower().endswith((".exe", ".dll", ".pyd")):
                p = os.path.join(d, f)
                try:
                    with open(p, "r+b"):
                        pass
                except PermissionError:
                    held.append(os.path.relpath(p, folder))
                except OSError:
                    pass
    return sorted(held)


def invoke_button(pid: int, name: str, timeout: int = 60) -> str:
    """Press a button of a process's window through UI Automation (what a screen reader and a person's click reach; no WebDriver):
    "invoked", or why not, with the names of the buttons that were found."""
    if sys.platform != "win32":
        return "not Windows"
    esc = name.replace("'", "''")
    script = (
        "Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes; "
        "$A = [System.Windows.Automation.AutomationElement]; $S = [System.Windows.Automation.TreeScope]; "
        f"$pc = New-Object System.Windows.Automation.PropertyCondition($A::ProcessIdProperty, {int(pid)}); "
        "$bc = New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, [System.Windows.Automation.ControlType]::Button); "
        f"$end = (Get-Date).AddSeconds({int(timeout)}); $seen = @(); "
        "while ((Get-Date) -lt $end) { "
        "  $w = $A::RootElement.FindFirst($S::Children, $pc); "
        "  if ($w) { $bs = $w.FindAll($S::Descendants, $bc); $seen = @($bs | ForEach-Object { $_.Current.Name }); "
        f"    foreach ($b in $bs) {{ if ($b.Current.Name -eq '{esc}') {{ "
        "      $b.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); 'invoked'; exit 0 } } } "
        "  Start-Sleep -Milliseconds 500 }; "
        "'not found; buttons seen: ' + ($seen -join ' | ')")
    return ps(script, timeout=timeout + 60)
