"""Connect QuickBooks Online (SANDBOX): consent in the browser, then everything else without a human looking anything up.

This is a connect step on the EXISTING connect machinery, not a new framework:

  * :func:`.connect.local_connect` (the loopback transport of the Connect acceptance path) with the connectors'
    ``QuickBooksOAuthFlow`` (Intuit's token endpoint wants HTTP Basic client authentication) and ``LoopbackConnect``, which listens
    on a loopback address, checks ``state`` and carries the ``realmId`` Intuit puts on the redirect into the grant;
  * a credential broker (the connectors' ``InMemoryCredentialBroker``) whose ``store`` first writes the grant to the owner-only
    token file the QuickBooks provider already uses (``FileTokenStore``), so the refresh token is durable BEFORE anything else
    touches it; every later rotation is persisted by the provider's token manager before the new access token is used;
  * ``verify_setup`` grading, with an adapter whose ``connect`` calls CompanyInfo on the SANDBOX host (fails closed otherwise);
  * the connect-completion step: read the Account chart, map the six roles to existing accounts where unambiguous, create ONLY the
    missing ones (previewed first; creation is explicit), and record the ids as non-secret configuration
    (:func:`..integration.providers.quickbooks_seed.write_connection_config`) which the demo and the seeding tool then read.

The same completion step is what a customer's hosted Connect should call after its callback; only the transport differs (the hosted
flow's ``/api/apps/connect/callback`` instead of this loopback). Customers approve the preview; this owner's sandbox is
pre-authorised (``--create-accounts``).

The one setting the Intuit developer portal needs: the Development redirect URI :data:`REDIRECT_URI` on the app's Keys and
credentials page. Client id and secret are the owner's existing ones (``INTUIT_CLIENT_ID`` / ``INTUIT_CLIENT_SECRET`` are accepted
as aliases of ``QUICKBOOKS_CLIENT_*``). Where tokens live: ``~/.config/redevops/quickbooks-sandbox-token.json`` (0600, directory
0700), never a secret store and never printed. SANDBOX only: production is refused and never contacted.

    python -m agentic_os.integrations.quickbooks_connect [--create-accounts] [--timeout 600]
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional

from ..integration.providers import quickbooks_core as core
from ..integration.providers import quickbooks_seed as qs
from ..integration.providers.quickbooks_seed import SeedRefused, with_env_aliases
from .connect import local_connect

#: The exact redirect URI to register under the app's Development keys (Intuit allows http://localhost for development).
REDIRECT_URI = "http://localhost:8976/callback"
Out = Callable[[str], None]


@dataclass
class ConnectReport:
    status: str                      # connected | accounts_pending | refused | failed
    detail: str = ""
    realm_id: str = ""
    company: str = ""
    accounts: Dict[str, str] = field(default_factory=dict)       # QUICKBOOKS_ACCOUNT_* -> id (non-secret)
    created: List[str] = field(default_factory=list)
    preview: List[str] = field(default_factory=list)
    config_path: str = ""
    token_path: str = ""


class _Sandbox:
    """The ``verify_setup`` adapter: ``connect`` = CompanyInfo on the sandbox host. Holds only the company name it learned."""
    provider = "quickbooks"

    def __init__(self, env: Mapping[str, str], request: Optional[Callable], clock: Callable[[], float]):
        self._env, self._request, self._clock = dict(env), request, clock
        self.company = ""
        self.realm = ""

    def capabilities(self):
        return ()

    def client(self) -> "qs.SeedClient":
        kw = {"request": self._request} if self._request is not None else {}
        path = qs.token_path(self._env)
        if os.path.exists(path):                              # a fresh connect: the grant was just written to the owner-only file
            store = core.FileTokenStore(path)
            realm = str((store.load() or {}).get("realm_id", ""))
            return qs.build_client({**self._env, "QUICKBOOKS_REALM_ID": realm, "QUICKBOOKS_TOKEN_STORE_PATH": store.path},
                                   store=store, clock=self._clock, **kw)
        # no local file (the token lives in Vault): the realm id is configuration, the store comes from the configured choice
        return qs.build_client(qs.with_connection_config(self._env), clock=self._clock, **kw)

    def connect(self, config: Mapping[str, Any], credential_ref: str):
        class State:
            connected, account_ref, detail, provider = False, "", "", "quickbooks"
        st = State()
        try:
            cl = self.client()
            info = cl.company_info()                         # sandbox host only; any other answer fails closed
        except (SeedRefused, core.QboError) as e:
            st.detail = getattr(e, "code", "") and f"{e.code}: {e.detail}" or str(e)
            return st
        self.company, self.realm = str(info.get("CompanyName", "")), cl.realm_id
        st.connected, st.account_ref, st.detail = True, cl.realm_id, "sandbox company reachable"
        return st


def default_probe(url: str) -> "tuple[int, str, str]":
    """GET the authorization URL once without following redirects: (status, Location header, first 4 KB of body). No credential is sent
    (the authorization URL carries only the public client id, the redirect URI and a random state)."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "agentic-os-connect-preflight"}), timeout=20) as r:
            return r.status, r.headers.get("Location", "") or "", r.read(4096).decode("utf-8", "replace")
    except urllib.error.HTTPError as ex:
        return ex.code, ex.headers.get("Location", "") or "", ex.read(4096).decode("utf-8", "replace")


def preflight_authorize(url: str, probe: Optional[Callable[[str], Any]] = None) -> "tuple[bool, str]":
    """Is the authorization URL accepted by Intuit (the redirect URI is registered)? An invalid redirect_uri answer means NO, and the
    caller reports instead of opening the browser or retrying. Network trouble is not an answer: it is reported as unknown (ok)."""
    try:
        status, location, body = (probe or default_probe)(url)
    except Exception as ex:                                        # noqa: BLE001
        return True, f"preflight inconclusive ({type(ex).__name__}); continuing to the browser"
    hay = f"{location}\n{body}".lower()
    bad = ("invalid_redirect_uri" in hay or "redirect_uri_mismatch" in hay or "invalid redirect" in hay
           or ("redirect_uri" in hay and "error" in hay and "invalid" in hay))
    if bad or (status >= 400 and "redirect" in hay):
        return False, f"Intuit rejected the redirect URI (HTTP {status}): register it under the app's Development settings"
    if "accounts.intuit.com" in hay and "sign-in" in hay:
        return True, ("inconclusive: Intuit sends a signed-out client to its sign-in page and checks the redirect URI only after "
                      "sign-in, so the browser is the real test")
    return True, f"authorization URL not rejected (HTTP {status})"


def connect_quickbooks(*, env: Optional[Mapping[str, str]] = None, open_browser: Optional[Callable[[str], None]] = None,
                       timeout: float = 600.0, redirect_uri: str = REDIRECT_URI, create_accounts: bool = False,
                       request: Optional[Callable] = None, transport: Optional[Any] = None, out: Out = print,
                       probe: Optional[Callable[[str], Any]] = None, clock: Callable[[], float] = time.time) -> ConnectReport:
    e = with_env_aliases(os.environ if env is None else env)
    rep = ConnectReport(status="failed", config_path=qs.config_path(e), token_path=qs.token_path(e))
    try:
        qs.check_environment(e)
        if not e.get("QUICKBOOKS_CLIENT_ID") or not e.get("QUICKBOOKS_CLIENT_SECRET"):
            raise SeedRefused("the client id and secret are not in the environment (QUICKBOOKS_CLIENT_ID / _SECRET, or the "
                              "INTUIT_CLIENT_ID / INTUIT_CLIENT_SECRET names)")
        try:
            from redevops_connectors import UrllibTransport
            from redevops_connectors.connect_flow import InMemoryCredentialBroker
            from redevops_connectors.credentials import InMemorySecretResolver
            from redevops_connectors.providers import QuickBooksOAuthFlow
            from redevops_connectors.providers.quickbooks import quickbooks_oauth_config
        except ImportError:
            raise SeedRefused("this needs a redevops-connectors release with QuickBooks (pip install 'agentic-os[connectors]')") from None
        store = core.FileTokenStore(rep.token_path)

        class DurableBroker(InMemoryCredentialBroker):
            """Writes the grant to the owner-only token file BEFORE the broker (and anything else) holds it."""
            def store(self, provider, grant):                 # noqa: A003
                record = {"refresh_token": grant.refresh_token, "realm_id": grant.account_ref}
                if grant.access_token:
                    record["access_token"] = grant.access_token
                if grant.expires_at:
                    record["expires_at"] = grant.expires_at
                if not record["refresh_token"] or not record["realm_id"]:
                    raise OSError("the authorization returned no refresh token or no company (realm) id")
                store.save(record)
                return super().store(provider, grant)

        secrets = InMemorySecretResolver()
        secrets.put("quickbooks:client", {"client_secret": e["QUICKBOOKS_CLIENT_SECRET"]})
        cfg = quickbooks_oauth_config(client_id=e["QUICKBOOKS_CLIENT_ID"], redirect_uri=redirect_uri)
        flow = QuickBooksOAuthFlow(config=cfg, resolver=secrets, transport=transport or UrllibTransport())
        verifier = _Sandbox({**e, "QUICKBOOKS_CONFIG_PATH": rep.config_path, "QUICKBOOKS_TOKEN_STORE_PATH": rep.token_path},
                            request, clock)
        out(f"Redirect URI the Intuit app must list under Development: {redirect_uri}")
        ok, why = preflight_authorize(flow.authorize_url(state="preflight" + "0" * 24), probe)
        out(f"Authorization URL check: {why}")
        if not ok:
            rep.status, rep.detail = "refused", why
            out(f"{rep.status.upper()}: {rep.detail}")
            return rep
        out(f"Opening the browser for consent (waiting up to {int(timeout)} s). Choose the SANDBOX company and authorize.")
        outcome = local_connect(provider="quickbooks", oauth_config=cfg, client_secret_resolver=secrets,
                                adapter_builder=lambda ref, resolver: verifier, broker=DurableBroker(), open_browser=open_browser,
                                transport=transport, timeout=timeout, flow=flow)
        if not outcome.connected:
            rep.status, rep.detail = "failed", f"not connected ({outcome.state}): {outcome.detail}"
            return rep
        rep.realm_id, rep.company = verifier.realm, verifier.company
        out(f"Connected: sandbox company {rep.company!r} (realm {rep.realm_id}); tokens are in {rep.token_path} (owner-only).")

        # connect completion: accounts ----------------------------------------------------------------------
        client = verifier.client()
        plan = qs.plan_accounts(client)
        rep.preview = [f"{p.role:<20} " + (f"use existing {p.adopted_name or p.name!r} (id {p.qbo_id})" if p.action == "exists"
                                          else f"CREATE {p.name!r} [{p.type}]") for p in plan]
        out("Account roles:")
        for line in rep.preview:
            out("  " + line)
        missing = [p for p in plan if p.action == "create"]
        if missing and not create_accounts:
            rep.accounts = {p.env: p.qbo_id for p in plan if p.action == "exists"}
            qs.write_connection_config(rep.config_path, realm_id=rep.realm_id, company=rep.company, accounts=rep.accounts, created=[],
                                   token_store_path=rep.token_path)
            rep.status = "accounts_pending"
            rep.detail = (f"{len(missing)} account(s) would be created in the sandbox company; nothing was created. Approve the "
                          "preview above by running with --create-accounts.")
            out(rep.detail)
            return rep
        seeder = qs.Seeder(client, apply=True, out=out)
        seeder.accounts()
        rep.accounts = dict(seeder.report.env_lines)
        rep.created = [o.key for o in seeder.report.outcomes if o.status == "created"]
        qs.write_connection_config(rep.config_path, realm_id=rep.realm_id, company=rep.company, accounts=rep.accounts,
                                   created=rep.created, token_store_path=rep.token_path)
        rep.status = "connected"
        out(f"Account ids recorded as non-secret configuration in {rep.config_path}: {rep.accounts}")
        return rep
    except SeedRefused as ex:
        rep.status, rep.detail = "refused", str(ex)
    except core.QboError as ex:
        rep.status, rep.detail = "failed", f"QuickBooks error ({ex.code}): {ex.detail}"
    except Exception as ex:                                    # noqa: BLE001 - a connect failure must never print a credential
        rep.status, rep.detail = "failed", f"{type(ex).__name__}: {str(ex)[:200]}"
    out(f"{rep.status.upper()}: {rep.detail}")
    return rep


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Connect a QuickBooks SANDBOX company (browser consent, then account discovery).")
    ap.add_argument("--create-accounts", action="store_true", help="create the missing account roles (otherwise: preview only)")
    ap.add_argument("--timeout", type=float, default=600.0, help="seconds to wait for the browser consent")
    ap.add_argument("--redirect-uri", default=REDIRECT_URI)
    ap.add_argument("--print-redirect-uri", action="store_true")
    a = ap.parse_args(argv)
    if a.print_redirect_uri:
        print(a.redirect_uri)
        return 0
    r = connect_quickbooks(create_accounts=a.create_accounts, timeout=a.timeout, redirect_uri=a.redirect_uri)
    return {"connected": 0, "accounts_pending": 3, "refused": 2, "failed": 1}[r.status]


if __name__ == "__main__":
    sys.exit(main())
