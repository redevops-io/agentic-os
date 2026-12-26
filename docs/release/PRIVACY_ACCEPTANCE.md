# Accepting reviewed findings in published assets (privacy watch)

The scheduled watch `publication-privacy-watch` (`scripts/release/publish.py watch`) scans every public release asset. Some of our
own assets have findings that are reviewed and accepted rather than removed: git archives of our public repositories at recorded
commits (test fixtures, documentation placeholders, example addresses, images) and notices tars carrying upstream authors' copyright
texts. Owner decision 2026-12-26 (Option A): an asset passes only through an owner-signed record that names it by sha256 with its
exact findings. Nothing is activated before the owner has verified each private denylist finding.

**Inactive until signed.** With no record committed, the watch works exactly as before. A record is
`packaging/release/privacy-acceptance/<tag>.json` with its detached signature `<tag>.json.sig`. Neither file is ever written by
automation.

## What the watch checks

The watch takes an asset as accepted only when all of these hold:

- the signature verifies with `ssh-keygen -Y verify`, namespace `redevops-legal-decision@v1`, by a key in
  `packaging/legal-allowed-signers` whose fingerprint `packaging/distribution-gate.json` lists. This is the legal-decision signer and
  the same check the legal gate uses. The release key is refused.
- the record is for this tag and repository.
- GitHub's digest of the asset and the downloaded bytes both equal the recorded sha256.
- the scan finds exactly the recorded count for every rule, and exactly the recorded `identity.denylist` locations.

Anything else fails the watch loudly and sets nothing aside:

- an unsigned record;
- a bad signature;
- a record for another tag;
- a changed digest;
- a new, extra or missing finding;
- `denylist_verified_by_owner` not `true`;
- a record that names an installer, a JSON asset, the notes page or a file a source index lists.

The full rules are in `scripts/release/privacy_acceptance.py`.

Denylist locations appear in the record and in every CI log only as fingerprints: an HMAC of the member path and line, under a
key derived from the private list. In a public repository or log, a path and line would point at the term in a public file. Only the
owner's local report (step 1) shows the paths. That report never runs in CI, because Actions artifacts of a public repository can be
downloaded by any signed-in user.

With the denylist loaded (as in every CI run), public output holds only file labels, rule identifiers and counts:
- a file is printed as a label of its bytes, `sha256:<first 16 hex of its sha256>`, or `asset-id:<n>` for a GitHub asset without a
  digest; never by its name;
- a finding inside an archive is printed as `<label>![member path withheld]`, for every member; no member path and no line.

Withholding only the names or paths that hold a listed term would show anyone who compares the public log with a scan of their own
which one holds it, and printing them would print the term. Names and exact paths are for a trusted machine only: the denylist report
(step 1), and a local scan without `--denylist` for the other rules. Do not paste that output into a public place or an agent session.
An acceptance record compares counts per rule and denylist fingerprints and names assets by name and sha256, so the labels do not
change it: `propose --release` gives the names back.

## The owner's steps

Work in a clean checkout of `main`, on your own machine. `<tag>` is one release, for example `r0prime-v0.1.12`. `<list>` is your
private denylist file, the same one the CI secret was made from (`privacy_scan.py encode-denylist <list> | gh secret set
PRIVACY_DENYLIST`). The fingerprints match only if the terms are the same.

1. **Generate the denylist locations report (local, owner only).**

   ```sh
   python3 -I scripts/release/publish.py denylist-report --repo redevops-io/agentic-os \
     --tag r0prime-v0.1.12 --tag railsapps-0.1.12-edge-r11-r12-sources \
     --denylist <list> --out ~/privacy-denylist-locations.tsv
   ```

   Nothing of the locations is printed. The file (mode 0600) has one row per location:
   `tag, asset, sha256, member, line, rule, count, fingerprint`. In the `member` column, `[raw]` is the pass over an archive's own
   bytes (no line), and `[member name]` or `[tar header]` mark a member's name or header. Do not commit, upload or paste this file.

2. **Verify each finding.** For every row, open that member of the public asset (`tar -xOf <asset> <member> | sed -n '<line>p'`)
   and check, with your list, that the match is acceptable: an upstream author's text, a fixture or a placeholder, not a leak.
   If any row is a real leak, stop. Do not sign: that asset needs a new release without the data.

3. **Generate the proposal.** Use the report of a CI watch run. It holds the fingerprints computed with the CI secret, which are
   exactly what the watch will compare. Dispatch the watch for the release, or take the artifact of the last scheduled run:

   ```sh
   gh workflow run publication-privacy-watch.yml --repo redevops-io/agentic-os --ref main -f release_tag=r0prime-v0.1.12
   gh run download <run id> --repo redevops-io/agentic-os -n privacy-watch -D ~/watch-r0prime
   gh api repos/redevops-io/agentic-os/releases/tags/r0prime-v0.1.12 > ~/watch-r0prime/release.json
   python3 -I scripts/release/privacy_acceptance.py propose --report ~/watch-r0prime/privacy_watch.json \
     --release ~/watch-r0prime/release.json \
     --tag r0prime-v0.1.12 --out packaging/release/privacy-acceptance/r0prime-v0.1.12.json
   ```

   The watch report labels files (see above); `--release` maps each label back to the asset of that release with the same sha256.

   The proposal is UNSIGNED and inactive. Its `NOTE` lines say what it left out, and why.

4. **Review the proposal.** Check each entry:
   - the asset name and sha256 are the ones in your report;
   - every `findings` count is one you accept;
   - every `denylist_locations` fingerprint is one of the rows you verified in step 2;
   - the `reason`. For `public-git-archive`, the repository must be public and the commit must be the one the archive holds. For
     `upstream-copyright-texts`, `source_index` must name the linux-bundle-sources index of the release; replace any `CHOOSE: ...`
     value with one index name.

   Remove any entry you do not accept: its findings stay findings. The watch checks that each git archive's repository and commit are
   the ones the release's application-sources index gives.

5. **Set the attestation.** Set `"denylist_verified_by_owner": true` on each entry whose every denylist location you verified in
   step 2, and only there. An entry left `false` makes the whole record refused.

6. **Sign** with your legal-decision key (never the release key), from the repository root:

   ```sh
   ssh-keygen -Y sign -f <legal-decision private key, or its .pub when the key is in ssh-agent> \
     -n redevops-legal-decision@v1 packaging/release/privacy-acceptance/r0prime-v0.1.12.json
   python3 -I scripts/release/privacy_acceptance.py verify --tag r0prime-v0.1.12
   ```

   The first command writes `r0prime-v0.1.12.json.sig`. `verify` checks the signature and the structure offline. The watch also
   compares the digests, counts and locations.

7. **Commit by pull request.** Commit exactly the two files, `<tag>.json` and `<tag>.json.sig`, on a branch, and open a pull
   request to `main`. After the merge, dispatch the watch for the release (step 3, first command). Its log lists each asset as
   `ACCEPTED <asset> sha256 <digest>`. Any other line fails the watch, as before.

To withdraw an acceptance, delete both files by pull request. Any change to a recorded asset (a new upload under the same name, a new
finding, a scanner change that finds more) makes the watch fail until a new record is reviewed and signed.
