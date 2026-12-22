# Synthetic statement qualification

This is a test, never evidence from a financial institution. The statement was frozen before the sandbox deposits. Only a synthetic USD sandbox with the two named demo accounts is eligible. The new deposits affect demo balances. They have their own NR-SYNTH namespace and do not stand for Stripe payouts.

Use the existing coordinated SeedClient after verifying the configured sandbox company and realm. Call qualify(client, realm=realm, company=company, account_ids=(bank_id, clearing_id)) for an observation-only pass. For initial fixture setup add apply=True, using the dedicated sandbox only with the configured sandbox identifiers. On a lost acknowledgement stop and observe the existing deposits before considering any new request. Never use a fresh request ID to retry the same deposit.

Expected outcomes are A and E matched, B duplicated, C one cent short, D missing and F unmatched. D and F intentionally have identical amounts. The narrow test compares reference cardinality and amount, then exercises the existing processor reconciliation for unambiguous references. No authorization to settle or repair discrepancies follows from the result.
