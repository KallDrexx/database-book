#!/usr/bin/env python3
"""Build the EPUB and PDF editions of *Build Your Own SQL Database*.

Usage:
    python3 tools/build_ebook.py REVISION [--out-dir output] [--skip-pdf] [--skip-epub]

REVISION is a positive integer (the first edition is revision 1). It is printed on the
title page and stored in the metadata of both files.

The chapter order comes from the table of contents in book/README.md. Both editions get a
title page and a clickable table of contents ahead of the first chapter.

Third-party packages (Markdown, WeasyPrint, pypdf, pypdfium2) are installed on first run
into a private virtual environment, .ebook-venv/ at the repository root, and the script
re-runs itself there. WeasyPrint needs the system Pango library (present on most Linux
desktops; `brew install pango` on macOS).
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import html.entities
import os
import re
import subprocess
import sys
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parent.parent
BOOK = ROOT / "book"
VENV = ROOT / ".ebook-venv"
REQUIREMENTS = ["markdown>=3.5", "weasyprint>=62", "pypdf>=5", "pypdfium2>=4"]

# --------------------------------------------------------------------------------------
# Book metadata
# --------------------------------------------------------------------------------------

TITLE = "Build Your Own SQL Database"
SUBTITLE = "A Project-Driven Guide to Storage, Indexing, Query Processing, Durability, Replication, and Transactions"
AUTHOR = "Matthew Shapiro"
AUTHOR_FILE_AS = "Shapiro, Matthew"
PUBLISHER = "Matthew Shapiro"
LANGUAGE = "en"
SLUG = "build-your-own-sql-database"
# A stable identifier for the book across revisions, so reading systems treat a new
# revision as an update of the same book.
BOOK_UUID = uuid.uuid5(uuid.NAMESPACE_URL, "urn:book:build-your-own-sql-database")
DESCRIPTION = (
    "Over 28 chapters you build ByoDB, a working, persistent, indexed, replicated, "
    "transactional SQL database, in any programming language you like. The book explains "
    "the concepts (page layouts, buffer pools, B+trees, hash indexes, parsing, iterator "
    "execution, cost-based optimization, write-ahead logging, ARIES-style recovery, log "
    "shipping, two-phase locking, MVCC, and cursors), and you write the code. Every chapter "
    "ends with a milestone that a language-neutral test harness checks, and every chapter "
    "measures the cost of what it builds in page I/Os."
)
SUBJECTS = [
    "Databases",
    "Database design",
    "Database management systems",
    "SQL",
    "Storage engines",
    "Query processing",
    "Transaction processing",
    "Computer science",
]
KEYWORDS = SUBJECTS + ["B+tree", "write-ahead logging", "MVCC", "replication", "query optimization"]
BISAC = "COM021000"
BISAC_LABEL = "COMPUTERS / Databases / General"


def rights(year: int) -> str:
    return f"Copyright © {year} {AUTHOR}. All rights reserved."


# --------------------------------------------------------------------------------------
# Dependency bootstrap
# --------------------------------------------------------------------------------------


def ensure_dependencies() -> None:
    try:
        import markdown  # noqa: F401
        import pypdf  # noqa: F401
        import pypdfium2  # noqa: F401
        import weasyprint  # noqa: F401
        return
    except ImportError:
        pass
    venv_python = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if os.environ.get("BYO_EBOOK_BOOTSTRAPPED"):
        sys.exit(f"error: build dependencies are still missing in {VENV}; delete it and retry")
    if not venv_python.exists():
        print(f"Creating build environment in {VENV.relative_to(ROOT)}/ ...", file=sys.stderr)
        subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
    probe = "import markdown, pypdf, pypdfium2, weasyprint"
    if subprocess.run([str(venv_python), "-c", probe], capture_output=True).returncode != 0:
        print("Installing build dependencies ...", file=sys.stderr)
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *REQUIREMENTS],
            check=True,
        )
    os.environ["BYO_EBOOK_BOOTSTRAPPED"] = "1"
    os.execv(str(venv_python), [str(venv_python), *sys.argv])


# --------------------------------------------------------------------------------------
# Book structure
# --------------------------------------------------------------------------------------


@dataclass
class Doc:
    key: str  # e.g. "ch01", "appa"
    path: Path  # source Markdown
    toc_label: str  # label used in the table of contents
    title: str = ""  # first-level heading text (plain)
    title_html: str = ""  # first-level heading (inline HTML)
    body: str = ""  # XHTML body fragment, ids prefixed with the key
    headings: list[tuple[int, str, str]] = field(default_factory=list)  # (level, id, html)
    images: list[Path] = field(default_factory=list)


@dataclass
class Part:
    key: str  # "part1" ... "appendices"
    label: str  # "Part I"
    name: str  # "Foundations"
    docs: list[Doc] = field(default_factory=list)

    @property
    def full(self) -> str:
        return f"{self.label}: {self.name}" if self.name else self.label


def read_structure() -> list[Part]:
    """Parse the table of contents in book/README.md."""
    readme = (BOOK / "README.md").read_text(encoding="utf-8")
    toc = readme.split("## Table of contents", 1)[1]
    toc = re.split(r"\n## ", toc, maxsplit=1)[0]
    parts: list[Part] = []
    for line in toc.splitlines():
        if m := re.match(r"### (Part [IVXLC]+): (.+)", line):
            parts.append(Part(f"part{len(parts) + 1}", m[1], m[2].strip()))
        elif line.startswith("### Appendices"):
            parts.append(Part("appendices", "Appendices", ""))
        elif m := re.match(r"\s*(?:(\d+)\.|-)\s+\[(.+?)\]\((.+?\.md)\)", line):
            if not parts:
                raise SystemExit("error: README table of contents lists a chapter before any part")
            number, label, rel = m[1], m[2], m[3]
            if number:
                key = f"ch{int(number):02d}"
            else:
                letter = re.match(r"([A-Z])\.", label)
                key = f"app{letter[1].lower()}" if letter else f"doc{len(parts[-1].docs)}"
            parts[-1].docs.append(Doc(key, (BOOK / rel).resolve(), label))
    docs = [d for p in parts for d in p.docs]
    if not docs:
        raise SystemExit("error: no chapters found in the README table of contents")
    for d in docs:
        if not d.path.exists():
            raise SystemExit(f"error: {d.path} listed in README.md does not exist")
    return parts


# --------------------------------------------------------------------------------------
# Markdown -> XHTML
# --------------------------------------------------------------------------------------

XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}


def numeric_entities(text: str) -> str:
    """Replace HTML named entities, which XHTML without a DTD rejects, with numeric ones."""

    def repl(m: re.Match) -> str:
        name = m[1]
        if name in XML_ENTITIES:
            return m[0]
        cp = html.entities.name2codepoint.get(name)
        return f"&#{cp};" if cp else "&amp;" + name + ";"

    return re.sub(r"&([A-Za-z][A-Za-z0-9]*);", repl, text)


def strip_tags(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def slugify(value: str, separator: str) -> str:
    value = strip_tags(value).lower()
    value = re.sub(r"[^\w\s-]", "", value)
    return re.sub(r"[\s]+", separator, value).strip(separator) or "section"


def convert_docs(parts: list[Part]) -> None:
    import markdown

    docs = [d for p in parts for d in p.docs]
    by_path = {d.path: d for d in docs}
    for doc in docs:
        md = markdown.Markdown(
            extensions=["extra", "sane_lists", "toc"],
            extension_configs={"toc": {"slugify": slugify, "permalink": False}},
            output_format="xhtml",
        )
        body = md.convert(doc.path.read_text(encoding="utf-8"))
        body = numeric_entities(body)
        k = doc.key

        # Prefix every id and in-document fragment so ids stay unique in the one-file PDF.
        body = re.sub(r'\bid="([^"]+)"', lambda m: f'id="{k}-{m[1]}"', body)
        body = re.sub(r'\bhref="#([^"]+)"', lambda m: f'href="#{k}-{m[1]}"', body)

        # Links to other chapters become intra-book links (marked with a placeholder that
        # each output format resolves); links to anything else outside the book are unwrapped.
        def fix_link(m: re.Match) -> str:
            href = m[1]
            if re.match(r"[a-z]+:", href) or href.startswith("#"):
                return m[0]
            target, _, frag = href.partition("#")
            dest = by_path.get((doc.path.parent / target).resolve())
            if dest is None:
                return '<a data-unlinked="' + html.escape(href) + '">'
            ref = f"{dest.key}-{frag}" if frag else dest.key
            return f'<a href="@@DOC:{dest.key}#{ref}@@"'

        body = re.sub(r'<a href="([^"]+)"', fix_link, body)
        body = re.sub(r'<a data-unlinked="[^"]*">(.*?)</a>', r"\1", body, flags=re.S)

        # Images: collect, and turn "image paragraph + italic 'Figure' paragraph" into a figure.
        def fix_img(m: re.Match) -> str:
            src = m[1]
            p = (doc.path.parent / src).resolve()
            if not p.exists():
                raise SystemExit(f"error: {doc.path.relative_to(ROOT)} references missing image {src}")
            doc.images.append(p)
            return f'src="@@IMG:{p.name}@@"'

        body = re.sub(r'src="([^"]+)"', fix_img, body)
        body = re.sub(
            r"<p>(<img [^>]*/>)</p>\s*<p><em>((?:Figure|Table)\b.*?)</em></p>",
            r'<figure>\1<figcaption>\2</figcaption></figure>',
            body,
            flags=re.S,
        )
        body = re.sub(r"<p>(<img [^>]*/>)</p>", r"<figure>\1</figure>", body)

        # First h1 is the document title.
        h1 = re.search(r"<h1[^>]*>(.*?)</h1>", body, flags=re.S)
        if not h1:
            raise SystemExit(f"error: {doc.path.relative_to(ROOT)} has no level-1 heading")
        doc.title_html = h1[1]
        doc.title = strip_tags(h1[1])
        body = body.replace(h1[0], f'<h1 id="{k}" class="doc-title">{h1[1]}</h1>', 1)
        doc.headings = [
            (int(lvl), hid, inner)
            for lvl, hid, inner in re.findall(r'<h([2-3]) id="([^"]+)">(.*?)</h\1>', body, flags=re.S)
        ]
        doc.body = body
        try:
            ElementTree.fromstring(f"<div>{body}</div>")
        except ElementTree.ParseError as e:
            raise SystemExit(f"error: {doc.path.relative_to(ROOT)} does not convert to valid XHTML: {e}")


def resolve_placeholders(body: str, doc_href, img_href) -> str:
    body = re.sub(r"@@DOC:([^#]+)#([^@]+)@@", lambda m: doc_href(m[1], m[2]), body)
    return re.sub(r"@@IMG:([^@]+)@@", lambda m: img_href(m[1]), body)


# --------------------------------------------------------------------------------------
# Shared front matter
# --------------------------------------------------------------------------------------


def long_date(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%B')} {d.year}"


def title_page_html(revision: int, generated: dt.date) -> str:
    e = html.escape
    return f"""<section class="title-page" epub:type="titlepage" id="title-page">
  <h1 class="book-title">{e(TITLE)}</h1>
  <p class="book-subtitle">{e(SUBTITLE)}</p>
  <p class="book-author">{e(AUTHOR)}</p>
  <div class="book-edition">
    <p class="book-revision">Revision {revision}</p>
    <p class="book-date">Generated on <time datetime="{generated.isoformat()}">{e(long_date(generated))}</time></p>
  </div>
  <p class="book-rights">{e(rights(generated.year))}</p>
</section>"""


def part_page_html(part: Part) -> str:
    e = html.escape
    name = f'<span class="part-name">{e(part.name)}</span>' if part.name else ""
    return (
        f'<section class="part-page" epub:type="part" id="{part.key}">'
        f'<h1 class="part-title" data-bookmark="{e(part.full)}"><span class="part-label">{e(part.label)}</span>{name}</h1></section>'
    )


def toc_list_html(parts: list[Part], doc_href, part_href, with_sections: bool) -> str:
    e = html.escape
    out = ["<ol class=\"toc\">"]
    for part in parts:
        out.append(f'<li class="toc-part"><a href="{part_href(part)}">{e(part.full)}</a><ol>')
        for d in part.docs:
            out.append(f'<li class="toc-doc"><a href="{doc_href(d.key, d.key)}">{d.title_html}</a>')
            if with_sections:
                subs = [h for h in d.headings if h[0] == 2]
                if subs:
                    out.append("<ol>")
                    out.extend(
                        f'<li class="toc-section"><a href="{doc_href(d.key, hid)}">{inner}</a></li>'
                        for _, hid, inner in subs
                    )
                    out.append("</ol>")
            out.append("</li>")
        out.append("</ol></li>")
    out.append("</ol>")
    return "\n".join(out)


# --------------------------------------------------------------------------------------
# EPUB
# --------------------------------------------------------------------------------------

EPUB_CSS = """
html { -epub-hyphens: auto; hyphens: auto; }
body { font-family: serif; line-height: 1.45; margin: 0 4%; }
h1, h2, h3, h4 { font-family: sans-serif; line-height: 1.2; hyphens: none; page-break-after: avoid; break-after: avoid; }
h1.doc-title { font-size: 1.8em; margin: 1.5em 0 1em; }
h2 { font-size: 1.35em; margin-top: 1.8em; border-bottom: 1px solid #c8ced4; padding-bottom: .15em; }
h3 { font-size: 1.12em; margin-top: 1.4em; }
h4 { font-size: 1em; }
p { margin: .6em 0; }
a { color: #2b5f93; text-decoration: none; }
code, pre, kbd, samp { font-family: monospace; }
code { font-size: .9em; background: #f1f3f5; border-radius: 3px; padding: 0 .15em; }
pre { font-size: .78em; line-height: 1.35; background: #f6f7f8; border: 1px solid #dde1e5; border-radius: 4px;
      padding: .6em .8em; white-space: pre-wrap; word-wrap: break-word; page-break-inside: avoid; }
pre code { background: none; padding: 0; font-size: 1em; }
table { border-collapse: collapse; margin: 1em 0; font-size: .85em; width: 100%; }
th, td { border: 1px solid #c8ced4; padding: .3em .45em; vertical-align: top; text-align: left; }
th { background: #eef1f4; }
blockquote { margin: 1em 0; padding: .2em 1em; border-left: 3px solid #9aa5b1; color: #3e4c59; }
figure { margin: 1.4em 0; text-align: center; page-break-inside: avoid; }
figure img { max-width: 100%; height: auto; background: #fafaf7; }
figcaption { font-size: .88em; font-style: italic; margin-top: .4em; text-align: left; }
hr { border: 0; border-top: 1px solid #c8ced4; margin: 2em 0; }
.title-page { text-align: center; margin-top: 15%; }
.book-title { font-size: 2.3em; margin-bottom: .3em; }
.book-subtitle { font-size: 1.15em; font-style: italic; margin: 0 5% 2.5em; }
.book-author { font-size: 1.4em; font-family: sans-serif; margin-bottom: 3em; }
.book-edition p { margin: .2em 0; }
.book-rights { margin-top: 3em; font-size: .85em; }
.part-page { text-align: center; margin-top: 30%; }
.part-title span { display: block; }
.part-label { font-size: .7em; font-weight: normal; letter-spacing: .08em; text-transform: uppercase; margin-bottom: .5em; }
nav ol { list-style: none; padding-left: 1.2em; }
nav > ol { padding-left: 0; }
.toc-part { margin-top: .9em; font-weight: bold; font-family: sans-serif; }
.toc-doc { font-weight: normal; font-family: serif; margin: .25em 0; }
nav#landmarks { display: none; }
.cover { margin: 0; padding: 0; text-align: center; }
.cover img { max-width: 100%; max-height: 100%; }
"""

XHTML_HEAD = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}" lang="{lang}">
<head>
<meta charset="UTF-8"/>
<title>{title}</title>
<link rel="stylesheet" type="text/css" href="css/book.css"/>
</head>
<body{body_attrs}>
"""


def xhtml(title: str, body: str, body_attrs: str = "") -> str:
    head = XHTML_HEAD.format(lang=LANGUAGE, title=html.escape(title), body_attrs=body_attrs)
    doc = head + body + "\n</body>\n</html>\n"
    ElementTree.fromstring(doc.encode("utf-8"))  # must be well-formed XML
    return doc


def build_epub(parts: list[Part], revision: int, now: dt.datetime, cover_png: bytes, out: Path) -> None:
    e = html.escape
    docs = [d for p in parts for d in p.docs]
    doc_file = {d.key: f"{d.key}.xhtml" for d in docs}

    def doc_href(key: str, frag: str) -> str:
        return f"{doc_file[key]}#{frag}" if frag != key else doc_file[key]

    def part_href(part: Part) -> str:
        return f"{part.key}.xhtml"

    def img_href(name: str) -> str:
        return f"images/{name}"

    files: dict[str, bytes] = {}  # path under OEBPS -> content
    manifest: list[tuple[str, str, str, str]] = []  # id, href, media-type, properties
    spine: list[tuple[str, bool]] = []  # idref, linear

    def add(item_id: str, href: str, media: str, content: str | bytes, props: str = "", spine_linear=None):
        files[href] = content.encode("utf-8") if isinstance(content, str) else content
        manifest.append((item_id, href, media, props))
        if spine_linear is not None:
            spine.append((item_id, spine_linear))

    add("css", "css/book.css", "text/css", EPUB_CSS)
    add("cover-image", "images/cover.png", "image/png", cover_png, "cover-image")
    add(
        "cover",
        "cover.xhtml",
        "application/xhtml+xml",
        xhtml(
            "Cover",
            f'<section class="cover" epub:type="cover"><img src="images/cover.png" alt="{e(TITLE)}: {e(SUBTITLE)}, by {e(AUTHOR)}"/></section>',
            ' class="cover"',
        ),
        spine_linear=True,
    )
    add(
        "title-page",
        "title.xhtml",
        "application/xhtml+xml",
        xhtml(TITLE, title_page_html(revision, now.date()), ' epub:type="frontmatter"'),
        spine_linear=True,
    )

    toc_body = toc_list_html(parts, doc_href, part_href, with_sections=False)
    landmarks = (
        '<nav epub:type="landmarks" id="landmarks" hidden="hidden"><h2>Landmarks</h2><ol>'
        '<li><a epub:type="cover" href="cover.xhtml">Cover</a></li>'
        '<li><a epub:type="titlepage" href="title.xhtml">Title Page</a></li>'
        '<li><a epub:type="toc" href="nav.xhtml">Table of Contents</a></li>'
        f'<li><a epub:type="bodymatter" href="{doc_file[docs[0].key]}">Start of Content</a></li>'
        "</ol></nav>"
    )
    nav = (
        f'<nav epub:type="toc" id="toc" role="doc-toc"><h1>Contents</h1>\n{toc_body}\n</nav>\n{landmarks}'
    )
    add("nav", "nav.xhtml", "application/xhtml+xml", xhtml("Contents", nav), "nav", spine_linear=True)

    images: dict[str, Path] = {}
    for part in parts:
        add(part.key, f"{part.key}.xhtml", "application/xhtml+xml", xhtml(part.full, part_page_html(part)),
            spine_linear=True)
        for d in part.docs:
            body = resolve_placeholders(d.body, doc_href, img_href)
            kind = "appendix" if part.key == "appendices" else "chapter"
            section = f'<section epub:type="{kind}" role="doc-{kind}">\n{body}\n</section>'
            add(d.key, doc_file[d.key], "application/xhtml+xml",
                xhtml(d.title, section, ' epub:type="bodymatter"'), spine_linear=True)
            for img in d.images:
                if img.name in images and images[img.name] != img:
                    raise SystemExit(f"error: two different figures are named {img.name}")
                images[img.name] = img
    for i, (name, path) in enumerate(sorted(images.items())):
        media = "image/svg+xml" if name.endswith(".svg") else "image/png" if name.endswith(".png") else "image/jpeg"
        add(f"img{i:03d}", f"images/{name}", media, path.read_bytes())

    # EPUB 2 NCX, for older reading systems.
    play = [0]

    def nav_point(label: str, src: str, children: str = "") -> str:
        play[0] += 1
        return (f'<navPoint id="np{play[0]}" playOrder="{play[0]}"><navLabel><text>{e(label)}</text></navLabel>'
                f'<content src="{src}"/>{children}</navPoint>')

    points = [nav_point("Title Page", "title.xhtml"), nav_point("Contents", "nav.xhtml")]
    for part in parts:
        play[0] += 1
        n = play[0]
        kids = "".join(nav_point(d.title, doc_file[d.key]) for d in part.docs)
        points.append(f'<navPoint id="np{n}" playOrder="{n}"><navLabel><text>{e(part.full)}</text></navLabel>'
                      f'<content src="{part_href(part)}"/>{kids}</navPoint>')
    ncx = f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" xml:lang="{LANGUAGE}">
<head>
<meta name="dtb:uid" content="urn:uuid:{BOOK_UUID}"/>
<meta name="dtb:depth" content="2"/>
<meta name="dtb:totalPageCount" content="0"/>
<meta name="dtb:maxPageNumber" content="0"/>
</head>
<docTitle><text>{e(TITLE)}</text></docTitle>
<docAuthor><text>{e(AUTHOR)}</text></docAuthor>
<navMap>{''.join(points)}</navMap>
</ncx>
"""
    ElementTree.fromstring(ncx.encode("utf-8"))
    add("ncx", "toc.ncx", "application/x-dtbncx+xml", ncx)

    modified = now.astimezone(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    subjects = "\n    ".join(f"<dc:subject>{e(s)}</dc:subject>" for s in SUBJECTS)
    manifest_xml = "\n    ".join(
        f'<item id="{i}" href="{h}" media-type="{m}"' + (f' properties="{p}"' if p else "") + "/>"
        for i, h, m, p in manifest
    )
    spine_xml = "\n    ".join(
        f'<itemref idref="{i}"' + ("" if lin else ' linear="no"') + "/>" for i, lin in spine
    )
    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id" xml:lang="{LANGUAGE}"
         prefix="schema: http://schema.org/ ibooks: http://vocabulary.itunes.apple.com/rdf/ibooks/vocabulary-extensions-1.0/">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
    <dc:identifier id="book-id">urn:uuid:{BOOK_UUID}</dc:identifier>
    <dc:title id="title-main">{e(TITLE)}</dc:title>
    <meta refines="#title-main" property="title-type">main</meta>
    <meta refines="#title-main" property="display-seq">1</meta>
    <meta refines="#title-main" property="file-as">{e(TITLE)}</meta>
    <dc:title id="title-sub">{e(SUBTITLE)}</dc:title>
    <meta refines="#title-sub" property="title-type">subtitle</meta>
    <meta refines="#title-sub" property="display-seq">2</meta>
    <dc:title id="title-expanded">{e(TITLE)}: {e(SUBTITLE)}</dc:title>
    <meta refines="#title-expanded" property="title-type">expanded</meta>
    <dc:creator id="author">{e(AUTHOR)}</dc:creator>
    <meta refines="#author" property="role" scheme="marc:relators">aut</meta>
    <meta refines="#author" property="file-as">{e(AUTHOR_FILE_AS)}</meta>
    <meta refines="#author" property="display-seq">1</meta>
    <dc:publisher>{e(PUBLISHER)}</dc:publisher>
    <dc:date>{now.date().isoformat()}</dc:date>
    <meta property="dcterms:modified">{modified}</meta>
    <meta property="dcterms:created">{modified}</meta>
    <dc:language>{LANGUAGE}</dc:language>
    <dc:description>{e(DESCRIPTION)}</dc:description>
    {subjects}
    <dc:subject id="bisac">{BISAC_LABEL}</dc:subject>
    <meta refines="#bisac" property="authority">BISAC</meta>
    <meta refines="#bisac" property="term">{BISAC}</meta>
    <dc:rights>{e(rights(now.year))}</dc:rights>
    <dc:type>Text</dc:type>
    <dc:format>application/epub+zip</dc:format>
    <meta property="schema:version">{revision}</meta>
    <meta property="ibooks:version">{revision}.0</meta>
    <meta property="rendition:layout">reflowable</meta>
    <meta property="rendition:orientation">auto</meta>
    <meta property="rendition:spread">auto</meta>
    <meta property="schema:accessMode">textual</meta>
    <meta property="schema:accessMode">visual</meta>
    <meta property="schema:accessModeSufficient">textual,visual</meta>
    <meta property="schema:accessModeSufficient">textual</meta>
    <meta property="schema:accessibilityFeature">alternativeText</meta>
    <meta property="schema:accessibilityFeature">structuralNavigation</meta>
    <meta property="schema:accessibilityFeature">tableOfContents</meta>
    <meta property="schema:accessibilityFeature">readingOrder</meta>
    <meta property="schema:accessibilityFeature">displayTransformability</meta>
    <meta property="schema:accessibilityHazard">none</meta>
    <meta property="schema:accessibilitySummary">Reflowable text with a structured, navigable table of contents and headings. Every figure has a text alternative, and its caption describes what it shows.</meta>
    <meta name="cover" content="cover-image"/>
    <meta name="generator" content="tools/build_ebook.py"/>
  </metadata>
  <manifest>
    {manifest_xml}
  </manifest>
  <spine toc="ncx">
    {spine_xml}
  </spine>
  <guide>
    <reference type="cover" title="Cover" href="cover.xhtml"/>
    <reference type="title-page" title="Title Page" href="title.xhtml"/>
    <reference type="toc" title="Contents" href="nav.xhtml"/>
    <reference type="text" title="Start of Content" href="{doc_file[docs[0].key]}"/>
  </guide>
</package>
"""
    ElementTree.fromstring(opf.encode("utf-8"))
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    out.parent.mkdir(parents=True, exist_ok=True)
    stamp = now.timetuple()[:6]

    def write(zf: zipfile.ZipFile, name: str, data: bytes, compress=zipfile.ZIP_DEFLATED) -> None:
        info = zipfile.ZipInfo(name, date_time=stamp)
        info.compress_type = compress
        info.external_attr = 0o644 << 16
        zf.writestr(info, data)

    tmp = out.with_suffix(".epub.tmp")
    with zipfile.ZipFile(tmp, "w") as zf:
        write(zf, "mimetype", b"application/epub+zip", zipfile.ZIP_STORED)  # must be first, uncompressed
        write(zf, "META-INF/container.xml", container.encode())
        write(zf, "OEBPS/content.opf", opf.encode("utf-8"))
        for href, data in files.items():
            write(zf, f"OEBPS/{href}", data)
    tmp.replace(out)


# --------------------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------------------

PDF_CSS = """
@page {
  size: 7.5in 9.25in;
  margin: 0.85in 0.8in 0.85in 0.8in;
  @top-center { content: string(doc-title); font: italic 8.5pt "DejaVu Sans", sans-serif; color: #52606d; }
  @bottom-center { content: counter(page); font: 9pt "DejaVu Sans", sans-serif; color: #52606d; }
}
@page front { @top-center { content: none; } @bottom-center { content: none; } }
@page :blank { @top-center { content: none; } @bottom-center { content: none; } }
@page part { @top-center { content: none; } @bottom-center { content: none; } }

html { font-family: "Charter", "Bitstream Charter", "DejaVu Serif", "Liberation Serif", serif;
       font-size: 10pt; line-height: 1.42; color: #1f2933; hyphens: auto; }
body { margin: 0; }
h1, h2, h3, h4 { font-family: "DejaVu Sans", "Liberation Sans", sans-serif; line-height: 1.2; hyphens: none;
                 break-after: avoid; color: #1f2933; }
h1, h2, h3, h4, h5, h6 { bookmark-level: none; }
h2 { font-size: 13.5pt; margin: 1.6em 0 .55em; padding-bottom: .15em; border-bottom: .6pt solid #c8ced4; }
h3 { font-size: 11pt; margin: 1.3em 0 .4em; }
h4 { font-size: 10pt; margin: 1.1em 0 .3em; }
p { margin: .5em 0; text-align: justify; orphans: 2; widows: 2; }
a { color: #2b5f93; text-decoration: none; }
code, pre { font-family: "DejaVu Sans Mono", "Liberation Mono", monospace; hyphens: none; }
code { font-size: 8.6pt; background: #f1f3f5; padding: 0 .12em; border-radius: 2pt; }
pre { font-size: 7.6pt; line-height: 1.32; background: #f6f7f8; border: .5pt solid #dde1e5; border-radius: 3pt;
      padding: 6pt 8pt; white-space: pre-wrap; overflow-wrap: anywhere; text-align: left; }
pre code { background: none; padding: 0; font-size: 1em; }
table { border-collapse: collapse; margin: .9em 0; font-size: 8.4pt; width: 100%; line-height: 1.3; }
th, td { border: .5pt solid #c8ced4; padding: 2.5pt 4pt; vertical-align: top; text-align: left; overflow-wrap: anywhere; hyphens: manual; }
th { background: #eef1f4; }
thead { display: table-header-group; }
tr { break-inside: avoid; }
blockquote { margin: .9em 0; padding: .1em .9em; border-left: 2pt solid #9aa5b1; color: #3e4c59; }
figure { margin: 1.1em 0; break-inside: avoid; text-align: center; }
figure img { max-width: 100%; max-height: 6.2in; }
figcaption { font-size: 8.8pt; font-style: italic; margin-top: .4em; text-align: left; }
hr { border: 0; border-top: .5pt solid #c8ced4; margin: 1.5em 0; }
ul, ol { padding-left: 1.4em; }
li { margin: .15em 0; }

/* Title page */
.title-page { page: front; height: 7.4in; display: flex; flex-direction: column; text-align: center; }
.book-title { font-size: 28pt; margin: 1.1in 0 .25in; bookmark-level: 1; bookmark-label: "Title Page"; }
.book-subtitle { font-size: 12.5pt; font-style: italic; text-align: center; hyphens: none; margin: 0 .3in; color: #3e4c59; }
.book-author { font: 16pt "DejaVu Sans", sans-serif; text-align: center; margin-top: .9in; }
.book-edition { margin-top: auto; font-size: 10pt; color: #3e4c59; }
.book-edition p, .book-rights { text-align: center; margin: .15em 0; }
.book-rights { margin-top: .35in; font-size: 8.5pt; color: #52606d; }

/* Table of contents */
.toc-page { page: front; break-before: page; }
.toc-page h1 { font-size: 20pt; margin: .2in 0 .25in; bookmark-level: 1; }
.toc-page ol { list-style: none; padding: 0; margin: 0; }
.toc-part { margin-top: .7em; }
.toc-part > a { font: bold 10pt "DejaVu Sans", sans-serif; }
.toc-doc { margin: .18em 0 .18em 1.1em; }
.toc-section { margin: .05em 0 .05em 2.2em; font-size: 8.6pt; color: #3e4c59; }
.toc a { color: #1f2933; display: block; }
.toc a::after { content: leader(dotted) " " target-counter(attr(href), page); color: #52606d; }
.toc-section a { color: #3e4c59; }

/* Part pages */
.part-page { page: part; break-before: page; text-align: center; padding-top: 2.4in; }
.part-title { font-size: 24pt; bookmark-level: 1; bookmark-label: attr(data-bookmark); }
.part-title span { display: block; }
.part-label { font-size: 11pt; font-weight: normal; letter-spacing: .12em; text-transform: uppercase;
              color: #52606d; margin-bottom: .2in; }

/* Chapters */
.doc { break-before: page; }
h1.doc-title { font-size: 21pt; margin: .3in 0 .3in; string-set: doc-title content(text);
               bookmark-level: 2; bookmark-label: content(text); }
.doc h2 { bookmark-level: 3; bookmark-label: content(text); }
"""


def build_pdf(parts: list[Part], revision: int, now: dt.datetime, out: Path) -> None:
    import pypdf
    import weasyprint

    e = html.escape
    img_paths = {img.name: img for p in parts for d in p.docs for img in d.images}

    def doc_href(key: str, frag: str) -> str:
        return f"#{frag}"

    def part_href(part: Part) -> str:
        return f"#{part.key}"

    def img_href(name: str) -> str:
        return img_paths[name].as_uri()

    sections = [title_page_html(revision, now.date())]
    sections.append(
        '<nav class="toc-page" id="contents"><h1>Contents</h1>\n'
        + toc_list_html(parts, doc_href, part_href, with_sections=False)
        + "\n</nav>"
    )
    for part in parts:
        sections.append(part_page_html(part))
        for d in part.docs:
            sections.append(f'<section class="doc">\n{resolve_placeholders(d.body, doc_href, img_href)}\n</section>')

    iso = now.isoformat(timespec="seconds")
    page = f"""<!DOCTYPE html>
<html lang="{LANGUAGE}">
<head>
<meta charset="utf-8">
<title>{e(TITLE)}: {e(SUBTITLE)}</title>
<meta name="author" content="{e(AUTHOR)}">
<meta name="description" content="{e(DESCRIPTION)}">
<meta name="keywords" content="{e(', '.join(KEYWORDS))}">
<meta name="generator" content="tools/build_ebook.py (revision {revision})">
<meta name="dcterms.created" content="{iso}">
<meta name="dcterms.modified" content="{iso}">
</head>
<body>
{''.join(sections)}
</body>
</html>
"""
    out.parent.mkdir(parents=True, exist_ok=True)
    raw = out.with_suffix(".pdf.tmp")
    weasyprint.HTML(string=page, base_url=str(BOOK)).write_pdf(
        raw,
        stylesheets=[weasyprint.CSS(string=PDF_CSS)],
        uncompressed_pdf=False,
        optimize_images=True,
    )

    # Post-process: standard Info fields WeasyPrint does not set, XMP metadata, and viewer hints.
    reader = pypdf.PdfReader(raw)
    writer = pypdf.PdfWriter(clone_from=reader)
    pdf_date = now.strftime("D:%Y%m%d%H%M%S") + _pdf_tz(now)
    info = dict(reader.metadata or {})
    info.update({
        "/Title": f"{TITLE}: {SUBTITLE}",
        "/Author": AUTHOR,
        "/Subject": DESCRIPTION,
        "/Keywords": ", ".join(KEYWORDS),
        "/Creator": f"tools/build_ebook.py (revision {revision})",
        "/Producer": f"WeasyPrint {weasyprint.__version__}; pypdf {pypdf.__version__}",
        "/CreationDate": pdf_date,
        "/ModDate": pdf_date,
        "/Trapped": pypdf.generic.NameObject("/False"),
        "/Subtitle": SUBTITLE,
        "/Revision": str(revision),
        "/Publisher": PUBLISHER,
        "/Rights": rights(now.year),
        "/Copyright": rights(now.year),
        "/Identifier": f"urn:uuid:{BOOK_UUID}",
        "/Language": LANGUAGE,
    })
    writer.add_metadata(info)
    root = writer._root_object
    N = pypdf.generic.NameObject
    root[N("/Lang")] = pypdf.generic.TextStringObject(LANGUAGE)
    root[N("/PageMode")] = N("/UseOutlines")
    root[N("/PageLayout")] = N("/SinglePage")
    root[N("/ViewerPreferences")] = pypdf.generic.DictionaryObject({N("/DisplayDocTitle"): pypdf.generic.BooleanObject(True)})
    xmp = _xmp(revision, now)
    stream = pypdf.generic.StreamObject()
    stream.set_data(xmp.encode("utf-8"))
    stream.update({N("/Type"): N("/Metadata"), N("/Subtype"): N("/XML")})
    root[N("/Metadata")] = writer._add_object(stream)
    writer.compress_identical_objects()
    with open(out, "wb") as fh:
        writer.write(fh)
    raw.unlink()


def _pdf_tz(now: dt.datetime) -> str:
    off = now.utcoffset() or dt.timedelta(0)
    minutes = int(off.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"{sign}{minutes // 60:02d}'{minutes % 60:02d}'"


def _xmp(revision: int, now: dt.datetime) -> str:
    e = html.escape
    iso = now.isoformat(timespec="seconds")
    subjects = "".join(f"<rdf:li>{e(s)}</rdf:li>" for s in KEYWORDS)
    return f"""<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:xmpRights="http://ns.adobe.com/xap/1.0/rights/"
    xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/"
    xmlns:pdf="http://ns.adobe.com/pdf/1.3/"
    xmlns:prism="http://prismstandard.org/namespaces/basic/3.0/">
   <dc:format>application/pdf</dc:format>
   <dc:title><rdf:Alt><rdf:li xml:lang="x-default">{e(TITLE)}: {e(SUBTITLE)}</rdf:li></rdf:Alt></dc:title>
   <dc:creator><rdf:Seq><rdf:li>{e(AUTHOR)}</rdf:li></rdf:Seq></dc:creator>
   <dc:publisher><rdf:Bag><rdf:li>{e(PUBLISHER)}</rdf:li></rdf:Bag></dc:publisher>
   <dc:description><rdf:Alt><rdf:li xml:lang="x-default">{e(DESCRIPTION)}</rdf:li></rdf:Alt></dc:description>
   <dc:subject><rdf:Bag>{subjects}</rdf:Bag></dc:subject>
   <dc:rights><rdf:Alt><rdf:li xml:lang="x-default">{e(rights(now.year))}</rdf:li></rdf:Alt></dc:rights>
   <dc:language><rdf:Bag><rdf:li>{LANGUAGE}</rdf:li></rdf:Bag></dc:language>
   <dc:identifier>urn:uuid:{BOOK_UUID}</dc:identifier>
   <dc:date><rdf:Seq><rdf:li>{iso}</rdf:li></rdf:Seq></dc:date>
   <dc:type><rdf:Bag><rdf:li>Text</rdf:li></rdf:Bag></dc:type>
   <xmp:CreateDate>{iso}</xmp:CreateDate>
   <xmp:ModifyDate>{iso}</xmp:ModifyDate>
   <xmp:MetadataDate>{iso}</xmp:MetadataDate>
   <xmp:CreatorTool>tools/build_ebook.py (revision {revision})</xmp:CreatorTool>
   <xmpRights:Marked>True</xmpRights:Marked>
   <xmpRights:Owner><rdf:Bag><rdf:li>{e(AUTHOR)}</rdf:li></rdf:Bag></xmpRights:Owner>
   <xmpMM:DocumentID>urn:uuid:{BOOK_UUID}</xmpMM:DocumentID>
   <xmpMM:InstanceID>urn:uuid:{uuid.uuid5(BOOK_UUID, f"revision-{revision}-{iso}")}</xmpMM:InstanceID>
   <xmpMM:VersionID>{revision}</xmpMM:VersionID>
   <pdf:Keywords>{e(', '.join(KEYWORDS))}</pdf:Keywords>
   <pdf:Producer>WeasyPrint; pypdf</pdf:Producer>
   <prism:versionIdentifier>{revision}</prism:versionIdentifier>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""


# --------------------------------------------------------------------------------------
# Cover image (EPUB)
# --------------------------------------------------------------------------------------

COVER_CSS = """
@page { size: 1600px 2400px; margin: 0; }
html, body { margin: 0; }
.cover { width: 1600px; height: 2400px; background: #1f2933; color: #fafaf7; position: relative;
         font-family: "DejaVu Sans", "Liberation Sans", sans-serif; }
.band { position: absolute; left: 0; right: 0; top: 0; height: 26px; background: #4a7fb5; }
.title { position: absolute; left: 130px; right: 130px; top: 230px; font-size: 136px; font-weight: bold;
         line-height: 1.05; letter-spacing: -1px; }
.subtitle { position: absolute; left: 130px; right: 160px; top: 640px; font-size: 46px; line-height: 1.3;
            color: #c8d6e5; font-family: "DejaVu Serif", serif; font-style: italic; }
.figure { position: absolute; left: 130px; right: 130px; top: 1000px; }
.figure img { width: 1340px; border-radius: 16px; }
.author { position: absolute; left: 130px; bottom: 170px; font-size: 64px; }
.rev { position: absolute; right: 130px; bottom: 182px; font-size: 34px; color: #9aa5b1; }
"""


def build_cover(revision: int) -> bytes:
    import io

    import pypdfium2
    import weasyprint

    e = html.escape
    arch = BOOK / "part01-foundations/figures/ch01-architecture.svg"
    figure = f'<div class="figure"><img src="{arch.as_uri()}"/></div>' if arch.exists() else ""
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"></head><body><div class="cover">
<div class="band"></div>
<div class="title">{e(TITLE)}</div>
<div class="subtitle">{e(SUBTITLE)}</div>
{figure}
<div class="author">{e(AUTHOR)}</div>
<div class="rev">Revision {revision}</div>
</div></body></html>"""
    pdf_bytes = weasyprint.HTML(string=page).write_pdf(stylesheets=[weasyprint.CSS(string=COVER_CSS)])
    pdf = pypdfium2.PdfDocument(pdf_bytes)
    try:
        # 1600 CSS px = 1200 pt; render at 4/3 so the PNG is 1600 x 2400 pixels.
        image = pdf[0].render(scale=4 / 3).to_pil()
    finally:
        pdf.close()
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"revision must be an integer, got {text!r}")
    if value < 1:
        raise argparse.ArgumentTypeError("revision must be 1 or greater")
    return value


def main() -> int:
    ap = argparse.ArgumentParser(description="Build the EPUB and PDF editions of the book.")
    ap.add_argument("revision", type=positive_int, help="revision number (1, 2, 3, ...)")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "output", help="output directory (default: output/)")
    ap.add_argument("--skip-epub", action="store_true", help="do not build the EPUB")
    ap.add_argument("--skip-pdf", action="store_true", help="do not build the PDF")
    args = ap.parse_args()

    ensure_dependencies()

    now = dt.datetime.now().astimezone().replace(microsecond=0)
    out_dir = args.out_dir if args.out_dir.is_absolute() else (Path.cwd() / args.out_dir)
    parts = read_structure()
    convert_docs(parts)
    n_docs = sum(len(p.docs) for p in parts)
    print(f"Converted {n_docs} documents in {len(parts)} parts (revision {args.revision}, {now.date()}).")

    if not args.skip_epub:
        epub = out_dir / f"{SLUG}.epub"
        build_epub(parts, args.revision, now, build_cover(args.revision), epub)
        print(f"Wrote {epub} ({epub.stat().st_size / 1e6:.1f} MB)")
    if not args.skip_pdf:
        pdf = out_dir / f"{SLUG}.pdf"
        build_pdf(parts, args.revision, now, pdf)
        print(f"Wrote {pdf} ({pdf.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
