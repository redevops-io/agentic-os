# Workflow templates

Four ready-to-run workflows that read and write across Twenty, Chatwoot, ERPNext, Lago and Listmonk:

| template | reads | writes, after a person approves | approved by |
|---|---|---|---|
| Lead to follow-up | Twenty (the lead), Listmonk (blocklist or unsubscribed), Chatwoot (earlier conversations) | one outgoing message in Chatwoot; a note on the lead in Twenty | the person who launched it, or another approver |
| Overdue invoice recovery | ERPNext or Lago (the overdue invoice), Twenty, Chatwoot | one reminder in Chatwoot; a comment on the Sales Invoice (or, for a Lago invoice, on the ERPNext Customer) | the person who launched it, or another approver |
| Support escalation | Chatwoot (the urgent conversation), Twenty (the account), ERPNext (open sales orders) | a private note in the conversation; a task on the person and their company in Twenty; a DRAFT purchase order in ERPNext when a supplier is set in Your context | the person who launched it, or another approver |
| Month-end payment correction | ERPNext (a payment the bank's own statement contradicts) | the payment entry cancelled and amended to the bank's amount, read back with the invoice's outstanding amount | **another person** (separation of duties); team deployments only |

Code: `agentic_os/workflows/` (`spec.py` the definition format, `templates.py` the four templates, `runner.py` a run, `routes.py` the
Projects API). The writes they add to the governed writes are in `agentic_os/governed_writes/workflow_actions.py`; who holds which credential
is in `agentic_os/governed_writes/people.py`.

## Definition format

A template is a `TemplateSpec`: what it needs (`Need(app, why, required)`), whether a model is used (`none` for all four: every text is
written from the person's context and what was read), and its steps. Each `StepSpec` declares:

- the app it reads or writes;
- the context keys it uses (declared in the template's `ContextSupport`, so the person sees and sets them under Your context);
- for a write: the approval stage it belongs to, the governed-write action, the business key, and the read-back that proves it.

`candidates(env, sample)` lists the records a run can start on; `plan(env, subject_id)` reads, drafts and returns the stages to approve.
Writes of one stage are approved together as one governed-write request (`workflows.request_steps`), each step validated and read back on its own.
The approval card lists every change: the recipient's name and address for a message, the exact text, and every line of a draft order.

## A run

1. **Preview**: the plan is computed from the connected apps and the person's context; its digest is shown with it.
2. **Launch** (a person only): the plan is computed again and must have the same digest. A blocked plan, a duplicate
   business key, or a "Run with sample data" on a record that is not sample data (an address outside the reserved example domains) is refused.
   The run gets its own authority envelope (only its template's write actions, tier 1, at most 20 actions, expiring with the request).
3. **Each stage**: the business key is claimed in the authority ledger, then one governed-write request is proposed. It waits in Approvals.
4. **Decision**: approved, it is performed once and read back; refused or expired, nothing was written and the business key is free again.
   An outcome that is not known holds the key: the run needs attention and nothing is repeated automatically.
5. **Following** happens right after each decision and when the person refreshes the run (`POST /api/workflows/runs/{id}/refresh`).
   Reading a run (`GET`) changes nothing.
6. **Cancel** first revokes the run's authority. If that cannot be recorded, the run is not cancelled and the person is told. Then it
   withdraws the run's waiting request: the request leaves Approvals as `withdrawn`, nothing is written, and its business key is free again.

Once a stage is done, its business key stays taken. **A lead or an invoice is never followed up a second time by these templates once its
follow-up was sent**, and a conversation is escalated only once. This is deliberate for this release.

## Business keys in the applications

Every keyed write carries its business key (`[wf-…]`) into the application. The key is a MAC over the template, the stage and the record.
It is keyed with a secret derived from the installation's approval secret (`AGENTIC_OS_APPROVAL_SECRET`), so nobody without that secret can
write a note that passes for it. A grouped request carries the stage and record its keys were made for, and each key is checked against
them before anything is written. Without the approval secret no workflow is planned. Rotating the approval secret starts a new set of keys:
keys written before the rotation are no longer recognised, so a run whose local records were lost after a rotation could send again.

A message to a customer is sent only after a reservation note with its key is in the conversation. Before sending, every message of every
conversation of the contact is read, page by page:

- a reservation followed by the reserved message: already sent, nothing is sent again. The reservation records a MAC of the approved
  text, and only an outgoing message with exactly that text counts; another reply after it, by a person or an automation, does not;
- a reservation without the reserved message after it: an earlier attempt did not finish. Nothing is sent; the outcome is unknown and
  held for a person.

Notes and tasks in Twenty are read to the last page before one is written. With every local record lost (runs, ledger), a second run finds
the keys in the applications and changes nothing.

## Who may use workflows

Every workflow route, reads included, has a `human_only` policy with `writes:decide`, judged with the same route-authorization code as
the rest of Projects.

A run belongs to one tenant: the installed app's person, or on a hosted deployment the deployment's own tenant (`PROJECTS_TENANT`). The
people who can use its runs are:

- the deployment's own credentials (the operator sign-in, the admin token, a declared single owner);
- the tenant's approver.

A requester credential never launches, sees or stops a run, and another tenant's approver gets "not found".

**One tenant per hosted deployment.** A hosted deployment serves workflows to its own tenant (`PROJECTS_TENANT`) and that tenant's
people only. Every other tenant's credentials see no templates and no runs. To run workflows for several tenants, run one deployment per
tenant. Financial workflows (overdue
invoices, payment corrections, and support escalations, which read sales orders) need the tenant's financial-data grant
(`egress:financial`), as the gateway's readers do. E-mail addresses
in the list of records one can run on are masked.

## Connections and the installation setting

Reads and writes use the apps the person connected (`agentic_os/app_connections.py`), read at the moment of use. The deployment's
environment writers still apply where set.

- A Twenty connected this way writes for real unless `TWENTY_WRITE_SHADOW_MODE` is set to 1. The environment-configured Twenty keeps its
  shadow default.
- A Chatwoot connection needs its account id (a number). There is no default account. A connection saved without one (the field used to
  be optional) is reported as needing it, for reads and writes alike: the workflows and the dashboards say "connect Chatwoot again with its
  account id", and nothing is read from or written to account 1. Where the deployment also configured its own Chatwoot, a person's
  connection that cannot be used is not replaced by the deployment's: the workflows and the governed writes say it needs its account id.

A template is ready only once the apps it needs are connected. Messages go out only through the person's own connected Chatwoot inbox, and
only after a person approved the exact text and recipient.

`AGENTIC_OS_WORKFLOWS` turns this off per installation:

- `on` (default): as above;
- `no-messages`: no message to a customer is proposed or sent. Lead to follow-up and Overdue invoice recovery are not ready, and a message
  approved earlier is not sent;
- `off`: the workflow routes are not mounted.

Any other value counts as `off`.

The Mac App Store build has the same default as the full desktop app (`on`): the Store app and the desktop app keep the same functions.
On both, the month-end payment correction stays refused, because one person uses the app (see below).

## Separation of duties: people, not credentials

A credential is a way to sign in, and one person can hold several. Separation of duties compares **people**: a credential is mapped to the
person who holds it, and the proposer and the approver must be two different, known people.

### Credentials: what the server identifies

The credential is the principal that `agentic_os.products.principal.current_principal` resolves for the request. It always comes from a
credential the server validated; nothing in a request body names a person.

| principal | how the server identifies it |
|---|---|
| `local-owner` | the installed app's session, from its local gate |
| `operator` | the operator's HTTP Basic sign-in (`OPERATOR_BASIC_AUTH`) |
| `admin` | the deployment's admin token (`AGENTIC_OS_CONTROL_TOKEN`), as `Authorization: Bearer` |
| `approver:<tenant>` | a tenant's approver token (`AGENTIC_OS_APPROVER_TOKENS`) |
| `requester:<tenant>` | a tenant's requester token (`AGENTIC_OS_TENANT_TOKENS`); it never decides |
| `<name>` | the `principal.single_owner` declared in the products registry, on a deployment only one person can reach |

`agentic_os.governed_writes.people.current_person()` is that principal mapped to a person.

### Declaring people on a hosted deployment

`AGENTIC_OS_PEOPLE` is a JSON object, `person -> [principal, ...]`, set by whoever runs the deployment:

- One person holding two credentials. Robin runs the deployment with the operator sign-in AND the admin token; Sam is the tenant's
  bookkeeper:

  ```json
  {"robin": ["operator", "admin"], "sam": ["approver:acme"]}
  ```

  Robin's corrections are approved only by Sam. Robin's admin token is refused as well as Robin's operator sign-in, because both belong
  to Robin.

- The same two credentials held by two people:

  ```json
  {"robin": ["operator"], "kim": ["admin"]}
  ```

  What Robin launches with the operator sign-in, Kim can approve with the admin token.

### When the mapping is unknown: fail closed

- **Not set.** The deployment's own credentials (`local-owner`, `operator`, `admin`) are one person, and every other credential belongs to
  nobody known.
- **A credential nobody named,** or one that does not verify, belongs to nobody. Nobody is never "another person": both sides must be named,
  and named differently.
- **A setting that cannot be used** names nobody. That includes invalid JSON, a credential listed for two people, or two entries for one
  person: names are compared without case or surrounding spaces, so `"Robin"` and `"robin "` are one person. In that case no correction
  can be launched or approved.
- **Where no other known person** holds a credential that can decide for the tenant, a workflow that needs a second approver is blocked
  before anything is proposed (`can_launch: false`, with the reason).

Tests:

- `tests/test_workflow_routes_hosted.py::test_B2_the_people_mapping_is_built_on_the_principal_the_server_validated` checks the mapping
  on the principal resolver itself.
- `test_B2_R1_one_person_with_two_credentials_cannot_launch_and_approve_a_correction` checks the negative case through the HTTP routes:
  one person with two credentials is refused with both.

On the installed app only its own session (`local-owner`) decides, so a correction is never offered there (see below).

## Month-end payment correction: team deployments only

The month-end payment correction is for team deployments: a hosted Projects where at least two verified people use the same tenant.
On the installed desktop app (and its Store build) there is one person, who can never be their own second approver. There the template is
listed as **Needs a second approver — available on team deployments**, with a one-line explanation, and offers no Run and no Run with
sample data. Its records, preview and launch are refused there (`refused`, 403). The other three templates stay fully available on the
installed app.

The rule itself is the same everywhere: nobody approves a correction they launched. It is qualified on a hosted deployment with two
distinct people (`AGENTIC_OS_PEOPLE`): the launcher's operator sign-in and admin token are both refused, and the tenant's approver,
named as another person, approves (`tests/test_workflow_routes_hosted.py` and the real-services run).

## Month-end payment correction: invariants

- It is proposed only where `AGENTIC_OS_PAYMENT_CORRECTIONS=1` and the bank's own statement export is configured
  (`agentic_os/governed_writes/payment_correction.py`). Otherwise the template is listed as not ready.
- The person who launched the run is recorded as its proposer (`on_behalf_of`). The proposer is part of the approved digest.
- It is decided only by a credential that `AGENTIC_OS_PEOPLE` maps to ANOTHER person than the one holding the launching credential. The
  launcher's other credentials are refused too. A credential nobody named is never "someone else".
- Where no other known person holds a credential that can decide for the tenant, the plan is blocked and nothing is proposed. This is the
  case for one person on an installed app, and wherever `AGENTIC_OS_PEOPLE` is not set.
- A request with a proposer is never decided by a standing preauthorization.
- When the request is proposed, it records the proposer's person and the people mapping in force at that moment, with the mapping's
  digest. A decision is judged against that recorded mapping AND the mapping in force at decision time, and it is refused if either one
  maps the approver to the proposer, or to nobody. Changing `AGENTIC_OS_PEOPLE` after a launch therefore never turns the launcher's other
  credential into "someone else". A request whose recorded person is missing is refused (propose it again).
- The approver must attest to the evidence. The correction is never retried automatically after an unknown outcome.
- `reconcile_unknown` is not used.

## Tests

- Unit tests with in-memory apps: `tests/test_workflow_templates.py`.
- The hosted routes, tenants and separation of duties: `tests/test_workflow_routes_hosted.py`. It runs the real correction against an
  ERPNext fake that speaks ERPNext's HTTP API.
- Real services: `packaging/acceptance/workflows/run.sh <state dir>`.
  1. It starts throwaway Twenty, Chatwoot, ERPNext, Lago and Listmonk on loopback ports, under a compose project of its own, and seeds one
     synthetic business.
  2. It drives the templates through the Projects HTTP routes:
     - templates 1 to 3 on the installed app's routes (its local gate and session, with the apps connected through its connection routes);
     - template 4 on the installed app: listed for team deployments only, its records, preview and launch refused;
     - template 4 on a hosted app: the operator launches, the same person's admin token is refused, and the tenant's approver (named as
       another person) approves.
  3. It runs them again with every local record deleted, and removes its project.
