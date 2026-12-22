"""Synthetic bank statement qualification. Never evidence of an actual bank settlement."""
import csv
import hashlib
from collections import Counter
from decimal import Decimal
from pathlib import Path

from agentic_os.integration.providers.quickbooks_core import api_base
from agentic_os.integration.reconciliation import BalanceTxn, reconcile

DATE = "2026-12-15"
PREFIX = "NR-SYNTH-20261222-v1/"
BOOKS = {"A1": 10237, "B1": 5118, "B2": 5118, "C1": 8939, "E1": 2707, "F1": 3415}
STATEMENT = Path(__file__).with_name("statement.csv")


def statement():
    raw = STATEMENT.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != "2fa0c8c2ad8ce2674cf23a3a1b1017ca5c8cc472073538216a396752b455521b":
        raise ValueError("unknown statement revision")
    return [(r["line_id"], r["reference"], r["date"], r["currency"], int(r["amount_minor"]))
            for r in csv.DictReader(raw.decode().splitlines())]


def compare(lines, books):
    """Classify by reference first. Equal amounts alone cannot identify a payment."""
    def index(rows):
        out = {}
        ids = set()
        for uid, ref, day, currency, cents in rows:
            if not uid or uid in ids or not ref or day != DATE or currency != "USD" or type(cents) is not int or cents <= 0:
                raise ValueError("invalid statement or book evidence")
            ids.add(uid)
            out.setdefault(ref, []).append(cents)
        return out

    left, right = index(lines), index(books)
    result = {}
    for ref in sorted(left.keys() | right.keys()):
        bank, book = left.get(ref, []), right.get(ref, [])
        if len(bank) > 1 or len(book) > 1:
            result[ref] = "duplicate"
        elif not book:
            result[ref] = "missing_in_books"
        elif not bank:
            result[ref] = "unmatched_book"
        else:
            result[ref] = "matched" if bank == book else "amount_difference"
    return result


def _minor(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or not -2 <= amount.adjusted() <= 8 or len(amount.as_tuple().digits) > 20:
        raise ValueError("invalid money")
    numerator, denominator = amount.as_integer_ratio()
    cents, rest = divmod(numerator * 100, denominator)
    if rest or cents <= 0:
        raise ValueError("invalid cents")
    return cents


def qualify(client, *, realm, company, account_ids, apply=False):
    """Existing SeedClient only. The fixed test never posts a processor payout."""
    if (client.environment != "sandbox" or client._base != api_base("sandbox")
            or not realm or client.realm_id != realm or not company
            or client.company_info().get("CompanyName") != company):
        raise ValueError("sandbox only")
    lines = statement()

    def account(name, kind):
        rows = client.query("Account", {"Name": name}, max_results=2)
        if len(rows) != 1 or rows[0]["Name"] != name or rows[0].get("Active") is not True:
            raise ValueError("missing active demo account")
        row = rows[0]
        if row["AccountType"] != kind or row["CurrencyRef"]["value"] != "USD":
            raise ValueError("wrong demo account")
        return str(row["Id"])

    bank = account("Stripe Payout Bank (demo)", "Bank")
    clearing = account("Stripe Clearing (demo)", "Other Current Asset")

    if type(apply) is not bool or account_ids != (bank, clearing) or bank == clearing:
        raise ValueError("configured account mismatch")

    def check(item, key):
        if (item["PrivateNote"] != PREFIX + key or item["TxnDate"] != DATE
                or item["CurrencyRef"]["value"] != "USD"
                or item["DepositToAccountRef"]["value"] != bank or len(item["Line"]) != 1
                or item["Line"][0]["DepositLineDetail"]["AccountRef"]["value"] != clearing
                or item["Line"][0]["DetailType"] != "DepositLineDetail"
                or item["Line"][0].get("LinkedTxn") or item.get("LinkedTxn") or item.get("CashBack")):
            raise ValueError("unexpected deposit identity")
        amount = _minor(item["TotalAmt"])
        if amount != BOOKS[key] or _minor(item["Line"][0]["Amount"]) != amount:
            raise ValueError("unexpected deposit amount")
        return (item["Id"], key[0], item["TxnDate"], item["CurrencyRef"]["value"], int(amount))

    def read():
        observed = {}
        for item in client.query("Deposit", all_pages=True, max_pages=10):
            note = item.get("PrivateNote") or ""
            if note.startswith(PREFIX):
                key = note[len(PREFIX):]
                if key not in BOOKS or key in observed:
                    raise ValueError("ambiguous synthetic deposit")
                observed[key] = check(item, key)
        return observed

    existing = read()
    if apply:
        for key, cents in BOOKS.items():
            if key in existing:
                continue
            body = {"TxnDate": DATE, "PrivateNote": PREFIX + key, "DepositToAccountRef": {"value": bank},
                    "Line": [{"Amount": Decimal(f"{cents // 100}.{cents % 100:02d}"), "DetailType": "DepositLineDetail",
                              "DepositLineDetail": {"AccountRef": {"value": clearing}}}]}
            client.create_entity("deposit", body, request_id="nr-synthetic-20261222-v1-" + key)
    final = read()
    if final.keys() != BOOKS.keys():
        raise ValueError("incomplete sandbox fixture")
    for key, row in final.items():
        if check(client.get_by_id("Deposit", row[0]), key) != row:
            raise ValueError("deposit changed")
    if read() != final:
        raise ValueError("unstable deposit list")
    result = compare(lines, final.values())
    expected = {"A": "matched", "B": "duplicate", "C": "amount_difference", "D": "missing_in_books",
                "E": "matched", "F": "unmatched_book"}
    if result != expected:
        raise ValueError("unexpected reconciliation outcome")
    # Independent synthetic processor components, never inferred from the deposit.
    for ref, charge, fee, payout in (("A", 10500, 263, 10237), ("C", 9000, 60, 8940), ("E", 2800, 93, 2707)):
        observation = reconcile(ref, payout, [BalanceTxn(ref + "c", "charge", charge), BalanceTxn(ref + "f", "fee", fee)],
                                final[ref + "1"][-1])
        if observation.reconciled != (result[ref] == "matched"):
            raise ValueError("processor reconciliation disagrees")
    return {"previously_present": len(existing), "read_back": len(final), "outcomes": dict(Counter(result.values()))}
