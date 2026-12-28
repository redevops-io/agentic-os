# AppImage window close: the manual test (both architectures)

Purpose. On the `.AppImage` files the test driver ends only the wrapper it started and the launcher keeps running, so the automated step "ending the WebDriver session that holds the window ..." is recorded UNSUPPORTED and never as passed. What the automated run does record, under its own name, is that the control plane stops when the launcher process ends ("when the launcher process ends, the control plane it started stops"): that is process termination and service shutdown, not a window close.

A person closes the real launcher window of the exact AppImage on each architecture before general availability. `gate_retention.py --scope release` requires the two records (`appimage-window-close-person-amd64` and `appimage-window-close-person-arm64`).

## Steps (about five minutes per architecture)

Use a Linux desktop session on the architecture under test (amd64 and arm64 are separate machines or VMs) and the AppImage as published (or the frozen candidate file for a qualification run). Use a fresh user account or an empty home, so nothing from an earlier run is there.

| Step | Do | Record |
|---|---|---|
| W0 | `sha256sum` the AppImage and note it. Make it executable and start it by double-click or `./Agentic*.AppImage` (no `APPIMAGE_EXTRACT_AND_RUN`; FUSE mounting is the normal path). | `appimage_sha256`; whether the window opened |
| W1 | In the window press "Start & open". Wait for "Running at 127.0.0.1:PORT". | the port |
| W2 | In a terminal: `ss -ltnp \| grep PORT` and `pgrep -af 'agentic-r0prime\|redevops-sidecar'`. | both outputs: a listener and the processes exist |
| W3 | Close the launcher window with the window's own close control (title bar X). Do not use Stop, Ctrl+C or kill. | what the window did |
| W4 | Wait up to 30 seconds, then repeat the two commands of W2. | no listener on PORT and no `agentic-r0prime` or `redevops-sidecar` process |
| W5 | Start the AppImage again, press "Start & open", press "Stop", then close the window. | the port closed after Stop; no process left after the close |
| W6 | If W4 shows something still running, record it as a failure with the process list. Do not retry until it passes. | the failure |

Result is `pass` only if W0 to W5 each pass.

## Recording format

One file `person.json` in `appimage-window-close-person-amd64/` or `appimage-window-close-person-arm64/`, beside a `tested.json` of the form `{"artifact": "<AppImage file name>", "sha256": "<its sha256>"}`:

```json
{
  "result": "pass",
  "by": "name of the person",
  "date": "YYYY-MM-DD",
  "architecture": "amd64",
  "appimage_sha256": "<the same sha256 as tested.json>",
  "steps": {"W0": "pass", "W1": "pass", "W2": "pass", "W3": "pass", "W4": "pass", "W5": "pass"},
  "evidence": ["terminal-W2.txt", "terminal-W4.txt", "window-before.png"]
}
```

`architecture` must be `amd64` or `arm64` as the directory says; `appimage_sha256` must equal the hash in `tested.json`; `steps` and `evidence` must be present. The retention check cannot tell that the person did the steps: it enforces that the record exists, names the architecture, the exact file and the steps, and carries evidence files. That a person did it is procedural.
