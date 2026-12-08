# Contract figures in the installed desktop app

`facts_ui.mjs` drives the installed app (the sidecar that the launcher's "Start & open" runs, and the Projects UI it serves) in a real
browser and checks what a person sees about contract figures. `fixtures.py` builds the folders it registers.

## What it checks

| Area | Rows |
|---|---|
| Mechanics | the installed service starts in a throwaway profile, the browser signs in with the one-time link, every fixture folder registers through the product routes, Sidekick answers through the real box, screenshots in light, dark and 400 px |
| Statuses | in force, deleted, superseded (line), conditional, conflicted, unresolved, incomplete and not stated, in the reply (`contract_facts`), in each quoted line's status (the line must be quoted) and on the screen (badge, accessible name, a current value only where the status allows one); each public and pack case records one outcome, correct (the expected figure is in force), wrong (another figure in the same unit is in force) or withheld, comparing whole values with their units ("USD 1,500" is never 15) and converting only exactly (3 years = 36 months, 2 weeks = 14 days); each case is scored by its slot: the case's slot hints (`expect.facts[].any`) are matched, after NFC and case folding, against each reply figure's slot label and term (every figure counts separately, keyed by its slot_ref, so two figures with one label both count). The hints are each expected fact's `slot` where the case names it, else its phrases (`result.json` records which). In that slot the case is correct when the expected figure is the sole current value, and wrong when any other value, an unreadable one, a unit with no exact conversion (another currency, months against days) or a deletion is current there (a case expecting a deletion is correct when the slot is deleted). Figures of other slots do not count, except that one of the case's `wrong_figures` makes it wrong when it is current in the case's own slot or in a figure with no label or term of its own (reported as `matched_wrong_figures`); in another recognised slot it is that slot's business and is only reported (`cross_slot_figures`). A wrong figure is matched within the type of the case's unit: a currency against any currency, a percentage against a percentage, a duration only after an exact conversion; in a value that is not one readable figure, only when the value names that type (a month or year word for months, a currency mark for money) and is not a date, by any number in it, digits or words. Abstain cases are scored in their slot too. A case whose hints match no slot of the reply is scored strictly, every current figure counting, and `result.json` lists it (`strict_fallback_cases`) so a hint can be added, and abstain cases may show nothing current. The gate (P-aggregate) is per dataset: zero wrong, and the correct count at least the baseline P5 measured (owner decision D-A4, no regression), read from `AA_DA4_BASELINE` whose sha256 must equal `AA_DA4_BASELINE_SHA256` and the digest committed in `rows.json` (`da4_baseline_sha256`); every dataset it names must be measured, floors that are all zero are refused, and a missing or mismatched baseline fails the gate, and blanket withholding never passes |
| Analysis reasons | `model_not_used` (no model), `model_unavailable` (an authorized endpoint that does not answer), `unconfirmed` (a model's proposal), `model_negative` (a model's "no change" reading), `truncated` (a document over the extraction limit), and `timeout` and `not_processed` on the fault-injection test build (its `POST /api/test/fact-faults`); each one withholds the figure, with the reason in the reply and in words on the screen. Negative control: the production build has no such route (404/405, or the app's default-deny 403 "has no authorization policy"), and asking it for a fault withholds nothing. `truncated` is now withheld for the whole answer as `not_indexed` (a file of the folder was not read) |
| Provenance | a clause added by the app beside a chosen superseded line; a model's proposal listed with its model id and version, never as the current value |
| Confirmation | review (every field shown); a request without the session and one with a wrong CSRF token are refused by the local gate (`auth_required`, `csrf_invalid`); an agent's bearer is stopped by the gate too (the same check), and the agent gateway offers no capability that decides a figure; a person who is not the owner does not exist on the desktop (UNSUPPORTED, allow-listed: a hosted check); none of them leaves a record; a stale card is refused with `stale`; confirm and reject (well-formed records; the confirmed value in force; the original not made current); decisions raced in parallel pairs behind one barrier (one winner per proposal; the loser `already_decided`, or `stale` only if the resolution changed); confirming every proposal never makes a conflicted, unresolved or incompletely read figure current (each guarded figure confirmed at least once, or declined by the app: `can_decide` false, or a refusal code listed in `rows.json` `guard_decline_codes`); invalidation after the document changes, followed by Sidekick, a connected agent and the export (`POST /api/knowledge/answer-export`) |
| Accessibility | axe (WCAG 2 A/AA, no serious or critical violation) in light and dark and the 400 px check on the answer, the proposal list, the review dialog and the invalidation notice; the accessibility tree of the Sidekick panel is saved |
| Documents and permissions | a new version of an amendment, read after the folder is connected again (and what is shown before that); an agent reads nothing until allowed (an empty result), reads only its folders, sees the amended figure only when it may read both folders, loses a withdrawn folder at once, is refused after it is disconnected; a removed folder is not quoted |
| Consistency | for every figure, status, value and reasons agree between Sidekick's closest passages, Sidekick with a model, the screen, a connected agent's `knowledge.search` and the export of document answers |
| Restart | the service stops when its stdin closes, starts again in the same profile, folders register again, every figure and every decision record is the same as before |

Each scenario registers only its own folders, so retrieval and contract families never mix fixtures. The whole session's server errors,
failed requests (from the page and from direct requests) and console errors are collected and must be none (row M-09). Each row has a time
budget.

## Row statuses and modes

* `PASS`, `FAIL`.
* `ABSENT`: the build does not offer what the row checks (no `contract_facts` in replies, no contract-figure section, no `fact_confirmation`
  or `answer_export` in `/api/desktop`).
* `UNSUPPORTED`: the row cannot be exercised on this target; the reason is recorded.

`--mode dryrun` passes when the mechanics, document, permission and restart rows pass; ABSENT rows are expected.

`--mode qualify` passes only when:
* every row listed in `rows.json` ran (and every row of an extra `--pack` folder), and none failed or was ABSENT;
* no row was UNSUPPORTED unless `qualify_allowlist.json` lists it with its id, the exact reason the run recorded and the owner who decided it
  (C-unauthorized-person, a hosted-only check; and the rows of the model-proposal and confirmation lifecycle, with the reason "release
  build has no model proposer; confirmation lifecycle covered by library/UI tests with a fake proposer". The driver records that reason
  only after it measured that the build proposes nothing: with a model authorized, every fact of an unread document reports
  `model_not_used`). The security rows (C-unauthorized-anonymous, -csrf, -agent, C-guard) and every S row are never allow-listed and never
  host-gated: without a proposal they act on a fabricated decision for a real fact (or the guarded slots' own cards) and need a refusal
  (4xx, or a card that cannot be decided) with no record written and no guarded figure made current;
* the model was `replay` or `live`, never `stub`, and it received no prompt the replay does not hold (`model-prompts-unrecognised.json` is empty);
* every `live_gate` row used the live local Qwen for its line choices, and every `live_gate_exempt` row made no model call;
* `AA_MODEL_QWEN_ID` was given (and matches the replay and the live endpoint);
* each build is pinned by its own build manifest (`--build-manifest`, `--fault-build-manifest`: the sidecar sha256, commit and version
  written when it was built; a digest taken from the file under test is a measurement, never a pin): the installed binary matches its
  manifest, and the fault test build has the production build's commit and version but a different binary;
* the fixtures are the ones generated in this run (`--fixtures-sha256`; `result.json` records the digest);
* P-aggregate passed: every dataset the D-A4 baseline names was measured, with zero wrong and the correct count at least its baseline (below).
  A baseline whose floors are all zero is refused unless it records `zero_floors_accepted` `{by, why}`, both non-empty; wrong > 0 is
  refused either way. The committed `da4_baseline_public.json` (the public pack measured through the library at Context Runtime v0.7.1 /
  runtime-contracts v0.3.20, rules only, frozen clock) is such a baseline: 0 correct, 0 wrong, 5 withheld, 1 abstained.

What a run could not do itself is named in the verdict, never folded into QUALIFIED: `QUALIFIED_EXCEPT_LIVE_GATE` (CI, see below) and
`QUALIFIED_EXCEPT_HOSTED_CHECKS`, or both. A hosted run covers the allow-listed hosted-only rows only through its result file
(`AA_HOSTED_RESULT`) matching its pinned sha256 (`AA_HOSTED_RESULT_SHA256`, which must equal `rows.json` `hosted_result_sha256`): a qualify run
with the replay or live model, verdict QUALIFIED or QUALIFIED_EXCEPT_LIVE_GATE, each covered row listed once and PASS, and the same app
(commit and version, both present, from its build-manifest pin).

`result.json` also records what judged the run: the harness commit (qualify requires it, and a clean tree for the harness, `waits.mjs` and the public pack), the sha256 of `rows.json`, the
allow-list, `facts_ui.mjs` and `lib.mjs`, and where the production build manifest came from (`--build-manifest-source "native-packaging run
<id> artifact <name> sha256 <digest>"`: a packaging run's artefact, downloaded by run id, never a hand-written file).

## The model

`AA_MODEL` chooses what answers the app's model calls. Every row records which one it used.

* `stub` (default, dry runs only): chooses lines for the line-choosing prompt and refuses every other prompt with an error (it never invents
  a reading).
* `replay`: recorded, sanitized answers of the real local model, looked up by P5's own cache key, the pinned function
  `context_runtime.contracts.relations.request_key` (nothing else is imported; context-runtime at P5's commit, `AA_PYTHON`). That key covers
  the document, the model (root, artifact digest, served revision), the inference configuration, `max_tokens`, the prompt version, the
  verifier version and the exact request. A request does not carry its document's hash, so one long-lived `python -I key_helper.py` computes
  the key for each document the replay was recorded from and answers the one key the replay holds (none, or more than one, refuses the
  request). `--model-replay <dir>` holds `index.json`: `{"model": "<Qwen id>", "key_function": "context_runtime.contracts.relations:request_key",
  "model_root", "artifact_digest", "model_revision", "source_run": "<the run that recorded it>", "records": {"<key>": {"file": "<name>",
  "sha256": "<digest>", "document_sha": "<the document's sha256>"}}, "manifest_sha256": "<digest of the canonical records>"}`, and one
  `{"content": ...}` file per record. A build with no model proposer makes no reading requests: its replay
  (`replay-no-proposer/`) has no records and must say so with `"no_reading_requests": true`; any other empty replay is refused. The manifest digest covers the identity fields (model, source_run, model_root, artifact_digest,
  model_revision, key_function) and every record. The model must be the Qwen id (and the live endpoint's, when one is set), every digest
  must match, and in qualify the manifest digest must equal both `AA_MODEL_REPLAY_MANIFEST` and the digest committed in `rows.json`
  (`replay_manifest_sha256`). A request made with another temperature, seed, thinking setting, response format or model name than Context
  Runtime's `INFERENCE_CONFIG` and the recorded model is refused. A request with no record is refused and
  listed. Every fact and decision record must name the verifier `rows.json` pins (`verifier_version`, "verifier-qc").
* Line-choosing prompts come from agentic-os's own answer model: the endpoint the person authorized under model egress. The driver
  authorizes only its own proxy there and checks that it is the one endpoint serving questions. The recordings do not hold these prompts.
  With `AA_MODEL_LIVE_URL` set, the proxy forwards them to the approved endpoint, and the rows listed under `live_gate` in `rows.json` must
  show that they were answered there.
* `live`: requests are forwarded to `AA_MODEL_LIVE_URL`, which must be exactly the approved endpoint `AA_MODEL_LIVE_ENDPOINT` (host:port, an
  IP literal; the model itself, with no gateway and no fallback). Its `/v1/models` must list only Qwen models. Ports 8010 and 8011, which fall
  back to Grok, are always refused, and redirects are refused. A row counts as answered live only for a 2xx chat completion whose response
  names the Qwen model. `result.json` records the endpoint.
* `AA_LIVE_GATE=host` (CI only: refused unless `GITHUB_ACTIONS=true`): the `live_gate` rows and the rows that depend on them are recorded
  `HOST-GATE` and not run. The best verdict is then `QUALIFIED_EXCEPT_LIVE_GATE`. The final qualification needs that and a host-runner run
  with the live endpoint.

The timeout and not_processed rows run on the fault-injection test build: the same source built with
`REDEVOPS_TEST_FAULT_BUILD=1 packaging/build-sidecar.sh`, passed as `--fault-sidecar <path>` with `--fault-build-id`. It has its own profile,
and the fault is set through its `POST /api/test/fact-faults`. `result.json` records, for each build, its id, the sha256 of its binary
(checked against the pinned one) and its version (from the package: `AA_APP_VERSION`, `AA_FAULT_APP_VERSION`).

## Fixtures

`python fixtures.py <dir> [--pack DIR ...]` writes `<dir>/folders/<id>/` and `<dir>/fixtures.json`. Three sources only:

* generated contract families (each status and reason), with the wording Context Runtime's rules read. Lines carry the decision's labels
  (history is `not_currently_applicable`; a withheld fact's values are `candidate`). A family whose decision is withheld (amended and
  restated) expects no value; a side letter that changes nothing (gen-negative) leaves the fee in force; a folder with a file that was
  not read (too large, unreadable) withholds the whole answer as `not_indexed` before any model call;
* the legal folders of the public functional pack (`../functional_pack`, cases marked `public_safe`);
* further packs given with `--pack`, laid out like the functional pack.

The sealed blind set (`~/qualification/desktop-next/blind-amendments-v1`, plus any folders added with `AA_SEALED_DIRS`) is kept out by
identity, not by name (`sealed_guard.py`): a pack or output that is, lies in or contains it is refused whatever its spelling (letter case,
firmlink, a link to it or to a folder inside it), checked along the path, along its realpath, and along the real ancestors of the opened
folder (walked through `..` descriptors, which a race cannot redirect). A pack is read through directory descriptors without following
links, any file with more than one hard link is refused, and everything is written through descriptors of the output folder and checked
again afterwards; the output folder itself is made only after its parent passed every check. The sealed root is found from the account's
own home (the password database), never from `$HOME`. A missing sealed root, or a filesystem with zero or unstable inode numbers, stops the
run (`AA_SEALED_ABSENT_OK=1` is honoured only on a CI runner, `GITHUB_ACTIONS=true`). Pack names are datasets and may not be reserved words (compared without letter case); two fixtures with the same id are refused. Packs are named datasets: `--pack NAME=DIR`. A `--pack` that is missing, has no `cases/legal`, or does not
contribute every one of its cases is refused. `tests/test_installed_facts_fixtures.py` covers these with stand-in folders.

## Running it

Local target (macOS, Linux, or Windows with Git Bash), with Playwright and axe-core installed under `$PW_ROOT`:

```
python packaging/acceptance/installed_facts/fixtures.py facts-fixtures [--pack NAME=DIR ...]
node packaging/acceptance/installed_facts/facts_ui.mjs --sidecar <installed redevops-sidecar> --fixtures facts-fixtures --out facts-evidence --mode dryrun
```

`AA_BROWSER=webkit` runs the same scenarios in WebKit. The candidate acceptance workflow (`desktop-candidate-acceptance.yml`) runs it on every
installer variant (`installed_facts_mode`). In qualify it also builds the fault-injection test build from the packaging run's commit,
installs context-runtime at `installed_facts_context_runtime_ref` for the key helper, and takes the replay (`installed_facts_model_replay`,
`installed_facts_replay_manifest`, `installed_facts_qwen_id`) and the D-A4 baseline (`installed_facts_da4_baseline` and its sha256). The step never stops the job
(continue-on-error, so every other step keeps its own condition); it runs with every pack the baseline names (`installed_facts_packs`; the packaging run's build manifest as the production pin; the
fixtures digest; the hosted result), and in qualify a last step fails the job unless the verdict is
QUALIFIED or QUALIFIED_EXCEPT_ with only LIVE_GATE and HOSTED_CHECKS named: the live-gate rows (and the rows that depend on them) run on
the host runners, and the final qualification needs both.

### Remote target (controller protocol)

With `--controller "<command>"` the service runs on another machine. The driver calls the command with one verb and its arguments:

| Verb | Does | Prints |
|---|---|---|
| `start '<json env>' [production\|fault]` | starts the installed service (or the fault-injection test build) in a throwaway profile with these extra variables, and records its process ids | `{"url", "docs_root", "sep", "platform", "variant", "model_host"?}` |
| `stop` | closes the service's stdin, by the recorded process id, and fails if it is still running after 40 s | |
| `log` | prints the service's output | the log |
| `push <local dir>` | copies the fixture folders into `docs_root` | |
| `write <relative path>` | writes stdin to that file under `docs_root` | |
| `read <absolute path>` | prints the file (an agent's token file) | |

The browser reaches `url` from the driver's machine. Model rows need `model_host` (the driver's address as seen from the target) and
`AA_MODEL_BIND` set to that address; otherwise they are UNSUPPORTED (and qualify fails).

## Evidence

`<out>/result.json` (every row with its model, the verdict and why, rows that never ran, the build's features, the platform, every collected
error), `screens/*.png` (the page, and the last answer whole), `axe-*.json`, `aria-sidekick-answer.txt`, `consistency.json`,
`model-prompts-unrecognised.json` and `service.log` (sign-in codes removed).
