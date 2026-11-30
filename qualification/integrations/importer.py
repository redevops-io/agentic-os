"""Migration: import the items of a branch's agentic_os/integrations/business/integration_status.yaml as records.

Truthful only. An item becomes a fixture-tested record at the branch's commit when its evidence files exist there and nothing in it is private. An item of
a higher class is NOT imported: it needs a hand-written record with its own run, service and image digests. Nothing is written unless asked.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from . import RECORDS_DIR, ROOT, SCHEMA_ID
from .gitcheck import git, path_exists_at, public_refs_containing
from .records import ID_RE, SHA40, load_yaml, private_marker_errors, validate_record

STATUS_PATH = "agentic_os/integrations/business/integration_status.yaml"
GENERIC = {"*": "platform"}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def read_items(ref: str, repo: Path = ROOT) -> tuple[str, list[dict[str, Any]]]:
    sha = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if sha.returncode != 0:
        raise ValueError(f"unknown ref {ref}")
    shown = git(repo, "show", f"{sha.stdout.strip()}:{STATUS_PATH}")
    if shown.returncode != 0:
        raise ValueError(f"{ref} carries no {STATUS_PATH}")
    doc = load_yaml(shown.stdout) or {}
    return sha.stdout.strip(), list(doc.get("items") or [])


def item_to_record(item: dict[str, Any], commit: str, ref: str, repo: Path = ROOT) -> tuple[dict[str, Any] | None, str]:
    """(record, "") or (None, reason)."""
    if item.get("class") != "fixture-tested":
        return None, f"class {item.get('class')}: needs its own hand-written record with a run, service and image digests"
    connector = GENERIC.get(str(item.get("provider")), slug(str(item.get("provider", ""))))
    aspect = str(item.get("aspect", ""))
    rid = f"imported-{connector}-{slug(aspect)}"[:96].strip("-")
    if not ID_RE.match(rid):
        return None, "no usable id"
    evidence, missing = [], []
    for p in item.get("evidence") or []:
        (evidence if path_exists_at(repo, commit, str(p)) else missing).append(str(p))
    if not evidence:
        return None, f"none of its evidence files exist at {commit[:12]}: {missing}"
    note = str(item.get("note", "")).strip()
    if not note:
        return None, "no note to state what was verified"
    rec = {
        "schema": SCHEMA_ID,
        "id": rid,
        "connector": connector,
        "component": {"name": aspect, "kind": "product-component", "paths": []},
        "operations": [],
        "implementation": {"commit": commit, "ref": ref, "product": "integration-layer"},
        "service": None,
        "subject": "repository-code",
        "class": "fixture-tested",
        "run": None,
        "data": "synthetic",
        "evidence": [{"kind": "test-code", "path": p, "commit": commit} for p in evidence],
        "simulated": ["the provider and every service it would talk to: this is fixture-tested, no real service was contacted"],
        "limitations": ["imported from the branch's integration_status.yaml; fixture-tested only, with no recorded run"] + ([f"evidence listed there but absent at this commit: {', '.join(missing)}"] if missing else []),
        "public_text": {"title": f"{connector}: {aspect} (fixture-tested)", "verified": note},
    }
    problems = validate_record(rec)
    if problems:
        return None, "; ".join(p.split(": ", 1)[1] for p in problems)
    return rec, ""


def plan(ref: str, repo: Path = ROOT, existing_ids: set[str] | None = None) -> dict[str, Any]:
    """What importing `ref` would do: the records, and every item left out with its reason. The branch's commit must be on a public ref."""
    commit, items = read_items(ref, repo)
    if not public_refs_containing(repo, commit):
        raise ValueError(f"{ref} ({commit[:12]}) is not on a public ref: records only name public commits")
    existing_ids = existing_ids or set()
    records, skipped, seen = [], [], set()
    for item in items:
        rec, why = item_to_record(item, commit, ref.removeprefix("origin/"), repo)
        label = f"{item.get('provider')}/{item.get('aspect')}"
        if rec is None:
            skipped.append((label, why))
        elif rec["id"] in existing_ids or rec["id"] in seen:
            skipped.append((label, "a record with this id already exists"))
        else:
            seen.add(rec["id"])
            records.append(rec)
    return {"ref": ref, "commit": commit, "items": len(items), "records": records, "skipped": skipped}


def write_records(records: list[dict[str, Any]], directory: Path = RECORDS_DIR) -> list[Path]:
    written = []
    for rec in records:
        path = directory / f"{rec['id']}.yaml"
        if path.exists():
            continue
        path.write_text(yaml.safe_dump(rec, sort_keys=False, allow_unicode=True, width=140), encoding="utf-8")
        written.append(path)
    return written
