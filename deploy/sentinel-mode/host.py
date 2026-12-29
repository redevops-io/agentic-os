"""One serialized Sentinel poll. Only the fixed, inode-pinned operation is available over the pipe."""
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

from probe import TARGET, IMAGE, identity

ROOT = Path(__file__).resolve().parent
STATE = Path("/projects/mission-exports/sentinel-correction")


def restrict(before):
    if (before["mode"] not in ("0711", "0750", "0755", "0770", "0775", "0777")
            or before["binds"] != 7 or not before["healthy"]):
        raise RuntimeError("unsafe precondition")
    fd = os.open(TARGET, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        info = os.fstat(fd)
        target = identity(info)
        if info.st_ctime_ns != before["ctime"] or target != before["target"] or "%04o" % stat.S_IMODE(info.st_mode) != before["mode"]:
            raise RuntimeError("target changed since observation")
        os.fchmod(fd, 0o700)
        return {"applied": target}
    finally:
        os.close(fd)


def main():
    if sys.argv[1:] not in ([], ["provision"]):
        raise SystemExit("unexpected request")
    cmd = ["docker", "run", "-i", "--rm", "--network", "none", "--read-only",
           "--user", "10001:10001", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--tmpfs", "/tmp:mode=1777,size=16m", "-v", f"{STATE}:/state",
           "-v", "agentic-os-stack_sentinel_state:/history",
           "-v", f"{ROOT}/corrective.py:/app/edge_sentinel/corrective.py:ro",
           "-v", f"{ROOT}/live.py:/app/edge_sentinel/live.py:ro",
           "-v", f"{ROOT}/sentinel_operator.py:/app/edge_sentinel/operator.py:ro",
           "--entrypoint", "python", IMAGE, "-m", "edge_sentinel.corrective", *sys.argv[1:]]
    before = None
    changed = False
    result = None
    with subprocess.Popen(cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            for line in proc.stdout:
                verb, value = line.strip().split(" ", 1)
                if verb in ("result", "provisioned"):
                    result = value
                    continue
                if not re.fullmatch("[0-9a-f]{32}", value):
                    raise RuntimeError("invalid message")
                if verb == "probe":
                    response = json.loads(subprocess.check_output(
                        [sys.executable, "-I", str(ROOT / "probe.py")], timeout=110))
                    before = response
                elif verb == "restrict" and not changed and before and not sys.argv[1:]:
                    changed = True
                    response = restrict(before)
                else:
                    raise RuntimeError("unknown or repeated command")
                print(json.dumps(dict(response, nonce=value)), file=proc.stdin, flush=True)
        finally:
            proc.stdin.close()
    if proc.returncode or not result:
        raise SystemExit("Sentinel worker failed")
    print(result)


if __name__ == "__main__":
    main()
