"""Fixtures for the knowledge-pipeline tests: a hand-written PDF and a DOCX built with zipfile (nothing binary is committed)."""
from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Iterable, List, Optional

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_pdf(pages: List[Optional[str]]) -> bytes:
    """A valid PDF with one Helvetica text line per page (None = a page with no text at all)."""
    objs: List[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    font = 3 + 2 * n
    for i, text in enumerate(pages):
        pid, cid = 3 + 2 * i, 4 + 2 * i
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {cid} 0 R /Resources << /Font << /F1 {font} 0 R >> >> >>".encode())
        stream = b"" if text is None else f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode("latin-1")
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offsets:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def _p(text: str) -> str:
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def docx_bytes_parts(paragraphs: Iterable[str] = (), table: Optional[List[List[str]]] = None, header: str = "", footnote: str = "",
                     document_prefix: str = "", extra: Optional[dict] = None) -> dict:
    body = "".join(_p(t) for t in paragraphs)
    if table:
        rows = "".join("<w:tr>" + "".join(f"<w:tc>{_p(c)}</w:tc>" for c in row) + "</w:tr>" for row in table)
        body += f"<w:tbl>{rows}</w:tbl>"
    parts = {
        "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        "word/document.xml": f'{document_prefix}<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
        if not document_prefix else f'<?xml version="1.0"?>{document_prefix}<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>',
    }
    if header:
        parts["word/header1.xml"] = f'<?xml version="1.0"?><w:hdr xmlns:w="{W}">{_p(header)}</w:hdr>'
    if footnote:
        parts["word/footnotes.xml"] = f'<?xml version="1.0"?><w:footnotes xmlns:w="{W}"><w:footnote>{_p(footnote)}</w:footnote></w:footnotes>'
    parts.update(extra or {})
    return parts


def write_docx(path: Path, parts: Optional[dict] = None, compress: int = zipfile.ZIP_DEFLATED, **kw) -> Path:
    parts = parts if parts is not None else docx_bytes_parts(**kw)
    with zipfile.ZipFile(path, "w", compress) as z:
        for name, data in parts.items():
            z.writestr(name, data)
    return path
