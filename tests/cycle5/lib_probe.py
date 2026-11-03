# prints the title P lists for a path
s, d, h, t = jget(sys.argv[1], "/api/files")
m = next((f["meta"] for f in d["files"] if f["path"] == sys.argv[2]), None)
print((m or {}).get("title", ""))
