"""Persistent, user-owned relationship memory (Community: one person, local). See ``service`` for what is guaranteed and what is not."""
from .agents import GRANT, NONE_AUTHORIZED
from .provider import MemoryUnavailable
from .recorders import _Recording
from .reading import _Reading, statement
from .service import AUDIT, CONFIG, GRAPHS, MemoryOff, _Base, provider_of
from .agents import _AgentAccess
from .promotion import _Promotion
from .vocabulary import CATEGORIES, CATEGORY_KIND, CATEGORY_TYPES, CATEGORY_WORDS, DEFAULT_RETENTION_DAYS, KINDS, RESTRICTED_PROVIDERS, VOCABULARY_DOCUMENT


class RelationshipMemory(_Base, _Recording, _Reading, _AgentAccess, _Promotion):
    """One person's relationship memory under ``directory`` (default: next to the private context store, see ``from_context_dir``)."""


def from_context_dir(context_dir, **kw) -> RelationshipMemory:
    from pathlib import Path
    return RelationshipMemory(Path(str(context_dir)) / "relationships", **kw)


__all__ = ["RelationshipMemory", "from_context_dir", "MemoryUnavailable", "MemoryOff", "CATEGORIES", "CATEGORY_KIND", "KINDS", "CATEGORY_TYPES", "CATEGORY_WORDS", "DEFAULT_RETENTION_DAYS", "GRANT",
           "NONE_AUTHORIZED", "RESTRICTED_PROVIDERS", "VOCABULARY_DOCUMENT", "statement", "provider_of", "CONFIG", "AUDIT", "GRAPHS"]
