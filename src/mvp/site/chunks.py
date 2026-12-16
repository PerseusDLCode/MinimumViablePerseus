"""Parsing a proto-page chunk file and comparing citation values.

Citation values (e.g. "94", "1-93", "1.93") are compared via a tuple of
leading integers per dot-separated component, never as raw strings, so
sibling-alignment and TOC/scheme lookups sort and range-check correctly
across schemes of differing depth and granularity.
"""

import json
import re
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

import zstandard
from citation_resolution.tei_cts_linker import Gazetteer, TEILinker
from kodon_py.tei_parser import TEIParser, TEIParserError
from lxml import etree
from perseus_cts.urn import (
    PASSAGE_DELIMITERS,
    passage_components,
    passage_of,
    split_passage,
    version_urn_of,
)

from mvp.site import config
from mvp.site_map import token_sidecar_name


@dataclass
class _Chunk:
    cts_urn: str
    prev_urn: str | None
    next_urn: str | None
    title: str
    base_urn: str
    language: str
    elements: list[Any]
    about_urn: str | None = None


def _format_editors(editors: list[dict]) -> str:
    """Return a display string for a document's editors/translators.

    Each entry is {"name": str, "role": str} (see perseus_cts.chunker's
    document metadata, which preserves TEI's <editor role="..."> attribute).
    A recognized role is appended parenthetically (e.g. "Rudolf G. Binding
    (Translator)") so readers can tell a translation's translator from an
    edition's editor; an unrecognized or absent role is shown as a bare name,
    since most TEI <editor> elements carry no role attribute at all and are
    plain editors.
    """
    parts = []
    for editor in editors:
        name = (editor.get("name") or "").strip()
        if not name:
            continue
        role = (editor.get("role") or "").strip().lower()
        label = config._EDITOR_ROLE_LABELS.get(role)
        parts.append(f"{name} ({label})" if label else f"ed. {name}")
    return ", ".join(parts)


@cache
def _load_index_chunks(index_file: Path) -> list[dict]:
    """Load and cache an index.json's chunk list.

    Sibling-version lookups re-read a sibling's index.json on every request
    for the version family; the file doesn't change within a build, so
    caching turns O(pages) re-reads into one read per sibling version.
    """
    if not index_file.exists():
        return []
    with open(index_file, encoding="utf-8") as f:
        return json.load(f).get("chunks", [])


@lru_cache(maxsize=1)
def _gazetteer() -> Gazetteer:
    """Load and index the gazetteer once per process.

    Gazetteer.from_json parses an ~800KB file and rebuilds lookup indices;
    _parse_chunk runs once per rendered chunk (thousands per build), so
    reloading it per-call previously dominated build time.
    """
    return Gazetteer.from_json(config.GAZETTEER_PATH)


@lru_cache(maxsize=1)
def _zstd_decompressor() -> zstandard.ZstdDecompressor:
    return zstandard.ZstdDecompressor()


def _load_token_sidecar(chunk_path: Path) -> dict[str, Any] | None:
    """Return the parsed token sidecar for a chunk, decompressing on demand.

    Each sidecar is its own independently zstd-compressed file (see
    src/tools/run_tokenizer.py) rather than part of one bulk archive, so a
    single chunk's tokens can be decompressed in isolation without ever
    materializing the full token tree on disk — the uncompressed set runs
    to tens of GB for a large corpus, well past CI runner disk budgets.

    Checked in order: TOKENS_DIR (the separate, pre-generated sidecar tree,
    mirroring PROTO_DIR's layout), then a sidecar co-located with the chunk
    XML itself (compressed or, for old local checkouts, plain JSON) — the
    layout `run_tokenizer.py` writes when pointed directly at proto-pages
    for local development.
    """
    name = token_sidecar_name(chunk_path)
    candidates = []
    if config.TOKENS_DIR is not None:
        with suppress(ValueError):
            rel_dir = chunk_path.parent.resolve().relative_to(
                config.PROTO_DIR.resolve()
            )
            candidates.append(config.TOKENS_DIR / rel_dir / name)
    candidates.append(chunk_path.parent / name)

    for candidate in candidates:
        if candidate.exists():
            raw = _zstd_decompressor().decompress(candidate.read_bytes())
            return json.loads(raw)

    legacy = chunk_path.with_suffix(".tokens.json")
    if legacy.exists():
        with open(legacy, encoding="utf-8") as f:
            return json.load(f)

    return None


def _resolve_licence(document: dict[str, Any]) -> dict[str, str] | None:
    """Return the licence ({"text", "target"}) this document is available
    under, most specific first: its own TEI header's
    publicationStmt/availability/licence; else that availability's free-text
    <p> (e.g. "Public Domain"); else the licence its source repo declares for
    all its texts (config._SOURCE_LICENCES); else None -- in which case the
    reading page makes no licence claim rather than guessing."""
    publication = document.get("publication") or {}
    if publication.get("licence"):
        return publication["licence"]
    if publication.get("availability"):
        return {"text": publication["availability"], "target": ""}
    return config._SOURCE_LICENCES.get(document.get("source_repo", ""))


# The only token fields the templates read (text_elements/token.html.jinja),
# plus the offsets injection needs. Sidecars from the lemmatizing tokenizer
# also carry per-word lemma/tag/feature data, which only the search index uses.
_TOKEN_FIELDS = ("text", "urn", "whitespace", "start_char", "end_char")

# Bounded: each parsed chunk holds its whole element tree, tokens included
# (100,000+ of them for a book-length First1KGreek chunk), and a build
# worker renders thousands of pages -- an unbounded cache grew until the CI
# runner ran out of memory. The build renders pages in URL-hash order, so a
# large cache would rarely hit anyway.
_PARSED_CHUNK_CACHE_SIZE = 16


def _inject_tokens(elements: list[dict], tokens: list[dict]) -> None:
    """Replace text_run nodes with token nodes, in place.

    Same result as kodon_py's inject_tokens -- a run gets the tokens with
    run.start <= start_char < run.end, or stays as is if there are none --
    but finds each run's tokens by bisection rather than scanning every
    token for every run, which took minutes on book-length chunks.
    """
    tokens = sorted(
        ({k: t[k] for k in _TOKEN_FIELDS if k in t} for t in tokens),
        key=lambda t: t["start_char"],
    )
    starts = [t["start_char"] for t in tokens]

    def inject(el: dict) -> None:
        children = []
        for child in el.get("children", []):
            if child.get("tagname") == "text_run" and "start" in child:
                lo = bisect_left(starts, child["start"])
                hi = bisect_left(starts, child["end"], lo)
                if hi > lo:
                    children.extend({**t, "tagname": "token"} for t in tokens[lo:hi])
                else:
                    children.append(child)
            else:
                inject(child)
                children.append(child)
        el["children"] = children

    for el in elements:
        inject(el)


@lru_cache(maxsize=_PARSED_CHUNK_CACHE_SIZE)
def _parse_chunk(path: Path) -> tuple[_Chunk, dict[str, Any]]:
    """Parse a protopage XML file into a (_Chunk, pub_info) tuple.

    Document-level metadata (title, author, language, etc.) is read from the
    sibling metadata.json written by Chunker.compile().

    Cached (see _PARSED_CHUNK_CACHE_SIZE): a chunk's reading page and its
    _text/ fragment page both parse the same file.
    """
    tree = etree.parse(path)

    linker = TEILinker(kb=_gazetteer(), decompose=True)
    linker.run(tree)

    # `base_urn` and `cts_urn` do not resolve to the same value:
    # `cts_urn` is the URN for the specific passage; `base_urn`
    # is the URN for the version as a whole (i.e., without the
    # citaton fragment).
    root = tree.getroot()
    base_urn = root.get("base_urn", "")
    cts_urn = root.get("cts_urn", "")
    chunk_unit = root.get("unit", "")

    metadata_path = path.parent / "metadata.json"
    document: dict[str, Any] = {}
    if metadata_path.exists():
        with open(metadata_path, encoding="utf-8") as f:
            document = json.load(f).get("document", {})

    pub_info: dict[str, Any] = {
        "title": document.get("title", ""),
        "author": document.get("author", ""),
        "editors": _format_editors(document.get("editors", [])),
        "pub_place": document.get("pub_place", ""),
        "pub_date": document.get("pub_date", ""),
        "funders": document.get("funders", []),
        "sponsors": document.get("sponsors", []),
        "publication": document.get("publication"),
        "licence": _resolve_licence(document),
        "source_repo": document.get("source_repo", ""),
        "source_path": document.get("source_path", ""),
    }

    content_el = root.find("elements")
    if content_el is None:
        raise TEIParserError("No content element found!")

    parser = TEIParser(content_el, base_urn, chunk_unit)

    tokens_data = _load_token_sidecar(path)
    if tokens_data is not None:
        _inject_tokens(parser.elements, tokens_data.get("tokens", []))

    chunk = _Chunk(
        cts_urn=cts_urn,
        prev_urn=root.get("prev_urn"),
        next_urn=root.get("next_urn"),
        title=document.get("title", ""),
        base_urn=version_urn_of(cts_urn),
        language=document.get("language", ""),
        elements=parser.elements,
        about_urn=document.get("about"),
    )
    return chunk, pub_info


def _load_chunk_unit(metadata_path: Path) -> str:
    """Return the ``chunk_unit`` recorded in a compiled scheme's metadata.json."""
    if not metadata_path.exists():
        return ""
    with open(metadata_path, encoding="utf-8") as f:
        return json.load(f).get("chunk_unit", "")


_LEADING_INT_RE = re.compile(r"\d+")


def _passage(urn_or_citation: str) -> str:
    """Return a CTS URN's passage, or a bare citation ("49", "2:35") as is.

    _chunk_start_line and _chunk_end_line are given both: chunk URNs, and
    the bare citation values found on a chunk's elements."""
    if urn_or_citation.startswith("urn:"):
        return passage_of(urn_or_citation)
    return urn_or_citation


def _chunk_end_line(cts_urn: str) -> tuple[int, ...]:
    """Return the ending position of a chunk's passage citation as a sortable key.

    Mirrors _chunk_start_line but reads the last dash-separated segment of the
    passage (e.g. the "93" in "1-93") instead of the first, so callers can
    test whether some other citation value falls anywhere within this chunk's
    full range, not just at its start.
    """
    passage = _passage(cts_urn)
    last_segment = passage.split("-", 1)[-1]
    key = []
    for component in passage_components(last_segment):
        match = _LEADING_INT_RE.match(component)
        key.append(int(match.group()) if match else 0)
    return tuple(key)


def _chunk_start_line(cts_urn: str) -> tuple[int, ...]:
    """Return the starting position of a chunk's passage citation as a sortable key.

    Scene-level passages are line ranges ("1-93"); card-level passages are
    a single line number ("49"); some works cite by dotted components
    ("1.1" for book.line in Thucydides) or mix in a letter suffix ("1a").

    The passage is split on "." and ":" *before* any digit extraction, so
    each component (e.g. book, then line; or chapter:verse) contributes its own
    leading integer to the key. Comparing the resulting tuples sorts
    correctly across component rollovers (e.g. "1.93" < "2.1"), unlike
    parsing the whole string as one number would. A component with no
    leading digits (unexpected input) contributes 0 rather than raising.
    """
    passage = _passage(cts_urn)
    first_segment = passage.split("-", 1)[0]
    key = []
    for component in passage_components(first_segment):
        match = _LEADING_INT_RE.match(component)
        key.append(int(match.group()) if match else 0)
    return tuple(key)


# TEI's documented values for grouped lyric subdivisions (Guidelines §6.4,
# "Grouped and Nested Structures"): a <div> wrapping a strophe/antistrophe/
# epode restarts its own local n ("1", "2", ...) per metrical unit within a
# scene, independent of the play's continuous line-citation scheme — e.g.
# Sophocles' Electra has <div n="1" type="strophe"> right after <milestone
# unit="card" n="121">, whose n="1" must NOT be read as line 1. Other typed
# divs with n (e.g. an epirrhematic <div n="1168" type="dialogue">) do carry
# real line numbers on the play's own scheme, so only this specific,
# well-known set of restart-per-unit markers is excluded.
_NON_CITATION_DIV_TYPES = {
    "antistrophe",
    "episode",
    "epode",
    "mesode",
    "pnigos",
    "strophe",
    "systema",
}


def _iter_citation_values(elements: list[Any]) -> Iterator[str]:
    """Yield every element's own ``n`` citation value, recursively.

    TEIParser only stamps an element's ``urn`` field when it carries *both*
    ``type`` and ``n`` (see kodon_py.tei_parser.handle_element) — but a
    verse-line milestone scheme like Sophocles' commonly cites via bare
    ``<l n="...">`` (no ``type``), so ``urn`` stays None throughout and can't
    be used here. Structural wrapper elements (``div``, ``sp``, ``speaker``,
    etc.) usually don't carry their own ``n``, so reading ``n`` directly off
    each element, whatever its tag, generally picks out just the citable
    leaves — with two exceptions:

    - Lyric-subdivision divs in ``_NON_CITATION_DIV_TYPES`` (e.g. Sophocles'
      Electra's <div n="1" type="strophe">) carry a same-shaped but unrelated
      restart-per-unit counter, never a real citation, so their own ``n`` is
      always skipped regardless of what their descendants yield.
    - Any other div whose descendants themselves yield citation values is a
      multi-line/multi-section *container*, not itself a single citable
      point — e.g. every chunk in a book-and-line scheme is rooted directly
      inside <div type="book" n="B">, and the same holds one level down for
      a chapter div wrapping section divs. That div's own ``n`` is a
      coarser, leading component the chunk's own citation already carries,
      not a new leaf value; yielding it anyway would have
      _qualify_citation_value misread it as a bare *trailing* line number
      relative to the chunk's citation (book div n="1" qualified against
      chunk citation "1.51" becomes "1.1"), which then wins the min() in
      _chunk_citation_range and corrupts every chunk's computed start down
      to the book's first line regardless of the chunk's actual content. So
      a div's own ``n`` is only used as a fallback when it has no
      citation-bearing descendants of its own (a genuine leaf-level div).
    """
    for element in elements:
        child_values = list(_iter_citation_values(element.get("children", [])))
        n = element.get("n")
        is_non_citation_div = (
            element.get("tagname") == "div"
            and element.get("type") in _NON_CITATION_DIV_TYPES
        )
        if n and not is_non_citation_div and not child_values:
            yield n
        yield from child_values


def _qualify_citation_value(value: str, cts_citation: str) -> str:
    """Prepend leading dotted components missing from a bare citation value.

    A nested cite structure (e.g. Cicero's <div type="speech" n="1"><div
    type="section" n="1">) stamps a chunk-root element with only its own
    local ``n`` ("1" for the section), not the composite "1.1" (speech.
    section) that the chunk's own ``cts_urn`` carries and that commentary
    links are keyed against. When a value has fewer dot-separated
    components than the chunk's own citation, the missing leading
    components (e.g. the speech number) are taken from that citation.
    Flat schemes (e.g. tragedy's single-component "49") already match the
    chunk citation's depth, so this is a no-op for them. Range values
    ("94-140") are qualified on each side independently.
    """
    # Keep each delimiter with the component before it, so a colon-delimited
    # citation ("2:35") is qualified with colons ("2:" + "36"), not dots.
    cts_tokens = PASSAGE_DELIMITERS.split(cts_citation)
    cts_prefixes = re.findall(r"[^.:]*[.:]", cts_citation)

    def qualify(part: str) -> str:
        missing = len(cts_tokens) - len(passage_components(part))
        if missing <= 0:
            return part
        return "".join(cts_prefixes[:missing]) + part

    if "-" in value:
        start, end = value.split("-", 1)
        return f"{qualify(start)}-{qualify(end)}"
    return qualify(value)


def _work_urn_of(urn: str) -> str:
    """Return the work-level urn (``group.work``) implied by a CTS urn.

    Handles a plain version urn (``group.work.version``), a bare work urn
    (``group.work``, as named by a commentary's ``<ti:about>``), and either
    form with a trailing ``:citation`` range stripped first.
    """
    parts = version_urn_of(urn).split(":")
    components = parts[-1].split(".")
    if len(components) >= 3:
        components = components[:2]
    parts[-1] = ".".join(components)
    return ":".join(parts)


def _iter_corresp_values(elements: list[Any]) -> Iterator[str]:
    """Yield every element's own ``corresp`` attribute value, recursively.

    Unlike ``_iter_citation_values``, every ``corresp`` is a self-contained
    full URN (not a bare, possibly-partial local ``n``), so there's no need
    to restrict to leaf elements the way ``_iter_citation_values`` does --
    a ``corresp`` on a wrapper element and one on its descendant are both
    independently meaningful and neither needs "qualifying" against
    anything else.
    """
    for element in elements:
        corresp = element.get("corresp")
        if corresp:
            yield corresp
        yield from _iter_corresp_values(element.get("children", []))


def _corresp_citation(value: str, about_work_urn: str) -> str | None:
    """Return the citation part of a ``corresp`` urn targeting ``about_work_urn``.

    A commentary element's ``corresp`` (e.g.
    "urn:cts:latinLit:phi0474.phi016:1") names the specific work-and-passage
    it comments on -- which may use a wholly different citation scheme than
    the commentary's own citeStructure (e.g. Roman-numeral chapters vs. the
    target work's flat arabic sections; see ``_chunk_start_line``'s
    docstring). Matching is by URN prefix in either direction (mirrors
    ``perseus_cts.commentary._urns_overlap``) so a whole-work
    ``about_work_urn`` matches a corresp naming a specific subrange (e.g.
    "phi0474.phi013:2") and vice versa. Returns None for a bare/non-CTS
    corresp value or one that doesn't target this work, so callers can fall
    back to the commentary's own citation numbering.
    """
    if not value.startswith("urn:cts:"):
        return None
    work_urn, citation = split_passage(value)
    if not citation:
        return None
    if not (
        work_urn.startswith(about_work_urn) or about_work_urn.startswith(work_urn)
    ):
        return None
    return citation


def _chunk_corresp_range(chunk_obj: "_Chunk", about_work_urn: str) -> str | None:
    """Return the citation range a commentary chunk's ``corresp`` values span.

    Like ``_chunk_citation_range``, but expressed in the commented-on work's
    own citation scheme (via each element's ``corresp``) rather than the
    commentary's own. Used to align a commentary's sibling editions/
    translations (see ``siblings._build_sibling_data``) when the
    commentary's own citeStructure doesn't share the target work's scheme --
    e.g. Roman-numeral chapters can't be range-compared against a flat
    arabic section count. Returns None when no element in the chunk carries
    a ``corresp`` targeting ``about_work_urn``, so callers can fall back to
    the commentary's own (possibly mismatched) citation numbering rather
    than wrongly excluding every sibling.
    """
    citations = [
        citation
        for value in _iter_corresp_values(chunk_obj.elements)
        if (citation := _corresp_citation(value, about_work_urn)) is not None
    ]
    if not citations:
        return None
    start = min(citations, key=_chunk_start_line).split("-", 1)[0]
    end = max(citations, key=_chunk_end_line).rsplit("-", 1)[-1]
    return start if start == end else f"{start}-{end}"


def _chunk_citation_range(chunk_obj: "_Chunk") -> str:
    """Return the citation range actually spanned by a chunk's rendered elements.

    A milestone-based scheme (e.g. tragedy's "card") stamps a chunk's own
    cts_urn with only its *starting* milestone's citation value (see
    perseus_cts.cts_resolver._milestone_chunks), even though the chunk's
    elements can include several further lines up to the next milestone
    (e.g. card 1 of Trachiniae spans lines 1-48, all the way to the next
    <milestone unit="card">). Using the raw cts_urn/chunk value for a
    commentary lookup therefore only matches commentary anchored to that
    first line. This instead scans every citable value actually present in
    the chunk and returns the full "start-end" span (or a single value when
    the chunk covers only one line), so callers like links_for_passage see
    the whole rendered passage.
    """
    cts_citation = passage_of(chunk_obj.cts_urn)
    values = list(_iter_citation_values(chunk_obj.elements))
    if not values:
        return cts_citation
    values = [_qualify_citation_value(v, cts_citation) for v in values]
    start = min(values, key=_chunk_start_line).split("-", 1)[0]
    end = max(values, key=_chunk_end_line).rsplit("-", 1)[-1]
    return start if start == end else f"{start}-{end}"


def _find_chunk_for_line(chunks: list[dict], line: tuple[int, ...]) -> dict | None:
    """Return the chunk with the greatest start line at or before ``line``.

    Works for both scene chunks (few, wide ranges) and card chunks (many,
    single-line starts) since chunk boundaries are always given by
    monotonically increasing start lines."""
    best: dict | None = None
    best_start: tuple[int, ...] | None = None
    for chunk in chunks:
        start = _chunk_start_line(chunk["cts_urn"])
        if start <= line and (best_start is None or start > best_start):
            best, best_start = chunk, start
    return best


def _chunk_distance(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[int, ...]:
    """Return an elementwise-absolute-difference key for comparing closeness of two citation keys.

    Shorter tuples are zero-padded so citation keys of differing depth (e.g.
    mismatched citeStructure schemes between sibling versions) compare
    safely. Lexicographic comparison of the resulting tuples orders "closer"
    correctly for hierarchical citations: a difference in a higher-order
    component (e.g. book) always outweighs any difference in a lower-order
    one (e.g. line), matching how the citation values themselves are ordered.
    """
    length = max(len(a), len(b))
    a = a + (0,) * (length - len(a))
    b = b + (0,) * (length - len(b))
    return tuple(abs(x - y) for x, y in zip(a, b))


def _find_nearest_chunk(chunks: list[dict], line: tuple[int, ...]) -> dict | None:
    """Return the chunk whose start line is closest to ``line``, before or after.

    Used to align sibling editions/translations whose chunk granularity
    differs from the currently displayed version (see _build_sibling_data):
    the aligned passage should be whichever sibling chunk is nearest to the
    current position, not merely the nearest preceding or following one.
    Ties (equal distance before and after) prefer the earlier chunk, since
    chunks are iterated in ascending order and only a strictly smaller
    distance replaces the current best.
    """
    best: dict | None = None
    best_dist: tuple[int, ...] | None = None
    for chunk in chunks:
        start = _chunk_start_line(chunk["cts_urn"])
        dist = _chunk_distance(line, start)
        if best_dist is None or dist < best_dist:
            best, best_dist = chunk, dist
    return best
