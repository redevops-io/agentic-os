"""Scoped credentials for external agents on a locally installed app, and discovery of the running local gateway.

The desktop app serves on loopback and admits only the window that holds its launch code. An external agent (Claude
Desktop, Gemini CLI, a local model) needs a way in that is not the window's session and is not unrestricted:

* ``LocalAgentStore`` keeps one record per connected agent in the per-user state directory: a name, the grants it was
  given, when it was created, last used and revoked, and the SHA-256 of its token. The token itself is written once to
  a file only the user can read (``tokens/<id>.token``, mode 0600), so a client is configured with a file PATH and never
  holds a secret in its own settings; nobody types or constructs a token.
* **Each connected agent has a name no other connected agent has**: connecting one under a name another active agent already
  has (compared as a screen shows names: on one line, NFKC, ignoring case, and with letters that look alike across scripts counted
  as the same, by the Unicode confusable skeleton of UTS #39) is refused, so the person can tell them apart on every screen. A word of
  a name that mixes scripts (a Cyrillic letter inside a Latin word) is refused too; a name written in one script, any script, is fine. A store written before that rule may hold such twins; they keep working and every screen shows each of them with its id
  appended (``LocalAgentStore.labels``). Stored names are never rewritten.
* **No agent exists until the user connects one**, and an agent gets the grants named when it was connected, from the
  read grants this build's gateway offers. There is no grant that means "everything", an unknown grant is refused, and
  a revoked or unknown token is nobody.
* ``publish_gateway`` writes ``gateway.json`` (address, process id, version) next to the store while the app is
  serving and removes it when it stops; ``discover_gateway`` reads it and reports a stale file (the process is gone) as
  "not running" instead of pointing an agent at a dead or reused port.

Standard library only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import threading
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ENV_DIR = "AGENTIC_OS_LOCAL_AGENTS_DIR"
#: what ANY way of connecting an agent can grant: reading. The command line grants nothing else, so an agent that can run
#: commands cannot give itself more.
GRANTABLE = ("projects.read", "missions.read", "sources.read", "dashboards.read", "knowledge.read")
#: permissions of the tools that work with applications and media. Only the person at the app gives these, on its screen
#: (projects/desktop_api.py), and only for tools this installation serves.
ACTING = ("apps.use", "apps.records.read", "apps.records.write", "apps.install", "media.read", "media.edit", "media.generate")
#: those of them that let an agent change or make something (records and new files at once; everything else as a proposal)
WRITING = frozenset({"apps.records.write", "apps.install", "media.edit", "media.generate"})
#: knowledge.read (passages from the person's registered documents) is NOT a default either: it is the only grant that lets what a person wrote reach the
#: program that connected the agent, and that program may send it to the model it uses. sources.read finds the NAMES of sources and never their content.
#: dashboards.read is NOT a default: the dashboards hold test results and business figures, so it is granted by naming it.
DEFAULT_GRANTS = ("projects.read", "missions.read", "sources.read")
TOKEN_PREFIX = "rla_"                                   # rAIls local agent
SCHEMA = "agentic-os.local-agents/1"
GATEWAY_SCHEMA = "agentic-os.local-gateway/1"
#: which client an agent was connected for (free text for the person; it also orders the settings a Store build returns)
CLIENTS = ("generic", "gemini-cli", "claude-desktop", "claude-code", "cursor", "local-model")


#: the stable loopback ports an installed desktop app listens on for connected agents (the first free one), besides its per-run UI
#: port: MCP clients and the bundled helper ``rails-mcp`` need an address that does not change every run. The helper tries them
#: in this order (deploy/mcp-helper/src/main.rs keeps the same list). Every desktop build, the same (docs/EDITIONS.md).
AGENT_PORTS = (47615, 47616, 47617)
ENV_AGENT_PORTS = "AGENTIC_OS_AGENT_PORTS"
#: where the MCP Streamable-HTTP endpoint of the gateway is served (agentic_os/agent_gateway/protocols/streamable.py)
MCP_HTTP_PATH = "/api/agent-gateway/mcp-http"
HELLO_PATH = "/api/agent-gateway/hello"
HELLO_CONTEXT = "rails-agent-hello/1"
HELPER_NAME = "rails-mcp"
HELLO_KID = re.compile(r"^[0-9a-fA-F]{16}$")
HELLO_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def hello_proof(key: bytes, nonce: str, port: int) -> str:
    return hmac.new(key, f"{HELLO_CONTEXT}|{nonce}|{int(port)}".encode("ascii"), hashlib.sha256).hexdigest()


def agent_ports(env: Optional[Dict[str, str]] = None) -> Tuple[int, ...]:
    """The stable agent ports to try, in order: ``AGENTIC_OS_AGENT_PORTS`` (comma separated, or ``off``), else ``AGENT_PORTS``. Every
    desktop build listens on one, so the bundled helper reaches it the same way everywhere; a server that is not a loopback desktop
    profile never binds them (local_serve._bind_agent_port)."""
    raw = ((env if env is not None else os.environ).get(ENV_AGENT_PORTS) or "").strip().lower()
    if raw in ("off", "0", "none"):
        return ()
    if raw:
        out = []
        for part in raw.split(","):
            part = part.strip()
            if part.isdigit() and 1024 <= int(part) <= 65535 and int(part) not in out:
                out.append(int(part))
        return tuple(out[:8])
    return AGENT_PORTS


#: when this process started (this module is imported as the app starts: local_serve publishes the gateway through it). An agent whose
#: last use is later than this has reached this run of the app.
PROCESS_STARTED_AT = time.time()


class LocalAgentError(ValueError):
    pass


class ConnectFailed(Exception):
    """Connecting an agent failed after something of it was stored. ``may_be_connected`` is False only when everything stored for it was
    taken back (its record is revoked, its token file and every temporary copy are gone, its authority is revoked); otherwise the sentence
    names the agent and how to disconnect it, and never says it was not connected."""

    def __init__(self, sentence: str, *, may_be_connected: bool, agent_id: str = "", name: str = "") -> None:
        super().__init__(sentence)
        self.may_be_connected, self.agent_id, self.name = may_be_connected, agent_id, name


#: Windows refuses to replace a file another handle has open (a sharing violation, raised as PermissionError) and a reader can be refused
#: while a replace is under way. Both are retried a few times, under about 0.6 s in all; then the first error is raised.
_WINDOWS = os.name == "nt"
_RETRY_DELAYS = (0.02, 0.04, 0.08, 0.16, 0.32)


def _windows_retry(fn):
    first: Optional[BaseException] = None
    for delay in (*_RETRY_DELAYS, None):
        try:
            return fn()
        except PermissionError as exc:
            if not _WINDOWS:
                raise
            first = first or exc
            if delay is None:
                raise first
            time.sleep(delay)


def _replace(src: Path, dst: Path) -> None:
    _windows_retry(lambda: os.replace(src, dst))


#: one lock per agents directory: every read-modify-write of agents.json in this process goes through it, so a connect, a revoke and a
#: gateway call that records the agent's last use cannot overwrite each other's change.
_STORE_LOCKS: Dict[str, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


def _store_lock(directory: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(directory)))
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


@dataclass
class AgentRecord:
    id: str
    name: str
    grants: Tuple[str, ...]
    token_sha256: str
    created_at: float
    last_used_at: Optional[float] = None
    revoked_at: Optional[float] = None
    client: str = ""                                    # which client it was connected for (free text, for the user)
    #: the paths its client was given when it was connected (``token_file``, ``agents_dir``, ``command``): paths only, never a secret.
    #: None in a record written before they were kept; ``agent_health`` then infers them (``infer_settings``).
    settings: Optional[Dict[str, str]] = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def public(self) -> Dict[str, Any]:
        d = asdict(self)
        d.pop("token_sha256")
        d.pop("settings")
        d["grants"] = list(self.grants)
        d["active"] = self.active
        return d


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass                                            # Windows: the per-user profile's ACL is the protection there


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` through a temporary file of this call only (never shared with another thread), replaced into place. On
    any failure the temporary file is removed, so no copy of what was being written (a token) is left beside it."""
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{os.urandom(6).hex()}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        _replace(tmp, path)
    except BaseException:
        _remove(tmp)
        raise


def _remove(path: Path) -> bool:
    """Remove ``path`` (retried like a replace on Windows); True when it is gone."""
    try:
        _windows_retry(lambda: path.unlink())
    except FileNotFoundError:
        return True
    except OSError:
        return not path.exists()
    return True


#: the paths an agent's settings may name (``AgentRecord.settings``)
SETTINGS_KEYS = ("token_file", "agents_dir", "command")


def _settings_of(raw: Any) -> Optional[Dict[str, str]]:
    """The stored settings paths of a record, or None (absent or not the expected shape: then they are inferred, never trusted)."""
    if not isinstance(raw, dict):
        return None
    out = {k: str(raw[k])[:1024] for k in SETTINGS_KEYS if isinstance(raw.get(k), str) and raw[k]}
    if isinstance(raw.get("inferred"), str):
        out["inferred"] = str(raw["inferred"])[:40]
    return out or None


def screen_key(name: Any) -> str:
    """A name as a screen shows it (``quoting.one_line``: whitespace, control, zero-width and direction characters become single spaces,
    trimmed), after Unicode compatibility normalisation (NFKC: fullwidth letters, ligatures), ignoring case."""
    from agentic_os.quoting import one_line  # noqa: PLC0415
    text = one_line(unicodedata.normalize("NFKC", str(name if name is not None else "")), 10_000)
    return unicodedata.normalize("NFKC", text.casefold()).strip()


def name_key(name: Any) -> str:
    """What two agent names have to differ in for a person to tell them apart on a screen: ``screen_key``, and on top of that letters
    that look alike across scripts do not count (the Unicode confusable skeleton of UTS #39: a Cyrillic "с" or a Greek "ο" reads as a
    Latin "c" or "o")."""
    from agentic_os.confusables import look_alike_key  # noqa: PLC0415
    return look_alike_key(screen_key(name))    # from screen_key: two names that read the same there are the same here


def _labelled(records: Iterable["AgentRecord"]) -> Dict[str, str]:
    """id -> how a screen names each agent: its name, or, when another agent of the store (active or disconnected: what they did stays on
    the screens) has a name that reads the same, its name followed by its id."""
    records = list(records)
    seen: Dict[str, int] = {}
    for r in records:
        k = name_key(r.name)
        seen[k] = seen.get(k, 0) + 1
    return {r.id: (f"{r.name} ({r.id})" if seen[name_key(r.name)] > 1 else r.name) for r in records}


class LocalAgentStore:
    def __init__(self, directory: "str | Path", *, clock=time.time) -> None:
        self.dir = Path(directory)
        self._clock = clock

    @staticmethod
    def from_env(env: Optional[Dict[str, str]] = None) -> Optional["LocalAgentStore"]:
        d = ((env if env is not None else os.environ).get(ENV_DIR) or "").strip()
        return LocalAgentStore(d) if d else None

    # ── storage ──────────────────────────────────────────────────────────────────────────────────────────
    @property
    def _file(self) -> Path:
        return self.dir / "agents.json"

    def _load(self) -> List[AgentRecord]:
        try:
            doc = json.loads(_windows_retry(lambda: self._file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            # an unreadable store admits nobody; it is not replaced by an empty one that would hide the revocations in it
            raise LocalAgentError(f"the local agents file cannot be read ({type(exc).__name__}); no agent is admitted") from exc
        if doc.get("schema") != SCHEMA:
            raise LocalAgentError("the local agents file has an unknown schema; no agent is admitted")
        return [AgentRecord(id=a["id"], name=a["name"], grants=tuple(a["grants"]), token_sha256=a["token_sha256"], created_at=a["created_at"],
                            last_used_at=a.get("last_used_at"), revoked_at=a.get("revoked_at"), client=a.get("client", ""),
                            settings=_settings_of(a.get("settings"))) for a in doc.get("agents", [])]

    def _save(self, records: List[AgentRecord]) -> None:
        _private_dir(self.dir)
        _write_private(self._file, json.dumps({"schema": SCHEMA, "agents": [asdict(r) | {"grants": list(r.grants)} for r in records]}, indent=1) + "\n")

    # ── the user's actions ───────────────────────────────────────────────────────────────────────────────
    def connect(self, name: str, *, grants: Iterable[str] = DEFAULT_GRANTS, client: str = "",
                allowed: Iterable[str] = GRANTABLE) -> Tuple[AgentRecord, Path]:
        """Create a credential for one agent. Returns the record and the path of its token file (the token is not returned)."""
        rec, path, _token = self.issue(name, grants=grants, client=client, allowed=allowed, token_file=True)
        return rec, path   # type: ignore[return-value]  (token_file=True: always a path)

    def issue(self, name: str, *, grants: Iterable[str] = DEFAULT_GRANTS, client: str = "", allowed: Iterable[str] = GRANTABLE,
              token_file: bool = True) -> Tuple[AgentRecord, Optional[Path], str]:
        """Create a credential for one agent: the record, the path of its token file (None with ``token_file=False``) and the token.
        The caller shows the token once, to the person who connected the agent, and keeps it nowhere. Only its SHA-256 is stored."""
        name = " ".join(str(name).split())[:80]
        if not screen_key(name):
            raise LocalAgentError("an agent needs a name the user will recognise")
        wanted = tuple(dict.fromkeys(str(g).strip() for g in grants))
        offered = tuple(g for g in dict.fromkeys(allowed) if g in GRANTABLE or g in ACTING)     # never anything else
        unknown = [g for g in wanted if g not in offered]
        if unknown or not wanted:
            hint = (" (permissions for applications and media are given only on the app's own screen)"
                    if any(g in ACTING for g in unknown) else "")
            raise LocalAgentError(f"not grantable here: {unknown or 'nothing was named'}; grantable: {', '.join(offered)}{hint}")
        with _store_lock(self.dir):
            records = self._load()
            self._refuse_taken(name, records)
            token = TOKEN_PREFIX + secrets.token_urlsafe(32)
            rec = AgentRecord(id="agent-" + secrets.token_hex(6), name=name, grants=wanted, token_sha256=hashlib.sha256(token.encode()).hexdigest(),
                              created_at=self._clock(), client=str(client)[:40])
            records.append(rec)
            self._save(records)                        # a failure here stored nothing (the temporary copy is removed): the error stands
            if not token_file:
                return rec, None, token
            path = self.dir / "tokens" / f"{rec.id}.token"
            try:
                _private_dir(self.dir / "tokens")
                _write_private(path, token + "\n")
            except Exception as exc:
                # the record without its token: take the record back, so no agent is listed that was never handed a credential
                self._undo_record(rec, exc)
            return rec, path, token

    def _undo_record(self, rec: AgentRecord, exc: BaseException) -> None:
        why = f"{type(exc).__name__}: {exc}"[:200]
        try:
            _windows_retry(lambda: self._save([r for r in self._load() if r.id != rec.id]))
            gone = _remove(self.dir / "tokens" / f"{rec.id}.token")
        except Exception:                                  # noqa: BLE001 - reported below as "may still be listed"
            gone = False
        if gone and all(r.id != rec.id for r in self._load_or_empty()):
            raise ConnectFailed(f"the agent was not connected: its credential could not be written ({why})", may_be_connected=False,
                                agent_id=rec.id, name=rec.name) from exc
        raise ConnectFailed(_may_be_connected(rec.name, rec.id, why), may_be_connected=True, agent_id=rec.id, name=rec.name) from exc

    def _load_or_empty(self) -> List[AgentRecord]:
        try:
            return self._load()
        except LocalAgentError:
            return [AgentRecord(id="?", name="?", grants=(), token_sha256="", created_at=0.0)]   # unreadable: assume nothing was removed

    @staticmethod
    def _refuse_taken(name: str, records: List[AgentRecord], *, exclude: str = "") -> None:
        """Refuse ``name`` when a person could not tell it from another agent on a screen: an active agent has a name that reads the same,
        a screen already shows that text for an agent (a twin's name with its id appended), or it imitates the marking of a name an
        agent chose for itself. Every way of naming a local agent (connecting now; renaming, should it be added) goes through here."""
        from agentic_os.projects.approval_center import SELF_CHOSEN  # noqa: PLC0415
        from agentic_os.confusables import mixed_scripts  # noqa: PLC0415
        key = name_key(name)
        if SELF_CHOSEN in screen_key(name) or name_key(SELF_CHOSEN) in key:
            raise LocalAgentError(f"an agent's name cannot contain {SELF_CHOSEN!r}: screens use it to mark a name an agent chose for itself")
        others = [r for r in records if r.id != exclude]
        taken = next((r for r in others if r.active and name_key(r.name) == key), None)
        if taken is None:
            labels = _labelled(records)
            taken = next((r for r in others if labels[r.id] != r.name and name_key(labels[r.id]) == key), None)
        if taken is not None:
            raise LocalAgentError(f"another connected agent is already called {taken.name!r} ({taken.id}), and this name reads the same on "
                                  "a screen; two such agents cannot be told apart on the app's screens. Choose another name, or disconnect "
                                  "that agent first")
        for word in screen_key(name).split():
            mixed = mixed_scripts(word)
            if mixed:
                raise LocalAgentError(f"the word {word!r} mixes letters of different scripts ({', '.join(mixed)}), so it can pass for "
                                      "another name on a screen. Write each word in one script")

    def labels(self) -> Dict[str, str]:
        """id -> how every screen names each agent of this store (see ``_labelled``). The stored names are not changed."""
        return _labelled(self._load())

    def label_of(self, agent_id: str) -> str:
        """How a screen names this agent, or "" when the store has no such agent."""
        return self.labels().get(agent_id, "")

    def revoke(self, agent_id: str) -> bool:
        with _store_lock(self.dir):
            records = self._load()
            hit = False
            for r in records:
                if r.id == agent_id and r.active:
                    r.revoked_at, hit = self._clock(), True
            if hit:
                self._save(records)
            _remove(self.dir / "tokens" / f"{agent_id}.token")
            return hit

    def set_settings(self, agent_id: str, settings: Optional[Dict[str, str]]) -> bool:
        """Keep the paths an active agent's client was given (paths only). True when the record was changed."""
        with _store_lock(self.dir):
            records = self._load()
            hit = False
            for r in records:
                if r.id == agent_id and r.active and r.settings != settings:
                    r.settings, hit = settings, True
            if hit:
                self._save(records)
            return hit

    def reissue(self, agent_id: str) -> Tuple[AgentRecord, Path]:
        """A new token for an active agent whose token file is gone, written to the same file: its id, name, grants, authority and the
        documents it may read stay as they are, and a client whose settings name that file works again. Refused while the file is in
        place (that would cut off a client that works). The old token stops working: only the new one's SHA-256 is kept."""
        with _store_lock(self.dir):
            records = self._load()
            rec = next((r for r in records if r.id == agent_id and r.active), None)
            if rec is None:
                raise LocalAgentError("no connected agent with this id")
            path = self.dir / "tokens" / f"{rec.id}.token"
            if path.exists():
                raise LocalAgentError("its token file is in place, so nothing was changed: an agent that cannot reach the app needs new "
                                      "settings, not a new token")
            token = TOKEN_PREFIX + secrets.token_urlsafe(32)
            rec.token_sha256 = hashlib.sha256(token.encode()).hexdigest()
            rec.last_used_at = None                    # the new token has not been used: no earlier use may count as evidence for it
            self._save(records)
            try:
                _private_dir(self.dir / "tokens")
                _write_private(path, token + "\n")
            except Exception as exc:
                raise LocalAgentError(f"the new token file could not be written ({type(exc).__name__}); the agent still needs reconnecting") from exc
            return rec, path

    def list(self) -> List[AgentRecord]:
        return self._load()

    def listing(self) -> List[Dict[str, Any]]:
        """The agents as a list screen shows them: each record's public fields and its ``label`` (the name, with the id appended when another
        agent's name reads the same)."""
        records = self._load()
        labels = _labelled(records)
        return [r.public() | {"label": labels[r.id]} for r in records]

    # ── what the gateway asks ────────────────────────────────────────────────────────────────────────────
    def verify(self, token: str, *, touch: bool = True) -> Optional[AgentRecord]:
        """The active agent this token belongs to, or None. Constant-time over the stored hashes; a store that cannot be
        read admits nobody."""
        if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with _store_lock(self.dir):
            try:
                records = self._load()
            except LocalAgentError:
                return None
            found = None
            for r in records:
                if hmac.compare_digest(r.token_sha256, digest) and r.active:
                    found = r
            if found is not None and touch:
                now = self._clock()
                # not a disk write per call; but the first call of this run is always recorded, so the Agents screen can tell an agent
                # that reached THIS run of the app from one that last worked before an update (``agent_health``)
                if found.last_used_at is None or now - found.last_used_at > 60 or found.last_used_at < PROCESS_STARTED_AT:
                    found.last_used_at = now
                    try:
                        self._save(records)
                    except OSError:
                        pass
            return found

    def hello_proof(self, kid: str, nonce: str, port: int) -> Optional[str]:
        """Prove to a connected agent's helper that this is the app that issued its token, before the helper sends the token:
        ``HMAC-SHA256(key = sha256(token), "rails-agent-hello/1|<nonce>|<port>")`` for the active agent whose token hash starts with
        ``kid`` (16 hex), or None. Only the app knows the hash; the port the helper connected to is in the message, so an answer
        relayed from another port does not verify. Nothing is written (no last use: nobody has authenticated)."""
        if not (isinstance(kid, str) and HELLO_KID.match(kid) and isinstance(nonce, str) and HELLO_NONCE.match(nonce)):
            return None
        try:
            records = self._load()
        except LocalAgentError:
            return None
        found = next((r for r in records if r.active and hmac.compare_digest(r.token_sha256[:len(kid)], kid.lower())), None)
        if found is None:
            return None
        return hello_proof(bytes.fromhex(found.token_sha256), nonce, port)

    def grants_of(self, agent_id: str) -> Tuple[str, ...]:
        """The grants of an agent as they are NOW (so a revocation takes effect on the next call)."""
        try:
            return next((r.grants for r in self._load() if r.id == agent_id and r.active), ())
        except LocalAgentError:
            return ()


# ── discovery of the running local gateway ───────────────────────────────────────────────────────────────

def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        handle = k32.OpenProcess(0x1000, False, pid)                                # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            # OpenProcess succeeds for a process that has EXITED as long as anyone still holds a handle to it (its parent, for one):
            # only an exit code of STILL_ACTIVE (259) means it is running.
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def publish_gateway(directory: "str | Path", *, port: int, version: str = "", pid: Optional[int] = None,
                    agent_port: Optional[int] = None) -> Path:
    """``agent_port``: the stable loopback port this instance also listens on for connected agents (``agent_ports``), if any."""
    d = Path(directory)
    _private_dir(d)
    path = d / "gateway.json"
    doc: Dict[str, Any] = {"schema": GATEWAY_SCHEMA, "url": f"http://127.0.0.1:{int(port)}", "pid": int(pid or os.getpid()),
                           "started_at": time.time(), "version": version}
    if agent_port:
        doc["agent_url"] = f"http://127.0.0.1:{int(agent_port)}"
    _write_private(path, json.dumps(doc, indent=1) + "\n")
    return path


def unpublish_gateway(directory: "str | Path", *, pid: Optional[int] = None) -> None:
    """Remove the discovery file, but only our own: a newer instance's file is left alone."""
    path = Path(directory) / "gateway.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if int(doc.get("pid", -1)) == int(pid or os.getpid()):
            path.unlink()
    except (OSError, ValueError):
        pass


def discover_gateway(directory: "str | Path") -> Dict[str, Any]:
    """``{"running": True, "url": ...}`` or ``{"running": False, "reason": ...}``. Never a URL for a process that is gone."""
    path = Path(directory) / "gateway.json"
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"running": False, "reason": "the app is not running (no local gateway is published)"}
    except (OSError, ValueError):
        return {"running": False, "reason": "the local gateway file cannot be read"}
    url = str(doc.get("url", ""))
    if doc.get("schema") != GATEWAY_SCHEMA or not url.startswith("http://127.0.0.1:"):
        return {"running": False, "reason": "the local gateway file is not one this app wrote"}
    if not _alive(int(doc.get("pid", -1))):
        return {"running": False, "reason": "the app is not running (its last gateway file is stale)"}
    out = {"running": True, "url": url, "pid": int(doc["pid"]), "version": str(doc.get("version", ""))}
    if isinstance(doc.get("started_at"), (int, float)):
        out["started_at"] = float(doc["started_at"])
    agent_url = str(doc.get("agent_url", ""))
    if re.fullmatch(r"http://127\.0\.0\.1:\d{4,5}", agent_url):
        out["agent_url"] = agent_url
        out["mcp_url"] = agent_url + MCP_HTTP_PATH
    return out


# ── authority: what a connected agent may do, for how long ───────────────────────────────────────────────

#: which capabilities each grant covers in the agent's authority envelope. max_tier 0: nothing side-effecting can run under it.
GRANT_PATTERNS = {"projects.read": "projects.*", "missions.read": "missions.*", "sources.read": "sources.*", "dashboards.read": "dashboards.*", "knowledge.read": "knowledge.*"}
DEFAULT_DAYS = 30.0
MAX_DAYS = 90.0
TENANT = "local"


def envelope_key(agent_id: str) -> str:
    return f"{TENANT}:{agent_id}"


def issue_authority(record: AgentRecord, authority_db: str, *, days: float = DEFAULT_DAYS, max_actions: int = 5000) -> str:
    """Store the authority envelope of a connected agent and return its digest. The production profile runs the gateway
    fail-closed: without this envelope the agent's token admits it to the gateway and every call is then denied. The
    envelope expires (30 days by default, 90 at most), grants read capabilities at tier 0 only, cannot delegate, and has
    an action budget; renewing is connecting again."""
    from agentic_os.mission.authority import AuthorityEnvelope, AutonomyBudget, Grant, SqliteEnvelopeStore   # noqa: PLC0415
    days = float(days)
    if not 0 < days <= MAX_DAYS:
        raise LocalAgentError(f"an agent's authority lasts between a moment and {int(MAX_DAYS)} days")
    now = time.time()
    acting = [g for g in record.grants if g in ACTING]
    scoped = [Grant(capability=GRANT_PATTERNS[g], max_tier=0) for g in record.grants if g in GRANT_PATTERNS]
    if acting:                                   # each capability those permissions cover, by name, at its own tier
        from agentic_os.agent_gateway.agent_tokens import capability_tiers   # noqa: PLC0415
        scoped += [Grant(capability=n, max_tier=t) for n, t in sorted(capability_tiers(acting).items())]
    env = AuthorityEnvelope(
        tenant=TENANT, principal=f"local-agent:{record.id}", mission_id=envelope_key(record.id),
        goal=f"external agent {record.name!r} using this installation through the governed gateway",
        grants=tuple(scoped),
        budget=AutonomyBudget(usd=0.0, max_actions=int(max_actions), max_children=0, max_depth=0, max_parallel=4),
        may_delegate=False, issued_at=now, expires_at=now + days * 86400)
    SqliteEnvelopeStore(authority_db).put(env)
    return env.digest()


def authority_view(env: Optional[Dict[str, str]] = None, *, clock=time.time) -> Dict[str, Any]:
    """What each connected agent is allowed, read from the authority store itself (not from the agent list): per agent its stored
    envelope's capabilities and tiers, when it was issued and ends, its action budget, whether it may delegate, and its state
    (``active``, ``expired``, ``revoked`` or ``missing``: no envelope, so the fail-closed gateway denies every call). Nothing secret is
    in it. A store that cannot be read is said to be so; nothing is guessed."""
    env = dict(os.environ if env is None else env)
    store = LocalAgentStore.from_env(env)
    db = (env.get("AGENTIC_OS_AUTHORITY_DB") or "").strip()
    if store is None or not db:
        return {"available": False, "reason": "this installation keeps no agent authority (no agents directory or authority store)", "agents": []}
    try:
        records = store.list()
        labels = _labelled(records)
        from agentic_os.mission.authority import SqliteEnvelopeStore   # noqa: PLC0415
        envelopes = SqliteEnvelopeStore(db)
        now = clock()
        rows = []
        for r in records:
            key = envelope_key(r.id)
            env_ = envelopes.get(key)
            revoked = bool(envelopes.is_revoked(key)) or not r.active
            row: Dict[str, Any] = {"id": r.id, "label": labels[r.id], "client": r.client, "grants": list(r.grants),
                                   "connected_at": r.created_at, "last_used_at": r.last_used_at, "revoked_at": r.revoked_at}
            if env_ is None:
                row.update(state="revoked" if revoked else "missing", authority=None)
            else:
                row["state"] = "revoked" if revoked else ("expired" if env_.expires_at <= now else "active")
                row["authority"] = {"issued_at": env_.issued_at, "expires_at": env_.expires_at, "may_delegate": bool(env_.may_delegate),
                                    "max_actions": int(env_.budget.max_actions), "max_parallel": int(env_.budget.max_parallel),
                                    "spend_usd": float(env_.budget.usd), "digest": env_.digest(),
                                    "capabilities": [{"capability": g.capability, "max_tier": int(g.max_tier)} for g in env_.grants]}
            rows.append(row)
    except Exception as exc:  # noqa: BLE001 - said, not guessed
        return {"available": False, "reason": f"the authority store could not be read ({type(exc).__name__})", "agents": []}
    return {"available": True, "agents": rows, "default_days": DEFAULT_DAYS, "max_days": MAX_DAYS}


def revoke_authority(agent_id: str, authority_db: str) -> None:
    from agentic_os.mission.authority import SqliteEnvelopeStore   # noqa: PLC0415
    SqliteEnvelopeStore(authority_db).revoke(envelope_key(agent_id))


def connect_agent(name: str, *, grants: Iterable[str] = DEFAULT_GRANTS, client: str = "", days: float = DEFAULT_DAYS,
                  env: Optional[Dict[str, str]] = None, allowed: Iterable[str] = GRANTABLE) -> Dict[str, Any]:
    """Everything connecting an agent means on an installed app: the credential, its token file and its authority."""
    env = dict(os.environ if env is None else env)
    store = LocalAgentStore.from_env(env)
    db = (env.get("AGENTIC_OS_AUTHORITY_DB") or "").strip()
    if store is None or not db:
        raise LocalAgentError("this is not an installed app profile: no agents directory or no authority store is configured")
    if not 0 < float(days) <= MAX_DAYS:
        raise LocalAgentError(f"an agent's authority lasts between a moment and {int(MAX_DAYS)} days")
    from agentic_os.distribution import is_mac_app_store  # noqa: PLC0415
    store_build = is_mac_app_store()
    try:
        # The Store build writes no token file: no other app may read the app's container (macOS App Data protection), so a path to
        # it would be useless to a client; the token is shown once instead, and the client keeps it in its own settings.
        rec, token_file, token = store.issue(name, grants=grants, client=client, allowed=allowed, token_file=not store_build)
    except (LocalAgentError, ConnectFailed):
        raise
    except Exception as exc:                              # nothing was stored (the store writes the record first, or not at all)
        raise ConnectFailed(f"the agent was not connected: {type(exc).__name__}: {exc}"[:300], may_be_connected=False, name=str(name)) from exc
    try:
        digest = issue_authority(rec, db, days=days)
        gateway = discover_gateway(store.dir)
        if store_build:
            setup = store_client_setup(token, gateway, client=client, env=env)
            server = setup["mcp_server"]
        else:
            # every other build: the same bundled helper, reading the token from the private file (no secret is printed); the Node.js
            # bridge stays an optional alternative for a client that prefers it, and the only one where no helper is bundled (a source
            # checkout)
            # handed out through paths that outlive an update (a snap refresh changes the revision directory of $HOME: review F2)
            token_file = stable_user_path(str(token_file), env)
            node = mcp_server_config(token_file, stable_user_path(str(store.dir), env))
            setup = file_client_setup(token_file, gateway, node, client=client, env=env)
            server = setup["mcp_server"] or node
    except Exception as exc:
        # no credential without the authority that bounds it, and no agent the person is told did not connect
        _undo_connect(store, rec, db, exc)
    # what the client was given, so the Agents screen can check later that it still leads to this app (``agent_health``). Paths only. A
    # failure here loses no credential: the paths are then inferred like those of an agent connected before they were kept.
    handed = {"command": str(server.get("command") or "")}
    if token_file is not None:                                   # the Store build writes none
        handed.update(token_file=str(token_file), agents_dir=str(node["env"]["RAILS_AGENTS_DIR"]))
    try:
        store.set_settings(rec.id, _settings_of(handed))
    except (OSError, LocalAgentError):
        pass
    out = {"agent": rec.public(), "token_file": str(token_file or ""), "authority_digest": digest, "expires_in_days": float(days),
           "gateway": gateway, "mcp_server": server}
    if store_build:
        out.update({"token": token, "token_shown_once": True, "mcp_http": setup["mcp_http"], "setup": setup["setup"],
                    "setup_notes": setup["notes"]})
    elif setup["mcp_server"] is not None:
        out.update({"mcp_server_node": node, "setup": setup["setup"], "setup_notes": setup["notes"]})
    return out


# ── how a client reaches the Store app: the bundled stdio helper, or the MCP endpoint on the stable agent port ───────────────

def helper_path(env: Optional[Dict[str, str]] = None) -> Optional[Path]:
    """The bundled stdio helper beside the frozen sidecar (macOS ``<App>.app/Contents/MacOS/rails-mcp``, Linux ``/usr/bin/rails-mcp``,
    Windows ``rails-mcp.exe`` in the install folder), or None outside an installed app (a source checkout).

    The path handed to a client must still lead to the helper after an update: in a snap the revision directory changes, so the
    snap's ``current`` link is handed out; an AppImage is mounted at a new temporary place at every start, so the helper is copied
    to the agents directory (``stable_helper``) by the caller."""
    import sys  # noqa: PLC0415
    if not getattr(sys, "frozen", False):
        return None
    p = Path(sys.executable).resolve().parent / (HELPER_NAME + (".exe" if os.name == "nt" else ""))
    if not p.is_file():
        return None
    e = os.environ if env is None else env
    # the instance name, not the snap name: a parallel install `name_x` must be handed its own /snap/name_x/current, never name's
    snap, name = (e.get("SNAP") or "").rstrip("/"), (e.get("SNAP_INSTANCE_NAME") or e.get("SNAP_NAME") or "").strip()
    if snap and name and str(p).startswith(snap + "/"):
        current = Path("/snap") / name / "current" / str(p)[len(snap) + 1:]
        if current.is_file():
            return current
    return p


def _transient_helper(helper: Path, env: Optional[Dict[str, str]] = None) -> bool:
    """True when the helper's path does not outlive this run, or may later lead to another program:
    - an AppImage (``APPIMAGE`` set by its runtime) is mounted at a new temporary place at every start (only a helper inside that mount,
      ``APPDIR``, is such a path: an ``APPIMAGE`` leaked into another build's environment changes nothing);
    - a macOS app run straight from a mounted disk image (``/Volumes/...``): after the image is ejected, another user can mount their own
      image under the same volume name and put their own ``rails-mcp`` at that path, which the client would then start with this user's
      token file (review F1);
    - a translocated macOS app (``.../AppTranslocation/<uuid>/...``), a path that is gone after a restart."""
    e = os.environ if env is None else env
    s = str(helper)
    if (e.get("APPIMAGE") or "").strip():
        appdir = (e.get("APPDIR") or "").rstrip("/")
        if not appdir or s.startswith(appdir + "/"):
            return True
    return s.startswith("/Volumes/") or "/AppTranslocation/" in s


def stable_helper(helper: Path, agents_dir: "str | Path", env: Optional[Dict[str, str]] = None, *, copy: bool = True) -> Path:
    """The helper at a path that outlives this run and leads only to this app's helper. A helper at a transient path (``_transient_helper``:
    an AppImage, a mounted disk image, a translocated app) is copied to ``<agents dir>/bin/`` (private to the user; on macOS the copy keeps
    its embedded signature) and refreshed when the app's copy differs, as the Node.js bridge is (``installed_bridge``)."""
    if not _transient_helper(helper, env):
        return helper
    # copy=False: only the path of the private copy (a listing writes nothing; every start refreshes the copy: refresh_helper_copy)
    return _copy_helper(helper, agents_dir) if copy else Path(agents_dir) / "bin" / helper.name


def refresh_helper_copy(agents_dir: "str | Path", env: Optional[Dict[str, str]] = None) -> Optional[Path]:
    """At every start (``local_serve.serve``): bring the private copy of the helper up to date, so agents connected before an update run the
    new helper without being connected again (review F3). Copies when this run's helper is at a transient path, and refreshes a copy made
    by an earlier run (an app later moved to Applications keeps the copy its earlier agents point at current)."""
    found = helper_path(env)
    if found is None:
        return None
    if _transient_helper(found, env) or (Path(agents_dir) / "bin" / found.name).is_file():
        return _copy_helper(found, agents_dir)
    return None


def stable_user_path(path: str, env: Optional[Dict[str, str]] = None) -> str:
    """A path in the person's data handed to a client, made to outlive an update. In a strict snap ``$HOME`` is ``$SNAP_USER_DATA``
    (``~/snap/<instance>/<revision>``), which a refresh copies to the next revision; the link ``~/snap/<instance>/current`` always names
    the revision that runs, so the token file and the agents directory are handed out through it (review F2). Anything else is unchanged."""
    e = os.environ if env is None else env
    data = (e.get("SNAP_USER_DATA") or "").rstrip("/")
    if not data or not (e.get("SNAP") or "").strip() or not (path == data or path.startswith(data + "/")):
        return path
    current = os.path.join(os.path.dirname(data), "current")
    try:
        if os.path.realpath(current) != os.path.realpath(data):
            return path
    except OSError:
        return path
    return current + path[len(data):]


def _copy_helper(helper: Path, agents_dir: "str | Path") -> Path:
    dest = Path(agents_dir) / "bin" / helper.name
    data = helper.read_bytes()
    try:
        if dest.is_file() and dest.read_bytes() == data:
            return dest
    except OSError:
        pass
    _private_dir(dest.parent)
    tmp = dest.with_name(f"{helper.name}.tmp-{os.getpid()}-{os.urandom(6).hex()}")
    try:
        tmp.write_bytes(data)
        os.chmod(tmp, 0o700)
        _replace(tmp, dest)
    except BaseException:
        _remove(tmp)
        raise
    return dest


#: what a Windows terminal expands inside double quotes: %VAR% (cmd.exe), $var and `x (PowerShell), !VAR! (cmd.exe with delayed
#: expansion); and the quote itself. No quoting keeps all of them literal in both shells, so a word holding one is refused (review R-F5).
WINDOWS_EXPANDS = frozenset('%$`!"')


class NotShellSafe(ValueError):
    """A word that no quoting keeps literal in the terminal it would be pasted into (a Windows path with % or $ in it)."""


def _windows_terminal() -> bool:
    """Whether the command is pasted into a Windows terminal (cmd.exe or PowerShell): the system the app runs on."""
    return os.name == "nt"


def _shell_word(s: str) -> str:
    """One argument of a command line the person pastes into a terminal: POSIX single quotes, or on Windows double quotes, which
    cmd.exe and PowerShell both keep spaces, &, |, <, >, ^, ( and ) literal in (cmd.exe keeps single quotes as part of the argument;
    review F5). On Windows a word with a character either shell still expands inside double quotes (``WINDOWS_EXPANDS``) raises
    ``NotShellSafe``: the caller then offers no command, only the JSON settings, which no shell reads."""
    if _windows_terminal():
        bad = sorted(set(s) & WINDOWS_EXPANDS)
        if bad:
            raise NotShellSafe(" ".join(bad))
        # a backslash run before the closing quote is doubled, or the command-line parser reads the last one as escaping the quote
        tail = len(s) - len(s.rstrip("\\"))
        return '"' + s + "\\" * tail + '"'
    return shlex.quote(s)


def _claude_code_entry(env_words: List[Tuple[str, str]], helper: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The Claude Code command (``claude mcp add``), or, when a word of it cannot be quoted for this system's terminal, no command and
    the note that says why and what to use instead."""
    try:
        envs = " ".join(f"--env {k}={_shell_word(v) if v else ''}" for k, v in env_words)
        text = f"claude mcp add --transport stdio {envs} rails -- {_shell_word(helper)}"
    except NotShellSafe as e:
        return None, (f"No Claude Code command is offered: a path in it holds a character a Windows terminal expands even inside "
                      f"quotes ({e}). Use the JSON settings instead: Claude Code reads the same mcpServers entry from a .mcp.json "
                      "file in the project folder.")
    return {"title": "Claude Code", "kind": "command", "where": "Run this once in a terminal.", "text": text}, None


#: the clients the setup is written for, in the order they are offered; the one the person picked comes first
SETUP_CLIENTS = ("claude-desktop", "claude-code", "cursor", "gemini-cli", "generic")
#: what the advanced web-address entry says about itself (shown with it, in every view that shows the settings)
HTTP_RISK = ("Use this only for a client that cannot start a local command. The client sends the token to this address without "
             "checking who answers: if the app is closed, any program on this Mac that takes the port first receives the token. "
             "The settings above start the helper, which checks that it is talking to this app before it sends the token.")


def store_client_setup(token: str, gateway: Dict[str, Any], *, client: str = "", env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """What a person pastes into each MCP client to connect it to the Store app, with the token in it (shown once, kept nowhere here).

    Every client's settings start the bundled helper ``rails-mcp`` (stdio) by its absolute path, with the token in its environment.
    The helper asks the port to prove it is the app that issued the token BEFORE it sends the token (``hello_proof``), over the
    connection that then carries the token, so a program that holds the agent port while the app is closed, or that took it
    first, never receives it. Claude Desktop, Claude Code, Cursor and Gemini CLI all start local commands.

    The bare Streamable-HTTP address with an ``Authorization`` header is offered only as an ADVANCED entry, last, that says the risk
    (``HTTP_RISK``), and only when the running app published that it listens on its agent port (``gateway["mcp_url"]``). It is never
    guessed from the port list: when the app holds no agent port there is no HTTP entry, and ``notes`` says why.
    """
    helper = helper_path()
    url = str(gateway.get("mcp_url") or "")                  # the running app's own published address, never a guessed port
    # RAILS_TOKEN_FILE is set, and empty, on purpose: a client passes its own environment to the servers it starts, and a file the
    # helper would prefer to the token (main.rs token_from_env) must not come from there in the Store build; "" counts as unset (R-F4)
    stdio = ({"command": str(helper), "args": [], "env": {"RAILS_TOKEN": token, "RAILS_TOKEN_FILE": ""}}
             if helper is not None else None)
    http = {"url": url, "headers": {"Authorization": f"Bearer {token}"}} if url else None
    entries: Dict[str, Dict[str, Any]] = {}
    code_note: Optional[str] = None
    if stdio is not None:
        servers = json.dumps({"mcpServers": {"rails": stdio}}, indent=2)
        entries["claude-desktop"] = {"title": "Claude Desktop", "kind": "json",
                                     "where": "Claude Desktop: Settings, Developer, Edit Config (claude_desktop_config.json). "
                                              "Quit and reopen Claude Desktop after saving.",
                                     "text": servers}
        code, code_note = _claude_code_entry([("RAILS_TOKEN", token), ("RAILS_TOKEN_FILE", "")], str(helper))
        if code is not None:
            entries["claude-code"] = code
        entries["cursor"] = {"title": "Cursor", "kind": "json", "where": "Cursor: ~/.cursor/mcp.json (or the project's .cursor/mcp.json).",
                             "text": servers}
        entries["gemini-cli"] = {"title": "Gemini CLI", "kind": "json", "where": "Gemini CLI: ~/.gemini/settings.json.", "text": servers}
        entries["generic"] = {"title": "Another MCP client (local command)", "kind": "json",
                              "where": "Any client that starts local MCP servers.", "text": servers}
    order = sorted(entries, key=lambda k: (k != client, SETUP_CLIENTS.index(k)))
    setup = [{"client": k, **entries[k], "advanced": False} for k in order]
    notes: List[str] = [code_note] if code_note else []
    if http is not None:
        setup.append({"client": "http", "title": "Advanced: web address (only for a client that cannot start a local command)",
                      "kind": "json", "advanced": True, "where": HTTP_RISK, "text": json.dumps({"mcpServers": {"rails": http}}, indent=2)})
    else:
        ports = ", ".join(str(p) for p in agent_ports(env)) or "none"
        notes.append(f"No web address is offered: the app holds none of its agent ports ({ports}) right now"
                     + ("" if gateway.get("running") else ", or it was not running when this agent was connected")
                     + ". The settings above start the helper, which reaches the app once it holds one.")
    if stdio is None:
        notes.append("This copy of the app has no bundled helper (rails-mcp), so no settings that start it are offered.")
    return {"mcp_server": stdio, "mcp_http": http, "setup": setup, "notes": notes}


#: what the Node.js alternative says about itself (every build but the Mac App Store one)
NODE_ALTERNATIVE = ("Only if you prefer Node.js: these settings start the app's Node.js bridge instead of the helper. They need Node.js "
                    "18 or later on this computer, on the PATH the client starts servers with.")


def file_client_setup(token_file: str, gateway: Dict[str, Any], node: Dict[str, Any], *, client: str = "",
                      env: Optional[Dict[str, str]] = None, copy: bool = True) -> Dict[str, Any]:
    """The client settings of every build but the Mac App Store one: the same bundled helper and the same clients as ``store_client_setup``,
    but the helper reads the token from the agent's private token file (``RAILS_TOKEN_FILE``), so no secret is printed or pasted. The
    Node.js bridge is offered last, as an alternative that says it needs Node.js. Without a bundled helper (a source checkout) nothing is offered here and the
    caller hands out the Node.js settings as before. No web-address entry is offered: the helper is the one way that checks the app
    before the token leaves the computer."""
    found = helper_path(env)
    if found is None:
        return {"mcp_server": None, "setup": [], "notes": ["This copy of the app has no bundled helper (rails-mcp): it is a source "
                                                            "checkout, so the Node.js bridge settings are given instead."]}
    agents_dir = Path(token_file).parent.parent
    helper = stable_helper(found, agents_dir, env) if copy else stable_helper(found, agents_dir, env, copy=False)
    stdio = {"command": str(helper), "args": [], "env": {"RAILS_TOKEN_FILE": token_file}}
    servers = json.dumps({"mcpServers": {"rails": stdio}}, indent=2)
    entries: Dict[str, Dict[str, Any]] = {
        "claude-desktop": {"title": "Claude Desktop", "kind": "json",
                           "where": "Claude Desktop: Settings, Developer, Edit Config (claude_desktop_config.json). Quit and reopen Claude "
                                    "Desktop after saving.", "text": servers},
        "cursor": {"title": "Cursor", "kind": "json", "where": "Cursor: ~/.cursor/mcp.json (or the project's .cursor/mcp.json).", "text": servers},
        "gemini-cli": {"title": "Gemini CLI", "kind": "json", "where": "Gemini CLI: ~/.gemini/settings.json.", "text": servers},
        "generic": {"title": "Another MCP client (local command)", "kind": "json", "where": "Any client that starts local MCP servers.",
                    "text": servers},
    }
    code, code_note = _claude_code_entry([("RAILS_TOKEN_FILE", token_file)], str(helper))
    if code is not None:
        entries["claude-code"] = code
    order = sorted(entries, key=lambda k: (k != client, SETUP_CLIENTS.index(k)))
    setup = [{"client": k, **entries[k], "advanced": False} for k in order]
    # last, and not "advanced": the pages fold advanced entries under a heading about the web address, which this is not
    setup.append({"client": "node", "title": "Alternative: the Node.js bridge (needs Node.js)", "kind": "json", "advanced": False,
                  "where": NODE_ALTERNATIVE, "text": json.dumps({"mcpServers": {"rails": node}}, indent=2)})
    return {"mcp_server": stdio, "setup": setup, "notes": [code_note] if code_note else []}


def _may_be_connected(name: str, agent_id: str, why: str) -> str:
    return (f"connecting the agent failed ({why}), and the agent {name!r} ({agent_id}) may still be connected. Disconnect it: Connections > "
            f"Agents, Revoke on {name!r}; or run `redevops-sidecar agent disconnect {agent_id}`.")


def _undo_connect(store: "LocalAgentStore", rec: AgentRecord, db: str, exc: BaseException) -> None:
    """Take back everything a failed connect stored (record revoked, token file gone, authority revoked), retried within the same bound as a
    replace; raises ``ConnectFailed`` saying which: not connected, or (when any part could not be taken back) possibly still connected."""
    why = f"{type(exc).__name__}: {exc}"[:200]
    undone = False
    for delay in (*_RETRY_DELAYS, None):
        try:
            store.revoke(rec.id)
            revoke_authority(rec.id, db)
            gone = all(not r.active for r in store.list() if r.id == rec.id)
            undone = gone and not (store.dir / "tokens" / f"{rec.id}.token").exists() and _authority_revoked(rec.id, db)
        except Exception:                                  # noqa: BLE001 - tried again below, then reported
            undone = False
        if undone or delay is None:
            break
        time.sleep(delay)
    if undone:
        raise ConnectFailed(f"the agent was not connected: {why}", may_be_connected=False, agent_id=rec.id, name=rec.name) from exc
    raise ConnectFailed(_may_be_connected(rec.name, rec.id, why), may_be_connected=True, agent_id=rec.id, name=rec.name) from exc


def _authority_revoked(agent_id: str, db: str) -> bool:
    from agentic_os.mission.authority import SqliteEnvelopeStore   # noqa: PLC0415
    return bool(SqliteEnvelopeStore(db).is_revoked(envelope_key(agent_id)))


def disconnect_agent(agent_id: str, *, env: Optional[Dict[str, str]] = None) -> bool:
    env = dict(os.environ if env is None else env)
    store = LocalAgentStore.from_env(env)
    db = (env.get("AGENTIC_OS_AUTHORITY_DB") or "").strip()
    if store is None:
        return False
    hit = store.revoke(agent_id)
    if db:
        revoke_authority(agent_id, db)
    return hit


# ── the command the installed app offers ─────────────────────────────────────────────────────────────────

def bridge_path() -> Path:
    """The MCP bridge shipped inside the app (a copy of integrations/mcp-bridge/server/index.js)."""
    return Path(__file__).resolve().parent / "mcp_bridge" / "index.js"


def installed_bridge(agents_dir: "str | Path") -> Path:
    """The bridge as a file that stays where it was put. In the installed app the packaged copy lives in a temporary directory that is
    deleted when the process exits (a frozen sidecar unpacks itself there), so a path to it handed to an MCP client is dead the moment
    the command that printed it ends. The bridge is therefore copied into the agents directory (private, per user) and THAT path is
    handed out; the copy is refreshed whenever it differs from the packaged one, so an upgraded app upgrades it."""
    src = bridge_path()
    dest = Path(agents_dir) / "bridge" / "index.js"
    data = src.read_bytes()
    try:
        if dest.is_file() and dest.read_bytes() == data:
            return dest
    except OSError:
        pass
    _private_dir(dest.parent)
    tmp = dest.with_name(f"index.js.tmp-{os.getpid()}-{os.urandom(6).hex()}")
    try:
        tmp.write_bytes(data)
        _replace(tmp, dest)
    except BaseException:
        _remove(tmp)
        raise
    return dest


def mcp_server_config(token_file: str, agents_dir: str) -> Dict[str, Any]:
    """How an MCP client starts the bridge for one connected agent: two paths, no address and no secret."""
    return {"command": "node", "args": [str(installed_bridge(agents_dir))], "env": {"RAILS_AGENTS_DIR": str(agents_dir), "RAILS_TOKEN_FILE": str(token_file)}}


def write_client_settings(path: "str | Path", server: Dict[str, Any], *, name: str = "rails") -> None:
    """Add (or replace) ONE entry under ``mcpServers`` in a client's JSON settings file (the Gemini CLI layout) and leave the rest of
    the file as it is. Refuses a file that is not a JSON object rather than overwriting it."""
    path = Path(path)
    doc: Dict[str, Any] = {}
    if path.exists():
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise LocalAgentError(f"{path} is not JSON; it was not changed") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
            raise LocalAgentError(f"{path} does not have the expected layout; it was not changed")
    doc.setdefault("mcpServers", {})[name] = server
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(path, json.dumps(doc, indent=2) + "\n")


# ── whether a connected agent's settings still lead to this app (the Agents screen) ──────────────────────────────────

#: the first desktop version whose snap hands out paths that outlive a refresh (``stable_user_path``, review F2). Before it a snap gave a
#: client its revision's own folder (``~/snap/<instance>/<revision>/...``): the next revision keeps its files in another folder, publishes
#: ``gateway.json`` only there, and may not write into the old one (strict confinement makes other revisions' folders read-only), so a
#: client with those settings says the app is not running while it runs (release audit SNAP-M1).
FIRST_STABLE_SNAP_PATHS = (0, 1, 12)
#: where snapd mounts installed revisions; each one's meta/snap.yaml names its version
SNAP_MOUNT = Path("/snap")
_REVISION = re.compile(r"^x?\d+$")
HEALTH_STATES = ("connected", "not_seen", "needs_settings", "needs_reconnect", "revoked")


def _snap_home(env: Dict[str, str]) -> Optional[Tuple[Path, str]]:
    """(``~/snap/<instance>``, the running revision) in a snap whose $HOME is its revision folder, else None."""
    data = (env.get("SNAP_USER_DATA") or "").rstrip("/")
    if not data or not (env.get("SNAP") or "").strip() or not _REVISION.match(os.path.basename(data)):
        return None
    return Path(os.path.dirname(data)), os.path.basename(data)


def _snap_version(instance: str, revision: str) -> Optional[Tuple[int, ...]]:
    """The version of an installed revision of this snap, from its meta/snap.yaml; None when it cannot be read."""
    try:
        text = (SNAP_MOUNT / instance / revision / "meta" / "snap.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"^version:\s*['\"]?(\d+(?:\.\d+)*)", text, re.M)
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _revision_order(name: str) -> Tuple[int, int]:
    return (1 if name.startswith("x") else 0, int(name.lstrip("x")))


def infer_settings(store: LocalAgentStore, rec: AgentRecord, env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The paths most likely handed to the client of an agent whose record was written before they were kept (``AgentRecord.settings``).

    Every build gave a client the agent's files in its agents directory, which an update keeps where it is: those paths, as this build
    hands them out. The exception is a snap before ``FIRST_STABLE_SNAP_PATHS``, which gave its revision's own folder. A refresh copies
    the revision folder forward (never back), so the agent was connected in the oldest other revision folder that holds its token file;
    when that revision is of an earlier version (or its version cannot be read), its client was given that folder. When no such folder
    holds it, the agent was connected by a version that hands out ``current`` paths only if a surviving folder of an earlier version does
    NOT hold its token (it was made after that revision); otherwise the folder it was connected in may be gone (snapd keeps two revisions)
    and the paths are unknown: ``inferred`` is then ``unknown`` and no path is claimed. ``inferred`` says how the paths were found."""
    e = os.environ if env is None else env
    token = store.dir / "tokens" / f"{rec.id}.token"
    here = {"token_file": stable_user_path(str(token), e), "agents_dir": stable_user_path(str(store.dir), e), "inferred": "this version's paths"}
    snap = _snap_home(e)
    if snap is None:
        return here
    home, running = snap
    data = os.path.realpath(str(home / running))
    real = os.path.realpath(str(store.dir))
    if not real.startswith(data + os.sep):
        return here                                        # the agents directory is not in the revision folder: nothing moved
    rel = real[len(data) + 1:]
    instance = (e.get("SNAP_INSTANCE_NAME") or e.get("SNAP_NAME") or "").strip()
    try:
        others = [d for d in home.iterdir() if d.name != running and _REVISION.match(d.name) and not d.is_symlink()]
    except OSError:
        return here
    earlier, earlier_without = [], []
    for d in others:
        version = _snap_version(instance, d.name) if instance else None
        if version is None or version < FIRST_STABLE_SNAP_PATHS:
            (earlier if (d / rel / "tokens" / f"{rec.id}.token").is_file() else earlier_without).append(d)
    if not earlier:
        # made after a surviving earlier-version revision: by a version that hands out `current`; else nothing tells where it was made
        return here if earlier_without else {"inferred": "unknown"}
    first = min(earlier, key=lambda d: _revision_order(d.name))
    return {"token_file": str(first / rel / "tokens" / f"{rec.id}.token"), "agents_dir": str(first / rel),
            "inferred": f"snap revision {first.name}"}


def _same(a: str, b: "str | Path") -> bool:
    try:
        return os.path.exists(a) and os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(str(b)))
    except (OSError, ValueError):
        return False


def _where(path: str, env: Dict[str, str]) -> str:
    """How a screen names a place an agent's settings point to that is not this app's."""
    snap = _snap_home(env)
    if snap is not None:
        home, running = snap
        prefix = str(home) + os.sep
        if path.startswith(prefix):
            rev = path[len(prefix):].split(os.sep, 1)[0]
            if _REVISION.match(rev) and rev != running:
                return f"the folder of revision {rev} of this snap (an earlier version of the app), which this version does not use"
    return f"{path}, which is not where this app keeps the agent's files now"


def current_settings(store: LocalAgentStore, rec: AgentRecord, *, gateway: Optional[Dict[str, Any]] = None,
                     env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The settings this build hands out for an agent that already has its token file (every build but the Store one): the same as at
    connect, from the paths that outlive an update. No secret is in them. ``{"setup", "notes", "settings"}``; ``settings`` is what
    ``AgentRecord.settings`` keeps for them."""
    e = dict(os.environ if env is None else env)
    gateway = gateway if gateway is not None else discover_gateway(store.dir)
    token_file = stable_user_path(str(store.dir / "tokens" / f"{rec.id}.token"), e)
    agents_dir = stable_user_path(str(store.dir), e)
    # the paths only: nothing is copied here (a listing writes no file; every start refreshes the bridge and the helper copies)
    node = {"command": "node", "args": [str(Path(agents_dir) / "bridge" / "index.js")],
            "env": {"RAILS_AGENTS_DIR": agents_dir, "RAILS_TOKEN_FILE": token_file}}
    made = file_client_setup(token_file, gateway, node, client=rec.client, env=e, copy=False)
    setup, notes = made["setup"], list(made["notes"])
    if not setup:                                         # a source checkout: no bundled helper, so the Node.js bridge settings
        setup = [{"client": "node", "title": "MCP client settings (Node.js bridge)", "kind": "json", "advanced": False,
                  "where": NODE_ALTERNATIVE, "text": json.dumps({"mcpServers": {"rails": node}}, indent=2)}]
    command = str((made["mcp_server"] or node).get("command") or "")
    return {"setup": setup, "notes": notes,
            "settings": {"token_file": token_file, "agents_dir": str(node["env"]["RAILS_AGENTS_DIR"]), "command": command}}


def _health(store: LocalAgentStore, rec: AgentRecord, *, env: Dict[str, str], since: Optional[float],
            gateway: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[Dict[str, str]]]:
    """(what the screen shows, the settings to keep for the record or None)."""
    if not rec.active:
        return {"state": "revoked", "detail": "Revoked: its token no longer admits it."}, None
    settings = rec.settings or infer_settings(store, rec, env)
    unknown = settings.get("inferred") == "unknown"
    # an inference is kept (a later refresh may remove what it was made from); "unknown" is not, so later evidence can still decide
    keep = settings if rec.settings is None and not unknown else None
    seen = rec.last_used_at is not None and since is not None and rec.last_used_at >= since
    out: Dict[str, Any] = {"last_seen_at": rec.last_used_at if seen else None}
    command = settings.get("command") or ""
    helper_gone = command if os.path.isabs(command) and not os.path.isfile(command) else ""
    from agentic_os.distribution import is_mac_app_store  # noqa: PLC0415
    if is_mac_app_store():
        # the token is kept only in the client's own settings: there is no token file to check and no folder of the app's that the
        # settings name, and new settings come with a new token
        if helper_gone and not seen:
            out.update(state="needs_settings", action="connect_again",
                       detail=(f"Its client's settings start the helper at {helper_gone}, which is no longer there, so the client cannot "
                               "start it. In this build the token is kept only in the client's own settings, so new settings come with a "
                               "new token: revoke this agent and connect it again."))
            return out, keep
        return _confirmed(out, seen, since), keep
    token = store.dir / "tokens" / f"{rec.id}.token"
    if not token.is_file():
        if seen:
            # its client read the token before the file went (the helper reads it once, as it starts): it works until it restarts
            out.update(state="connected", action="reconnect",
                       detail=("It reached the app since the app started, but its token file is missing: the next time its client starts, it "
                               "cannot sign in. Reconnect writes a new token to the same file; the client then needs a restart."))
            return out, keep
        out.update(state="needs_reconnect", action="reconnect",
                   detail=("Its token file is missing, so its client cannot sign in to the app. Reconnect writes a new token to the same "
                           "file; the agent keeps its name and permissions, and settings that name that file work again."))
        return out, keep
    wrong: List[str] = []
    for key, target in (("token_file", token), ("agents_dir", store.dir)):
        p = settings.get(key)
        if p and not _same(p, target):
            wrong.append(_where(p, env))
    if (wrong or helper_gone) and seen:
        # it reached this run of the app, which the settings it was given cannot do: its client has newer ones (those handed out now)
        out.update(state="connected", detail="It reached the app since the app started.")
        return out, current_settings(store, rec, gateway=gateway, env=env)["settings"]
    if wrong or helper_gone:
        made = current_settings(store, rec, gateway=gateway, env=env)
        why = (f"Its client was given settings that point to {sorted(set(wrong))[0]}, so the client says the app is not running." if wrong
               else f"Its client's settings start the helper at {helper_gone}, which is no longer there, so the client cannot start it.")
        out.update(state="needs_settings", action="copy_settings", setup=made["setup"], setup_notes=made["notes"],
                   detail=why + " Copy the new settings below into the client and restart it. The agent keeps its name, permissions and token.")
        return out, keep
    if unknown and not seen:
        # connected before this version kept the paths it hands out, in a revision that is gone: say so, and offer the settings
        made = current_settings(store, rec, gateway=gateway, env=env)
        out.update(state="not_seen", action="copy_settings", setup=made["setup"], setup_notes=made["notes"],
                   detail=("It was connected by an earlier version of the app, and where its settings point can no longer be checked. If "
                            "its client says the app is not running, copy the new settings below into the client and restart it. The agent "
                            "keeps its name, permissions and token."))
        return out, keep
    if unknown and seen:
        keep = current_settings(store, rec, gateway=gateway, env=env)["settings"]      # it works: it has the paths handed out now
    return _confirmed(out, seen, since), keep


def _confirmed(out: Dict[str, Any], seen: bool, since: Optional[float]) -> Dict[str, Any]:
    """Settings that lead to this app: connected when its client reached this run of the app, otherwise not confirmed yet."""
    if seen:
        out.update(state="connected", detail="It reached the app since the app started.")
    elif since is None:
        out.update(state="not_seen", detail="The app is not running, so no agent can reach it now.")
    else:
        out.update(state="not_seen", detail=("Its settings lead to this app, but it has not reached the app since the app started, so the "
                                              "connection is not confirmed yet. It is confirmed when its client next uses it."))
    return out


def agent_health(store: LocalAgentStore, rec: AgentRecord, *, env: Optional[Dict[str, str]] = None, since: Optional[float] = None,
                 gateway: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Whether a connected agent can reach this app, from evidence, never from its record alone: ``state`` is

    * ``connected``: a request with its token reached the app since ``since`` (when this run of the app started);
    * ``not_seen``: its token file is in place and the settings its client was given lead to it, but no request came since ``since``;
    * ``needs_settings``: the settings its client was given lead elsewhere (an earlier snap revision's folder, a helper that is gone), so
      its client cannot reach the app; ``setup`` holds the new settings (no secret: they name the token file), ``action`` what to do;
    * ``needs_reconnect``: its token file is gone (``action`` ``reconnect``: ``reconnect_agent``);
    * ``revoked``.

    ``detail`` says it in a sentence. Nothing is written here (``agents_listing`` keeps what it learns)."""
    e = dict(os.environ if env is None else env)
    return _health(store, rec, env=e, since=since, gateway=gateway if gateway is not None else discover_gateway(store.dir))[0]


def agents_listing(store: LocalAgentStore, *, env: Optional[Dict[str, str]] = None, since: Optional[float] = None,
                   persist: bool = True) -> List[Dict[str, Any]]:
    """``LocalAgentStore.listing`` with each agent's ``health`` (``agent_health``). ``since``: when this run of the app started; by default
    the start the running app published (``gateway.json``), or none when it is not running (then no agent is called connected). Keeps what
    it learns (``persist``; the command line, another process than the app, does not): the inferred paths of a record written before
    they were kept, and the new paths of an agent seen working with them. One agent whose check fails is shown as not checked; the others
    and the list itself are still shown."""
    e = dict(os.environ if env is None else env)
    gateway = discover_gateway(store.dir)
    if since is None and gateway.get("running"):
        since = gateway.get("started_at")
    records = store.list()
    labels = _labelled(records)
    out = []
    for r in records:
        try:
            health, keep = _health(store, r, env=e, since=since, gateway=gateway)
        except Exception as exc:  # noqa: BLE001 - this agent only: said, not hidden, and the list (and Revoke) stays reachable
            health, keep = {"state": "revoked" if not r.active else "not_seen", "last_seen_at": None,
                            "detail": f"Its connection could not be checked ({type(exc).__name__})."}, None
        if keep is not None and persist:
            try:
                store.set_settings(r.id, _settings_of(keep))
            except (OSError, LocalAgentError):
                pass                                       # inferred again next time
        out.append(r.public() | {"label": labels[r.id], "health": health})
    return out


def migrate_agent_settings(agents_dir: "str | Path", env: Optional[Dict[str, str]] = None) -> int:
    """At every start (``local_serve.serve``): give every active agent recorded before the paths its client was given were kept its
    inferred paths (``infer_settings``), while the earlier revision folder they are inferred from still exists. Returns how many records
    were changed. The agents' credentials and grants are not touched."""
    store = LocalAgentStore(agents_dir)
    changed = 0
    for r in store.list():
        if not r.active or r.settings is not None:
            continue
        inferred = infer_settings(store, r, env)
        if inferred.get("inferred") == "unknown":       # not kept: later evidence (its client reaching the app) can still decide
            continue
        if store.set_settings(r.id, _settings_of(inferred)):
            changed += 1
    return changed


def reconnect_agent(agent_id: str, *, env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Reconnect an agent whose token file is gone (``agent_health`` ``needs_reconnect``): a new token in the same file
    (``LocalAgentStore.reissue``), and the settings that name it. The agent keeps its id, name, grants and authority. The token is never
    returned. Not in the Store build (the token lives in the client's settings there: connecting again is the way)."""
    e = dict(os.environ if env is None else env)
    store = LocalAgentStore.from_env(e)
    if store is None:
        raise LocalAgentError("this is not an installed app profile: no agents directory is configured")
    from agentic_os.distribution import is_mac_app_store  # noqa: PLC0415
    if is_mac_app_store():
        raise LocalAgentError("in this build the token is kept only in the client's settings: revoke the agent and connect it again")
    rec, _path = store.reissue(agent_id)
    gateway = discover_gateway(store.dir)
    made = current_settings(store, rec, gateway=gateway, env=e)
    since = gateway.get("started_at") if gateway.get("running") else None
    return {"agent": rec.public(), "reissued": True, "token_file": made["settings"]["token_file"], "setup": made["setup"],
            "setup_notes": made["notes"], "health": agent_health(store, rec, env=e, since=since, gateway=gateway)}


def cli(argv: List[str], *, env: Optional[Dict[str, str]] = None, out=None) -> int:
    """``agent connect|list|disconnect|reconnect|status``. Prints JSON. A token is printed only by `connect` in the Store build, once, in the client
    settings it returns (that build writes no token file another app could read); every other build never prints one (its settings name
    the token file)."""
    import argparse
    import sys
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="agent", description="Connect external agents to this installation, each with its own scoped, expiring credential.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("connect", help="create a credential for one agent")
    c.add_argument("--name", required=True, help="a name you will recognise, for example 'Gemini CLI'")
    c.add_argument("--client", default="generic", choices=CLIENTS)
    c.add_argument("--grants", default=",".join(DEFAULT_GRANTS), help="comma-separated; grantable: " + ", ".join(GRANTABLE))
    c.add_argument("--days", type=float, default=DEFAULT_DAYS, help=f"how long the authority lasts (at most {int(MAX_DAYS)})")
    c.add_argument("--write-settings", default="", help="also add the MCP server entry to this client settings file (for example .gemini/settings.json)")
    sub.add_parser("list", help="the connected agents, each with whether its settings still lead to the app (health)")
    d = sub.add_parser("disconnect", help="revoke one agent")
    d.add_argument("id")
    r = sub.add_parser("reconnect", help="a new token in the same file for an agent whose token file is gone (its name and permissions stay)")
    r.add_argument("id")
    sub.add_parser("status", help="whether the app is running and where")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return int(e.code or 0)
    env = dict(os.environ if env is None else env)
    store = LocalAgentStore.from_env(env)
    try:
        if store is None:
            raise LocalAgentError("no agents directory is configured for this installation")
        if a.cmd == "connect":
            res = connect_agent(a.name, grants=[g for g in a.grants.split(",") if g.strip()], client=a.client, days=a.days, env=env)
            if a.write_settings:
                write_client_settings(a.write_settings, res["mcp_server"])
                res["settings_written"] = str(a.write_settings)
        elif a.cmd == "list":
            res = {"agents": agents_listing(store, env=env, persist=False)}
        elif a.cmd == "reconnect":
            res = reconnect_agent(a.id, env=env)
        elif a.cmd == "disconnect":
            res = {"disconnected": disconnect_agent(a.id, env=env), "id": a.id}
        else:
            res = discover_gateway(store.dir)
    except LocalAgentError as e:
        out.write(json.dumps({"error": str(e)}) + "\n")
        return 1
    except ConnectFailed as e:
        out.write(json.dumps({"error": str(e), "may_be_connected": e.may_be_connected, **({"id": e.agent_id} if e.may_be_connected else {})}) + "\n")
        return 1
    out.write(json.dumps(res, indent=1) + "\n")
    return 0
