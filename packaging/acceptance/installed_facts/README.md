# Contract figures in the installed desktop app

`facts_ui.mjs` drives the installed app (the sidecar that the launcher's "Start & open" runs, and the Projects UI it serves) in a real
browser and checks what a person sees about contract figures. `fixtures.py` builds the folders it registers.

## What it checks

| Area | Rows |
|---|---|
| Mechanics | the installed service starts in a throwaway profile, the browser signs in with the one-time link, every fixture folder registers through the product routes, Sidekick answers through the real box, screenshots in light, dark and 400 px |
| Statuses | in force, deleted, superseded (line), conditional, conflicted, unresolved, incomplete and not stated, in the reply (`contract_facts`), in each quoted line's status (the line must be quoted) and on the screen (badge, accessible name, a current value only where the status allows one); in the public pack's legal folders the expected figure is quoted and no superseded figure is shown as current |
| Analysis reasons | `model_not_used` (no model), `model_unavailable` (an authorized endpoint that does not answer), `unconfirmed` (a model's proposal), `model_negative` (a model's "no change" reading), `truncated` (a document over the extraction limit), `timeout` and `not_processed` (the app's test-only fault control, named by `AA_FACT_FAULT_ENV`): each one withholds the figure, with the reason in the reply and in words on the screen |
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
* no row was UNSUPPORTED unless `qualify_allowlist.json` lists it (the list is empty; an entry needs the owner's decision);
* the model was `replay` or `live`, never `stub`, and it received no prompt the replay does not hold (`model-prompts-unrecognised.json` is empty).

## The model

`AA_MODEL` chooses what answers the app's model calls. Every row records which one it used.

* `stub` (default, dry runs only): chooses lines for the line-choosing prompt and refuses every other prompt with an error (it never invents
  a reading).
* `replay`: recorded, sanitized answers of the real local model. `--model-replay <dir>` holds `index.json`
  (`{"model": "<model id>", "records": {"<key>": "<file>"}}`) and one `{"content": ...}` file per record. The key is the SHA-256 of the
  canonical JSON of the request's `model` and `messages`. A request with no record is refused and listed.
* `live`: requests are forwarded to `AA_MODEL_LIVE_URL`, which must be a local address whose `/v1/models` lists a Qwen model and no Grok
  model; ports in `AA_MODEL_DENY_PORTS` are refused.

## Fixtures

`python fixtures.py <dir> [--pack DIR ...]` writes `<dir>/folders/<id>/` and `<dir>/fixtures.json`. Three sources only:

* generated contract families (each status and reason), with the wording Context Runtime's rules read;
* the legal folders of the public functional pack (`../functional_pack`, cases marked `public_safe`);
* further packs given with `--pack`, laid out like the functional pack.

The sealed blind set is refused by its real path (`AA_SEALED_DIRS`, default `~/qualification/desktop-next/blind-amendments-v1`): a pack
that is it, lies in it or contains it is refused before anything is written, and so is any symbolic link in a pack, a case id that is not a
plain name, a docs folder that resolves outside its pack, and an output directory that is the home folder, a filesystem root, a link or
part of the sealed set. `tests/test_installed_facts_fixtures.py` covers these with stand-in folders.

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
| `start '<json env>'` | starts the installed service in a throwaway profile with these extra variables, and records its process ids | `{"url", "docs_root", "sep", "platform", "model_host"?}` |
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
