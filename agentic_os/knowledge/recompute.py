"""Make the runtime's closure decision again from a folder's own files and the question: what the real-model gate runs to check a case the app withheld (or added lines to), from saved inputs, instead of
believing the report.

It repeats what the app does for ONE registered folder: the files the connector takes (by extension, in sorted order), the same local index, the same search, retrieval threshold and four passages, the
same units, then ``closure_decision.decide``. It imports only the pure modules of this package (and ``fts_store``), with relative imports, so a gate can load it from source without the application's
dependencies (packaging/acceptance/runtime_recompute.py). It is the PRODUCT'S OWN LOGIC run again: it shows the app did what its code does on these inputs, not that the code is right.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from typing import Dict, List

from . import closure_decision as cd
from .fts_store import FtsStore, fts5_available, query_terms
from .units import matches_enough

#: copies of the connector's and the search's constants (tests/test_knowledge_recompute.py pins them to the originals)
EXTENSIONS = (".pdf", ".doc", ".docx", ".md", ".markdown", ".txt", ".rst", ".csv", ".tsv")
UNREAD_DOCUMENT_EXTS = frozenset({".rtf", ".odt", ".ods", ".odp", ".html", ".htm", ".xhtml", ".mht", ".eml", ".msg", ".pages", ".wpd", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".tif", ".tiff"})
MAX_PASSAGES = 4
PASSAGE_MAX = 1200
MAX_QUERY_CHARS = 500
SOURCE = "recomputed"


def decide_folder(question: str, files: Dict[str, bytes]) -> cd.Decision:
    """``files``: relative path -> bytes, the registered folder's content."""
    tmp = tempfile.mkdtemp(prefix="aos-recompute-")
    store = None
    try:
        root = os.path.join(tmp, "docs")
        os.makedirs(root)
        eligible: List[str] = []
        not_read = 0
        for rel in sorted(files, key=lambda r: tuple(r.split("/"))):
            full = os.path.join(root, *rel.split("/"))
            if os.path.relpath(full, root).startswith(".."):
                raise ValueError("a saved file name leaves its folder")
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as fh:
                fh.write(files[rel])
        for dirpath, dirs, names in os.walk(root):
            dirs.sort()
            for name in sorted(names):
                ext = os.path.splitext(name)[1].lower()
                if ext in EXTENSIONS:
                    eligible.append(os.path.join(dirpath, name))
                elif ext in UNREAD_DOCUMENT_EXTS:
                    not_read += 1
        store = FtsStore(os.path.join(tmp, "index.sqlite"), engine="fts5" if fts5_available() else "python-bm25")
        if eligible:
            common = os.path.commonpath(eligible)
            store.index_files(common if os.path.isdir(common) else os.path.dirname(common), eligible)
        query = str(question or "")[:MAX_QUERY_CHARS]
        terms = query_terms(query)
        passages: List[cd.PassageT] = []
        seen = set()
        for hit in (store.search(query, k=MAX_PASSAGES + 2) if terms else []):
            text = (hit.get("text") or "")[:PASSAGE_MAX]
            name = str(hit.get("path") or hit.get("filename") or "")
            key = (name, hit.get("page"), hit.get("line_start"), hit.get("line_end"), text[:80])
            if text and matches_enough(terms, text) and key not in seen and len(passages) < MAX_PASSAGES:
                seen.add(key)
                passages.append(cd.PassageT(len(passages) + 1, SOURCE, name, text))
        units: List[cd.UnitT] = []
        after = 0
        while True:
            rows = store.units(after, 2000)
            if not rows:
                break
            units += [cd.UnitT(SOURCE, str(u["path"]), int(u["idx"]), u.get("line_start"), u.get("line_end"), u.get("page"), str(u["text"])) for u in rows]
            after = rows[-1]["id"]
        if not passages:
            return cd.Decision()                                   # nothing is retrieved: the app does not decide anything
        return cd.decide(question, passages, units, unread=len(store.unread()) + not_read)
    finally:
        if store is not None:
            store.close()
        shutil.rmtree(tmp, ignore_errors=True)
