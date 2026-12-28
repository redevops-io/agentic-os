"""Contract facts of the documents a person registers: the one place this application calls Context Runtime.

Context Runtime owns contract-fact extraction and resolution (``context_runtime.contracts``): which instrument family a document
belongs to, which provision states which value of which term, which later document changes it, from when, on which condition, and
which value is in force as of a date. This module only *consumes* it, through its public API, and holds no extractor, relation
vocabulary or resolution rule of its own:

* **Index time** (:class:`FactsIndex`, called by ``fts_store.FtsStore`` in the same indexing pass that writes the passages): the
  registration's documents go to ``ContractIndexer.index``, which writes that registration's ``session_document`` graph scope
  (runtime-contracts SQLite provider, next to the passage index). A re-index replaces the scope; Remove, sign-out and expiry
  drop it (``ContractIndexer.revoke``) with the passage index.
* **Question time** (:func:`resolve`): the reader's scope is the set of registrations the reader may read now (the person's own
  live registrations, or the ones the person authorized for one agent). ``ReaderScopeResolver`` links that set once per change
  of the set or of a member's snapshot (never per question), and ``context()`` returns the runtime-contracts ``ResolvedContext``
  for the question and the retrieved passages: one snapshot, one as-of date, one reader scope. Nothing here reads the whole
  corpus per question.

Every consumer that shows document text renders that ``ResolvedContext`` with ``facts_render.render`` (Sidekick with a model,
Sidekick's closest passages, ``knowledge.search`` for connected agents). Any failure fails closed: the consumer withholds the
document lines and says why, it never shows them without their statuses.

Document answers are on for the supported scenarios (owner directive 2026-12-08); :func:`document_answers_enabled` reads the
operator's kill switch ``AGENTIC_OS_DOCUMENT_ANSWERS`` (``0`` turns them off). This release has no model proposer (``PROPOSER`` is
None): figures come from Context Runtime's rules only, and a model never proposes a reading for a person to confirm.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import re
import unicodedata
import shutil
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

#: The tenant of every local graph scope. The desktop is one person's machine; reader scopes never span tenants.
TENANT = "local"
ENV_FLAG = "AGENTIC_OS_DOCUMENT_ANSWERS"
#: Reader scopes whose linked snapshot is kept (one per person, plus one per connected agent, is typical).
MAX_READERS = 32
#: The relation proposer Context Runtime links each reader scope with (``ReaderScopeResolver(..., proposer=...)``): a model behind an
#: egress-authorized endpoint, wired by P5. None (the release default) means rules only. Tests set a fake one.
PROPOSER: Any = None
#: Context Runtime's store of persons' decisions on model proposals (``context_runtime.contracts.confirm``; a
#: ``JsonlConfirmationStore`` next to the app's own signed records). Every reader scope is linked with it, so an accepted proposal
#: is applied by Context Runtime (and only while its binding holds). Set when the confirmation routes are mounted; None: none applies.
CONFIRMATION_STORE: Any = None


def digit_free(text: str) -> str:
    """runtime-contracts' lossless digit-free spelling (``resolved.digit_free``: "q" is "qq", each digit d is "q" + "abcdefghij"[d])."""
    from runtime_contracts.graph import resolved as _RV
    return _RV.digit_free(text)


def has_digit(text: Any) -> bool:
    return any(unicodedata.category(ch) in ("Nd", "No", "Nl") for ch in str(text or ""))


def verifier_version() -> str:
    """The version of the verifier LOGIC that verified and resolved the facts, bound into every person's confirmation (owner decision D-A7):
    Context Runtime's published ``contracts.VERIFIER_VERSION`` (digit-free). It names the logic, not the package release, so a Context
    Runtime release that does not change verification does not void confirmations. Missing: "" and every figure is withheld."""
    try:
        from context_runtime import contracts as _crc
    except Exception:                                          # noqa: BLE001 - absent: nothing was verified
        return ""
    published = getattr(_crc, "VERIFIER_VERSION", None)
    return published if isinstance(published, str) and published else ""

def document_answers_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """On (owner directive 2026-12-08: enabled for the supported scenarios; a figure is shown as current only when its validated decision
    permits it, everything else is withheld with its reason). The operator's kill switch: ``AGENTIC_OS_DOCUMENT_ANSWERS`` set to
    ``0`` / ``false`` / ``no`` / ``off`` turns answers from documents off."""
    v = (env if env is not None else os.environ).get(ENV_FLAG, "")
    return str(v).strip().lower() not in ("0", "false", "no", "off")


#: What people are told about answers from their documents: served with every reply that carries contract figures
#: (``contract_facts.scope``) and in docs/CONTRACT_FACTS.md.
DOCUMENT_ANSWERS_SCOPE = {
    "supported": ("Figures are checked for standard agreements and their amendments: common changes to fees, rates, dates and "
                  "obligations, statements of work and ordinary attachments, and values derived directly from them."),
    "withheld": ("A withheld figure is not an error. It means the documents do not settle the current value safely: a change waits for "
                 "a condition, documents disagree, a document was not read completely, a model's reading waits for a person to confirm "
                 "it, or the structure is one this version does not check. The reason is given next to it, and the quoted text is "
                 "still shown."),
}


#: What a person is told about a file that was not read (extract.SKIP_REASONS); anything else is "could not be read".
UNREAD_WHY = {"malformed": "the file is damaged or not a valid document", "no_text_layer": "it is scanned (no text layer)",
              "encrypted": "it is encrypted or password-protected", "too_large": "it is too large to read safely",
              "limit_exceeded": "a reading limit was reached before it was read", "pages_unread": "some of its pages are scanned images that were not read", "unreadable": "it could not be opened",
              "binary": "it is not a text document", "legacy_doc_unsupported": "old Word (.doc) files are not read",
              "pdf_unavailable": "PDF reading is not available in this build"}

UNREAD_RECOVERY = ("A file that was not read could change a figure (it could be an amendment), so nothing from that folder is quoted "
                   "until the file is fixed or removed from the folder; then ask again.")


UNREAD_PAGES_RECOVERY = ("Scanned pages are read only when the optional document worker for scanned pages is set up "
                         "(docs/DESKTOP_SOURCE_REGISTRATION.md, \"Scanned pages\"); with it set up, register the folder again.")


def _names(items: Sequence[str]) -> str:
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def unread_sentences(unread: Sequence[Dict[str, str]], quoted: bool) -> List[str]:
    """What a person is told about files that were not read, true in every case: each file with its folder and why; then what is not
    quoted ("that folder" only when exactly one folder has such a file) and how to recover; and, when ``quoted`` (passages ARE quoted
    from other folders, read in full), that every contract figure is withheld until those files are fixed or removed."""
    if not unread:
        return []
    out = [f"{'Partly read' if u.get('why') == 'pages_unread' else 'Not read'} in {u['folder']}: {u['file']} ({u['why_words']})."
           for u in unread]
    folders = list(dict.fromkeys(u["folder"] for u in unread))
    files = list(dict.fromkeys(u["file"] for u in unread))
    if len(folders) == 1 and len(files) == 1:
        out.append(UNREAD_RECOVERY)
    elif len(folders) == 1:
        out.append("A file that was not read could change a figure (it could be an amendment), so nothing from that folder is quoted "
                   "until those files are fixed or removed from the folder; then ask again.")
    else:
        out.append("A file that was not read could change a figure (it could be an amendment), so nothing from those folders is quoted "
                   "until those files are fixed or removed from their folders; then ask again.")
    if any(u.get("why") == "pages_unread" for u in unread):
        out.append(UNREAD_PAGES_RECOVERY)
    if quoted:
        out.append(f"The passages quoted come only from folders that were read in full. Every contract figure is withheld, in every "
                   f"folder, until {_names(files)} {'is' if len(files) == 1 else 'are'} fixed or removed: a file that was not read could amend "
                   f"a contract in another folder.")
    return out


def split_unread(indexer: Any, readable: Sequence[Tuple[Any, ...]]) -> Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]], List[str]]:
    """``readable`` split into the registrations read in full and those with a file that was not read, and the registration ids of the
    latter. A registration with no facts index counts as read in full here (resolving it then fails closed as before)."""
    clean: List[Tuple[Any, ...]] = []
    held: List[Tuple[Any, ...]] = []
    ids: List[str] = []
    facts_of = getattr(indexer, "facts_of", None)
    for r in readable:
        fi = facts_of(r[1], r[2]) if callable(facts_of) else None
        if fi is not None and fi.unread():
            held.append(r)
            ids.append(fi.registration_id)
        else:
            clean.append(r)
    return clean, held, ids


def unread_in(indexer: Any, readable: Sequence[Tuple[Any, ...]], limit: int = 20) -> List[Dict[str, str]]:
    """The files of the reader's registrations that were not read: ``{"folder", "file", "why", "why_words"}`` each (at most ``limit``).
    ``readable`` as ``reader_registrations_for_person``/``_for_agent`` return it; a registration with no facts index is skipped."""
    out: List[Dict[str, str]] = []
    facts_of = getattr(indexer, "facts_of", None)
    for r in readable:
        pid, sid = r[1], r[2]
        name = r[3] if len(r) > 3 else ""
        fi = facts_of(pid, sid) if callable(facts_of) else None
        if fi is None or not hasattr(fi, "unread_files"):
            continue
        for f, why in fi.unread_files():
            if len(out) >= limit:
                return out
            out.append({"folder": str(name or sid), "file": f, "why": why or "unreadable",
                        "why_words": UNREAD_WHY.get(why, "it could not be read")})
    return out


class FactsUnavailable(Exception):
    """Contract facts cannot be resolved for this answer; ``reason`` is a short code, ``words`` what the person is told."""

    WORDS = {
        "not_installed": "the contract-facts component is not installed in this build",
        "snapshot_changed": "your documents or your access changed twice while this answer was prepared; ask again",
        "not_indexed": "a registered folder has not been read completely",
        "not_processed": "a document of your folders changed and is being read again; ask again in a moment",
        "timeout": "reading the facts of your documents took too long",
        "error": "the contract facts of your documents could not be resolved",
    }

    #: what the person does about it, where the words above do not already say so (a changed document is read again by itself:
    #: ``fts_store.ensure_fresh`` starts that when the answer finds the change); "" when there is nothing to do but look at the document
    RECOVERY = {
        "not_processed": "The app reads the changed document again by itself; nothing else is needed.",
        "timeout": "Ask again.",
        "not_indexed": "Fix the files that were not read, or remove them from their folders; then ask again.",
    }

    def __init__(self, reason: str) -> None:
        self.reason = reason if reason in self.WORDS else "error"
        super().__init__(self.WORDS[self.reason])

    @property
    def words(self) -> str:
        return self.WORDS[self.reason]


def _contracts():
    try:
        import context_runtime.contracts as C                  # the public API only (tests/test_contract_facts_consumer.py pins it)
        from runtime_contracts.graph import GraphScope, ScopeKind, ScopeRef
        from runtime_contracts.graph.sqlite_provider import SqliteGraphProvider
        from runtime_contracts.graph import x_contracts as X
    except Exception as e:                                      # noqa: BLE001 - absent (Python 3.11, a minimal install) or broken: fail closed
        raise FactsUnavailable("not_installed") from e
    return C, GraphScope, ScopeKind, ScopeRef, SqliteGraphProvider, X


def scope_ref(registration_id: str):
    _C, _GS, ScopeKind, ScopeRef, _P, _X = _contracts()
    return ScopeRef(TENANT, ScopeKind.SESSION_DOCUMENT, registration_id)


# ── index time ─────────────────────────────────────────────────────────────────────────────────────────────────────
class FactsIndex:
    """The contract facts of ONE registration (one passage index): a ``ContractIndexer`` and its graph scope in ``directory``.

    ``index`` is called by the passage store inside its indexing pass, with every document it read and the files it could not
    read. An unreadable file (a limit, a failed extraction) may be an amendment, so the registration's facts are then reported
    unavailable, which makes every fact of a reader scope containing it ``incomplete``: never an earlier value in force."""

    def __init__(self, registration_id: str, directory: str, text_of: Optional[Callable[[str], Optional[str]]] = None,
                 fresh: Optional[Callable[[], bool]] = None) -> None:
        C, GraphScope, ScopeKind, _SR, SqliteGraphProvider, X = _contracts()
        self.registration_id = registration_id
        self.directory = directory
        self.scope = GraphScope(TENANT, ScopeKind.SESSION_DOCUMENT, registration_id=registration_id)
        self._provider = SqliteGraphProvider(directory, vocabulary=X.contracts_vocabulary())
        self._indexer = C.ContractIndexer(registration_id)
        self._unread: Tuple[str, ...] = ()
        self._unread_why: Dict[str, str] = {}
        self._lock = threading.RLock()
        self._text_of = text_of
        self._fresh = fresh
        self.last_report: Any = None

    def document_text(self, path: str) -> Optional[str]:
        """The text of one indexed document exactly as it was indexed (the store's own copy), or None."""
        return self._text_of(path) if self._text_of is not None else None

    def index(self, documents: Sequence[Tuple[str, str]], unread: Sequence[str] = (), why: Optional[Dict[str, str]] = None) -> Any:
        """``unread``: the files of this pass that were not read; ``why``: the skip reason of each (extract.SKIP_REASONS)."""
        C = _contracts()[0]
        with self._lock:
            self.last_report = self._indexer.index(self._provider, self.scope, [C.Document(p, t) for p, t in documents])
            self._unread = tuple(sorted(unread))
            self._unread_why = {f: str((why or {}).get(f, "")) for f in self._unread}
            return self.last_report

    def invalidate(self, why: str = "(indexing did not complete)") -> None:
        """Until the next complete pass this registration's facts are unavailable (a failed pass, or a document changed on disk)."""
        with self._lock:
            self._unread = (why,)
            self._unread_why = {}

    def unread_files(self) -> List[Tuple[str, str]]:
        """``(file, skip reason)`` of each file the last pass did not read (the reason is "" for a failed pass or "(more files)")."""
        with self._lock:
            return [(f, self._unread_why.get(f, "")) for f in self._unread]

    def instruments(self) -> Optional[List[Tuple[str, str, str, Tuple[str, ...]]]]:
        """``(path, kind, title, parties)`` of each document the last pass READ (Context Runtime's extraction: ``kind`` base, amendment,
        restatement, exhibit, notice or other; ``parties`` as the document names them, possibly none), whether or not other files of the
        folder were not read. None: this process has no reading of the folder. Used only to judge whether a part that was not read may bear
        on a figure (agentic_os/knowledge/coverage.py); never to state a figure."""
        with self._lock:
            g = getattr(self._indexer, "last", None)
            if g is None:
                return None
            out = []
            for path, f in sorted(g.linked.facts.items()):
                inst = getattr(f, "instrument", None)
                out.append((path, str(getattr(inst, "kind", "") or ""), str(getattr(inst, "title", "") or ""),
                            tuple(str(p) for p in (getattr(inst, "parties", ()) or ()))))
            return out

    def reading(self) -> Tuple[Optional[List[Tuple[str, str, str, Tuple[str, ...]]]], Tuple[str, ...]]:
        """(:meth:`instruments`, :meth:`unread`) of the same pass, read under one lock."""
        with self._lock:
            return self.instruments(), tuple(self._unread)

    def unread(self) -> Tuple[str, ...]:
        """The files of the last pass that were not read (empty: every document was read); a failed pass names itself here."""
        with self._lock:
            return tuple(self._unread)

    def fresh(self) -> bool:
        """Whether every document is as it was indexed (the store checks, and starts a re-index of a changed one)."""
        return self._fresh() if self._fresh is not None else True

    def snapshot_id(self) -> str:
        """The graph scope's snapshot id; when files were not read, a different id (so a reader scope is linked again)."""
        with self._lock:
            try:
                sid = str(self._provider.snapshot_id(self.scope))
            except Exception:                                  # noqa: BLE001 - dropped or never written
                sid = "unavailable"
            if self._unread:
                import hashlib
                sid = "unread-" + hashlib.sha256(("\0".join((sid,) + self._unread)).encode("utf-8", "replace")).hexdigest()
            return sid

    def registration(self) -> Any:
        """``RegistrationFacts`` for the reader-scope linker (unavailable unless the scope holds exactly the last complete index)."""
        C = _contracts()[0]
        with self._lock:
            if self._unread:
                return C.RegistrationFacts.unavailable(self.scope.ref, self.snapshot_id(), "a document of this folder could not be read")
            return self._indexer.registration(self._provider, self.scope)

    def revoke(self) -> None:
        with self._lock:
            try:
                self._indexer.revoke(self._provider, self.scope)
            finally:
                close = getattr(self._provider, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:                          # noqa: BLE001
                        pass
                shutil.rmtree(self.directory, ignore_errors=True)


# ── question time ──────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class _Reader:
    resolver: Any
    members: Dict[str, Any] = field(default_factory=dict)       # scope key -> FactsIndex


_READERS: "OrderedDict[str, _Reader]" = OrderedDict()
_READERS_LOCK = threading.Lock()


def forget_readers() -> None:
    """Drop every linked reader snapshot (tests; a process that wants the memory back)."""
    with _READERS_LOCK:
        _READERS.clear()


@dataclass(frozen=True)
class Resolution:
    """What a consumer renders: the runtime-contracts ``ResolvedContext`` and the text of every document it cites, read under the
    same leases as the passages (so the renderer can quote a controlling clause exactly as the file has it)."""

    context: Any
    texts: Dict[Tuple[str, str], str]
    passage_ids: Dict[int, str]                                 # search.Passage.n -> the ResolvedContext passage id
    #: the response envelope (aos.resolution-response/v1) and the shared validator's verdicts on it (decision_adapter.present): the ONLY
    #: source of what a consumer may show as current
    envelope: Any = None
    presented: Any = None
    #: made by :func:`from_response` (the renderer refuses anything else: no surface bypasses the decisions)
    from_response: bool = False
    #: the approvals check a caller handed to :func:`from_response` (None: the app's own confirmation backend)
    confirmation_verifier: Any = None
    #: registrations of the reader scope with a file that was not read: none of their passages is quoted, and because such a file could
    #: amend a contract in another folder, every contract fact of this resolution is withheld (the resolution covers the others only)
    withheld_for: Tuple[str, ...] = ()
    #: what could not be read for this answer and which facts it may bear on (agentic_os/knowledge/coverage.py, owner decision D6): a fact
    #: it withholds is shown nowhere in the reply (no value, no decision, no envelope entry); None: every registered folder was read in full
    judgement: Any = None
    #: the approved verifier the verdicts were given under (:func:`from_response`); the same one re-checks a response cut down to the
    #: figures an answer keeps (:func:`present_again`)
    verifier_version: Optional[str] = None


def today() -> str:
    return _dt.date.today().isoformat()


_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                                        "november", "december"), 1)}
_AS_OF = re.compile(r"\bas (?:of|at|on)\s+(?:(\d{4})-(\d{2})-(\d{2})|(\d{1,2})\s+([A-Za-z]+),?\s+(\d{4})|([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4}))", re.I)


def as_of_of(question: str) -> Optional[str]:
    """The date a question asks about ("as of 2026-06-30", "as at 30 June 2026", "as of June 30, 2026"), or None (then today)."""
    m = _AS_OF.search(question or "")
    if not m:
        return None
    try:
        if m.group(1):
            d = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        elif m.group(4):
            d = _dt.date(int(m.group(6)), _MONTHS[m.group(5).lower()], int(m.group(4)))
        else:
            d = _dt.date(int(m.group(9)), _MONTHS[m.group(7).lower()], int(m.group(8)))
    except (KeyError, ValueError):
        return None
    return d.isoformat()


def resolve(indexer: Any, readable: Sequence[Tuple[Any, str, str]], question: Any, passages: Sequence[Any], *,
            as_of: Optional[str] = None) -> Resolution:
    """Resolve the contract facts a question and its passages touch, over the reader scope ``readable``.

    ``readable``: ``(session, project_id, source_id)`` of every registration the reader may read now. Each is read AS that session
    through the indexer's own lease (``authorize``), before and after, like a retrieval: a registration removed meanwhile makes the
    whole answer fail closed. ``passages``: ``search.Passage`` objects with their document span."""
    C, _GS, _SK, _SR, _P, X = _contracts()
    from agentic_os.desktop_sources import SourceRevoked
    as_of = as_of or (as_of_of(question) if isinstance(question, str) else None) or today()
    try:
        reader, members, leases = _reader_of(indexer, readable)
        refs = []
        ids: Dict[int, str] = {}
        for p in passages:
            reg, path, start, end = getattr(p, "registration_id", ""), getattr(p, "path", ""), getattr(p, "start", -1), getattr(p, "end", -1)
            if not reg or not path or start < 0 or end <= start:
                continue
            pid_ = f"p{p.n}"
            ids[p.n] = pid_
            refs.append(C.PassageRef(pid_, reg, path, start, end))
        from . import decision_adapter
        selector = question if not isinstance(question, str) else (question or "")      # a question, or slot refs
        if callable(getattr(reader.resolver, "response", None)):
            # Context Runtime's own answer (#117): the envelope, every fact already checked against the stored documents. The shared
            # contract checks run on it in present(); the context is read fact by fact from it
            envelope = reader.resolver.response(selector, as_of, refs)
            ctx = _WireContext.of(envelope)
            if ctx is None:
                raise FactsUnavailable("error")
        else:                                                   # a Context Runtime without responses: its context, checked here
            ctx = reader.resolver.context(selector, as_of, refs)
            validate_context(ctx)                               # the shared contract checks, on every consumer path (this is the only path)
            envelope = decision_adapter.envelope_of(ctx)
        texts: Dict[Tuple[str, str], str] = {}
        wanted = {(r.registration_id, r.path) for r in refs}
        for f in ctx.facts:
            for e in f.evidence:
                sp = evidence_span(e)
                wanted.add((e.scope.subject, sp[0] if sp else _path_of(e.span.locator)))
        by_reg = {fi.registration_id: fi for fi in members.values()}
        for reg, path in wanted:
            fi = by_reg.get(reg)
            text = fi.document_text(path) if fi is not None else None
            if text is not None:
                texts[(reg, path)] = text
        for lease in leases:                                    # every registration still the same live one, or nothing is shown
            if lease is not None and hasattr(lease, "check"):
                lease.check()
        return from_response(envelope, verifier_version=approved_verifier(), texts=texts, passage_ids=ids,
                             context=ctx if not isinstance(ctx, _WireContext) else None)
    except FactsUnavailable:
        raise
    except SourceRevoked:
        raise
    except Exception as e:                                     # noqa: BLE001 - fail closed, never show lines without their statuses
        if type(e).__name__ == "SnapshotChanged":
            raise FactsUnavailable("snapshot_changed") from e
        log.warning("contract facts: resolution failed (%s: %s)", type(e).__name__, str(e)[:300])
        raise FactsUnavailable("error") from e


def _reader_of(indexer: Any, readable: Sequence[Tuple[Any, str, str]]) -> Tuple["_Reader", Dict[str, "FactsIndex"], List[Any]]:
    """The linked reader of ``readable`` (each registration read AS its session through the indexer's lease), its members and the leases.
    ``FactsUnavailable`` when a member is not indexed, not current, or a test-build fault is on."""
    X = _contracts()[5]
    from agentic_os.desktop_sources import acting_as
    members: Dict[str, FactsIndex] = {}
    leases = []
    for sess, pid, sid in readable:
        with acting_as(sess):
            lease = indexer.authorize(pid, sid) if getattr(indexer, "authorize", None) is not None else None
        fi = indexer.facts_of(pid, sid)
        if fi is None:
            raise FactsUnavailable("not_indexed")
        if not fi.fresh():                                      # a document changed on disk: withheld until it is read again
            raise FactsUnavailable("not_processed")
        if fi.unread():                                         # a file of this folder was not read (too large, unreadable): any of it may
            raise FactsUnavailable("not_indexed")              # change a figure, so nothing of the folder's figures is resolved or quoted
        from .test_faults import active as _fault            # a fault-injection TEST build only; always None in a production build
        injected = _fault()
        if injected:
            raise FactsUnavailable(injected)
        members[scope_ref(fi.registration_id).key()] = fi
        leases.append(lease)
    if not members:
        raise FactsUnavailable("not_indexed")
    reader_scope = X.ReaderScope(tuple(scope_ref(fi.registration_id) for fi in members.values()))
    return _reader_for(reader_scope, members), members, leases


def open_confirmation_store(path: str, verify_record: Any = None) -> Any:
    """Context Runtime's decision store at ``path`` (``confirm.JsonlConfirmationStore``: shared by processes, first decision wins).
    ``verify_record(confirmation) -> bool``: the approvals layer's check of a stored decision; Context Runtime applies an acceptance
    only when it returns True (without it, none applies)."""
    import inspect
    from context_runtime.contracts.confirm import JsonlConfirmationStore
    if "verify_record" in inspect.signature(JsonlConfirmationStore).parameters:
        return JsonlConfirmationStore(path, verify_record=verify_record)
    return JsonlConfirmationStore(path)


def cards(indexer: Any, readable: Sequence[Tuple[Any, str, str]]) -> List[Any]:
    """Context Runtime's confirmation cards of the reader's current snapshot (``confirm.Shown``), decided or not: exactly what a person is
    shown for each confirmable model reading, with Context Runtime's binding. Empty without the confirmation API."""
    reader, _m, _l = _reader_of(indexer, readable)
    snap = reader.resolver.snapshot()
    return [c[0] if isinstance(c, tuple) else c for c in getattr(snap, "confirmable", ()) or ()]


def confirmation_service(indexer: Any, readable: Sequence[Tuple[Any, str, str]], authorise: Any) -> Any:
    """Context Runtime's confirmation API for the reader (``confirm.ConfirmationService``), with the approvals layer's ``authorise``. None
    without a store (nothing can be handed over)."""
    if CONFIRMATION_STORE is None:
        return None
    from context_runtime.contracts.confirm import ConfirmationService
    reader, _m, _l = _reader_of(indexer, readable)
    return ConfirmationService(reader.resolver, CONFIRMATION_STORE, authorise)


def approved_verifier() -> str:
    """The verifier version this installation accepts decisions from (configuration: the Context Runtime it ships). A version with a
    digit is never approved (runtime-contracts' strict free text): "" then, and every decision is withheld."""
    v = verifier_version()
    return "" if has_digit(v) else v


def from_response(response: Any, verifier_version: Optional[str] = None, *, texts: Optional[Dict[Tuple[str, str], str]] = None,
                  passage_ids: Optional[Dict[int, str]] = None, context: Any = None, confirmation_verifier: Any = None) -> "Resolution":
    """THE entry point every surface renders from: a resolution response (``aos.resolution-response/v1``) -> a :class:`Resolution` whose
    verdicts are runtime-contracts ``present()``'s on that response, with the decisions resolved under another verifier than
    ``verifier_version`` (the approved one) withheld. ``context``: the producer's context object when the caller has it; otherwise the
    response's own context is read (and a response whose context cannot be read is withheld as a whole)."""
    from . import decision_adapter
    from runtime_contracts.graph import resolved as RV
    from . import facts_render
    # the approvals layer's check of a person's confirmation: the app's own backend (None: none holds), or one the caller hands in
    # (``confirmation_verifier(confirmation, binding) -> bool``: a qualification harness standing in for the approvals layer)
    backend = facts_render.CONFIRMATIONS
    check = confirmation_verifier if confirmation_verifier is not None else (
        backend.confirmation_verifier() if hasattr(backend, "confirmation_verifier") else None)
    presented = decision_adapter.present(response, verifier_version, check)
    ctx = context
    if ctx is None:
        ctx = _WireContext.of(response)
        if ctx is None:                                        # no readable context at all: nothing of it can be shown
            presented = decision_adapter.Presented("malformed", {}, response if isinstance(response, dict) else None)
    return Resolution(ctx, dict(texts or {}), dict(passage_ids or {}), response, presented, True, confirmation_verifier,
                      verifier_version=verifier_version)


def present_again(resolution: "Resolution", response: Dict[str, Any]) -> Any:
    """The shared consumer checks (runtime-contracts ``present()`` through ``decision_adapter.present``) run again over ``response``,
    under the same approved verifier and approvals check as :func:`from_response` gave ``resolution``'s verdicts."""
    from . import decision_adapter
    from . import facts_render
    backend = facts_render.CONFIRMATIONS
    cv = resolution.confirmation_verifier
    check = cv if cv is not None else (backend.confirmation_verifier() if hasattr(backend, "confirmation_verifier") else None)
    return decision_adapter.present(response, resolution.verifier_version, check)


class _WireContext:
    """A response's context read fact by fact (the granularity rule: one malformed fact withholds that fact, never the others). Only
    what the renderer places and labels with is read here (slots, evidence spans); values and statuses come from the verdicts."""

    def __init__(self, wire: Dict[str, Any], facts: Tuple[Any, ...]) -> None:
        self._wire, self.facts = wire, facts
        self.as_of = str(wire.get("as_of") or "")
        self.snapshot_id = str(wire.get("snapshot_id") or "")

    @classmethod
    def of(cls, response: Any) -> Optional["_WireContext"]:
        from runtime_contracts.graph import resolved as RV
        wire = (response or {}).get("context") if isinstance(response, dict) else None
        if not isinstance(wire, dict) or not isinstance(wire.get("facts"), list):
            return None
        facts = []
        for fw in wire["facts"]:
            try:
                facts.append(RV.ResolvedFact.from_dict(fw))
            except Exception:                                  # noqa: BLE001 - that fact is unreadable: it has no verdict either
                continue
        return cls(wire, tuple(facts))

    def to_dict(self) -> Dict[str, Any]:
        return self._wire

    def fact(self, slot_ref: str) -> Any:
        return next((f for f in self.facts if f.slot.ref == slot_ref), None)


def validate_context(ctx: Any) -> None:
    """The shared runtime-contracts checks of a resolved context, before any consumer renders it: the context is rebuilt from its own wire
    form, which runs every constructor rule of ``ResolvedContext`` / ``ResolvedFact`` again (status, labels, chain, value, membership, scope),
    and, where the runtime-contracts version has it, the required-analysis check (runtime-contracts #55: a missing analysis never reads as
    complete). A failure withholds the answer (``FactsUnavailable``), never renders it."""
    from runtime_contracts.graph import resolved as RV
    try:
        again = RV.ResolvedContext.from_dict(ctx.to_dict())
    except Exception as e:                                     # noqa: BLE001 - the contract refused it
        raise FactsUnavailable("error") from e
    if again.to_dict() != ctx.to_dict():
        raise FactsUnavailable("error")
    try:
        from runtime_contracts.graph import analysis as RA     # runtime-contracts #55 (not released yet)
    except ImportError:
        return
    check = getattr(RA, "require_analysis", None)
    if callable(check):
        for f in ctx.facts:
            try:
                check(f)
            except Exception as e:                             # noqa: BLE001
                raise FactsUnavailable("error") from e


def _path_of(locator: str) -> str:
    """A span locator's document path: what is before ``#`` (a pre-v2 ``<path>#c<start>-<end>`` too)."""
    return locator.split("#", 1)[0]


def evidence_span(ev: Any) -> Optional[Tuple[str, int, int]]:
    """Where an evidence item lies in its document: ``(path, start, end)``. From the item's controlling text (runtime-contracts #55 v2:
    ``EvidenceText`` start/end, the authority) when it has one, its document path being the locator before ``#``; otherwise from a
    pre-v2 locator ``path#cSTART-END``. ``ev``: an ``EvidenceItem`` or a wire/summary dict. None: no position."""
    if isinstance(ev, dict):
        text, locator, ref = ev.get("text"), str((ev.get("span") or {}).get("locator") or ""), str(ev.get("ref") or "")
        start, end = ((text or {}).get("start"), (text or {}).get("end")) if isinstance(text, dict) else (None, None)
    else:
        t = getattr(ev, "text", None)
        locator, ref = str(getattr(getattr(ev, "span", None), "locator", "") or ""), str(getattr(ev, "ref", "") or "")
        start, end = (getattr(t, "start", None), getattr(t, "end", None)) if t is not None else (None, None)
    if isinstance(start, int) and isinstance(end, int) and not isinstance(start, bool):
        path = document_path(ref) or (locator.split("#", 1)[0] if "#" in locator else "")
        return (path, start, end) if path else None
    return span_of(locator)


_ITEM_REF = re.compile(r"^reg:[^/]+/(?P<path>.+)@[0-9a-f]{64}(?:#.*)?$")


def document_path(item_ref: str) -> str:
    """The document path an evidence item's ref names (Context Runtime: ``reg:<registration>/<path>@<content sha256>#...``), or "".
    The v2 span locator is opaque (digit-free), so the path is read from the ref."""
    m = _ITEM_REF.match(str(item_ref or ""))
    return m.group("path") if m else ""


def span_of(locator: str) -> Optional[Tuple[str, int, int]]:
    if "#c" not in locator:
        return None
    path, rng = locator.rsplit("#c", 1)
    try:
        a, b = rng.split("-", 1)
        return path, int(a), int(b)
    except ValueError:
        return None


def _reader_for(reader_scope: Any, members: Dict[str, "FactsIndex"]) -> _Reader:
    """The cached resolver of one reader scope. Its ``sources`` and ``current`` callables read the members given for THIS answer, so
    the linked snapshot is rebuilt only when the set or a member's snapshot changed (Context Runtime decides; ``relinks`` counts)."""
    C = _contracts()[0]
    key = f"{reader_scope.digest}:{id(PROPOSER)}:{id(CONFIRMATION_STORE)}"
    with _READERS_LOCK:
        r = _READERS.get(key)
        if r is None:
            holder: Dict[str, Any] = {}

            def sources(h=holder) -> List[Any]:
                return [fi.registration() for fi in h["members"].values()]

            def current(h=holder) -> Dict[str, str]:
                return {k: fi.snapshot_id() for k, fi in h["members"].items()}
            opts: Dict[str, Any] = {"proposer": PROPOSER} if PROPOSER is not None else {}
            if CONFIRMATION_STORE is not None:
                opts["confirmations"] = CONFIRMATION_STORE
            r = _Reader(C.ReaderScopeResolver(reader_scope, sources, current, **opts))
            r.members = holder
            _READERS[key] = r
        _READERS.move_to_end(key)
        while len(_READERS) > MAX_READERS:
            _READERS.popitem(last=False)
        r.members["members"] = dict(members)
        return r


def reader_registrations_for_person(authority: Any, session: Any, project_id: str) -> List[Tuple[Any, str, str, str]]:
    """The person's reader scope: their own live registrations of the project, now."""
    return [(session, project_id, str(p["source_id"]), str(p.get("name", ""))) for p in authority.live_projections_for(session, project_id)]


def reader_registrations_for_agent(authority: Any, project_id: str, agent_id: str) -> List[Tuple[Any, str, str, str]]:
    """An agent's reader scope: the live registrations the person authorized for this agent, now (none by default)."""
    return [(sess, project_id, str(p["source_id"]), str(p.get("name", ""))) for sess, p in authority.agent_registrations(project_id, agent_id)]
