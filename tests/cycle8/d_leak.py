"""Error bodies of the real API must not leak SQL, driver, path or stack-trace text (GET only)."""
from lib8 import P, check, finish, http_req

BAD = (b"Traceback", b"psycopg", b"SELECT ", b"postgres", b"/usr/local", b"site-packages", b"File \"")
for path in ("/api/scte35?since=x", "/api/scte35?limit=zzz", "/api/scte35?pid=x&stream_id=hallmark", "/v1/scte35/events?limit=-1", "/v1/scte35/events/zzz", "/v1/scte35/facets?until=nan", "/v1/nothing", "/api/scte35/x"):
    s, h, b, _ = http_req(P, path)
    check(s in (400, 404) and not any(x in b for x in BAD), f"{path} -> {s}, no internals in the body {b[:60]!r}")
finish()
