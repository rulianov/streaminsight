"""The expected content of a channel (2.4.0, docs/design/product-implementation-plan.md 4.2): save what arrives now, report differences.

`service_info` is what the receiver sees (part of its state, built from the PMTs):

    {"programs":[{"number":1,"video":[{"pid":256,"codec":"H.264","width":1920,"height":1080}],
                  "audio":[{"pid":257,"codec":"AC-3","language":"eng"}],"captions":true,"scte35":false}]}

A width, height, captions or scte35 that is null (or left out), and an empty codec, are "not known" and are not compared.
The expected state is the same, cleaned, in the channel settings: `expected = {"v":1,"saved_at":t,"programs":[...]}` or null.

`compare(expected, service_info)` returns one entry per change, in a stable order:

    {"key","code","program","pid","language","expected","actual","text"}

`key` stays the same as long as the same change lasts, so a change is reported once. `expected` and `actual` are short texts or null.

POST   /api/channel-settings/{id}/expected  {"service_info": {...}}   save the state (also "accept the current state"; no revision)
DELETE /api/channel-settings/{id}/expected                            stop comparing
Both answer like GET /api/channel-settings/{id}.
"""
from __future__ import annotations

import json
import math
import re
import time
from typing import Any
from urllib.parse import unquote

VERSION = 1
SUFFIX = "/expected"
MAX_PROGRAMS = 64
MAX_TRACKS = 32
MAX_REQUEST = 64 * 1024
CODES = ("program_missing", "program_added", "video_missing", "video_added", "video_codec", "video_resolution",
         "audio_missing", "audio_added", "audio_codec", "audio_language",
         "captions_missing", "captions_added", "scte35_missing", "scte35_added")
LANGUAGES = {"ara": "Arabic", "chi": "Chinese", "zho": "Chinese", "dan": "Danish", "dut": "Dutch", "nld": "Dutch", "eng": "English",
             "fin": "Finnish", "fre": "French", "fra": "French", "ger": "German", "deu": "German", "gre": "Greek", "ell": "Greek",
             "heb": "Hebrew", "hin": "Hindi", "ita": "Italian", "jpn": "Japanese", "kor": "Korean", "nor": "Norwegian",
             "pol": "Polish", "por": "Portuguese", "rum": "Romanian", "ron": "Romanian", "rus": "Russian", "spa": "Spanish",
             "swe": "Swedish", "tur": "Turkish", "ukr": "Ukrainian"}


# ---------------------------------------------------------------------------------------------------------- documents
def _int(value: Any, low: int, high: int) -> int | None:
    return value if type(value) is int and low <= value <= high else None


def _codec(value: Any) -> str:
    return value.strip()[:40] if isinstance(value, str) and value.isprintable() else ""


def _flag(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _track(item: Any, video: bool) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("a picture or sound track must be an object")
    out = {"pid": _int(item.get("pid"), 0, 0x1FFF), "codec": _codec(item.get("codec"))}
    if video:
        out.update(width=_int(item.get("width"), 1, 32768), height=_int(item.get("height"), 1, 32768))
    else:
        out["language"] = re.sub(r"[^a-z]", "", str(item.get("language") or "").lower())[:3]
    return out


def programs_of(info: Any) -> list[dict[str, Any]]:
    """The cleaned program list of a service_info or an expected document; ValueError when it is not one."""
    programs = info.get("programs") if isinstance(info, dict) else None
    if not isinstance(programs, list) or len(programs) > MAX_PROGRAMS:
        raise ValueError(f"programs must be a list of at most {MAX_PROGRAMS}")
    out = []
    for program in programs:
        if not isinstance(program, dict):
            raise ValueError("a program must be an object")
        tracks = {kind: program.get(kind) or [] for kind in ("video", "audio")}
        if any(not isinstance(items, list) or len(items) > MAX_TRACKS for items in tracks.values()):
            raise ValueError(f"video and audio must be lists of at most {MAX_TRACKS}")
        out.append({"number": _int(program.get("number"), 0, 0xFFFF),
                    "video": [_track(item, True) for item in tracks["video"]],
                    "audio": [_track(item, False) for item in tracks["audio"]],
                    "captions": _flag(program.get("captions")), "scte35": _flag(program.get("scte35"))})
    return out


def _has_tracks(programs: list[dict[str, Any]]) -> bool:
    return any(program["video"] or program["audio"] for program in programs)


def clean(document: Any) -> dict[str, Any]:
    """A valid expected document made of `document` (channel_settings.merge)."""
    if not isinstance(document, dict) or document.get("v", VERSION) != VERSION:
        raise ValueError("unsupported expected state")
    programs = programs_of(document)
    if not _has_tracks(programs):
        raise ValueError("the expected state has no picture or sound")
    saved = document.get("saved_at")
    saved = float(saved) if type(saved) in (int, float) and math.isfinite(saved) else None
    return {"v": VERSION, "saved_at": saved, "programs": programs}


def snapshot(service_info: Any, now: float | None = None) -> dict[str, Any]:
    """The expected document for what arrives now."""
    return clean({"programs": programs_of(service_info), "saved_at": time.time() if now is None else now})


# ------------------------------------------------------------------------------------------------------------ compare
def language_name(code: str) -> str:
    return LANGUAGES.get(code, code) if code else "no language"


def _sound(track: dict[str, Any]) -> str:
    return language_name(track["language"]) + (f" ({track['codec']})" if track["codec"] else "")


def _size(track: dict[str, Any]) -> str | None:
    return f"{track['width']}x{track['height']}" if track.get("width") and track.get("height") else None


def _picture(track: dict[str, Any]) -> str:
    return " ".join(part for part in (track["codec"], _size(track)) if part) or "picture"


def _same_codec(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return not a["codec"] or not b["codec"] or a["codec"].lower() == b["codec"].lower()


def _pair(expected: list[Any], actual: list[Any], tests: tuple[Any, ...]) -> tuple[list[tuple[Any, Any]], list[Any], list[Any]]:
    """Match items, the strictest test first: (pairs, expected left over, actual left over)."""
    left, right, pairs = list(expected), list(actual), []
    for test in tests:
        for want in list(left):
            found = next((item for item in right if test(want, item)), None)
            if found is not None:
                pairs.append((want, found))
                left.remove(want)
                right.remove(found)
    return pairs, left, right


def compare(expected: Any, service_info: Any) -> list[dict[str, Any]]:
    """Differences between the saved state and what arrives. Never raises: [] when there is nothing to compare, which includes a
    channel without expected state, and a service_info without any picture or sound (no signal is not a change of content)."""
    try:
        wanted, current = programs_of(expected), programs_of(service_info)
    except ValueError:
        return []
    if not _has_tracks(wanted) or not _has_tracks(current):
        return []
    out: list[dict[str, Any]] = []
    several = len(wanted) > 1 or len(current) > 1

    def add(code: str, program: dict[str, Any], detail: str, text: str, *, pid: int | None = None, language: str | None = None,
            before: str | None = None, after: str | None = None) -> None:
        number = program["number"]
        out.append({"key": f"{code}:{number}:{detail}", "code": code, "program": number, "pid": pid, "language": language,
                    "expected": before, "actual": after,
                    "text": (f"Program {number}: {text[0].lower()}{text[1:]}" if several else text)})

    if len(wanted) == 1 and len(current) == 1:           # a renumbered single program is still the same channel
        programs, gone, new = [(wanted[0], current[0])], [], []
    else:
        programs, gone, new = _pair(wanted, current, (lambda a, b: a["number"] == b["number"],))
    for program in gone:
        add("program_missing", program, "", "The program is missing.")
    for program in new:
        add("program_added", program, "", "A new program appeared.")
    for want, have in programs:
        pairs, missing, added = _pair(want["video"], have["video"], (lambda a, b: a["pid"] == b["pid"], lambda a, b: True))
        for a, b in pairs:
            if not _same_codec(a, b):
                add("video_codec", want, f"{a['pid']}:{a['codec']}>{b['codec']}", f"The picture format changed from {a['codec']} "
                    f"to {b['codec']}.", pid=b["pid"], before=a["codec"], after=b["codec"])
            if _size(a) and _size(b) and _size(a) != _size(b):
                add("video_resolution", want, f"{a['pid']}:{_size(a)}>{_size(b)}",
                    f"The picture size changed from {_size(a)} to {_size(b)}.", pid=b["pid"], before=_size(a), after=_size(b))
        for a in missing:
            add("video_missing", want, str(a["pid"]), "The picture is missing.", pid=a["pid"], before=_picture(a))
        for b in added:
            add("video_added", want, str(b["pid"]), "A picture appeared that was not expected.", pid=b["pid"], after=_picture(b))

        spoken = lambda a, b: a["language"] == b["language"]
        pairs, missing, added = _pair(want["audio"], have["audio"], (
            lambda a, b: spoken(a, b) and _same_codec(a, b) and a["pid"] == b["pid"],
            lambda a, b: spoken(a, b) and _same_codec(a, b),
            lambda a, b: spoken(a, b) and a["pid"] == b["pid"],
            spoken,
            lambda a, b: a["pid"] == b["pid"] and _same_codec(a, b)))     # the same track with another language tag
        for a, b in pairs:
            if not spoken(a, b):
                add("audio_language", want, f"{a['pid']}:{a['language']}>{b['language']}",
                    f"The sound language changed from {language_name(a['language'])} to {language_name(b['language'])}.",
                    pid=b["pid"], language=a["language"], before=language_name(a["language"]), after=language_name(b["language"]))
            elif not _same_codec(a, b):
                add("audio_codec", want, f"{a['pid']}:{a['codec']}>{b['codec']}",
                    f"The sound format ({language_name(a['language'])}) changed from {a['codec']} to {b['codec']}.",
                    pid=b["pid"], language=a["language"], before=a["codec"], after=b["codec"])
        for a in missing:
            add("audio_missing", want, f"{a['language']}:{a['pid']}", f"A sound track is missing: {_sound(a)}.", pid=a["pid"],
                language=a["language"], before=_sound(a))
        for b in added:
            add("audio_added", want, f"{b['language']}:{b['pid']}", f"A new sound track appeared: {_sound(b)}.", pid=b["pid"],
                language=b["language"], after=_sound(b))

        for field, gone_text, new_text in (("captions", "Captions are missing.", "Captions appeared."),
                                           ("scte35", "The advertisement markers (SCTE-35) are missing.",
                                            "Advertisement markers (SCTE-35) appeared.")):
            if want[field] is not None and have[field] is not None and want[field] != have[field]:
                add(f"{field}_{'missing' if want[field] else 'added'}", want, "", gone_text if want[field] else new_text)
    return out


# -------------------------------------------------------------------------------------------------------------- routes
def serve(handler: Any, store: Any, method: str, path: str) -> bool:
    """Answer .../{id}/expected through `handler` over a channel-settings `store`; False when `path` is not ours."""
    from . import channel_settings as cs           # it imports this module to validate `expected`

    if not (path.startswith(cs.PREFIX) and path.endswith(SUFFIX)) or method not in ("POST", "DELETE"):
        return False
    channel = unquote(path[len(cs.PREFIX):-len(SUFFIX)])
    try:
        length = int(handler.headers.get("Content-Length", "0"))
        if not 0 <= length <= MAX_REQUEST:
            handler.close_connection = True
            raise ValueError("request body too large")
        raw = handler.rfile.read(length)           # read first: the connection stays usable after a refusal
        document = None
        if method == "POST":
            # a form on another web site cannot send this type without asking first
            if handler.headers.get_content_type() != "application/json":
                raise ValueError("send the state as application/json")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                raise ValueError("the request is not JSON") from None
            document = snapshot(body.get("service_info") if isinstance(body, dict) else None)
        for attempt in range(3):                   # one click: another save in between is not the user's concern
            revision, _ = store.get(channel)
            try:
                revision, settings = store.put(channel, revision, {"expected": document})
                break
            except cs.Conflict:
                if attempt == 2:
                    raise
        handler._json({"id": channel, "revision": revision, "settings": settings})
    except cs.UnknownChannel:
        handler._json({"error": "unknown input"}, 404)
    except cs.Conflict as exc:
        handler._json({"error": str(exc), "revision": exc.revision, "settings": exc.settings}, 409)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    from . import channel_settings as cs

    if not path.endswith(SUFFIX):
        return False
    return serve(handler, cs.SqliteSettings(handler.manager), method, path)
