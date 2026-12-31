"""Settings of the installed app, for the one person at it: who is here, how the app is protected, and what it keeps on this computer.

The desktop app has one person: the one who opened it from its own window, on their own computer. There is no operator to defer to,
so the Settings tabs that a hosted deployment leaves to its operator (Members, Security, Retention) are answered here, from what this
process can see for itself:

* ``GET /api/desktop/settings``: the person (this computer's user account) and what that means; the protections in force (App Sandbox,
  loopback only, the launch code and session, where keys are kept); what is kept on this computer, item by item, with its size and how
  to clear it.
* ``POST /api/desktop/settings/clear`` ``{"item": <id>, "confirm": <the same id>}``: deletes what one item keeps, for the items that may
  be deleted here (the person's notes and reminders, the dashboards' recorded figures). Records that make a decision checkable later
  (approvals, permissions, folder registrations) are never deletable here; what has its own page (your context, connected agents) is
  cleared there.
* ``GET /api/desktop/folders``: in the Mac App Store build, the folders the person allowed in the app's window (Folders), so that the
  Local files form can offer them; elsewhere an empty list with ``store: false``.

Every route needs the session the local gate validated (``require_local_person``). Nothing here returns a secret: the credential store
is described by whether it is available and how many credentials it keeps, never by a name's value.
"""
from __future__ import annotations

import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from fastapi import Body, HTTPException, Request

from agentic_os.app_kit.route_authz import RoutePolicy

from .desktop_api import require_local_person

_WHY = "only the person who opened the installed app from its window: the session the local gate validated"
#: the largest number of files a size walk visits (a size is "at least" past it)
MAX_WALK = 20_000
DEFAULT_NAME = "Agentic Apps"
#: Where the launcher keeps the master key of the encrypted keys, by the store it reported (agentic_os/desktop_credentials.py STORE_KINDS).
_KEY_STORE_PLACE = {"macos-keychain": "your macOS Keychain", "windows-credential-manager": "Windows Credential Manager",
                    "secret-service": "your desktop's keyring (Secret Service)"}


def store_build() -> bool:
    """The one answer to "is this the Mac App Store build?" for the pages (``app.store``) and the server's own choices (the suite's model.env
    lines instead of a written file, installation_config): the Store distribution, or a process the kernel keeps in the App Sandbox."""
    from agentic_os.distribution import is_mac_app_store
    return is_mac_app_store() or _process_sandboxed()


def app_identity() -> Dict[str, Any]:
    """How the pages name this app: the Mac App Store record's name in that build, the product's name elsewhere."""
    from agentic_os.distribution import STORE_NAME, is_mac_app_store
    return {"name": STORE_NAME if is_mac_app_store() else DEFAULT_NAME, "store": store_build()}


def _size(path: str) -> Dict[str, Any]:
    """``{"bytes", "files", "complete"}`` of a file or a folder tree, without following links. A missing path is 0 bytes."""
    total, files, complete = 0, 0, True
    try:
        st = os.lstat(path)
    except OSError:
        return {"bytes": 0, "files": 0, "complete": True}
    if not os.path.isdir(path):
        return {"bytes": int(st.st_size), "files": 1, "complete": True}
    stack = [path]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if files >= MAX_WALK:
                        return {"bytes": total, "files": files, "complete": False}
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        complete = False
        except OSError:
            complete = False
    return {"bytes": total, "files": files, "complete": complete}


def _sizes(*paths: str) -> Dict[str, Any]:
    out = {"bytes": 0, "files": 0, "complete": True}
    for p in paths:
        if not p:
            continue
        s = _size(p)
        out["bytes"] += s["bytes"]
        out["files"] += s["files"]
        out["complete"] = out["complete"] and s["complete"]
    return out


def _sqlite_files(path: str) -> List[str]:
    return [path, path + "-wal", path + "-shm"] if path else []


def _account() -> Dict[str, str]:
    """This computer's user account: its full name and login name, as the operating system reports them ("" when it does not)."""
    login, full = "", ""
    try:
        import pwd  # noqa: PLC0415 - POSIX only
        ent = pwd.getpwuid(os.getuid())
        login = ent.pw_name or ""
        full = (ent.pw_gecos or "").split(",")[0].strip()
    except (ImportError, KeyError, OSError):
        login = os.environ.get("USERNAME", "")          # Windows; the launcher forwards it (runtime_env_names.txt)
    return {"login": login[:100], "full_name": full[:200]}


def _process_sandboxed() -> bool:
    """Whether macOS confines this process to the App Sandbox, asked of the kernel (sandbox_check), not read from an environment
    variable: the launcher starts the sidecar with an allowlisted environment, so APP_SANDBOX_CONTAINER_ID may not reach it."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes  # noqa: PLC0415
        fn = ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check
        fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        fn.restype = ctypes.c_int
        return fn(os.getpid(), None, 0) == 1           # SANDBOX_FILTER_NONE, no operation: 1 when the process is sandboxed
    except (OSError, AttributeError):
        return False


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _duration(seconds: float) -> str:
    s = int(seconds)
    if s % 3600 == 0 and s >= 3600:
        return _plural(s // 3600, "hour", "hours")
    if s % 60 == 0 and s >= 60:
        return _plural(s // 60, "minute", "minutes")
    return _plural(s, "second", "seconds")


def mount(app: Any, *, provider: Any, capability: Any, agents: Optional[Any], context_dir: Callable[[], str],
          data_root: Callable[[], str]) -> Dict[str, RoutePolicy]:
    """Add the routes; return the policy of the one that changes something. ``data_root`` is the app's own per-user data folder."""
    policies: Dict[str, RoutePolicy] = {}
    # Deleting is offered only by the installed app (it has the local agent store, as desktop_api's changing routes do); elsewhere
    # Retention is read-only and no write route is added to the server's route-policy registry
    clearable = agents is not None

    def _dashboards_store() -> Any:
        svc = getattr(app.state, "dashboards", None)
        return getattr(svc, "store", None)

    def _agents_listing() -> List[Dict[str, Any]]:
        try:
            return list(agents.listing()) if agents is not None else []
        except Exception:  # noqa: BLE001 - an unreadable store lists nobody; the Agents page says why
            return []

    def _credentials() -> Dict[str, Any]:
        try:
            from agentic_os.desktop_credentials import CREDENTIALS  # noqa: PLC0415
            launcher = bool(getattr(CREDENTIALS, "launcher", False))
            if not CREDENTIALS.available:
                said = CREDENTIALS.state()
                return {"available": False, "kept": 0, "store": "", "launcher": launcher, "problem": str(said.get("problem") or ""),
                        "words": str(said.get("words") or "")}
            return {"available": True, "kept": len(CREDENTIALS.names()), "store": CREDENTIALS.state().get("store", ""), "launcher": launcher,
                    "problem": "", "words": ""}
        except Exception:  # noqa: BLE001 - the store could not be read: nothing is claimed about it
            return {"available": False, "kept": 0, "store": "", "launcher": False, "problem": "", "words": ""}

    def _sandboxed() -> bool:
        return _process_sandboxed()

    def _snap_confined() -> bool:
        from agentic_os.desktop_credentials import snap_confined  # noqa: PLC0415
        return snap_confined()

    # ── Members ─────────────────────────────────────────────────────────────────────────────────────────────────
    def members(ident: Dict[str, Any]) -> Dict[str, Any]:
        acct = _account()
        active = [a for a in _agents_listing() if a.get("active")]
        name = ident["name"]
        return {
            "person": {"full_name": acct["full_name"], "login": acct["login"]},
            "agents_active": len(active),
            "sentences": [
                f"{name} has one person: you, signed in to this computer as its user account. You are the owner of everything in it: "
                "you decide every approval, you connect and disconnect agents, and you change these settings.",
                f"There are no other accounts, and nobody can be invited: {name} keeps no list of people and answers only the window "
                "you opened from it.",
                ("No agent is connected." if not active else
                 f"{_plural(len(active), 'agent is', 'agents are')} connected. An agent is not a person: each has only the permissions "
                 "you gave it, for a limited time, and you can disconnect it under Connections, Agents."),
            ],
        }

    # ── Security ────────────────────────────────────────────────────────────────────────────────────────────────
    def security(ident: Dict[str, Any], request: Request) -> Dict[str, Any]:
        rows: List[Dict[str, str]] = []
        mac = sys.platform == "darwin"
        if ident["store"] or _sandboxed():
            on = _sandboxed()
            rows.append({"label": "App Sandbox", "value": "On" if on else "Not detected", "tone": "ok" if on else "warn",
                         "detail": ("macOS lets this app read only its own storage and the folders you allow in its window, under Folders. "
                                    "It cannot read your other files or other apps' data." if on else
                                    "This copy of the app does not report the macOS App Sandbox.")})
        elif _snap_confined():
            from agentic_os.folder_access import snap_name  # noqa: PLC0415
            snap = snap_name() or "railsapps"
            rows.append({"label": "Access to your files", "value": "Its own folder and the folders you choose", "tone": "mut",
                         "detail": (f"This app runs as a confined snap. It can read its own folder (~/snap/{snap}), the folders you choose for "
                                    "it in the Agentic Apps window, under Folders (through your desktop's file chooser; that permission stays "
                                    "until you remove it), and drives under /media, /run/media or /mnt once you allow it with "
                                    f"`snap connect {snap}:removable-media`. Other folders in your home, system files and other users' data "
                                    "cannot be read.")})
        else:
            rows.append({"label": "Access to your files", "value": "Folders you register", "tone": "mut",
                         "detail": ("This build runs with your user account's permissions" + (", like other apps installed from outside the "
                                    "Mac App Store" if mac else "") + ". It reads a folder only after you register it under Connections, "
                                    "Data sources, and never a protected location such as your keys or browser data.")})
        port = request.url.port
        rows.append({"label": "Who can connect", "value": "Only this computer", "tone": "ok",
                     "detail": (f"The app's service listens on 127.0.0.1" + (f", port {port}" if port else "") + ": no other computer on "
                                "the network can reach it, and it answers no other web page or app on this computer.")})
        launch = getattr(capability, "launch_code_ttl", None)
        session = getattr(capability, "session_ttl", None)
        rows.append({"label": "Signing in", "value": "A one-time code per window", "tone": "ok",
                     "detail": ("Each window opens from the app with a code that works once"
                                + (f" and only within {_duration(launch)}" if launch else "") + ". The window then keeps its own session"
                                + (f" for up to {_duration(session)}" if session else "") + ", and every session ends when the app quits. "
                                "A bookmark, a restored tab or a second tab cannot sign in on its own.")})
        cred = _credentials()
        if cred["available"]:
            from agentic_os.desktop_credentials import KEY_PLACE, KEY_PLACE_UNKNOWN  # noqa: PLC0415
            rows.append({"label": "Keys and passwords", "value": _plural(cred["kept"], "kept", "kept"),
                         "tone": "warn" if cred["store"] == "key-file" else "ok",
                         "detail": ("A key you give the app (a model's key, an app connection) is kept encrypted in the app's own storage. "
                                    + KEY_PLACE.get(cred["store"], KEY_PLACE_UNKNOWN) + " "
                                    "A kept key is never shown again, written to a log or given to a model.")})
        elif ident["store"] or cred["launcher"]:
            # every installed build (the Store app, the DMG, Windows, Linux): a closed store is said, with what to do (DMG audit MJ-5). A key
            # that arrived and was refused (another key, records not private) says so in its own words, which name the way out.
            if cred["problem"] == "key_mismatch":
                detail = "The app could not open its encrypted key store, so no key can be kept now. " + cred["words"]
            else:
                from agentic_os.desktop_credentials import unavailable_remedy  # noqa: PLC0415
                remedy = unavailable_remedy()
                detail = ("The app could not open its encrypted key store this time (the key that unlocks it did not arrive from the computer's key store), "
                          "so no key can be kept now. " + (remedy + " " if remedy else "Quit the app and open it again. ")
                          # true also when the app's item in the computer's key store is missing or replaced (B8-01 N-D2): not "is lost"
                          + "Nothing you entered before is removed: once the store opens again, it is used without being entered again.")
            rows.append({"label": "Keys and passwords", "value": "Not available", "tone": "warn", "detail": detail})
        if ident["store"]:
            rows.append({"label": "Network", "value": "Only what you set up", "tone": "ok",
                         "detail": "The app contacts no service on its own. It connects only to the model addresses and apps you set up."})
        return {"rows": rows}

    # ── Retention ───────────────────────────────────────────────────────────────────────────────────────────────
    def retention(ident: Dict[str, Any]) -> Dict[str, Any]:
        root = data_root()
        auth = os.path.join(root, "authority")
        items: List[Dict[str, Any]] = []

        capture = (os.environ.get("AGENTIC_OS_CAPTURE_DB") or "").strip()
        kept = None
        try:
            kept = provider.notes_kept() if hasattr(provider, "notes_kept") else None
        except Exception:  # noqa: BLE001 - an unreadable file: its size is still shown, the count is not
            kept = None
        if capture:
            items.append({"id": "notes", "label": "Notes and reminders you captured", "where": "Today, Quick capture",
                          **_sizes(*_sqlite_files(capture)), "count": kept,
                          "count_words": None if kept is None else _plural(kept, "note", "notes"),
                          "clear": {"here": True, "words": "Delete all notes and reminders",
                                    "warning": "Every note and reminder you captured is deleted. Today keeps the items that come from elsewhere. "
                                               "This cannot be undone."} if clearable else None})

        dstore = _dashboards_store()
        ddir = (os.environ.get("AGENTIC_OS_DASHBOARDS_DIR") or "").strip()
        if dstore is not None and getattr(dstore, "durable", False):
            try:
                pts = dstore.history_points()
            except Exception:  # noqa: BLE001
                pts = None
            items.append({"id": "dashboard_history", "label": "Dashboard history", "where": "Work, Dashboards",
                          **_sizes(ddir), "count": pts, "count_words": None if pts is None else _plural(pts, "recorded figure", "recorded figures"),
                          "clear": {"here": True, "words": "Delete the recorded figures",
                                    "warning": "The day-by-day figures behind the dashboards' trend lines are deleted; they start again from today. "
                                               "Saved views are kept. This cannot be undone."} if clearable else None})

        cdir = context_dir()
        if cdir:
            items.append({"id": "context", "label": "What Sidekick knows about you", "where": "Your context", **_sizes(cdir), "count": None,
                          "count_words": None, "clear": {"here": False, "section": "context",
                                                         "words": "Open Your context, then Remove everything"}})

        listing = _agents_listing()
        adir = getattr(agents, "dir", "") if agents is not None else ""
        if adir:
            items.append({"id": "agents", "label": "Connected agents and their keys", "where": "Connections, Agents", **_sizes(str(adir)),
                          "count": len(listing), "count_words": _plural(len(listing), "agent", "agents"),
                          "clear": {"here": False, "section": "agents", "words": "Open Connections, Agents, then disconnect each one"}})

        cred = _credentials()
        cdir2 = os.path.join(root, "credentials")
        if cred["available"] or os.path.isdir(cdir2):
            items.append({"id": "credentials", "label": "Keys you gave the app (encrypted)", "where": "Settings, Models and Connections, Apps",
                          **_sizes(cdir2), "count": cred["kept"] if cred["available"] else None,
                          "count_words": _plural(cred["kept"], "key", "keys") if cred["available"] else None,
                          "clear": {"here": False, "words": "Remove each where you added it"}})

        records = [os.path.join(auth, f) for f in ("authority.db", "replay.db")]
        items.append({"id": "records", "label": "Approval and permission records", "where": "Approvals",
                      **_sizes(*[p for r in records for p in _sqlite_files(r)], os.path.join(auth, "writes")), "count": None, "count_words": None,
                      "clear": None, "kept_because": "Kept so that every decision and permission can be checked later, and so that an old approval "
                                                     "can never be used a second time. They are deleted with the app's data."})
        audit = os.path.join(root, "audit")
        items.append({"id": "registrations", "label": "Record of the folders you registered", "where": "Connections, Data sources",
                      **_sizes(audit), "count": None, "count_words": None, "clear": None,
                      "kept_because": "The record of which folder was read, when, and when that ended. It holds folder names, never their contents."})

        total = _size(root) if root else {"bytes": 0, "files": 0, "complete": True}
        # The master key of the encrypted keys is NOT in the app's own storage but in the OS credential store (MI-7): say where.
        first = f"Everything {ident['name']} keeps is in its own storage on this computer" + (" (its App Sandbox container)" if ident["store"] else "")
        place = _KEY_STORE_PLACE.get(cred["store"])
        if cred["store"] == "key-file":
            first += ", including the key that unlocks the keys you gave it (a file only your user account can read). Nothing is kept anywhere else."
        elif place:
            first += f", except the key that unlocks the keys you gave it: that key is in {place}, in an entry that belongs to this app."
        else:
            first += (", except the key that unlocks the keys you gave it, once there is one: that key is in this computer's own password store "
                      "(the macOS Keychain, Windows Credential Manager or your desktop's keyring) or, where there is none, in a file only your "
                      "user account can read.")
        sentences = [first]
        sentences.append("Documents you register are read where they are and are not copied. Their search index is temporary: "
                         "it is deleted when the app quits.")
        return {"items": items, "total": total, "sentences": sentences}

    @app.get("/api/desktop/settings")
    def _settings(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        ident = app_identity()
        return {"app": ident, "members": members(ident), "security": security(ident, request), "retention": retention(ident),
                "generated_at": time.time()}

    def _clear(request: Request, body: Dict[str, Any] = Body(default={})) -> Dict[str, Any]:
        require_local_person(request)
        item, confirm = body.get("item"), body.get("confirm")
        if set(body) - {"item", "confirm"} or not isinstance(item, str) or confirm != item:
            raise HTTPException(422, {"error": "invalid", "detail": "body: {item, confirm: the same item}"})
        if item == "notes":
            if not (os.environ.get("AGENTIC_OS_CAPTURE_DB") or "").strip() or not hasattr(provider, "clear_notes"):
                raise HTTPException(409, {"error": "refused", "detail": "This app keeps no notes here, so there is nothing to delete."})
            from agentic_os.capture import CaptureStoreError  # noqa: PLC0415
            try:
                n = provider.clear_notes()
            except CaptureStoreError as e:
                raise HTTPException(503, {"error": "capture_unavailable", "detail": f"Nothing was deleted: {e.reason}."}) from None
            said = f"Deleted {_plural(n, 'note', 'notes')} and their reminders."
        elif item == "dashboard_history":
            dstore = _dashboards_store()
            if dstore is None or not getattr(dstore, "durable", False):
                raise HTTPException(409, {"error": "refused", "detail": "The dashboards keep no history here, so there is nothing to delete."})
            n = dstore.clear_history()
            said = f"Deleted {_plural(n, 'recorded figure', 'recorded figures')}."
        else:
            raise HTTPException(409, {"error": "refused", "detail": "That is not something that can be deleted here."})
        return {"cleared": item, "removed": n, "said": said, "retention": retention(app_identity())}
    if clearable:
        app.post("/api/desktop/settings/clear")(_clear)
        policies["POST /api/desktop/settings/clear"] = RoutePolicy("desktop.settings_clear", "human_only", permission="writes:decide",
                                                                   rationale=_WHY)

    @app.get("/api/desktop/folders")
    def _folders(request: Request) -> Dict[str, Any]:
        require_local_person(request)
        ident = app_identity()
        if not ident["store"]:
            return {"store": False, "granted": [], "app": ident}
        from agentic_os import desktop_folder_grants as dfg  # noqa: PLC0415
        return {"store": True, "granted": list(dfg.GRANTS.roots()), "app": ident,
                "how": f"In the {ident['name']} window, choose Folders, then Choose folder…, and pick the folder (or a folder that holds it)."}

    return policies
