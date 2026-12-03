"""Shared by the amendment-closure tests: a scripted model that only names lines, and a registered folder asked through the real /api/sidekick route."""
from __future__ import annotations

import json
import re
from typing import Callable, Dict, List, Optional

from tests._desktop_world import DesktopWorld
from tests.test_model_egress import Capture

LINE = re.compile(r"\[(\d{1,3}\.\d{1,4})\]\n<<<\n(.*?)\n>>>", re.S)


def offered(body: str) -> Dict[str, str]:
    user = [m["content"] for m in json.loads(body)["messages"] if m["role"] == "user"][-1]
    return {i: t for i, t in LINE.findall(user)}


OPEN: List["Chooser"] = []          # every fake endpoint started, so a test module can stop them


def close_endpoints() -> None:
    while OPEN:
        OPEN.pop().close()


class Chooser(Capture):
    """A fake model endpoint. ``pick(offered) -> ids`` decides which lines it names; everything else it could say is not read by the app."""

    def __init__(self, pick: Callable[[Dict[str, str]], List[str]], prose: str = ""):
        self.pick, self.prose = pick, prose
        super().__init__()
        OPEN.append(self)

    @property
    def answer(self) -> str:                                   # read by Capture's handler after the request is recorded
        return self.prose + json.dumps({"lines": self.pick(offered(self.requests[-1][2]))})

    @answer.setter
    def answer(self, _v):                                      # Capture.__init__ assigns it
        pass

    @property
    def offers(self) -> List[Dict[str, str]]:
        return [offered(r[2]) for r in self.completions]


def containing(*needles: str, limit: int = 6) -> Callable[[Dict[str, str]], List[str]]:
    def pick(lines: Dict[str, str]) -> List[str]:
        return [i for i, t in lines.items() if any(n in t for n in needles)][:limit]
    return pick


def ask(w: DesktopWorld, text: str) -> dict:
    return w.post("/api/sidekick", {"ctx": {"project": "main"}, "text": text}).json()


def ask_with(w: DesktopWorld, files: Dict[str, str], question: str, pick: Optional[Callable] = None, name: str = "docs"):
    """Register ``files`` as a folder, authorize a model that picks with ``pick`` (None: no model, extractive), ask, and return (reply, the model's endpoint or None)."""
    w.register(w.folder(name, files))
    c = None
    if pick is not None:
        c = Chooser(pick)
        w.post("/api/model-egress", {"url": c.url, "categories": ["question", "knowledge"]})
    return ask(w, question), c


def quoted_text(reply: dict) -> str:
    return "\n".join(c.get("passage", "") for c in reply.get("citations") or [])
