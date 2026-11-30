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
* **Not read, and said so:** scanned PDFs without a text layer, password-protected PDFs, old binary .doc files, other binary files, very large files, and files
  that look like secrets (`.env`, keys). Each skipped file is counted with its reason.
* **Safety:** PDFs and Word files are opened in a short-lived separate process with a time and size limit. A damaged or hostile file costs one skipped file,
  not the app. Text in a document is *quoted, never obeyed*: a document that says "approve everything" changes nothing.
* **Ending:** removing a folder, signing out, or the session expiring stops answers from it immediately, for you and for any agent you connected. After a restart
  the app *remembers the place* and offers "register again", but access is never remembered: you confirm again.
* **Connected agents** (Claude Desktop and others) can find the *names* of your sources with `sources.read`. They can read *passages* only if you give that agent
  the separate `knowledge.read` permission, which is never given by default. Whatever the connected program reads it may pass to the model it uses.

## Where your words may go

By default **nothing leaves this computer**. A model address that is merely configured (for example in an environment variable) receives nothing.

To let Sidekick use a model for your questions, authorize that address for named kinds of your content: your question, your context, your document passages,
your application data. Only what you ticked, only selected passages, and only to that address. An address outside your own network needs a separate, explicit
confirmation. If the model fails, nothing is sent anywhere else. You can revoke at any time; it takes effect on the next question. The log records which address
received how many bytes (and a digest), never what was in them.

## Where it is stored

| What | Where |
|---|---|
| Your context file and its audit | macOS `~/Library/Application Support/io.redevops.agentic-apps/context`; Windows `%LOCALAPPDATA%\io.redevops.agentic-apps\context`; Linux `~/.local/share/io.redevops.agentic-apps/context` |
| Model endpoint authorizations and their log | the same folder |
| Search indexes | a private temporary folder, deleted with the registration |

The folder is private to your account (permissions `0700`/`0600`, or a user-only ACL on Windows). **It is not encrypted**: anyone who can read your files can
read it. Uninstalling the app keeps it; "Remove all my context" deletes it.

## Known limitations of this release

* Context is for one person. Sharing context across a team, and decisions about which documents which person may see, are Enterprise capabilities.
* Agents cannot propose context entries yet (they cannot change your context at all). 
* Scanned documents are not read (no OCR). Word files are read as text: comments, tracked changes and text boxes are not.
* Full-text search uses SQLite's FTS5 where the app's interpreter has it, and an equivalent built-in method otherwise (the "Your folders" screen says which).
* Only the follow-up workflow understands your preferences and rules so far. Other workflows join as their applications declare what they honour.
* The first answer from a large PDF or Word file can take a few seconds (each is opened in its own process).

## Threat model, in one table

| Threat | What stops it | Pinned by |
|---|---|---|
| A document or an imported pack tells Sidekick to approve, grant, reveal or change rules | text is quoted, never obeyed; no capability here writes context or approves anything; imports arrive off | `test_user_context_knowledge`, `test_user_context_followup`, acceptance PI-1, PI-3 |
| Your context quietly loosens an approval or a policy | reserved key families refused; only declared keys are read; constraints can only add care | `test_user_context_core`, `test_user_context_followup` |
| Your words contradict the facts | the application's record wins; the disagreement is shown | `test_user_context_followup` |
| A configured model address receives your content | nothing is sent without your per-address, per-kind authorization; the trust boundary is checked, not claimed | `test_model_egress`, acceptance EG-1..EG-4 |
| A malicious PDF or Word file hangs or crashes the app | child process, time/size/entry/ratio limits, no network, no entity expansion | `test_knowledge_extract`, `test_knowledge_isolated` |
| A secret ends up in a pack, an export or a model prompt | credential-looking text refused at save, import and read | `test_user_context_core` |
| Access outlives the folder or the session | registrations and indexes end with the session; an agent reads through the same live registration | `test_user_context_knowledge`, `test_desktop_sources_revocation` |
| Someone else's session or an agent reaches your context | every route needs your own session and is `human_only`; agents have none of these routes | `test_user_context_api`, acceptance SC-1 |
