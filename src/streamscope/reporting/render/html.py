"""Tiny escaping HTML builder and the report components (title block, KPI tiles, tables, sections, figures, notes).

Everything that is not a `Markup` instance is escaped, so user text (report names, input names, notes, metadata) can be
passed straight in. Only this module, `svg` and trusted constants create `Markup`.
"""
from __future__ import annotations

import base64
import datetime as _dt
import html as _html
import re
from typing import Any, Iterable, Sequence

from . import theme
from .model import Cell, Column, Table, clean_text, format_value, iso_local, raw

VOID = frozenset({"br", "hr", "img", "meta", "link", "col", "wbr", "input", "source"})
_TAG = re.compile(r"^[a-z][a-z0-9-]*$")
_ATTR = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:.-]*$")
_URL_ATTRS = frozenset({"href", "src", "xlink:href", "action", "formaction", "poster"})
_SAFE_URL = re.compile(r"^(https?:|mailto:|#|data:image/(png|jpeg|gif|webp);base64,)", re.I)


class Markup(str):
    """A string that is already safe HTML. Concatenation with plain str does not keep the mark: use `join`."""

    __slots__ = ()

    def __html__(self) -> str:  # same protocol as markupsafe
        return self


def escape(value: Any) -> Markup:
    if isinstance(value, Markup):
        return value
    return Markup(_html.escape(clean_text("" if value is None else str(value)), quote=True))


def join(parts: Iterable[Any], sep: str = "") -> Markup:
    return Markup(escape(sep).join(_render_child(p) for p in parts))


def _render_child(child: Any) -> str:
    if child is None or child is False or child is True:
        return ""
    if isinstance(child, Markup):
        return child
    if isinstance(child, (list, tuple)) or (hasattr(child, "__iter__") and not isinstance(child, (str, bytes, dict))):
        return "".join(_render_child(c) for c in child)
    return escape(child)


def _attrs(attrs: dict[str, Any] | None) -> str:
    out = []
    for name, value in (attrs or {}).items():
        if name.endswith("_"):  # class_ -> class
            name = name[:-1]
        if not _ATTR.match(name) or name.lower().startswith("on"):
            raise ValueError(f"attribute not allowed: {name!r}")
        if value is None or value is False:
            continue
        if value is True:
            out.append(" " + name)
            continue
        text = str(value)
        if name.lower() in _URL_ATTRS and not _SAFE_URL.match(text.strip()):
            text = "#"  # javascript:, file:, vbscript: ... never reach the document
        out.append(f' {name}="{_html.escape(clean_text(text), quote=True)}"')
    return "".join(out)


def h(tag: str, attrs: dict[str, Any] | None = None, *children: Any) -> Markup:
    """h("td", {"class": "rp-num"}, "1,234") -> <td class="rp-num">1,234</td>. Children: str (escaped), Markup, numbers,
    None/bool (skipped), lists/generators (flattened)."""
    if not _TAG.match(tag) or tag in ("script", "style", "iframe", "object", "embed"):
        raise ValueError(f"tag not allowed: {tag!r}")
    if tag in VOID:
        return Markup(f"<{tag}{_attrs(attrs)}>")
    return Markup(f"<{tag}{_attrs(attrs)}>{_render_child(list(children))}</{tag}>")


def _cls(*names: str) -> str | None:
    joined = " ".join(n for n in names if n)
    return joined or None


# ---------------------------------------------------------------- components


def title_block(title: str, subtitle: str = "", meta: Sequence[tuple[str, Any]] = ()) -> Markup:
    """Report heading: h1 title, optional subtitle and a definition list of (label, value) pairs (period, zone, ...)."""
    items = [h("div", None, h("dt", None, k), h("dd", None, v)) for k, v in meta]
    return h("header", {"class": "rp-title"}, h("h1", None, title),
             h("p", {"class": "rp-sub"}, subtitle) if subtitle else None,
             h("dl", {"class": "rp-meta"}, items) if items else None)


def kpi_tiles(tiles: Iterable[dict[str, Any]]) -> Markup:
    """Tiles: {label, value, unit?, note?, status?: ok|warn|bad|unknown|neutral, column?: Column for formatting}.

    `value` is formatted with `column` when given (e.g. Column("a", "", "pct", 3)), else str(). A status adds a visible
    text label in the note line, so the state is not carried by colour alone."""
    out = []
    for tile in tiles:
        status = tile.get("status") or ""
        if status and status not in theme.STATUS:
            raise ValueError(f"unknown status {status!r}")
        column = tile.get("column")
        value = tile.get("value")
        shown = format_value(value, column) if isinstance(column, Column) else format_value(value, Column("v", ""))
        note = tile.get("note") or ""
        label = theme.STATUS_LABEL.get(status, "")
        if label:
            note = f"{label} · {note}" if note else label
        out.append(h("div", {"class": _cls("rp-tile", f"rp-st-{status}" if status else "")},
                     h("span", {"class": "rp-k"}, tile.get("label", "")),
                     h("span", {"class": "rp-v"}, shown,
                       h("span", {"class": "rp-u"}, tile["unit"]) if tile.get("unit") else None),
                     h("span", {"class": "rp-n"}, note) if note else None))
    return h("div", {"class": "rp-tiles"}, out)


def _cell(value: Any, column: Column, tz: Any) -> Markup:
    status = value.status if isinstance(value, Cell) else ""
    text = value.display if isinstance(value, Cell) and value.display is not None else format_value(value, column, tz)
    if status and status not in ("neutral",) and theme.STATUS_LABEL.get(status) and text in ("", "–"):
        text = theme.STATUS_LABEL[status]
    content: Any = text
    if column.kind == "datetime" and raw(value) not in (None, ""):
        try:
            content = h("time", {"datetime": iso_local(float(raw(value)), tz)}, text)
        except (TypeError, ValueError, OverflowError, OSError):
            content = text
    return h("td", {"class": _cls("rp-num" if column.numeric else "", f"rp-st-{status}" if status else "")}, content)


def table(tbl: Table, tz: str | _dt.tzinfo | None = None, max_rows: int | None = None,
          empty_text: str = "No data for this period.") -> Markup:
    """Render a model.Table. `max_rows` truncates the HTML/PDF view (CSV/XLSX keep every row) and says so in a note."""
    rows = tbl.materialised()
    shown = rows if max_rows is None else rows[:max_rows]
    head = h("thead", None, h("tr", None, [h("th", {"scope": "col", "class": "rp-num" if c.numeric else None}, c.heading)
                                            for c in tbl.columns]))
    if shown:
        body = h("tbody", None, [h("tr", None, [_cell(v, c, tz) for v, c in zip(row, tbl.columns)]) for row in shown])
    else:
        body = h("tbody", None, h("tr", None, h("td", {"class": "rp-empty", "colspan": len(tbl.columns)}, empty_text)))
    notes = [tbl.note] if tbl.note else []
    if max_rows is not None and len(rows) > max_rows:
        notes.append(f"Showing {max_rows:,} of {len(rows):,} rows; the CSV and XLSX files contain all rows.")
    return h("div", {"class": "rp-table-wrap"},
             h("table", {"class": "rp-table"}, h("caption", None, tbl.title) if tbl.title else None, head, body),
             [h("p", {"class": "rp-note"}, n) for n in notes])


def section(title: str, *children: Any, id: str | None = None, page_break: bool = False, level: int = 2) -> Markup:
    if level not in (2, 3):
        raise ValueError("level must be 2 or 3")
    return h("section", {"class": _cls("rp-section", "rp-break" if page_break else ""), "id": id},
             h(f"h{level}", None, title) if title else None, *children)


def paragraph(text: str) -> Markup:
    """Plain text; blank lines start new paragraphs, single newlines become <br>."""
    parts = [p for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    return join(h("p", None, Markup("<br>".join(escape(line) for line in p.split("\n")))) for p in parts)


def notes(items: Sequence[str], title: str = "Notes") -> Markup:
    """Caveat box (cycle 22 data_notes, PQ alignment warnings). Empty list renders nothing."""
    if not items:
        return Markup("")
    return h("aside", {"class": "rp-notes", "role": "note"}, h("strong", None, title),
             h("ul", None, [h("li", None, i) for i in items]))


def definitions(items: Sequence[tuple[str, str]], title: str = "Definitions") -> Markup:
    return section(title, h("dl", {"class": "rp-defs"}, [(h("dt", None, k), h("dd", None, v)) for k, v in items]))


def figure(svg: Markup, caption: str = "") -> Markup:
    """Wrap an svg.* chart. `svg` must come from the svg module (Markup); plain strings are rejected."""
    if not isinstance(svg, Markup):
        raise TypeError("figure() takes Markup from the svg module")
    return h("figure", {"class": "rp-figure"}, svg, h("figcaption", None, caption) if caption else None)


def image(data: bytes, mime: str = "image/jpeg", alt: str = "", width: int | None = None) -> Markup:
    """Inline image as a data: URI (PQ thumbnails). Only PNG/JPEG/GIF/WebP."""
    if mime not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
        raise ValueError("unsupported image type")
    uri = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
    return h("img", {"class": "rp-thumb", "src": uri, "alt": alt, "width": width})


def document(title: str, *body: Any, paper: str = "letter", orientation: str = "portrait", header_left: str | None = None,
             header_right: str = "", footer_left: str = "", lang: str = "en") -> str:
    """Full self-contained HTML document (inline CSS, no external resources). Same output feeds the browser, the
    browser-print fallback and WeasyPrint. Header/footer strings appear in PDF page margins (and in browsers that support
    @page margin boxes); `header_left` defaults to the title."""
    css = theme.stylesheet(paper, orientation, title if header_left is None else header_left, header_right, footer_left)
    if not re.match(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$", lang):
        lang = "en"
    return ("<!doctype html>\n"
            f'<html lang="{lang}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<meta name="color-scheme" content="light dark">'
            f"<title>{escape(title)}</title><style>{css}</style></head>"
            f'<body><main class="rp-doc">{_render_child(list(body))}</main></body></html>\n')
