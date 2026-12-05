"""Canvas — a SITE served from a book.

A canvas site is a book whose content IS the website: a `site_manifest` singleton (title, nav
order, footer) + HTML pages under `/pages/<slug>.html` (filed like any content — the generic
ingress, ops tools, or the canvas skill). The SERVER is deliberately the media-server shape: a
stateless process over a rebuildable projection — cold start loads the book from its anchored
root, renders on demand, caches nothing durable. Kill it, lose nothing; scale-to-zero is free.
Publishing it to a subdomain is the `publish_application` request (the custodian's Cloudflare
maps `<name>.<domain>` → the Cloud Run URL); its secrets ride `content.secrets`.

Rendering is deterministic + dependency-free: pages are stored HTML fragments (the body), wrapped
in one layout with the manifest's nav. Anything fancier (markdown, templates, a custom container)
is a different IMAGE over the same book — the template sub-store's job, later.
"""
from __future__ import annotations

import html as _html
import json
import re
from typing import Any, Optional
from urllib.parse import quote
from uuid import UUID, uuid5

from .book_local_types import book_local_resolver, define_local_type, local_type_path
from .inspect import read_record
from .navigate import NotInTree
from .schema import validate_yobj_strict

MANIFEST_PATH = "/site/manifest.yobj"
PAGES_PREFIX = "/pages/"
SITE_MANIFEST_YTYPE = "/ytypes/site_manifest/"
_UUID_NS = UUID("6f2e8a19-4c57-4b30-9d1e-82ab5c7f30d4")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

_SITE_MANIFEST_TYPE_DOC = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "site_manifest", "label": "Site Manifest",
    "description": "Book-local: a canvas site's manifest — title, nav order, footer. The book IS "
                   "the website; the server is a disposable renderer over it.",
    "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "schema": {"type": "object",
               "properties": {"title": {"type": "string"},
                              "nav": {"type": "array"},         # ordered page slugs
                              "footer": {"type": "string"}},
               "required": ["title", "nav"]},
}


def _file_yobj(book: Any, path: str, yobj: dict, *, key: bytes, signer: Any) -> str:
    validate_yobj_strict(yobj, load=book_local_resolver(book, key=key))
    return book.file(path, json.dumps(yobj).encode("utf-8"), key=key, signer=signer, ytype=yobj["ytype"])


def start_site(book: Any, *, title: str, footer: Optional[str] = None, key: bytes, signer: Any) -> dict:
    """Start a canvas site on `book`: define the book-local type + file the manifest (empty nav —
    pages add themselves). Refuses a book that already has a site."""
    try:
        read_record(book, MANIFEST_PATH, key=key)
        raise ValueError("book already has a site (manifest present)")
    except NotInTree:
        pass
    try:
        book.resolve(local_type_path("site_manifest"))
    except NotInTree:
        define_local_type(book, _SITE_MANIFEST_TYPE_DOC, key=key, signer=signer)
    manifest = _manifest_yobj(book, title=title, nav=[], footer=footer)
    _file_yobj(book, MANIFEST_PATH, manifest, key=key, signer=signer)
    return manifest


def _manifest_yobj(book: Any, *, title: str, nav: list, footer: Optional[str]) -> dict:
    return {
        "ytype": SITE_MANIFEST_YTYPE, "ytype_label": "Site Manifest",
        "name": "site-manifest", "label": title, "description": f"canvas site: {title}",
        "uuid": str(uuid5(_UUID_NS, f"site_manifest:{getattr(book, 'book_uuid', 'book')}")),
        "graph": [], "title": title, "nav": nav,
        **({"footer": footer} if footer else {}),
    }


def put_page(book: Any, slug: str, body_html: str, *, title: Optional[str] = None,
             key: bytes, signer: Any, position: Optional[int] = None, nav: bool = True) -> str:
    """File (or update) a page and keep the manifest's nav current. A NEW slug in the top nav
    appends (or inserts at `position`); an existing slug just gets new content. Pass `nav=False`
    for a page that should EXIST + render but stay OUT of the top nav (e.g. a card page reachable
    only from its section listing) — it never clutters the header, and re-filing it never
    resurrects it into the nav. The page is stored as the BODY fragment; the renderer wraps it.
    Returns the page's book path."""
    if not _SLUG_RE.match(slug):
        raise ValueError(f"slug {slug!r} must match {_SLUG_RE.pattern}")
    manifest = read_manifest(book, key=key)
    path = f"{PAGES_PREFIX}{slug}.html"
    book.file(path, body_html.encode("utf-8"), key=key, signer=signer,
              ytype="/ytypes/document/")
    nav_list = list(manifest.get("nav") or [])
    entry = {"slug": slug, "title": title or slug.replace("-", " ").title()}
    existing = next((i for i, e in enumerate(nav_list) if e.get("slug") == slug), None)
    if existing is not None:
        if nav:
            nav_list[existing] = {**nav_list[existing], **({"title": title} if title else {})}
        else:
            nav_list.pop(existing)              # nav=False on an existing entry demotes it out of the nav
    elif nav and position is not None:
        nav_list.insert(position, entry)
    elif nav:
        nav_list.append(entry)
    updated = _manifest_yobj(book, title=manifest["title"], nav=nav_list, footer=manifest.get("footer"))
    _file_yobj(book, MANIFEST_PATH, updated, key=key, signer=signer)
    return path


def read_manifest(book: Any, *, key: bytes) -> dict:
    try:
        return read_record(book, MANIFEST_PATH, key=key)
    except NotInTree:
        raise ValueError("book has no site; call start_site first") from None


def read_page(book: Any, slug: str, *, key: bytes) -> str:
    return book.retrieve(f"{PAGES_PREFIX}{slug}.html", key=key).decode("utf-8")


# --- rendering (pure; deterministic; no deps) ---------------------------------------------------


# The default theme — self-contained (no external fonts/CDN, so it works offline in a Cloud Run
# container and honours the no-network ethos), light + dark via prefers-color-scheme. A future
# template store can override this; v1 ships one clean, readable theme.
_THEME_CSS = """
:root{--bg:#fbfbfa;--fg:#1a1a1a;--muted:#6b6b6b;--rule:#e6e4df;--accent:#3a5a40;--card:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#161615;--fg:#e9e8e4;--muted:#9a9890;
 --rule:#2c2c2a;--accent:#8bbf9f;--card:#1e1e1c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
 font:17px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif;
 -webkit-font-smoothing:antialiased}
header{position:sticky;top:0;background:color-mix(in srgb,var(--bg) 88%,transparent);
 backdrop-filter:saturate(140%) blur(8px);border-bottom:1px solid var(--rule);z-index:5}
header .wrap{max-width:52rem;margin:0 auto;padding:.7rem 1.2rem;
 display:flex;flex-wrap:wrap;align-items:baseline;gap:.4rem 1.1rem}
header h1{font-size:1.15rem;margin:0;letter-spacing:-.01em;white-space:nowrap}
header h1 a{color:var(--fg);text-decoration:none}
nav{display:flex;flex-wrap:wrap;gap:.2rem 1rem}
nav a{color:var(--muted);text-decoration:none;font-size:.95rem;padding:.15rem 0;
 border-bottom:2px solid transparent}
nav a:hover{color:var(--fg)}
nav a.active{color:var(--fg);border-bottom-color:var(--accent)}
main{max-width:52rem;margin:0 auto;padding:2rem 1.2rem 4rem}
main h2{font-size:1.9rem;line-height:1.2;letter-spacing:-.02em;margin:.2em 0 .6em}
main h3{font-size:1.15rem;margin:2rem 0 .4rem;color:var(--accent)}
main section{margin:1.5rem 0}
main p{margin:.6rem 0}
main a{color:var(--accent);text-decoration:none;border-bottom:1px solid color-mix(in srgb,var(--accent) 35%,transparent)}
main a:hover{border-bottom-color:var(--accent)}
main ul{padding-left:1.2rem}main li{margin:.35rem 0}
code{background:var(--card);border:1px solid var(--rule);border-radius:5px;
 padding:.12rem .4rem;font-size:.9em;font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
small{color:var(--muted)}
footer{max-width:52rem;margin:0 auto;padding:1.5rem 1.2rem 3rem;color:var(--muted);
 font-size:.9rem;border-top:1px solid var(--rule)}
"""


def _nav_href(slug: str) -> str:
    # URL-encode the slug segment: it is nav CHROME (the design escapes chrome, trusts only the
    # BODY), and a manifest filed OUTSIDE put_page (the generic ingress) is not _SLUG_RE-checked —
    # so an unconstrained slug must not break out of the href attribute (quote() → pure ASCII,
    # no <>"& survive, attribute-safe).
    return "/" if slug == "home" else f"/pages/{quote(slug, safe='')}"


def _nav_link(entry: dict, active: Optional[str]) -> str:
    # The active-entry `class` attribute is built OUTSIDE the f-string on purpose: a backslash inside an
    # f-string expression part is PEP-701 syntax (3.12+), and this repo's floor is 3.11 (ops/setup.sh; four
    # service images are python:3.11-slim, and the index service imports this module for the site engine).
    cls = ' class="active"' if entry["slug"] == active else ""
    return (f'<a href="{_nav_href(entry["slug"])}"{cls}>'
            f'{_html.escape(entry.get("title") or entry["slug"])}</a>')


def render_layout(manifest: dict, *, active: Optional[str], body_html: str) -> str:
    """The one layout: a themed shell — title + nav (manifest order) + the page body + footer.
    Titles/footer/nav labels AND hrefs are escaped/encoded; only the BODY is trusted site content
    (the author's own HTML). The home entry links to `/` (not `/pages/home`)."""
    title = _html.escape(manifest.get("title") or "site")
    nav_items = "".join(_nav_link(e, active) for e in (manifest.get("nav") or []))
    footer = _html.escape(manifest.get("footer") or "")
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            f"<title>{title}</title><style>{_THEME_CSS}</style></head><body>"
            f"<header><div class=\"wrap\"><h1><a href=\"/\">{title}</a></h1>"
            f"<nav>{nav_items}</nav></div></header>"
            f"<main>{body_html}</main>"
            f"<footer>{footer}</footer></body></html>")


def render_page(book: Any, slug: str, *, key: bytes) -> str:
    manifest = read_manifest(book, key=key)
    return render_layout(manifest, active=slug, body_html=read_page(book, slug, key=key))


def render_index(book: Any, *, key: bytes) -> str:
    """The site's front page: the page whose slug is `home` when one exists (the populated site),
    else the nav as a list (the bare default)."""
    manifest = read_manifest(book, key=key)
    if any(e.get("slug") == "home" for e in (manifest.get("nav") or [])):
        return render_layout(manifest, active="home", body_html=read_page(book, "home", key=key))
    items = "".join(f'<li><a href="{_nav_href(e["slug"])}">{_html.escape(e.get("title") or e["slug"])}</a></li>'
                    for e in (manifest.get("nav") or []))
    return render_layout(manifest, active=None, body_html=f"<ul>{items}</ul>")
