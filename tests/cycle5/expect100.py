# Expect: 100-continue through the gateway (raw socket) and the header-only oversize request through the gateway. argv: GATEWAY_HOST
host = sys.argv[1]
body = (bytes([0x47, 1, 0, 0x10]) + bytes(184)) * 10
s = __import__("socket").create_connection((host, 80), timeout=30)
s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nX-Filename: si5-expect.ts\r\nContent-Length: %d\r\nExpect: 100-continue\r\n\r\n" % len(body))
first = s.recv(200)
check(first.startswith(b"HTTP/1.1 100"), "gateway answers 100 Continue before the body", first[:60])
s.sendall(body); resp = b""
while b"\r\n\r\n" not in resp or b'"path"' not in resp:
    d = s.recv(4096)
    if not d: break
    resp += d
s.close()
check(b" 201 " in resp.split(b"\r\n")[0] and b"media-catalog" in resp, "Expect: 100-continue upload through the gateway: 201 from media-catalog", resp[:150])
for nm, cl in (("Content-Length 50 GiB + 1", "53687091201"), ("Content-Length 0", "0")):
    s = __import__("socket").create_connection((host, 80), timeout=30)
    # Traefik does not answer a header-only request whose Content-Length announces a body until the client sends some of it (the 400 comes at once
    # when the service is called directly, see 03): so one KiB of body follows the headers here.
    s.sendall(b"POST /api/upload HTTP/1.1\r\nHost: x\r\nX-Filename: si5-big.ts\r\nContent-Length: " + cl.encode() + b"\r\n\r\n" + (b"x" * 1024 if cl != "0" else b""))
    resp = s.recv(4096); s.close()
    check(b" 400 " in resp.split(b"\r\n")[0] and b"invalid upload size" in resp, f"gateway: header-only {nm} -> 400 invalid upload size (no body sent)", resp[:150])
finish()
