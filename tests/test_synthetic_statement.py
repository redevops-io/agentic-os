from decimal import Decimal, localcontext

import pytest

from qualification.banking.synthetic import DATE, _minor, api_base, compare, qualify, statement


def run(client, **kwargs):
    kwargs.setdefault("account_ids", ("1", "2"))
    return qualify(client, realm="1234", company="Demo", **kwargs)


def test_exact_currency_under_low_precision():
    with localcontext() as ctx:
        ctx.prec = 5
        assert _minor("102.37") == 10237
        with pytest.raises(ValueError):
            _minor("102.371")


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
    _base = api_base("sandbox")
    realm_id = "1234"

    def company_info(self):
        return {"CompanyName": "Demo"}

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
        run(client)
    with pytest.raises(ValueError):
        run(client, apply=True, account_ids=("2", "1"))
    assert not client.writes
    for count in (0, 6):
        report = run(client, apply=True, account_ids=("1", "2"))
        assert report["previously_present"] == count
        assert report["outcomes"] == {"matched": 2, "duplicate": 1, "missing_in_books": 1,
                                       "unmatched_book": 1, "amount_difference": 1}
        assert client.writes == 6
    next(iter(client.records.values()))["TotalAmt"] += Decimal("0.01")
    with pytest.raises(ValueError):
        run(client, apply=True, account_ids=("1", "2"))
    assert client.writes == 6
    client.environment = "production"
    with pytest.raises(ValueError, match="sandbox only"):
        run(client, apply=True, account_ids=("1", "2"))


@pytest.mark.parametrize("attr,value", [("_base", api_base("production")), ("realm_id", "5678")])
def test_target_mismatch(attr, value):
    books = Books()
    setattr(books, attr, value)
    with pytest.raises(ValueError):
        run(books, apply=True)
    assert books.writes == 0


def test_linked_deposit_is_not_a_fixture():
    books = Books()
    run(books, apply=True)
    next(iter(books.records.values()))["Line"][0]["LinkedTxn"] = [{"TxnId": "one"}]
    with pytest.raises(ValueError):
        run(books)
