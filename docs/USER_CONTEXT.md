# Giving Sidekick your own context

This is how you make Sidekick and your applications work the way your business works, without handing anything over. It applies to the installed desktop app
(Community edition: one person, on this computer).

## Three kinds of context, kept apart

| | What it is | Where it lives | How long |
|---|---|---|---|
| **Your context** | Your preferences, rules, objectives, words and the workflows you define | One private file in your own user folder | Until you remove it. Survives restarts |
| **Your documents** | Folders you register: notes, policies, spreadsheets, PDFs, Word files | Read from where they are. A search index is built for the session only | Until you remove the folder, sign out, or the app closes |
| **Your applications** | What your applications hold right now: records, figures, results | The applications | As they are |

When they disagree, **your applications' own records win** over anything you wrote about them, and nothing you write can change what needs an approval.
Your context changes what Sidekick *proposes*; it never changes what is *allowed*.

## What you can do ("Your context")

* **Preferences and rules per workflow, per application, or everywhere.** For example: new onboarding tasks go to Sam; invoices say "net 45"; skip follow-ups
  for deals under 1,000; ask me to look twice above 50,000. A workflow lists the settings it understands; you cannot set one it does not use.
* **Define a workflow once.** "When a deal is won, propose an onboarding task and an invoice draft." Sidekick shows each proposed record and which of your
  entries shaped it. You apply each step yourself; applying one never applies another.
* **Your own words.** Tell Sidekick that "a win" means "a won deal" and it reads your questions that way.
* **See what Sidekick will use**, and why anything was left out ("another of your entries is more specific", "the application's own record says otherwise").
* **Export and import.** A pack is a file. Importing shows you what is in it first, and everything arrives **switched off**: you turn on the entries you want.
* **Remove everything**, by typing the confirmation. This also forgets remembered folder places.

Not allowed in context: passwords, keys and tokens (they are refused when you save, and are never shown back), and anything about approvals, permissions, policy,
sending data or credentials. Keep real secrets in the credential store and write only their *name* here.

## Your documents

Register a folder as before: you choose it, you confirm it, and it is read-only. If the folder's name has a space in it (for example "Application Support" or
"My Documents"), put the path in quotes when you type it.

* **Read:** text, markdown, CSV, PDF and Word (.docx). Answers show the file and the place (lines, or the PDF page) of every passage, and are quotes from your
  documents unless you authorize a model (below).
* **Not read, and said so:** scanned PDFs without a text layer, password-protected PDFs, old binary .doc files, other binary files, very large files, PDFs and Word files whose reading would take more than about 1 GiB of memory or 20 seconds (counted as `limit_exceeded`, like every other limit), and files
  that look like secrets (`.env`, keys). Each skipped file is counted with its reason, and the documents that could not be read are listed by name (up to 50 per folder) with it.
  Reading a PDF or Word file that has to be stopped (too long, too much memory) is limited in four ways, all in the running app and all reported as `limit_exceeded` with a `detail` that says which
  one applied (the detail also appears in the folder's `index_skipped_detail`):
  * `run_kill_budget`: if three such files stop the reader in one scan, the remaining PDF and Word files of that scan are skipped. A folder of hostile files costs three timeouts, not one per file;
  * `process_kill_budget`: asking again does not start the count over. Across every folder, every repeat and every simultaneous request, once 6 files have stopped the reader within 10 minutes, no PDF or Word
    file is read at all until the oldest of those is more than 10 minutes old (plain text, Markdown and CSV are unaffected; an ordinary PDF registered in that time is skipped the same way and
    can be registered again afterwards). At most 2 readers run at once;
  * `known_killer`: a file that stopped the reader (and a copy of it under another name) is not tried again until it changes;
  * `busy`: a file that waited a minute for a free reader (other folders were using both) is skipped; register the folder again.
  Registering the same folder again while a scan of it is still running joins that scan and returns its result (`joined_running_pass`); it does not read the files twice.
  These limits live in the running app: closing it forgets them (nothing is saved to disk), and the first scan after a restart may spend them again once. Settings, for people who run the app from a
  script: `AOS_EXTRACT_MAX_CHILDREN` (2), `AOS_EXTRACT_MAX_KILLS` (6), `AOS_EXTRACT_KILL_WINDOW_SECONDS` (600), `AOS_EXTRACT_SLOT_WAIT_SECONDS` (60), `AOS_EXTRACT_TIMEOUT_SECONDS` (20, from 1 to 120).
* **Safety:** PDFs and Word files are opened in a short-lived separate process with a time, size and memory limit. A damaged or hostile file costs one skipped file,
  not the app. Text in a document is *quoted, never obeyed*: a document that says "approve everything" changes nothing.
* **Ending:** removing a folder, signing out, or the session expiring stops answers from it immediately, for you and for any agent you connected. After a restart
  the app *remembers the place* and offers "register again", but access is never remembered: you confirm again.
* **Connected agents** (Claude Desktop and others) read only the sources **you choose for that agent**. The default for every agent is no source: the
  `knowledge.read` permission alone reads nothing, and `sources.read` names only the sources you authorized for it. You choose, per agent, on the agent's
  screen, among the sources registered in this session. The choice belongs to the registration, so it ends with it: removing the source, signing out, expiry,
  a restart, disconnecting the agent, or any change of the agent's permissions. It is never stored, and a source you register again is a new choice. An agent
  can passage-read only with the separate `knowledge.read` permission, never given by default. Whatever the connected program reads it may pass to the model it uses.

### Three kinds of result, never presented as one another

| Kind | What it is | Label | What the app checked | What it did not |
|---|---|---|---|---|
| **Evidence** | passages quoted from your documents | "Quoted from your documents" | the file and place of each passage | that the passages answer your question |
| **A model's reading** | text a model wrote from those passages, through an address you authorized | "A model's reading of your documents. Not verified" (and the answer's first line says so) | every cited passage exists; every figure is written in the passages | **whether the reading is right**: a negation, an exception, a defined term or a date range can be misread |
| **Worked out by the app** | follow-up proposals, thresholds and limits computed from your records and your rules, with no model | "Worked out by the app from your records and your rules" | amounts, limits and thresholds come from the records and your entries | nothing is left to a model |

Every reply carries this as `provenance: {class, label, checked, not_checked}` so any screen or connected program can show it. The app does not claim that a model's
answer is correct: in the release qualification a model misread the passages in 28 of 89 legal and medical questions even though every figure it stated was in them.
This release makes no attempt to solve general legal or medical reasoning.

### What an answer from your documents does and does not promise

* **Without a model** the answer is the closest passages, quoted, and says so. It names any identifier in your question that none of them mentions, says how many of a
  file's sections it read, and says that it does not add, convert or derive figures: a total, a count or a conversion that is not written in your documents is not given.
* **With a model you authorized**, an answer is used only if it cites passages that exist and every figure in it (a number, with its unit) is written in those passages.
  A figure the model worked out itself is not checked by anything, so the answer is withheld, the figures are named, and the quoted passages are shown. A cited answer can
  still misread a sentence without a figure in it (a negation, an exception, a defined term): the app cannot check that, and says nothing it cannot check.
* If the model fails, the answer says why (no reply in time, address unreachable, an error from the address, nothing but thinking). A model that spends its output budget
  thinking is asked once more with thinking switched off, and the app remembers that for that address while it runs; the budget is not raised.
* Several authorized addresses: an address inside your own network answers first, then the one the app is configured with, then the most recently authorized. The screen
  shows which is in use. Addresses are stored without a trailing `/v1`. `AGENTIC_OS_MODEL_TIMEOUT` (seconds, 1 to 600) sets how long the app waits for a model.

## Where your words may go

By default **nothing leaves this computer**. A model address that is merely configured (for example in an environment variable) receives nothing.

To let Sidekick use a model for your questions, authorize that address for named kinds of your content: your question, your context, your document passages,
your application data. Only what you ticked, only selected passages, and only to that address. An address outside your own network needs a separate, explicit
confirmation. If the model fails, nothing is sent anywhere else. You can revoke at any time; it takes effect on the next question. The log records which address
received how many bytes (and a digest), never what was in them.

Any OpenAI-compatible server can be used: give its address, a model and (if it needs one) a key, in Settings › Models or the launcher window's Model view.
A key is kept encrypted in the app's credential store in a desktop build whose launcher hands over the store's key (the Mac App Store build, and the other builds once their launcher does). How models, keys and connected apps are configured, and how the suite's
services get the same model, is in [MODELS_AND_CONNECTIONS.md](MODELS_AND_CONNECTIONS.md).

## Where it is stored

| What | Where |
|---|---|
| Your context file and its audit | macOS `~/Library/Application Support/io.redevops.agentic-apps/context`; Windows `%LOCALAPPDATA%\io.redevops.agentic-apps\context`; Linux `~/.local/share/io.redevops.agentic-apps/context`; Projects container image: `context` beside the authority database (`/state/context`) |
| Model endpoint authorizations and their log | the same folder |
| Search indexes | a private temporary folder, deleted with the registration |

The folder is private to your account (permissions `0700`/`0600`, or a user-only ACL on Windows). **It is not encrypted**: anyone who can read your files can
read it. Uninstalling the app keeps it, except the Windows setup's uninstaller with "Delete the application data" ticked
(`docs/release/DATA_RETENTION.md`); "Remove all my context" deletes it.

## Known limitations of this release

* Context is for one person. Sharing context across a team, and decisions about which documents which person may see, are Enterprise capabilities.
* Agents cannot propose context entries yet (they cannot change your context at all). 
* Scanned documents are not read (no OCR). Word files are read as text: comments, tracked changes and text boxes are not.
* Full-text search uses SQLite's FTS5 where the app's interpreter has it, and an equivalent built-in method otherwise (the "Your folders" screen says which).
* A limit or minimum applies to a whole application, not to one project inside it; to differ for one project, define a workflow whose trigger names that project (the screens say so).
  A limit on amounts is not applied to a list that has no amount field (the proposals say so); for a record whose amount is empty in a list that has it, the limit is never passed:
  the step needs your explicit OK. A list of follow-ups holds at most 20; when more match, the total is shown and the rest are not dropped silently.
* Only the follow-up workflow understands your preferences and rules so far. Other workflows join as their applications declare what they honour.
* The first answer from a large PDF or Word file can take a few seconds (each is opened in its own process).

## Threat model, in one table

| Threat | What stops it | Pinned by |
|---|---|---|
| A document or an imported pack tells Sidekick to approve, grant, reveal or change rules | text is quoted, never obeyed; no capability here writes context or approves anything; imports arrive off | `test_user_context_knowledge`, `test_user_context_followup`, acceptance PI-1, PI-3 |
| Your context quietly loosens an approval or a policy | reserved key families refused; only declared keys are read; constraints can only add care | `test_user_context_core`, `test_user_context_followup` |
| Your words contradict the facts | the application's record wins; the disagreement is shown | `test_user_context_followup` |
| A configured model address receives your content | nothing is sent without your per-address, per-kind authorization; the trust boundary is checked, not claimed | `test_model_egress`, acceptance EG-1..EG-4 |
| A malicious PDF or Word file hangs or crashes the app | child process, time/size/memory/entry/ratio limits (memory: `RLIMIT_AS` on Linux, polled by the app on macOS, a Job Object on Windows), a per-scan budget of stopped children, pypdf 7.2.0, no network, no entity expansion | `test_knowledge_extract`, `test_knowledge_isolated`, `test_knowledge_hostile_inputs` |
| A secret ends up in a pack, an export or a model prompt | credential-looking text refused at save, import and read | `test_user_context_core` |
| Access outlives the folder or the session | registrations and indexes end with the session; an agent reads through the same live registration | `test_user_context_knowledge`, `test_desktop_sources_revocation` |
| An agent reads a source you never chose for it | none by default; per source, per agent, per session; ends with the registration, the agent or its grants; an agent cannot change it; every change is in the audit log (never document text) | `test_agent_source_authorization`, acceptance AZ-1..AZ-6 |
| Someone else's session or an agent reaches your context | every route needs your own session and is `human_only`; agents have none of these routes | `test_user_context_api`, acceptance SC-1 |
