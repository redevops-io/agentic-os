# Contract figures in the installed desktop app

`facts_ui.mjs` drives the installed app (the sidecar that the launcher's "Start & open" runs, and the Projects UI it serves) in a real
browser and checks what a person sees about contract figures. `fixtures.py` builds the folders it registers.

## What it checks

| Area | Rows |
|---|---|
| Mechanics | the installed service starts in a throwaway profile, the browser signs in with the one-time link, every fixture folder registers through the product routes, Sidekick answers through the real box, screenshots in light, dark and 400 px |
| Statuses | in force, deleted, superseded (line), conditional, conflicted, unresolved, incomplete and not stated, in the reply (`contract_facts`), in each quoted line's status (the line must be quoted) and on the screen (badge, accessible name, a current value only where the status allows one); each public and pack case records one outcome, correct (the expected figure is in force), wrong (another figure is in force) or withheld, and abstain cases may show nothing current. The gate (P-aggregate) is aggregate: zero wrong, and the correct count at least the coverage floor for these datasets (`public_pack_coverage_floor` in `rows.json`; while it is not set the gate fails); blanket withholding never passes |
| Analysis reasons | `model_not_used` (no model), `model_unavailable` (an authorized endpoint that does not answer), `unconfirmed` (a model's proposal), `model_negative` (a model's "no change" reading), `truncated` (a document over the extraction limit), `timeout` and `not_processed` (the qualification build variant with its compiled-in fault flag): each one withholds the figure, with the reason in the reply and in words on the screen |
| Provenance | a clause added by the app beside a chosen superseded line; a model's proposal listed with its model id and version, never as the current value |
| Confirmation | review (every field shown); refusal of a request without the session, with a wrong CSRF token, from a connected agent and from a person who is not the owner, each leaving no record; a stale card refused with code `stale`; confirm and reject (well-formed records; the original figure is not made current); two decisions at once (exactly one recorded); confirming every proposal never makes a conflicted, unresolved or incompletely read figure current; invalidation after the document changes, followed by Sidekick, a connected agent and the export |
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
* no row was UNSUPPORTED unless `qualify_allowlist.json` lists it with its id, the exact reason the run recorded and the owner who decided it (the list is empty);
* the model was `replay` or `live`, never `stub`, and it received no prompt the replay does not hold (`model-prompts-unrecognised.json` is empty);
* every `live_gate` row used the live local Qwen for its line choices, and `--build-id` was given.

## The model

`AA_MODEL` chooses what answers the app's model calls. Every row records which one it used.

* `stub` (default, dry runs only): chooses lines for the line-choosing prompt and refuses every other prompt with an error (it never invents
  a reading).
* `replay`: recorded, sanitized answers of the real local model, looked up by P5's own cache key, the pinned function
  `context_runtime.contracts.relations.request_key` (nothing else is imported). One long-lived `python -I key_helper.py` computes the keys.
  `--model-replay <dir>` holds `index.json`: `{"model": "<Qwen id>", "key_function": "context_runtime.contracts.relations:request_key",
  "source_run": "<the run that recorded it>", "records": {"<key>": {"file": "<name>", "sha256": "<digest>"}}, "manifest_sha256": "<digest of
  the canonical records>"}`, and one `{"content": ...}` file per record. The model must be the Qwen id (and the live endpoint's, when one is
  set), and every digest must match. A request with no record is refused and listed.
* Line-choosing prompts come from agentic-os's own answer model: the endpoint the person authorized under model egress. The driver
  authorizes only its own proxy there and checks that it is the one endpoint serving questions. The recordings do not hold these prompts.
  With `AA_MODEL_LIVE_URL` set, the proxy forwards them to the approved endpoint, and the rows listed under `live_gate` in `rows.json` must
  show that they were answered there.
* `live`: requests are forwarded to `AA_MODEL_LIVE_URL`, which must be exactly the approved endpoint `AA_MODEL_LIVE_ENDPOINT` (host:port, an
  IP literal; the model itself, with no gateway and no fallback). Its `/v1/models` must list only Qwen models. Ports 8010 and 8011, which fall
  back to Grok, are always refused, and redirects are refused. A row counts as answered live only for a 2xx chat completion whose response
  names the Qwen model. `result.json` records the endpoint.
* `AA_LIVE_GATE=host` (CI): the `live_gate` rows are recorded `HOST-GATE` and not run. The best verdict is then
  `QUALIFIED_EXCEPT_LIVE_GATE`. The final qualification needs that and a host-runner run with the live endpoint.

The timeout and not_processed rows run on the qualification build variant, identical to the production build but for a compiled-in fault
flag: `--fault-sidecar <path>` (or the controller's `fault` variant), with `--build-id` and `--fault-build-id`. The variant has its own
profile. `result.json` records, for each build, its id, the digest of its binary and the version it reports. `AA_FACT_FAULT_ENV` stands for
how that build is told which fault to make until the control is named.

## Fixtures

`python fixtures.py <dir> [--pack DIR ...]` writes `<dir>/folders/<id>/` and `<dir>/fixtures.json`. Three sources only:

* generated contract families (each status and reason), with the wording Context Runtime's rules read;
* the legal folders of the public functional pack (`../functional_pack`, cases marked `public_safe`);
* further packs given with `--pack`, laid out like the functional pack.

The sealed blind set (`~/qualification/desktop-next/blind-amendments-v1`, plus any folders added with `AA_SEALED_DIRS`) is kept out by
identity, not by name (`sealed_guard.py`): a pack or output that is, lies in or contains it is refused whatever its spelling (letter case,
firmlink, link). A pack is read through directory descriptors without following links, and any file with more than one hard link is
refused. The copy is made file by file and checked again afterwards. A `--pack` that is missing, has no `cases/legal`, or does not
contribute every one of its cases is refused. `tests/test_installed_facts_fixtures.py` covers these with stand-in folders.

## Running it

Local target (macOS, Linux, or Windows with Git Bash), with Playwright and axe-core installed under `$PW_ROOT`:

```
python packaging/acceptance/installed_facts/fixtures.py facts-fixtures
node packaging/acceptance/installed_facts/facts_ui.mjs --sidecar <installed redevops-sidecar> --fixtures facts-fixtures --out facts-evidence --mode dryrun
```

`AA_BROWSER=webkit` runs the same scenarios in WebKit. The candidate acceptance workflow (`desktop-candidate-acceptance.yml`) runs it on every
installer variant with the inputs `installed_facts_mode` and `installed_facts_model_replay`; in qualify the step is a gate and a last step
fails the job unless the verdict is QUALIFIED.

### Remote target (controller protocol)

With `--controller "<command>"` the service runs on another machine. The driver calls the command with one verb and its arguments:

| Verb | Does | Prints |
|---|---|---|
| `start '<json env>' [production\|fault]` | starts the installed service (or the qualification build variant) in a throwaway profile with these extra variables, and records its process ids | `{"url", "docs_root", "sep", "platform", "variant", "model_host"?}` |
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
