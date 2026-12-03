# Business contracts and the identity graph (integration phase I-2)

Everything on this page is **fixture-tested**: the tests build their own records, nothing talks to a provider, and no real service or sandbox was used. The machine-readable record is [`agentic_os/integrations/business/integration_status.yaml`](../../agentic_os/integrations/business/integration_status.yaml).

The contracts live in `runtime-contracts` (`runtime_contracts.business`, with the interaction protocol extended; see its `docs/BUSINESS_CONTRACTS.md`). **This code needs a `runtime-contracts` release that contains that module**; `pyproject.toml` pins `runtime-contracts` v0.3.18, which contains it.

## What is canonical

| Concern | Canonical form | Where |
|---|---|---|
| Lead, contact, account, opportunity, invoice (and line, receivable), payment (and charge, refund), ticket, order, campaign, appointment | `runtime_contracts.business.BusinessObject` family: tenant, kind from `EntityKind`, `Money` in integer minor units, typed `x-` extensions, `rcv1` identity that ignores provenance | runtime-contracts |
| A message in a conversation | `InteractionEvent` (extended: channels `sms`, `instagram`, `messenger`; direction, sender, recipients, subject, evidence refs, tenant) and `DeliveryReceipt` with the closed `DeliveryStatus` vocabulary | runtime-contracts |
| A send | `SendRequest` / `SendReceipt`, which generalise the email send and link to a `ConnectivityBinding` and to the consent decision | runtime-contracts |
| How a person can be reached | `ContactPoint`: email (case-folded), E.164 phone, channel handle; one key string | runtime-contracts |
| Who is who | The persisted identity graph (`integration/identity_graph.py`), returning `IdentityRecord` | this repository |
| Consent and suppression | `ConsentRecord` and the consent store (phase I-1) | both |

`Message` is not a business object: there is one message model.

## The four older copies and where each one goes

| Legacy | Promoted | Adapter (`integrations/business/promote.py`) | What does not convert (refused, with a reason) |
|---|---|---|---|
| `integrations/business/contracts.py`: `BusinessObject` and its 14 object classes | the `BusinessObject` family | `to_promoted` / `from_promoted` | an amount with no currency; a currency that is not three letters; a provider name with spaces; a date that is not ISO 8601; on the way back, extensions, a phone number, consent references, two currencies in one record |
| `integrations/business/contracts.py`: `Message` | `InteractionEvent` | `message_to_interaction` / `interaction_to_message` | a channel the protocol does not name; media, transcripts and replies on the way back (the legacy class has no field for them) |
| `world/objects.py`: `CanonicalObject` | `BusinessEntity` (attributes as `x-world` extensions, canonical id as the `world` external id) | `canonical_object_to_entity` / `entity_to_canonical_object` | an attribute that is a float, `None` or a container; an entity not made from a `CanonicalObject` |
| `integration/contracts.py`: `CanonicalEntity` | `IdentityRecord`; its aliases and bindings seed the identity graph | `canonical_entity_to_record` / `record_to_canonical_entity`, `seed_arguments` | contact points on the way back (the legacy entity has aliases only) |

Round trips are exact on the business facts (`from_promoted(to_promoted(x))` equals `x`, same `digest()`), with these deliberate normalisations: a currency is upper-cased (a provider that said `usd` comes back `USD`), `external_ids` keys are lower-cased (the resolution ladder compares them lower-case), and an `IdentityRecord` keeps bindings sorted.

Other consumers of the legacy shapes were found by search and are untouched: `commercial/identity.py` (typed views over `CanonicalEntity`), `economics/erpnext_events.py`, `world/adapters.py`, `world/seeder.py`, `mission/unified_demo.py`, and the connectors' `normalize.py`.

## Deprecation and migration

All four are marked deprecated in their module docstrings and here. **Nothing is deleted and no direct publisher is touched.** A legacy copy may be removed only when all of these hold for it:

1. the promoted form and the adapter exist and the round-trip tests pass (this phase: done for all four);
2. every producer that builds the legacy shape has moved to the promoted one, or goes through the adapter (not done: the connectors' `normalize.py` and the `world` seeders still build legacy objects);
3. `migrate_legacy_records` has run on the persisted records of every deployment that stores `to_dict()` output, with no unexplained rejection;
4. a release of `runtime-contracts` containing `runtime_contracts.business` is the pinned one.

`migrate_legacy_records(records, tenant=...)` reads persisted legacy `to_dict()` records, checks each stored digest against its content, converts, and returns what converted and what was rejected with its index and reason. A rejection never aborts the others, and nothing is dropped silently. An invoice's `line_digests` are rewritten to the promoted line identity for the lines in the same batch; the others are kept as given and counted.

Order of work after this phase: producers (`normalize.py`) emit promoted objects through the adapter; the world seeders read `BusinessEntity`; `CanonicalEntity` consumers (`commercial/identity.py`) read `IdentityRecord`; then removal, one legacy copy at a time, each with its own compatibility and migration test.

## The identity graph

`SqliteIdentityStore` (`open_identity_store(path)`) keeps, per tenant: entities; contact points (`ContactPoint.key`, unique per tenant, so a lookup is exact); `(system, external_id)` bindings; an append-only lineage; parked observations awaiting a person; and the pairs a person has said are different. One SQLite file, `0700` directory, `0600` files, `synchronous=FULL`, write transactions `BEGIN IMMEDIATE`.

**Feeding it.** `observe(tenant, points=..., bindings=..., name=...)` (or `observe_object` for a promoted business object) applies one observation:

| Observation | Result |
|---|---|
| no point known | a new entity |
| points of one entity, nothing new | the same entity, seen again |
| points of one entity and something new | the existing `resolve_entity` ladder scores it. `RESOLVED` (an exact email, an external id or a binding) attaches the new points. `PROBABLE` (an exact phone and nothing stronger) is **parked**, or attached and marked probable only when the caller passes `allow_probable=True` |
| points of two or more entities | **parked** with the ladder's verdict (`AMBIGUOUS` when the matches are comparably strong). Never decided by the store |

The ladder gained one rung for this: an exact phone, at 0.88, below the `resolved` threshold because a number is shared and reassigned. Nothing changes for callers that do not set `EntityQuery.phone`.

**Acts by a person.** `merge`, `split`, `unmerge`, `confirm` and the three ways to resolve a parked item (`approve`: merge and attach; `separate`: mark the entities different and make a new entity for what is new; `dismiss`) need a named actor; `"system"` is refused. A merge records which points and bindings moved, so `unmerge` restores them (what was attached after the merge stays). `split` and `unmerge` record the two entities as different, and an observation that links a pair already decided different returns `conflict` instead of parking again. The lineage holds only the operation, opaque ids, the actor and the time; the points that moved are in a separate table that erasure removes.

**Erasure.** `erase(tenant, subject, actor=...)` takes a contact point or an entity id and removes the contact points, bindings, name, lineage detail and every parked item about the subject, and everything merged into that entity (a merge said they were one person; `split` first if that was wrong). It runs with `secure_delete` on and truncates the write-ahead log, and leaves a tombstone row with an opaque id. `find_remnants(values)` searches every text column of every table and the raw bytes of the database, its log and its shared-memory file; the tests assert it finds the values before and nothing after. This is file deletion, not a wipe of the medium: backups and file-system snapshots are outside what a store can reach. A suppression in the consent store is deliberately kept: an opt-out must survive the erasure of the person who made it.

**The world `IdentityGraph` surface.** `store.graph(tenant)` offers `register`, `derive`, `resolve`, `reverse` and `projections` with the same behaviour as `runtime_contracts.world.IdentityGraph` (tested side by side), persisted and tenant-scoped. Where the in-memory graph silently overwrote, this one refuses a native id that belongs to another entity.

### Why a SQLite table and not the shared graph contracts

The graph contracts (`aos.graph/v1`, `SqliteGraphProvider`) were considered first and do not express this store:

* **Scopes.** `GraphScope` has two kinds, `session_document` (tied to a source registration) and `user_memory` (one owner, explicit retention). A tenant-wide business identity store is neither. A third kind would be a change to the contract, which belongs to the graph workstream.
* **Nodes and lookups.** Nodes carry no properties. A contact point is a property of a node that must be found by value, unique per tenant, and moved between nodes on a merge; the contract offers traversal from known seeds, not that lookup.
* **Edges.** Every edge needs provenance with an evidence span and an extractor, and edge ids are content hashes of the claim. A merge, a split and an unmerge are acts by a person that must be undone and recorded, not claims extracted from a document.
* **Erasure.** `drop(scope)` removes a whole scope. Erasing one person out of a tenant's identities, with a remnants check, is not a scope operation.

So the store is a plain table behind `IdentityGraphPort`, the one interface callers depend on (`open_identity_store` is the only constructor they use). It does not import `runtime_contracts.graph`, and a test imports it with that package blocked. If the graph contracts later gain a business scope, a backend over them can implement the same port, and the merge decisions could additionally be projected as `core.duplicates` edges; neither is done. Relate and graph completion are not prerequisites for anything here.

## What is tested, and what is not

Fixture-tested (`tests/test_integration_business_promote.py`, `tests/test_integration_identity_graph.py`): every legacy class round-trips; refusals say why; persisted legacy shapes migrate, with digest checking; the ladder's verdicts decide attachment; nothing merges without a person; lineage, split and unmerge; tenant isolation in every operation; persistence across a restart; twelve concurrent observations of one new contact make one entity; erasure with a remnants check; the store imports and works with the graph package blocked.

Not done: a real service or provider sandbox for any of it; migrating the producers and consumers listed above; a store over the graph contracts; name-based candidate search (candidates come only from shared keys, so two records with the same name and no shared key are two entities until a person says otherwise); automatic expiry of parked items; multi-process fairness beyond SQLite's own locking.
