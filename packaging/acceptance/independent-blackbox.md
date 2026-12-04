# Independent black-box qualification (before signing)

Purpose. Everything else in `required_gates.json` was written, run and read by the team that wrote the product. This gate is a run by a party that does not use our test files, on the frozen unsigned installers, before anything is signed. `gate_retention.py --scope presign` (and `release`) requires its result.

## What "independent" means here, and what it does not

- The party does not run, read or reuse any file of `packaging/acceptance/`, any pack of the functional gate, or our harnesses. It works from the input package below and the installers.
- It does not share our implementation of the behaviour it checks: it observes the installed application through its screens, its documented ports and a stock MCP client, and writes its own checks.
- **Limit, stated plainly.** Our own sessions are all Claude. A Claude session, or a person who is handed our tests, is not independent. Independence is only as good as the party's separation from this team and its tools; the result records who the party is and what it says about its own independence, and the retention check cannot verify any of that. It checks that the statement exists, that the party says it did not use our test files, and that the result is bound to the right bytes and the right package.

## Input package

Built from the required case list in `required_gates.json` and the sha256 of every frozen unsigned installer:

```
python3 -I packaging/acceptance/gate_retention.py --print-blackbox-package --artifacts frozen.json > blackbox-package.json
```

`frozen.json` is `{"<variant>": "<sha256>", ...}` for the seven variants of the manifest. The package is those hashes and the case ids (B01 to B08: clean install, first start, an empty installation shows no sample data, register a document and ask, an agent's proposal waits for a person and is decided by one, the approval screens agree with what is waiting, stop/restart/upgrade keep data, uninstall). The party gets `blackbox-package.json`, the installers, and a plain statement of each case's intent. It is not given the test source, the packs or earlier results. Its digest is `sha256(blackbox-package.json)`.

## Result format

One file `result.json` (and `tested.json`) in `independent-blackbox/` of the manual evidence:

```json
{
  "schema": "redevops.blackbox-result/1",
  "package_sha256": "<sha256 of blackbox-package.json as received>",
  "party": {"name": "...", "organisation": "...", "used_our_tests": false, "independence_limits": "who they are, whether they ever saw our tests or product source, what they share with us"},
  "artifacts": [{"variant": "macos-arm64 (dmg)", "sha256": "<the installer they ran>"}],
  "cases": [{"variant": "macos-arm64 (dmg)", "case": "B01 install on a clean machine", "result": "pass", "evidence": ["screen recording or log file name"]}],
  "not_run": [],
  "started": "...", "finished": "..."
}
```

`result` is `pass`, `fail`, `blocked` or `not_run`. Anything but `pass` blocks. The check requires: every variant of the manifest, with its frozen sha256; every required case on every variant (exact list, no case may be dropped or replaced); the same package digest; the statement of independence; `used_our_tests` false. A failing case is a finding for the product team, not something to retry until it passes.

## What is enforced and what is procedural

Enforced by `gate_retention.py`: that the result exists for the `presign` and `release` scopes; that it names the hashes `--artifacts` names (a rebuilt installer is a different artifact and fails the match); that every required case is present and `pass`; that the package digest is the one rebuilt from the same inputs.

Enforced by the signing and publication code: the pre-sign record (`packaging/signing/PRESIGN-RECORD.md`) carries this result's sha256 and package digest, and `presign_record.py verify` is run by the macOS signing script, both Windows signing workflows and `release-publish`; each refuses without a record that is signed by the release key, names the installer being signed, and contains this result.

Procedural only: that the party really is separate from the team, that it did not receive our tests, that it performed each case as it says, who may change the verifier and the workflows (branch protection and review), and the owner's key.

## Results are evidence of this build only

The result is bound to the hashes of the frozen unsigned installers. A rebuild of the same commit has other bytes and needs its own independent run; the signed files have other bytes again, and their own evidence (`binds: signed-installer` gates).
