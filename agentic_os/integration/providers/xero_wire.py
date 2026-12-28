"""The one place the Xero provider touches the network (stdlib ``urllib``), behind an injectable seam.

``request(method, url, headers, body) -> (status, response_headers, parsed_json_or_{})`` — unlike the other providers' seam it
returns the response headers, because Xero's rate limiting is carried in them (``Retry-After``, ``X-MinLimit-Remaining``,
``X-DayLimit-Remaining``, ``X-Rate-Limit-Problem``). Tests inject a function with this signature, so nothing runs in CI.

  * https only — a credential is never sent over plain http;
  * redirects are NOT followed (a 3xx is returned as its status), so an ``Authorization`` header cannot be forwarded elsewhere;
  * the body is read with a size cap and parsed with ``parse_float=Decimal`` so monetary decimals stay exact;
  * a timeout raises ``TimeoutError``; no response at all is status ``0``.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from decimal import Decimal
from typing import Any, Mapping, Optional, Tuple

MAX_BODY = 8 * 1024 * 1024
USER_AGENT = "redevops-agentic-os-integration/1"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any):  # noqa: ANN401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_request(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes] = None,
                 timeout: float = 30.0) -> Tuple[int, Mapping[str, str], Any]:
    if not url.lower().startswith("https://"):
        raise ValueError("refusing to send a credential over a non-https URL")
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT, **headers}, method=method.upper())
    hdrs: Mapping[str, str] = {}
    try:
        with _OPENER.open(req, timeout=timeout) as fh:  # noqa: S310 - https enforced above
            raw, status = fh.read(MAX_BODY + 1), fh.status
            hdrs = {k.lower(): v for k, v in fh.headers.items()}
    except urllib.error.HTTPError as e:
        raw, status = (e.read(MAX_BODY + 1) if e.fp else b""), e.code
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
    except (socket.timeout, TimeoutError):
        raise TimeoutError(url) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise TimeoutError(url) from None
        return 0, {}, {}
    except OSError:
        return 0, {}, {}
    if len(raw) > MAX_BODY:
        return 0, {}, {}
    try:
        return status, hdrs, json.loads(raw.decode("utf-8", errors="replace"), parse_float=Decimal)
    except ValueError:
        return status, hdrs, {}
