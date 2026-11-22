"""Pictures of a picture-quality (PQ) comparison pair, for the PQ viewer and reports (cycle 20 interface).

Pairs are located by presentation time (`frames.ref_pts` / `frames.out_pts` + field numbers, cycle 21 results) and
decoded through the frame pipeline (media.extract_frame); results made before cycle 21 have no pts, so the picture
nearest `index.t[0] + frames.ref_t` / `frames.t` is used and marked approximate. In containers this runs in
pq-service and asks media-inspector (`base_url`) instead of decoding: pq-service never decodes frames itself.
"""
from __future__ import annotations

import json
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import media


def pair(result: dict[str, Any], output_picture: int) -> dict[str, Any]:
    """The pair of `output_picture` (native output picture number) with what is needed to fetch both pictures."""
    frames = result["frames"]
    try:
        i = frames["output_frame"].index(int(output_picture))
    except ValueError:
        raise ValueError(f"output picture {output_picture} was not scored") from None
    exact = "ref_pts" in frames and "out_pts" in frames
    item: dict[str, Any] = {"position": i, "exact": exact, "output_frame": frames["output_frame"][i],
                            "reference_frame": frames["reference_frame"][i]}
    for side, key in (("reference", "ref"), ("output", "out")):
        info = result[side]
        spec = {"path": info["path"], "stream": info["index"], "interlaced": bool(info.get("interlaced")),
                "parity": info.get("parity") or "auto"}
        if exact:
            spec["t"] = frames[f"{key}_pts"][i]
            spec["field"] = frames[f"{key}_field"][i]
        else:  # before cycle 21: relative time only
            spec["relative_t"] = frames["ref_t" if key == "ref" else "t"][i]
            spec["field"] = None
        item[side] = spec
    return item


def _local(spec: dict[str, Any], width: int, cache_dir: Path | None) -> bytes:
    path = Path(spec["path"])
    with tempfile.TemporaryDirectory(prefix="pq-frames-") as scratch:
        cache = cache_dir or Path(scratch)
        index = media.frame_index(path, int(spec["stream"]), cache)
        t = spec.get("t")
        if t is None:
            t = index["pts"][0] / 90000 + float(spec["relative_t"])
        n = media.frame_at_time(index, float(t))
        data, _ = media.extract_frame(path, index, n, "jpg", "off", spec.get("parity") or "auto", cache,
                                      field=spec.get("field"))
    return media.thumbnail(data, width)


def _remote(spec: dict[str, Any], width: int, base_url: str) -> bytes:
    base = base_url.rstrip("/")
    with urllib.request.urlopen(f"{base}/api/media/index?" + urllib.parse.urlencode(
            {"path": spec["path"], "stream": spec["stream"]}), timeout=600) as response:
        index = json.loads(response.read())
    t = spec.get("t")
    if t is None:
        t = index["pts"][0] / 90000 + float(spec["relative_t"])
    query = {"path": spec["path"], "stream": spec["stream"], "t": t, "fmt": "jpg", "w": width,
             "index": index.get("version"), "parity": spec.get("parity") or "auto"}
    if spec.get("field") is not None:
        query["field"] = spec["field"]
    with urllib.request.urlopen(f"{base}/api/media/frame?" + urllib.parse.urlencode(query), timeout=120) as response:
        return response.read()


def thumbnail_pair(job_doc: dict[str, Any], result: dict[str, Any], output_picture: int, width: int = 480, *,
                   cache_dir: Path | None = None, base_url: str | None = None) -> tuple[bytes, bytes]:
    """(reference JPEG, output JPEG) of the pair whose output picture is `output_picture`, `width` pixels wide.

    `job_doc` is the PQ job (kept for the interface; paths come from `result`), `cache_dir` the frame cache for
    local decoding, `base_url` a media-inspector base URL to fetch from instead (containers).
    """
    del job_doc
    item = pair(result, output_picture)
    fetch = (lambda spec: _remote(spec, width, base_url)) if base_url else (lambda spec: _local(spec, width, cache_dir))
    return fetch(item["reference"]), fetch(item["output"])
