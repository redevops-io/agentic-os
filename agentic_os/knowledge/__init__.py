"""The local knowledge pipeline: bounded text extraction, chunking and a local full-text index for files the person registered.

Everything here treats file content as UNTRUSTED input, never opens a network connection, downloads no code or model, and is bounded
in bytes, characters, pages, entries and time. See ``extract.py`` (what is read and how it can fail), ``isolated.py`` (the child process
that parses the formats with the largest attack surface), ``fts_store.py`` (the per-source index) and ``local_indexer.py`` (the
desktop's session-scoped default).
"""
