# Combined install: Projects + redevops-qa + Edge Sentinel

One Docker host, three products, wired through the **supported** activation: Projects starts with
`AGENTIC_OS_PRODUCTS` pointing at a registry file, and registers exactly what that file lists — no code
flags, no per-product forks. The Sentinel + CrowdSec services are the published standalone stack
(`deploy/standalone/edge-sentinel`, brought up by its own documented bootstrap); this directory adds only
the two consumers and the identity wiring between them.

```
┌ Projects ────────────┐        ┌ Edge Sentinel ─┐   ┌ CrowdSec ┐
│  UI · Sidekick ·      │  GETs  │  cases · bans   │──▶  LAPI    │
│  approval cards       │───────▶│  approvals      │   └──────────┘
└─────────┬─────────────┘        └─────────────────┘
          │  runs · evidence · approval cards (bearer)
          ▼
┌ redevops-qa ──────────┐
│  plans · bundles      │
└───────────────────────┘
```

## Two ways to install

**A single pull (`compose.bundle.yml` / `ghcr.io/redevops-io/redevops-ts`).** All four services (Projects,
redevops-qa, Edge Sentinel, CrowdSec) as one OCI artifact — no file-based secret or config, every credential a
plain environment variable (see `compose.bundle.yml`'s header for why). Still needs this one script (or its
logic reproduced by hand) for the one-time CrowdSec credential registration and the Projects↔Sentinel actor
link, which no compose file can express:

```sh
git clone --branch v0.4.34 https://github.com/redevops-io/agentic-os.git && cd agentic-os/deploy/combined
./bundle-bootstrap.sh      # generates every credential into .env.bundle, pulls the bundle, wires and verifies it
./bundle-smoke.sh          # checks it end to end, including a QA run approved through Projects
./bundle-loop.sh           # the finding loop: a failed QA run -> an Edge Sentinel case -> decision and re-test in Projects -> case closed on a verified pass
./bundle-remediation.sh    # the same loop with a real remediation: an edge block approved and executed through Projects, re-tested against the live Edge Sentinel
```

**Verify the bundle before installing it.** Signed bundles start with the next version published by the
`oci-redevops-ts` workflow; the commands below apply from that version on. With
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 3 and the GitHub CLI, resolve the tag
to a digest once, then verify that digest:

```sh
BUNDLE_TAG=0.0.0   # replace with the version you are installing
DIGEST="$(docker buildx imagetools inspect "ghcr.io/redevops-io/redevops-ts:${BUNDLE_TAG}" --format '{{.Manifest.Digest}}')"
cosign verify "ghcr.io/redevops-io/redevops-ts@${DIGEST}" \
  --certificate-identity 'https://github.com/redevops-io/agentic-os/.github/workflows/oci-redevops-ts.yml@refs/heads/main' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
gh attestation verify "oci://ghcr.io/redevops-io/redevops-ts@${DIGEST}" --repo redevops-io/agentic-os \
  --signer-workflow redevops-io/agentic-os/.github/workflows/oci-redevops-ts.yml
```

Stop if either command fails. To install exactly what you verified, name the digest instead of the tag:

```sh
BUNDLE_COMPOSE="docker compose -f oci://ghcr.io/redevops-io/redevops-ts@${DIGEST} --project-directory . --env-file .env.bundle" ./bundle-bootstrap.sh
```

The signature covers the compose application, including the digest it pins for every image. It does not
check those images' own signatures.

**Only version tags are releases.** The publishing run pushes under a `staging-` tag first and puts the version
tag on that same digest after it has signed, verified and smoke-tested it. A `staging-` tag is not a release, even where its
signature verifies; neither are the `sha256-` tags, which hold signatures and attestations. Install by a version
tag, verified as above.

redevops-qa and Edge Sentinel are the **same published images** as their own standalone installs
(`ghcr.io/redevops-io/redevops-qa`, `ghcr.io/redevops-io/edge-sentinel`) — this bundle only adds Projects/Sidekick
and the wiring between all three; it does not rebuild or replace either. Projects ships under its own
independent `bundle-*` tag (`ghcr.io/redevops-io/redevops-projects:bundle-<version>`), versioned separately from
both agentic-os's `vX.Y.Z` release line and from redevops-qa's/Edge Sentinel's own release lines — publishing a
new bundle version never requires cutting a release of any of them.

**The file-secrets install below (`compose.yml`).** Builds Projects from a checkout instead of pulling a
published image, and uses Compose `secrets: file:` for every credential. Use this when you want to build
Projects from source, or need the full combined-install release gate's exact path (`combined-install-e2e.yml`
below exercises this one, not the bundle).

---

## Install (file-secrets, built from a checkout)

Prerequisites: Docker with Compose v2 (Docker Desktop on macOS works, incl. Apple Silicon — see
Limitations), `curl`, `python3` on the host, and ~4 GB free RAM. From a checkout of this repository:

```sh
cd deploy/combined
./bootstrap.sh      # idempotent; generates every secret, builds Projects, brings all four services up,
                    # links the Projects operator to a named Sentinel user, and ends with a health pass
./smoke.sh          # checks every claim below against the running stack (one demo QA run; read-only otherwise)
```

To run two combined installs side by side, give each its own `SENTINEL_PROJECT`/`SENTINEL_NETWORK`/ports in
`.env`.

## What you get

| Surface | Where | Sign-in |
|---|---|---|
| Projects UI (approval cards: Today, Missions) | `http://127.0.0.1:8787/` | `operator` / password in `secrets/operator_basic` after the colon |
| Sidekick chat (product tools listed for the session) | Projects UI → chat | needs a model endpoint: `REDEVOPS_LLM_BASE_URL` / `REDEVOPS_LLM_MODEL` in the Projects environment |
| Edge Sentinel UI | `http://127.0.0.1:8203/` | `operator` / `../standalone/edge-sentinel/secrets/operator_password` |
| redevops-qa UI | `http://127.0.0.1:8080/ui/` | `admin` / password in `secrets/qa_admin_password` (more users: `docker compose exec redevops-qa redevops-qa-service users add`) |
| Product links inside Projects | each product's `ui_url` | deep links are built by the adapters from the registry origin |

Health of the wiring: `curl -u operator:… http://127.0.0.1:8787/api/products` lists both products with
`ready`, `capabilities` and `approval_secret` — that endpoint is what `bootstrap.sh` waits on and what
`smoke.sh` asserts.

## Restart · teardown

```sh
docker compose restart projects        # everything else is stateful and stays up
docker compose down                    # stop; data stays (qa-data volume, sentinel volumes)
./smoke.sh --teardown                  # stop BOTH stacks and remove their volumes
rm -rf secrets .env products.yaml      # forget the install (secrets never leave this directory)
```

## How the products are bound (nothing here is magic)

- **`products.yaml`** (copied from `products.yaml.example`) is the only activation input; bootstrap validates
  it inside the projects image before starting anything (`agentic_os.products.registry.load_registry`).
- **Shared approval secret**: the same value sits in Projects, QA and Sentinel (bootstrap copies, never
  re-rolls it), because a per-click approval token is only as good as the signature all three verify with.
  A mismatch is not fatal — approvals simply stay staged (fail-closed).
- **Actor identity**: the browser operator (`projects:<user>`) is linked to a **named** Sentinel user, so a
  ban approved "in Projects" is auditable as a person in Sentinel's own records. Approvals remain gated:
  bans are dry-run until `SENTINEL_BLOCK_ENABLED=1` is set upstream in the standalone stack.
- **Service credentials** are files under `./secrets/`, mounted read-only (bootstrap `chmod 0444`s them after
  generation — Compose bind-mounts `file:` secrets and the product containers run as unprivileged uids, so on
  Linux anything stricter crash-loops the containers; the same mode Compose's own secret store uses). QA's
  service token lives in `.env` per its published compose contract. **Single-tenant host assumed**: local
  users of the host can read these files, same as the loopback topology already assumes.

## Limitations (stated, not smoothed over)

- **arm64 hosts (Apple Silicon with Docker Desktop, arm64 Linux)**: from redevops-qa 0.6.6 (bundle 0.1.9) the QA
  image runs its lanes natively on linux/arm64, with its own pinned Chromium, and the bundle asks for the host's
  own architecture. Bundles up to 0.1.8 pinned the amd64 image: lanes there ran emulated or not at all, and an
  emulated pass is not native-ARM64 evidence.
  The **approval round trip QA → Sentinel** is exercised on Linux installs only: the callback routing that
  scope needs is not satisfied by Docker Desktop's bridge networking on macOS. Everything `smoke.sh` checks
  was verified working on macOS Docker Desktop (Apple Silicon) and gates on Linux CI.
- The QA capabilities reachable here are exactly what the published service advertises; where it answers
  "unavailable" (e.g. the ui-audit profile on 0.6.3), Projects shows it as unavailable — by design.
- This is a **loopback demo-class** topology like the standalone pages: publish only to networks you control.

## Release gate

`.github/workflows/combined-install-e2e.yml` runs this exact `bootstrap.sh` + `smoke.sh` path on a clean
runner (Linux) for every change under `deploy/` or `Dockerfile.projects`, nightly, and on demand. A failure
there means the combined claim is false and the claim, not the test, gets withdrawn.