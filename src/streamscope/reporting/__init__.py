"""Report generation shared by the PQ report builder (cycle 20) and live-stream reports (cycle 22).

`reporting.render` is the format layer (HTML, inline SVG charts, CSV, XLSX, optional PDF). Report-specific data models
(`compute`, `periods`, `schedule`, PQ `build_model`) live next to it and never format output themselves.
"""
