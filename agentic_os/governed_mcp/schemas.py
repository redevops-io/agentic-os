"""Typed argument contracts.

A call's arguments are validated against the schema the server published (the contract the pin covers) AND the operator's overlay
(a narrower contract the operator wrote). The kernel's stdlib validator (``agentic_os.schema_check``) enforces a subset of JSON Schema; a
schema that uses anything beyond it is validated with ``jsonschema`` when that is installed, and a WRITE whose schema cannot be enforced
at all is not offered (it would be validated by a checker that silently ignores what it does not understand).
"""
from __future__ import annotations

from typing import Any, List, Mapping

from agentic_os.schema_check import SchemaError, validate

from .sanitize import clean_text

_UNSUPPORTED = frozenset({
    "$ref", "$defs", "definitions", "anyOf", "oneOf", "allOf", "not", "patternProperties", "if", "then", "else", "dependentSchemas",
    "dependentRequired", "const", "uniqueItems", "multipleOf", "exclusiveMinimum", "exclusiveMaximum", "propertyNames", "contains",
    "prefixItems", "additionalItems", "unevaluatedProperties", "minProperties", "maxProperties"})
#: keys that are prose for a reader (and so a place to hide an instruction); a published copy of a server's schema has none of them
_PROSE = frozenset({"description", "title", "examples", "example", "default", "$comment", "deprecated", "readOnly", "writeOnly"})


def unsupported_keywords(schema: Any, _depth: int = 0) -> List[str]:
    """Keywords the subset validator would silently ignore (or mis-handle), found anywhere in the schema."""
    if _depth > 12:
        return ["$depth"]
    found: set = set()
    if isinstance(schema, Mapping):
        for k, v in schema.items():
            if k in _UNSUPPORTED:
                found.add(k)
            if k == "type" and isinstance(v, list):
                found.add("type[]")
            if k == "additionalProperties" and isinstance(v, Mapping):
                found.add("additionalProperties{}")
            if k in ("properties", "items") or k in _UNSUPPORTED:
                subs = list(v.values()) if k == "properties" and isinstance(v, Mapping) else [v]
                for sub in subs:
                    found.update(unsupported_keywords(sub, _depth + 1))
    elif isinstance(schema, list):
        for sub in schema:
            found.update(unsupported_keywords(sub, _depth + 1))
    return sorted(found)


def enforceable(schema: Mapping[str, Any]) -> bool:
    if not unsupported_keywords(schema):
        return True
    try:
        import jsonschema  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def problems(schema: Mapping[str, Any], arguments: Any) -> List[str]:
    """What is wrong with ``arguments`` under ``schema`` (field paths and codes, never values)."""
    if not schema:
        return []
    out: List[str] = []
    try:
        validate(arguments, dict(schema))
    except SchemaError as exc:
        out.extend(exc.problems)
    if unsupported_keywords(schema):
        try:
            import jsonschema  # noqa: PLC0415
        except ImportError:
            return out + ["$: schema is not enforceable here"]
        for err in jsonschema.Draft202012Validator(dict(schema)).iter_errors(arguments):
            out.append("/".join(str(p) for p in err.absolute_path) or "$")
            out[-1] += f": violates {err.validator}"
    return sorted(set(out))


def publish(schema: Any, _depth: int = 0) -> Any:
    """A copy of a server's schema that carries structure only: types, names, enums, bounds, required. No prose from the server reaches an agent."""
    if _depth > 10:
        return {}
    if isinstance(schema, Mapping):
        out = {}
        for k, v in schema.items():
            if k in _PROSE:
                continue
            if k == "properties" and isinstance(v, Mapping):
                out[clean_text(k, 40)] = {clean_text(n, 64): publish(s, _depth + 1) for n, s in list(v.items())[:100]}
            elif k == "enum" and isinstance(v, list):
                out[k] = [clean_text(x, 100) if isinstance(x, str) else x for x in v[:100]]
            elif k == "pattern" and isinstance(v, str):
                out[k] = v[:200]
            elif k == "required" and isinstance(v, list):
                out[k] = [clean_text(x, 64) for x in v[:100] if isinstance(x, str)]
            elif isinstance(v, (Mapping, list)):
                out[clean_text(k, 40)] = publish(v, _depth + 1)
            elif isinstance(v, (str, int, float, bool)) or v is None:
                out[clean_text(k, 40)] = clean_text(v, 200) if isinstance(v, str) else v
        return out
    if isinstance(schema, list):
        return [publish(s, _depth + 1) for s in schema[:100]]
    return schema


def merge(server_schema: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict:
    """The schema an agent is shown: the server's structure, narrowed by the operator's overlay."""
    base = publish(server_schema) if server_schema else {"type": "object"}
    if not overlay:
        return base
    merged = dict(base)
    props = dict(merged.get("properties") or {})
    for name, sub in (overlay.get("properties") or {}).items():
        props[name] = {**(props.get(name) or {}), **publish(sub)}
    if props:
        merged["properties"] = props
    required = list(dict.fromkeys(list(merged.get("required") or []) + list(overlay.get("required") or [])))
    if required:
        merged["required"] = required
    if "additionalProperties" in overlay:
        merged["additionalProperties"] = overlay["additionalProperties"]
    merged.setdefault("type", "object")
    return merged
