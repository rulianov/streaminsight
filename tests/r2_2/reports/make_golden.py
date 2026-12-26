"""Writes method1_golden.json. It was run with the 2.1.0 `reporting` package; do not regenerate it from newer code."""
import json
from pathlib import Path

from streamscope.reporting import compute, output
from tests.r2_2.reports import data

out = {}
for name, defn in data.DEFINITIONS.items():
    report = compute.compute(defn, data.PERIOD, data.ZONE, data.legacy_data())
    report = json.loads(json.dumps(report))
    out[name] = {"report": report, "tables": [[t.name, [[repr(v) for v in row] for row in t.materialised()]]
                                              for _, t in output.tables(report)]}
Path(__file__).with_name("method1_golden.json").write_text(json.dumps(out, separators=(",", ":")) + "\n")
