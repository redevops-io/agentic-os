"""Frozen entry for the ReDevOps native sidecar (PyInstaller).

One self-contained binary the Tauri launcher spawns — no system Python, no Git, no Docker.
Commands (fail closed: anything else prints the usage on stderr and exits 2 WITHOUT starting anything):
    serve [--exit-on-stdin-eof [--folder-grants-on-stdin] [--credentials-key-on-stdin]]
               the Projects control plane (UI + API) on 127.0.0.1:8787
               `--exit-on-stdin-eof`: shut down cleanly when stdin reaches EOF (the launcher
               keeps the write end of that pipe open for as long as it lives)
               `--folder-grants-on-stdin` (Mac App Store launcher only): the lines on that pipe report the folders the user
               granted in the launcher (agentic_os/desktop_folder_grants.py)
               `--credentials-key-on-stdin` (a desktop launcher that keeps the key): one line on that pipe carries the master key of the app's
               encrypted credential store, from the operating system's secret store (agentic_os/desktop_credentials.py)
    bootstrap [--key-record-on-stdin]
               device-readiness / one-click install brain (posture + LLM + install)
               `--key-record-on-stdin` (the launcher's "Check this device"): one line on stdin carries the credential store's key (or
               why the computer's keychain did not give it), so the llm line can say whether the chosen model's key can be read
    records adopt-checkpoint [--confirm SHA256 --by NAME]
               operator recovery for an approval ledger that has no checkpoint (docs/APPROVAL_STORE_RECOVERY.md): shows what would
               be trusted, adopts only with --confirm; starts no server and decides nothing
    extract-text PATH [--max-bytes N]
               print one JSON object (the text extracted from one file, or why not) and exit; starts no server. The knowledge
               indexer re-executes the sidecar with this command to parse PDF and DOCX files in a disposable child process
    help, -h, --help
               print the usage on stdout and exit 0
With no argument, or with an unknown command or option, nothing is started: no server, no port, no launch code, no file is
touched (v0.3.2 and RC2 treated `--help` as `serve`, started a server and printed a one-time launch URL).

The native-primary path: `serve` runs the whole control plane (missions, connectors/OAuth,
proactive intelligence, permissions) directly from the frozen binary. Docker is never required
here — it's an advanced capability the launcher enables separately.
"""
import os
import runpy
import signal
import sys
import threading


def _utf8_stdio() -> None:
    """Make stdout/stderr UTF-8 whatever the locale or console code page is.

    The frozen interpreter ignores PYTHONIOENCODING / PYTHONUTF8 (PyInstaller starts CPython in
    isolated mode), so with stdout redirected to a pipe or file (which is how the launcher runs it)
    Windows picks the ANSI code page (cp1252) and POSIX picks the locale (latin-1, ASCII, cp1251 ...).
    The bootstrap report prints U+2014 and U+2192, which those codecs cannot encode, so the command
    died with UnicodeEncodeError instead of returning its verdict. The launcher decodes the output
    as UTF-8, so say so explicitly. `errors="replace"` keeps a stray unencodable character from ever
    turning a verdict into a crash. Reconfiguring in place also covers every later reference to
    sys.stdout / sys.stderr (uvicorn's log handlers, print, tracebacks).
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # no stream (windowed build) or not a TextIOWrapper


def _watch_stdin(folder_grants: bool = False, credentials: bool = False) -> None:
    """Lifetime tether (launcher -> sidecar): block on stdin and, at EOF, ask uvicorn to shut down.

    The launcher keeps the write end of our stdin pipe open for as long as it lives, so EOF means the
    launcher closed it (Stop / quit) OR died (crash, SIGKILL). Shutting down through uvicorn's own
    signal path is a graceful stop, which lets the PyInstaller bootloader delete its `_MEI*` temp dir;
    a hard kill of the bootloader would leave the Python child serving and the temp dir behind.
    Bytes read before EOF are discarded, except with `--folder-grants-on-stdin` (the Mac App Store launcher): then
    each line is a record of the folders the user granted (agentic_os/desktop_folder_grants.py), and with
    `--credentials-key-on-stdin` one line carries the credential store's master key (agentic_os/desktop_credentials.py). This
    pipe is the only channel for them: no other process holds its write end.
    """
    try:
        if folder_grants or credentials:
            from agentic_os import desktop_credentials, desktop_folder_grants

            def _line(line: bytes) -> None:
                # a key record is never handed to the folder grants (a record they do not know would empty them), and never logged
                if credentials:
                    try:
                        if desktop_credentials.feed(line):
                            return
                    except Exception as e:  # noqa: BLE001 - a store that cannot be opened stays closed; it never ends the tether
                        # (an OSError here used to reach the read loop's "broken pipe is EOF" handler and stop the server seconds after it
                        # started). The screens say the store is not open; the line held a key, so neither it nor the error text is logged.
                        sys.stderr.write(f"redevops-sidecar: the credential store could not be opened ({type(e).__name__}); "
                                         "keys cannot be kept until the app is started again\n")
                        sys.stderr.flush()
                        return
                if folder_grants:
                    desktop_folder_grants.feed(line)
            desktop_folder_grants.read_records(lambda n: os.read(0, n), on_line=_line)
        else:
            while os.read(0, 4096):
                pass
    except OSError:
        pass  # a broken pipe is EOF as well
    finally:
        # uvicorn installed handlers for these in the main thread; raise_signal trips them from here.
        signal.raise_signal(signal.SIGBREAK if sys.platform == "win32" else signal.SIGTERM)


USAGE = """usage: redevops-sidecar <command> [options]

commands:
  serve [--exit-on-stdin-eof [--folder-grants-on-stdin] [--credentials-key-on-stdin]]
                                run the Projects control plane (UI + API) on 127.0.0.1
                                (--exit-on-stdin-eof: stop cleanly when standard input reaches end of file;
                                --folder-grants-on-stdin: also read the granted-folder records sent on it;
                                --credentials-key-on-stdin: also read the credential store's key record sent on it)
  bootstrap [--key-record-on-stdin]
                                print the device-readiness report (exit 0 once it is printed; the report says verified or not)
                                (--key-record-on-stdin: first read the one line the desktop app sends on standard input, the
                                credential store's key or why the computer's keychain did not give it, so the report can say whether
                                the key of the model chosen in the app can be read)
  agent connect|list|disconnect|status
                                connect an external agent (Claude Desktop, Gemini CLI, a local model) to this installation with
                                its own scoped, expiring credential; list or revoke them (agent --help for the options)
  model                         the desktop app's Model view: one JSON request line on standard input (never arguments), one JSON
                                answer on standard output; sets up the model that answers Sidekick (starts no server)
  config                        the desktop app's Apps view: one JSON request line on standard input (never arguments), one JSON
                                answer on standard output; connected apps, linked suite services and the suite's model settings
  records adopt-checkpoint [--confirm SHA256 --by NAME]
                                recovery for an approval ledger that has no checkpoint: shows what would be trusted and changes
                                nothing until --confirm (records adopt-checkpoint --help)
  extract-text PATH [--max-bytes N]
                                print the text extracted from one file as a JSON object (used internally to parse documents in a
                                disposable child process; starts nothing)
  help, -h, --help              print this text and exit 0

Any other command or option prints this text on standard error and exits 2; nothing is started.
"""
HELP_FLAGS = ("-h", "--help")
SERVE_FLAGS = ("--exit-on-stdin-eof", "--folder-grants-on-stdin", "--credentials-key-on-stdin")


def parse_args(argv):
    """Pure parser. Returns (action, flags): action is one of "serve", "bootstrap", "agent", "model", "config", "records", "extract-text", "help" (usage on stdout, exit 0) or
    "error" (usage on stderr, exit 2). Nothing here touches the filesystem, a socket or any stream."""
    if not argv:
        return "error", ()
    cmd, rest = argv[0], list(argv[1:])
    if cmd in HELP_FLAGS or cmd == "help":
        return "help", ()
    if cmd == "serve":
        allowed = SERVE_FLAGS
    elif cmd == "bootstrap":
        allowed = ("--key-record-on-stdin",)           # the launcher's "Check this device": its one key record comes on stdin, never as an argument
    elif cmd == "agent":
        # connect, list or disconnect an external agent (agentic_os/local_agents.py). Its own arguments are parsed there; like the
        # other commands it starts no server and prints no launch code.
        return "agent", tuple(rest)
    elif cmd == "model":
        # the launcher's Model view (agentic_os/desktop_model_cli.py): its request, which may carry a key, comes on stdin, never as an argument
        if any(a in HELP_FLAGS for a in rest[:1]):
            return "help", ()
        return ("model", ()) if not rest else ("error", ())
    elif cmd == "config":
        # the launcher's Apps view (agentic_os/desktop_config_cli.py): its request, which may carry an app's key, comes on stdin, never as an argument
        if any(a in HELP_FLAGS for a in rest[:1]):
            return "help", ()
        return ("config", ()) if not rest else ("error", ())
    elif cmd == "records":
        # one operator action on the saved records; its options are parsed by agentic_os/approval_stores.py. It starts no server.
        if rest[:1] != ["adopt-checkpoint"]:
            return ("help", ()) if rest[:1] and rest[0] in HELP_FLAGS else ("error", ())
        return "records", tuple(rest[1:])
    elif cmd == "extract-text":
        # one file in, one JSON object out (agentic_os/knowledge/extract_worker.py parses and validates its own arguments).
        if any(a in HELP_FLAGS for a in rest[:1]):
            return "help", ()
        return ("extract-text", tuple(rest)) if rest else ("error", ())
    else:
        return "error", ()
    if any(a not in allowed + HELP_FLAGS for a in rest):
        return "error", ()
    if any(a in HELP_FLAGS for a in rest):
        return "help", ()
    if ("--folder-grants-on-stdin" in rest or "--credentials-key-on-stdin" in rest) and "--exit-on-stdin-eof" not in rest:
        return "error", ()          # these records travel on the tether's pipe: without the tether there is nothing to read them from
    return cmd, tuple(rest)


def main(argv=None) -> int:
    # Encoding FIRST: every later write (the usage text, the bootstrap report, uvicorn's log lines, tracebacks) goes through the
    # re-configured streams, so nothing printed here can raise UnicodeEncodeError on a cp1252 or latin-1 console or pipe.
    _utf8_stdio()
    argv = sys.argv[1:] if argv is None else list(argv)
    action, flags = parse_args(argv)
    if action == "help":
        sys.stdout.write(USAGE)
        sys.stdout.flush()
        return 0
    if action == "error":
        sys.stderr.write(USAGE)
        sys.stderr.flush()
        return 2
    if action == "extract-text":
        # Before the profile and before anything of the control plane: a disposable worker needs neither, and it must not create state.
        from agentic_os.knowledge.extract_worker import run as _extract_text
        return _extract_text(list(flags))
    # The profile is decided HERE, explicitly, before any part of the control plane is imported: a packaged build never takes its security
    # posture from a missing setting (agentic_os/desktop_profile.py). With nothing set this selects `production` with durable authority and
    # replay stores in the per-user state directory.
    from agentic_os.desktop_profile import apply as _explicit_profile
    try:
        _explicit_profile()
    except OSError as e:
        if action != "serve":
            raise
        # The folder that holds the approval records cannot be made or used (for example a file is where it should be): say so in words.
        from agentic_os import approval_stores
        return approval_stores.refuse([approval_stores.folder_problem(e)], os.environ)
    if action == "agent":
        from agentic_os.local_agents import cli as _agent_cli
        return _agent_cli(list(flags))
    if action == "model":
        from agentic_os.desktop_model_cli import cli as _model_cli
        return _model_cli(list(flags))
    if action == "config":
        from agentic_os.desktop_config_cli import cli as _config_cli
        return _config_cli(list(flags))
    if action == "records":
        from agentic_os import approval_stores
        return approval_stores.adopt_cli(list(flags))
    if action == "bootstrap":
        sys.argv = ["agentic_os.mission.bootstrap", *flags]
        runpy.run_module("agentic_os.mission.bootstrap", run_name="__main__")
        return 0
    if "--credentials-key-on-stdin" in flags:
        from agentic_os import desktop_credentials
        desktop_credentials.CREDENTIALS.expect_launcher()      # the screens then say what to do while its key has not arrived
    if "--exit-on-stdin-eof" in flags:
        threading.Thread(target=_watch_stdin, args=("--folder-grants-on-stdin" in flags, "--credentials-key-on-stdin" in flags),
                         name="launcher-tether", daemon=True).start()
    from agentic_os.projects_entry import main as serve   # a bad PROJECTS_DRILLDOWN_* configuration: one stderr line, exit 1, no traceback
    return serve()


if __name__ == "__main__":
    sys.exit(main())
