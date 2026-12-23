"""A local full-text index for ONE registered source: SQLite FTS5 with bm25 ranking, or a pure-Python BM25 when this SQLite has no FTS5.

Implements the ``RagStore`` protocol of ``agentic_os/sources_rag.py`` (``index(path)`` / ``search(query, k)``) so it plugs into
``RagIndexer(rag_factory=fts_factory)``. Security and bounds:

* The files are untrusted. Nothing here touches the network or loads an extension (no DuckDB FTS, which downloads one); PDF and DOCX
  go through ``extract_isolated`` (a child process), plain text through the in-process extractor, symlinks are never followed.
* Default-deny exclusions (secrets, keys, VCS and dependency folders, databases) are reported as skipped ``excluded``, never read.
* Per-source limits: files, total extracted characters and a wall-clock budget; whatever is left over is reported ``limit_exceeded``. So is
  every PDF or DOCX after ``max_child_kills`` (3) extraction children have been killed for time or memory in one run: a folder of hostile files
  costs a few timeouts, not one per file.
* Process-wide, on top of that per-run budget (extraction_guard.py, which every registration shares): at most 2 extraction children at a
  time, a rolling ledger of kills across all registrations (6 in 10 minutes) after which no PDF or DOCX is extracted, and a file that
  killed a child is not run again until it changes. A second request for the same index with the same files, while one is running or
  queued, joins that run and gets its report (``joined_running_pass``); it never does the work twice.
* The user's query is data: it is reduced to quoted word tokens, so FTS operators, quotes, ``*``, ``NEAR`` and parentheses cannot change
  what is asked or raise an error.
* The database holds extracted text, so it lives where the owner puts it (the desktop uses a private temporary directory) and ``drop()``
  deletes every file of it.
* Contract facts (agentic_os/knowledge/facts.py): in the same indexing pass, before the passages are committed, every document read is
  handed to Context Runtime's ``ContractIndexer`` for this registration's graph scope (a directory next to the database). If that fails,
  the passages are rolled back too: a folder is indexed with its facts or not at all. ``drop()`` drops the scope with the passages.
"""
from __future__ import annotations

import copy
import fnmatch
import hashlib
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .chunk import chunk_spans, line_range
from .extract import ExtractResult, Limits, TEXT_EXTS, extract_text, skipped
from .extraction_guard import default_child_timeout
from .isolated import DEFAULT_MAX_KILLS, KillBudget, extract_isolated
from . import scan_pages

ISOLATED_EXTS = frozenset({".pdf", ".docx"})
SUPPORTED_EXTS = TEXT_EXTS | ISOLATED_EXTS | {".doc"}          # .doc is listed so it is reported as legacy_doc_unsupported
EXCLUDED_NAMES = (".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", ".DS_Store", "*.sqlite", "*.db")
EXCLUDED_DIRS = frozenset({".git", "node_modules", "__pycache__"})
MAX_PAGES_LISTED = 50
MAX_SKIPPED_LISTED = 500                                         # the list is bounded; the counts are not
STOPWORDS = frozenset("a an and are as at be by for from has have in is it its of on or that the this to was were will with not "
                      "you your we our i my me do does did can could should would".split())
_TOKEN = re.compile(r"[^\W_]+", re.UNICODE)


@dataclass(frozen=True)
class StoreLimits:
    max_files: int = 5000
    max_total_chars: int = 20_000_000
    budget_seconds: float = 120.0
    child_timeout_seconds: float = field(default_factory=default_child_timeout)   # the wall clock of ONE extraction child (a PDF or DOCX): 20 s, or AOS_EXTRACT_TIMEOUT_SECONDS
    max_child_kills: int = DEFAULT_MAX_KILLS    # children killed (time or memory) in one indexing run before the remaining PDF and DOCX files are skipped; 0 = no budget


def fts5_available() -> bool:
    try:
        c = sqlite3.connect(":memory:")
        try:
            c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            c.execute("SELECT bm25(t) FROM t WHERE t MATCH 'a'")
            return True
        finally:
            c.close()
    except sqlite3.Error:
        return False


def _fold(s: str) -> str:
    """Case- and diacritic-folding, like FTS5's ``unicode61 remove_diacritics`` (so both engines tokenise alike)."""
    return "".join(c for c in unicodedata.normalize("NFKD", s.casefold()) if not unicodedata.combining(c))


def tokenize(text: str) -> List[str]:
    return _TOKEN.findall(_fold(text))


def query_terms(query: str, max_terms: int = 32) -> List[str]:
    """The searchable words of a user query: alphanumeric runs of 2+ characters that are not stopwords, de-duplicated, in order."""
    out: List[str] = []
    for t in tokenize(query or ""):
        if len(t) >= 2 and t not in STOPWORDS and t not in out:
            out.append(t)
    return out[:max_terms]


class _Skips:
    """The skipped files: a bounded list for display and exact counts per reason."""

    def __init__(self) -> None:
        self.items: List[Dict[str, str]] = []
        self.counts: Counter = Counter()

    def add(self, file: str, reason: str, n: int = 1, detail: str = "") -> None:
        self.counts[reason] += n
        if len(self.items) < MAX_SKIPPED_LISTED:
            item = {"file": file, "reason": reason}
            if detail:                                          # why a limit_exceeded was not an ordinary limit: see extraction_guard.DETAILS
                item["detail"] = detail
            self.items.append(item)


def _excluded(rel: str) -> bool:
    parts = rel.replace("\\", "/").split("/")
    if any(p in EXCLUDED_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return any(fnmatch.fnmatchcase(name.lower(), pat.lower()) for pat in EXCLUDED_NAMES)


class _Flight:
    """One indexing pass that is running or waiting for its turn; identical requests join it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.report: Optional[Dict[str, Any]] = None


class FtsStore:
    """See the module docstring. ``engine`` is ``"fts5"`` or ``"python-bm25"``; pass ``engine="python-bm25"`` to force the fallback."""

    #: Skip reasons for files the person did not ask to be read (they are not documents of the folder); any OTHER skipped file may be
    #: an amendment that was not read, so the registration's contract facts are then unavailable (every fact incomplete).
    QUIET_SKIPS = frozenset({"unsupported_type", "excluded", "symlink"})

    def __init__(self, db_path: str, *, limits: Optional[StoreLimits] = None, extract_limits: Limits = Limits(),
                 engine: Optional[str] = None, clock: Callable[[], float] = time.monotonic, facts: bool = False):
        self.db_path, self.limits, self.extract_limits, self._clock = db_path, limits or StoreLimits(), extract_limits, clock
        self.engine = engine or ("fts5" if fts5_available() else "python-bm25")
        if self.engine not in ("fts5", "python-bm25"):
            raise ValueError("unknown engine")
        self._lock = threading.RLock()
        self._flights: Dict[str, _Flight] = {}
        self._flights_lock = threading.Lock()
        self._dropped = False
        self._inv: Optional[Dict[str, Dict[int, int]]] = None      # python-bm25: term -> {chunk id: term frequency}
        self._len: Dict[int, int] = {}
        os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
        self._db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=DELETE")
        self._db.execute("PRAGMA synchronous=OFF")                  # the index is rebuildable and session-scoped
        self._create()
        self.facts: Any = None                                       # the registration's contract facts (facts.FactsIndex), when requested
        self.facts_error = ""
        # what the last pass read, to notice a document changed on disk before answering (``ensure_fresh``)
        self._last_pass: Optional[Tuple[str, List[str]]] = None
        self._fingerprints: Dict[str, Tuple[str, int, int, str]] = {}       # rel -> (abs path, mtime_ns, size, sha256 of the bytes)
        self._unread_stats: Dict[str, Tuple[str, Optional[Tuple[int, int]]]] = {}   # rel -> (abs path, (mtime_ns, size) or None): files not read
        self._reindexing = threading.Event()
        if facts:
            from .facts import FactsIndex, FactsUnavailable
            base = os.path.splitext(os.path.basename(db_path))[0]
            try:
                self.facts = FactsIndex(base, os.path.abspath(db_path) + ".facts", text_of=self.document_text, fresh=self.ensure_fresh)
            except FactsUnavailable as e:                            # not installed (Python 3.11): readers fail closed on it
                self.facts_error = e.reason

    # ── schema ─────────────────────────────────────────────────────────────────────────────────────────────
    def _create(self) -> None:
        self._db.executescript(
            "CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, filename TEXT, path TEXT, idx INTEGER, page INTEGER,"
            " line_start INTEGER, line_end INTEGER, text TEXT, char_start INTEGER, char_end INTEGER);"
            "CREATE TABLE IF NOT EXISTS documents(path TEXT PRIMARY KEY, text TEXT);")
        if self.engine == "fts5":
            self._db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text, content='chunks', content_rowid='id',"
                             " tokenize='unicode61 remove_diacritics 2')")

    def _reset(self) -> None:
        self._db.execute("DELETE FROM chunks")
        self._db.execute("DELETE FROM documents")
        if self.engine == "fts5":
            self._db.execute("INSERT INTO fts(fts) VALUES('delete-all')")
        self._inv, self._len = None, {}

    def _live(self) -> None:
        if self._dropped:
            raise PermissionError("this index was dropped")

    # ── indexing ───────────────────────────────────────────────────────────────────────────────────────────
    def index(self, path: str) -> Dict[str, Any]:
        """Index a file or a folder (walked without following symlinks). Replaces what the store held. Returns files, chunks and the skipped list."""
        path = os.path.abspath(path)
        if os.path.islink(path):
            skips = _Skips()
            skips.add(os.path.basename(path), "symlink")
            return self._report(0, 0, skips)
        if os.path.isfile(path):
            return self.index_files(os.path.dirname(path), [path])
        files: List[str] = []
        skips = _Skips()
        seen_limit = self.limits.max_files * 4 + 1000                 # a walk is bounded too; the rest is counted, not listed
        def denied(e: OSError) -> None:                              # a folder this process may not list is counted, never silently empty
            skips.add((os.path.relpath(e.filename, path) if getattr(e, "filename", None) else ".") + "/", "unreadable")
        for dirpath, dirs, names in os.walk(path, followlinks=False, onerror=denied):
            dirs.sort()
            for d in list(dirs):
                full = os.path.join(dirpath, d)
                rel = os.path.relpath(full, path)
                if os.path.islink(full):
                    dirs.remove(d)
                    skips.add(rel + "/", "symlink")
                elif d in EXCLUDED_DIRS:
                    dirs.remove(d)
                    skips.add(rel + "/", "excluded")
            names = sorted(names)
            room = max(seen_limit - len(files), 0)
            files.extend(os.path.join(dirpath, n) for n in names[:room])
            if len(names) > room:
                skips.add(os.path.relpath(dirpath, path) + "/ (more files)", "limit_exceeded", len(names) - room)
        return self.index_files(path, files, skipped_before=skips)

    def index_files(self, root: str, paths: Sequence[str], skipped_before: Optional[_Skips] = None) -> Dict[str, Any]:
        """Index exactly these files (relative names are taken against ``root``). Used by ``RagIndexer`` so the source's grant, not the
        folder's whole content, decides what is indexed.

        One pass per index at a time: a request identical to one that is running or queued (same root, same files, nothing skipped
        before) joins it and receives a copy of its report with ``joined_running_pass: true``; the files are not read twice. A request
        for different files waits its turn."""
        root = os.path.abspath(root)
        paths = list(paths)
        sig = ""
        if skipped_before is None:
            h = hashlib.sha256(root.encode("utf-8", "replace"))
            for p in paths:
                h.update(b"\0" + os.path.abspath(p).encode("utf-8", "replace"))
            sig = h.hexdigest()
        while True:
            flight, leader = _Flight(), True
            if sig:
                with self._flights_lock:
                    running = self._flights.get(sig)
                    if running is not None:
                        flight, leader = running, False
                    else:
                        self._flights[sig] = flight
            if leader:
                try:
                    flight.report = self._index_files(root, paths, skipped_before)
                    return flight.report
                finally:
                    if sig:
                        with self._flights_lock:
                            self._flights.pop(sig, None)
                    flight.done.set()
            flight.done.wait()
            if flight.report is not None:                       # the leader failed otherwise (dropped, an error): this request tries for itself
                out = copy.deepcopy(flight.report)
                out["joined_running_pass"] = True
                return out

    def _index_files(self, root: str, paths: Sequence[str], skipped_before: Optional[_Skips] = None) -> Dict[str, Any]:
        skips = skipped_before or _Skips()
        start, files, chunks, chars = self._clock(), 0, 0, 0
        budget = KillBudget(self.limits.max_child_kills)
        scan, scan_why = scan_pages.configured()                     # the optional document worker for scanned PDF pages: off unless set up
        partial: List[Dict[str, Any]] = []                           # PDFs read except for some pages (scanned pages nothing read)
        pages_by_worker = 0
        worker_status: Counter = Counter()
        read: List[Tuple[str, str]] = []                             # (path, text) of every document indexed: the contract facts' input
        fingerprints: Dict[str, Tuple[str, int, int, str]] = {}
        with self._lock:
            self._live()
            self._reset()
            self._db.execute("BEGIN")
            try:
                for n, full in enumerate(paths):
                    rel = os.path.relpath(os.path.abspath(full), root).replace(os.sep, "/")
                    if rel.startswith("../") or rel == "..":
                        skips.add(os.path.basename(full), "excluded")
                        continue
                    if _excluded(rel):
                        skips.add(rel, "excluded")
                        continue
                    if files >= self.limits.max_files or chars >= self.limits.max_total_chars or self._clock() - start > self.limits.budget_seconds:
                        skips.add(rel, "limit_exceeded")
                        continue
                    ext = os.path.splitext(rel)[1].lower()
                    if ext not in SUPPORTED_EXTS:
                        skips.add(rel, "unsupported_type")
                        continue
                    refused_before = budget.refused
                    res = self._extract(full, ext, budget, scan) if scan is not None else self._extract(full, ext, budget)
                    if res.scan_status:
                        worker_status[res.scan_status] += 1
                    if not res.ok:
                        skips.add(rel, res.reason, detail=budget.last_detail if budget.refused > refused_before else "")
                        continue
                    if chars + len(res.text) > self.limits.max_total_chars:
                        skips.add(rel, "limit_exceeded")
                        continue
                    files, chunks, chars = files + 1, chunks + self._add(rel, ext, res), chars + len(res.text)
                    read.append((rel, res.text))
                    fingerprints[rel] = _fingerprint(full)
                    pages_by_worker += len(res.scanned_pages)
                    if res.unread_pages:                             # read, but not all of it: never presented as the whole document
                        partial.append({"file": rel, "unread_pages": res.unread_pages[:MAX_PAGES_LISTED], "unread_page_count": len(res.unread_pages)})
                if self.facts is not None:                           # same pass, before the passages are committed
                    why = {i["file"]: i.get("reason", "") for i in skips.items if i.get("reason") not in self.QUIET_SKIPS}
                    for p in partial:                                # a file with pages unread: its figures may be on them
                        why[p["file"]] = "pages_unread"
                    unread = sorted(why)
                    if sum(n for r, n in skips.counts.items() if r not in self.QUIET_SKIPS) + len(partial) > len(unread):
                        unread.append("(more files)")
                    self.facts.index(read, unread, why)
                self._db.execute("COMMIT")
                self._last_pass, self._fingerprints = (root, [os.path.abspath(x) for x in paths]), fingerprints
                # a file that was not read is watched too: fixing or removing it re-reads the folder (the advice the answer gives)
                self._unread_stats = {i["file"]: (os.path.join(root, *i["file"].split("/")), _stat_of(os.path.join(root, *i["file"].split("/"))))
                                      for i in skips.items if i.get("reason") not in self.QUIET_SKIPS}
            except BaseException:
                self._db.execute("ROLLBACK")
                self._reset()
                if self.facts is not None:
                    self.facts.invalidate()                          # no passages: the facts of an earlier pass are not served either
                raise
            self._inv = None
        out = self._report(files, chunks, skips, budget)
        if partial:                                                  # only when it happened: the report of an ordinary run is unchanged
            out["partially_read"] = partial[:MAX_SKIPPED_LISTED]
            out["partially_read_total"] = len(partial)
        if scan is not None or scan_why:
            out["document_worker"] = {"configured": scan is not None, "problem": scan_why, "pages_read": pages_by_worker,
                                      "outcomes": dict(worker_status)}
        return out

    def _extract(self, full: str, ext: str, budget: Optional[KillBudget] = None, scan: Any = None) -> ExtractResult:
        if ext in ISOLATED_EXTS:
            if scan is not None and ext == ".pdf":
                return extract_isolated(full, self.extract_limits, self.limits.child_timeout_seconds, budget=budget, scan=scan)
            return extract_isolated(full, self.extract_limits, self.limits.child_timeout_seconds, budget=budget)
        return extract_text(full, self.extract_limits)

    def _add(self, rel: str, ext: str, res: ExtractResult) -> int:
        """Chunk the text and store the chunks. A PDF is chunked page by page, so a chunk never straddles two pages and its ``page`` is exact."""
        filename = rel.rsplit("/", 1)[-1]
        if ext == ".pdf" and res.locator:
            bounds = [o for o, _p in res.locator] + [len(res.text)]
            segments = [(res.text[bounds[i]:bounds[i + 1]], res.locator[i][1], bounds[i]) for i in range(len(res.locator))]
        else:
            segments = [(res.text, None, 0)]
        self._db.execute("INSERT OR REPLACE INTO documents(path, text) VALUES(?, ?)", (rel, res.text))
        n = 0
        for seg, page, base in segments:
            for c in chunk_spans(seg):
                line_start = line_end = None
                if ext in TEXT_EXTS:
                    line_start, line_end = line_range(seg, c.start, c.end)
                cur = self._db.execute("INSERT INTO chunks(filename, path, idx, page, line_start, line_end, text, char_start, char_end) VALUES(?,?,?,?,?,?,?,?,?)",
                                       (filename, rel, n, page, line_start, line_end, c.text, base + c.start, base + c.end))
                if self.engine == "fts5":
                    self._db.execute("INSERT INTO fts(rowid, text) VALUES(?, ?)", (cur.lastrowid, c.text))
                n += 1
        return n

    @staticmethod
    def _report(files: int, chunks: int, skips: "_Skips", budget: Optional[KillBudget] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {"files": files, "chunks": chunks, "skipped": list(skips.items), "skipped_total": sum(skips.counts.values()),
                               "skipped_by_reason": dict(skips.counts)}
        if budget is not None and (budget.kills or budget.refused):   # only when a child was killed or refused: the report of an ordinary run is unchanged
            out["extraction_children_killed"] = budget.kills                # killed in THIS run
            out["skipped_after_kill_budget"] = budget.refused               # PDF/DOCX files not run because of a kill budget (any of the four below)
            out["skipped_by_detail"] = dict(budget.details)                 # run_kill_budget | process_kill_budget | known_killer | busy
        return out

    # ── search ─────────────────────────────────────────────────────────────────────────────────────────────
    def search(self, query: str, k: int = 8) -> List[Dict[str, Any]]:
        """Top ``k`` passages, best first. ``score`` is higher-is-better. No searchable word in the query -> ``[]``."""
        terms = query_terms(query)
        k = max(0, min(int(k), 100))
        if not terms or not k:
            return []
        with self._lock:
            self._live()
            return self._search_fts(terms, k) if self.engine == "fts5" else self._search_py(terms, k)

    _COLS = "c.filename, c.path, c.idx, c.page, c.line_start, c.line_end, c.text, c.char_start, c.char_end"
    _NCOLS = 9

    def _hit(self, row: Sequence[Any], score: float) -> Dict[str, Any]:
        filename, path, idx, page, ls, le, text, cs, ce = row
        # how many sections the whole file was cut into: an answer built from some of them can say how much of the file it saw
        n = self._db.execute("SELECT COUNT(*) FROM chunks WHERE path = ?", (path,)).fetchone()[0]
        return {"filename": filename, "path": path, "text": text, "score": float(score), "page": page, "line_start": ls, "line_end": le,
                "chunk_index": idx, "file_chunks": int(n), "char_start": cs, "char_end": ce}

    def _search_fts(self, terms: List[str], k: int) -> List[Dict[str, Any]]:
        match = " OR ".join('"' + t + '"' for t in terms)          # tokens are [alphanumeric]+ only: no quote can occur inside
        try:
            rows = self._db.execute(
                f"SELECT {self._COLS}, bm25(fts) AS s FROM fts JOIN chunks c ON c.id = fts.rowid WHERE fts MATCH ? ORDER BY s, c.id LIMIT ?",
                (match, k)).fetchall()
        except sqlite3.Error:
            return []
        return [self._hit(r[:self._NCOLS], -r[self._NCOLS]) for r in rows]

    def _build_inverted(self) -> None:
        inv: Dict[str, Dict[int, int]] = {}
        lens: Dict[int, int] = {}
        for cid, text in self._db.execute("SELECT id, text FROM chunks"):
            toks = tokenize(text)
            lens[cid] = len(toks)
            for t, n in Counter(toks).items():
                inv.setdefault(t, {})[cid] = n
        self._inv, self._len = inv, lens

    def _search_py(self, terms: List[str], k: int, k1: float = 1.2, b: float = 0.75) -> List[Dict[str, Any]]:
        if self._inv is None:
            self._build_inverted()
        inv, lens = self._inv or {}, self._len
        n_docs = len(lens)
        if not n_docs:
            return []
        avg = (sum(lens.values()) / n_docs) or 1.0
        scores: Dict[int, float] = {}
        for t in terms:
            post = inv.get(t)
            if not post:
                continue
            idf = math.log(1 + (n_docs - len(post) + 0.5) / (len(post) + 0.5))
            for cid, tf in post.items():
                scores[cid] = scores.get(cid, 0.0) + idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * lens[cid] / avg))
        top = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:k]
        out = []
        for cid, sc in top:
            row = self._db.execute(f"SELECT {self._COLS} FROM chunks c WHERE c.id = ?", (cid,)).fetchone()
            if row:
                out.append(self._hit(row, sc))
        return out

    def changed_documents(self) -> List[str]:
        """The documents of the last pass that changed on disk since (size or time first; the content hash decides), or vanished."""
        out = []
        for rel, (full, mtime, size, sha) in list(self._fingerprints.items()):
            try:
                st = os.stat(full)
            except OSError:
                out.append(rel)
                continue
            if (st.st_mtime_ns, st.st_size) != (mtime, size) and _fingerprint(full)[3] != sha:
                out.append(rel)
        for rel, (full, seen) in list(self._unread_stats.items()):     # a file that was not read: fixed (changed) or removed
            if _stat_of(full) != seen:
                out.append(rel)
        return out

    def ensure_fresh(self) -> bool:
        """Before an answer: True when every document is as it was indexed. When one changed (or a re-index is running), the registration's
        facts are made unavailable (``not_processed``) and the changed folder is re-indexed in the background through the same pass (the
        Context Runtime indexer re-reads changed documents only); False until it has finished."""
        if self._reindexing.is_set():
            return False
        changed = self.changed_documents()
        if not changed or self._last_pass is None:
            return True
        if self.facts is not None:
            self.facts.invalidate("not_processed: " + ", ".join(sorted(changed))[:200])
        root, paths = self._last_pass
        self._reindexing.set()

        def run() -> None:
            try:
                self.index_files(root, [p for p in paths if os.path.exists(p)])
            except Exception:                                    # noqa: BLE001 - the facts stay unavailable; the next question retries
                pass
            finally:
                self._reindexing.clear()
        threading.Thread(target=run, name="knowledge-reindex", daemon=True).start()
        return False

    def document_text(self, path: str) -> Optional[str]:
        """The text of one indexed document exactly as it was indexed (for quoting a clause the contract facts name), or None."""
        with self._lock:
            if self._dropped:
                return None
            row = self._db.execute("SELECT text FROM documents WHERE path = ?", (path,)).fetchone()
            return row[0] if row else None

    # ── lifecycle ──────────────────────────────────────────────────────────────────────────────────────────
    def close(self) -> None:
        with self._lock:
            try:
                self._db.close()
            except sqlite3.Error:
                pass

    def drop(self) -> None:
        """Close the database and delete its file and any journal files. The store is unusable afterwards."""
        with self._lock:
            self._dropped = True
            self._inv, self._len = None, {}
            facts, self.facts = self.facts, None
            if facts is not None:
                try:
                    facts.revoke()                                   # the registration's graph scope goes with its passages
                except Exception:                                    # noqa: BLE001 - the directory removal in revoke is the backstop
                    shutil.rmtree(os.path.abspath(self.db_path) + ".facts", ignore_errors=True)
            self.close()
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    os.remove(self.db_path + suffix)
                except FileNotFoundError:
                    pass


def _stat_of(full: str) -> Optional[Tuple[int, int]]:
    try:
        st = os.stat(full)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _fingerprint(full: str) -> Tuple[str, int, int, str]:
    st = os.stat(full)
    h = hashlib.sha256()
    with open(full, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return (full, st.st_mtime_ns, st.st_size, h.hexdigest())


def fts_factory(db_path: str) -> FtsStore:
    """``RagIndexer(rag_factory=fts_factory)``: a passage index with the registration's contract facts."""
    return FtsStore(db_path, facts=True)
