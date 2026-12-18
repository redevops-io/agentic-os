# Workflow templates

Four ready-to-run workflows that read and write across Twenty, Chatwoot, ERPNext, Lago and Listmonk:

| template | reads | writes, after a person approves | approved by |
|---|---|---|---|
| Lead to follow-up | Twenty (the lead), Listmonk (blocklist or unsubscribed), Chatwoot (earlier conversations) | one outgoing message in Chatwoot; a note on the lead in Twenty | the person who launched it, or another approver |
| Overdue invoice recovery | ERPNext or Lago (the overdue invoice), Twenty, Chatwoot | one reminder in Chatwoot; a comment on the Sales Invoice (or, for a Lago invoice, on the ERPNext Customer) | the person who launched it, or another approver |
| Support escalation | Chatwoot (the urgent conversation), Twenty (the account), ERPNext (open sales orders) | a private note in the conversation; a task on the person and their company in Twenty; a DRAFT purchase order in ERPNext when a supplier is set in Your context | the person who launched it, or another approver |
| Month-end payment correction | ERPNext (a payment the bank's own statement contradicts) | the payment entry cancelled and amended to the bank's amount, read back with the invoice's outstanding amount | **another person** (separation of duties) |

Code: `agentic_os/workflows/` (`spec.py` the definition format, `templates.py` the four templates, `runner.py` a run, `routes.py` the
Projects API). The writes they add to the governed writes are in `agentic_os/governed_writes/workflow_actions.py`.

## Definition format

A template is a `TemplateSpec`: what it needs (`Need(app, why, required)`), whether a model is used (`none` for all four: every text is
written from the person's context and what was read), and its steps. Each `StepSpec` declares:

- the app it reads or writes;
- the context keys it uses (declared in the template's `ContextSupport`, so the person sees and sets them under Your context);
- for a write: the approval stage it belongs to, the governed-write action, the business key, and the read-back that proves it.

`candidates(env, sample)` lists the records a run can start on; `plan(env, subject_id)` reads, drafts and returns the stages to approve.
Writes of one stage are approved together as one governed-write request (`workflows.request_steps`), each step validated and read back on its own.

## A run

1. **Preview**: the plan is computed from the connected apps and the person's context; its digest is shown with it.
2. **Launch** (a person only; `human_only` routes): the plan is computed again and must have the same digest. A blocked plan, a duplicate
   business key, or a "Run with sample data" on a record that is not sample data (an address outside the reserved example domains) is refused.
   The run gets its own authority envelope (only its template's write actions, tier 1, at most 20 actions, expiring with the request).
3. **Each stage**: the business key is claimed in the authority ledger, then one governed-write request is proposed. It waits in Approvals.
4. **Decision**: approved, it is performed once and read back; refused or expired, nothing was written and the business key is free again.
   An outcome that is not known holds the key: the run needs attention and nothing is repeated automatically.
5. **Cancel** revokes the run's authority at once, so its waiting request cannot be performed.

Every write carries its business key (`[wf-…]`) into the application. With every local record lost, a second run finds it there and
changes nothing (the support escalation's plan refuses a conversation whose private note already carries it).

## Connections

Reads and writes use the apps the person connected (`agentic_os/app_connections.py`), read at the moment of use; the deployment's
environment writers still apply where set. A Twenty connected this way writes for real unless `TWENTY_WRITE_SHADOW_MODE` is set to 1;
the environment-configured Twenty keeps its shadow default.

## Month-end payment correction: invariants

- It is proposed only where `AGENTIC_OS_PAYMENT_CORRECTIONS=1` and the bank's own statement export is configured
  (`agentic_os/governed_writes/payment_correction.py`); otherwise the template is listed as not ready.
- The person who launched the run is recorded as its proposer (`on_behalf_of`). That person can neither approve nor refuse the request;
  the proposer is part of the approved digest. A request with a proposer is never decided by a standing preauthorization.
- Where nobody else can approve for the tenant (one person on an installed app), the plan is blocked and nothing is proposed.
- The approver must attest to the evidence. The correction is never retried automatically after an unknown outcome.
- `reconcile_unknown` is not used.

## Tests

- Unit tests with in-memory apps: `tests/test_workflow_templates.py`.
- Real services: `packaging/acceptance/workflows/run.sh <state dir>` starts throwaway Twenty, Chatwoot, ERPNext, Lago and Listmonk on
  loopback ports under a compose project of its own, seeds one synthetic business, runs all four templates (no change before approval, a
  refusal changes nothing, approval is read back from the apps, a second launch sends nothing), runs them again with every local record
  deleted, and removes its project.
