"""Sidekick's stack knowledge — authoritative, deterministic answers about how the ReDevOps
agentic app stack handles credentials, where data is processed, and how execution is governed.

Nobody should have to read a manual. Sidekick answers these questions in-product, and every
answer here is a **curated fact** about the real mechanisms (not a model paraphrase), so
security- and privacy-sensitive claims are exact and cannot drift or hallucinate. Each entry
points at where the behaviour is actually enforced in the codebase.

Deterministic and model-free: :func:`answer_stack_question` scores a question against each
entry's trigger terms and returns the best match (or ``None``), so the same question always
yields the same authoritative answer.

ONE set of entries for every build (docs/EDITIONS.md). The Mac App Store build and the desktop download give the same
answers: only deployment mechanics differ between them (the sandbox, folder access, who starts Docker), and an entry that
touches one says how each edition does it. An entry is written in two parts:

* ``answer``: what is true of THIS app on the person's computer, in both editions. It never uses a word of the server
  product (``SERVER_ONLY_TERMS``), so it cannot claim a feature this app does not have (App Review Guideline 2.1).
* ``server``: what is true of the ReDevOps stack somewhere else, behind an explicit lead that says so: a server installation
  (``SERVER``, run with Docker or Kubernetes) or the stack as a whole (``STACK``, its architecture and its roadmap).

The text served (``answer`` after construction) is the two joined; ``here`` keeps the first part alone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

#: Lead of the part of an answer that describes a server installation of the stack, not this app.
SERVER = "On a server installation of the ReDevOps stack (run with Docker or Kubernetes, not this app):"
#: Lead of the part of an answer that describes the stack as a whole: its architecture and what it ships or plans.
STACK = "About the ReDevOps stack as a whole (this app runs part of it on your computer; not everything named here is in this app):"
LEADS = (SERVER, STACK)


@dataclass(frozen=True)
class KnowledgeEntry:
    id: str
    topic: str
    keywords: Tuple[str, ...]     # lowercased trigger terms/phrases
    question: str                 # canonical phrasing (drives an in-UI "what can I ask" menu)
    answer: str                   # what is true of THIS app, in both editions ("" when the entry is only about the stack elsewhere)
    source: str = ""              # where the behaviour is defined/enforced
    detail: str = ""              # optional deeper/technical tier (also grounds the LLM fallback)
    server: str = ""              # what is true of the stack elsewhere, served after ``lead``
    lead: str = SERVER            # SERVER or STACK
    here: str = field(default="", init=False, compare=False)   # ``answer`` as written: the part about this app

    def __post_init__(self) -> None:
        if self.lead not in LEADS:
            raise ValueError(f"{self.id}: lead must be SERVER or STACK")
        if not (self.answer or self.server):
            raise ValueError(f"{self.id}: an entry says something")
        object.__setattr__(self, "here", self.answer)
        if self.server:
            object.__setattr__(self, "answer", " ".join(p for p in (self.answer, self.lead, self.server) if p))


STACK_KNOWLEDGE: Tuple[KnowledgeEntry, ...] = (
    # ── Getting started in this app: how to set it up. Written against the screens of this version (docs/EDITIONS.md lists the
    #    entries to read again after the suite, configuration and workflow-template changes). Both editions; where they differ in
    #    mechanics, the answer says how each does it. ─────────────────────────────────────────────────────────────────────────────
    KnowledgeEntry(
        id="set-up-model",
        topic="Getting started",
        keywords=("set up a model", "setup a model", "set up the model", "set up an llm", "connect a model", "connect the model",
                  "connect an llm", "connect the llm", "connect to the llm", "connect my llm", "connect the apps to the llm", "add a model",
                  "use my own model", "choose a model", "pick a model", "configure a model", "llm endpoint", "model endpoint",
                  "api endpoint", "openai-compatible", "openai compatible", "lm studio", "llama.cpp", "vllm", "model server",
                  "model address", "local model", "ollama", "which model do i", "no model is set up"),
        question="How do I set up a model?",
        answer=(
            "Open Settings, then Models (the same setting is under Your context, Where your words may go, and in the app's own "
            "window under Model). For a model server on this computer, press \"Look for a model server on this computer\": it looks "
            "for Ollama and LM Studio. Choose Use this model, tick what may be sent to it, then press Authorize. For any other server "
            "that speaks the OpenAI-compatible API (llama.cpp, vLLM, LM Studio on another port, or a provider on the internet), fill in "
            "\"Authorize a model address\": its address (https://..., or http://127.0.0.1:PORT for a server on this computer; a "
            "trailing /v1 is accepted), the model name, an API key if it needs one, and what may be sent there, then press Authorize. "
            "Press Test to check that it answers; the address then shows Selected. Nothing is sent to a model until you authorize it, "
            "and only the kinds of content you ticked. In this version the model helps Sidekick choose among the app's built-in help "
            "and among passages of the documents you registered; it does not write answers of its own."),
        source="Settings, Models · Your context, Where your words may go · agentic_os/model_egress.py"),
    KnowledgeEntry(
        id="connect-app",
        topic="Getting started",
        keywords=("connect an app", "connect an application", "connect apps", "connect the apps", "connect my apps", "connect my crm",
                  "connect a crm", "connect my erp", "connect an erp", "connect twenty", "connect erpnext", "connect chatwoot",
                  "connect lago", "connect umami", "connect listmonk", "connect postiz", "link an app",
                  "connect my business", "enable a dashboard", "enable the dashboards", "dashboard is not available",
                  "dashboards are not available", "dashboards not available", "dashboard not available", "no app is connected", "feed a dashboard", "feeds a dashboard"),
        question="How do I connect an app (CRM, ERP, support, billing...)?",
        answer=(
            "Open Connections, then Apps, then Available. The applications listed first feed a dashboard: Twenty CRM, ERPNext, "
            "Chatwoot, Lago billing, Umami analytics, Listmonk and Postiz. Choose one and press Connect. Enter the address you open it "
            "at (https://..., or http://localhost:PORT when it runs on this computer, for example in Docker) and its API key, then "
            "press Connect & verify: the app checks the key with that application and keeps it only if the application accepts it. Its "
            "dashboard then appears under Work, Dashboards. The application has to be running already, on a server of yours or your "
            "company's or on this computer. The connectors listed under \"Connect only\" are checked and kept, but nothing in this "
            "version reads from them yet."),
        source="Connections, Apps, Available · agentic_os/app_connections.py (Connect & verify) · agentic_os/dashboards/sources.py"),
    KnowledgeEntry(
        id="connect-agent",
        topic="Getting started",
        keywords=("connect claude", "claude desktop", "claude code", "connect cursor", "gemini cli", "connect an agent",
                  "connect an ai agent", "connect my agent", "connect ai agent", "connect another agent", "mcp client", "mcp server",
                  "use mcp", "agents tab", "connect codex", "connect an assistant"),
        question="How do I connect Claude or another AI agent?",
        answer=(
            "Open Connections, then Agents. Give the agent a name, choose its client (Claude Desktop, Claude Code, Cursor, Gemini CLI "
            "or another MCP client), tick what it may do, and press Connect. Copy the settings shown into that client's own "
            "configuration: they start a small helper that comes with this app, which checks that it is talking to this app before it "
            "hands over the agent's token. (The Mac App Store version shows the settings once, with the token in them; the desktop "
            "download writes the token to a file only you can read and the settings name that file.) The agent can then read what "
            "you allowed, for example your projects and dashboard figures. Whatever it proposes that would change something waits "
            "for you in Approvals; no agent can approve. Press Revoke under Agents to disconnect it."),
        source="Connections, Agents · agentic_os/local_agents.py (connect_agent: grants, a lasting authority, the client settings)"),
    KnowledgeEntry(
        id="install-editions",
        topic="Getting started",
        keywords=("kubernetes", "docker", "install it", "install this", "install the app", "how do i install", "run it on a server",
                  "on a server", "server install", "community suite", "start the suite", "apps suite", "the suite",
                  "mac app store version", "app store version", "desktop download", "which edition", "editions", "difference between the"),
        question="How do I install it, and how do the Mac App Store version and the desktop download differ?",
        answer=(
            "This app runs on your computer. The Mac App Store version and the desktop download (macOS, Windows, Linux) are the same "
            "app with the same screens and answers; they differ only in how they are installed and in what macOS lets a Mac App Store "
            "app do. The business applications it connects to (the community suite: Twenty CRM, ERPNext, Chatwoot, Lago, Umami, "
            "Listmonk and others) run separately, in Docker on this computer or on a server. In both editions you start the suite "
            "yourself with its one command in Terminal, ./suite.sh up in the suite's folder (it needs Docker); the app's own window "
            "shows that command under Apps and does not run it for you. Then import the suite's connections under Connections, Apps "
            "(Import suite connections): the window shows each service's status and opens it. The Mac App Store version also reads "
            "only the folders you allowed in the app's own window, under Folders."),
        server=(
            "The whole stack (the control plane, the agents and the applications) runs as containers: with Docker Compose on one "
            "machine, or on Kubernetes. The guides on redevops.io describe each."),
        source="docs/EDITIONS.md (what differs between the editions, and why) · deploy/apps (the community suite)"),
    KnowledgeEntry(
        id="sidekick-help",
        topic="Getting started",
        keywords=("what can i ask", "what can you do", "what can sidekick do", "what do you know", "what can you answer",
                  "what can you help", "how can you help", "help me get started", "where do i start", "how do i start",
                  "getting started", "set up rails apps", "set up the app"),
        question="What can I ask Sidekick?",
        answer=(
            "How to set this app up: setting up a model, connecting an app, connecting an AI agent, and allowing a folder. How it "
            "keeps your keys and your data, and what may reach a model. What needs you (\"what needs me?\"). Questions about the "
            "documents in the folders you registered, answered with the passages they come from. And how the ReDevOps stack works. "
            "The setup card on Today and on Summary shows which of the setup steps are done."),
        source="agentic_os/stack_knowledge.py (this list) · agentic_os/knowledge (your documents) · agentic_os/priority_engine.py"),
    # ── Keys and data in this app (both editions), then the same subject on a server installation of the stack. ────────────────
    KnowledgeEntry(
        id="credentials",
        topic="Credentials",
        keywords=("credential", "credentials", "how are my creds", "my creds", "password", "secret", "secrets", "token", "tokens",
                  "api key", "api keys", "my key", "my keys", "keys kept", "key kept", "where do my", "stored", "store my"),
        question="How are my keys and credentials kept?",
        answer=(
            "You enter each key yourself: a model's API key under Settings, Models (or Your context, Where your words may go), and "
            "an application's key under Connections, Apps, Connect & verify. The app keeps each one as an encrypted file (AES-256-GCM) "
            "in its own folder on this computer (in the Mac App Store version, the sandboxed folder macOS gives the app). The key that "
            "unlocks those files is not kept beside them: it is an item in your system's own key store (the Keychain on a Mac, "
            "Credential Manager on Windows, the Secret Service on Linux) that the app created on its first start. A key is never shown "
            "back to you, written to a log, or returned to any page; the screens say only whether one is kept. It is used only for the "
            "address you entered it for, at the moment the app calls that address. Nothing of it goes to ReDevOps."),
        server=(
            "Three separate owners, kept on separate sides of a boundary. (1) The OAuth "
            "*app secret* (client id/secret) lives only in the deployment's connect layer — it "
            "never enters a Mission, a plan, the AI model, or telemetry. (2) When you Connect, "
            "your *account token* is fetched through the provider's own consent screen (never "
            "pasted) and held in the CredentialBroker behind an opaque reference. (3) A Mission — "
            "and Sidekick, and the model — only ever receive that *reference*; it's resolved to "
            "the real token at the moment of the call and never logged. So no secret is ever "
            "visible to the model or written to a log."),
        source="agentic_os/desktop_credentials.py (encrypted store; master key in the system key store) · server: "
               "integrations/hosted_oauth.py (client secret) · CredentialBroker (token) · productivity.CapabilityGrant (Mission gets a ref only)"),
    KnowledgeEntry(
        id="secrets-to-model",
        topic="Credentials",
        keywords=("model see", "llm see", "ai see", "does the model", "does the ai", "does the llm", "sent to the model", "sent to the ai",
                  "in the prompt", "leak", "exposed to the", "see my token", "see my secret", "see my key", "see my keys"),
        question="Does the AI model ever see my keys or tokens?",
        answer=(
            "No. What may reach a model is only what you allowed for its address, by kind: the words you type to Sidekick, entries "
            "from Your context, and passages of documents you registered. The keys the app keeps are not one of those kinds, and the "
            "app never adds them to what it sends. A model's own key is used only to call that model's address."),
        server=(
            "The model plans against capability *references*, never secrets. Access tokens "
            "and client secrets are resolved by the CredentialBroker at execution time — after "
            "planning, outside the model's context — and are kept out of prompts, plans and "
            "telemetry."),
        source="Where your words may go: an address receives only the kinds of content you allowed for it · server: CredentialBroker "
               "resolves at egress · CapabilityGrant carries a credential_ref"),
    KnowledgeEntry(
        id="data-locality",
        topic="Data handling",
        keywords=("locally or in the cloud", "local or cloud", "local or in the cloud", "locally or", "in the cloud", "where is my data",
                  "where's my data", "where does my data", "data processed", "processed locally", "leave my machine", "leaves my machine",
                  "on my machine", "on my computer", "on my mac", "leave my", "leaves my", "leaves my mac", "leaves my computer",
                  "leaves this computer", "my data go", "data stay"),
        question="Where is my data kept, and what leaves this computer?",
        answer=(
            "What the app keeps (your settings and keys, your notes and reminders, Your context, the records of the applications "
            "installed here, and what it read from folders you allowed) is stored on this computer, in the app's own folder (in the "
            "Mac App Store version, the sandboxed folder macOS gives the app). Nothing goes to ReDevOps. The app contacts a service "
            "only when you set it up: when you use a model you authorized or an application you connected, what that request needs "
            "goes directly from this computer to that provider (a model receives only the kinds of content you allowed for its "
            "address), and that provider's own privacy policy applies. A model server on this computer keeps everything on it."),
        server=(
            "It depends on the operation, and you can tell from the app. Cloud suites (Google "
            "Workspace, Microsoft 365) send only the specific request you authorized to that "
            "provider's cloud API. Local operations — LibreOffice, desktop Office, Apple iWork, "
            "and raw file edits — run on your own machine through a local connector, so those "
            "documents never leave the box. Indexing/retrieval of your content runs on your own "
            "Context Runtime (your infrastructure), not a third party."),
        source="The app's own folder · Where your words may go · Connections, Connect & verify · Privacy notice, rAIls Apps · server: "
               "productivity.PhysicalStrategy: CLOUD_API vs FILE_NATIVE / LOCAL_HEADLESS / LOCAL_DESKTOP_AUTOMATION"),
    KnowledgeEntry(
        id="model-locality",
        topic="Data handling",
        keywords=("where does the ai run", "where does the model run", "model run", "ai run", "inference", "cloud model", "run on my",
                  "pair", "which model", "own hardware"),
        question="Where does the AI run — my hardware or the cloud?",
        answer=(
            "Wherever the model you authorized runs, and nowhere else. A model server on this computer (Ollama, LM Studio, llama.cpp, "
            "vLLM) keeps everything on it; an address on the internet receives what you allowed for it. Until you authorize a model, "
            "nothing is sent to any model: Sidekick answers from the app's built-in help and from your own documents."),
        server=(
            "Provider-agnostic. It uses whatever inference you have — a local model (NVIDIA PAIR, "
            "Ollama, a local vLLM) or a cloud provider — and cloud inference happens *only when "
            "Mission policy allows it*. Where a request runs is a governed, recorded decision, so "
            "you can keep sensitive work on your own hardware and let policy decide when it may "
            "leave."),
        source="Settings, Models (agentic_os/model_egress.py) · server: Mission policy plane (model resolution ladder; cloud gated by policy)"),
    KnowledgeEntry(
        id="connect-scope",
        topic="Access & scope",
        keywords=("connect google", "connect microsoft", "connect my", "ingest", "see my drive",
                  "see my files", "see my email", "whole drive", "entire drive", "read everything",
                  "read all my", "mailbox", "what can it see", "what can the app see", "scope"),
        question="If I connect an account, what can it see — does it ingest everything?",
        answer=(
            "No. An application you connect under Connections, Apps gets the key you paste, and the app reads from it only what its "
            "dashboards show. Your documents are read only from the folders you register under Connections, Data sources (in the Mac "
            "App Store version, only folders you also allowed in the app's own window, under Folders). This app does not connect "
            "Google or Microsoft accounts in this version: they need a sign-in it does not have."),
        server=(
            "Connecting is scoped and split in two, and it does NOT ingest your whole account. As "
            "an App it can only take the actions you granted (create/update/send), each "
            "least-privilege. As a Source it reads only the folders or labels you pick. Scopes are "
            "least-privilege profiles — e.g. Google's drive.file sees only files the app created "
            "or you explicitly opened; reading an existing corpus takes a separate, explicit "
            "read-only grant you choose."),
        source="agentic_os/app_connections.py (NOT_OFFERED) · Data sources · server: productivity.ProviderRole "
               "APP/SOURCE · ScopeProfile · sources.SourceGrant"),
    KnowledgeEntry(
        id="governance",
        topic="Governance",
        keywords=("dangerous", "auto-execute", "auto execute", "automatically", "without asking",
                  "without approval", "run on its own", "delete my", "move money", "guardrail",
                  "what stops", "is it safe", "safe", "gate"),
        question="What stops it from doing something dangerous — is anything auto-executed?",
        answer=(
            "Nothing that changes something runs on its own. Dashboards and Sidekick only read. An AI agent you connected can propose "
            "an action, for example installing an application; the proposal waits in Approvals until you decide, and no agent can "
            "approve. Each agent has only the permissions you ticked, for the number of days you chose."),
        server=(
            "Every side-effecting action runs under a GovernedEnvelope, is risk-tiered, and "
            "high-consequence actions (moving money, provisioning, deleting) park on a human "
            "approval gate — nothing mutating runs on its own. After a step runs it is re-observed "
            "to confirm it really happened, and if a step fails a saga unwinds the earlier ones. "
            "Access is deny-by-default: an app gets only what it was granted."),
        source="Approvals · agentic_os/local_agents.py (grants, days) · server: integrations/execution.py GovernedEnvelope · tiers + "
               "approval gate · saga compensation"),
    KnowledgeEntry(
        id="revoke",
        topic="Access & scope",
        keywords=("revoke", "revoking", "disconnect", "remove access", "unlink", "take away access", "cut off", "stop an app",
                  "take back access", "delete my key", "remove my key", "forget my key"),
        question="How do I revoke access or disconnect an app?",
        answer=(
            "Applications: under Connections, Apps, open the application and press Disconnect; it is disconnected and its saved key is "
            "deleted. A model's address: under Settings, Models (or Your context, Where your words may go), press Revoke; nothing more "
            "is sent there and its saved key is deleted. A connected agent: under Connections, Agents, press Revoke. You can also "
            "withdraw the key at the service that issued it."),
        server=(
            "Disconnect the app in Projects and its token is dropped from the CredentialBroker; "
            "you can also revoke the grant at the provider (e.g. your Google account's app "
            "permissions). Because a Mission only ever holds a reference — not a copy of the "
            "token — revoking it cuts off access immediately, with nothing stranded elsewhere."),
        source="Connections, Disconnect · Where your words may go, Revoke · Agents, Revoke · server: CredentialBroker (drop on disconnect) · "
               "provider-side revocation"),
    KnowledgeEntry(
        id="production-secrets",
        topic="Credentials",
        keywords=("production secret", "vault", "openbao", "secret manager", "secrets kept",
                  "at rest", "encrypt", "encrypted", "where are secrets"),
        question="Where are secrets kept in production?",
        answer=(
            "This app has no separate secret manager: it keeps the keys you enter encrypted in its own folder on this "
            "computer, and the key that unlocks them in your system's own key store."),
        server=(
            "In a real deployment the CredentialBroker is backed by Vault or OpenBao (not a "
            "file), deny-by-default, and a capability that needs a production-grade broker fails "
            "closed if only a development one is wired. Secrets are substituted at egress and "
            "never sit in a plan, a context, or the model."),
        source="credential broker backends: local / vault / openbao (assurance fail-closed)"),
    KnowledgeEntry(
        id="self-host",
        topic="Data handling",
        keywords=("self-host", "self host", "what leaves", "air-gap", "air gap", "on-prem",
                  "on prem", "my server", "offline", "runs where"),
        question="If I self-host, what actually leaves my machine?",
        answer=(
            "This app already runs on your own computer. Nothing leaves it unless you authorize a model address or connect an "
            "application that runs somewhere else, and then only what that request needs goes directly to it."),
        server=(
            "For local-strategy operations, nothing — files stay on your machine. For cloud "
            "suites, only the specific API calls you authorized reach that provider. Model calls "
            "follow your policy (local by default; cloud only when allowed). The Projects UI and "
            "its API run on one origin that you host."),
        source="self-host: agentic-os-projects · PhysicalStrategy locality · model policy"),
    KnowledgeEntry(
        id="licensing",
        topic="Cost & licensing",
        keywords=("how much", "cost", "pricing", "price", "free", "open source", "open-source",
                  "license", "licence", "licensing", "agpl", "pay", "subscription", "trial", "commercially", "commercial use", "resell", "commons clause", "free trial", "what do i pay", "do i have to pay", "do i pay"),
        question="What does it cost, and how is it licensed?",
        answer="",
        server=(
            "The core stack is source-available (family licence: AGPL-3.0-or-later with the "
            "Commons Clause), not open source. You can self-host it on your own infrastructure, including "
            "inside a company for its own business, with no licence fee; the Commons Clause removes the "
            "right to charge third parties for the software, for hosting it, or for support or consulting "
            "whose value derives substantially from it. What you pay for is your own compute and any "
            "cloud model or cloud-suite usage you choose to enable. Hosted/managed options and "
            "commercial support are a separate conversation — reach the team at #agentic-apps on "
            "Slack or info@redevops.io. (No pricing tiers are quoted here so this answer can't go "
            "stale — ask the team for current commercial terms.)"),
        source="LICENSE.md (family licence) · self-host is free · commercial terms via contact",
        lead=STACK),
    KnowledgeEntry(
        id="compliance",
        topic="Governance",
        keywords=("compliance", "compliant", "soc2", "soc 2", "gdpr", "hipaa", "iso 27001",
                  "certified", "certification", "audit trail", "regulator", "data residency"),
        question="Is it compliant (SOC 2 / GDPR / HIPAA)? Can I meet my obligations?",
        answer=(
            "This app keeps what it holds on this computer, sends a model only the kinds of content you allowed for its "
            "address, and every action that would change something waits for your approval. It makes no certification claim "
            "on your behalf."),
        server=(
            "The architecture is built to support your compliance posture rather than to make a "
            "certification claim on your behalf: you can self-host so data stays in your own "
            "residency, credentials are least-privilege and never touch the model, where the AI "
            "runs is a governed choice, and every side-effecting action is risk-tiered, "
            "human-gated and re-observed — an auditable record of what ran and why. Whether that "
            "satisfies a specific framework depends on your deployment and controls; for a formal "
            "attestation or a DPA, contact the team (#agentic-apps on Slack / info@redevops.io)."),
        source="self-host residency · least-privilege creds · GovernedEnvelope tiers+approval+re-observe",
        lead=STACK),
    KnowledgeEntry(
        id="retention",
        topic="Data handling",
        keywords=("retain", "retention", "how long", "keep my data", "kept for", "delete my data",
                  "data deleted", "hold my data", "keep my documents", "purge", "erase my"),
        question="What do you retain, and for how long?",
        answer=(
            "This app keeps what it holds on this computer until you remove it: Settings, Retention lists each kind of thing "
            "it keeps, its size, and how it is cleared. Disconnecting an application or revoking a model address deletes its "
            "saved key. Nothing is kept for you anywhere else."),
        server=(
            "As little as possible, and you hold it. Your account token lives in the "
            "CredentialBroker only while the app is connected — disconnecting drops it. Your "
            "documents aren't copied into the stack: cloud-suite calls act in place on the "
            "provider, and local operations act on files on your own machine. Anything indexed for "
            "retrieval lives in your own Context Runtime (your infrastructure), so retention and "
            "deletion are under your control. Execution records are the governed history of what "
            "ran — kept for audit, on your deployment."),
        source="CredentialBroker token lifecycle (dropped on disconnect) · content stays at source / on your Context Runtime"),
    KnowledgeEntry(
        id="offline-local-apps",
        topic="Access & scope",
        keywords=("work offline", "offline", "without internet", "no internet", "air-gapped app",
                  "which apps are local", "local editing", "edit locally", "works locally",
                  "libreoffice", "on my desktop", "desktop app"),
        question="Which apps work locally / offline versus needing the cloud?",
        answer=(
            "This app itself works without the internet: its screens, your notes, Your context and your registered documents "
            "are on this computer, and a model server on this computer needs no internet. A connected application or a model "
            "on the internet is reached only while there is a connection to it."),
        server=(
            "It splits by app. LibreOffice, desktop Office, Apple iWork and raw file-format edits "
            "(CSV, Markdown, XLSX, DOCX) run entirely on your machine through a local connector — "
            "no internet needed and nothing leaves the box. Google Workspace and Microsoft 365 are "
            "cloud suites: those actions go to the provider's API and need connectivity. Each app "
            "in Projects shows which surface it uses, so you can choose local-only where you want "
            "to stay offline."),
        source="productivity.PhysicalStrategy (FILE_NATIVE/LOCAL_* vs CLOUD_API) · PRODUCTIVITY_CATALOG",
        lead=STACK),
    KnowledgeEntry(
        id="add-connector",
        topic="Access & scope",
        keywords=("add a connector", "not listed", "not in the list", "custom connector",
                  "build a connector", "new integration", "integrate my own", "app isn't here",
                  "app not here", "connect something else", "isn't supported", "not supported"),
        question="How do I add an app or connector that isn't listed?",
        answer=(
            "This version connects the applications listed under Connections, Apps; another application cannot be added from "
            "the app."),
        server=(
            "Connectors are pluggable. Supported apps come from the connector catalog "
            "(redevops-connectors), and you describe a new integration in plain language through "
            "the Connect wizard, which compiles it into a governed connector — it interprets, you "
            "confirm, the runtime wires it. A connector implements the same AdapterPort surface "
            "(capabilities/connect/execute/observe/health) as the built-ins, so a new app is "
            "governed exactly like the rest. For one that needs building, ask at #agentic-apps."),
        source="redevops-connectors catalog · Connect Compiler wizard · AdapterPort",
        lead=STACK),
    KnowledgeEntry(
        id="byo-oauth",
        topic="Credentials",
        keywords=("my own oauth", "own oauth app", "bring your own", "byo", "own client id",
                  "own app credentials", "register my own", "use my own keys", "my own app secret",
                  "own google app", "own microsoft app"),
        question="Can I use my own OAuth app / bring my own keys?",
        answer=(
            "This app takes the key or token you paste for each application, and the address and key you enter for a model; "
            "it has no sign-in of its own with any provider, and no app registration of its own to replace."),
        server=(
            "Yes. A deployment can register its own OAuth apps — you supply the client id/secret "
            "for Google, Microsoft, Slack, etc. via the connect layer's environment, and Connect "
            "uses them for the consent flow. Those app secrets stay in the connect layer only; "
            "they never enter a Mission, the model, or telemetry. If no app is registered for a "
            "provider, connecting falls back to a simulated connect for the demo."),
        source="integrations/hosted_oauth.py KNOWN_OAUTH · ProviderOAuthApp.from_env (BYO client id/secret)"),
    KnowledgeEntry(
        id="pick-apps",
        topic="Getting started",
        keywords=("pick which apps", "pick apps", "choose apps", "choose which apps",
                  "only install", "install everything", "install all", "have to install",
                  "install the whole", "whole suite", "don't want the whole",
                  "do not want the whole", "subset of apps", "select apps", "which apps do i need",
                  "just the apps i want", "only the apps"),
        question="Do I have to install everything, or can I pick just the apps I want?",
        answer=(
            "You pick. Connect only the applications you use, under Connections, Apps: each one adds its own dashboards, and "
            "nothing else changes."),
        server=(
            "You pick. A deployment offers only the apps you enable — Projects shows just those, "
            "and the rest aren't installed or surfaced. So you can run a Google-only setup, or "
            "Slack+Stripe, without pulling in the whole suite. You can widen the selection later; "
            "nothing about the boundary changes — each app is still connected and governed the "
            "same way."),
        source="projects_api.enabled_apps / enabled_selection ($PROJECTS_APPS)"),
    KnowledgeEntry(
        id="mission-vs-workflow",
        topic="Getting started",
        keywords=("what is a mission", "what's a mission", "what is a workflow", "what's a workflow",
                  "mission vs workflow", "difference between a mission", "what does it do",
                  "how does it work"),
        question="What's the difference between a Mission and a Workflow?",
        answer="",
        server=(
            "A Mission is a single governed run — you (or Sidekick) describe an outcome across "
            "your connected apps, it's compiled into steps, high-consequence steps park on your "
            "approval, and it executes once with a recorded, verifiable history. A Workflow is a "
            "Mission pattern that recurs — the same governed steps on a schedule or a trigger "
            "(e.g. daily support triage). Sidekick proposes both from plain language; you confirm "
            "before anything runs."),
        source="Mission Runtime (single governed run) vs Workflow (scheduled/triggered pattern)",
        lead=STACK),
    KnowledgeEntry(
        id="third-party-sharing",
        topic="Data handling",
        keywords=("share my data", "sell my data", "third party", "third-party", "train on my",
                  "used for training", "send to openai", "send to anthropic", "goes to openai",
                  "share with", "who gets my data", "shared with",
                  "sells my data", "selling my data", "trained on my", "train models", "training data", "who sees my data", "does redevops", "redevops see", "redevops receive", "redevops get", "telemetry"),
        question="Does ReDevOps receive, share or sell my data, or train models on it?",
        answer=(
            "ReDevOps receives nothing from this app on its own: it has no telemetry, analytics or crash reporting, and what "
            "you send to a provider does not pass through ReDevOps servers, so ReDevOps has none of your data to share or "
            "sell. What you send to a model provider or an application you connected goes directly to it, under that "
            "provider's own privacy policy, including whether it keeps what it receives or trains on it."),
        server=(
            "No. The stack doesn't sell your data or send it anywhere you didn't authorize. The "
            "only external calls are the ones you explicitly connected — a cloud suite you linked, "
            "or a cloud model you allowed by policy — and each receives only the specific request "
            "for that step, not your corpus. If you run inference locally, nothing goes to any "
            "model provider at all. Whether a cloud model provider trains on prompts is that "
            "provider's policy; keep sensitive work on a local model to avoid the question "
            "entirely."),
        source="only authorized egress (connected suites / policy-allowed model) · local inference keeps data in",
        lead=STACK),
    KnowledgeEntry(
        id="support-contact",
        topic="Getting started",
        keywords=("contact support", "contact a human", "contact the team", "contact you",
                  "get help", "reach you", "reach the team", "reach support", "reach a human",
                  "talk to a human", "i'm stuck", "im stuck", "who do i ask", "customer support",
                  "slack channel", "join slack", "ask a human"),
        question="How do I get help or contact a human?",
        answer=(
            "Ask in #agentic-apps on the ReDevOps Slack, or email info@redevops.io; both are in the contact section of "
            "redevops.io. For how this app works (setting it up, your keys, your data, approvals) you can also just ask me here; "
            "for account, commercial, or build-me-a-connector requests, the team is the right place."),
        source="#agentic-apps on Slack · info@redevops.io (redevops.io contact)"),
    # ── How the core components work (grounded in redevops.io/in-plain-english[-people-can-understand]
    #    and /infrastructure). answer = plain-English overview; detail = the technical tier. ──────────
    KnowledgeEntry(
        id="arch-overview",
        topic="How it works",
        keywords=("how does the stack work", "how the stack works", "whole stack", "stack work",
                  "how does it all work", "how does redevops work", "ai runtime stack",
                  "operating system", "the layers", "architecture", "how does the platform work",
                  "high level"),
        question="How does the whole stack work?",
        answer="",
        server=(
            "Think of it as an operating system for getting real work done with AI: it decides "
            "what's worth doing, plans it, executes the plan safely under human approval, and gives "
            "each step only the intelligence it needs — every decision explainable, every outcome "
            "fed back so it improves. The flow: Discovery notices work worth doing → Mission runs "
            "it safely and provably → Context decides what each step needs → ReDevOps RAG fetches "
            "the actual sources → the agent-harness keeps each step safe → the Governance Plane "
            "watches the whole team → and Projects/Sidekick are where a person drives it. It runs "
            "around your existing agent framework (LangGraph, CrewAI, NeMo…), not instead of it."),
        detail=(
            "The layers: Discovery Runtime (finds the work), Execution Planner (designs it as a "
            "six-axis plan), Mission Runtime (governs and executes — the kernel), Context Runtime "
            "(supplies the intelligence, by reference), Capabilities (do the work — models, "
            "retrievers like ReDevOps RAG, SQL, property graphs, tools, humans, each behind one "
            "contract), intrinsic security (least authority + just-in-time keys + tamper-evident "
            "audit), and the Governance Plane (cross-agent trajectory). The through-line: most "
            "systems assume; this one decides, measures and routes — and can act safely."),
        source="redevops.io/in-plain-english (the AI Runtime Stack) · /infrastructure",
        lead=STACK),
    KnowledgeEntry(
        id="context-runtime",
        topic="How it works",
        keywords=("context runtime", "how does context", "prep chef", "supplies the intelligence",
                  "what to retrieve", "context engine", "context plane"),
        question="How does the Context Runtime work?",
        answer="",
        server=(
            "The Context Runtime decides what intelligence each step gets. Given a question and "
            "limits (time, cost, quality) it decides what to retrieve, which representation, how "
            "hard to reason, and which model — then verifies and learns. It works by reference: the "
            "AI is handed pointers to governed data and materialises only what a decision needs "
            "instead of copying the whole world into its context — cheaper, private data stays "
            "governed, every step replayable. It optimises context inside a step; it doesn't run "
            "the workflow (that's the Mission Runtime)."),
        detail=(
            "It writes the choice down as a six-axis plan — what to represent, what to retrieve, "
            "how to reason, which model, what topology, how to verify — so any axis can be "
            "explained or changed alone. Tricks: routing (send each question to the method best at "
            "that kind), knapsack context-budgeting (fit the highest-value evidence in the token "
            "budget), recompile-on-change-only (same inputs → same plan; idempotent), and an "
            "optional contextual bandit that learns the best choice for a single leaf decision "
            "(never to reshuffle a whole plan). Retrieval is by reference so a pointer can't "
            "silently go stale."),
        source="redevops.io/in-plain-english (Context Runtime) · /in-plain-english-people-can-understand",
        lead=STACK),
    KnowledgeEntry(
        id="redevops-rag",
        topic="How it works",
        keywords=("redevops rag", "redevops-rag", "the librarian", "how does retrieval",
                  "how does search", "rag work", "how does the rag", "retrieval engine"),
        question="What is ReDevOps RAG and how does retrieval work?",
        answer="",
        server=(
            "ReDevOps RAG is the retriever — the librarian. It finds the passages that actually "
            "answer a question and hands back pointers to the sources (with where each came from "
            "and why it ranked) instead of pasting in a blob of text — so a pointer to one source "
            "of truth can't quietly go stale the way a pasted copy does. It's one capability behind "
            "a contract, alongside SQL, property graphs, tools, APIs and humans; the runtime picks "
            "whichever fits the question."),
        detail=(
            "It isn't one search but several, chosen per question: keyword relevance (BM25 — reward "
            "rare matching words, don't over-reward repetition), connect-the-dots multi-hop search "
            "(Personalized PageRank / HippoRAG — walk the web of links out from facts already known "
            "relevant, e.g. 'my manager's manager'), and time-aware search (temporal — prefer the "
            "version of a fact true at the relevant moment). Measured: routing per-question beats "
            "any single fixed method (~0.883 on a mixed suite). It returns references, not copies."),
        source="redevops.io/in-plain-english-people-can-understand (ReDevOps RAG — the librarian) · /benchmarks",
        lead=STACK),
    KnowledgeEntry(
        id="mission-runtime",
        topic="How it works",
        keywords=("mission runtime", "how does the mission runtime", "execution kernel",
                  "project manager", "how do missions run", "runs the work", "how missions execute"),
        question="How does the Mission Runtime work?",
        answer="",
        server=(
            "The Mission Runtime is the execution kernel — the project manager with a safety net. "
            "It turns a goal into governed steps, runs them, pauses for human sign-off where "
            "needed, records everything, and can replay the whole run and prove the record wasn't "
            "altered. If a step fails partway it rolls back the ones already taken, so a "
            "half-finished job never leaves a mess. It owns the workflow, side effects, state, "
            "order, approvals and undo."),
        detail=(
            "It borrows the safety tricks databases already figured out: a write-ahead log + replay "
            "(write down what you'll do before doing it; replay reaches the same ending, pinned to "
            "what was known at the time), saga/compensation (each step carries its own undo; fires "
            "only if a step actually ran and then failed), a two-phase approval gate (prepare, but "
            "don't commit until a human says go), leases/locking (time-limited exclusive claim so "
            "two workers don't collide), safe concurrency (parallelise independent steps, serialise "
            "ones touching the same resource, and log why), a hash-chained ledger (each record "
            "fingerprints the previous, so history can't be edited secretly), and independent "
            "verification. Same behaviour across the Python, Go and Kotlin runtimes."),
        source="redevops.io/in-plain-english (Mission Runtime) · /in-plain-english-people-can-understand",
        lead=STACK),
    KnowledgeEntry(
        id="discovery-runtime",
        topic="How it works",
        keywords=("discovery runtime", "the scout", "finds the work", "notices work",
                  "proposes missions", "how does discovery", "finds work worth"),
        question="How does the Discovery Runtime work?",
        answer="",
        server=(
            "The Discovery Runtime is the scout. It notices work worth doing — 'this investigation "
            "or fix should probably happen' — and proposes it, but never runs it itself. A "
            "machine-proposed job goes through the exact same Mission pipeline as a human-requested "
            "one: validated, simulated, run, replayed and verified identically. There's no "
            "privileged back door."),
        detail=(
            "It keeps two things separate: what triggered the idea (origin) and how sure it is "
            "about each input (stated / inferred / unconfirmed), so a guess never quietly becomes a "
            "'fact.' Example: it watches support volume, deploy history and error rates, sees a "
            "spike line up with a release, and proposes a mission with the evidence attached — even "
            "though nobody filed a ticket."),
        source="redevops.io/in-plain-english (Discovery Runtime) · /in-plain-english-people-can-understand",
        lead=STACK),
    KnowledgeEntry(
        id="execution-planner",
        topic="How it works",
        keywords=("execution planner", "designs the work", "six-axis", "six axis", "plan the work",
                  "how is the plan made", "how does planning work"),
        question="How does the Execution Planner work?",
        answer="",
        server=(
            "The Execution Planner designs the work. It turns a proposal into one explainable plan "
            "across six independent choices: which representations, which retrieval, how hard to "
            "reason, which model, what shape the work takes (topology), and how it's verified. "
            "Writing the plan as six separate axes means any one can be explained or changed on its "
            "own."),
        detail=(
            "The six-axis plan is like a recipe card that lists ingredients, method and oven "
            "temperature separately — you can change the temperature without rewriting the recipe. "
            "This is where measured routing lives: pick the representation/retrieval/model proven "
            "best for that question class rather than one fixed pipeline, and fall back to a safe "
            "default when confidence is low."),
        source="redevops.io/in-plain-english (Execution Planner — designs the work)",
        lead=STACK),
    KnowledgeEntry(
        id="agent-harness",
        topic="How it works",
        keywords=("agent-harness", "agent harness", "safety cage", "single step safe", "sandbox",
                  "how is each step", "smallest safe unit"),
        question="What is the agent-harness?",
        answer="",
        server=(
            "The agent-harness is the safety cage for a single step. It governs how one model or "
            "tool call runs — approvals, sandboxing, guardrails, evaluation. It's the smallest safe "
            "unit; the runtimes compose many of them, so no single call can go rogue."),
        detail=(
            "Beneath the cage, intrinsic security enforces who may do what: a step can only "
            "exercise the authority it was specifically granted (least authority), secrets are lent "
            "just-in-time and taken back (like a hotel keycard that opens only your room for only "
            "your stay), and the runtime — not the agent — writes down what each step did as it "
            "happens, as tamper-evident fingerprints rather than the sensitive contents (written at "
            "the door, not by the worker)."),
        source="redevops.io/in-plain-english-people-can-understand (agent-harness) · /in-plain-english (Intrinsic security)",
        lead=STACK),
    KnowledgeEntry(
        id="governance-plane",
        topic="How it works",
        keywords=("governance plane", "the referee", "across agents", "whole team's", "trajectory",
                  "watches the whole", "cross-agent", "many agents", "team of agents"),
        question="How does the Governance Plane work?",
        answer="",
        server=(
            "The Governance Plane is the referee watching the whole game. The safety cage guards "
            "one step; the Governance Plane watches the whole team — the sequence of moves across "
            "agents and missions. A fleet where every agent follows the rules can still cause a "
            "disaster: one undoes another's fix, several pile onto the same resource, or a "
            "sensitive record is reassembled from reads that each looked harmless. It evaluates the "
            "trajectory, catches the escalation no single-step check can see, and is honest about "
            "what it can actually block versus only flag and escalate."),
        detail=(
            "A new rule can run in shadow first — recording what it would have done without acting "
            "— until it's proven and promoted to actually block; it can also flag when a risky "
            "sequence follows a change in the underlying evidence. Containment: if a run of "
            "individually-fine moves adds up to a dangerous shape (read one private record, then "
            "another, then email them out), it boxes the whole thing, and a no-override stop can't "
            "be lifted by the very thing that triggered it."),
        source="redevops.io/in-plain-english (Governance Plane) · /in-plain-english-people-can-understand",
        lead=STACK),
    KnowledgeEntry(
        id="projects-sidekick-arch",
        topic="How it works",
        keywords=("control plane", "mission supervisor", "how does sidekick fit",
                  "how does projects fit", "how do projects and sidekick", "where do humans"),
        question="How do Projects and Sidekick fit into the architecture?",
        answer="",
        server=(
            "Projects and Sidekick are where a person operates the stack. Projects is the durable "
            "control plane — the manifest, desired-vs-observed state, history, approvals and audit; "
            "the place you launch, watch and approve missions, and where workflows, discoveries and "
            "anything needing a person surface together. Sidekick is the conversational Mission "
            "Supervisor over all of it. Either way, every change still goes through the Mission "
            "Runtime — nothing bypasses governance."),
        detail=(
            "In Sidekick several agents coordinate to help you get something done, and the "
            "coordination is emergent (the agents work out the teamwork) rather than a rigid "
            "pre-drawn org chart — which is exactly why the Governance Plane watches the whole "
            "team's trajectory, not just single calls."),
        source="redevops.io/in-plain-english (Projects + Sidekick) · /in-plain-english-people-can-understand",
        lead=STACK),
    # ── Proactive intelligence (the "what should happen next" direction). STATUS-HONEST: most of
    #    this is the roadmap, NOT shipped — every answer says so plainly. One kernel ships today
    #    (Growth trend scoring, synthetic-validated) and the Support primitives ship today; those
    #    say so specifically. Grounds the LLM fallback too, so it inherits the same honest framing. ─
    KnowledgeEntry(
        id="proactive-overview",
        topic="Proactive intelligence (roadmap)",
        keywords=("what needs me", "needs my attention", "what should happen next",
                  "what should i do next", "proactive", "proactively", "surface what matters",
                  "tell me what to work on", "3 things need you", "three things need you",
                  "attention layer"),
        question="Can Sidekick tell me what needs my attention — what should I work on next?",
        answer="",
        server=(
            "Yes — the surface itself now ships: ask me 'what needs me?' and I return a live, "
            "prioritised 'what needs you today' list built by the Priority Engine. What's still "
            "growing is the set of detectors that feed it: Growth trend scoring has a "
            "synthetic-validated kernel and the Support follow-up/lead signals ship today, while the "
            "other apps' detectors (CRM, Projects, Research, …) are on the roadmap. The pattern: each "
            "app observes its own state, detects an opportunity/risk/anomaly/gap, proposes candidate "
            "actions, estimates each one's value/confidence/urgency/cost/risk, and then acts, asks you "
            "to approve, defers, or stays silent — and the engine gathers the ones worth your time "
            "into one list and handles or defers the rest. The point isn't to run more agents; it's to "
            "complete more useful work per unit of your attention, under your policies."),
        detail=(
            "The loop is: observe → detect opportunity/risk/anomaly → generate candidate "
            "interventions → estimate expected value, confidence, urgency, execution cost, human-"
            "attention cost and operational risk → a Context-Runtime optimiser chooses act / request-"
            "approval / defer / abstain → an OutcomeEvent feeds learning. Human attention is treated "
            "as a scarce resource alongside compute and tool cost. Shipping order on the roadmap: "
            "Growth Opportunity Radar first (clear external data, low side-effect risk, strong "
            "calibration), then CRM Next-Best-Action, then Projects Risk Radar, Research, LearnerBot, "
            "and finally the cross-app Sidekick attention layer."),
        source="Shipped: agentic_os/priority_engine.py (the decision spine + 'what needs me?' surface) · "
               "Growth kernel: trend_intelligence.py · Support: support_autonomy.py · Roadmap: more detectors",
        lead=STACK),
    KnowledgeEntry(
        id="priority-engine",
        topic="Proactive intelligence (roadmap)",
        keywords=("priority engine", "attention runtime", "opportunity planner",
                  "intervention planner", "how does it prioritize", "how does it prioritise",
                  "how are things ranked", "intervention candidate", "priority score",
                  "how does it decide what's important"),
        question="What is the Priority Engine and how would it rank what matters?",
        answer="",
        server=(
            "The Priority Engine is the shared primitive that ranks what matters, and it now ships "
            "(the decision spine — the detectors that feed it are still growing). Every app uses it "
            "instead of re-inventing its own alerting: rather than emit a raw alert, a detector "
            "produces an *intervention candidate* — a possible action with its subject, the evidence "
            "behind it, an expected value, a confidence, an urgency, a cost, a risk, and the "
            "capabilities/approval-tier it needs. Crucially it does NOT rank by confidence alone: a "
            "very certain but low-value item rightly loses to a less-certain high-impact one. It runs "
            "inside the existing orchestration, not as a new microservice."),
        detail=(
            "Priority is a transparent function of probability, expected upside/downside, urgency, "
            "reversibility, execution cost, human-attention cost, operational risk and information "
            "value — every term is explainable, and the objective stays app-specific behind a shared "
            "contract. What ships: Opportunity, InterventionCandidate, InterventionDecision, "
            "PriorityScore/PriorityPolicy and OutcomeEvent, plus the decision logic (do-nothing is a "
            "first-class candidate, so it can't over-act) and the cross-app 'what needs me?' surface. "
            "It's deterministic and tested; it makes no outcome-learning claim yet — OutcomeEvent is "
            "the telemetry contract a future learning loop will consume."),
        source="Shipped: agentic_os/priority_engine.py (contracts + optimiser + what_needs_me) · "
               "reuses agent_gateway RiskTier/ApprovalPolicy for governance",
        lead=STACK),
    KnowledgeEntry(
        id="opportunity-vs-intervention",
        topic="Proactive intelligence (roadmap)",
        keywords=("opportunity vs intervention", "opportunity versus intervention",
                  "difference between an opportunity", "what is an intervention",
                  "do nothing", "do-nothing", "counterfactual", "over-act", "overact",
                  "confidence is not", "confidence vs value", "rank by confidence"),
        question="What's the difference between an opportunity and an intervention — and won't a proactive agent over-act?",
        answer="",
        server=(
            "They're kept deliberately separate. An *opportunity* is something discovered ('Acme "
            "looks ready for a technical follow-up'); an *intervention* is something the system could "
            "do about it ('send Acme the deployment proposal'), and one opportunity can spawn several "
            "candidate interventions that an optimiser chooses between. To stop over-acting, **doing "
            "nothing is a first-class candidate** evaluated like any other — as is 'gather more "
            "evidence first' and 'ask a human'. So the system has to justify acting against the "
            "option of staying quiet, rather than acting by default. (This is the designed behaviour; "
            "the machinery is on the roadmap.)"),
        detail=(
            "Where practical the planner compares do-nothing vs action A vs action B vs ask-human vs "
            "acquire-evidence-E, so evidence acquisition can itself be the chosen move. The system "
            "learns two separate things: whether its reading of the world was correct, and whether "
            "the response it picked was effective — because a right diagnosis with the wrong action "
            "is still a failure."),
        source="Roadmap — opportunity/intervention split + counterfactual (do-nothing first-class) planning",
        lead=STACK),
    KnowledgeEntry(
        id="crm-next-best-action",
        topic="Proactive intelligence (roadmap)",
        keywords=("next best action", "next-best-action", "deal radar", "which deals need",
                  "stalled deal", "neglected lead", "renewal risk", "expansion opportunity",
                  "buying signal", "deal that needs attention", "crm proactive"),
        question="Will the CRM tell me the next best action / which deals need attention (Deal Radar)?",
        answer="",
        server=(
            "The mechanism ships: CRM is a producer for the shared decision/outcome loop. From a deal's "
            "state it proposes several candidate actions (send proposal, schedule a call, nurture, "
            "renewal outreach, or just monitor) with a predicted value and — because they're outbound "
            "— an approval gate; the shared runtime selects the highest-utility one and LEARNS from "
            "observed outcomes (reply → meeting → conversion → loss) which action actually works, "
            "correcting its priors over time. Three honesty caveats: the learning mechanism itself is "
            "validated IN SIMULATION (observing outcomes measurably improves selection on a controlled "
            "environment) — it is still NOT A REAL-WORLD commercial-lift claim, which needs an actually "
            "promoted policy, not just a connected signal; the conversion/loss half of the outcome "
            "signal is now CONNECTED TO LIVE Twenty opportunity data (closed_won/closed_lost) — "
            "connected to live outcomes, no promotion yet, since nothing has been separately approved "
            "through the promotion gate; the reply/meeting half of the signal still has no live source. "
            "The loop keeps governance intact (a consequential send still needs approval, and nothing "
            "promotes automatically from a connected signal) no matter what it learns."),
        source="Shipped producer: agentic_os/crm_nba.py → shared loop (priority_engine select_action + "
               "outcome_learning UtilityModel) · conversion/loss connected to live Twenty opportunities "
               "via agentic_os/crm_outcome_live.py (2026-11-15) · reply/meeting still simulation-only",
        lead=STACK),
    KnowledgeEntry(
        id="support-resolution-intelligence",
        topic="Proactive intelligence (roadmap)",
        keywords=("resolution intelligence", "resolution path", "likely resolution",
                  "predict the resolution", "escalation prediction", "escalation probability",
                  "duplicate incident", "macro recommendation", "resolution planner",
                  "support proactive"),
        question="Can Support predict the likely resolution before an agent works it out (Resolution Intelligence)?",
        answer="",
        server=(
            "Partly today, more on the roadmap. What ships now are the Support building blocks: "
            "opt-out detection, a follow-up policy that respects thread risk, lead qualification, a "
            "self-improving knowledge base that learns from resolutions, and sentiment-based handoff "
            "to a human. The planned extension is a resolution planner that predicts the likely issue "
            "and resolution path up front — with confidence, the evidence (error signature, account "
            "event, KB article, similar resolved cases) and an escalation probability — plus "
            "similar-case retrieval, duplicate-incident detection, macro recommendation, KB-gap "
            "detection and safe auto-resolution only where policy permits. It would learn from "
            "resolution success, edits, draft-kept rate, FRT/TTR, reopen rate and CSAT."),
        source="Shipped: agentic_os/support_autonomy.py (opt-out/follow-up/lead-scoring/self-improving "
               "KB/handoff) · Roadmap: resolution-path predictor + escalation prediction",
        lead=STACK),
    KnowledgeEntry(
        id="projects-execution-risk-radar",
        topic="Proactive intelligence (roadmap)",
        keywords=("execution risk", "risk radar", "delivery risk", "milestone slip",
                  "milestone slippage", "blocked dependency", "will the project slip",
                  "project risk", "slip window", "execution intelligence", "owner overload"),
        question="Can Projects warn me about execution risk before a milestone slips (Risk Radar)?",
        answer="",
        server=(
            "The scoring kernel for this ships today (validated on a controlled synthetic replay, not "
            "yet on live project data) and already feeds the 'what needs me?' surface — it's the "
            "project-management equivalent of the trend kernel: spot emerging execution failures "
            "before they become visible failures. From signals like schedule pace, dependency lag, "
            "blocked dependencies, decision debt, requirement ambiguity, owner overload, stale "
            "approvals and under-testing it flags a risk with an estimated slip window, a calibrated "
            "confidence, the primary cause and a recommended mitigation (which parks on your "
            "approval). On the synthetic benchmark it beats a naive burndown baseline — which MISSES "
            "dependency-driven slips that look on-pace — with useful lead time. That proves the "
            "scoring LOGIC, NOT real-world accuracy; the live-data version is the next step. It's "
            "intelligence layered above your PM tool, not another task manager."),
        source="Shipped kernel: agentic_os/execution_risk.py + execution_risk_backtest.py "
               "(synthetic-validated) · Roadmap: live project-data validation",
        lead=STACK),
    KnowledgeEntry(
        id="growth-trend-intelligence",
        topic="Proactive intelligence (roadmap)",
        keywords=("trend intelligence", "future trend", "emerging trend", "opportunity radar",
                  "growth radar", "emerging topic", "before it's saturated", "before it is saturated",
                  "trend forecast", "spot trends", "emerging-content", "will this trend"),
        question="Can it find emerging trends before they're saturated (Growth Opportunity Radar)?",
        answer="",
        server=(
            "This is the furthest-along piece — but be clear on what exists. The scoring KERNEL ships "
            "today: it measures early emergence across independent sources, calibrates a confidence "
            "against outcomes, and abstains when evidence is weak, rather than asking a model to "
            "guess. It's been validated on a controlled synthetic replay (its logic beats simple "
            "momentum / search-only baselines with useful lead time) — which proves the LOGIC, NOT "
            "real-world accuracy. The live Growth radar over real Reddit/YouTube/search data, with "
            "stored forecasts scored against what actually happened, is the next step on the roadmap. "
            "By design it avoids 'nearly 100% accuracy' claims and reports calibration and precision-"
            "at-threshold instead."),
        detail=(
            "The kernel scores velocity, acceleration, cross-source confirmation, source "
            "independence, small-creator outliers, audience-question growth and geographic spread, "
            "minus competition/saturation/manipulation penalties; an isotonic calibrator turns the "
            "raw score into a probability; STRICT/BALANCED/EXPLORATORY modes abstain below threshold. "
            "A candidate is meant to carry title, description, confidence, forecast horizon, "
            "lifecycle state (weak signal → emerging → accelerating → mainstream → peaking → "
            "saturated → declining), proof of early emergence/acceleration/low-competition, "
            "counter-evidence and a recommended opportunity."),
        source="Shipped kernel: agentic_os/trend_intelligence.py + trend_backtest.py "
               "(synthetic-validated logic) · Roadmap: live-data Growth radar + stored-forecast calibration",
        lead=STACK),
    KnowledgeEntry(
        id="creator-intelligence",
        topic="Proactive intelligence (roadmap)",
        keywords=("creator intelligence", "semrush for", "for content creators", "rising topics",
                  "small-creator outlier", "small creator outlier", "content portfolio",
                  "youtuber", "underserved question", "pre-post analysis", "content ideas"),
        question="Is there a 'Semrush for content creators' — rising topics, outliers, content ideas?",
        answer="",
        server=(
            "It's the planned creator-facing specialisation of the Growth intelligence (not shipped "
            "as a product yet; it shares the trend-scoring kernel that does exist). For YouTubers, "
            "short-form creators, podcasters and newsletter publishers it would surface rising "
            "topics/sounds/formats, underserved audience questions, low-competition/high-interest "
            "concepts, and small-creator outliers — where an outlier is judged against that creator's "
            "OWN expected performance, not absolute views. It would also do pre-post analysis (hook "
            "strength, retention weak spots, topic demand, saturation, title/thumbnail fit) and a "
            "portfolio optimiser over topic/format/platform/timing — always without presenting a "
            "forecast as guaranteed performance."),
        source="Roadmap — Creator Intelligence (a Growth/Social package over the trend kernel; not yet shipped)",
        lead=STACK),
    KnowledgeEntry(
        id="outreach-intent-radar",
        topic="Proactive intelligence (roadmap)",
        keywords=("intent radar", "timing radar", "who is worth contacting", "who to contact now",
                  "outreach radar", "outreach intelligence", "who should i reach out to",
                  "best time to contact", "do not contact before", "when to reach out"),
        question="Can outreach tell me who's worth contacting now and when (Intent & Timing Radar)?",
        answer="",
        server=(
            "The mechanism ships: like CRM, Outreach is a producer for the shared decision/outcome "
            "loop. It answers 'who is worth contacting now, and why now' — proposing contact now, a "
            "different channel, waiting for a stronger trigger, or just monitoring (an opted-out "
            "prospect gets no outbound option at all), always with an approval gate on a send. Its "
            "reward COUNTS the downside — unsubscribes and negative replies push utility down — so the "
            "loop learns to stop contacting when outreach backfires rather than maximise send volume. "
            "Honesty caveats: validated IN SIMULATION (the loop learns to prefer the actions that pay "
            "off and to back off when they don't), NOT a real-world reply-rate claim (that needs live "
            "outcomes); governance is preserved regardless of what it learns."),
        source="Shipped producer: agentic_os/outreach_nba.py → shared loop (select_action + UtilityModel), "
               "simulation-validated · Roadmap: live outreach outcomes",
        lead=STACK),
    KnowledgeEntry(
        id="recruiting-fit-engine",
        topic="Proactive intelligence (roadmap)",
        keywords=("opportunity fit", "fit engine", "job fit", "job-seeker", "job seeker mode",
                  "capability graph", "tailor my resume", "job search workflow", "candidate fit",
                  "recruiter mode", "apply to jobs"),
        question="Can it match me to jobs and run the job-search workflow (Opportunity Fit Engine)?",
        answer="",
        server=(
            "That's the planned recruiting capability (not shipped yet), mapping onto the intended "
            "Sidekick-driven job search. In job-seeker mode it would compare a listing against your "
            "resume, projects, portfolio and repos using a capability graph rather than keyword "
            "overlap — giving a fit score, strong evidence, weak/missing areas and a differentiating "
            "pitch. Sidekick would coordinate the chain: find listing → evaluate fit → research "
            "employer → tailor resume → draft cover letter → request approval where required → submit "
            "→ update the tracker → watch for a meaningful reply. Employer mode would rank "
            "demonstrated capability the same way. It would learn from responses, screens, "
            "interviews, progression, rejections and offers."),
        source="Roadmap — Jobs/Recruiting Opportunity Fit Engine (not yet shipped)",
        lead=STACK),
    KnowledgeEntry(
        id="research-info-gain-planner",
        topic="Proactive intelligence (roadmap)",
        keywords=("information gain", "information-gain", "info-gain", "reduce uncertainty",
                  "what should i investigate", "research planner", "evidence acquisition",
                  "which investigation", "stopping rule", "belief state", "when to stop researching"),
        question="Does research plan what to investigate next to reduce uncertainty (Information-Gain Planner)?",
        answer="",
        server=(
            "The planner kernel ships today (validated on controlled synthetic tasks, not yet on real "
            "research). Most research agents optimise 'what answers the question'; this one also asks "
            "'what investigation reduces uncertainty the most per unit cost'. From a belief over "
            "hypotheses it scores each candidate investigation's expected information gain (the "
            "expected reduction in entropy), picks the best per cost, updates the belief with Bayes' "
            "rule, and repeats — stopping when a hypothesis passes the decision threshold, remaining "
            "gain is low, the budget is spent, or the evidence is irreducibly ambiguous. On the "
            "synthetic benchmark, information-gain planning reaches confident, correct conclusions far "
            "more often and more cheaply than naive (random / round-robin) investigation. That proves "
            "the planning LOGIC, NOT real-world research skill; the live version feeds the Context "
            "Runtime."),
        source="Shipped kernel: agentic_os/research_planner.py + research_planner_backtest.py "
               "(synthetic-validated) · Roadmap: real research questions/evidence/outcomes",
        lead=STACK),
    KnowledgeEntry(
        id="knowledge-debt-radar",
        topic="Proactive intelligence (roadmap)",
        keywords=("knowledge debt", "stale document", "stale docs", "knowledge gap",
                  "contradiction", "duplicate document", "broken reference", "unanswered topic",
                  "obsolete procedure", "knowledge quality", "out of date docs"),
        question="Can it find stale/contradictory docs and knowledge gaps (Knowledge Debt Radar)?",
        answer="",
        server=(
            "That's the planned Knowledge capability (not shipped yet): automatically detect stale "
            "documents, contradictions, duplicates, unsupported claims, broken references, missing "
            "provenance, frequently-searched-but-unanswered topics, knowledge trapped in "
            "conversations and conflicting versions. Rather than just flagging debt, it's meant to "
            "generate a proposed correction or a new KB article — with evidence lineage — and route "
            "it through approval. For example: 'users asked variants of X 37 times, retrieval "
            "confidence was low in 29, no authoritative doc covers it → draft an article covering "
            "A/B/C.'"),
        source="Roadmap — Knowledge Debt Radar (not yet shipped)",
        lead=STACK),
    KnowledgeEntry(
        id="knowledge-frontier",
        topic="Proactive intelligence (roadmap)",
        keywords=("knowledge frontier", "learnerbot", "learner bot", "socratic", "concept map",
                  "what to learn next", "next concept", "mastery", "misconception",
                  "learning frontier", "what to teach next", "onboarding path", "skill gap"),
        question="How does the stack decide what to learn or teach next (Knowledge Frontier)?",
        answer="",
        server=(
            "The Knowledge Frontier kernel ships today (validated on controlled synthetic learners, "
            "not yet on real ones) — a DOMAIN-NEUTRAL engine, not a tutoring product. 'Establish the "
            "map before traversing every branch': it models a body of knowledge as a prerequisite "
            "graph of concepts, tracks each concept's state (not-encountered, exposed, uncertain, "
            "probably-understood, misconception, retention-at-risk, mastered), and picks the next "
            "concept by structural importance, prerequisites met, uncertainty, misconception risk and "
            "retention need — choosing to TEACH, REVIEW, ASSESS (probe an unverified belief before "
            "investing in teaching) or STOP, and optimising demonstrated mastery, not content consumed. "
            "On the synthetic benchmark it reaches far more mastery per teaching step than naive "
            "orderings (never wasting a step on a prereq-blocked concept), and — for an entity that may "
            "already know things — probing first reaches more true mastery per unit effort than "
            "teaching blindly. That proves the selection LOGIC, NOT real-world pedagogy. It's a "
            "'learner'-neutral primitive (a person, a new hire onboarding, an agent building "
            "competence, a team closing a skill gap); for agents, ASSESS generalises to ACQUIRE_EVIDENCE "
            "(inspect docs, run a test, query an app, ask a human) where a governed Mission decides HOW "
            "to close the gap. It is unrelated to the separate learnerbot.ai product."),
        source="Shipped kernel: agentic_os/knowledge_frontier.py + knowledge_frontier_backtest.py "
               "(synthetic-validated) · domain-neutral, distinct from the separate learnerbot.ai product",
        lead=STACK),
    KnowledgeEntry(
        id="analytics-anomaly-action",
        topic="Proactive intelligence (roadmap)",
        keywords=("anomaly", "why did the metric", "metric changed", "explain the metric",
                  "anomaly explanation", "metric moved", "analytics proactive",
                  "decision infrastructure", "root cause of the change"),
        question="Will analytics explain why a metric changed and what to do (Anomaly → Explanation → Action)?",
        answer="",
        server=(
            "The mechanism ships: Analytics is a producer for the shared decision/outcome loop. Instead "
            "of 'metric changed → alert', it decides whether the change MATTERS (a z-score against the "
            "metric's own baseline — an immaterial wobble offers only 'monitor'), then proposes "
            "candidate responses — investigate the cause, alert the owner, roll back a suspected change, "
            "or adjust a lever — and the shared runtime selects and LEARNS from outcomes which response "
            "actually recovers the metric (a false alarm counts against it). Rolling back or adjusting a "
            "live lever is consequential, so it parks on approval. Honesty caveats: validated IN "
            "SIMULATION (the loop learns to prefer what works and not over-react to noise), NOT a "
            "real-world claim (that needs live metric outcomes); governance is preserved."),
        source="Shipped producer: agentic_os/analytics_anomaly.py → shared loop (select_action + "
               "UtilityModel), simulation-validated · Roadmap: live metric outcomes",
        lead=STACK),
    KnowledgeEntry(
        id="wealth-assumption-drift",
        topic="Proactive intelligence (roadmap)",
        keywords=("assumption drift", "assumptions drift", "drift monitor", "assumptions changed",
                  "reconsider the plan", "portfolio drift", "strategy assumption", "plan assumption",
                  "plan's assumptions", "re-evaluate allocation", "reevaluate allocation",
                  "review my allocation"),
        question="Would the wealth manager tell me when my plan's assumptions no longer hold (Drift Monitor)?",
        answer="",
        server=(
            "The mechanism ships as a producer for the shared loop — and it's deliberately NOT constant "
            "trading advice. It watches for when an assumption has materially drifted (drift measured "
            "against a tolerance; within tolerance it only monitors) and its primary move is to FLAG "
            "THE ASSUMPTION FOR REVIEW — 'your strategy assumed X; the evidence has moved; still within "
            "policy, but worth revisiting' — with an optional rebalance PROPOSAL that parks on approval. "
            "No candidate ever executes a trade (financial execution is a CRITICAL, human-approved "
            "action outside the producer). The loop learns to raise its hand only for genuine drift — a "
            "needless flag counts against it. Honesty caveats: validated IN SIMULATION, NOT a "
            "real-world claim (that needs live plan outcomes); financial actions stay fully governed."),
        source="Shipped producer: agentic_os/wealth_drift.py → shared loop (select_action + "
               "UtilityModel), simulation-validated · Roadmap: live plan outcomes",
        lead=STACK),
    KnowledgeEntry(
        id="proactive-governance-learning",
        topic="Proactive intelligence (roadmap)",
        keywords=("act on its own", "acts on its own", "how is that governed", "how is it governed",
                  "autonomy policy", "approve interventions", "how does it learn", "outcome telemetry",
                  "how is it evaluated", "how do i know it works", "calibration", "100% accuracy",
                  "does it improve over time", "who approves the action", "proactive governance"),
        question="If it acts on its own, how is that governed — and how do I know it actually works?",
        answer="",
        server=(
            "Two firm principles in the design. First, every proactive intervention enters the SAME "
            "governance path as any other action regardless of which app raised it: permissions → "
            "guardrails → risk/approval classification → execute or request-approval or deny → audit. "
            "Low-risk work (retrieval, internal analysis, drafts) can run automatically; state "
            "changes depend on policy; high-risk actions (external comms, submissions, financial or "
            "production actions) need approval. Autonomy is a policy decision you set, never an "
            "inherent property of an agent. Second, no self-improvement is claimed without evidence: "
            "each capability must pass offline and online evaluation — precision, recall, false-"
            "positive rate, CALIBRATION (predicted vs observed), precision-above-threshold and "
            "acceptance/regret — and 'nearly 100% accuracy' claims are explicitly avoided. The "
            "closed loop now ships: the runtime observes outcomes and changes future action selection "
            "(a learned utility over the shared OutcomeLog), and — proven on a controlled environment "
            "— this measurably improves selection and even learns to abstain when actions backfire, "
            "while keeping approval gates intact, staying replayable (the model is a pure function of "
            "the log) and explainable (it states the prior, the observed reward and the blend). Wiring "
            "it to live production outcomes is the deployment step; no real-world lift is claimed yet.)"),
        detail=(
            "Every capability is meant to emit common telemetry — OpportunityDetected, "
            "CandidateGenerated, CandidateScored, InterventionSelected, ApprovalRequested/Accepted/"
            "Rejected/Edited, InterventionExecuted, OutcomeObserved, RewardAssigned — enabling "
            "learning at detection, routing, retrieval, evidence acquisition, candidate generation, "
            "ranking, timing, execution strategy and approval prediction, without blindly optimising "
            "one reward. Learned policies are compared against static ones with controlled cohorts or "
            "replay, and the runtime must explain why a learned strategy changed."),
        source="Governance path shipped: integrations/execution.py GovernedEnvelope (tiers+approval+audit) · "
               "Roadmap: common outcome telemetry + offline/online evaluation before any self-improvement claim",
        lead=STACK),
    KnowledgeEntry(
        id="vault-sealed",
        topic="Platform secrets",
        keywords=("vault is sealed", "vault sealed", "sealed vault", "unseal", "vault seal", "seal state",
                  "secrets cannot be read", "vault restarted", "vault restart", "stay sealed", "stayed sealed", "remained sealed",
                  "why is vault sealed", "how do i unseal", "vault incident", "vault outage", "vault is down"),
        question="Vault is sealed. What happened and how do I recover?",
        answer=(
            "This app has no separate secret store that can be sealed: it keeps the keys you enter encrypted on this computer, "
            "with the key that unlocks them in your system's own key store."),
        server=(
            "A sealed Vault holds its data encrypted and cannot decrypt it: nothing can read or write a secret until "
            "it is unsealed. Vault seals itself on EVERY restart (a host reboot, a pod restart, an upgrade) when it "
            "uses Shamir key shares, so a sealed Vault after a reboot is expected, not a breach. What stops: "
            "rendering the stack configuration, rotating or adding a secret, and any service that fetches a secret "
            "at start. What keeps working: services already running with the secrets they loaded. Check it: "
            "`vault status` (Sealed true/false, and how many key shares have been entered). Recover: the key "
            "holders each run `vault operator unseal` and type their own share at the hidden prompt, until the "
            "threshold is reached (commonly 3 of 5); on Kubernetes `kubectl -n vault exec -it vault-0 -- vault "
            "operator unseal`. Then re-run whatever failed while it was sealed (for this stack: the secrets "
            "rendering step, and a restart of services that started without their secrets). Never paste an unseal "
            "key into a chat, a ticket or this assistant, and never store the shares next to Vault. To stop it "
            "recurring, move Vault to an auto-unseal seal backed by a cloud KMS key (`vault operator unseal "
            "-migrate`): it then unseals itself after a restart, and the recovery keys are only needed for "
            "recovery operations. Projects shows the seal state under runtime health and as a 'needs you' item "
            "when the host's seal check is installed."),
        source="docs/VAULT_SEAL.md (agentic-os-stack) · scripts/vault-seal-check.sh · PROJECTS_STATUS_DIR"),
    KnowledgeEntry(
        id="secrets-where",
        topic="Platform secrets",
        keywords=("where are my secrets", "where is my secret", "where are the secrets", "secrets file",
                  "secrets.env", "where is the approval secret", "platform secrets", "generated secret"),
        question="Where are my platform secrets stored?",
        answer=(
            "The keys you enter in this app are kept encrypted in its own folder on this computer (Settings, Retention shows "
            "where); the key that unlocks them is in your system's own key store. The platform secrets below belong to a "
            "stack you run yourself."),
        server=(
            "The platform auto-generates the secrets it needs (AGENTIC_OS_APPROVAL_SECRET, TWENTY_APP_SECRET, "
            "OUTREACH_BASIC_AUTH) the first time you start it (or run `agentic-os secrets init`) and never "
            "overwrites a value you set yourself. Linux: ~/.config/redevops/secrets.env (0600), loaded by a "
            "managed block in ~/.bashrc. macOS: the same file, loaded from ~/.zshrc, plus the Keychain. "
            "Windows: %APPDATA%\\redevops\\secrets.env plus user-level environment variables and Credential "
            "Manager. With VAULT_ADDR and VAULT_TOKEN set they go to Vault KV v2 at "
            "the KV v2 mount VAULT_MOUNT names, path agentic-os/stack instead (REDEVOPS_VAULT_PATH to change); `agentic-os secrets push` copies locally exported secrets into it (add-only). Containers: pass "
            "`docker compose --env-file ~/.config/redevops/secrets.env up -d`. Run `agentic-os secrets where` "
            "to see the exact paths on this machine."),
        source="docs/SECRETS.md · agentic_os/secrets/bootstrap.py"),
    KnowledgeEntry(
        id="secrets-fetch",
        topic="Platform secrets",
        keywords=("fetch a secret", "fetch secret", "get a secret", "read a secret", "decode a secret",
                  "decode secret", "show my secret", "print the secret", "how do i fetch", "base64 decode",
                  "secrets get"),
        question="How do I fetch or decode a secret?",
        answer=(
            "This app never shows a key again once it keeps it. To use a different key, enter it again: connect the "
            "application again, or revoke the model address and authorize it again with the new key."),
        server=(
            "Use `agentic-os secrets get NAME` (add `--decode` to base64-decode *_B64 values or to split "
            "OUTREACH_BASIC_AUTH into user and password; `--as-header` prints the Authorization: Basic header). "
            "Raw equivalents: Linux/macOS `grep '^NAME=' ~/.config/redevops/secrets.env`; Vault "
            "`vault kv get -mount=$VAULT_MOUNT -field=NAME agentic-os/stack`; macOS Keychain "
            "`security find-generic-password -s redevops -a NAME -w`; Windows PowerShell "
            "`[Environment]::GetEnvironmentVariable('NAME','User')` or Credential Manager (service redevops). "
            "Treat the output as sensitive: do not paste it into chats or tickets."),
        source="docs/SECRETS.md#fetch-and-decode"),
    KnowledgeEntry(
        id="secrets-override",
        topic="Platform secrets",
        keywords=("set my own secret", "my own value", "own secret", "override a secret", "override the secret",
                  "use my own password", "choose my own secret", "custom secret", "bring my own secret"),
        question="How do I set my own secret value instead of the generated one?",
        answer=(
            "In this app every key is one you entered; to change one, connect the application again, or revoke the model "
            "address and authorize it again with the new key."),
        server=(
            "Either export it before the first start (a secret already in your environment is respected and "
            "never replaced), or edit the NAME=value line in your secrets file (Linux/macOS "
            "~/.config/redevops/secrets.env; Windows %APPDATA%\\redevops\\secrets.env; Vault: "
            "`vault kv patch -mount=$VAULT_MOUNT agentic-os/stack NAME=value`). Requirements: approval and Twenty "
            "secrets at least 32 characters (Twenty must not contain 'demo-only'); OUTREACH_BASIC_AUTH as "
            "user:password with a 20+ character password. Then restart the services that use it. "
            "`agentic-os secrets list` shows whether your value is accepted."),
        source="docs/SECRETS.md#override-with-your-own-value"),
    KnowledgeEntry(
        id="secrets-rotate",
        topic="Platform secrets",
        keywords=("rotate a secret", "rotate the secret", "rotate secret", "rotate my secret", "secrets rotate",
                  "change the approval secret", "regenerate the secret", "rotate the password"),
        question="How do I rotate a secret?",
        answer=(
            "In this app, rotate a key at the service that issued it, then enter the new one here: connect the application "
            "again, or revoke the model address and authorize it again with the new key."),
        server=(
            "Run `agentic-os secrets rotate NAME` (it prints the consequences and asks for confirmation, or "
            "pass --yes). Rotating TWENTY_APP_SECRET logs everyone out of Twenty and invalidates its API keys "
            "(recreate TWENTY_API_KEY). AGENTIC_OS_APPROVAL_SECRET must stay identical on the mission runtime "
            "and every HTTP operator: restart them all afterwards; pending approval tokens become invalid. "
            "OUTREACH_BASIC_AUTH: update every caller of the console real actions, then restart the "
            "revenue-agent and console. Back up the secrets file first."),
        source="docs/SECRETS.md#rotate"),
    KnowledgeEntry(
        id="approvals-stay-pending",
        topic="Platform secrets",
        keywords=("approved actions stay", "stay pending", "stays pending", "still pending", "approval not executing",
                  "approved but nothing", "approved but not executed", "stay staged", "stays staged",
                  "approval secret", "approvals are not executing", "approved action did not run"),
        question="Why do approved actions stay pending or staged?",
        answer=(
            "In this app, Approvals lists what waits for your decision; an AI agent's proposal stays there until you decide "
            "it."),
        server=(
            "Over HTTP the runtime proves a human approval with a token signed using "
            "AGENTIC_OS_APPROVAL_SECRET. If the secret is missing on the runtime or any operator, or differs "
            "between them, the operator ignores the token and the action stays staged (the operator logs a "
            "warning). Fix: run `agentic-os secrets init` once, start every service with the same value "
            "(`docker compose --env-file ~/.config/redevops/secrets.env up -d`, or export it from the secrets "
            "file), and restart the runtime and operators. Check with `agentic-os secrets list`."),
        source="docs/SECRETS.md#troubleshooting · docs/SECURITY_MODEL.md"),
    KnowledgeEntry(
        id="outreach-real-send-gate",
        topic="Platform secrets",
        keywords=("real send", "outreach real", "real sends", "outreach_basic_auth", "basic auth", "basic-auth",
                  "send gate", "revenue agent real", "401 on the console", "console real action"),
        question="What do I need to set for the revenue/outreach real send gate?",
        answer=(
            "This app sends nothing on its own: anything that would send a message or change something in an application "
            "waits for your approval in Approvals."),
        server=(
            "Real sends are protected by HTTP Basic auth. OUTREACH_BASIC_AUTH (format operator:password, "
            "password 20+ characters) is generated for you by `agentic-os secrets init` and must be passed to "
            "the revenue-agent and console containers (compose does this with --env-file). Callers send "
            "`agentic-os secrets get OUTREACH_BASIC_AUTH --as-header`'s header; a 401 means a missing or stale "
            "credential. Real sends additionally require the usual human approval and AGENTIC_OS_APPROVAL_SECRET."),
        source="docs/SECRETS.md#outreach_basic_auth"),
)


#: Entries written for screens that are not in this version yet, so they are not served (no answer may describe a feature the app does
#: not have). Each moves into ``STACK_KNOWLEDGE`` with the change that adds its screen, and its words are checked against that screen then
#: (docs/EDITIONS.md, "Answers to read again").
PENDING: Tuple[KnowledgeEntry, ...] = (
    KnowledgeEntry(
        id="run-template",
        topic="Getting started",
        keywords=("workflow template", "run a template", "run a workflow", "start a workflow", "lead to follow-up",
                  "overdue invoice recovery", "support escalation", "month-end payment correction", "ready-made workflow"),
        question="How do I run a workflow template?",
        answer=(
            "Open Automations, then Workflows, choose a template (Lead to follow-up, Overdue invoice recovery, Support escalation or "
            "Month-end payment correction) and press Run. It needs the applications it names to be connected under Connections, Apps. "
            "It reads from them, drafts what it would do, and waits in Approvals for your decision before it sends or changes "
            "anything; afterwards it shows what changed in each application."),
        source="workflow templates (workstream D)"),
)


# ── what an answer may say about THIS app ───────────────────────────────────────────────────────────────────────────────────────────
#: Words of the server product: its deployment and operator, its secrets backend (Vault, the CredentialBroker), the hosted sign-in
#: (the connect layer, a provider's consent screen, OAuth apps) and self-hosting. None of them is true of this app, in either edition: it
#: is one app on one computer, the person enters each key into it, and it keeps the keys itself. The part of an answer about this app
#: (``KnowledgeEntry.here``) never uses them; they appear only after an explicit ``SERVER`` or ``STACK`` lead
#: (tests/test_stack_knowledge_editions.py).
SERVER_ONLY_TERMS = re.compile(
    r"deploy(?:ment|ments|ed|ing)?\b|credential ?broker|connect layer|consent (?:screen|flow)|\boperators?\b|\bvault\b|kubernetes|"
    r"kubectl|\bhelm\b|\bclusters?\b|self-?host|\btenants?\b|your infrastructure|oauth app|hosted_oauth",
    re.IGNORECASE)


def server_only(e: KnowledgeEntry) -> bool:
    """Whether ``e`` speaks of the server product anywhere a person can read it (``SERVER_ONLY_TERMS``)."""
    return any(SERVER_ONLY_TERMS.search(t or "") for t in (e.question, e.answer, e.detail, e.source))


#: Entries the Mac App Store build does not serve although they have a part about this app: how the other edition is installed (a
#: download outside the Store, on other platforms).
STORE_LEAVES_OUT = frozenset({"install-editions"})
#: The part about this app as the Mac App Store build says it, where the shared wording also describes the other edition or platforms.
STORE_TEXT: Dict[str, str] = {
    "connect-agent": (
        "Open Connections, then Agents. Give the agent a name, choose its client (Claude Desktop, Claude Code, Cursor, Gemini CLI or another "
        "MCP client), tick what it may do, and press Connect. Copy the settings shown, once, into that client's own configuration: they start "
        "a small helper that comes with this app, which checks that it is talking to this app before it hands over the agent's token. The "
        "agent can then read what you allowed, for example your projects and dashboard figures. Whatever it proposes that would change "
        "something waits for you in Approvals; no agent can approve. Press Revoke under Agents to disconnect it."),
    "credentials": (
        "You enter each key yourself: a model's API key under Settings, Models, and an application's key under Connections, Apps, Connect & "
        "verify. The app keeps each one as an encrypted file (AES-256-GCM) in the sandboxed folder macOS gives it. The key that unlocks those "
        "files is not kept beside them: it is an item in your Keychain that the app created on its first start. A key is never shown back to "
        "you, written to a log, or returned to any page; the screens say only whether one is kept. It is used only for the address you "
        "entered it for, at the moment the app calls that address. Nothing of it goes to ReDevOps."),
}


def _store_entry(e: KnowledgeEntry) -> KnowledgeEntry:
    """``e`` as the Mac App Store build serves it: its part about this app only, with no server or stack part after a lead."""
    detail = "" if SERVER_ONLY_TERMS.search(e.detail or "") else e.detail
    return KnowledgeEntry(id=e.id, topic=e.topic, keywords=e.keywords, question=e.question, answer=STORE_TEXT.get(e.id, e.here),
                          source=e.source, detail=detail)


#: What the Mac App Store build serves (Store build 4 UI audit B4-01): every entry with a part about this app, as that part alone. An entry
#: only about the stack elsewhere (its architecture, its roadmap, licensing and commercial terms) and the parts after a SERVER or STACK lead
#: (server operations, secret managers, Kubernetes, the other edition's downloads) are not offered to a person of a Store app.
STORE_KNOWLEDGE: Tuple[KnowledgeEntry, ...] = tuple(_store_entry(e) for e in STACK_KNOWLEDGE if e.here and e.id not in STORE_LEAVES_OUT)


def knowledge() -> Tuple[KnowledgeEntry, ...]:
    """The curated entries, for the answers, the "what can I ask" menu and the model's choice. One set, written once (docs/EDITIONS.md):
    the desktop download serves every entry whole; the Mac App Store build serves each entry's part about this app (``STORE_KNOWLEDGE``)."""
    from agentic_os.projects.local_settings import store_build   # noqa: PLC0415 - the pages' own answer to "is this the Store build?"
    return STORE_KNOWLEDGE if store_build() else STACK_KNOWLEDGE


def help_questions() -> Tuple[dict, ...]:
    """The canonical questions, for an in-UI 'what can I ask Sidekick' menu: every entry whose question is about something a person of
    this app can have (a question about the server product, such as a sealed Vault, is still answered when asked, but not offered)."""
    return tuple({"id": e.id, "topic": e.topic, "question": e.question} for e in knowledge() if not SERVER_ONLY_TERMS.search(e.question))


_SHORT_WORD = 5      # a single short word is matched as a word ("pay" is not "payments", "pair" is not "repair", "gate" is not "investigate")
_INFLECTED = r"(?:s|es|d|ed|ing|ly)?"

#: Words of a question about the person's OWN business (money, orders, people who decide, limits). The curated answers here are about THIS
#: software (its licence, its handling of secrets and data, how it is governed), and several of their trigger terms are ordinary words
#: ("pay", "cost", "free", "how much", "how long", "token", "stored", "automatically") that a business question uses all the time: "any failed
#: payments?" and "how much did we refund?" are not about the licence. A question that uses these words is answered here only by a term that
#: is itself specific; otherwise Sidekick abstains and says so.
_BUSINESS = frozenset((
    "payment", "payments", "paid", "paying", "pays", "refund", "refunds", "refunded", "invoice", "invoices", "approver", "approvers",
    "approval", "approvals", "approve", "approves", "approved", "customer", "customers", "client", "clients", "order", "orders", "transfer",
    "transfers", "balance", "transaction", "transactions", "shipping", "plan", "plans", "tier", "tiers", "limit", "limits", "threshold",
    "overdue", "bill", "bills", "billing", "expense", "expenses", "purchase", "purchases", "supplier",
    "suppliers", "vendor", "vendors", "payroll", "revenue", "sales", "deal", "deals", "spend", "spending", "budget", "budgets", "quote", "quotes",
    "users", "late", "failed", "sign"))
#: What is specific enough (an anchor, or a phrase of at least this many characters) to answer a business-sounding question about the software itself ("what is the licence for refunds-bot?").
_SPECIFIC = 12
_ANCHORS = frozenset(("licence", "license", "licensing", "licensed", "licenced", "agpl", "commons clause", "open source", "open-source",
                      "commercially", "commercial use", "resell"))
_WORD = r"(?<![a-z0-9])"


_PRODUCT = ("software", "product", "stack", "platform", "app", "apps", "sidekick", "redevops", "agentic", "assistant", "you", "your", "it", "this", "hosted", "version", "managed", "self-hosted", "selfhosted")
_AGENT = ("ai", "model", "llm", "agent", "agents", "sidekick", "redevops", "stack", "platform", "app", "apps", "mission", "missions", "assistant")
_SECRETY = ("credential", "credentials", "token", "tokens", "secret", "secrets", "password", "passwords", "key", "keys", "api", "vault", "oauth")
#: A trigger term that is also an ordinary word ("secret" in "secret santa", "how long" in "how long is the drive", "free" in "free shipping") counts only
#: when the question also names something this software has: one of the companion words here (as a word, with its plain inflections). A term not
#: listed is specific enough to count alone. The curated answers each say what they are about, and a question that only shares a word with one is not
#: a question for it: Sidekick abstains instead.
_SEES = ("see", "sees", "secret", "secrets", "credential", "credentials", "password", "passwords", "key", "keys", "prompt", "leak", "store", "keep", "log", "read", "send", "share")
_SAFE = ("data", "files", "credentials", "secrets", "tokens", "agent", "agents", "ai", "model", "sidekick", "stack", "platform", "app", "actions", "step", "steps",
             "execute", "mission", "missions", "approval", "tool", "tools")
_NEEDS: Dict[str, Tuple[str, ...]] = {
    "does the model": _SEES, "does the ai": _SEES, "does the llm": _SEES, "model see": _SEES, "llm see": _SEES, "ai see": _SEES,
    "password": ("stored", "store", "kept", "encrypted", "vault", "handled", "handle", "safe", "logged", "leak") + _AGENT,
    "secret": _SECRETY + ("handled", "handle", "safe", "stored", "kept", "protected", "encrypt", "encrypted", "rotate", "leak", "logged", "prompt") + _AGENT,
    "secrets": _SECRETY + ("handled", "handle", "safe", "stored", "kept", "protected", "encrypt", "encrypted", "rotate", "leak", "logged", "prompt") + _AGENT,
    "token": ("credential", "credentials", "secret", "secrets", "oauth", "access", "refresh", "stored", "store", "kept", "leak", "logged", "revoke", "connect",
              "connected", "account", "app", "apps", "password"),
    "tokens": ("credential", "credentials", "secret", "secrets", "oauth", "access", "refresh", "stored", "store", "kept", "leak", "logged", "revoke", "connect",
               "connected", "account", "app", "apps", "password"),
    "stored": ("credential", "credentials", "token", "tokens", "secret", "secrets", "password", "passwords", "key", "keys", "vault", "data", "files", "documents",
               "account", "oauth", "encrypted"),
    "leak": _SECRETY + ("data", "prompt", "log", "logs", "sidekick", "stack", "redevops"),
    "scope": ("connect", "connected", "permission", "permissions", "access", "oauth", "account", "app", "apps", "google", "microsoft", "files", "data", "grant",
              "consent", "least", "read", "write"),
    "dangerous": ("action", "actions", "agent", "agents", "sidekick", "ai", "model", "execute", "run", "stack", "step", "steps", "mission", "missions", "tool", "tools"),
    "automatically": ("action", "actions", "agent", "agents", "sidekick", "ai", "model", "stack", "mission", "missions", "tool", "tools", "execute", "approval"),
    "safe": _SAFE,
    "is it safe": _SAFE,
    "gate": ("approval", "human", "action", "actions", "agent", "agents", "step", "steps", "ai", "sidekick", "stack", "policy", "send", "real"),
    "revoke": ("access", "app", "apps", "agent", "agents", "token", "tokens", "account", "connector", "google", "microsoft", "connection", "integration", "provider",
               "sidekick", "credentials", "permission", "permissions", "oauth", "drive", "email"),
    "disconnect": ("access", "app", "apps", "agent", "agents", "token", "tokens", "account", "connector", "google", "microsoft", "connection", "integration",
                   "provider", "sidekick", "credentials", "permission", "permissions", "oauth", "drive", "email"),
    "unlink": ("access", "app", "apps", "agent", "agents", "account", "connector", "google", "microsoft", "connection", "integration", "provider", "sidekick", "drive", "email"),
    "vault": ("secret", "secrets", "sealed", "seal", "unseal", "credentials", "key", "keys", "token", "tokens", "openbao", "stack", "redevops", "platform", "hashicorp"),
    "encrypt": ("data", "files", "credentials", "secrets", "tokens", "stored", "storage", "database", "vault", "disk", "password", "passwords", "rest"),
    "encrypted": ("data", "files", "credentials", "secrets", "tokens", "stored", "storage", "database", "vault", "disk", "password", "passwords", "rest"),
    "at rest": ("data", "files", "credentials", "secrets", "tokens", "stored", "storage", "database", "vault", "disk", "encrypted"),
    "offline": _PRODUCT + ("work", "works", "run", "runs", "use", "internet", "models", "model", "local", "editing", "documents", "files"),
    "cost": _PRODUCT, "price": _PRODUCT, "free": _PRODUCT, "pay": _PRODUCT, "trial": _PRODUCT, "how much": _PRODUCT,
    "retain": ("data", "files", "logs", "history", "documents", "conversations", "conversation", "my"),
    "retention": ("data", "files", "logs", "history", "documents", "conversations", "conversation", "policy", "period", "my"),
    "purge": ("data", "files", "logs", "history", "documents", "conversations", "account", "delete", "my"),
    "how long": ("keep", "kept", "store", "stored", "data", "files", "logs", "history", "retain", "delete", "deleted", "memory", "conversation", "conversations", "my"),
    "kept for": ("data", "files", "logs", "history", "documents", "conversations", "my", "it"),
    "sandbox": ("agent", "agents", "step", "steps", "code", "execute", "run", "isolated", "stack", "sidekick", "harness", "ai", "model", "tool", "tools"),
    "anomaly": ("metric", "metrics", "dashboard", "number", "numbers", "data", "kpi", "chart", "analytics", "sidekick", "explain", "spike", "drop", "changed"),
    "contradiction": ("document", "documents", "docs", "policy", "policies", "knowledge", "files", "notes", "sources"),
    "certified": _PRODUCT + ("soc", "iso", "gdpr", "hipaa", "security", "compliance", "audit"),
    "certification": _PRODUCT + ("soc", "iso", "gdpr", "hipaa", "security", "compliance", "audit"),
    "regulator": _PRODUCT + ("data", "compliance", "audit", "gdpr", "hipaa"),
    "architecture": ("stack", "system", "platform", "redevops", "sidekick", "agentic", "software", "product", "app", "overall", "overview", "design"),
    "trajectory": ("agent", "agents", "governance", "team", "stack", "sidekick", "watch", "across", "mission", "missions"),
    "mailbox": ("connect", "access", "read", "ingest", "see", "email", "gmail", "outlook", "account", "sidekick", "stack"),
    "get help": ("you", "your", "team", "support", "human", "someone", "person", "redevops", "sidekick", "product", "stack", "app", "software", "contact"),
    "do nothing": ("agent", "agents", "sidekick", "ai", "model", "intervene", "intervention", "act", "action", "stack", "proactive", "approval"),
    "install all": ("app", "apps", "stack", "connector", "connectors", "everything", "sidekick", "redevops", "agentic"),
    "install everything": ("app", "apps", "stack", "connector", "connectors", "sidekick", "redevops", "agentic"),
    "still pending": ("approval", "approvals", "approved", "action", "actions", "agent", "agents", "request", "requests", "proposal", "proposals", "sidekick", "stack"),
    "stay pending": ("approval", "approvals", "approved", "action", "actions", "agent", "agents", "request", "requests", "proposal", "proposals", "sidekick", "stack"),
    "stays pending": ("approval", "approvals", "approved", "action", "actions", "agent", "agents", "request", "requests", "proposal", "proposals", "sidekick", "stack"),
}
#: Idioms that contain a trigger word and mean something else.
_IDIOMS = ("secret santa", "secret sauce", "secret menu", "secret garden", "secret admirer", "secret recipe", "secret weapon", "top secret", "open secret",
           "free of charge", "free time", "free shipping", "free lunch", "free speech", "free parking", "free kick")


def _word_in(word: str, t: str) -> bool:
    return re.search(_WORD + re.escape(word) + _INFLECTED + r"(?![a-z0-9])", t) is not None


def _mentions(keyword: str, t: str) -> bool:
    """Whether the lowercased question ``t`` carries ``keyword``. A phrase, a hyphenated or a longer term is matched as before, as a substring
    (it is specific enough), starting at a word. A short single word stands for itself and its plain inflections only: a licensing keyword ``pay`` read inside
    "payments" answered a question about failed payments with the licence, and ``pair`` inside "repair" answered one about repairs with where
    the model runs. A term that is also an ordinary word (``_NEEDS``) counts only beside a word that names something this software has."""
    if keyword.isalpha() and len(keyword) <= _SHORT_WORD:
        if not _word_in(keyword, t):
            return False
    elif re.search(_WORD + re.escape(keyword), t) is None:      # a phrase starts at a word: "connect my crm" is not inside "disconnect my crm"
        return False
    needs = _NEEDS.get(keyword)
    return needs is None or any(_word_in(w, t) for w in needs)


def _is_business_question(t: str) -> bool:
    return any(w in _BUSINESS for w in re.findall(r"[a-z]+", t))


def answer_stack_question(text: str) -> Optional[KnowledgeEntry]:
    """Best-matching authoritative entry for a stack/security/privacy question, or ``None``.

    Deterministic keyword scoring: an entry scores by how many of its trigger terms appear as
    substrings of the lowercased question (a short single word, as a word); the highest score wins (ties → first in declaration
    order). Terms are specific (often multi-word) so ordinary Mission requests don't match."""
    t = (text or "").lower()
    for idiom in _IDIOMS:
        t = t.replace(idiom, " ")
    business = _is_business_question(t)
    best: Optional[KnowledgeEntry] = None
    best_score = 0
    for entry in knowledge():
        # weight by keyword length: a specific multi-word phrase ("does the ai", "see my token")
        # outweighs a generic single term ("token") that several topics legitimately share.
        score = sum(len(kw) for kw in entry.keywords
                    if _mentions(kw, t) and (not business or kw in _ANCHORS or (len(kw) >= _SPECIFIC and re.search(r"[ -]", kw))))
        if score > best_score:
            best, best_score = entry, score
    return best if best_score > 0 else None
