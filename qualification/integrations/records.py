"""Load the record files and check them without a git checkout (structure, vocabulary, counts, private markers).

Every check fails closed: a record that cannot be understood is an error, never a warning. The git-backed rules live in gitcheck.py.
"""
from __future__ import annotations

import functools
import json
import re
from pathlib import Path
from typing import Any

import yaml

from . import RECORDS_DIR, SCHEMA_FILE, SCHEMA_ID


@functools.lru_cache(maxsize=1)
def schema() -> dict[str, Any]:
    return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))


def _enum(*path: str) -> tuple[str, ...]:
    node: Any = schema()
    for p in path:
        node = node["properties"][p] if "properties" in node else node[p]
    return tuple(node["enum"])


CLASSES = _enum("class")
KINDS = _enum("component", "kind")
ACCESS = tuple(schema()["properties"]["operations"]["items"]["properties"]["access"]["enum"])
DEPLOYMENTS = tuple(schema()["properties"]["service"]["properties"]["deployment"]["enum"])
WHERE = tuple(schema()["properties"]["run"]["properties"]["where"]["enum"])
DATA = _enum("data")
SUBJECTS = _enum("subject")
EVIDENCE_KINDS = tuple(schema()["properties"]["evidence"]["items"]["properties"]["kind"]["enum"])
ABOVE_FIXTURE = CLASSES[1:]
# which deployment a class may rest on
CLASS_DEPLOYMENT = {"real-service-tested": ("self-hosted-throwaway",), "provider-sandbox-tested": ("provider-sandbox",), "production-verified": ("production",)}
HARNESS_PREFIXES = ("packaging/acceptance/", "scripts/integration-checks/", "tests/")

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,95}$")
CONNECTOR_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
PRODUCT_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
SHA40 = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CI_URL = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/\d+(/job/\d+)?$")
PRIVATE_MARKERS = (
    (re.compile(r"/Users/|/home/[A-Za-z]|/private/|/var/folders|/tmp/|~/|~\\|[A-Za-z]:\\"), "an absolute or home path"),
    (re.compile(r"integrations-assessment"), "a private assessment directory name"),
    (re.compile(r"\brun-\d{8}-\d{6}\b"), "a private run-directory name"),
    (re.compile(r"(?<![\w.-])qualification/(?!integrations/)"), "a private qualification workspace path"),
    (re.compile(r"://[^/\s@]*@"), "credentials in a URL"),
)
RECORD_KEYS = set(schema()["properties"])
REQUIRED_KEYS = tuple(schema()["required"])
TOP_FORBIDDEN_IN_IMPLEMENTATION = ("releases", "in_published_release")


class _Loader(yaml.SafeLoader):
    """Safe YAML where a date stays the string it was typed as."""


_Loader.yaml_implicit_resolvers = {k: [(t, r) for t, r in v if t != "tag:yaml.org,2002:timestamp"] for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()}


def load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - SafeLoader subclass


def load_records(directory: Path = RECORDS_DIR) -> tuple[list[dict[str, Any]], list[str]]:
    """Every record file in a directory, sorted by file name. Returns (records, errors); a file that does not parse is an error."""
    records: list[dict[str, Any]] = []
    errors: list[str] = []
    for path in sorted(directory.glob("*")):
        if path.name.startswith("."):
            continue
        if path.suffix != ".yaml":
            errors.append(f"{path.name}: only .yaml record files belong in the records directory")
            continue
        try:
            doc = load_yaml(path.read_text(encoding="utf-8"))
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            errors.append(f"{path.name}: not readable YAML ({exc.__class__.__name__})")
            continue
        if not isinstance(doc, dict):
            errors.append(f"{path.name}: a record is a mapping")
            continue
        doc["__file__"] = path.name
        records.append(doc)
    return records, errors


def strip_meta(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if not k.startswith("__")}


def _strings(node: Any, where: str = ""):
    if isinstance(node, str):
        yield where, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k, f"{where}.<key>")
            yield from _strings(v, f"{where}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{where}[{i}]")


def private_marker_errors(record: dict[str, Any]) -> list[str]:
    out = []
    for where, text in _strings(strip_meta(record)):
        for rx, what in PRIVATE_MARKERS:
            if rx.search(text):
                out.append(f"{where.lstrip('.')}: contains {what}")
    return out


def _is_str(v: Any, *, nonempty: bool = True) -> bool:
    return isinstance(v, str) and (bool(v.strip()) or not nonempty)


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _safe_path(p: Any) -> str | None:
    """None if p is a repository-relative path, else the reason it is not."""
    if not _is_str(p):
        return "is not a path"
    if p.startswith("/") or "\\" in p or ".." in p.split("/") or p.startswith("~"):
        return "is not a repository-relative path"
    return None


def validate_record(rec: dict[str, Any]) -> list[str]:
    """Structure, vocabulary, class requirements, harness and workflow rules, counts and private markers of one record."""
    rid = rec.get("id", "?")
    errs: list[str] = []
    e = errs.append
    body = strip_meta(rec)
    for key in REQUIRED_KEYS:
        if key not in body:
            e(f"missing {key}")
    for key in body:
        if key not in RECORD_KEYS:
            e(f"unknown field {key} (a record carries only the schema's fields)")
    if body.get("schema") != SCHEMA_ID:
        e(f"schema must be {SCHEMA_ID}")
    if not (isinstance(rid, str) and ID_RE.match(rid)):
        e("id must be lowercase letters, digits and hyphens")
    elif rec.get("__file__") and rec["__file__"] != f"{rid}.yaml":
        e(f"the file is {rec['__file__']}, but a record's file is <id>.yaml")
    if not (isinstance(body.get("connector"), str) and CONNECTOR_RE.match(body["connector"])):
        e("connector must be a stable lowercase id")
    comp = body.get("component")
    kind = None
    if not isinstance(comp, dict):
        e("component must be a mapping")
    else:
        kind = comp.get("kind")
        if not _is_str(comp.get("name")):
            e("component.name is required")
        if kind not in KINDS:
            e(f"component.kind must be one of {', '.join(KINDS)}")
        paths = comp.get("paths")
        if not isinstance(paths, list):
            e("component.paths must be a list")
        else:
            for p in paths:
                why = _safe_path(p)
                if why:
                    e(f"component.paths entry {p!r} {why}")
    cls = body.get("class")
    if cls not in CLASSES:
        e(f"class must be one of {', '.join(CLASSES)}")
    above = cls in ABOVE_FIXTURE
    subject = body.get("subject")
    if subject not in SUBJECTS:
        e(f"subject must be one of {', '.join(SUBJECTS)}")

    ops = body.get("operations")
    if not isinstance(ops, list):
        e("operations must be a list")
    else:
        if above and not ops:
            e("a record above fixture-tested names the operations that ran")
        for i, op in enumerate(ops):
            if not (isinstance(op, dict) and set(op) == {"name", "access", "result"}):
                e(f"operations[{i}] needs exactly name, access and result")
            elif not (_is_str(op["name"]) and op["access"] in ACCESS and _is_str(op["result"])):
                e(f"operations[{i}]: name and result are text and access is one of {', '.join(ACCESS)}")

    impl = body.get("implementation")
    if not isinstance(impl, dict):
        e("implementation must be a mapping")
    else:
        for bad in TOP_FORBIDDEN_IN_IMPLEMENTATION:
            if bad in impl:
                e(f"implementation.{bad} is generated from git ancestry and published releases; it is never typed")
        for extra in set(impl) - {"commit", "ref", "product"} - set(TOP_FORBIDDEN_IN_IMPLEMENTATION):
            e(f"implementation.{extra} is not a schema field")
        if not (isinstance(impl.get("commit"), str) and SHA40.match(impl["commit"])):
            e("implementation.commit must be a full 40-hex commit")
        if not _is_str(impl.get("ref")):
            e("implementation.ref is required")
        if not (isinstance(impl.get("product"), str) and PRODUCT_RE.match(impl["product"])):
            e("implementation.product must be a lowercase product id")

    svc = body.get("service")
    run = body.get("run")
    if above:
        if not isinstance(run, dict):
            e(f"class {cls} needs a run")
        if not isinstance(svc, dict):
            e(f"class {cls} needs the service that was run against")
    if svc is not None:
        _check_service(svc, cls, above, e)
    if subject == "published-images":
        if not above:
            e("a published-images record is about a run of published images: class above fixture-tested")
        images = svc.get("images") if isinstance(svc, dict) and isinstance(svc.get("images"), list) else []
        if not images or any(not (isinstance(im, dict) and isinstance(im.get("digest"), str)) for im in images):
            e("a published-images record is identified by image digests: every image needs one")
    if run is not None:
        _check_run(run, body, above, e)

    if body.get("data") not in DATA:
        e(f"data must be one of {', '.join(DATA)}")
    elif body.get("data") == "production" and cls != "production-verified":
        e("production data belongs to a production-verified record only")
    elif cls == "production-verified" and body.get("data") == "synthetic":
        e("a production-verified record cannot rest on synthetic data")

    _check_evidence(body, run if isinstance(run, dict) else None, above, e)

    for name in ("simulated", "limitations"):
        v = body.get(name)
        if not (isinstance(v, list) and all(_is_str(x) for x in v)):
            e(f"{name} must be a list of text")
    if isinstance(body.get("limitations"), list) and not body["limitations"]:
        e("limitations must say what the run did not cover (a record without any is not believable)")

    _check_kind_rules(body, kind, above, e)

    pt = body.get("public_text")
    if not (isinstance(pt, dict) and set(pt) == {"title", "verified"} and _is_str(pt.get("title")) and _is_str(pt.get("verified"))):
        e("public_text needs a title and verified, both plain English text")
    else:
        if len(pt["title"]) > 120:
            e("public_text.title is longer than 120 characters")
        if len(pt["verified"]) > 900:
            e("public_text.verified is longer than 900 characters")
        if "`" in pt["title"] + pt["verified"]:
            e("public_text is plain English: no code formatting")

    errs.extend(private_marker_errors(rec))
    return [f"{rid}: {m}" for m in errs]


def _check_service(svc: Any, cls: Any, above: bool, e) -> None:
    if not isinstance(svc, dict):
        e("service must be a mapping or null")
        return
    for key in ("product", "version", "edition"):
        if not _is_str(svc.get(key)):
            e(f"service.{key} is required")
    dep = svc.get("deployment")
    if dep not in DEPLOYMENTS:
        e(f"service.deployment must be one of {', '.join(DEPLOYMENTS)}")
    elif above and dep not in CLASS_DEPLOYMENT.get(cls, ()):
        e(f"class {cls} rests on a {' or '.join(CLASS_DEPLOYMENT.get(cls, ()))} deployment, not {dep}")
    images = svc.get("images")
    if not isinstance(images, list):
        e("service.images must be a list")
        return
    if above and not images:
        e(f"class {cls} needs the images that ran (a digest, or at least the published image name and tag)")
    for i, im in enumerate(images):
        if not (isinstance(im, dict) and {"ref", "digest"} <= set(im) <= {"ref", "digest", "digest_note"} and _is_str(im["ref"])):
            e(f"service.images[{i}] needs ref and digest (and digest_note when the digest is null)")
            continue
        d = im["digest"]
        if d is None and not _is_str(im.get("digest_note")):
            e(f"service.images[{i}]: a null digest needs a digest_note saying why it was not recorded")
        if d is not None and "digest_note" in im:
            e(f"service.images[{i}]: digest_note belongs to an image with no digest")
        if d is None:
            if not re.search(r":[A-Za-z0-9_.-]+$", im["ref"]) or "@" in im["ref"]:
                e(f"service.images[{i}]: with no digest the ref must be a published image name with a tag")
        elif not (isinstance(d, str) and DIGEST.match(d)):
            e(f"service.images[{i}].digest must be sha256:<64 hex>")
        if isinstance(d, str) and "@sha256:" in im["ref"] and not im["ref"].endswith("@" + d):
            e(f"service.images[{i}]: ref and digest disagree")


def _check_run(run: Any, body: dict[str, Any], above: bool, e) -> None:
    if not isinstance(run, dict):
        e("run must be a mapping or null")
        return
    allowed = {"id", "date", "where", "url", "passed", "failed", "skipped", "total", "conclusion", "scope"}
    for extra in set(run) - allowed:
        e(f"run.{extra} is not a schema field")
    for key in ("id", "date", "where", "passed", "failed", "skipped"):
        if key not in run:
            e(f"run.{key} is required (null means not recorded)")
    if not _is_str(run.get("id")):
        e("run.id is required")
    if not (isinstance(run.get("date"), str) and DATE.match(run["date"])):
        e("run.date must be YYYY-MM-DD")
    if run.get("where") not in WHERE:
        e(f"run.where must be one of {', '.join(WHERE)}")
    for key in ("passed", "failed", "skipped", "total"):
        v = run.get(key)
        if v is not None and not _is_count(v):
            e(f"run.{key} must be a count or null")
    p, f, s, t = (run.get(k) for k in ("passed", "failed", "skipped", "total"))
    if above:
        if not (_is_count(p) and _is_count(f)):
            e("a record above fixture-tested records passed and failed counts")
        elif p + f == 0:
            e("a run that executed nothing qualifies nothing")
        elif f > 0:
            e("a record above fixture-tested cannot rest on a run with failures: the failing run is not a qualification")
    if _is_count(t) and _is_count(p) and _is_count(f):
        if s is None and t != p + f:
            e(f"run.total {t} is not passed + failed ({p + f}) and skipped is not recorded")
        elif _is_count(s) and t != p + f + s:
            e(f"run.total {t} is not passed + failed + skipped ({p + f + s})")
    url = run.get("url")
    if run.get("where") == "public-ci":
        if not (isinstance(url, str) and CI_URL.match(url)):
            e("a public-ci run names its run URL (https://github.com/<owner>/<repo>/actions/runs/<id>)")
        elif not any(ev.get("kind") == "ci-run" and ev.get("url") == url for ev in body.get("evidence") or [] if isinstance(ev, dict)):
            e("a public-ci run's URL must also be in evidence as a ci-run")
    elif url is not None and not (isinstance(url, str) and url.startswith("https://")):
        e("run.url must be an https URL or null")


def _check_evidence(body: dict[str, Any], run: dict[str, Any] | None, above: bool, e) -> None:
    evidence = body.get("evidence")
    if not isinstance(evidence, list):
        e("evidence must be a list")
        return
    kinds = set()
    for i, ev in enumerate(evidence):
        if not isinstance(ev, dict) or ev.get("kind") not in EVIDENCE_KINDS:
            e(f"evidence[{i}].kind must be one of {', '.join(EVIDENCE_KINDS)}")
            continue
        kinds.add(ev["kind"])
        if set(ev) - {"kind", "path", "commit", "url"}:
            e(f"evidence[{i}] has fields outside the schema")
        if ev["kind"] == "ci-run":
            if not (isinstance(ev.get("url"), str) and CI_URL.match(ev["url"])):
                e(f"evidence[{i}]: a ci-run names a public GitHub Actions run URL")
        else:
            why = _safe_path(ev.get("path"))
            if why:
                e(f"evidence[{i}].path {why}")
            elif re.search(r"(^|/)qualification/", ev["path"]) and not ev["path"].startswith("qualification/integrations/"):
                e(f"evidence[{i}].path points into a private qualification workspace")
            if not (isinstance(ev.get("commit"), str) and SHA40.match(ev["commit"])):
                e(f"evidence[{i}] needs the full commit the path exists at")
    if not evidence:
        e("evidence must name at least one public item (test code, a public report or a CI run)")
    if above and not (kinds & {"test-code", "ci-run"}):
        e("a record above fixture-tested needs test code or a CI run among its evidence, not a report alone")


def _check_kind_rules(body: dict[str, Any], kind: Any, above: bool, e) -> None:
    comp = body.get("component") if isinstance(body.get("component"), dict) else {}
    paths = comp.get("paths") if isinstance(comp.get("paths"), list) else []
    exercised = body.get("exercised_paths")
    if exercised is not None and not (isinstance(exercised, list) and all(_safe_path(x) is None for x in exercised)):
        e("exercised_paths must be a list of repository-relative paths")
        exercised = None
    if kind == "test-harness-adapter":
        if body.get("qualifies_product_adapter") is not False:
            e("a test-harness-adapter record must say qualifies_product_adapter: false")
        bad = [p for p in paths if isinstance(p, str) and not p.startswith(HARNESS_PREFIXES)]
        if bad or not paths:
            e(f"a test-harness-adapter lives in the harness ({', '.join(HARNESS_PREFIXES)}), not in product code: {bad or 'no paths'}")
    else:
        if "qualifies_product_adapter" in body:
            e("qualifies_product_adapter belongs to test-harness-adapter records only")
        if kind in ("app", "product-component", "workflow") and above:
            if not exercised:
                e("a product component above fixture-tested lists exercised_paths: the product code the run executed")
            else:
                missing = [p for p in paths if p not in exercised]
                if missing:
                    e(f"the run is not shown to have executed {missing}: list them in exercised_paths or do not claim them")
            if any(str(p).startswith(HARNESS_PREFIXES) for p in (exercised or [])) or any(str(p).startswith(HARNESS_PREFIXES) for p in paths):
                e("a product component record names product code, not harness code")
    if kind == "workflow":
        ee = body.get("end_to_end")
        if not isinstance(ee, bool):
            e("a workflow record says end_to_end: true or false")
        elif ee and body.get("simulated"):
            e("end_to_end must be false while anything in simulated[] stood in for the real thing")
        elif ee and not above:
            e("end_to_end true needs a class above fixture-tested")
        elif ee:
            _check_providers(body, e)
    elif "end_to_end" in body:
        e("end_to_end belongs to workflow records only")
    if kind != "workflow" and "providers" in body:
        e("providers belongs to workflow records only")


def _check_providers(body: dict[str, Any], e) -> None:
    """end_to_end true: every provider the workflow talks to is named, is real (in service or evidence) and is not among the simulated things."""
    providers = body.get("providers")
    if not (isinstance(providers, list) and providers and all(_is_str(x) for x in providers)):
        e("end_to_end true needs providers[]: each real provider the workflow talks to")
        return
    svc = body.get("service") if isinstance(body.get("service"), dict) else {}
    haystack = " ".join(
        [str(svc.get("product", ""))] + [str(im.get("ref", "")) for im in svc.get("images") or [] if isinstance(im, dict)]
        + [str(ev.get("path") or ev.get("url") or "") for ev in body.get("evidence") or [] if isinstance(ev, dict)]
    ).lower()
    simulated = " ".join(str(x) for x in body.get("simulated") or []).lower()
    for prov in providers:
        if prov.lower() not in haystack:
            e(f"end_to_end true: provider {prov} is not named in service or evidence, so nothing shows it was real")
        if prov.lower() in simulated:
            e(f"end_to_end true: provider {prov} is also listed as simulated")


def _run_key(rec: dict[str, Any]) -> tuple[Any, ...] | None:
    run, svc = rec.get("run"), rec.get("service")
    if not isinstance(run, dict) or not isinstance(svc, dict):
        return None
    digests = tuple(sorted(str(im.get("digest")) for im in svc.get("images") or [] if isinstance(im, dict)))
    return (run.get("date"), (rec.get("implementation") or {}).get("commit"), digests)


def _shared_run_errors(records: list[dict[str, Any]]) -> list[str]:
    """What a shared run simulated cannot be re-described by a copy of it.

    1. end_to_end true is refused when another record at the same connector and commit, or with the same run id, carries simulated entries: the shared
       run is what was simulated, whatever the copy says. A fresh run (its own id, commit and service) is how a workflow becomes end to end.
    2. Two records of the same connector and component that share run date, commit and service digests must agree on what was simulated.
    """
    errs: list[str] = []
    for rec in records:
        if rec.get("end_to_end") is not True:
            continue
        conn, commit = rec.get("connector"), (rec.get("implementation") or {}).get("commit")
        rid = (rec.get("run") or {}).get("id") if isinstance(rec.get("run"), dict) else None
        for other in records:
            if other is rec or not other.get("simulated"):
                continue
            same_pair = other.get("connector") == conn and (other.get("implementation") or {}).get("commit") == commit
            same_run = rid is not None and isinstance(other.get("run"), dict) and other["run"].get("id") == rid
            if same_pair or same_run:
                errs.append(
                    f"{rec.get('id')}: end_to_end true, but {other.get('id')} shares its "
                    f"{'run id ' + str(rid) if same_run else 'connector and commit'} and says {len(other['simulated'])} thing(s) were simulated "
                    f"({str(other['simulated'][0])[:60]}...): the shared run is what was simulated; a workflow becomes end to end only through a new run of its own"
                )
    for i, a in enumerate(records):
        ka = _run_key(a)
        for b in records[i + 1:]:
            if ka is None or ka != _run_key(b) or a.get("connector") != b.get("connector"):
                continue
            if (a.get("component") or {}).get("name") == (b.get("component") or {}).get("name") and sorted(map(str, a.get("simulated") or [])) != sorted(map(str, b.get("simulated") or [])):
                errs.append(f"{a.get('id')} and {b.get('id')}: same connector, component, run date, commit and service digests, but they disagree on what was simulated")
    return errs


def validate_set(records: list[dict[str, Any]]) -> list[str]:
    """Every record, plus the rules that look across records."""
    errs: list[str] = []
    seen: dict[str, str] = {}
    for rec in records:
        errs.extend(validate_record(rec))
        rid = rec.get("id")
        if isinstance(rid, str):
            if rid in seen:
                errs.append(f"{rid}: id used twice ({seen[rid]} and {rec.get('__file__')})")
            seen[rid] = rec.get("__file__", "?")
    errs.extend(_shared_run_errors(records))
    by_connector: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        by_connector.setdefault(str(rec.get("connector")), []).append(rec)
    for connector, group in by_connector.items():
        harness = [r for r in group if isinstance(r.get("component"), dict) and r["component"].get("kind") == "test-harness-adapter"]
        for prod in group:
            comp = prod.get("component") if isinstance(prod.get("component"), dict) else {}
            if comp.get("kind") not in ("app", "product-component", "workflow") or prod.get("class") not in ABOVE_FIXTURE:
                continue
            pcommit = (prod.get("implementation") or {}).get("commit")
            for h in harness:
                if (h.get("implementation") or {}).get("commit") != pcommit:
                    continue
                # keyed on connector + commit, not on the run id: the same code under another run id is still the code the harness stood in for
                claimed = [p for p in prod.get("exercised_paths") or [] if p not in (h.get("exercised_paths") or [])]
                adapters = [p for p in comp.get("paths") or [] if "adapter" in str(p).rsplit("/", 1)[-1]]
                if claimed or adapters:
                    errs.append(
                        f"{prod.get('id')}: at the commit where {h.get('id')} drove a harness-local adapter for {connector}, a product record may claim only "
                        f"product code that run executed ({sorted(h.get('exercised_paths') or [])}); a harness adapter never qualifies a product adapter, so "
                        f"{claimed or adapters} needs its own run at its own commit. Flag for review."
                    )
    return errs
