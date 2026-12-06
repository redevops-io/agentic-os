"""Auto-generate and store the platform's managed secrets (see docs/SECRETS.md).

Where ``init`` looks: process env, secrets file, OS keyring, Vault (if configured); it skips any secret present in any of
them and NEVER overwrites an existing value. Which value is used (the runtime, ``secrets get`` and ``secrets list``
alike): the stored one (secrets file > OS keyring > Vault), and the environment variable only when nothing is stored; an
environment variable that differs from the stored value is ignored and reported by name. Values are never logged here.

The values are never exported into this process's environment (``os.environ``) or, on Windows, into the user's
environment variables: a consumer in this process reads one by name with ``managed_secret``, and a child process that
needs one receives it explicitly from its launcher (``managed_environment``). ``migrate_windows_user_env`` removes the
User environment variables that earlier versions wrote on Windows.
"""
from __future__ import annotations

import base64
import hmac
import logging
import os
import re
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .managed import MANAGED, OUTREACH, ManagedSecret
from agentic_os._platform.child_env import child_environment

log = logging.getLogger("agentic_os.secrets")

BEGIN = "# >>> redevops secrets (managed) >>>"
END = "# <<< redevops secrets (managed) <<<"
KEYRING_SERVICE = "redevops"
# Live bundle: KV v2 mount `vibexgen`, path `agentic-os/stack` (API path vibexgen/data/agentic-os/stack).
DEFAULT_VAULT_MOUNT = "vibexgen"
DEFAULT_VAULT_PATH = "agentic-os/stack"
#: a deployed host whose secrets are rendered from Vault records that here (the stack's ``secrets`` role writes it)
AUTHORITY_FILE = "/etc/redevops/secrets-authority"


class SecretsError(RuntimeError):
    pass


class VaultCasConflict(SecretsError):
    pass


# ── locations ──────────────────────────────────────────────────────────────────────────────────────────

def _platform(platform: Optional[str] = None) -> str:
    p = platform or sys.platform
    return "windows" if p.startswith(("win", "cygwin")) else ("macos" if p == "darwin" else "linux")


def secrets_file_path(environ: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Path:
    env = os.environ if environ is None else environ
    if env.get("REDEVOPS_SECRETS_FILE"):
        return Path(env["REDEVOPS_SECRETS_FILE"])
    if _platform(platform) == "windows":
        base = env.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "redevops" / "secrets.env"
    home = env.get("HOME") or str(Path.home())
    return Path(home) / ".config" / "redevops" / "secrets.env"


def parse_dotenv(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        out[k] = v
    return out


def read_secrets_file(path: Optional[Path] = None) -> Dict[str, str]:
    """Read-only; never raises (used on the approval hot path)."""
    try:
        p = path or secrets_file_path()
        return parse_dotenv(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_file_values(path: Path, updates: Mapping[str, str], windows: bool = False,
                       runner: Optional[Callable] = None) -> None:
    created = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created and not windows:
        os.chmod(path.parent, 0o700)
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    pending = dict(updates)
    out: List[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip().removeprefix("export ").strip() if "=" in line else None
        if key in pending and not line.lstrip().startswith("#"):
            out.append(f"{key}={pending.pop(key)}")
        else:
            out.append(line)
    if not out:
        out.append("# redevops managed secrets - KEY=value, compose --env-file compatible. Keep private.")
    out.extend(f"{k}={v}" for k, v in pending.items())
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, ("\n".join(out) + "\n").encode())
    finally:
        os.close(fd)
    if not windows:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    if windows and runner:
        user = os.environ.get("USERNAME", "")
        runner(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"], None)


# ── shell profile ──────────────────────────────────────────────────────────────────────────────────────

def shell_block(file_expr: str) -> str:
    return "\n".join([
        BEGIN,
        "# Loads the private (0600) redevops secrets file. Values are NOT stored in this file.",
        f'{{ f="{file_expr}"; [ -f "$f" ] && {{ set -a; . "$f"; set +a; }}; unset f; }}',
        END, ""])


def rc_files(home: Path, platform: str) -> List[Path]:
    if platform == "linux":
        return [home / ".bashrc"]
    if platform == "macos":
        rcs = [home / ".zshrc"]
        if (home / ".bash_profile").exists():
            rcs.append(home / ".bash_profile")
        return rcs
    return []


def install_shell_block(rc: Path, block: str) -> str:
    """Add or replace the single managed block. Returns 'added'|'updated'|'unchanged'."""
    text = rc.read_text(encoding="utf-8") if rc.exists() else ""
    pat = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", re.S)
    if pat.search(text):
        new = pat.sub(lambda _m: block, text, count=1)
        status = "updated"
    else:
        new = text + ("" if not text or text.endswith("\n") else "\n") + ("\n" if text else "") + block
        status = "added"
    if new == text:
        return "unchanged"
    bak = backup_path(rc)
    if rc.exists() and not os.path.lexists(bak):
        _write_private_backup(bak, text, _backup_mode(rc))
    rc.write_text(new, encoding="utf-8")
    return status


def backup_path(rc: Path) -> Path:
    return rc.with_name(rc.name + ".bak-redevops")


def _backup_mode(rc: Path) -> int:
    """0600, or the rc file's own mode when that is stricter (e.g. 0400): never more open than either."""
    try:
        return stat.S_IMODE(rc.stat().st_mode) & 0o600
    except OSError:
        return 0o600


def _write_private_backup(bak: Path, text: str, mode: int) -> None:
    """Create the backup with its final mode from the first byte: O_EXCL (no reuse of a file or link someone placed
    there), O_NOFOLLOW where the platform has it, and an explicit fchmod so the umask cannot widen it."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(bak), flags, mode)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
    finally:
        if fd != -1:
            os.close(fd)


def tighten_shell_backup(rc: Path) -> Optional[str]:
    """An rc backup written by an earlier version may be readable by others (it was created with the default mode).
    Tighten it to 0600 (or the rc file's stricter mode). Returns a line to report, or None when nothing was needed."""
    bak = backup_path(rc)
    try:
        st = os.lstat(bak)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return f"{bak}: not a regular file, left as it is"
    current = stat.S_IMODE(st.st_mode)
    want = current & _backup_mode(rc)
    if current == want:
        return None
    os.chmod(bak, want)
    return f"{bak}: permissions tightened from {current:04o} to {want:04o}"


# ── vault ──────────────────────────────────────────────────────────────────────────────────────────────

class VaultBundle:
    """Read-merge-write of ONE KV v2 secret holding all keys (KV2 write replaces the whole secret)."""

    def __init__(self, addr: str, token: str, mount: str, path: str, transport: Optional[Callable] = None):
        from .stores import _urllib_transport
        self.addr, self.token, self.mount, self.path = addr.rstrip("/"), token, mount, path.strip("/")
        self._t = transport or _urllib_transport

    @property
    def url(self) -> str:
        return f"{self.addr}/v1/{self.mount}/data/{self.path}"

    def _h(self) -> Dict[str, str]:
        return {"X-Vault-Token": self.token, "Content-Type": "application/json"}

    def read(self) -> Dict[str, str]:
        try:
            resp = self._t("GET", self.url, self._h(), None)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", None) == 404:
                return {}
            raise SecretsError(f"Vault is configured ({self.addr}) but unreachable or denied read "
                               f"({type(e).__name__}); not falling back to local storage.") from None
        return {str(k): str(v) for k, v in (((resp or {}).get("data") or {}).get("data") or {}).items()}

    def read_versioned(self) -> Tuple[Dict[str, str], int]:
        """(data, current KV v2 version); version 0 means the secret does not exist yet (CAS create-only)."""
        try:
            resp = self._t("GET", self.url, self._h(), None)
        except Exception as e:  # noqa: BLE001
            if getattr(e, "code", None) == 404:
                return {}, 0
            raise SecretsError(f"Vault is configured ({self.addr}) but unreachable or denied read "
                               f"({type(e).__name__}); not falling back to local storage.") from None
        d = (resp or {}).get("data") or {}
        try:
            ver = int((d.get("metadata") or {}).get("version") or 0)
        except (TypeError, ValueError):
            ver = 0
        return {str(k): str(v) for k, v in (d.get("data") or {}).items()}, ver

    def write(self, merged: Mapping[str, str], cas: Optional[int] = None) -> None:
        import json
        body: Dict[str, Any] = {"data": dict(merged)}
        if cas is not None:
            body["options"] = {"cas": cas}
        try:
            self._t("POST", self.url, self._h(), json.dumps(body).encode())
        except VaultCasConflict:
            raise
        except Exception as e:  # noqa: BLE001
            if cas is not None and getattr(e, "code", None) == 400:
                raise VaultCasConflict("Vault bundle changed since it was read (check-and-set mismatch)") from None
        except Exception as e:  # noqa: BLE001
            raise SecretsError(f"Vault write failed ({type(e).__name__}); nothing was stored locally.") from None


# ── runner / keyring ───────────────────────────────────────────────────────────────────────────────────

def _default_runner(argv: List[str], env: Optional[Mapping[str, str]]) -> int:
    # icacls / PowerShell get the allowlisted environment (Windows system variables included) plus only what the call
    # names, never the rest of this process's environment
    return subprocess.run(argv, env=child_environment(extra=dict(env or {})), capture_output=True, timeout=30).returncode


def _windows_user_env(name: str) -> Optional[str]:
    """The value of the User environment variable ``name`` (HKCU\\Environment), or None when there is none. Windows only."""
    try:
        import winreg  # noqa: PLC0415
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
        return str(value)
    except (ImportError, OSError):
        return None


#: removes one User environment variable (name in RDV_N, never on the command line) and tells running programs
_REMOVE_USER_ENV = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    "[Environment]::SetEnvironmentVariable($env:RDV_N,$null,'User')"]


def _default_keyring() -> Any:
    if os.environ.get("REDEVOPS_SECRETS_NO_KEYRING") == "1":
        return None
    try:
        import keyring  # noqa: PLC0415
        return keyring
    except Exception:  # noqa: BLE001
        return None


@dataclass
class SecretResult:
    name: str
    status: str            # generated | already-set | kept(user-provided) | weak
    where: List[str] = field(default_factory=list)
    note: str = ""


@dataclass
class Bootstrap:
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    platform: Optional[str] = None
    keyring: Any = "default"
    vault_transport: Optional[Callable] = None
    runner: Callable = _default_runner
    home: Optional[Path] = None
    user_env: Callable[[str], Optional[str]] = _windows_user_env

    def __post_init__(self) -> None:
        self.plat = _platform(self.platform)
        if self.keyring == "default":
            self.keyring = _default_keyring()
        self.home = self.home or Path(self.environ.get("HOME") or Path.home())

    # -- config
    def vault_authority(self) -> Optional[str]:
        """The record that says this host's secrets come from Vault, or None. A record that exists but cannot be read
        counts: the safe mistake is to create no second store."""
        configured = self.environ.get("REDEVOPS_SECRETS_AUTHORITY_FILE")
        if not configured and self.plat == "windows":
            return None
        path = Path(configured or AUTHORITY_FILE)
        try:
            first = path.read_text(encoding="utf-8").split("\n", 1)[0].strip()
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError):
            return str(path)
        return str(path) if first == "vault" else None

    def _refuse_second_store(self) -> None:
        record = self.vault_authority()
        if record:
            raise SecretsError(
                f"this host's secrets are rendered from Vault ({record}). A local secrets file, and a shell block that "
                "exports it, would override the rendered values. Change the secret in Vault and render it again, or set "
                "VAULT_ADDR and VAULT_TOKEN to work against Vault directly.")

    @property
    def file(self) -> Path:
        return secrets_file_path(self.environ, self.platform)

    def vault_configured(self) -> bool:
        return bool(self.environ.get("VAULT_ADDR") and self.environ.get("VAULT_TOKEN"))

    def vault(self) -> VaultBundle:
        return VaultBundle(self.environ["VAULT_ADDR"], self.environ["VAULT_TOKEN"],
                           self.environ.get("VAULT_MOUNT", DEFAULT_VAULT_MOUNT),
                           self.environ.get("REDEVOPS_VAULT_PATH", DEFAULT_VAULT_PATH), self.vault_transport)

    def vault_location(self) -> str:
        v = self.vault()
        return f"vault:{v.mount}/{v.path}"

    # -- reading
    def _kr_get(self, name: str) -> Optional[str]:
        if not self.keyring:
            return None
        try:
            return self.keyring.get_password(KEYRING_SERVICE, name) or None
        except Exception:  # noqa: BLE001
            return None

    def locate(self, names, vault_data: Optional[Dict[str, str]] = None) -> Dict[str, List[Tuple[str, str]]]:
        """name -> [(source, value)] in precedence order env, file, keyring, vault."""
        fdata = read_secrets_file(self.file)
        out: Dict[str, List[Tuple[str, str]]] = {}
        for n in names:
            hits: List[Tuple[str, str]] = []
            if self.environ.get(n):
                hits.append(("env", self.environ[n]))
            if fdata.get(n):
                hits.append(("file", fdata[n]))
            kv = self._kr_get(n)
            if kv:
                hits.append(("keyring", kv))
            if vault_data and vault_data.get(n):
                hits.append(("vault", vault_data[n]))
            out[n] = hits
        return out

    def resolve(self, name: str) -> Tuple[Optional[str], List[str]]:
        """(the value the runtime uses, the sources that have one, the used one first): stored (file > keyring > Vault),
        else the environment (``managed_secret``'s precedence)."""
        vd = self.vault().read() if self.vault_configured() else None
        return self._ordered(self.locate([name], vd)[name])

    @staticmethod
    def _ordered(hits) -> Tuple[Optional[str], List[str]]:
        ordered = [h for h in hits if h[0] != "env"] + [h for h in hits if h[0] == "env"]
        return (ordered[0][1] if ordered else None), [h[0] for h in ordered]

    def env_differs(self, name: str, value: Optional[str]) -> bool:
        """True when the environment has ``name`` with a value other than ``value`` (the used one): it is ignored."""
        current = self.environ.get(name, "")
        return bool(current and value and not hmac.compare_digest(current.encode(), value.encode()))

    # -- init
    def init(self, backend: str = "auto", dry_run: bool = False, shell_profile: bool = True) -> Dict[str, Any]:
        use_vault = backend == "vault" or (backend == "auto" and self.vault_configured())
        if use_vault and not self.vault_configured():
            raise SecretsError("--backend vault needs VAULT_ADDR and VAULT_TOKEN to be set.")
        if not use_vault:
            self._refuse_second_store()
        vdata: Optional[Dict[str, str]] = None
        if self.vault_configured() and backend != "file" or use_vault:
            vdata = self.vault().read()
        found = self.locate(MANAGED, vdata)
        results: List[SecretResult] = []
        fresh: Dict[str, str] = {}
        for name, m in MANAGED.items():
            hits = found[name]
            if hits:
                srcs = [h[0] for h in hits]
                ok, why = m.validate(hits[0][1])
                st = "already-set" if any(s != "env" for s in srcs) else "kept(user-provided)"
                if not ok:
                    results.append(SecretResult(name, "weak", srcs, f"existing value kept but weak: {why}"))
                else:
                    results.append(SecretResult(name, st, srcs))
            else:
                fresh[name] = m.generate()
                results.append(SecretResult(name, "generated", []))
        actions: List[str] = []
        loc = self.vault_location() if use_vault else str(self.file)
        if fresh and not dry_run:
            if use_vault:
                merged = dict(vdata or {})
                for k, v in fresh.items():
                    merged.setdefault(k, v)
                self.vault().write(merged)
            else:
                # the file only: no User environment variable on Windows (every process of the user would inherit it)
                _write_file_values(self.file, fresh, self.plat == "windows", self.runner)
                self._mirror_keyring(fresh)
        for r in results:
            if r.status == "generated":
                r.where = [loc]
        if shell_profile and not use_vault and self.plat != "windows":
            expr = str(self.file) if self.environ.get("REDEVOPS_SECRETS_FILE") else \
                f"${{HOME}}/.config/redevops/secrets.env"
            for rc in rc_files(self.home, self.plat):
                if dry_run:
                    actions.append(f"would ensure managed block in {rc}")
                else:
                    actions.append(f"{rc}: {install_shell_block(rc, shell_block(expr))}")
        if self.plat != "windows":
            # a backup an earlier version left readable by others is tightened whether or not the block is managed now
            for rc in rc_files(self.home, self.plat):
                bak = backup_path(rc)
                if dry_run:
                    if os.path.lexists(bak) and stat.S_IMODE(os.lstat(bak).st_mode) & 0o077:
                        actions.append(f"would tighten the permissions of {bak} to 0600")
                    continue
                note = tighten_shell_backup(rc)
                if note:
                    actions.append(note)
        return {"results": results, "location": loc, "backend": "vault" if use_vault else "file",
                "actions": actions, "dry_run": dry_run}

    def _mirror_keyring(self, vals: Mapping[str, str]) -> None:
        if not self.keyring:
            return
        for k, v in vals.items():
            try:
                self.keyring.set_password(KEYRING_SERVICE, k, v)
            except Exception:  # noqa: BLE001
                log.debug("keyring mirror skipped for %s", k)

    # -- Windows: the User environment variables earlier versions wrote
    def _stored(self, name: str) -> Optional[str]:
        """The value this host keeps for ``name`` (secrets file, keyring, Vault), ignoring the process environment."""
        try:
            vd = self.vault().read() if self.vault_configured() else None
        except SecretsError:
            vd = None
        hits = [v for src, v in self.locate([name], vd)[name] if src != "env"]
        return hits[0] if hits else None

    def _remove_user_env(self, name: str, expected: Optional[str]) -> Dict[str, str]:
        """Remove the User environment variable ``name`` when its value is ``expected`` (the value agentic-os wrote), and
        check that it is gone. Returns {"name", "result", "message"}; result is removed | kept | failed | absent."""
        current = self.user_env(name)
        if current is None:
            return {"name": name, "result": "absent", "message": f"{name}: no User environment variable"}
        if not expected:
            return {"name": name, "result": "kept", "message": (
                f"{name}: a User environment variable exists but this host keeps no value to compare it with, so it was left "
                f"in place. Every program you start inherits it. If agentic-os wrote it, remove it with "
                f"[Environment]::SetEnvironmentVariable('{name}', $null, 'User') after storing the value "
                f"(`agentic-os secrets init`).")}
        if not hmac.compare_digest(current.encode(), expected.encode()):
            return {"name": name, "result": "kept", "message": (
                f"{name}: the User environment variable holds a different value from the one this host keeps, so it was not "
                f"written by agentic-os and was left in place. It overrides the stored value for every program you start; "
                f"remove it with [Environment]::SetEnvironmentVariable('{name}', $null, 'User') unless you set it on purpose.")}
        try:
            self.runner(list(_REMOVE_USER_ENV), {"RDV_N": name})
        except (OSError, subprocess.SubprocessError):
            pass                                            # the read-back below decides, and reports a failure
        if self.user_env(name) is not None:
            return {"name": name, "result": "failed", "message": (
                f"{name}: the User environment variable could not be removed; remove it with "
                f"[Environment]::SetEnvironmentVariable('{name}', $null, 'User')")}
        return {"name": name, "result": "removed", "message": (
            f"{name}: removed the User environment variable an earlier version wrote (the value stays in {self.file}). "
            "Programs that are already running keep their copy until they restart.")}

    def migrate_windows_user_env(self) -> List[Dict[str, str]]:
        """Remove the User environment variables that earlier versions wrote for the managed secrets, each only when its
        value equals the value this host keeps (so a variable the user set is never removed), and check each removal.
        Returns one row per managed secret that has such a variable; [] on other platforms."""
        if self.plat != "windows":
            return []
        rows = [self._remove_user_env(name, self._stored(name)) for name in MANAGED]
        return [r for r in rows if r["result"] != "absent"]

    # -- push (local -> Vault, add-only)
    def push(self, only=None, dry_run: bool = False, attempts: int = 3) -> Dict[str, Any]:
        """Copy managed secrets that exist locally (env/file/keyring) into Vault, adding ONLY keys missing
        there. Read-merge-write with check-and-set on the version read; never overwrites or drops keys."""
        if not self.vault_configured():
            raise SecretsError("push needs Vault: set VAULT_ADDR and VAULT_TOKEN (no local fallback).")
        names = list(only) if only else list(MANAGED)
        unknown = [n for n in names if n not in MANAGED]
        if unknown:
            raise SecretsError(f"unknown managed secret(s): {', '.join(unknown)}; known: {', '.join(MANAGED)}")
        b = self.vault()
        for attempt in range(attempts):
            vdata, ver = b.read_versioned()
            local = self.locate(names)
            added: List[str] = []
            skipped_present: List[str] = []
            missing_local: List[str] = []
            merged = dict(vdata)
            for n in names:
                if vdata.get(n):
                    skipped_present.append(n)
                elif local[n]:
                    merged[n] = local[n][0][1]
                    added.append(n)
                else:
                    missing_local.append(n)
            if not added or dry_run:
                break
            try:
                b.write(merged, cas=ver)
                break
            except VaultCasConflict:
                if attempt == attempts - 1:
                    raise SecretsError("Vault bundle kept changing (check-and-set conflict); nothing was "
                                       "overwritten. Re-run push.") from None
        return {"location": self.vault_location(), "added": added, "skipped_present": skipped_present,
                "missing_local": missing_local, "dry_run": dry_run}

    # -- rotate
    def rotate(self, name: str) -> str:
        m = MANAGED.get(name)
        if not m:
            raise SecretsError(f"unknown managed secret '{name}'")
        new = m.generate()
        if self.plat == "windows" and self.user_env(name) is not None:
            # a User variable an earlier version wrote holds the current value and would override the new one for every
            # program started later: remove it (checked by reading it back) before rotating, or rotate nothing
            r = self._remove_user_env(name, self._stored(name))
            if r["result"] != "removed":
                raise SecretsError(f"{r['message']} {name} was not rotated.")
        if self.vault_authority() and not self.vault_configured():
            self._refuse_second_store()
        if self.vault_configured() and (self.vault_authority() or not read_secrets_file(self.file).get(name)):
            b = self.vault()
            merged = b.read()
            merged[name] = new
            b.write(merged)
        else:
            _write_file_values(self.file, {name: new}, self.plat == "windows", self.runner)
        if self._kr_get(name):
            self._mirror_keyring({name: new})
        return new

    def status_rows(self) -> List[Dict[str, Any]]:
        vd = None
        if self.vault_configured():
            try:
                vd = self.vault().read()
            except SecretsError:
                vd = None
        rows = []
        for name, hits in self.locate(MANAGED, vd).items():
            value, where = self._ordered(hits)
            if value:
                ok, why = MANAGED[name].validate(value)
                rows.append({"name": name, "present": True, "where": where, "used": where[0], "valid": ok, "reason": why,
                             "env_differs": self.env_differs(name, value)})
            else:
                rows.append({"name": name, "present": False, "where": [], "used": "", "valid": False, "reason": "missing",
                             "env_differs": False})
        return rows


def basic_header(value: str) -> str:
    return "Authorization: Basic " + base64.b64encode(value.encode()).decode()


# ── the values this process uses (in memory, never exported) ─────────────────────────────────────────

_RESOLVED: Dict[str, str] = {}
_RESOLVED_LOCK = threading.Lock()
_MISMATCH_WARNED: set = set()


def managed_secret(name: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """The value of the managed secret ``name`` for a consumer in this process, or "" when none is configured.

    The stored value wins: the one ``ensure_secrets`` resolved at start-up (secrets file, keyring or Vault), else the
    secrets file read now. The environment variable (``environ``, default ``os.environ``) is used only when nothing is
    stored, as in a container that receives the secret from its deployment. An environment variable that differs from
    the stored value (a stale copy, for example a Windows User variable an earlier version wrote) is ignored and logged
    once by name. The value is returned to the caller and never written into the environment."""
    env = os.environ if environ is None else environ
    with _RESOLVED_LOCK:
        stored = _RESOLVED.get(name, "")
    stored = stored or read_secrets_file().get(name, "")
    current = env.get(name, "")
    if stored:
        if current and not hmac.compare_digest(current.encode(), stored.encode()) and name not in _MISMATCH_WARNED:
            _MISMATCH_WARNED.add(name)
            log.warning("%s: the environment variable differs from the stored value and is ignored (the stored value is "
                        "used). Remove the variable, or change the value where it is stored (docs/SECRETS.md).", name)
        return stored
    return current


def managed_environment(names=None) -> Dict[str, str]:
    """{name: value} of the managed secrets that have a value (``names``, default every managed secret), for a launcher
    that passes them to one child process explicitly (for example ``docker compose``, which interpolates them)."""
    out: Dict[str, str] = {}
    for name in (names or MANAGED):
        value = managed_secret(name)
        if value:
            out[name] = value
    return out


def ensure_secrets(**kw: Any) -> Optional[Dict[str, Any]]:
    """Entrypoint hook: init once, non-fatally, and keep the resolved values in this process's memory for
    ``managed_secret``. Nothing is exported into the environment. On Windows, removes the User environment variables
    that earlier versions wrote (``Bootstrap.migrate_windows_user_env``) and logs what it did. Disabled with
    REDEVOPS_SECRETS_AUTO=0."""
    if os.environ.get("REDEVOPS_SECRETS_AUTO", "1") == "0":
        return None
    try:
        b = Bootstrap(**kw)
        res = b.init()
        for name in MANAGED:
            val = b._stored(name)                           # file, keyring or Vault; never the environment
            if val:
                with _RESOLVED_LOCK:
                    _RESOLVED[name] = val
        for row in b.migrate_windows_user_env():
            if row["result"] == "removed":
                # this process inherited the variable at start: drop that copy too, so no child inherits it (the value
                # stays available to this process through managed_secret)
                stored = b._stored(row["name"])
                if stored and hmac.compare_digest(os.environ.get(row["name"], "").encode(), stored.encode()):
                    with _RESOLVED_LOCK:
                        _RESOLVED[row["name"]] = stored
                    os.environ.pop(row["name"], None)
                log.info("%s", row["message"])
            else:
                log.warning("%s", row["message"])
        log.info("redevops secrets ready (%s)", res["location"])
        return res
    except Exception as e:  # noqa: BLE001
        log.warning("redevops secrets bootstrap failed: %s. Run `agentic-os secrets init`.", e)
        return None
