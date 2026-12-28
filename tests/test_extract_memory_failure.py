"""A memory failure inside the extraction child is reported as the limit that stopped it, not as a malformed file.

Found by the Windows run of the installed-build hostile-extraction check: with the Job Object limit met, the child's allocation failed (``MemoryError``) and the
generic handler labelled the document ``malformed``. The document was skipped and named either way; the reason now says what happened.
"""
from agentic_os.knowledge import extract as ex
from tests._knowledge_fixtures import make_pdf


def test_a_memory_error_while_reading_a_pdf_is_limit_exceeded(tmp_path, monkeypatch):
    p = tmp_path / "doc.pdf"
    p.write_bytes(make_pdf(["hello"]))
    import pypdf

    class _Boom:
        def __init__(self, *a, **k):
            raise MemoryError()

    monkeypatch.setattr(pypdf, "PdfReader", _Boom)
    r = ex.extract_text(str(p))
    assert r.reason == "limit_exceeded", r


def test_a_memory_error_anywhere_in_extraction_is_limit_exceeded(tmp_path, monkeypatch):
    p = tmp_path / "doc.pdf"
    p.write_bytes(make_pdf(["hello"]))
    monkeypatch.setattr(ex, "_extract", lambda *a, **k: (_ for _ in ()).throw(MemoryError()))
    assert ex.extract_text(str(p)).reason == "limit_exceeded"


def test_other_parser_errors_are_still_malformed(tmp_path, monkeypatch):
    p = tmp_path / "doc.pdf"
    p.write_bytes(make_pdf(["hello"]))
    import pypdf

    class _Bad:
        def __init__(self, *a, **k):
            raise RuntimeError("parser bug")

    monkeypatch.setattr(pypdf, "PdfReader", _Bad)
    assert ex.extract_text(str(p)).reason == "malformed"
