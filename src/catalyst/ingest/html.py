"""Conversion HTML -> texte, sans dépendance externe."""

from __future__ import annotations

from html.parser import HTMLParser

from catalyst.textutil import normalize_ws

_SKIP = {"script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg", "button", "select"}
_CAPTURE = {"p", "li", "h1", "h2", "h3", "h4", "td", "th", "pre", "blockquote"}


class _TextExtractor(HTMLParser):
    def __init__(self, paragraphs_only: bool):
        super().__init__(convert_charrefs=True)
        self.paragraphs_only = paragraphs_only
        self.skip_depth = 0
        self.capture_depth = 0
        self.blocks: list[str] = []
        self.current: list[str] = []

    def _flush(self) -> None:
        text = normalize_ws("".join(self.current))
        if text:
            self.blocks.append(text)
        self.current = []

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in _SKIP:
            self.skip_depth += 1
        elif tag in _CAPTURE:
            if self.capture_depth == 0:
                self._flush()
            self.capture_depth += 1
        elif tag == "br":
            self.current.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP:
            self.skip_depth = max(0, self.skip_depth - 1)
        elif tag in _CAPTURE and self.capture_depth:
            self.capture_depth -= 1
            if self.capture_depth == 0:
                self._flush()

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.paragraphs_only and not self.capture_depth:
            return
        self.current.append(data)

    def text(self) -> str:
        self._flush()
        return "\n".join(self.blocks)


def html_to_text(html: str, paragraphs_only: bool = False) -> str:
    """`paragraphs_only=True` : ne garde que <p>, <li>, <h*>, <td> (corps d'un communiqué)."""
    if not html:
        return ""
    if "<" not in html:
        return normalize_ws(html)
    parser = _TextExtractor(paragraphs_only)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # HTML très cassé : on garde ce qui a été lu
        pass
    return parser.text()
