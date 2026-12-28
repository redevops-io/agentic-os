"""Extraction: every supported type yields its text; every unreadable, hostile or oversize input is a skip with a stable reason."""
from __future__ import annotations

import os
import socket
import sys
import zipfile

import pytest

from agentic_os.knowledge.extract import SKIP_REASONS, Limits, extract_text
from tests._knowledge_fixtures import W, docx_bytes_parts, make_pdf, write_docx

PHRASE = "zanzibar quokka ledger"


def _ok(res):
    assert res.status == "ok", (res.reason,)
    return res


@pytest.mark.parametrize("ext", [".md", ".markdown", ".txt", ".rst", ".csv", ".tsv", ".json", ".yaml", ".yml", ".log", ".py", ".js", ".ts",
                                 ".html", ".xml", ".toml", ".ini"])
def test_every_plain_text_type(tmp_path, ext):
    f = tmp_path / f"note{ext}"
    f.write_text(f"first line\n{PHRASE}\n", encoding="utf-8")
    assert PHRASE in _ok(extract_text(str(f))).text


def test_crlf_bom_and_utf16_are_normalised(tmp_path):
    (tmp_path / "a.txt").write_bytes(f"one\r\n{PHRASE}\r\ntwo\rthree".encode())
    assert _ok(extract_text(str(tmp_path / "a.txt"))).text == f"one\n{PHRASE}\ntwo\nthree"
    (tmp_path / "b.txt").write_bytes(b"\xef\xbb\xbf" + f"bom {PHRASE}".encode())
    assert _ok(extract_text(str(tmp_path / "b.txt"))).text == f"bom {PHRASE}"
    (tmp_path / "c.txt").write_bytes(f"wide {PHRASE} é".encode("utf-16"))
    assert _ok(extract_text(str(tmp_path / "c.txt"))).text == f"wide {PHRASE} é"
    (tmp_path / "d.txt").write_bytes("caf\xe9 ".encode("latin-1") + PHRASE.encode())
    assert _ok(extract_text(str(tmp_path / "d.txt"))).text == f"café {PHRASE}"


def test_non_ascii_names_and_spaces_in_paths(tmp_path):
    d = tmp_path / "Мои заметки (2026)"
    d.mkdir()
    f = d / "résumé du plan.md"
    f.write_text(f"# plan\n{PHRASE} — 東京\n", encoding="utf-8")
    assert "東京" in _ok(extract_text(str(f))).text


def test_binary_and_nul_files_are_skipped(tmp_path):
    (tmp_path / "x.txt").write_bytes(b"abc\x00def")
    assert extract_text(str(tmp_path / "x.txt")).reason == "binary"
    (tmp_path / "y.log").write_bytes(bytes(range(256)) * 4)
    assert extract_text(str(tmp_path / "y.log")).reason == "binary"


def test_size_limits(tmp_path):
    f = tmp_path / "big.txt"
    f.write_text("x" * 5000)
    assert extract_text(str(f), Limits(max_file_bytes=1000)).reason == "too_large"
    assert extract_text(str(f), Limits(max_text_chars=1000)).reason == "limit_exceeded"
    assert extract_text(str(f)).status == "ok"


def test_unsupported_and_legacy_doc(tmp_path):
    (tmp_path / "a.png").write_bytes(b"\x89PNG")
    assert extract_text(str(tmp_path / "a.png")).reason == "unsupported_type"
    (tmp_path / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    assert extract_text(str(tmp_path / "old.doc")).reason == "legacy_doc_unsupported"
    assert extract_text(str(tmp_path / "missing.txt")).reason == "unreadable"
    assert extract_text(str(tmp_path)).reason in ("unsupported_type", "unreadable")


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_a_symlink_is_never_followed(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text(PHRASE)
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    res = extract_text(str(link))
    assert res.status == "skipped" and res.reason == "symlink" and res.text == ""
    (tmp_path / "old.doc").symlink_to(target)
    assert extract_text(str(tmp_path / "old.doc")).reason == "symlink"


def test_every_reason_is_a_documented_one(tmp_path):
    (tmp_path / "x.txt").write_bytes(b"a\x00")
    assert extract_text(str(tmp_path / "x.txt")).reason in SKIP_REASONS


# ── PDF ──────────────────────────────────────────────────────────────────────────────────────────────────
try:
    import pypdf
except ImportError:                                                    # optional dependency: the PDF tests that need it are skipped
    pypdf = None
needs_pypdf = pytest.mark.skipif(pypdf is None, reason="pypdf is not installed")


@needs_pypdf
def test_pdf_text_and_page_numbers(tmp_path):
    f = tmp_path / "report.pdf"
    f.write_bytes(make_pdf([f"page one {PHRASE}", "page two second page", None, "page four last"]))
    res = _ok(extract_text(str(f)))
    assert PHRASE in res.text
    pages = dict((p, o) for o, p in res.locator)
    assert sorted(pages) == [1, 2, 4]                                  # the blank third page has no entry
    assert res.text[pages[2]:].startswith("page two") and res.text[pages[4]:].startswith("page four")


@needs_pypdf
def test_pdf_without_a_text_layer(tmp_path):
    f = tmp_path / "scan.pdf"
    f.write_bytes(make_pdf([None, None]))
    assert extract_text(str(f)).reason == "no_text_layer"


@needs_pypdf
def test_encrypted_pdf(tmp_path):
    w = pypdf.PdfWriter()
    w.append(pypdf.PdfReader(str(_write(tmp_path / "plain.pdf", make_pdf([PHRASE])))))
    w.encrypt("hunter2", algorithm="RC4-128")
    f = tmp_path / "locked.pdf"
    with open(f, "wb") as fh:
        w.write(fh)
    res = extract_text(str(f))
    assert res.reason == "encrypted" and res.text == ""


def _write(path, data):
    path.write_bytes(data)
    return path


@needs_pypdf
def test_truncated_and_garbage_pdfs_are_malformed(tmp_path):
    good = make_pdf(["hello there"])
    assert extract_text(str(_write(tmp_path / "t.pdf", good[: len(good) // 2]))).reason in ("malformed", "no_text_layer")
    assert extract_text(str(_write(tmp_path / "g.pdf", b"this is not a pdf at all " * 50))).reason == "malformed"
    assert extract_text(str(_write(tmp_path / "e.pdf", b""))).reason == "malformed"


@needs_pypdf
def test_pdf_page_cap(tmp_path):
    f = _write(tmp_path / "many.pdf", make_pdf([f"p{i}" for i in range(6)]))
    assert extract_text(str(f), Limits(max_pdf_pages=5)).reason == "limit_exceeded"
    assert extract_text(str(f), Limits(max_pdf_pages=6)).status == "ok"


def test_pdf_reported_when_pypdf_is_absent(tmp_path, monkeypatch):
    f = _write(tmp_path / "a.pdf", make_pdf([PHRASE]))
    monkeypatch.setitem(sys.modules, "pypdf", None)                    # `import pypdf` now raises ImportError
    assert extract_text(str(f)).reason == "pdf_unavailable"


# ── DOCX ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_docx_paragraphs_table_header_and_footnote(tmp_path):
    f = write_docx(tmp_path / "plan.docx", paragraphs=["Intro paragraph", f"Body with {PHRASE}"], table=[["Plan", "Price"], ["Pro", "$40"]],
                   header="Acme confidential header", footnote="see appendix footnote")
    res = _ok(extract_text(str(f)))
    t = res.text
    assert PHRASE in t and "Plan | Price\nPro | $40" in t and "Acme confidential header" in t and "see appendix footnote" in t
    assert t.index("Acme confidential header") < t.index("Intro paragraph") < t.index("Plan | Price") < t.index("see appendix footnote")
    assert res.locator == []


def test_docx_zip_bomb_by_ratio_and_size(tmp_path):
    bomb = write_docx(tmp_path / "bomb.docx", parts=docx_bytes_parts(["x"], extra={"word/media/blob.bin": b"\x00" * (5 * 1024 * 1024)}))
    assert extract_text(str(bomb), Limits(docx_max_ratio=200)).reason == "limit_exceeded"            # 5 MiB of zeros compress ~1000:1
    big = write_docx(tmp_path / "big.docx", parts=docx_bytes_parts(["x"], extra={"word/media/r.bin": os.urandom(300_000)}))
    assert extract_text(str(big), Limits(docx_max_uncompressed_bytes=100_000)).reason == "limit_exceeded"
    assert extract_text(str(big)).status == "ok"                                                        # incompressible data under the caps is fine


def test_docx_too_many_entries(tmp_path):
    parts = docx_bytes_parts(["x"], extra={f"word/media/{i}.txt": b"a" for i in range(50)})
    f = write_docx(tmp_path / "many.docx", parts=parts)
    assert extract_text(str(f), Limits(docx_max_entries=20)).reason == "limit_exceeded"


def test_docx_part_that_lies_about_its_size_is_cut_off_while_reading(tmp_path):
    f = write_docx(tmp_path / "d.docx", paragraphs=["a" * 5000])
    assert extract_text(str(f), Limits(docx_max_part_bytes=2000)).reason == "limit_exceeded"
    assert extract_text(str(f), Limits(max_text_chars=100)).reason == "limit_exceeded"


def test_docx_doctype_and_entities_are_malformed_and_never_expanded(tmp_path):
    lol = ('<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
           '<!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">]>')
    f = write_docx(tmp_path / "xxe.docx", parts=docx_bytes_parts([f"&lol3; {PHRASE}"], document_prefix=lol))
    res = extract_text(str(f))
    assert res.status == "skipped" and res.reason == "malformed" and "lol" not in res.text
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-FILE-CONTENT")
    xxe = f'<!DOCTYPE d [<!ENTITY x SYSTEM "file://{secret}">]>'
    f2 = write_docx(tmp_path / "xxe2.docx", parts=docx_bytes_parts(["&x;"], document_prefix=xxe))
    res2 = extract_text(str(f2))
    assert res2.reason == "malformed" and "TOP-SECRET" not in res2.text
    bare = write_docx(tmp_path / "bare.docx", parts=docx_bytes_parts(["a"], document_prefix="<!DOCTYPE w:document>"))
    assert extract_text(str(bare)).reason == "malformed"


def test_docx_that_is_not_a_zip_or_has_no_document(tmp_path):
    (tmp_path / "x.docx").write_bytes(b"PK\x03\x04 nonsense")
    assert extract_text(str(tmp_path / "x.docx")).reason == "malformed"
    f = tmp_path / "nodoc.docx"
    with zipfile.ZipFile(f, "w") as z:
        z.writestr("other.xml", "<a/>")
    assert extract_text(str(f)).reason == "malformed"
    bad = write_docx(tmp_path / "bad.docx", parts=docx_bytes_parts(["a"]) | {"word/document.xml": b"<w:document><unclosed>"})
    assert extract_text(str(bad)).reason == "malformed"
    empty = write_docx(tmp_path / "empty.docx", paragraphs=[])
    assert extract_text(str(empty)).reason == "no_text_layer"


def test_docx_alternate_content_fallback_is_not_duplicated(tmp_path):
    body = (f'<w:p><w:r><w:t>real</w:t></w:r></w:p><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            f'<mc:Choice Requires="x"><w:p><w:r><w:t>choice text</w:t></w:r></w:p></mc:Choice>'
            f'<mc:Fallback><w:p><w:r><w:t>fallback copy</w:t></w:r></w:p></mc:Fallback></mc:AlternateContent>')
    doc = f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    f = write_docx(tmp_path / "ac.docx", parts=docx_bytes_parts(["x"]) | {"word/document.xml": doc})
    t = _ok(extract_text(str(f))).text
    assert "choice text" in t and "fallback copy" not in t


# ── no network ───────────────────────────────────────────────────────────────────────────────────────────
def test_extraction_never_opens_a_socket(tmp_path, monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("network used")

    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket.socket, "connect_ex", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    (tmp_path / "a.md").write_text(PHRASE)
    xxe = '<!DOCTYPE d [<!ENTITY x SYSTEM "http://example.invalid/leak">]>'
    docs = [tmp_path / "a.md", write_docx(tmp_path / "a.docx", paragraphs=[PHRASE]),
            write_docx(tmp_path / "x.docx", parts=docx_bytes_parts(["&x;"], document_prefix=xxe)), _write(tmp_path / "a.pdf", make_pdf([PHRASE]))]
    for d in docs:
        extract_text(str(d))
    assert calls == []
