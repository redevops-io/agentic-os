"""What a capability says it can be customised with.

Sidekick holds no knowledge of any application's workflow. A capability (the layer applications register through, ``agentic_os.sidekick.capability``)
DECLARES the context it understands: which keys, of which role, type and scope. The resolver reads only declared keys, and the context screen builds its
forms from the declarations, so a new application is customisable the day it declares what it supports, with no change to Sidekick.

Roles keep evidence and intent apart:

* ``fact``        a live value from an application (a record's amount, a status). Evidence. No person's entry may set it, and an entry that disagrees with
                  it loses and is reported as a discrepancy.
* ``preference``  a default the person likes (an owner, a due-date offset, a tone). Set by entries of kind ``preference``.
* ``constraint``  a limit the person imposes (approve above an amount, skip below one). Set by entries of kind ``rule``. ``restrictive`` says which way is stricter.
* ``convention``  a workflow the person defined (when X, propose Y in another application). Set by entries of kind ``convention``; every applicable entry applies.
* ``objective``   what the person is trying to achieve; shapes ordering and the stated reason, never a decision. Set by entries of kind ``objective``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

ROLES = ("fact", "preference", "constraint", "convention", "objective")
TYPES = ("string", "integer", "number", "boolean", "string_list", "object")
RESTRICTIVE = ("", "min", "max", "true")        # constraint: the smaller / the larger / true is the stricter value
LEVELS = ("global", "app", "workflow")


@dataclass(frozen=True)
class ContextKey:
    key: str
    role: str
    type: str = "string"
    description: str = ""
    scopes: Tuple[str, ...] = LEVELS
    default: Any = None
    choices: Tuple[Any, ...] = ()
    minimum: Any = None
    maximum: Any = None
    restrictive: str = ""
    effect: str = ""                       # one line, plain words: how this changes what is proposed (shown beside the field)
    #: checks and normalises a value when it is SAVED (raises ``ContextError``); the declaring capability owns the shape of its own structured values
    validate: Optional[Callable[[Any], Any]] = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown role {self.role!r}")
        if self.type not in TYPES:
            raise ValueError(f"unknown type {self.type!r}")
        if self.restrictive not in RESTRICTIVE or (self.restrictive and self.role != "constraint"):
            raise ValueError("restrictive applies to constraints only")
        if not all(s in LEVELS for s in self.scopes) or not self.scopes:
            raise ValueError("bad scopes")

    def public(self) -> Dict[str, Any]:
        return {"key": self.key, "role": self.role, "type": self.type, "description": self.description, "scopes": list(self.scopes),
                "default": self.default, "choices": list(self.choices), "minimum": self.minimum, "maximum": self.maximum,
                "restrictive": self.restrictive, "effect": self.effect}


@dataclass(frozen=True)
class ContextSupport:
    """The context one capability understands. ``terms`` says whether the person's glossary is applied when the capability reads a request."""
    capability_id: str
    keys: Tuple[ContextKey, ...] = ()
    terms: bool = False
    title: str = ""
    summary: str = ""

    def key(self, name: str) -> "ContextKey | None":
        return next((k for k in self.keys if k.key == name), None)

    def public(self) -> Dict[str, Any]:
        return {"capability_id": self.capability_id, "title": self.title, "summary": self.summary, "terms": self.terms, "keys": [k.public() for k in self.keys]}
