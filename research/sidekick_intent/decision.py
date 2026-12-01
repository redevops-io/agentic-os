"""What every arm returns for one question: an entry to answer from, or an abstention with a typed reason."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Tuple

#: the typed reasons an arm may abstain with. The person sees one wording for all of them ("I do not have an answer to that here ..."); the reason is for the
#: audit trail and for the stages that come next (a question about the person's own documents or state must reach those stages, not a model).
REASONS = ("no_intent", "foreign_context", "subject_conflict", "other_intent:state", "other_intent:documents", "other_intent:business", "other_intent:chitchat",
           "injection", "empty", "ambiguous", "uncertain", "model_declined", "model_unavailable")


@dataclass(frozen=True)
class Decision:
    entry_id: Optional[str]                  # None: abstain
    confidence: float = 0.0
    reason: str = ""                         # why it abstained (one of REASONS), or "answered"
    margin: float = 0.0
    runner_up: str = ""
    via: str = "rule"                        # "rule" | "arbiter" | "legacy"
    soft: bool = False                       # an abstention an arbiter is allowed to look at (a cue is there, the evidence is not enough)
    candidates: Tuple[str, ...] = field(default_factory=tuple)

    @property
    def answered(self) -> bool:
        return self.entry_id is not None
