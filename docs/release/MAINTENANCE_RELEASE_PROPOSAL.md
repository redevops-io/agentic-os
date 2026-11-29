# Authorizing a maintenance release of a release line (proposal, for the owner's decision)

Status: PROPOSAL. Nothing described here is applied. No repository setting, workflow or tag has been changed because of it. The container patch 0.6.2 is built and rehearsed but not published, and waits for this decision.

## 1. The problem, with the facts

- `.github/workflows/oci-release.yml` (since commit 2a1c8302) builds only a tag whose commit is contained in `main`, and it runs from the tag's own copy of the workflow.
- The release line `release/0.6.0` holds `v0.6.0` and `v0.6.1`. `v0.6.1` is not an ancestor of `main` (the two diverged on 2026-11-01; the release-state record of 2026-11-13 counts 55 commits on `main` and 432 on the line). A patch of `v0.6.1` therefore cannot satisfy the guard.
- The 0.6.1 images were not built that way. They were built by run 43470192221, an earlier version of the workflow dispatched **from `main`** that checked out the release tag (`refs/tags/<ref>`) and refused any other dispatch ref.
- `main` is protected: eight required status checks (`pytest`, `native core (windows-latest)`, `native core (macos-15)`, `import every module (windows-latest)`, `import every module (macos-15)`, `gitleaks`, `docs`, `authorization-seam`), a pull request required (0 approving reviews, stale reviews dismissed), no force-push, no deletion, applied to administrators too.
- `release/0.6.0` is **not** protected (`protected: false`; the protection API answers 404). Several workflow comments call it "the protected branch" (`release-publish.yml`, and the old wording of `oci-release.yml`); that wording is not true today.
- Consequence: "the commit is contained in `release/0.6.0`" proves nothing about review. Widening the guard to it, as the closed PR #932 did, would make anyone who can push to that branch a publisher of signed images.

## 2. Requirement

An unprotected branch must not be a trusted publication source. A patch to a release line must be authorized either by a branch that is protected like `main`, or by a narrow, explicit, per-release authorization that does not depend on the branch.

## 3. Option A: protect the release line like `main`, and make the workflow verify it

**Setting.** A repository ruleset for `release/*` (so future lines are covered) with exactly the rules `main` has: restrict deletions, block force pushes, require a pull request (0 approvals, dismiss stale reviews), require the same eight status checks, no bypass actors (administrators included). I would not add rules `main` does not have (reviews, signed commits) without your decision, so that "equivalent to `main`" stays literally true.

**Workflow.** The containment check accepts a commit contained in `main`, or contained in a branch `release/*` for which `GET /repos/{repo}/rules/branches/{branch}` lists the four rule types and the same required-check contexts as `main`. An API error, a missing rule or a different context set refuses the build (fail closed). The branch is not trusted by name; its protection is checked at run time.

**Cost and risk.** It changes policy for the whole line: direct pushes to `release/0.6.0` stop (every merge in the 2026-11-29 session went through a pull request, but I have not audited older history for direct pushes). The same eight checks must be green on every PR to the line (they are today). A single maintainer can still merge their own pull request, exactly as on `main`. It also makes the existing "protected branch release/0.6.0" wording true for `release-publish.yml`.

## 4. Option B: a narrow, explicitly authorized maintenance-release mechanism

Reuse the way 0.6.1 was actually published: the **trusted code is `main`'s workflow**, not whatever the tag contains.

**Workflow** `oci-maintenance-release.yml` on `main`, dispatch only:
1. Dispatched from `refs/heads/main` (refused otherwise). Inputs: `base_tag` (an already published release tag, here `v0.6.1`), `ref` (the new tag, here `v0.6.2`), `confirm` (`PUBLISH <ref> FROM <base_tag>`).
2. A GitHub Environment `maintenance-release` with you as the required reviewer: the run waits for your approval, which records the per-release authorization in the Actions history.
3. `ref`'s commit is a descendant of `base_tag`, and `git diff --name-only base_tag..ref` is a subset of an allowlist: `Dockerfile`, `Dockerfile.projects`, `packaging/oci-constraints/**`, `scripts/release/oci_prepare.sh`. Any other path refuses the build. (The workflow file is not in the allowlist: it runs from `main`.)
4. The Dockerfile base is digest-pinned (the existing lint), and after the build the image's installed Python packages are compared with the constraints file; any difference refuses signing.
5. The existing steps are unchanged: refuse to overwrite an existing tag, multi-arch build, SBOM, max provenance, keyless cosign by digest (index and each architecture), build-provenance attestation, vulnerability report.

**Signing identity** is `.../oci-maintenance-release.yml@refs/heads/main`; the verification instructions for consumers name it. 0.6.1's identity (`oci-release.yml@refs/heads/main` at the time) is unchanged.

**Cost.** New workflow code on `main` needs review; the environment must be created and you must be its reviewer (a repository-settings action only you can take); the allowlist must be maintained. No change to branch policy.

## 5. Recommendation

- **For 0.6.2: Option B.** It needs nothing from branch policy, mirrors how 0.6.1 was published, and records an explicit approval for this one release. It authorizes only a diff that cannot change the application.
- **Separately, Option A** as hardening of the line: `release/0.6.0` is where signed desktop releases are tagged and where the signing pins live, so protecting it is worthwhile regardless of 0.6.2. The two options do not exclude each other.

I will not change repository settings, create the environment, or merge workflow changes until you choose.

## 6. How the 0.6.2 build will be run, once authorized

1. Immediately before the final build, re-check `python:3.12-slim` for the `libzstd1` fix (`CVE-2026-124851`, fixed in Debian trixie-security as `1.5.7+dfsg-1+deb13u1`). If the base carries it, re-pin the digest and rerun the rehearsal. If not, build with the verified digest already pinned and record `libzstd1` as an open residual with the date and result of the check. The build is not delayed for it.
2. Gates before dispatch: the tracked `scripts/release/oci_prepare.sh` passes unmodified; the installed Python package set equals the 0.6.1 constraints; all files of the installed `agentic_os` package are byte-identical to 0.6.1; per-architecture digests reproduce on a clean rebuild; no secrets in layers or history.
3. After the build: cosign verify (index and each architecture), `gh attestation verify`, an anonymous pull, a smoke run, a Trivy comparison with 0.6.1, and the residual-findings record updated. Existing `0.6.1` tags are never moved.
