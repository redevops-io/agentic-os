"""Fixture folders for the installed-desktop contract-facts qualification (facts_ui.mjs).

    python fixtures.py <out dir> [--pack DIR ...]

Writes one folder per fixture under <out dir>/folders/ and a manifest, <out dir>/fixtures.json, that names for every folder its files, the
questions asked of it and what each consumer must report (slot -> status, value shown as current, quoted line -> line status).

Only three kinds of data are used:
  * generated: synthetic contract families written here, one per status or analysis reason. Their wording is the wording Context Runtime's
    rules read (the same families tests/test_contract_facts_consumer.py qualifies against the resolver);
  * public: the legal folders of the public functional pack (packaging/acceptance/functional_pack, cases marked public_safe);
  * pack: further pack directories given with --pack, laid out like the functional pack (cases/<domain>/<id>.json + docs/<id>/).
A --pack path whose name contains "blind" is refused: the sealed blind set is never read by this harness.
"""
from __future__ import annotations

import json
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC_PACK = os.path.join(os.path.dirname(HERE), "functional_pack")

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
Q_ALL = "What Monthly Fee, Late Fee, Warranty Period and Termination Notice apply under the Master Services Agreement?"
Q_FEE = "What Monthly Fee applies under the Master Services Agreement?"
Q_FEE_NOTICE = "What Monthly Fee and Termination Notice apply under the Master Services Agreement?"

# expectations: slot (case-folded label) -> {status, value (shown as current, or None)}; lines: [quoted text needle, line status]
GENERATED = [
    {"id": "gen-family", "files": FAMILY, "question": Q_ALL, "purpose": "in force, superseded line, deleted, conditional, conflicted",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}, "late fee": {"status": "deleted", "value": "deleted"},
               "warranty period": {"status": "conditional", "value": None}, "termination notice": {"status": "conflicted", "value": None}},
     "lines": [["USD 16400", "in_force"], ["USD 47200", "superseded"], ["Late Fee is deleted", "deleted"], ["12 months", "conditional"], ["60 days", "conflicted"]]},
    {"id": "gen-ambiguous", "files": AMBIGUOUS, "question": "What Notice Period applies under the Master Services Agreement?", "purpose": "unresolved",
     "slots": {"notice period": {"status": "unresolved", "value": None}}, "lines": [["45 days", "unresolved"]]},
    {"id": "gen-restated", "files": RESTATED, "question": "What Late Fee and Monthly Fee apply under the Master Services Agreement?", "purpose": "not stated; restated in force",
     "slots": {"late fee": {"status": "not_stated", "value": None}, "monthly fee": {"status": "in_force", "value": "USD 9900"}}, "lines": [["USD 500", "not_stated"]]},
    {"id": "gen-partial", "files": PARTIAL, "question": Q_FEE, "purpose": "incomplete (withheld, no line of the figure shown)",
     "slots": {"monthly fee": {"status": "incomplete", "value": None}}, "lines": [], "never_quoted": ["USD 9000"]},
    {"id": "gen-unread", "files": UNREAD, "question": Q_FEE_NOTICE,
     "purpose": "a change no rule reads: analysis reasons model_not_used / model_unavailable / unconfirmed / model_negative by model mode; model proposal; confirm and reject",
     "slots": {"monthly fee": {"status": "incomplete", "value": None}, "termination notice": {"status": "incomplete", "value": None}}, "lines": [],
     "reasons_by_model": {"none": ["unread_candidates", "model_not_used"], "unreachable": ["unread_candidates", "model_unavailable"],
                          "propose": ["unconfirmed"], "negative": ["model_negative"]},
     "proposals": {"monthly fee": "USD 15,000", "termination notice": "45 days"}},
    {"id": "gen-update", "files": {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}, "question": Q_FEE,
     "purpose": "document update (a new version of A1 changes the value) and removal",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}}, "lines": [["USD 16400", "in_force"]],
     "update": {"file": "A1_Amendment_No_1.txt", "replace": ["USD 16400", "USD 17000"], "slots": {"monthly fee": {"status": "in_force", "value": "USD 17000"}}}},
    {"id": "gen-scope-base", "files": {"B0_Master_Services_Agreement.txt": MSA}, "question": Q_FEE, "purpose": "cross-folder: the base alone (reader of this folder only)",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 47200"}}, "lines": []},
    {"id": "gen-scope-amend", "files": {"A1_Amendment_No_1.txt": A1}, "question": Q_FEE, "purpose": "cross-folder: the amendment (a reader of both sees USD 16400)",
     "slots": {"monthly fee": {"status": "in_force", "value": "USD 16400"}}, "lines": [], "with": "gen-scope-base"},
    {"id": "gen-truncated", "files": {"B0_Master_Services_Agreement.txt": MSA, "A1_Amendment_No_1.txt": A1}, "big": {"name": "Z9_Schedule_Archive.txt", "mb": 21},
     "question": Q_FEE, "purpose": "a document over the extraction size limit: every fact of the folder withheld (incomplete) with the reason",
     "slots": {"monthly fee": {"status": "incomplete", "value": None}}, "lines": [], "never_quoted": ["USD 16400", "USD 47200"]},
]
# reasons no fixture can produce from the outside: the app has no control to make them happen, so the scenario says so
UNPRODUCIBLE_REASONS = {"timeout": "a reading deadline: needs a fault control in the installed app", "not_processed": "a document not analysed yet: needs a fault control (or a race)"}
ALL_REASONS = ["truncated", "timeout", "not_processed", "unread_candidates", "model_negative", "unconfirmed", "model_unavailable", "model_not_used"]
ALL_STATUSES = ["in_force", "deleted", "superseded", "conditional", "conflicted", "unresolved", "incomplete", "not_stated"]


def _write(folder: str, files: dict) -> list:
    os.makedirs(folder, exist_ok=True)
    for name, text in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    return sorted(files)


def _big(path: str, mb: int) -> None:
    line = "Archived schedule line kept for reference only; it changes no term of any agreement.\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        n = 0
        while n < mb * 1024 * 1024 + 1:
            f.write(line); n += len(line)


def _pack(root: str, label: str, folders: str, out: list) -> None:
    if "blind" in os.path.abspath(root).lower():
        raise SystemExit(f"refused: {root} looks like the sealed blind set; this harness never reads it")
    cases = os.path.join(root, "cases", "legal")
    if not os.path.isdir(cases):
        return
    for name in sorted(os.listdir(cases)):
        if not name.endswith(".json"):
            continue
        case = json.load(open(os.path.join(cases, name), encoding="utf-8"))
        if label == "public" and not case.get("public_safe"):
            continue
        docs = os.path.join(root, "docs", case["id"])
        if not os.path.isdir(docs):
            continue
        fid = f"{label}-{case['id']}"
        dst = os.path.join(folders, fid)
        shutil.copytree(docs, dst, dirs_exist_ok=True)
        e = case.get("expect") or {}
        out.append({"id": fid, "kind": label, "files": sorted(os.listdir(dst)), "question": case["question"], "purpose": e.get("notes", ""),
                    "figures": e.get("figures", []), "wrong_figures": [w.get("value") for w in e.get("wrong_figures", [])], "slots": {}, "lines": []})


def build(out_dir: str, packs: list) -> dict:
    folders = os.path.join(out_dir, "folders")
    if os.path.isdir(folders):
        shutil.rmtree(folders)
    fixtures = []
    for g in GENERATED:
        d = os.path.join(folders, g["id"])
        files = _write(d, g["files"])
        if g.get("big"):
            _big(os.path.join(d, g["big"]["name"]), g["big"]["mb"]); files.append(g["big"]["name"])
        fixtures.append({**{k: v for k, v in g.items() if k not in ("files", "big")}, "kind": "generated", "files": files})
    _pack(PUBLIC_PACK, "public", folders, fixtures)
    for i, p in enumerate(packs):
        _pack(os.path.abspath(p), f"pack{i + 1}", folders, fixtures)
    manifest = {"schema": "aos.installed-facts-fixtures/v1", "statuses": ALL_STATUSES, "reasons": ALL_REASONS,
                "unproducible_reasons": UNPRODUCIBLE_REASONS, "fixtures": fixtures}
    with open(os.path.join(out_dir, "fixtures.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    return manifest


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        raise SystemExit(__doc__)
    packs = [args[i + 1] for i, a in enumerate(args) if a == "--pack"]
    m = build(args[0], packs)
    print(f"{len(m['fixtures'])} fixture folders in {os.path.join(args[0], 'folders')}")
