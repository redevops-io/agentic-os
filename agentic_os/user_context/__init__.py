"""User-supplied context for Sidekick and applications (Community: one person, local, deterministic). See ``model`` for the design."""
from .declaration import ContextKey, ContextSupport
from .model import ContextError, Entry
from .resolve import Resolution, resolve
from .store import UserContextStore, default_dir, from_env

__all__ = ["ContextError", "ContextKey", "ContextSupport", "Entry", "Resolution", "UserContextStore", "default_dir", "from_env", "resolve"]
