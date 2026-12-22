from decimal import Decimal

import pytest

from qualification.banking.synthetic import DATE, compare, qualify, statement


def test_independent_statement():
    rows = statement()
    assert len(rows) == 5 and set(compare(rows, rows).values()) == {"matched"}
    assert compare(rows, rows[:-1])["E"] == "missing_in_books"
    assert compare(rows[:-1], rows)["E"] == "unmatched_book"
    duplicate = [*rows, ("other", *rows[0][1:])]
    assert compare(duplicate, rows)["A"] == compare(rows, duplicate)["A"] == "duplicate"
    for invalid in [("other", "A", DATE, "USD", True), ("other", "A", DATE, "EUR", 1), rows[0]]:
        with pytest.raises(ValueError):
            compare(rows, rows + [invalid])


class Books:
    environment = "sandbox"

    def __init__(self):
        self.records = {}
        self.writes = 0

    def query(self, kind, where=None, **kwargs):
        if kind == "Account":
            bank = "Bank" in where["Name"]
            return [dict(Id="1" if bank else "2", Active=True, Name=where["Name"],
                         AccountType="Bank" if bank else "Other Current Asset", CurrencyRef={"value": "USD"})]
        assert kind == "Deposit"
        return list(self.records.values())

    def create_entity(self, resource, payload, request_id):
        assert resource == "deposit" and request_id not in self.records
        self.writes += 1
        self.records[request_id] = dict(payload, Id=request_id, CurrencyRef={"value": "USD"},
                                        TotalAmt=payload["Line"][0]["Amount"])

    def get_by_id(self, resource, uid):
        return self.records[uid]


def test_sandbox_readback_and_repeat():
    client = Books()
    with pytest.raises(ValueError):
        qualify(client)
    with pytest.raises(ValueError):
        qualify(client, apply=True, account_ids=("2", "1"))
    assert not client.writes
    for count in (0, 6):
        report = qualify(client, apply=True, account_ids=("1", "2"))
        assert report["previously_present"] == count
        assert report["outcomes"] == {"matched": 2, "duplicate": 1, "missing_in_books": 1,
                                       "unmatched_book": 1, "amount_difference": 1}
        assert client.writes == 6
    next(iter(client.records.values()))["TotalAmt"] += Decimal("0.01")
    with pytest.raises(ValueError):
        qualify(client, apply=True, account_ids=("1", "2"))
    assert client.writes == 6
    client.environment = "production"
    with pytest.raises(ValueError, match="sandbox only"):
        qualify(client, apply=True, account_ids=("1", "2"))
