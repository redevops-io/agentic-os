"""Bounded text extraction from a file the person registered.

The file is UNTRUSTED input. This module never opens a network connection, never resolves an external entity or relationship, never
executes anything inside a document, never follows a symlink and refuses (with a stable reason, never an exception) anything
larger than its limits. PDF and DOCX parsing is the part with the largest attack surface; the caller runs it through
``isolated.extract_isolated`` (a child process with a time limit), this module is what runs in that child.

Supported: plain text types (UTF-8, UTF-8 with BOM, UTF-16 with BOM, else Latin-1), ``.pdf`` (text layer only, via the optional
``pypdf``: no OCR) and ``.docx`` (``zipfile`` + the expat parser: paragraphs, table cells, headers, footers, footnotes).
"""
from __future__ import annotations

import io
import os
import stat
import zipfile
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional
from xml.parsers import expat

SKIP_REASONS = ("too_large", "binary", "unsupported_type", "legacy_doc_unsupported", "no_text_layer", "encrypted", "malformed",
                "pdf_unavailable", "limit_exceeded", "unreadable", "symlink", "excluded")

TEXT_EXTS = frozenset({".md", ".markdown", ".txt", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".log", ".py", ".js", ".ts",
                       ".html", ".xml", ".toml", ".ini"})
MIB = 1024 * 1024


@dataclass(frozen=True)
class Limits:
    max_file_bytes: int = 20 * MIB
    max_text_chars: int = 2_000_000
    max_pdf_pages: int = 500
    docx_max_uncompressed_bytes: int = 50 * MIB
    docx_max_entries: int = 2000
    docx_max_ratio: int = 200               # compressed : uncompressed, per entry (entries under 256 KiB are covered by the total instead)
    docx_max_part_bytes: int = 20 * MIB
    max_child_memory_bytes: int = 1024 * MIB    # the extraction child is killed above this (isolated.py, child_memory.py); skipped as limit_exceeded

    def to_dict(self) -> Dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Any) -> "Limits":
        base = cls()
        if not isinstance(d, dict):
            return base
        kw = {k: v for k, v in d.items() if k in base.__dataclass_fields__ and isinstance(v, int) and not isinstance(v, bool) and v > 0}
        return cls(**kw)


@dataclass
class ExtractResult:
    status: str                              # "ok" | "skipped"
    reason: str = ""                         # one of SKIP_REASONS when skipped
    text: str = ""
    locator: List[List[int]] = field(default_factory=list)   # PDF: [[text offset where a page starts, page number], ...]; empty otherwise
    unread_pages: List[int] = field(default_factory=list)    # PDF: pages with no text that were not read (scanned), 1-based
    scanned_pages: List[int] = field(default_factory=list)   # PDF: pages read by the optional document worker (scan_pages.py), 1-based
    scan_parser: str = ""                                     # the worker's parser identity, when it read a page
    scan_status: str = ""                                     # the worker's outcome when it was asked ("ok", or why pages stayed unread)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "text": self.text, "locator": self.locator, "unread_pages": self.unread_pages,
                "scanned_pages": self.scanned_pages, "scan_parser": self.scan_parser, "scan_status": self.scan_status}


def skipped(reason: str) -> ExtractResult:
    return ExtractResult("skipped", reason)


class _Skip(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def extract_text(path: str, limits: Limits = Limits(), scan: Any = None) -> ExtractResult:
    """Extract the text of one file, or say why not. Never raises for a bad file. ``scan``: an optional ``scan_pages.ScanWorker``
    that reads the pages of a PDF that have no text layer."""
    try:
        return _extract(path, limits, scan)
    except _Skip as s:
        return skipped(s.reason)
    except (OSError, ValueError):
        return skipped("unreadable")
    except MemoryError:                                        # the memory limit of the child (RLIMIT_AS, or the Windows Job Object) was met: say so
        return skipped("limit_exceeded")
    except Exception:                                          # noqa: BLE001 - a parser bug on hostile input is a skipped file, not a crash
        return skipped("malformed")


def _open_regular(path: str, limits: Limits) -> io.BufferedReader:
    """Open ``path`` for binary reading only if it is a regular file that is not a symlink (checked before AND after opening)."""
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise _Skip("symlink")
    if not stat.S_ISREG(st.st_mode):
        raise _Skip("unreadable")
    if st.st_size > limits.max_file_bytes:
        raise _Skip("too_large")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        st2 = os.fstat(fd)
        if not stat.S_ISREG(st2.st_mode) or (st2.st_ino, st2.st_dev) != (st.st_ino, st.st_dev) and os.name != "nt":
            raise _Skip("symlink")
        if st2.st_size > limits.max_file_bytes:
            raise _Skip("too_large")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _extract(path: str, limits: Limits, scan: Any = None) -> ExtractResult:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".doc":
        st = os.lstat(path)
        return skipped("symlink" if stat.S_ISLNK(st.st_mode) else "legacy_doc_unsupported")
    if ext not in TEXT_EXTS and ext not in (".pdf", ".docx"):
        return skipped("unsupported_type")
    with _open_regular(path, limits) as f:
        if ext == ".pdf":
            return _pdf(f, limits, scan)
        if ext == ".docx":
            return _docx(f, limits)
        data = f.read(limits.max_file_bytes + 1)
    if len(data) > limits.max_file_bytes:
        raise _Skip("too_large")
    return _plain(data, limits)


def _finish(text: str, limits: Limits, locator: Optional[List[List[int]]] = None) -> ExtractResult:
    text = text.encode("utf-8", "replace").decode("utf-8")      # no lone surrogate may reach a database or a JSON line
    if len(text) > limits.max_text_chars:
        return skipped("limit_exceeded")
    return ExtractResult("ok", "", text, locator or [])


# ── plain text ───────────────────────────────────────────────────────────────────────────────────────────
def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            raise _Skip("malformed") from None
    if b"\x00" in data:
        raise _Skip("binary")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _plain(data: bytes, limits: Limits) -> ExtractResult:
    text = _decode(data)
    if "\x00" in text:
        raise _Skip("binary")
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    return _finish(text, limits)


# ── PDF ──────────────────────────────────────────────────────────────────────────────────────────────────
def _pdf(f: Any, limits: Limits, scan: Any = None) -> ExtractResult:
    """Every page with a text layer, in order, each at its page number. A page without one is unread: with ``scan`` set, it is sent to
    the document worker on its own (scan_pages.read_pages) and its text kept at its page; otherwise, or when the worker does not read
    it, it is listed in ``unread_pages``. A document with no page read is skipped as ``no_text_layer``, as before."""
    try:
        import pypdf                                           # optional dependency: absent -> a reported skip, not a crash
    except ImportError:
        return skipped("pdf_unavailable")
    try:
        reader = pypdf.PdfReader(f, strict=False)
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):                       # a PDF that opens without a password for anyone opens here
                    return skipped("encrypted")
            except Exception:                                  # noqa: BLE001 - e.g. a missing crypto backend: cannot read it either
                return skipped("encrypted")
        n = len(reader.pages)
        if n > limits.max_pdf_pages:
            return skipped("limit_exceeded")
        pages: Dict[int, str] = {}
        unread: List[int] = []
        size = 0
        for i in range(n):
            page_text = (reader.pages[i].extract_text() or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if not page_text:
                unread.append(i + 1)
                continue
            pages[i + 1] = page_text
            size += len(page_text) + 2
            if size > limits.max_text_chars:
                return skipped("limit_exceeded")
        scanned: List[int] = []
        parser = status = ""
        if unread and scan is not None:
            from .scan_pages import read_pages
            got, parser, status = read_pages(reader, unread, scan)
            for page, page_text in got.items():
                pages[page] = page_text
                size += len(page_text) + 2
            if size > limits.max_text_chars:
                return skipped("limit_exceeded")
            scanned = sorted(got)
            unread = [p for p in unread if p not in got]
        parts: List[str] = []
        locator: List[List[int]] = []
        offset = 0
        for page in sorted(pages):
            locator.append([offset, page])
            parts.append(pages[page])
            offset += len(pages[page]) + 2
    except _Skip:
        raise
    except MemoryError:                                        # the child's memory limit: a limit, not a malformed file
        return skipped("limit_exceeded")
    except Exception:                                          # noqa: BLE001 - pypdf raises many types (and RecursionError) on hostile input
        return skipped("malformed")
    if not parts:
        out = skipped("no_text_layer")
        out.unread_pages, out.scan_status = unread, status
        return out
    res = _finish("\n\n".join(parts), limits, locator)
    if res.ok:
        res.unread_pages, res.scanned_pages, res.scan_parser, res.scan_status = unread, scanned, parser, status
    return res


# ── DOCX ─────────────────────────────────────────────────────────────────────────────────────────────────
class _Forbidden(Exception):
    """A DOCTYPE or an entity declaration: nothing in a legitimate word-processing part needs one, and they are how XML bombs and XXE work."""


def _local(name: str) -> str:
    return name.rsplit(" ", 1)[-1]


class _WordText:
    """Collects the text of one WordprocessingML part in reading order: body paragraphs and tables as blocks (a table is one block, a row per
    line, cells joined by `` | ``). Text is read only from ``w:t``; the alternate-content fallback copy of a drawing is skipped."""

    def __init__(self, max_chars: int):
        self.blocks: List[str] = []
        self.max_chars, self.chars = max_chars, 0
        self._par: List[str] = []
        self._in_t = False
        self._fallback = 0
        self._tables: List[List[Any]] = []          # per open table: [rows, row cells, cell paragraphs or None]

    def start(self, name: str, attrs: Any) -> None:
        n = _local(name)
        if n == "Fallback":
            self._fallback += 1
        elif self._fallback:
            return
        elif n == "t":
            self._in_t = True
        elif n == "tab":
            self._par.append("\t")
        elif n in ("br", "cr"):
            self._par.append("\n")
        elif n == "tbl":
            self._tables.append([[], [], None])
        elif n == "tc" and self._tables:
            self._tables[-1][2] = []

    def chars_(self, data: str) -> None:
        if self._in_t and not self._fallback:
            self._par.append(data)
            self.chars += len(data)
            if self.chars > self.max_chars:
                raise _Skip("limit_exceeded")

    def end(self, name: str) -> None:
        n = _local(name)
        if n == "Fallback":
            self._fallback -= 1
        elif self._fallback:
            return
        elif n == "t":
            self._in_t = False
        elif n == "p":
            text, self._par = "".join(self._par).strip(), []
            if text:
                (self._tables[-1][2] if self._tables and self._tables[-1][2] is not None else self.blocks).append(text)
        elif n == "tc" and self._tables:
            t = self._tables[-1]
            t[1].append(" ".join(t[2] or []))
            t[2] = None
        elif n == "tr" and self._tables:
            t = self._tables[-1]
            if any(c for c in t[1]):
                t[0].append(" | ".join(t[1]))
            t[1] = []
        elif n == "tbl" and self._tables:
            rows = self._tables.pop()[0]
            if rows:
                text = "\n".join(rows)
                outer = self._tables[-1][2] if self._tables else None
                (outer if outer is not None else self.blocks).append(text)


def _forbid(*_a: Any) -> None:
    raise _Forbidden()


def _word_blocks(xml: bytes, max_chars: int) -> List[str]:
    """Parse one part with expat directly. A DOCTYPE or any entity declaration aborts the parse before an entity can exist, and no external
    entity or DTD is ever fetched (expat does not do so unless a handler asks it to; none is installed)."""
    sink = _WordText(max_chars)
    p = expat.ParserCreate(namespace_separator=" ")
    p.buffer_text = True
    p.StartDoctypeDeclHandler = _forbid
    p.EntityDeclHandler = _forbid
    p.StartElementHandler = sink.start
    p.EndElementHandler = sink.end
    p.CharacterDataHandler = sink.chars_
    p.Parse(xml, True)
    return sink.blocks


def _part_names(zf: zipfile.ZipFile) -> List[str]:
    names = [i.filename for i in zf.infolist()]
    def pick(prefix: str) -> List[str]:
        return sorted(n for n in names if n.startswith(f"word/{prefix}") and n.endswith(".xml") and "/" not in n[5:])
    return pick("header") + ["word/document.xml"] + pick("footnotes") + pick("endnotes") + pick("footer")


def _docx(f: Any, limits: Limits) -> ExtractResult:
    try:
        zf = zipfile.ZipFile(f)
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        return skipped("malformed")
    with zf:
        infos = zf.infolist()
        if len(infos) > limits.docx_max_entries:
            return skipped("limit_exceeded")
        total = 0
        for i in infos:                                          # the declared sizes are checked BEFORE any member is read ...
            total += i.file_size
            if total > limits.docx_max_uncompressed_bytes or i.file_size > limits.docx_max_part_bytes:
                return skipped("limit_exceeded")
            if i.file_size > 256 * 1024 and i.file_size > limits.docx_max_ratio * max(i.compress_size, 1):
                return skipped("limit_exceeded")
        names = {i.filename for i in infos}
        if "word/document.xml" not in names:
            return skipped("malformed")
        blocks: List[str] = []
        budget = limits.docx_max_uncompressed_bytes
        chars = 0
        for name in _part_names(zf):
            if name not in names:
                continue
            with zf.open(name) as part:                          # ... and the real size is enforced while reading (a header can lie)
                xml = part.read(min(limits.docx_max_part_bytes, budget) + 1)
            if len(xml) > min(limits.docx_max_part_bytes, budget):
                return skipped("limit_exceeded")
            budget -= len(xml)
            try:
                got = _word_blocks(xml, limits.max_text_chars - chars)
            except (_Forbidden, expat.ExpatError):
                return skipped("malformed")
            chars += sum(len(b) for b in got)
            blocks.extend(got)
    return _finish("\n\n".join(blocks), limits) if blocks else skipped("no_text_layer")
