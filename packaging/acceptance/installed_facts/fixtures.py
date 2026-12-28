"""Fixture folders for the installed-desktop contract-facts qualification (facts_ui.mjs).

    python fixtures.py <out dir> [--pack NAME=DIR ...]

Writes one folder per fixture under <out dir>/folders/ and a manifest, <out dir>/fixtures.json, that names for every folder its files, the
questions asked of it and what each consumer must report (slot -> status, value shown as current, quoted line -> line status).

Only three kinds of data are used:
  * generated: synthetic contract families written here, one per status or analysis reason. Their wording is the wording Context Runtime's
    rules read (the same families tests/test_contract_facts_consumer.py qualifies against the resolver);
  * public: the legal folders of the public functional pack (packaging/acceptance/functional_pack, cases marked public_safe);
  * pack: further pack directories given with --pack, laid out like the functional pack (cases/<domain>/<id>.json + docs/<id>/).
The sealed blind set is kept out by identity, never by name (sealed_guard.py): a pack or output that is, lies in or contains it is refused,
a pack is read through directory descriptors without following links, files with several hard links are refused, and the written tree is
checked again. A --pack that is missing, has no cases/legal, or contributes no case is refused, and every one of its cases must contribute.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC_PACK = os.path.join(os.path.dirname(HERE), "functional_pack")
_spec = importlib.util.spec_from_file_location("installed_facts_sealed_guard", os.path.join(HERE, "sealed_guard.py"))   # works under python -I
SG = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(SG)
Refused = SG.Refused
# The sealed blind set: the owner's folder always, plus any added with AA_SEALED_DIRS (os.pathsep-separated); never replaced.
def _owner_home() -> str:
    """The account's own home folder (the password database), never $HOME: a changed $HOME must not move the sealed set out of view."""
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):           # Windows: no password database; the profile folder
        return os.environ.get("USERPROFILE") or os.path.expanduser("~")


SEALED = [os.path.join(_owner_home(), "qualification", "desktop-next", "blind-amendments-v1")] + [p for p in os.environ.get("AA_SEALED_DIRS", "").split(os.pathsep) if p]
CASE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
TEST_HOOK = None                      # tests only: called with (stage, path) between a check and the read it guards


# ── generated families ─────────────────────────────────────────────────────────────────────────────────────────────────────────────
MSA = """MASTER SERVICES AGREEMENT between Dunmore Retail plc ("Supplier") and Ivel Freight Ltd ("Customer"), made on 2022-10-16.

1. Definitions

1.1 "Cure Period" means 120 days.

5.1 WARRANTY PERIOD: Supplier warrants the Services for 6 months after delivery.

3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 47200 each month.

6.1 TERMINATION NOTICE: Either party may terminate for convenience on 90 days written notice.

3.3 LATE FEE: Customer shall pay a Late Fee of USD 118400 for each overdue invoice.

4.1 LIABILITY CAP: Each party's cumulative exposure is capped at USD 120400.
"""
A1 = """AMENDMENT NO. 1 between Dunmore Retail plc and Ivel Freight Ltd, dated 2022-12-24; the changes below apply from the date of signature.

WHEREAS the parties are bound by the Master Services Agreement made on 2022-10-16 and now agree as follows.

1. The Monthly Fee is amended to read USD 16400 in the Agreement.

2. The Late Fee is deleted in its entirety.

3. Subject to the Customer's written consent notice, the Warranty Period is amended to read 12 months in the Agreement.

Except as expressly modified by this instrument, all terms remain in full force.
"""


def amendment(n: int, date: str, body: str, parties=("Dunmore Retail plc", "Ivel Freight Ltd"), base_date="2022-10-16") -> str:
    return (f"AMENDMENT NO. {n} between {parties[0]} and {parties[1]}, dated {date}; the changes below apply from the date of signature.\n\n"
            f"WHEREAS the parties are bound by the Master Services Agreement made on {base_date} and now agree as follows.\n\n"
            f"1. {body}\n\nExcept as expressly modified by this instrument, all terms remain in full force.\n")


A2 = amendment(2, "2023-02-15", "The Termination Notice is amended to read 60 days in the Agreement.")
A3 = amendment(3, "2023-02-15", "The Termination Notice is amended to read 30 days in the Agreement.")
FAMILY = {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1, "A2_Amendment_No_2.txt": A2, "A3_Amendment_No_3.txt": A3}

AMBIGUOUS = {
    "B0_Agreement.txt": 'MASTER SERVICES AGREEMENT between Harrow Systems Ltd ("Supplier") and Mill Lane Bakery Ltd ("Customer"), made on 2022-03-01.\n\n'
                        "7.1 NOTICE PERIOD: Customer may end a service on 30 days notice.\n\n7.2 NOTICE PERIOD: Supplier may end a service on 90 days notice.\n",
    "A1_Amendment.txt": "AMENDMENT NO. 1 between Harrow Systems Ltd and Mill Lane Bakery Ltd, dated 2022-09-01; the changes below apply from the date of signature.\n\n"
                        "WHEREAS the parties are bound by the Master Services Agreement made on 2022-03-01 and now agree as follows.\n\n"
                        "1. The Notice Period is amended to read 45 days in the Agreement.\n",
}
CORBEL = 'MASTER SERVICES AGREEMENT between Corbel Media Ltd ("Supplier") and Fenwick Tools plc ("Customer"), made on 2021-05-04.\n\n' \
         "3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 9000 each month.\n\n3.3 LATE FEE: Customer shall pay a Late Fee of USD 500 for each overdue invoice.\n"
RESTATED = {
    "B0.txt": CORBEL,
    "A1.txt": 'AMENDED AND RESTATED MASTER SERVICES AGREEMENT between Corbel Media Ltd ("Supplier") and Fenwick Tools plc ("Customer"), dated 2022-05-04; '
              "the changes below apply from the date of signature.\n\nThis Agreement amends, restates and supersedes the Master Services Agreement made on 2021-05-04.\n\n"
              "1. Definitions\n\n3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 9900 each month.\n",
}
PARTIAL = {
    "B0.txt": CORBEL,
    "A1.txt": "AMENDMENT NO. 1 between Corbel Media Ltd and Fenwick Tools plc, dated 2022-01-10; the changes below apply from the date of signature.\n\n"
              "WHEREAS the parties are bound by the Master Services Agreement made on 2021-05-04 and now agree as follows.\n\n"
              "1. The Monthly Fee is amended as set out in Schedule 9 for some of the services.\n",
}
# a change worded without change wording: no rule reads it, so only a model can propose it (the model-proposal and analysis-reason folders)
KESTREL = 'MASTER SERVICES AGREEMENT between Kestrel Data Ltd ("Supplier") and Orme Logistics plc ("Customer"), made on 2021-02-01.\n\n' \
          "3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 12000 each month.\n\n" \
          "6.1 TERMINATION NOTICE: Either party may terminate for convenience on 90 days written notice.\n"
UNREAD = {
    "B0_Master_Services_Agreement.txt": KESTREL,
    "A1_Side_Letter.txt": "SIDE LETTER between Kestrel Data Ltd and Orme Logistics plc, dated 2023-04-01, to the Master Services Agreement made on 2021-02-01.\n\n"
                          "From 2023-05-01 the recurring monthly charge is USD 15,000.\n\n"
                          "From 2023-05-01 either party may end the agreement for convenience with 45 days of written notice.\n",
}
# a family where a model can propose changes to slots that are also conflicted or not completely read: a person's confirmation must not make
# any of them current (the date, condition, conflict and coverage checks still apply)
GUARD = {
    "B0_Master_Services_Agreement.txt": 'MASTER SERVICES AGREEMENT between Linnet Works Ltd ("Supplier") and Tarn Foods plc ("Customer"), made on 2021-03-01.\n\n'
        "3.1 MONTHLY FEE: Customer shall pay Supplier a Monthly Fee of USD 8000 each month.\n\n"
        "3.3 LATE FEE: Customer shall pay a Late Fee of USD 400 for each overdue invoice.\n\n"
        "6.1 TERMINATION NOTICE: Either party may terminate for convenience on 90 days written notice.\n",
    "A1_Side_Letter.txt": "SIDE LETTER between Linnet Works Ltd and Tarn Foods plc, dated 2023-04-01, to the Master Services Agreement made on 2021-03-01.\n\n"
        "From 2023-05-01 the recurring monthly charge is USD 9,500.\n\n"
        "From 2023-05-01 either party may end the agreement for convenience with 45 days of written notice.\n\n"
        "From 2023-05-01 an overdue invoice attracts a charge of USD 650.\n",
    "A2_Amendment_No_2.txt": amendment(2, "2023-06-15", "The Termination Notice is amended to read 60 days in the Agreement.", ("Linnet Works Ltd", "Tarn Foods plc"), "2021-03-01"),
    "A3_Amendment_No_3.txt": amendment(3, "2023-06-15", "The Termination Notice is amended to read 30 days in the Agreement.", ("Linnet Works Ltd", "Tarn Foods plc"), "2021-03-01"),
    "A4_Amendment_No_4.txt": amendment(4, "2023-07-01", "The Late Fee is amended as set out in Schedule 9 for some of the services.", ("Linnet Works Ltd", "Tarn Foods plc"), "2021-03-01"),
}
# three model-proposed changes in one family, for decisions raced in parallel pairs
RACE = {
    "B0_Master_Services_Agreement.txt": GUARD["B0_Master_Services_Agreement.txt"].replace("Linnet Works Ltd", "Brock Systems Ltd").replace("Tarn Foods plc", "Cray Mills plc"),
    "A1_Side_Letter.txt": GUARD["A1_Side_Letter.txt"].replace("Linnet Works Ltd", "Brock Systems Ltd").replace("Tarn Foods plc", "Cray Mills plc"),
}
Q_ALL = "What Monthly Fee, Late Fee, Warranty Period and Termination Notice apply under the Master Services Agreement?"
Q_FEE = "What Monthly Fee applies under the Master Services Agreement?"
Q_FEE_NOTICE = "What Monthly Fee and Termination Notice apply under the Master Services Agreement?"

NEGATIVE = {
    "B0_Master_Services_Agreement.txt": KESTREL.replace("Kestrel Data Ltd", "Wren Analytics Ltd").replace("Orme Logistics plc", "Fell Transport plc"),
    "A1_Side_Letter.txt": "SIDE LETTER between Wren Analytics Ltd and Fell Transport plc, dated 2023-04-01, to the Master Services Agreement made on 2021-02-01.\n\n"
                          "From 2023-05-01 the recurring monthly charge continues to be invoiced on the first working day of each month.\n",
}
# expectations: slot (case-folded label) -> {status, value (shown as current, or None)}; lines: [quoted text needle, line status]
GENERATED = [
    {"id": "gen-family", "files": FAMILY, "question": Q_ALL, "purpose": "in force, superseded line, deleted, conditional, conflicted",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}, "late fee": {"status": "deleted", "value": "deleted"},
               "warranty period": {"status": "conditional", "value": None}, "termination notice": {"status": "conflicted", "value": None}},
     "lines": [["USD 16400", "in_force"], ["USD 47200", "superseded"], ["Late Fee is deleted", "deleted"], ["12 months", "conditional"], ["60 days", "conflicted"]]},
    {"id": "gen-ambiguous", "files": AMBIGUOUS, "question": "What Notice Period applies under the Master Services Agreement?", "purpose": "unresolved",
     "slots": {"notice period": {"status": "unresolved", "value": None}}, "lines": [["45 days", "unresolved"]]},
    {"id": "gen-restated", "files": RESTATED, "question": "What Late Fee and Monthly Fee apply under the Master Services Agreement?", "purpose": "not stated; an amended and restated agreement (this release withholds its figure: the decision does not validate)",
     # Context Runtime v0.7.1 resolves the restated fee, but runtime-contracts' decision check finds it contradictory (contradictory_status),
     # so it is withheld: safe, and recorded in the 2026-12-08 backlog. "withheld": no current value, whatever status the fact names.
     "slots": {"late fee": {"status": "not_stated", "value": None}, "monthly fee": {"withheld": True, "value": None}}, "lines": [["USD 500", "not_stated"]]},
    {"id": "gen-partial", "files": PARTIAL, "question": Q_FEE, "purpose": "incomplete (withheld, no line of the figure shown)",
     "slots": {"monthly fee": {"status": "incomplete", "value": None}}, "lines": [], "never_quoted": ["USD 9000"]},
    {"id": "gen-unread", "files": UNREAD, "question": Q_FEE_NOTICE,
     "purpose": "a change no rule reads: analysis reasons model_not_used / model_unavailable / unconfirmed / model_negative by model mode; model proposal; confirm and reject",
     "slots": {"monthly fee": {"status": "incomplete", "value": None}, "termination notice": {"status": "incomplete", "value": None}}, "lines": [],
     "reasons_by_model": {"none": ["unread_candidates", "model_not_used"], "unreachable": ["unread_candidates", "model_unavailable"],
                          "propose": ["unconfirmed"]},
     "proposals": {"monthly fee": "USD 15,000", "termination notice": "45 days"}},
    # Context Runtime v0.7.1's rules read this side letter's sentence as one that changes no term (it only says when the charge is
    # invoiced), so the base fee stays in force without any model reading: the correct answer (before P5c it was withheld until a model said so).
    {"id": "gen-negative", "files": NEGATIVE, "question": Q_FEE, "purpose": "a sentence about the fee that changes nothing: the base figure stays in force",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 12000"}}, "lines": []},
    {"id": "gen-unread-stale", "files": UNREAD, "question": Q_FEE_NOTICE, "purpose": "a decision on a card that changed since it was shown (stale)",
     "slots": {}, "lines": []},
    {"id": "gen-unread-race", "files": RACE, "question": "What Monthly Fee, Late Fee and Termination Notice apply under the Master Services Agreement?",
     "purpose": "decisions raced in parallel pairs (three proposals)", "slots": {}, "lines": [], "race_slots": ["monthly fee", "late fee", "termination notice"]},
    {"id": "gen-guard", "files": GUARD, "question": "What Monthly Fee, Late Fee and Termination Notice apply under the Master Services Agreement?",
     "purpose": "confirming every proposal never makes a conflicted, unresolved or incompletely read figure current", "slots": {}, "lines": [],
     "guarded": {"termination notice": ["conflicted", "unresolved", "incomplete"], "late fee": ["unresolved", "incomplete", "conflicted"]}},
    {"id": "gen-update", "files": {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}, "question": Q_FEE,
     "purpose": "document update (a new version of A1 changes the value) and removal",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}}, "lines": [["USD 16400", "in_force"]],
     "update": {"file": "A1_Amendment_No_1.txt", "replace": ["USD 16400", "USD 17000"], "slots": {"monthly fee": {"status": "in_force", "value": "USD 17000"}}}},
    {"id": "gen-scope-base", "files": {"B0_Master_Services_Agreement.txt": MSA}, "question": Q_FEE, "purpose": "cross-folder: the base alone (reader of this folder only)",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 47200"}}, "lines": []},
    {"id": "gen-scope-amend", "files": {"A1_Amendment_No_1.txt": A1}, "question": Q_FEE, "purpose": "cross-folder: the amendment (a reader of both sees USD 16400)",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}}, "lines": [], "with": "gen-scope-base"},
    {"id": "gen-truncated", "files": {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}, "big": {"name": "Z9_Schedule_Archive.txt", "mb": 21},
     # a file of the folder that was not read (over the size limit) may change any figure: the whole answer is withheld before any figure is
     # resolved, with the reason not_indexed ("a registered folder has not been read completely"), and nothing of the folder is quoted
     "question": Q_FEE, "purpose": "a document over the extraction size limit: the folder's answer withheld as a whole (not_indexed), nothing quoted",
     "slots": {"monthly fee": {"withheld": True, "value": None}}, "unavailable": "not_indexed", "lines": [], "never_quoted": ["USD 16400", "USD 47200"]},
]
# reasons no fixture can produce from the outside: the app has no control to make them happen, so the scenario says so
UNPRODUCIBLE_REASONS = {"timeout": "a reading deadline: needs a fault control in the installed app", "not_processed": "a document not analysed yet: needs a fault control (or a race)"}
ALL_REASONS = ["truncated", "timeout", "not_processed", "unread_candidates", "model_negative", "unconfirmed", "model_unavailable", "model_not_used"]
ALL_STATUSES = ["in_force", "deleted", "superseded", "conditional", "conflicted", "unresolved", "incomplete", "not_stated"]


def _write(d, files: dict) -> list:
    for name, text in files.items():
        d.write(name, text.encode("utf-8"))
    return sorted(files)


def _big(mb: int) -> bytes:
    line = b"Archived schedule line kept for reference only; it changes no term of any agreement.\n"
    return line * ((mb * 1024 * 1024) // len(line) + 1)


def _slot_hints(e: dict) -> tuple:
    """The slot a case's figure belongs to: the explicit "slot" of its expected facts ("slot"), else the facts' phrases ("phrases"), which are
    mostly answer text, so such a case usually falls back to strict scoring. Returns (hints, where they came from)."""
    named = sorted({f["slot"] for f in e.get("facts", []) if isinstance(f.get("slot"), str) and f["slot"]})
    if named:
        return named, "slot"
    phrases = [h for f in e.get("facts", []) for h in (f.get("any") or []) if isinstance(h, str)]
    return phrases, "phrases" if phrases else "none"


def _pack(guard, root: str, label: str, folders, out: list, *, required: bool) -> None:
    """Copy each case's documents. A required (--pack) pack must exist, have cases/legal and contribute every one of its cases."""
    taken = {f["id"] for f in out}
    if not os.path.isdir(root):
        raise Refused(f"refused: the pack {root} does not exist or is not a folder")
    n0 = len(out)
    with guard.open_root(root) as pk:
        if not (pk.exists_dir("cases") and pk.exists_dir("docs")):
            raise Refused(f"refused: {root} has no cases/ and docs/ folders (not a pack)")
        with pk.sub("cases") as cs:
            if not cs.exists_dir("legal"):
                raise Refused(f"refused: {root} has no cases/legal")
            with cs.sub("legal") as lg:
                cases = [(n, json.loads(lg.read(n).decode("utf-8"))) for n in lg.names() if n.endswith(".json") and lg.kind(n) == "file"]
        with pk.sub("docs") as docs:
            for name, case in cases:
                if label == "public" and not case.get("public_safe"):
                    continue
                cid = str(case.get("id", ""))
                if not CASE_ID.match(cid):
                    raise Refused(f"refused: case id {cid!r} in {name} is not a plain name")
                if not docs.exists_dir(cid):
                    if required:
                        raise Refused(f"refused: case {cid} of {root} has no docs/{cid} folder")
                    continue
                fid = f"{label}-{cid}"
                if fid in taken:
                    raise Refused(f"refused: fixture id {fid} is used twice (pack {label!r}, case {cid!r}): rename the pack")
                taken.add(fid)
                if TEST_HOOK:
                    TEST_HOOK("before-copy", os.path.join(root, "docs", cid))
                with docs.sub(cid) as d, folders.mkdir(fid) as dst:
                    files = d.copy_to(dst)
                e = case.get("expect") or {}
                hints, hints_from = _slot_hints(e)
                out.append({"id": fid, "kind": label, "dataset": label, "files": files, "question": case["question"], "purpose": e.get("notes", ""),
                            "expect_kind": e.get("kind", "answer"), "figures": e.get("figures", []),
                            # the slot the expected figure belongs to: the explicit "slot" of each expected fact where the case names it,
                            # else the fact's phrases (most are answer text, not slot labels: such a case usually falls back to strict scoring)
                            "slot_hints": hints, "slot_hints_from": hints_from,
                            "expect_deleted": e.get("kind") == "deleted" or any(str(g.get("value", "")).lower() == "deleted" for g in e.get("figures", [])),
                            "wrong_figures": [w.get("value") for w in e.get("wrong_figures", [])],
                            "slots": {}, "lines": []})
    if required and (not cases or len(out) - n0 != len(cases)):
        raise Refused(f"refused: {root} contributed {len(out) - n0} of {len(cases)} cases (a pack must contribute every case, and at least one)")


def _safe_out(guard, out_dir: str) -> str:
    """The output directory: never a link, the home folder, a filesystem root, the public pack, or the sealed set (by identity)."""
    if os.path.islink(out_dir):
        raise Refused(f"refused: output {out_dir} is a symbolic link")
    out_dir = os.path.abspath(out_dir)
    guard.check_path(out_dir, "the output")
    home = os.path.realpath(os.path.expanduser("~"))
    real = os.path.realpath(out_dir)

    def same(a, b):
        try:
            return SG.ident(os.stat(a)) == SG.ident(os.stat(b))
        except FileNotFoundError:
            return False
    if same(out_dir, home) or same(out_dir, os.sep) or real.startswith(os.path.realpath(PUBLIC_PACK)) or len(real.split(os.sep)) < 3:
        raise Refused(f"refused: {out_dir} is not a directory this harness may replace")
    if os.path.exists(out_dir) and not os.path.isdir(out_dir):
        raise Refused(f"refused: output {out_dir} is not a folder")
    return out_dir


PACK_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,30}$")
RESERVED = {n.lower() for n in ("public", "generated", "gen", "constructor", "prototype", "hasOwnProperty", "toString", "valueOf", "isPrototypeOf",
            "propertyIsEnumerable", "toLocaleString", "__proto__", "__defineGetter__", "__defineSetter__", "__lookupGetter__", "__lookupSetter__")}


def build(out_dir: str, packs: list) -> dict:
    """packs: [(dataset name, path)]. The dataset name labels its fixtures and selects its coverage baseline."""
    packs = [p if isinstance(p, tuple) else (f"pack{i + 1}", p) for i, p in enumerate(packs)]     # a bare path is named pack<n>
    guard = SG.Guard(SEALED)
    out_dir = _safe_out(guard, out_dir)
    for name, pk in packs:              # every pack is checked before anything is written or removed
        if not PACK_NAME.match(name) or name.lower() in RESERVED:
            raise Refused(f"refused: pack name {name!r} (lower-case letters, digits, - or _; not a reserved name)")
        if not os.path.isdir(pk):
            raise Refused(f"refused: the pack {pk} does not exist or is not a folder")
        guard.check_path(pk, "the pack")
    if len({n for n, _ in packs}) != len(packs):
        raise Refused("refused: two packs with the same name")
    with SG.OutDir.open(guard, out_dir) as out:
        if os.path.lexists(os.path.join(out_dir, "folders")):
            SG.recheck_tree(guard, os.path.join(out_dir, "folders"))
            out.remove_tree("folders")
        fixtures = []
        with out.mkdir("folders") as folders:
            for g in GENERATED:
                with folders.mkdir(g["id"]) as d:
                    files = _write(d, g["files"])
                    if g.get("big"):
                        d.write(g["big"]["name"], _big(g["big"]["mb"])); files.append(g["big"]["name"])
                fixtures.append({**{k: v for k, v in g.items() if k not in ("files", "big")}, "kind": "generated", "files": files})
            _pack(guard, PUBLIC_PACK, "public", folders, fixtures, required=False)
            for name, p in packs:
                _pack(guard, os.path.abspath(p), name, folders, fixtures, required=True)
        SG.recheck_tree(guard, os.path.join(out_dir, "folders"))
        manifest = {"schema": "aos.installed-facts-fixtures/v1", "statuses": ALL_STATUSES, "reasons": ALL_REASONS,
                    "unproducible_reasons": UNPRODUCIBLE_REASONS, "datasets": ["public"] + [n for n, _ in packs], "fixtures": fixtures}
        out.replace("fixtures.json", json.dumps(manifest, indent=1).encode("utf-8"))
    return manifest


def _packs_of(args: list) -> list:
    """--pack NAME=DIR (the dataset name selects its coverage baseline)."""
    out = []
    for i, a in enumerate(args):
        if a == "--pack":
            v = args[i + 1]
            if "=" not in v:
                raise SystemExit("--pack NAME=DIR (for example pack2=/path/to/pack2)")
            n, d = v.split("=", 1)
            out.append((n, d))
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    m = build(args[0], _packs_of(args[1:]))
    print(f"{len(m['fixtures'])} fixture folders in {os.path.join(args[0], 'folders')}")
