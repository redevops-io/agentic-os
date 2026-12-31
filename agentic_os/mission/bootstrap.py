"""One-click bootstrap — the launcher's brain, tying the whole install vertical together.

This is the single call the native launcher (or `python -m agentic_os.mission.bootstrap`) makes,
and it runs the "one-click install, conversational configuration, capability-driven expansion"
flow end to end:

    device posture (P0.2)  →  default LLM for the first steps (no creds needed)
      →  resolve the outcome to a plan (P0.3)  →  governed install: park/approve/execute (P0.3.5)
        →  auto-provision app keys on-device (bootstrap provisioning)
          →  a plain-language onboarding summary a non-technical user can act on

Every governance property is inherited, not re-implemented: a BLOCKED device never proceeds, a
REVIEW-tier plan parks for approval, failures roll back, and the whole run is recorded on the
event ledger (durable on the P0.5 DuckDB/Postgres backend). The result carries `notices` — where
each key was saved, and how to finish setting up the LLM if the user has no credentials.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional

from .default_llm import LLMChoice, resolve_llm
from .device_posture import DeviceFacts, DevicePosture, PostureBlocked, bootstrap as posture_bootstrap
from .governed_install import (
    S_APPROVED, S_AWAITING, execute_install, install_status, request_install,
)
from .inference_posture import InferencePosture, Mode, NetworkTrust, derive_inference_posture
from .installer import Deployer, InstallReceipt, default_has_credential
from .pair import PairStatus, detect_pair
from .pair_install import PairInstallProposal, propose_pair_install
from .provisioning import InstallPlan, Topology, resolve
from .types import CapabilityManifest
from .util import Fetch

# result states
BLOCKED = "BLOCKED"                 # device posture failed — nothing ran
AWAITING_APPROVAL = "AWAITING_APPROVAL"
INSTALLED = "INSTALLED"
ROLLED_BACK = "ROLLED_BACK"


@dataclass(frozen=True)
class BootstrapResult:
    status: str
    posture: Optional[DevicePosture] = None
    llm: Optional[LLMChoice] = None
    plan: Optional[InstallPlan] = None
    receipt: Optional[InstallReceipt] = None
    install_id: str = ""
    notices: tuple = ()
    inference_posture: Optional[InferencePosture] = None
    #: a governed local-AI (PAIR) install to offer, when the device is capable but has no local AI
    #: and no cloud creds. The UX approves it separately (propose→approve→execute_pair_install).
    pair_proposal: Optional[PairInstallProposal] = None

    @property
    def ok(self) -> bool:
        return self.status == INSTALLED


def _summary_lines(status: str, posture, llm, plan, receipt, pair_proposal=None) -> List[str]:
    """Plain-language notices for the user, richest-signal first."""
    out: List[str] = []
    if pair_proposal is not None:
        # capable device, no local AI yet, no cloud creds → offer local AI before a cloud signup
        out.append("This computer can run AI locally — set up local AI to keep prompts on your "
                   "device (no cloud account).")
        out.append("  " + pair_proposal.as_notice().replace("\n", "\n  "))
        if llm is not None and llm.source == "guided":
            out.append(f"  Or use a cloud provider — {llm.message}")
    elif llm is not None:
        if llm.source == "pair":
            out.append("✓ Local AI found on your devices — using it (private, on your devices; "
                       "no cloud account needed).")
        elif llm.source == "local":
            out.append("✓ Using the local AI model on this device (no cloud account needed).")
        elif llm.source == "guided":
            out.append(f"LLM setup needed: {llm.message}")
        else:
            out.append(f"LLM: {llm.message}.")
    if status == BLOCKED and posture is not None:
        out.append("This device can't run the runtime yet:")
        out.extend(f"  - {r}" for r in posture.reasons)
        return out
    if plan is not None and plan.needs_approval:
        out.append("Some steps need your approval before they run: "
                   + ", ".join(plan.needs_approval))
    if receipt is not None:
        out.extend(receipt.notices)                       # e.g. "Twenty CRM: key ready … Location: …"
        missing = sorted({s for o in receipt.installed for s in o.credentials_missing})
        if missing:
            out.append("Still needs a credential: " + ", ".join(missing))
    return out


def bootstrap(outcome: str, catalog: Iterable[CapabilityManifest], *, store, deployer: Deployer,
              provisioners: Optional[Dict[str, object]] = None, secret_dir: Optional[str] = None,
              topology: Topology = Topology.STANDALONE,
              prober: Optional[Callable[[], DeviceFacts]] = None,
              env: Optional[Dict[str, str]] = None, fetch: Optional[Fetch] = None,
              has_credential: Callable[[str], bool] = default_has_credential,
              network_trust: NetworkTrust = NetworkTrust.UNKNOWN, total_memory_mb: int = 0,
              pair_detect: "Optional[Callable[[], PairStatus]]" = None,
              auto_approve: bool = False) -> BootstrapResult:
    """Run the full one-click bootstrap for one outcome. Never raises for a BLOCKED device —
    it returns a BLOCKED result carrying the reasons, so the launcher can show them.

    When the device has no cloud creds and no running local AI but is *capable* of it, the result
    carries a governed ``pair_proposal`` (local AI — install PAIR + a model), offered before a
    cloud signup. The UX approves it separately via pair_install.execute_pair_install.
    """
    # 1) device trust — records the posture; a BLOCKED device stops here (no install attempted).
    try:
        posture = posture_bootstrap(store, prober=prober)
    except PostureBlocked:
        from .device_posture import derive, probe_device
        posture = derive(prober() if prober else probe_device())
        llm = resolve_llm(env)
        return BootstrapResult(status=BLOCKED, posture=posture, llm=llm,
                               notices=tuple(_summary_lines(BLOCKED, posture, llm, None, None)))

    # 2) an LLM for the first steps, even with no creds configured. One PAIR probe is shared with
    #    the inference posture below so both agree on whether local AI is present.
    _pd = pair_detect or detect_pair
    pair_status = _pd()
    llm = resolve_llm(env, pair_detect=lambda: pair_status)

    # 2b) inference posture — can this device run local AI, and should we offer to set it up?
    infp = derive_inference_posture(posture.facts, pair=pair_status,
                                    network_trust=network_trust, total_memory_mb=total_memory_mb)
    proposal: Optional[PairInstallProposal] = None
    if llm.source == "guided" and infp.recommended_mode is Mode.INSTALL_LOCAL_PAIR:
        proposal = propose_pair_install(infp)   # a capable device with no creds → offer local AI

    def _result(status, **kw):
        notices = kw.pop("notices", None)
        return BootstrapResult(status=status, posture=posture, llm=llm,
                               inference_posture=infp, pair_proposal=proposal, notices=notices, **kw)

    # 3) resolve the outcome to a posture-gated plan
    plan = resolve(outcome, catalog, posture, topology=topology)
    if not plan.installable:
        return _result(BLOCKED, plan=plan,
                       notices=tuple(_summary_lines(BLOCKED, posture, llm, plan, None, proposal)
                                     + [f"blocked: {cap} — {why}" for cap, why in plan.blocked]))

    # 4) governed install — park for approval when the plan needs it
    req = request_install(store, plan)
    if req.status == S_AWAITING and not auto_approve:
        return _result(AWAITING_APPROVAL, plan=plan, install_id=req.install_id,
                       notices=tuple(_summary_lines(AWAITING_APPROVAL, posture, llm, plan, None, proposal)))
    if req.status == S_AWAITING and auto_approve:
        from .governed_install import approve_install
        approve_install(store, req.install_id, actor="bootstrap:auto")

    # 5) execute (with saga) + provision app keys on-device
    receipt = execute_install(store, req.install_id, plan, deployer=deployer, fetch=fetch,
                              has_credential=has_credential, provisioners=provisioners,
                              secret_dir=secret_dir)
    status = INSTALLED if receipt.ok else ROLLED_BACK
    return _result(status, plan=plan, receipt=receipt, install_id=req.install_id,
                   notices=tuple(_summary_lines(status, posture, llm, plan, receipt, proposal)))


def render_summary(result: BootstrapResult) -> str:
    """A human-readable block the launcher/CLI prints for the user."""
    head = {
        INSTALLED: "✅ Ready.",
        AWAITING_APPROVAL: "⏸  Waiting for your approval.",
        BLOCKED: "⛔ Can't proceed on this device.",
        ROLLED_BACK: "↩️  Install failed and was rolled back.",
    }.get(result.status, result.status)
    lines = [head] + [f"• {n}" for n in result.notices]
    return "\n".join(lines)


_OS_NAMES = (("darwin", "macOS"), ("win", "Windows"), ("cygwin", "Windows"), ("linux", "Linux"))


def _os_name(plat: str) -> str:
    if "-wsl2-" in plat:
        return "Linux (WSL2)"                 # the limits come from WSL2's Linux kernel, not from Windows
    return next((n for p, n in _OS_NAMES if plat.startswith(p)), plat)


def _step_limits_line(reason: str, plat: str) -> str:
    """Whether this system applies the limits the app sets on an agent step. Decided from the platform (it is not tried), so it says
    "supported", never "verified"; on macOS and Windows it is "not supported", a property of the system, not a failed check."""
    if not reason:
        return f"supported: {_os_name(plat)} applies the memory, CPU-time and process limits the app sets on an agent step."
    if plat.startswith("darwin"):
        why = "macOS does not let an app cap a process's memory (RLIMIT_AS)"
    elif plat.startswith(("win", "cygwin")) and "-wsl2-" not in plat:
        why = "Windows does not have the process limits the app uses (they need Linux, or WSL2 on Windows)"
    else:
        why = reason
    return (f"not supported on this system: {why}. Agent steps that need these limits are refused here; "
            "the rest of the app is not affected.")


#: ``bootstrap --key-record-on-stdin``: the launcher writes ONE line on the report's stdin, the same values its ``model`` command receives
#: (agentic_os/desktop_model_cli.py): ``{"credentials_key": "<base64url>", "credentials_store": "<kind>"}``, or, when the computer's secret store
#: did not give the launcher that key, ``{"keychain_problem": "<why, in words>"}``. Never an argument, never printed or logged.
KEY_REQUEST_FLAG = "--key-record-on-stdin"
KEYCHAIN_PROBLEM_FIELD = "keychain_problem"
MAX_KEY_REQUEST = 4096
#: The longest launcher problem kept: its words for saved keys that no key opens name the credentials folder twice, with the whole way out,
#: and are shown whole (B8-01 W-C3: they were cut off mid-word at 600 characters with a Windows path).
_MAX_PROBLEM = 2000
#: What the check says when no model is chosen in the app and none is found in its environment: the launcher Model view's words, with where
#: to add one (any provider's key, or a model server that speaks the OpenAI API), never a particular vendor.
NO_MODEL_WORDS = "No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model."
NO_MODEL_NEXT = ("→ to add one, open Settings › Models (or the Model view in this window): the API key of a provider you choose, or the "
                 "address of a model server on this computer or your network that speaks the OpenAI API.")
#: What the check says when no model is chosen in the app but a provider's key variable is set in its environment (B8-01 N-L9).
NO_MODEL_CHOSEN = "No model is chosen in Settings › Models, so none is selected for Sidekick."
#: The screen where the person chooses the model that answers Sidekick (the launcher's Model view keeps the same list: agentic_os/model_egress.py).
MODELS_SCREEN = "Settings › Models"
_INDENT = "           "


def open_launcher_key(line: bytes, credentials: Any = None) -> str:
    """Apply the one line the launcher wrote on stdin (:data:`KEY_REQUEST_FLAG`): open the app's credential store with the key it carries and
    return the launcher's ``keychain_problem`` ("" for none). Nothing of the line is printed, logged or returned but that problem's words."""
    from agentic_os import desktop_credentials as dc
    creds = dc.CREDENTIALS if credentials is None else credentials
    creds.expect_launcher()                                           # only the launcher starts the report with this flag
    try:
        obj = json.loads(bytes(line or b"")[:MAX_KEY_REQUEST].decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError):
        return ""
    if not isinstance(obj, dict):
        return ""
    key = dc.decode_key(obj.get(dc.RECORD_KEY))
    if key is not None:
        creds.open(key, dc.store_kind(obj.get(dc.STORE_FIELD)))
    problem = obj.get(KEYCHAIN_PROBLEM_FIELD)
    return " ".join(problem.split())[:_MAX_PROBLEM] if isinstance(problem, str) else ""


def _app_egress():
    from agentic_os.model_egress import ModelEgress
    from agentic_os.user_context import store as _ucs
    return ModelEgress(_ucs.from_env().dir)                           # the store the Model view and Settings › Models use


def _model_name(a: Any) -> str:
    """The provider (when its address is a known one), the model and the address the person chose. An address holds no credential (model_egress
    refuses a user, a password, a query or a fragment in it)."""
    from urllib.parse import urlparse
    from .default_llm import REGISTRY
    host = (urlparse(a.url).hostname or "").lower()
    known = {urlparse(p.base_url).hostname: p.name for p in REGISTRY}
    known["api.openai.com"] = "OpenAI"
    what = f"{a.model} at {a.url}" if a.model else a.url
    return f"{known[host]} ({what})" if host in known else what


def _key_words(eg: Any, a: Any, *, keychain_problem: str, key_offered: bool) -> str:
    """Where the chosen model's key is and whether it can be read now, in words. The key itself is read only to know that (as Test does) and
    is never printed, logged or returned."""
    import os
    if a.key_stored:
        from agentic_os.desktop_credentials import KEY_PLACE, KEY_PLACE_UNKNOWN
        cs = eg.credentials_state()
        saved = "saved, encrypted, with this app's other keys"
        if cs.get("available"):
            place = KEY_PLACE.get(str(cs.get("store") or ""), KEY_PLACE_UNKNOWN)
            if eg.key_for(a) is not None:
                return f"{saved}; it can be read now. {place}"
            # the words Test and Settings use for a missing kept key (N3, B8-01 N-D7); never "cannot be read", nor "saved … but missing"
            return f"the key kept for this address is missing. Enter the key again in {MODELS_SCREEN}."
        if eg.key_state(a, cs=cs) == "missing":
            # its encrypted file is gone: missing whether or not the store opens (B8-01 N-FD1), never "saved … but it cannot be read now"
            # the launcher's precise reason why the store is closed stays in the line (WX-1), in place of the generic remedy
            if keychain_problem:
                return ("the key kept for this address is missing. It can be entered again in Settings › Models once the app's credential "
                        f"store is open; it is not open now: {keychain_problem}")
            return f"the key kept for this address is missing. {eg.key_missing_remedy(cs)}"
        from agentic_os.model_egress import reading_remedy
        # no store remedy for a key that may not travel to its address, nor for one whose address cannot be confirmed with it: reading it
        # would send nothing either (B8-01 N-A1, W-N1; the llm line says what does work)
        remedy = (" " + reading_remedy(cs["remedy"])) if cs.get("remedy") and not (eg.key_blocked(a) or eg.consent_blocked(a)) else ""
        if keychain_problem:
            return f"{saved}, but it cannot be read now: {keychain_problem}{remedy}"
        if key_offered:
            # the store's reason, then one remedy (B8-01 N-D8)
            words = eg.closed_words(cs) if remedy else cs.get("words")
            return f"{saved}, but it cannot be read now: {words or 'the credential store did not open.'}{remedy}"
        return (f"{saved}; not read by this check: it was not given the key that unlocks them (it is, when Check this device runs from "
                "the app's window).")
    if a.key_env:
        here = "set" if os.environ.get(a.key_env) else "not set"
        return f"read from the variable {a.key_env}, which is {here} for this app."             # as every other surface says it (B8-01 N-D9)
    return "none is kept or named for it."


def app_model_lines(*, egress: Any = None, keychain_problem: str = "", key_offered: bool = False) -> Optional[List[str]]:
    """The llm lines of the report for a model the person chose in the app (:data:`MODELS_SCREEN`), or None when none is chosen there (the
    report then says what :func:`resolve_llm` finds in the environment, as before). Names the provider, the model and its address, and where
    its key is; never the key."""
    eg = egress if egress is not None else _app_egress()
    rows, state = eg._read()                                          # noqa: SLF001 - one read for the list and its state
    if state == "corrupt":
        return [f"  llm    : the models chosen in {MODELS_SCREEN} cannot be read (their settings file is damaged), so no model answers your "
                f"questions. Open {MODELS_SCREEN} and choose the model again."]
    if not rows:
        return None
    d = eg.decide({"question"}, role="sidekick")                     # the one selected for questions (the Model view's "serving")
    if d.permitted and d.authorization is not None:
        a = d.authorization
        # the one status every screen shows (B8-01, ModelEgress.model_status): selected is configuration; whether it can answer now depends on
        # its key. Run from a terminal (not given the store's key and no problem said), a kept key is not read, so nothing is claimed either way.
        status = eg.model_status("sidekick")
        e = status["endpoints"].get(a.id) or {}
        # (a key that may not travel to the address is said whatever the store: nothing is sent there, B8-01 N-A1)
        unchecked = a.key_stored and e.get("problem") == "key_inaccessible" and not key_offered and not keychain_problem
        if e.get("usable") or unchecked:
            head = f"{_model_name(a)}, selected in {MODELS_SCREEN}."
        else:
            head = f"{_model_name(a)}, selected in {MODELS_SCREEN}, but it cannot answer now: {eg.cannot_answer(a, e.get('problem'))}."
    else:
        a = sorted(rows, key=lambda r: (-r.authorized_at, r.id))[0]
        from agentic_os.model_egress import NEEDS_CONSENT
        # a row that needs confirming again says so in the status's words (with how, when its key could not be kept there: B8-01 W-N1)
        why = ((eg.model_status("sidekick")["endpoints"].get(a.id) or {}).get("problem_words") or NEEDS_CONSENT) if a.needs_consent else (
            d.reason[:1].upper() + d.reason[1:] + ".")
        head = f"{_model_name(a)} is allowed in {MODELS_SCREEN}, but it is not selected and cannot answer now. {why}"   # never "selected" (N2)
    return [f"  llm    : {head}", f"{_INDENT}key: {_key_words(eg, a, keychain_problem=keychain_problem, key_offered=key_offered)}"]


def device_report(*, keychain_problem: str = "", key_offered: bool = False, egress: Any = None) -> int:
    """Standalone device-readiness check: what the launcher's "Check this device" shows (``redevops-sidecar bootstrap``).

    Needs no catalog or deployer. Each line is one check with its state: "verified" only after an actual check succeeded (the container
    engine answered on its socket), "supported" or "not supported" for what the platform decides, "not verified" with the reason and what
    to do when a check could not succeed, and "not checked" for what this version does not read. Nothing that was not checked is reported
    as denied or failed. Returns 0 once the report is printed, whatever it says: a device that is not verified is an answer, not an error
    (the launcher shows a non-zero exit as "Error:"). Invoked by the native launcher via `python -m agentic_os.mission.bootstrap`.

    The llm line names the model chosen in the app (:func:`app_model_lines`) when there is one, and where its key is; only when none is chosen
    there does it say what the environment provides (:func:`resolve_llm`, unchanged), and recommend a free option when nothing is.
    ``keychain_problem``/``key_offered``: what the launcher handed over on stdin (:data:`KEY_REQUEST_FLAG`).
    """
    from . import container_runtime
    from .device_posture import containment_unsupported_reason, derive, probe_device
    print("ReDevOps — device readiness")
    engine = container_runtime.check()
    posture = derive(probe_device(runtime_check=engine))
    plat = posture.facts.platform
    verified = posture.verdict.value == "verified"
    print(f"  device : {'verified' if verified else 'not verified'}  ({plat})")
    print(f"    containers        {container_runtime.describe(engine)}")
    print(f"    step limits       {_step_limits_line(containment_unsupported_reason(), plat)}")
    print("    disk encryption   not checked: this version does not read it.")
    print("    network exposure  not checked: this version does not read it.")
    if not verified:
        print("    note: the device is verified only when a container engine answered and the system supports the step limits.")
    if not engine.verified:
        print("    note: containers are optional. The app works without them; only the optional container features (local containers "
              "and the Apps suite) need them.")
    try:
        chosen = app_model_lines(egress=egress, keychain_problem=keychain_problem, key_offered=key_offered)
    except Exception as e:                                            # noqa: BLE001 - the report is still printed, and says what it could not read
        chosen = [f"  llm    : the models chosen in {MODELS_SCREEN} could not be read by this check ({type(e).__name__}). Open "
                  f"{MODELS_SCREEN} to see them."]
    if chosen is not None:
        for line in chosen:
            print(line)
        return 0
    llm = resolve_llm()
    if llm.needs_setup:
        # nothing chosen and nothing found: the Model view's words, naming no provider (B8-01 F9: the app needs no particular vendor)
        print(f"  llm    : {NO_MODEL_WORDS}")
        print(f"{_INDENT}{NO_MODEL_NEXT}")
        return 0
    if llm.source == "user_creds" and llm.api_key_env:
        # a key variable alone chooses no model: said as the Model view, Settings and Sidekick say it, naming the variable, never "using your
        # <vendor> credentials" (B8-01 N-L9). resolve_llm itself is unchanged.
        print(f"  llm    : {NO_MODEL_CHOSEN} {llm.api_key_env} is set in this environment; that alone does not choose a model.")
        print(f"{_INDENT}{NO_MODEL_NEXT}")
        return 0
    print(f"  llm    : {llm.message}")
    return 0


def _main(argv: List[str], stdin: Any) -> int:
    if argv == [KEY_REQUEST_FLAG]:
        problem = open_launcher_key(stdin.readline(MAX_KEY_REQUEST))
        return device_report(keychain_problem=problem, key_offered=True)
    return device_report()


if __name__ == "__main__":
    import sys
    sys.exit(_main(sys.argv[1:], sys.stdin.buffer))
