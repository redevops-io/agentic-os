# Contract figures in the installed desktop app

`facts_ui.mjs` drives the installed app (the sidecar that the launcher's "Start & open" runs, and the Projects UI it serves) in a real
browser and checks what a person sees about contract figures. `fixtures.py` builds the folders it registers.

## What it checks

| Area | Rows |
|---|---|
| Mechanics | the installed service starts in a throwaway profile, the browser signs in with the one-time link, every fixture folder registers through the product routes, Sidekick answers through the real box, screenshots in light, dark and 400 px |
| Statuses | in force, deleted, superseded (line), conditional, conflicted, unresolved, incomplete and not stated, in the reply (`contract_facts`), in each quoted line's status and on the screen (badge, accessible name, no current value unless the status allows one); the public pack's legal folders never show a superseded figure as current |
| Analysis reasons | `model_not_used` (no model), `model_unavailable` (an authorized endpoint that does not answer), `unconfirmed` and `model_negative` (a model that proposes or answers "no change"), `truncated` (a document over the extraction limit); `timeout` and `not_processed` are reported UNSUPPORTED until the app offers a fault control for them |
| Provenance | a clause added by the app beside a chosen superseded line; a model's proposal listed with its model, never as the current value |
| Confirmation | review, confirm, reject (the original figure is not made current), a stale digest, two decisions at once, an agent that tries to decide, invalidation after the document changes |
| Accessibility | axe (WCAG 2 A/AA, no serious or critical violation) in light and dark; the accessibility tree of the Sidekick panel is saved |
| Documents and permissions | a new version of an amendment, read after the folder is connected again (and what is shown before that); an agent reads nothing until allowed, reads only its folders, loses a withdrawn folder at once, is refused after it is disconnected; a removed folder is not quoted |
| Consistency | status, value and reasons agree between Sidekick's closest passages, Sidekick with a model, the screen, a connected agent's `knowledge.search` and the export of document answers (when the build offers one) |
| Restart | the service stops when its stdin closes, starts again in the same profile, folders register again, every figure and every confirmation is the same as before |

Each scenario registers only its own folders, so retrieval and contract families never mix fixtures.

## Row statuses and modes

* `PASS`, `FAIL`.
* `ABSENT`: the build does not offer what the row checks (no `contract_facts` in replies, no contract-figure section, no `fact_confirmation`
  in `/api/desktop`, no reading prompt sent to the model).
* `UNSUPPORTED`: the row cannot be exercised on this target; the reason is recorded.

`--mode dryrun` passes when the mechanics, document, permission and restart rows pass; ABSENT rows are expected. `--mode qualify` passes only when no
row fails and no row is ABSENT.

## Fixtures

`python fixtures.py <dir> [--pack DIR ...]` writes `<dir>/folders/<id>/` and `<dir>/fixtures.json`. Three sources only:

* generated contract families (each status and reason), with the wording Context Runtime's rules read;
* the legal folders of the public functional pack (`../functional_pack`, cases marked `public_safe`);
* further packs given with `--pack`, laid out like the functional pack. A path containing `blind` is refused.

## Running it

Local target (macOS, Linux, or Windows with Git Bash), with Playwright and axe-core installed under `$PW_ROOT`:

```
python packaging/acceptance/installed_facts/fixtures.py facts-fixtures
node packaging/acceptance/installed_facts/facts_ui.mjs --sidecar <installed redevops-sidecar> --fixtures facts-fixtures --out facts-evidence --mode dryrun
```

`AA_BROWSER=webkit` runs the same scenarios in WebKit. The candidate acceptance workflow (`desktop-candidate-acceptance.yml`) runs it on every
installer variant with the input `installed_facts_mode`.

### Remote target (controller protocol)

With `--controller "<command>"` the service runs on another machine. The driver calls the command with one verb and its arguments:

| Verb | Does | Prints |
|---|---|---|
| `start '<json env>'` | starts the installed service in a throwaway profile with these extra variables | `{"url", "docs_root", "sep", "platform", "model_host"?}` |
| `stop` | closes the service's stdin and fails if it is still running after 40 s | |
| `push <local dir>` | copies the fixture folders into `docs_root` | |
| `write <relative path>` | writes stdin to that file under `docs_root` | |
| `read <absolute path>` | prints the file (an agent's token file) | |

The browser reaches `url` from the driver's machine. Model rows need `model_host` (the driver's address as seen from the target) and
`AA_MODEL_BIND` set to that address; otherwise they are UNSUPPORTED.

## Evidence

`<out>/result.json` (every row, the build's features, the platform), `screens/*.png` (the page, and the last answer whole),
`axe-answer-*.json`, `aria-sidekick-answer.txt`, `consistency.json`, `model-prompts-unrecognised.json` (reading prompts the model stub did not
recognise) and `service.log` (sign-in codes removed).
