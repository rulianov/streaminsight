# argv: S path [legacy-only]
S, path = sys.argv[1], sys.argv[2]; legacy_only = len(sys.argv) > 3
j = {"Content-Type": "application/json"}
t0 = time.time(); s, d, h, t = jget(S, "/api/capture", method="DELETE", body=json.dumps({"path": path}), headers=j)
if legacy_only:
    check(s == 503 and d == {"error": "legacy-core is unavailable; try again"}, f"legacy-core unreachable: DELETE -> 503 {d} ({t:.1f} s)", (s, d))
else:
    check(s == 503 and "unavailable" in (d or {}).get("error", ""), f"in-use checker unreachable: DELETE -> 503 {d} ({t:.1f} s)", (s, d))
s, d, h, t = jget(S, "/api/files", timeout=300); check(s == 200 and d and "files" in d, f"GET /api/files still works while legacy-core is down ({t:.1f} s)", s)
s, d, h, t = jget(S, "/readyz"); check(s == 200, "/readyz stays ready while legacy-core is down", (s, d))
finish()
