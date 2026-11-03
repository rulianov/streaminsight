#!/usr/bin/env python3
"""Minimal JSON Schema check (stdlib; jsonschema is not installed): usage schema_check.py SCHEMA.json < documents (one JSON per line).
Supports type, const, enum, required, properties, pattern, items, minimum. Prints the violations; exit 1 if any, 2 if no document."""
import json
import re
import sys

TYPES = {"object": dict, "array": list, "string": str, "integer": int, "number": (int, float), "boolean": bool, "null": type(None)}


def check(schema, doc, path, errs):
    t = schema.get("type")
    if t:
        ts = t if isinstance(t, list) else [t]
        ok = any(isinstance(doc, TYPES[x]) and not (x in ("integer", "number") and isinstance(doc, bool)) for x in ts)
        if not ok:
            errs.append(f"{path}: type {type(doc).__name__} not {t}"); return
    if "const" in schema and doc != schema["const"]:
        errs.append(f"{path}: {doc!r} != const {schema['const']!r}")
    if "enum" in schema and doc not in schema["enum"]:
        errs.append(f"{path}: {doc!r} not in {schema['enum']}")
    if "pattern" in schema and isinstance(doc, str) and not re.search(schema["pattern"], doc):
        errs.append(f"{path}: {doc!r} does not match {schema['pattern']}")
    if "minimum" in schema and isinstance(doc, (int, float)) and doc < schema["minimum"]:
        errs.append(f"{path}: {doc} < {schema['minimum']}")
    if isinstance(doc, dict):
        for k in schema.get("required", []):
            if k not in doc:
                errs.append(f"{path}: missing {k}")
        for k, sub in schema.get("properties", {}).items():
            if k in doc:
                check(sub, doc[k], f"{path}/{k}", errs)
    if isinstance(doc, list) and "items" in schema:
        for i, item in enumerate(doc):
            check(schema["items"], item, f"{path}/{i}", errs)


schema = json.load(open(sys.argv[1]))
n, errs = 0, []
for line in sys.stdin:
    if line.strip():
        n += 1
        check(schema, json.loads(line), f"doc{n}", errs)
print(f"{n} documents, {len(errs)} violations")
for e in errs[:10]:
    print("  ", e)
sys.exit(2 if n == 0 else (1 if errs else 0))
