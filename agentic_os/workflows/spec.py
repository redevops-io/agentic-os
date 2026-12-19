"""The definition format of a ready-to-run workflow template.

A template is data a person can read before anything runs: what it needs (which applications, whether a model), and its steps in order.
Every step declares

* ``kind``: ``read`` (looks something up in an application), ``draft`` (composes text from what was read and the person's own context) or
  ``write`` (changes something in an application);
* ``app``: the application it reads or writes;
* ``context``: the keys of the person's own context it uses. Only keys the template declares are ever read, and only the entries the person
  made and left switched on ("Your context"); the preview lists exactly which entries were used;
* ``approval``: a write is ALWAYS approved by a person before it happens (a governed write, ``agentic_os.governed_writes``). Writes of the
  same ``stage`` are approved together, as one request that lists each change;
* ``business_key``: what makes the write the same business action, whoever asks again (the CRM person, the invoice, the conversation): a
  second run with the same key sends nothing (``agent_gateway.business_keys``);
* ``read_back``: what is checked in the application after the write, and reported;
* ``separation_of_duties``: the person who launched the run cannot approve this write; another person must.

The runner (``runner.py``) turns a template and one chosen subject (a lead, an invoice, a conversation, a finding) into a PLAN: the facts it
read, the context it used, the text it drafted and, per stage, exactly the inputs of the governed write that will be proposed. The plan is
shown first and has a digest; launching re-reads everything and refuses to start when the plan changed since it was shown.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

KINDS = ("read", "draft", "write")
#: what a template needs from a model: "none" (drafts are composed from the person's context and the records), "optional", "required"
MODEL_NEEDS = ("none", "optional", "required")


@dataclass(frozen=True)
class Need:
    app: str
    why: str
    required: bool = True

    def public(self) -> Dict[str, Any]:
        return {"app": self.app, "why": self.why, "required": self.required}


@dataclass(frozen=True)
class StepSpec:
    id: str
    title: str
    kind: str
    app: str = ""
    does: str = ""
    context: Tuple[str, ...] = ()
    stage: str = ""
    action: str = ""
    business_key: str = ""
    read_back: str = ""
    separation_of_duties: bool = False

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"step {self.id}: unknown kind {self.kind!r}")
        if self.kind == "write" and not (self.app and self.stage and self.action and self.business_key and self.read_back):
            raise ValueError(f"step {self.id}: a write names its application, stage, governed action, business key and read-back check")
        if self.kind != "write" and (self.stage or self.action or self.separation_of_duties):
            raise ValueError(f"step {self.id}: only a write has a stage, an action or separation of duties")
        if self.kind == "read" and not self.app:
            raise ValueError(f"step {self.id}: a read names its application")

    @property
    def approval(self) -> bool:
        return self.kind == "write"

    def public(self) -> Dict[str, Any]:
        return {"id": self.id, "title": self.title, "kind": self.kind, "app": self.app, "does": self.does, "context": list(self.context),
                "approval": self.approval, "stage": self.stage, "action": self.action, "business_key": self.business_key,
                "read_back": self.read_back, "separation_of_duties": self.separation_of_duties}


@dataclass(frozen=True)
class TemplateSpec:
    id: str
    title: str
    summary: str
    subject: str                         # what one run is about, in plain words ("a new lead in Twenty")
    needs: Tuple[Need, ...]
    steps: Tuple[StepSpec, ...]
    capability_id: str                   # where the person's context for it is declared (Your context)
    model: str = "none"
    model_why: str = ""
    sample_hint: str = ""                # how sample records are recognised

    def __post_init__(self) -> None:
        if self.model not in MODEL_NEEDS:
            raise ValueError(f"template {self.id}: model must be one of {MODEL_NEEDS}")
        ids = [s.id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError(f"template {self.id}: step ids repeat")
        apps = {n.app for n in self.needs}
        for s in self.steps:
            if s.app and s.app not in apps:
                raise ValueError(f"template {self.id}: step {s.id} uses {s.app}, which the template does not list as a need")
        for stage in self.stages():
            actions = {s.action for s in self.steps if s.stage == stage}
            if len(actions) != len([s for s in self.steps if s.stage == stage]):
                raise ValueError(f"template {self.id}: stage {stage} repeats an action")

    def stages(self) -> List[str]:
        out: List[str] = []
        for s in self.steps:
            if s.stage and s.stage not in out:
                out.append(s.stage)
        return out

    @property
    def second_approver(self) -> bool:
        """True when a write of this template must be approved by another person than the one who launched it."""
        return any(s.separation_of_duties for s in self.steps)

    def step(self, step_id: str) -> Optional[StepSpec]:
        return next((s for s in self.steps if s.id == step_id), None)

    def public(self, connected: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
        connected = connected or {}
        needs = [{**n.public(), "connected": bool(connected.get(n.app))} for n in self.needs]
        missing = [n["app"] for n in needs if n["required"] and not n["connected"]]
        return {"id": self.id, "title": self.title, "summary": self.summary, "subject": self.subject, "needs": needs,
                "model": {"need": self.model, "why": self.model_why}, "steps": [s.public() for s in self.steps], "stages": self.stages(),
                "capability_id": self.capability_id, "ready": not missing, "missing": missing, "sample_hint": self.sample_hint,
                "second_approver": self.second_approver, "availability": "available"}


@dataclass
class Stage:
    """One approval: the governed write proposed for a stage of a run."""
    stage: str
    title: str
    action: str                          # ``workflows.request_steps`` (a group) or a single governed action
    inputs: Dict[str, Any]
    key_values: List[str]                # the business key's values (the subject the action is about)
    steps: List[str]                     # the template steps it carries out
    separation_of_duties: bool = False

    def public(self) -> Dict[str, Any]:
        return {"stage": self.stage, "title": self.title, "action": self.action, "inputs": self.inputs, "business_key": self.key_values,
                "steps": self.steps, "separation_of_duties": self.separation_of_duties}


@dataclass
class Plan:
    template: str
    subject: Dict[str, Any]              # {id, label, sample}
    facts: List[Dict[str, Any]] = field(default_factory=list)       # [{step, app, label, value, link}]
    context: List[Dict[str, Any]] = field(default_factory=list)     # [{key, value, entry}] the person's entries that shaped it
    draft: Dict[str, Any] = field(default_factory=dict)
    stages: List[Stage] = field(default_factory=list)
    blocked: List[str] = field(default_factory=list)                # why nothing would be proposed (a suppressed contact, a constraint)
    notes: List[str] = field(default_factory=list)                  # what the person should know (a step left out, and why)

    def public(self) -> Dict[str, Any]:
        return {"template": self.template, "subject": self.subject, "facts": self.facts, "context": self.context, "draft": self.draft,
                "stages": [s.public() for s in self.stages], "blocked": self.blocked, "notes": self.notes}


#: what the business-key MAC is made with, derived from the installation's approval secret (``AGENTIC_OS_APPROVAL_SECRET``): kept by the
#: installation, not by the run records, so the key a stage wrote into an application is still recognised when every local record is lost
_KEY_LABEL = b"agentic-os/workflow-business-key/v1"


class KeyUnavailable(Exception):
    """No installation secret to make or check a business key with: nothing is proposed or written (fail closed)."""


def _key_secret() -> bytes:
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    from agentic_os.mission.approval import _managed  # noqa: PLC0415
    secret = _managed() or ""
    if len(secret) < 32:
        raise KeyUnavailable("this installation has no approval secret (AGENTIC_OS_APPROVAL_SECRET, at least 32 characters), so a workflow "
                             "cannot mark what it did in the applications: nothing was proposed")
    return hmac.new(secret.encode(), _KEY_LABEL, hashlib.sha256).digest()


def _key_message(template_id: str, stage: str, key_values: Any) -> bytes:
    import json  # noqa: PLC0415
    subject = [str(v) for v in key_values] if isinstance(key_values, (list, tuple)) else [str(key_values)]
    return json.dumps({"template": str(template_id), "stage": str(stage), "subject": subject}, sort_keys=True, separators=(",", ":")).encode()


def stage_key(template_id: str, stage: str, key_values: Any) -> str:
    """The business key of one stage (``wf-`` and 16 hex of a MAC over the template, the stage and its subject, keyed with the installation's
    secret): what the stage writes into the applications, so that even with every local record lost a second run finds it and changes
    nothing. Nobody without the secret can make one, so a note someone else writes cannot pass for a stage that was carried out."""
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    return "wf-" + hmac.new(_key_secret(), _key_message(template_id, stage, key_values), hashlib.sha256).hexdigest()[:16]


def text_mark(text: str) -> str:
    """A MAC of an approved message's exact text (``t-`` and 16 hex), written into its reservation note: a later outgoing message counts as
    that message only if its text has this mark, so an unrelated reply is never taken for it."""
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    return "t-" + hmac.new(_key_secret(), b"message-text\n" + str(text).encode(), hashlib.sha256).hexdigest()[:16]


def key_verifies(key: str, template_id: str, stage: str, key_values: Any) -> bool:
    """Whether ``key`` is this installation's business key of that stage and subject."""
    import hmac  # noqa: PLC0415
    try:
        return isinstance(key, str) and hmac.compare_digest(key, stage_key(template_id, stage, key_values))
    except KeyUnavailable:
        return False


__all__ = ["KINDS", "MODEL_NEEDS", "Need", "StepSpec", "TemplateSpec", "Stage", "Plan", "stage_key", "key_verifies", "text_mark", "KeyUnavailable"]
