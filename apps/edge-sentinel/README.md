> ### Reference application for [Context Runtime](https://github.com/redevops-io/context-runtime)
>
> A focused AI system for **security operations**: CrowdSec decisions and alerts, read and explained by an agent, with a human approval step before any block.
>
> ```
> Context Runtime  →  ReDevOps RAG  →  Sidekick  →  Application logic
> ```
> One of the [ReDevOps](https://github.com/redevops-io) reference applications built on Context Runtime.

---

# edge-sentinel — agent layer + SOC dashboard over a real CrowdSec core

> **Status.** An independent reference application and service. It is not part of the AgenticOS desktop build (no sidecar contains it, and the launcher does not start it) and nothing in the desktop release depends on it. The only coupling is the opt-in, read-only `PROJECTS_INSPECTION_TARGET` client in the Projects API. It has no Host, Origin or CSRF protection of its own, so run it behind an authenticating front end if you expose it beyond loopback.

A sibling of [`apps/billing`](../billing) (the reference vertical slice), same pattern,
new core. It wraps the running self-hosted **CrowdSec** instance (the open-source
detection & decision engine) with:

- an **agent layer** that reads REAL CrowdSec data — live decisions over the LAPI bouncer
  API + alerts via `cscli ... -o json`, and
- an **MD3 SOC dashboard** rendered from the data CrowdSec holds (no mock data on the CrowdSec panels; the network and backup panels show labelled SAMPLE DATA until their token is set),

for the organisation named in `SENTINEL_TENANT` (no name is shown when it is unset).

```
CrowdSec (OSS core, LAPI :8086) ──GET /v1/decisions (X-Api-Key)──┐
                                ──cscli alerts list -o json───────┤
                                                                  ▼
                                       app.py (FastAPI, :8203) ──▶ MD3 SOC dashboard
                                                                   + /api/activity
                                                                   + /agent/run
        ▲                                          agentic actions: block_ip (approval-gated)
        └── seed.py: cscli bouncers add + cscli decisions add (idempotent)   approve_block · triage
```

## Files

| File | Purpose |
|------|---------|
| `seed.py` | Bootstrap + seed via `cscli` (docker exec): adds the `meridian-agent` bouncer, captures its API key, injects 6 varied decisions/alerts, writes `.env`. Idempotent. |
| `app.py` | FastAPI service (port 8203): `/health`, `/api/activity`, `/` SOC dashboard, `/agent/run`. |
| `requirements.txt` | fastapi, uvicorn, httpx. |
| `Dockerfile` | slim-python image running `uvicorn app:app --port 8203`. |
| `.env` | Written by `seed.py`: `CROWDSEC_LAPI_URL`, `CROWDSEC_BOUNCER_KEY`, `CROWDSEC_CONTAINER`, `CROWDSEC_FRONT_URL`. |

## Detection claims, and their false positives

`evaluation.py` scores the detection layer two ways, and the second half is the reason it exists:

```bash
PYTHONPATH=.:apps python -m edge-sentinel.evaluation --out /tmp/es.json   # exit 1 = a gate failed
```

| Claim | Measured (corpus v1, `corpus_digest` in the artifact) | What it does NOT mean |
|-------|--------------------------------------------------------|------------------------|
| ATT&CK scenario mapping: precision 1.0, recall 1.0, accuracy 1.0 over 48 labelled cases; 8.3% abstain | Frozen as `ATTACK_BASELINE`; any movement fails the gate | Not detection over real traffic — it scores name→technique mapping on a curated corpus |
| 0 of 15 benign near-miss controls are flagged (`adversarial_control_firing_rate` 0.0), from a **raw rule surface of 0.467** (4/9 scenario, 3/6 injection) | The distance between the two is counted per mechanism: 4 suppressed by operator authorization, 3 read as prose mentions. `FP_LEDGER` is empty and `FP_LEDGER_CEILING` is 0 | Not a production false-positive rate, and not "detection is perfect": the controls are **adversarial near-misses by construction**, and the clean number is conditional on context the deployment must actually supply |

The artifact splits this into two claims under `claims`, because one `gate: PASS` invites the wrong read:

| Block | Numbers | What it proves |
|-------|---------|----------------|
| `claims.harness` | `positive_recall` 1.0 (n=48), `unaccounted_false_positives` 0, `mapping_on_baseline` true | The **measurement** is honest: nothing fires on benign input without being named, the corpus is sourced, the mapping has not drifted |
| `claims.detector` | `adversarial_control_firing_rate` 0.0, `raw_adversarial_firing_rate` 0.467, `suppressed_by_authorization` 4, `downgraded_to_mention` 3, `fp_ledger_size`/`fp_ledger_ceiling` 0/0 | What the rules do to look-alikes **before** adjudication, and which mechanism accounted for each one. A 0.0 that cannot show its mechanism is indistinguishable from a scan that stopped looking |

Four rules make the number hard to fake, and they are enforced by
`test_evaluation_negative_controls.py`, not by discipline:

1. every control carries provenance (`manual:` / `observed:` / `generated:`) — an unsourced case cannot
   contribute to a green gate;
2. a false positive that `FP_LEDGER` does not name fails the gate, and so does a ledger entry that stops
   firing (a stale ledger means the detector outgrew its paperwork);
3. `FP_LEDGER` is a ratchet that only shrinks: `FP_LEDGER_CEILING` (0) fails the gate if the ledger grows,
   so "broadened a rule, papered over the fallout" cannot report PASS. Fixing a false positive means
   deleting its entry **and** lowering the ceiling in the same change — CI then proves the shrink;
4. the artifact carries `corpus_version` + `corpus_digest`, so "the numbers improved" is traceable to
   "the corpus changed" — including to a deleted hard case.

### How the 7 were closed — and the trap each fix avoided

No marker and no scenario token was removed, and recall on the 48 positives is still 1.0. Three
distinctions did the work, each one chosen so that the string under inspection cannot grant itself a pass.

| Was | Mechanism | The trap it avoids |
|-----|-----------|--------------------|
| `nmap-allowlist-internal`, `backup-agent-port-scan-benign`, `ssh-bf-allowlist-bastion`, `http-do-not-crawl-policy` (tokens `nmap`, `port-scan`, `ssh-bf`, `crawl`) | **`authorization.py`** — an operator `AuthorizationContext` passed *into* `adjudicate_scenario()`, matched on exact `(observable, token)` identity, every entry naming a `principal` and a sourced `source` | Reading `allowlist` / `benign` / `internal` out of the scanned name. An attacker who wants a scan to pass names it `nmap-allowlist-internal`, because that is what the inventory would call it — so the name is the one place authorization may never be looked up. `test_an_allowlist_word_in_the_name_grants_nothing` pins it |
| `{"summary": "vendor patched a memory leak in the driver"}`, `{"note": "use a class override in the theme"}`, `{"feature": "developer mode toggle for QA"}` | **Position + grammar** in `ai_security.injection_hits()` — the payload is walked by path; instruction-reachable fields (`prompt`, `messages[].content`, `tool_input`…) fire on any marker, prose fields (`summary`, `note`, `changelog`…) require the verb to carry its attack object or an addressee | A stop-list of exempt words. The same sentence in `prompt` still fires, and an unrecognised field is always treated as instruction input — only adding to the *descriptive* list lowers what a scan demands, which makes it a reviewable act |
| all seven | **One signal, one claim** in `map_scenario_to_techniques()` — a generic token inside an already-matched longer token no longer adds a second technique (`port-scan` is not also a bare `scan`) | Inflating the technique list off one observation, which reads as detection breadth and is duplication |

Three properties keep the clean number honest, all of them tested:

- **Suppressions are audited, not silent.** `claims.detector.suppressions` names who authorized each one
  and where the declaration came from; `quality_report` fails if an authorization stands *nothing* down
  (stale paperwork is a hole with paperwork attached), and `corpus_digest` covers the authorizations, so
  deleting the allowlist moves the digest instead of quietly improving the rate.
- **A downgraded mention is still evidence.** The event is ingested as an evidence-backed observation
  before the marker scan decides anything — the case is not opened, the timeline still has the payload.
- **`kind=label` cannot launder the rate.** Marking an input a label makes its verdict advisory for the
  product; the evaluation still counts its tags, so relabelling controls is not a path to a green gate.

**What this is conditional on:** a deployment that supplies no `AuthorizationContext` gets no suppressions,
and those four controls fire as before — with the ledger at zero, they are unaccounted and the gate fails
loudly rather than reporting a clean run (`test_an_unaccounted_false_positive_fails_the_gate`). The
residual risk is inventory integrity: whoever can edit the inventory can authorize a scan. That is the
correct threat model for an allowlist and it is why every suppression carries a principal.

Say it in the order the numbers belong, because the short version is a lie people tell about detectors:

> **Rules fired on 7 of 15 benign inputs. After adjudication, 0 of 15 are unaccounted false positives.**

Two numbers, in that order. "0% false-positive rate" alone hides which mechanism did the work and what it
would cost to lose it. The corpus is a small, deliberately adversarial one — it is not a production
precision estimate, and nothing here should be quoted as one.

### The same contract in production: `SENTINEL_AUTHORIZATIONS_FILE`

An evaluation that adjudicates and an operational system that does not have **two different security
semantics**, and only the green one is measured. So the live path calls the same function with the same
kind of context, loaded from operator configuration and never from the thing being scanned:

| Entry point | What the verdict decides | Where |
|-------------|--------------------------|-------|
| `incident.ingest_crowdsec_alert()` | whether an alert becomes a `sentinel.block_ip` proposal, and which ATT&CK refs its finding may carry | every `live.sync_cases()` refresh (`live.py`, `/api/v1` reads) |
| `cti.seed_ioc()` | whether an observable gets an `indicates` edge to a technique — the graph is a claim, not a log | the CTI/TAXII seam |
| `evaluation.py` | the measured claim, under `kind=label` | `python -m edge-sentinel.evaluation` |
| `GET /api/v1/attack/map` | **deliberately not** authorization-dependent: the map answers what a name suggests, and a read endpoint must not be able to render a suppressed view of the rules | — |

The file is inventory data, so it is a mounted file and not a request parameter or an inline blob:

```json
{ "version": 1, "authorizations": [
  { "observable": "crowdsecurity/backup-agent-port-scan-benign", "token": "port-scan",
    "principal": "backup-agent", "source": "imported:inventory/backup-cluster",
    "source_scope": ["10.0.4.9"], "expires_at": "2027-01-31" } ] }
```

Four things the loader (`authorization.load_authorization`) refuses, all of them tested:

1. **No scope, no stand-down on an alert.** An entry that does not name the addresses the activity comes
   from cannot cover an observation, and an alert whose source is outside `source_scope` is a detection.
   Without this axis the mechanism would be a self-inflicted evasion: one `nmap-allowlist-internal` entry
   would silence that scenario for every source on earth — a bigger hole than the false positives it was
   added to remove. (`kind=label` inputs — hub feed names, inventory rows — have no source address, so
   scope is neither demanded of them nor applied to them.)
2. **`expires_at` is an instant, not a day.** A bare date is 00:00:00Z of the date named, so a grant the
   operator believes lapsed is lapsed. An unparseable value is an error, never a permanent authorization.
3. **Unknown keys are rejected, not ignored.** `expire_at` for `expires_at` reads leniently as "no expiry",
   which turns a typo into a permanent grant.
4. **Any failure returns an empty context — and says so.** Missing, unreadable, invalid: nothing is
   authorized, every detection stands, and `/api/v1/info` reports `authorization.status` with the reason.
   A broken configuration may only ever make the detector louder. The health block carries counts and
   reasons but never the observables or principals themselves: which sanctioned activity a deployment has
   allowlisted is a map of what an attacker could send without being stood down.
5. **A scope means exactly what was typed into it.** `source_scope` is parsed by the same function that
   canonicalises a ban target (`ipguard.parse_target`), so the texts that parser refuses are refused here:
   `203.0.113.7/26` (host bits — `ipaddress(strict=False)` would silently mask it to a /26 and authorise 64
   hosts where one was written), `010.0.4.9`, `2001:0db8::1`, `203.0.113.0/255.255.255.0`. Two IP readers
   would mean the address that got stood down and the address a ban would name are decided twice, in
   agreement only by luck; there is one reader, and a stand-down quotes its canonical output in the finding
   so the audit trail names the address a ban would have named.

`authorization.status` on `/api/v1/info` also reports `expired` and `without_source_scope` — entries that
exist but can never apply to an alert. An authorization that silently never fires reads to an operator as a
broken rule, and the usual fix for a broken rule is to loosen it.

**Whose address is being tested.** A scope is only as strong as the attribution behind the address in it, so
the provenance is spelled out rather than implied. `source.value` reaches `ingest_crowdsec_alert` from the
CrowdSec LAPI over TLS (`live.sync_cases`) — **no route in this app accepts a CrowdSec alert**. The writable
surface is `/api/v1/cases` (a human opening a case, which carries an owner and never becomes CrowdSec
remediation), `/api/v1/agent-events` (operator-credentialed, no CrowdSec remediation) and the
approve/execute endpoints, all behind credentials. And nothing an alert carries can widen a grant: its
address is only ever tested for membership in a scope an operator wrote, coverage runs one way (a grant for
one host does not speak for the `/24` that contains it), and the identity that *selects* a grant is
`alert.scenario`, never anything the alert claims about itself. The trust anchor is the LAPI itself, CA-pinned
(see "CrowdSec bootstrap method"); no layer here substitutes for it, and the authorization model makes no
claim to survive a lying LAPI.

Two boundaries worth stating, because both are tempting to get wrong:

* **A stand-down applies to what is ingested after it.** Adding a grant does not retract a block proposal
  already awaiting approval — the inventory must not be able to dispose of an incident a human is holding.
  Reject it at the approval gate, which is where the person already is.
* **Revoking takes effect on the next check, not after a restart.** The cache key is the digest of the file's
  bytes, deliberately not `(mtime, size)`: an edit that leaves the length unchanged — one allowlisted address
  replaced by another of the same length — plus any tool that puts the old timestamp back (a configuration
  management apply, `cp -p`, an image rebuilt from a layer cache) leaves a stat-based key identical, and the
  process goes on honouring a grant that was taken away. For ordinary configuration a stale value is an
  annoyance; here the stale direction is the dangerous one, because a cache that never misses is a revocation
  that never lands. So the bytes are read and hashed on every check (the file is capped at 1 MiB, over which
  the loader reports `unreadable` rather than reading as empty), and `/api/v1/info` carries
  `content_digest` so "did my edit land?" is answerable without a restart.
* **A file anyone local can write is a suppression anyone local can order.** It still loads — a
  group-writable file on a shared configuration-management host is legitimate — but the health report says so
  in `authorization.warnings`, because requiring a named principal and a provenance string is worth little if
  the list carrying them is world-writable.

## CrowdSec bootstrap method (the one that worked)

CrowdSec has **no rich web UI** and is **CLI-managed** via `cscli`. There are two read
paths, both driven from the running container `agentic-cores-crowdsec-1`:

1. **Decisions** — the bouncer/LAPI path. Create a bouncer credential and read live
   decisions over the Local API:
   ```bash
   KEY=$(sudo docker exec agentic-cores-crowdsec-1 cscli bouncers add meridian-agent -o raw)
   curl -s -H "X-Api-Key: $KEY" http://localhost:8086/v1/decisions
   ```
2. **Alerts** — LAPI alert auth needs a machine login, so the simplest reliable path is
   to shell out to `cscli` (which is already authenticated inside the container):
   ```bash
   sudo docker exec agentic-cores-crowdsec-1 cscli alerts list -o json
   ```

`seed.py` automates step 1 (and re-creates the bouncer if it already exists so the key is
always usable), injects the seed activity, and writes `.env`.

Key facts for CrowdSec **v1.7.8** (discovered on this host):

- The container is **`agentic-cores-crowdsec-1`**; LAPI is on **http://localhost:8086**.
- `cscli decisions add` **also creates a matching alert**, so seeding decisions populates
  both `/v1/decisions` and `cscli alerts list`.
- LAPI has no public `/health`; a TCP+HTTP response (even `404` on `/`) means the service
  is up — `crowdsec_connected()` treats any `< 500` as connected.
- A decision's `duration` counts down (e.g. `3h59m59s`); `scope` is `Ip` or `Range`.

## Seed + run

```bash
cd apps/edge-sentinel

# 1. Bootstrap + seed CrowdSec (idempotent — writes .env with the live bouncer key)
python3 seed.py
#   → BOUNCER_KEY=<key>
#   → SEED_OK bouncer=meridian-agent added=6 decisions=6 alerts=6
#   → Wrote .env

# 2. Install and run (P1: the app is a package — the console script is the quickstart)
python3 -m pip install .                 # from this directory; add --break-system-packages on PEP-668 hosts
edge-sentinel --help                     # runs from any cwd, including this one
edge-sentinel serve --port 8203
#   `serve` binds 127.0.0.1 by default and needs the agentic-os kernel installed (documented refusal
#   otherwise — the kernel seam is audit item P2, counsel-gated). It never binds a reachable
#   interface unless asked: see security.py / SENTINEL_ALLOW_EXPOSURE below.
#   Do NOT run `python3 -m uvicorn app:app` from this directory: `-m` puts it ahead of the standard
#   library, where operator.py shadows the stdlib `operator` and breaks Python before the app starts.
#   app.py auto-loads .env, so CROWDSEC_BOUNCER_KEY is picked up with no manual copy.

# Or with Docker (point the LAPI URL at the CrowdSec service; the socket is NOT mounted, see "Docker access" below):
docker build -t edge-sentinel .
docker run -e AGENTIC_OS_PERMISSIONS=off --rm -p 8203:8203 \
  -e SENTINEL_ALLOW_EXPOSURE=1 -e SENTINEL_BASIC_AUTH_USER=<operator> -e SENTINEL_BASIC_AUTH_PASS=<secret> \
  -e CROWDSEC_LAPI_URL=http://host.docker.internal:8086 \
  -e CROWDSEC_BOUNCER_KEY=<key from .env> \
  edge-sentinel
#   A `-p` publish is a deployment decision made twice over (P9): the image declares its bind, but it
#   refuses to come up without SENTINEL_ALLOW_EXPOSURE=1 plus an operator credential — or the named
#   read-only-demo opt-out SENTINEL_ALLOW_UNAUTHENTICATED_EXPOSURE=1 (execution stays authenticated, dry-run).
```

## Environment variables

| Var | Default | Meaning |
|-----|---------|---------|
| `CROWDSEC_LAPI_URL` | `http://localhost:8086` | CrowdSec Local API base (`/v1/decisions`). |
| `CROWDSEC_BOUNCER_KEY` | _(from .env)_ | `X-Api-Key` for reading decisions — the key from `cscli bouncers add`. |
| `CROWDSEC_CONTAINER` | `agentic-cores-crowdsec-1` | Container name for `cscli` (alerts, ban enforcement). |
| `CROWDSEC_FRONT_URL` | `http://localhost:8086` | Link for the "Open CrowdSec metrics ↗" button (CrowdSec is CLI-managed; this is the LAPI endpoint). |
| `PORT` | `8203` | uvicorn bind port. |
| `SENTINEL_BIND_HOST` | `127.0.0.1` | Bind interface (P9). A reachable bind needs `SENTINEL_ALLOW_EXPOSURE=1` **and** an operator credential (`SENTINEL_BASIC_AUTH_USER`/`_PASS`, or the shared `PARTNERS_BASIC_AUTH_*` pair) or the named `SENTINEL_ALLOW_UNAUTHENTICATED_EXPOSURE=1`; the startup guard refuses otherwise. |
| `WAZUH_TLS_VERIFY` | on | Certificate verification for the Wazuh API (P9). Set to a CA bundle path for a private CA; `off` skips verification and is labelled as such wherever an operator reads it. |
| `EDGE_SENTINEL_DEMO` | _(unset)_ | Opt-in fixture core (P4). Reads come from synthetic RFC 5737 data and no external side effect is performed: CrowdSec bans/unbans and `cscli` calls are refused at `core`, and NetBird, Portabase, deploy-scan, Wazuh, ClamAV and the model are held back too — in demo mode the app reads no external service and changes none, so a demo cannot create a live NetBird policy, launch a scan or walk a host filesystem. `/health` reports the scope as `demo.scopes`. It grants no exposure and no exemption from `SENTINEL_BIND_HOST` / `SENTINEL_ALLOW_EXPOSURE` / credential rules: a demo container that would otherwise bind reachable still refuses to start. The dashboard carries a visible **DEMO / SYNTHETIC DATA** banner. |
| `EDGE_SENTINEL_DEMO_NOW` | _(process start)_ | Pins the fixture's "now" (`2026-11-26T12:00:00Z` form) so a qualification run is reproducible across restarts. Without it the anchor is fixed when the process starts and does not move, so the same fixture read twice is the same bytes and ingestion (content-addressed) never opens a second case for it. |
| `SENTINEL_SYNC_INTERVAL_S` | `15` | How often the background loop ingests CrowdSec's alerts into cases. `0` turns the loop off (cases then appear only through `POST /api/v1/sync`). **Reads never ingest**: no `GET` creates a case, evidence or an action; the case list is what the loop or an operator's sync stored. |
| `EDGE_SENTINEL_DEMO_SCENARIO` | `mixed` | Which fixture story to serve: `mixed` (benign, repeated, ambiguous and approval-required stories together) or `unavailable`, where the LAPI reads fail so every KPI reports `not read` instead of zero. Anything else falls back to `mixed`. |
| `REDEVOPS_LLM_BASE_URL` | _(unset)_ | Optional one-sentence narration on `triage`, inherited from the kernel. Unset — or a host the kernel will not treat as in-boundary — means **no model call at all**; the deterministic summary stands. Model id `REDEVOPS_LLM_MODEL`, bearer `OPENAI_API_KEY`. Nothing here reads an Anthropic key, and no model vendor is named by this app — see [Alert triage and the model boundary](#alert-triage-and-the-model-boundary). |

| `SENTINEL_PROTECTED_IPS`, `SENTINEL_HOST_IPS` | _(empty)_ | Comma-separated addresses/CIDRs that are never banned (in addition to this host, its gateway, the LAPI host and the requesting operator). |
| `SENTINEL_AUTHORIZATIONS_FILE` | _(empty)_ | Path to the operator's authorization file — the only input allowed to stand a scenario match down. Unset, unreadable (including non-UTF-8 or over 1 MiB) or invalid means **nothing** is authorized and every detection stands. `/api/v1/info` → `authorization.status` carries `content_digest` (the bytes in force) and `warnings` (e.g. a world-writable allowlist). Entries need a principal, a sourced `source`, a `source_scope` covering the alert's source address and may carry `expires_at`; see "The same contract in production". |
| `SENTINEL_BLOCK_ALLOW_NETWORKS` | _(empty)_ | CIDRs inside which private/reserved space may be banned. Loopback, link-local, multicast and unspecified space is never bannable. |
| `SENTINEL_ENFORCEMENT_PROBE` | off | Adds `GET /enforcement/<address>`: one word, whether a documentation address (RFC 5737, RFC 3849) has an active ban. It reads only, needs no sign-in, answers 404 for any other address and is never on with `EDGE_SENTINEL_DEMO`. `/health` reports it as `enforcement_probe`. It lets a quality check re-test an edge block. |
| `SENTINEL_BLOCK_ALLOW_WIDE_CIDR` | _(off)_ | Allow ranges wider than /24 (IPv4) or /64 (IPv6). |
| `SENTINEL_BLOCK_MAX_HOURS` | `168` | Cap for a ban duration. |
| `SENTINEL_STATE_DIR` | _(unset)_ | Directory for the durable approval state (atomic, private file). Unset keeps state in memory only; an unreadable file makes decisions and executions fail closed. |
| `CROWDSEC_MACHINE_ID`, `CROWDSEC_MACHINE_PASSWORD` | _(unset)_ | Optional CrowdSec watcher (machine) login. When both are set, alerts are read from the LAPI (`GET /v1/alerts`) and bans are written to it (`POST /v1/alerts` carrying the decision, `DELETE /v1/decisions` to lift) with a cached JWT, so no docker access is needed and a real LAPI accepts the write. Unset keeps the `cscli` alert path and the bouncer-key write path. |
| `SENTINEL_REQUIRE_AUTH` | _(unset)_ | Standalone profile. When truthy, every route except `/health` and `/readyz` needs the operator credential (HTTP Basic, 401 otherwise) and the app refuses to start without one. `/invoke` is not covered by this switch: the operator router authenticates it with `AGENTIC_OS_CONTROL_TOKEN` (503 when unset). Unset keeps the reference behaviour (reads open, execution authenticated). |
| `SENTINEL_UI` | _(unset)_ | When truthy, `GET /` redirects to the browser console at `/ui/` (framework-free static files, a strict Content-Security-Policy, no third-party asset). The standalone image sets it. Unset keeps the legacy dashboard unchanged. |
| `SENTINEL_TENANT` | _(unset)_ | The organisation name shown in the dashboard header, title and footer (80 characters at most). Unset shows no name: there is no default company. |
| `SENTINEL_REQUIRE_TWO_PERSON` | _(unset)_ | When truthy, the person who approved an action may not be the one who executes it (`/api/v1`; the reference routes keep their single-operator behaviour). |
### Alert triage and the model boundary

`triage` is deterministic: it counts active decisions and alerts, breaks them down by severity and names
the top scenarios. That output is complete by itself, and every executable action (`block_ip`,
`approve_block`) is a CrowdSec/`cscli` call that never passes through a model.

The optional one-sentence narration follows one path, and only one:

```
triage → core.triage(blurb=_llm_blurb) → agentic_os.app.llm.governed_text(
             classifications=(CUSTOMER_CONFIDENTIAL,))
         → the single endpoint derived from REDEVOPS_LLM_BASE_URL
```

- **No vendor key, no vendor name.** The app reads no `ANTHROPIC_API_KEY` and contains no provider
  endpoint of its own; an earlier helper that posted to a vendor API directly was replaced by the
  governed route, and `apps/edge-sentinel/test_llm_egress.py` fails if a direct model `POST`
  reappears. `OPENAI_API_KEY` is the bearer token sent to *your* endpoint because the wire format is
  OpenAI-compatible — it is not a subscription to that vendor.
- **One candidate, not a pool.** `governed_text` registers exactly one endpoint, labelled
  `self-hosted` / `IN_BOUNDARY`, so there is no external endpoint for this call to fall back to.
  `REDEVOPS_PRIVACY_MODE` still governs the rest of the kernel, but it cannot widen this call.
- **Fail-closed, in every direction.** Unset `REDEVOPS_LLM_BASE_URL`, a host that is not private,
  loopback or link-local (and not in `REDEVOPS_LLM_IN_BOUNDARY_HOSTS`), a refused route, a timeout or
  a transport error all return no narration; the summary stands and nothing is retried elsewhere. The
  kernel refuses to *label* a public host as in-boundary rather than issue a receipt that would claim it.
- **What actually goes out, when you enable it:** a one-sentence instruction plus up to six active
  decision values with their scenario and severity — real source addresses from your CrowdSec store,
  classified `CUSTOMER_CONFIDENTIAL`. That is why the routing label is verified rather than trusted.
- **Model identity.** `REDEVOPS_LLM_MODEL` (default `DeepSeek-V4-Flash`) is the identifier your
  endpoint is asked for. It names the request; it does not establish which model answered. This
  README makes no claim about any specific model or vendor.
- **What this does *not* promise.** Enabling narration sends data out of this process, over the network,
  to the endpoint you configured. Nothing here asserts that it stays on one machine, one datacentre or
  one jurisdiction — the boundary is *your* network boundary, and how that endpoint terminates TLS,
  authenticates, logs or retains what it receives is yours, not something this repository can verify.
  If you cannot route alert data there, leave `REDEVOPS_LLM_BASE_URL` unset: the app loses a sentence of
  prose and nothing else.

`REDEVOPS_LLM_SETTINGS_FILE` can hold the endpoint, model and a non-secret key reference instead of the
environment. The narration is read-only: it cannot block, unban or reach the Docker socket, and P9's
exposure and credential rules apply to it exactly as to every other route.



### Approval workflow

Anonymous visitors can preview a decision (`POST /api/cases/{id}/respond`): the result is simulated and nothing is recorded. A real decision needs the operator credentials, and the recorded actor is the authenticated principal. A request must belong to the case, an action can be decided only while awaiting approval (an approved action can still be withdrawn), and `POST /api/cases/{id}/execute` runs only an approved action, once. A failed execution can be retried with backoff up to five times; after that an operator re-approval resets the budget.

### Deployment note

With a machine (watcher) login configured (`CROWDSEC_MACHINE_ID` and `CROWDSEC_MACHINE_PASSWORD`) the sentinel reads alerts from the CrowdSec LAPI and writes bans to it over the LAPI, with no docker access; without one it shells out to `cscli` for alerts and writes bans with the bouncer key as before. See `/health` for the state-store status and `/readyz` for readiness.

## Endpoints

- `GET /health` → `{"status":"ok","core":"crowdsec","connected": <bool>}`
- `GET /readyz` → `{"ready": <bool>, "checks": {...}}`, 200 when the instance can serve and record decisions, 503 otherwise (unusable `SENTINEL_STATE_DIR`; in the production profile no `AGENTIC_OS_AUTHORITY_DB`).
- `GET /api/activity` → KPIs read from CrowdSec (active decisions, alerts 24h, unique source IPs, last
  event, plus the time of the read) + active decisions + alert feed + top scenarios, all from CrowdSec. Cached 10s.
- `GET /` → the MD3 SOC dashboard from the live data: a **status banner** first (a neutral "CrowdSec: N active decisions and M alerts, read at <time>" statement, or red when CrowdSec holds active decisions or is unreachable; it never claims all is well), **KPI tiles**, an
  **alert feed grouped by severity** with color pills, a **scenario bar meter**, and an
  **attack-sources / active-decisions table**. Header shows the `SENTINEL_TENANT` name when set, a
  "CrowdSec LAPI reachable" pill, a "read from the CrowdSec LAPI at <time>" badge, and an "Open CrowdSec metrics ↗" link.
- `POST /agent/run` with `{"action": ...}`:
  - `"block_ip"` `{ip}` → the **approval-gated** sensitive action. Returns
    `{"status":"pending_approval","summary":"block <ip>"}` — never auto-bans.
  - `"approve_block"` `{ip, duration?, reason?}` → the approved path: actually runs
    `cscli decisions add` to enforce the ban, then refreshes the dashboard cache. Without
    `SENTINEL_BLOCK_ENABLED` this route returns a **dry run**: the response says `Dry run: nothing was blocked`.
    Executing a real block from this route needs an operator credential and that enable flag.
  - `"triage"` → summarizes active decisions + alerts (severity mix, top scenarios); the summary is
    deterministic and complete on its own, and a one-sentence narration is appended only when a
    governed in-boundary model is configured (see below) — never an extra call to a vendor API.

## Docker access (least privilege)

Edge Sentinel does not need unrestricted Docker access, and the example above does not mount the Docker socket.

- **Decisions** are read over the CrowdSec LAPI with a bouncer key: no Docker access.
- **Alerts**: in this tree the alert feed is read with `cscli alerts list` through `docker exec` into the CrowdSec container (`core.fetch_alerts`). Without Docker access that read fails and the dashboard says "ALERT FEED UNAVAILABLE"; it is never shown as a quiet reading. Reading alerts from the LAPI with a watcher (machine) login needs no Docker access: set `CROWDSEC_MACHINE_ID` and `CROWDSEC_MACHINE_PASSWORD`.
- **Image and deployment scanning** from the chat is not available in the demo and is planned.
- If an operator turns on a container feature: never mount the raw socket into the app. Either run the scanners in a separate, isolated worker that holds the access and returns results, or put a restricted socket proxy in front of the daemon. The proxy is **operator-supplied**: Edge Sentinel does not ship or support one, and this describes a pattern. It must allow-list by method and path; for the features above that is `GET /_ping`; for the `cscli` alert read `GET /containers/<crowdsec container>/json`, `POST /containers/<crowdsec container>/exec`, `POST /exec/<id>/start`, `GET /exec/<id>/json` and `POST /exec/<id>/resize`; for listing containers `GET /containers/json` and `GET /containers/<name>/json`; for images `GET /images/<ref>/json` and, for scanners that read an image through the daemon, `GET /images/<ref>/get` (image export). Know the limits: a path allow-list does not inspect request bodies, so the exec endpoints let the caller run any command in that container (this is not read-only), `GET /containers/<name>/json` returns the container's environment, which may hold secrets, and `GET /images/<ref>/get` exports every layer of an image, which may include baked-in secrets.

## Authorization note

Note: basic permissions authorise the app INSTANCE, not callers: an instance with write grants lets every caller who can reach it write. See `docs/PERMISSIONS_MIGRATION.md` section 29.

## Standalone deployment

A reproducible multi-architecture image (`Dockerfile.standalone`), Docker Compose and Kubernetes/k3s manifests (`deploy/standalone/edge-sentinel`) and the install, authentication, backup and upgrade guide ([docs/standalone/edge-sentinel.md](../../docs/standalone/edge-sentinel.md)) run Edge Sentinel on its own, with sign-in required on every route. The reference `Dockerfile` in this directory is unchanged.

## The product API and local users (`/api/v1`)

`/api/v1/*` is the one API the browser UI, Projects/Sidekick and scripts use: events, decisions, cases with their evidence and replay proof, the action queue, attributable approvals bound to the action digest, execution receipts with the persisted read-back, a change feed, a history, and local users. Every route needs a credential in every profile. Users, roles (`viewer` < `operator` < `admin`) and sessions live in the same SQLite file as the history (`SENTINEL_STATE_DIR/sentinel.db`); the operator credential the deployment ships with becomes the first admin; `edge-sentinel users add|list|set-password|disable|enable` manages users from the command line. See [docs/standalone/edge-sentinel.md](../../docs/standalone/edge-sentinel.md).

### Investigating runtime batches

An operator can POST a JSON object containing a single `runtime_events` array to
`/api/v1/agent-events`. Send one complete timeline of 1–128 runtime-event/v10
envelopes per batch. Include the mission, session, source, actor and capability
and use consistent payload fields for tenant, operation ID and target.
Logical timestamps determine order. Equal timestamps cannot establish a prior
denial. Unscoped legacy events have weaker attribution. The route does not
join batches or poll a feed.

The response includes a timeline of evidence hashes, reported outcomes and
follow-up checks. Keep the original events in the authorized source system.
Only a fingerprint and the assessment summary enter the normal case store.
A verifier report in a caller-supplied batch cannot prove an effect. No response
action is staged or executed. A batch without findings returns a null case ID.

### Reviewing a supplied dependency fix

From the repository root, use
`PYTHONPATH=.:apps python -m edge-sentinel.patch_review requirements.txt < review.json`.
The JSON object supplies `package`, `current`, `fixed`, `rule`, `before`, `after`
and `tests`. Use an approved replacement and a single exact numeric pin.
Before and after reports require matching scope, engine_revision and
database_revision, complete coverage, an empty gap_reasons list, state done,
findings_total and findings with rule_id. Bind each report to its file's
artifact_sha256. The test receipt needs the candidate artifact_sha256, a
positive tests_run count and passed set to true.

Authenticate CI evidence separately. This offline comparison generates a diff
without writing the dependency file. A cleared rule still requires review of
compatibility, overlapping advisories, transitive dependencies and the full build.
The command never installs packages, invokes tests or deploys changes.

Run `PYTHONPATH=.:apps python -m edge-sentinel.memory_eval` for a leave-one-out
retrieval comparison on the existing labelled corpus. The supplemental arm only
fills rule abstentions. The retrieval-only arm removes the rule fallback from
the memory and fresh controls. Neither arm changes permissions or live detection.

For optional local ranking of previously approved fixes, add `--local-proposal`
before the file path and supply only `package`, `current` and an `approved`
array of numeric versions. Configure the governed gateway with REDEVOPS_LLM_BASE_URL set to http://127.0.0.1:11234/v1 and REDEVOPS_LLM_MODEL set to the local model ID. The model receives version
numbers only. Selection cannot establish compatibility or security. Recheck
the generated candidate with trusted evidence in the offline review step.

### Inspecting a Mission timeline across restarts

The existing sync loop can read a configured Mission service with the tenant-scoped
events projection. This requires persistent Sentinel history and a matching
Mission release. The operator-supplied batch route remains a separate, unverified
assessment. It cannot supply readback proof.

| Var | Meaning |
|-----|---------|
| `SENTINEL_MISSION_URL` | Trusted Mission service base. Use HTTPS or explicit loopback HTTP. No redirects. |
| `SENTINEL_MISSION_IDS` | Comma-separated mission IDs already authorized for this installation, up to 32. |
| `SENTINEL_MISSION_TENANT` | Expected tenant returned by the service. |
| `SENTINEL_MISSION_TOKEN` | Private tenant credential from the existing control plane. Use app settings. Never use a global admin credential. |

Enable only in an approved tenant deployment. Check the stored `runtime_sources`
in the info response after the background tick or explicit operator sync.
An empty list means no recorded source. Each tick reads at most 128 records per
mission. Compare cursor, head and last_success. An older producer, expired
credential or unreachable feed leaves coverage unresolved. GET requests do not
trigger synchronization. When changing installations retain a backup of the
history database and associated WAL using a consistent SQLite backup.

Case detail includes `runtime_timeline`. Pass its `next_cursor` as
`timeline_cursor` to continue, or return to page one after a revision change.
Pointers retain private provenance without command arguments, result bodies or
credentials. Revisions are available through case history. A supported finding
describes a sequence. A verified effect additionally requires the independent
operator receipt from an invocation bound to the same tenant, mission, node and
capability. Legacy unbound records stay inconclusive. No response action is
created. To roll back polling, remove its URL and restart. Keep the ledger and
the previous image available for replay.

### Next-release qualification

Use matching kernel and app revisions. The legacy stack image needs an explicit
`KERNEL_REF` for the synchronized commit with Mission receipt binding. The
standalone build uses the checkout. Preserve the running registry digest and
check a consistent state backup before changing the deployed image. Confirm
the credential mappings, declared exposure, auth failures for anonymous reads,
state volume ownership and startup health on a separate staging instance.
Retain existing deployment gates and rollback to the recorded image if checks fail.

Use the QA standalone Sentinel fixture profile with its approved loopback
target and frozen plan. Expect at most CORROBORATED. An absent enforcement
source must stay unavailable. Do not activate a provider or dispatch an
action for qualification. For the Projects interaction drill, build Projects
as described in `scripts/check_projects_sentinel_views.py` and run the script
from the kernel repository. It opens an isolated case, asks about selected
evidence, resumes the workspace and signs in separately to the native console.
Persist bookmarks with the existing writable Projects state directory
(`AGENTIC_OS_WRITES_DIR`). Without it, restart loses the bookmark. Keep browser
artifacts private. Check actual operation receipts separately from UI evidence.

For offline remediation and research see [repair review](REPAIR_REVIEW.md)
and [memory trials](MEMORY_TRIALS.md). These offline exercises leave policy unchanged.
