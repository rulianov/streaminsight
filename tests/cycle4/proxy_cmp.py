"""Compare the proxy MP4 of legacy-core (L) and media-inspector (P) INSIDE the cluster (tools pod: service image, so the very same ffmpeg),
because bulk transfers through `kubectl port-forward` from a workstation are unreliable.
Usage: kubectl exec -i mi4-tools -- python - '<json>' < proxy_cmp.py
args: {"lurl","purl" (full URLs of the .mp4), "pbase" (media-inspector Service base URL), "file","stream","deint","parity","copied" (bool),
       "pw","ph" (proxy size), "sf" (source_first_frame), "ps" (proxy_video_start), "samples":[n,...]}
Prints one JSON line."""
import hashlib, http.client, json, os, subprocess, sys, tempfile, urllib.parse

a = json.loads(sys.argv[1])
tmp = tempfile.mkdtemp(prefix="cmp-", dir="/tmp")


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600).stdout


def stream_hash(url):
    u = urllib.parse.urlparse(url)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=300)
    c.request("GET", u.path)
    r = c.getresponse()
    h, n = hashlib.sha256(), 0
    while True:
        b = r.read(1 << 20)
        if not b:
            break
        h.update(b)
        n += len(b)
    c.close()
    return n, h.hexdigest()[:12], r.status


def fmd5(url):
    out = run(["ffmpeg", "-v", "error", "-i", url, "-map", "0:v:0", "-f", "framemd5", "-"])
    rows = [l.split(",") for l in out.splitlines() if l and not l.startswith("#")]
    return [",".join(x.strip() for x in (r[0], r[1], r[2], r[3], r[5])) for r in rows]


def pkt(url):
    return run(["ffmpeg", "-v", "error", "-i", url, "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"]).strip()


def layout(url):
    out = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name,channels,sample_rate,width,height,pix_fmt,r_frame_rate",
               "-of", "csv=p=0", url])
    return " ".join(sorted(out.split()))


def adur(url):
    return run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration", "-of", "csv=p=0", url]).split()[:1]


res = {}
res["L"] = dict(zip(("size", "sha", "status"), stream_hash(a["lurl"])))
res["P"] = dict(zip(("size", "sha", "status"), stream_hash(a["purl"])))
fl, fp = fmd5(a["lurl"]), fmd5(a["purl"])
res["frames"] = len(fl)
res["framemd5_equal"] = bool(fl) and fl == fp
res["packets_equal"] = pkt(a["lurl"]) == pkt(a["purl"])
res["layout_L"], res["layout_P"] = layout(a["lurl"]), layout(a["purl"])
res["audio_dur_L"], res["audio_dur_P"] = adur(a["lurl"]), adur(a["purl"])

# matched A/B frames: proxy frame at t[n] - source_first_frame + proxy_video_start vs Inspector frame n (and its neighbours)
pb = urllib.parse.urlparse(a["pbase"])


def get(path):
    c = http.client.HTTPConnection(pb.hostname, pb.port or 80, timeout=120)
    c.request("GET", path)
    r = c.getresponse()
    body = r.read()
    c.close()
    return r.status, body


q = urllib.parse.urlencode({"path": a["file"], "stream": a["stream"]})
idx = json.loads(get("/api/media/index?" + q)[1])
CONV = "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full,format=rgb24"   # the Inspector's own conversion


def psnr(x, y):
    err = subprocess.run(["ffmpeg", "-hide_banner", "-i", x, "-i", y, "-lavfi", "psnr", "-f", "null", "-"], capture_output=True, text=True).stderr
    for tok in err.split():
        if tok.startswith("average:"):
            return tok.split(":")[1]
    return "?"


def raw_hash(x):
    return hashlib.sha256(subprocess.run(["ffmpeg", "-v", "error", "-i", x, "-f", "rawvideo", "-"], capture_output=True).stdout).hexdigest()[:12]


def inspector_png(n, path):
    st, body = get("/api/media/frame?" + urllib.parse.urlencode({"path": a["file"], "stream": a["stream"], "n": n, "fmt": "png", "index": idx["version"],
                                                                 "deint": a["deint"], "parity": a["parity"]}))
    open(path, "wb").write(body)
    return st == 200 and len(body) > 100


pw, ph = (int(x) for x in run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", a["purl"]]).strip().split(","))
a["pw"], a["ph"] = pw, ph
res["proxy_size"] = [pw, ph]
ab = []
for n in a["samples"]:
    t = idx["t"][n]
    tt = "%.6f" % (t - a["sf"] + a["ps"] - 0.004)
    prx = os.path.join(tmp, "prx.png")
    for f in (prx,):
        if os.path.exists(f):
            os.remove(f)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", tt, "-i", a["purl"], "-frames:v", "1", "-vf", CONV, prx], capture_output=True)
    rec = {"n": n, "t": t}
    if not os.path.exists(prx):
        rec["error"] = "no proxy frame"
        ab.append(rec)
        continue
    if a["copied"]:
        ins = os.path.join(tmp, "ins.png")
        ok = inspector_png(n, ins)
        rec["identical"] = ok and raw_hash(prx) == raw_hash(ins)
        ab.append(rec)
        continue
    vals = {}
    for m in (n - 1, n, n + 1):
        ins = os.path.join(tmp, "ins.png")
        ins2 = os.path.join(tmp, "ins2.png")
        if not inspector_png(m, ins):
            continue
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ins, "-vf", "scale=%d:%d:flags=bicubic,format=rgb24" % (a["pw"], a["ph"]), ins2], capture_output=True)
        vals[m] = psnr(prx, ins2)
    num = {m: (float("inf") if v == "inf" else float(v)) for m, v in vals.items() if v != "?"}
    rec["psnr"] = vals
    rec["best"] = max(num, key=num.get) if num else None
    ab.append(rec)
res["ab"] = ab
print(json.dumps(res))
