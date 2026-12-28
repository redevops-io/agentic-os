"""A small, exact (Decimal) evaluator for the simple formulas the payout workbook uses.

openpyxl stores formulas but never computes them, so a freshly written workbook has no cached values until Excel
or LibreOffice opens it. This evaluator lets us check, without either of them, that the arithmetic a sheet claims
is the arithmetic its formulas express. It is NOT a spreadsheet engine: it supports exactly

    + - * /  ( )  = <> < <= > >=   "string"  numbers  A1 / $A$1 / Sheet!A1 / 'Sheet Name'!A1:B9
    SUM SUMIF SUMIFS COUNTIF ROUND ABS IF AND OR

(no structured table references such as ``Table1[Col]``) and REFUSES (``UnsupportedFormula``) anything else, so a passing check never rests on a guess. Cells without a
formula are read as stored; empty cells are 0 in arithmetic. Numbers are ``Decimal`` (never float).
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Mapping

_REF = r"(?:(?:'[^']+'|[A-Za-z0-9_]+)!)?\$?[A-Z]{1,3}\$?[0-9]+(?::\$?[A-Z]{1,3}\$?[0-9]+)?"
_TOKEN = re.compile(
    rf"""\s*(?:(?P<str>"(?:[^"]|"")*")|(?P<ref>{_REF})|(?P<num>\d+(?:\.\d+)?)|(?P<fn>[A-Z]+)\(|(?P<op><>|<=|>=|[-+*/()=<>,]))""")
_FUNCS = {"SUM", "SUMIF", "SUMIFS", "COUNTIF", "ROUND", "ABS", "IF", "AND", "OR"}


class UnsupportedFormula(ValueError):
    pass


class CellNotEvaluated:
    """Returned in place of a value (``strict=False``) for a formula this evaluator cannot compute."""

    def __init__(self, reason: str):
        self.reason = reason

    def __repr__(self) -> str:
        return f"CellNotEvaluated({self.reason!r})"


class Literal(str):
    """A text cell whose content merely starts with '=': text, not a formula (never evaluated)."""


def _norm_ref(ref: str, sheet: str) -> "tuple[str, str]":
    if "!" in ref:
        sh, _, ref = ref.rpartition("!")
        sheet = sh.strip("'")
    return sheet, ref.replace("$", "")


def _split(rng: str) -> "tuple[str, str]":
    a, _, b = rng.partition(":")
    return a, (b or a)


def _col(s: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", s).group():
        n = n * 26 + ord(ch) - 64
    return n


def _row(s: str) -> int:
    return int(re.search(r"\d+", s).group())


def _cells(a: str, b: str):
    for r in range(min(_row(a), _row(b)), max(_row(a), _row(b)) + 1):
        for c in range(min(_col(a), _col(b)), max(_col(a), _col(b)) + 1):
            n, label = c, ""
            while n:
                n, rem = divmod(n - 1, 26)
                label = chr(65 + rem) + label
            yield f"{label}{r}"


class _Parser:
    def __init__(self, text: str, sheet: str, get: Callable[[str, str], Any]):
        self.sheet, self.get = sheet, get
        self.toks: list = []
        pos = 0
        text = text.strip()
        while pos < len(text):
            m = _TOKEN.match(text, pos)
            if not m or m.end() == pos:
                raise UnsupportedFormula(f"cannot parse {text[pos:pos + 20]!r} in {text!r}")
            kind = m.lastgroup
            self.toks.append((kind, m.group(kind)))
            pos = m.end()
            while pos < len(text) and text[pos] == " ":
                pos += 1
        self.i = 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self):
        t = self.peek()
        self.i += 1
        return t

    def expect(self, op):
        if self.take() != ("op", op):
            raise UnsupportedFormula(f"expected {op!r}")

    # grammar: cmp := add (( = | <> | < ...) add)? ; add := mul ((+|-) mul)* ; mul := unary ((*|/) unary)*
    def parse(self):
        v = self.cmp()
        if self.i != len(self.toks):
            raise UnsupportedFormula("trailing tokens")
        return v

    def cmp(self):
        left = self.add()
        k, v = self.peek()
        if k == "op" and v in ("=", "<>", "<", "<=", ">", ">="):
            self.take()
            right = self.add()
            left, right = _coerce_pair(left, right)
            return {"=": left == right, "<>": left != right, "<": left < right, "<=": left <= right,
                    ">": left > right, ">=": left >= right}[v]
        return left

    def add(self):
        v = self.mul()
        while self.peek() in (("op", "+"), ("op", "-")):
            op = self.take()[1]
            r = self.mul()
            v = _num(v) + _num(r) if op == "+" else _num(v) - _num(r)
        return v

    def mul(self):
        v = self.unary()
        while self.peek() in (("op", "*"), ("op", "/")):
            op = self.take()[1]
            r = self.unary()
            v = _num(v) * _num(r) if op == "*" else _num(v) / _num(r)
        return v

    def unary(self):
        if self.peek() == ("op", "-"):
            self.take()
            return -_num(self.unary())
        if self.peek() == ("op", "+"):
            self.take()
        return self.atom()

    def atom(self):
        k, v = self.take()
        if k == "num":
            return Decimal(v)
        if k == "str":
            return v[1:-1].replace('""', '"')
        if k == "ref":
            sheet, ref = _norm_ref(v, self.sheet)
            a, b = _split(ref)
            return _Range(sheet, a, b, self.get) if a != b else _scalar(self.get(sheet, a))
        if k == "op" and v == "(":
            r = self.cmp()
            self.expect(")")
            return r
        if k == "fn":
            if v not in _FUNCS:
                raise UnsupportedFormula(f"unsupported function {v}")
            args = []
            if self.peek() != ("op", ")"):
                args.append(self.cmp())
                while self.peek() == ("op", ","):
                    self.take()
                    args.append(self.cmp())
            self.expect(")")
            return _call(v, args)
        raise UnsupportedFormula(f"unexpected token {k}:{v}")


class _Range:
    def __init__(self, sheet, a, b, get):
        self.values = [_scalar(get(sheet, c)) for c in _cells(a, b)]


def _scalar(v):
    if isinstance(v, CellNotEvaluated):
        raise UnsupportedFormula(f"depends on a cell that could not be evaluated ({v.reason})")
    if v is None:
        return Decimal(0)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, Decimal)):
        return Decimal(str(v))
    return v


def _num(v) -> Decimal:
    if isinstance(v, _Range) or isinstance(v, bool) or not isinstance(v, Decimal):
        raise UnsupportedFormula(f"not a number: {v!r}")
    return v


def _coerce_pair(a, b):
    if isinstance(a, str) and isinstance(b, str):
        return a.lower(), b.lower()
    return a, b


def _flat(args):
    for a in args:
        if isinstance(a, _Range):
            yield from a.values
        else:
            yield a


def _crit(c):
    return (lambda x: (str(x).lower() == str(c).lower()) if isinstance(c, str) else (_scalar(x) == c))


def _call(fn, args):
    if fn == "SUM":
        return sum((v for v in _flat(args) if isinstance(v, Decimal)), Decimal(0))
    if fn == "ROUND":
        return _num(args[0]).quantize(Decimal(1).scaleb(-int(_num(args[1]))), rounding=ROUND_HALF_UP)
    if fn == "ABS":
        return abs(_num(args[0]))
    if fn == "IF":
        return args[1] if args[0] else (args[2] if len(args) > 2 else False)
    if fn == "AND":
        return all(bool(v) for v in _flat(args))
    if fn == "OR":
        return any(bool(v) for v in _flat(args))
    if fn == "COUNTIF":
        m = _crit(args[1])
        return Decimal(sum(1 for v in args[0].values if m(v)))
    if fn == "SUMIF":
        m = _crit(args[1])
        tgt = args[2] if len(args) > 2 else args[0]
        return sum((t for v, t in zip(args[0].values, tgt.values) if m(v) and isinstance(t, Decimal)), Decimal(0))
    if fn == "SUMIFS":
        pairs = [(args[i], _crit(args[i + 1])) for i in range(1, len(args), 2)]
        return sum((t for k, t in enumerate(args[0].values) if isinstance(t, Decimal)
                    and all(m(r.values[k]) for r, m in pairs)), Decimal(0))
    raise UnsupportedFormula(fn)


def evaluate_workbook(cells: Mapping[str, Mapping[str, Any]], *, strict: bool = True) -> "dict[str, dict[str, Any]]":
    """``cells`` is ``{sheet: {"A1": value_or_formula_string}}`` (formulas start with '='; use the connector's
    ``read`` output). Returns the same shape with every formula replaced by its computed value. With
    ``strict=False`` a formula (or one depending on it) the evaluator cannot compute becomes a
    :class:`CellNotEvaluated` instead of raising, so the rest of the workbook can still be checked."""
    out: dict[str, dict[str, Any]] = {s: {} for s in cells}
    busy: set = set()

    def get(sheet: str, ref: str):
        if sheet not in cells:
            raise UnsupportedFormula(f"unknown sheet {sheet!r}")
        if ref in out[sheet]:
            return out[sheet][ref]
        raw = cells[sheet].get(ref)
        if isinstance(raw, str) and not isinstance(raw, Literal) and raw.startswith("="):
            if (sheet, ref) in busy:
                raise UnsupportedFormula(f"circular reference at {sheet}!{ref}")
            busy.add((sheet, ref))
            val = _Parser(raw[1:], sheet, get).parse()
            busy.discard((sheet, ref))
        else:
            val = raw
        out[sheet][ref] = val
        return val

    for sheet, sc in cells.items():
        for ref in sc:
            if strict:
                get(sheet, ref)
                continue
            try:
                get(sheet, ref)
            except (UnsupportedFormula, ArithmeticError, TypeError, ValueError) as e:
                busy.clear()
                out[sheet][ref] = CellNotEvaluated(str(e))
    return out
