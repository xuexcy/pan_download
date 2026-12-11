from __future__ import annotations

import base64
import io
import re

try:
    import segno  # type: ignore
except Exception:  # pragma: no cover
    segno = None  # type: ignore

_SVG_ROOT_RE = re.compile(r"<svg\b[^>]*>", re.IGNORECASE)


def _with_viewbox(svg: str) -> str:
    match = _SVG_ROOT_RE.search(svg)
    if not match:
        return svg
    root = match.group(0)
    if "viewbox" in root.lower():
        return svg
    width = re.search(r'\bwidth="([\d.]+)"', root)
    height = re.search(r'\bheight="([\d.]+)"', root)
    if not width or not height:
        return svg
    attrs = re.sub(r'\s(?:width|height)="[^"]*"', "", root)
    attrs = attrs[:-1].rstrip().rstrip("/").rstrip()
    return svg[: match.start()] + f'{attrs} viewBox="0 0 {width.group(1)} {height.group(1)}">' + svg[match.end() :]


def render_svg(content: str, scale: int = 5) -> str:
    if segno is None:  # pragma: no cover
        return ""
    qr = segno.make(content, error="m")
    return _with_viewbox(qr.svg_inline(scale=scale, border=2, dark="#0f1412", light="#ffffff"))


def render_standalone_svg(content: str, scale: int = 5) -> str:
    if segno is None:  # pragma: no cover
        return ""
    buffer = io.BytesIO()
    segno.make(content, error="m").save(
        buffer, kind="svg", scale=scale, border=2, dark="#0f1412", light="#ffffff"
    )
    return buffer.getvalue().decode("utf-8")


def data_uri(content: str, scale: int = 5) -> str:
    svg = render_standalone_svg(content, scale=scale)
    if not svg:
        return ""
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
