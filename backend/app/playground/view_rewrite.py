"""Spec 023: container pages are made to work below the view's path (plan "Pages": Paths).

Applications expect to live at "/". Root-relative addresses in HTML and CSS get the view's
prefix, and view_inject.js, which does the same for addresses made by scripts, goes in as the
first script. This is convenience, not protection: isolation is view_headers.py.

Bodies are handled as Latin-1 text (one character per byte), so every byte not deliberately
changed survives whatever the charset is; hence ASCII-only patterns. UTF-16 is decoded.
Everything here is linear in the body's size, since container pages are hostile input.
"""

import html
import re
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from urllib.parse import urlsplit

INJECT_JS = (Path(__file__).parent / "view_inject.js").read_text(encoding="utf-8")
MAX_REWRITE_BYTES = 5 * 1024 * 1024

_URL_ATTRIBUTES = {"href", "src", "action", "poster"}
# Elements whose content the parser takes as text.
_RAW_TEXT = {
    name: re.compile(rf"</{name}(?=[\s/>])", re.ASCII | re.IGNORECASE)
    for name in (
        "script style textarea title xmp iframe noembed noframes noscript plaintext"
    ).split()
}

_PREFIX = re.compile(r"(?:/[A-Za-z0-9._~%-]+)+")
_COMMENT = re.compile(r"<!--(?:-?>|.*?(?:--!?>|\Z))", re.DOTALL)
_OTHER_MARKUP = re.compile(r"<(?:[!?/][^>]*)(?:>|\Z)")  # doctype, end tag, bogus comment
_TAG_NAME = re.compile(r"<([A-Za-z][^\s/>]*)", re.ASCII)
_TAG_END = re.compile(r"[\s/]*+>", re.ASCII)
_ATTRIBUTE = re.compile(
    r"""[\s/]*+([^\s/>][^\s/>=]*+)(?:\s*+=\s*+("[^"]*+"|'[^']*+'|[^\s>"'][^\s>]*+))?+""",
    re.ASCII,
)
_BAD_VALUE = re.compile(r"""\s*+=\s*+["']""", re.ASCII)  # the closing quote is missing
_EDGE = re.compile(r"[\x00-\x20]*+")
_SRCSET_ITEM = re.compile(r"([\s,]*+)(\S++)", re.ASCII)
_STYLE_URL = re.compile(
    r"""(?<![\w-])url\(\s*+(?:["']|&quot;|&apos;|&\#0*+3[49];|&\#[xX]0*+2[27];)?+\s*+""",
    re.ASCII | re.IGNORECASE,
)
_CSS_TOKEN = re.compile(
    r"""/\*.*?(?:\*/|\Z)
    |"(?:\\.|[^"\\\n])*+|'(?:\\.|[^'\\\n])*+
    |(?<![\w-])(?P<url>url\(\s*+)(?P<rest>"(?:\\.|[^"\\\n])*+|'(?:\\.|[^'\\\n])*+|(?:\\.|[^)\\])*+)
    """,
    re.ASCII | re.IGNORECASE | re.DOTALL | re.VERBOSE,
)
# A string's closing quote is left for the next match, which must not open a new string.
_CSS_CLOSE = re.compile(r"[\"']")

_BOM = ("﻿", "ï»¿")  # the second is the UTF-8 one as Latin-1
_SPACE = re.compile(r"\s*+", re.ASCII)
_META_CHARSET = re.compile(
    r"""<meta\s[^>]*?charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.ASCII | re.IGNORECASE
)
_META_REACH = 1024  # bytes in which browsers look for the charset


def rewrite_body(
    body: bytes, content_type: str | None, prefix: str, *, inject: bool = True
) -> bytes:
    """HTML or CSS rewritten for the view at `prefix`; other types, or over 5 MB, unchanged.

    `inject=False` leaves the script out, for HTML a page fetches rather than shows.
    """
    header = Message()
    header["Content-Type"] = content_type or "application/octet-stream"
    charset = (header.get_content_charset() or "").lower()
    match header.get_content_type():
        case "text/html":
            return rewrite_html(body, prefix, charset=charset, inject=inject)
        case "text/css":
            return rewrite_css(body, prefix, charset=charset)
    return body


def rewrite_html(body: bytes, prefix: str, *, charset: str = "", inject: bool = True) -> bytes:
    path = _path(prefix)
    return _as_text(body, charset, lambda text: _html(text, path, inject))


def rewrite_css(body: bytes, prefix: str, *, charset: str = "") -> bytes:
    path = _path(prefix)
    return _as_text(body, charset, lambda text: _css(text, path))


def _path(prefix: str) -> str:
    """The prefix's path without the end slash; `prefix` may be the full address."""
    path = urlsplit(prefix).path.rstrip("/")
    if not _PREFIX.fullmatch(path) or '"' in prefix:
        raise ValueError("not a view prefix")
    return path


def _as_text(body: bytes, charset: str, change: Callable[[str], str]) -> bytes:
    if not body or len(body) > MAX_REWRITE_BYTES:
        return body
    if body.startswith(b"\xff\xfe"):
        encoding = "utf-16-le"
    elif body.startswith(b"\xfe\xff"):
        encoding = "utf-16-be"
    elif charset in ("utf-16", "utf-16le", "utf-16-le"):
        encoding = "utf-16-le"
    elif charset in ("utf-16be", "utf-16-be"):
        encoding = "utf-16-be"
    else:
        encoding = "latin-1"
    try:
        text = body.decode(encoding)
    except UnicodeDecodeError:
        return body
    return change(text).encode(encoding)


# ---- Addresses --------------------------------------------------------------------------


def _is_own(url: str, path: str) -> bool:
    return url.startswith(path) and url[len(path) : len(path) + 1] in ("", "/", "?", "#")


def _needs_prefix(url: str, path: str) -> bool:
    """Root-relative (one slash only; browsers read a backslash as one too), not yet ours."""
    return url[:1] == "/" and url[1:2] not in ("/", "\\") and not _is_own(url, path)


def _url_value(value: str, path: str) -> str:
    at = _EDGE.match(value).end()
    if value[at : at + 1] not in ("/", "&"):
        return value
    # Browsers drop tabs and line ends, and decode references (`&#x2F;`), before resolving.
    url = html.unescape(value[at:]).translate({9: None, 10: None, 13: None})
    return value[:at] + path + value[at:] if _needs_prefix(url, path) else value


def _srcset(value: str, path: str) -> str:
    out: list[str] = []
    at = 0
    while item := _SRCSET_ITEM.match(value, at):
        url = item[2].rstrip(",")
        out += [item[1], _url_value(url, path), item[2][len(url) :]]
        at = item.end()
        if url == item[2]:  # no comma yet: descriptors follow
            comma = value.find(",", at)
            end = len(value) if comma < 0 else comma
            out.append(value[at:end])
            at = end
    return "".join([*out, value[at:]])


def _style_value(value: str, path: str) -> str:
    out: list[str] = []
    done = 0
    for found in _STYLE_URL.finditer(value):
        if _needs_prefix(value[found.end() : found.end() + len(path) + 2], path):
            out += [value[done : found.end()], path]
            done = found.end()
    return "".join([*out, value[done:]])


def _css(text: str, path: str) -> str:
    out: list[str] = []
    at = 0
    while token := _CSS_TOKEN.search(text, at):
        out.append(text[at : token.start()])
        rest = token["rest"]
        if rest is None:
            out.append(token[0])
        else:
            quote = rest[:1] if rest[:1] in ("'", '"') else ""
            url = rest[len(quote) :]
            space = _SPACE.match(url).end()
            out += [token["url"], quote, url[:space]]
            if _needs_prefix(url[space:], path):
                out.append(path)
            out.append(url[space:])
        at = token.end()
        if token[0][:1] != "/" and _CSS_CLOSE.match(text, at):
            out.append(text[at])
            at += 1
    return "".join([*out, text[at:]])


# ---- HTML -------------------------------------------------------------------------------


def _html(text: str, path: str, inject: bool) -> str:
    at = next((len(bom) for bom in _BOM if text.startswith(bom)), 0)
    out = [text[:at]]
    insert_index = len(out)  # where the script goes: here, after the doctype or in <head>
    head_open = True  # only a doctype, comments and <html> so far
    doctype_open = True

    while (lt := text.find("<", at)) >= 0:
        if text[at:lt].strip(" \t\r\n\f"):
            head_open = False
        out.append(text[at:lt])
        comment = _COMMENT.match(text, lt)
        if comment or (other := _OTHER_MARKUP.match(text, lt)):
            end = (comment or other).end()
            if not comment and head_open:
                if doctype_open and text[lt : lt + 9].lower() == "<!doctype":
                    doctype_open = False
                    out.append(text[lt:end])
                    insert_index, at = len(out), end
                    continue
                head_open = text[lt + 1] in "!?"
            out.append(text[lt:end])
            at = end
            continue
        tag = _TAG_NAME.match(text, lt)
        if not tag:
            out.append("<")
            head_open, at = False, lt + 1
            continue
        name = tag[1].lower()
        parts, end = _attributes(text, tag.end(), path)
        if end < 0:  # the tag never ends: browsers drop it
            at = lt
            break
        out += [tag[0], *parts]
        at = end
        if head_open:
            doctype_open = False
            if name == "head":
                insert_index = len(out)
            head_open = name == "html"
        raw = _RAW_TEXT.get(name)
        if raw:
            close = raw.search(text, at) if name != "plaintext" else None
            stop = close.start() if close else len(text)
            content = text[at:stop]
            out.append(_css(content, path) if name == "style" else content)
            at = stop
    out.append(text[at:])
    if inject:
        out.insert(insert_index, _injection(text, path))
    return "".join(out)


def _attributes(text: str, at: int, path: str) -> tuple[list[str], int]:
    """The tag's rewritten rest and where it ends, or -1 when it never does."""
    out: list[str] = []
    while True:
        if end := _TAG_END.match(text, at):
            return [*out, end[0]], end.end()
        attribute = _ATTRIBUTE.match(text, at)
        if not attribute:
            return out, -1
        raw = attribute[2]
        if raw is None:
            if _BAD_VALUE.match(text, attribute.end()):
                return out, -1
            out.append(attribute[0])
        else:
            quote = raw[0] if raw[0] in "\"'" else ""
            value = raw[1:-1] if quote else raw
            out += [
                text[at : attribute.start(2)],
                quote,
                _value(attribute[1].lower(), value, path),
                quote,
            ]
        at = attribute.end()


def _value(name: str, value: str, path: str) -> str:
    if name in _URL_ATTRIBUTES:
        return _url_value(value, path)
    if name == "srcset":
        return _srcset(value, path)
    if name == "style":
        return _style_value(value, path)
    return value


def _injection(text: str, path: str) -> str:
    """The script; before it a copy of the page's charset, which it would push out of reach."""
    charset = _META_CHARSET.search(text[:_META_REACH])
    meta = f'<meta charset="{charset[1]}">' if charset else ""
    return f'{meta}<script>window.__PLAYGROUND_VIEW = "{path}";\n{INJECT_JS}</script>'
