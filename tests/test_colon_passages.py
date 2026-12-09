# tests/test_colon_passages.py
#
# A citeStructure with delim=":" puts colons inside the passage of a CTS
# URN: biblical chapter:verse, or the Iliad's book:card
# ("urn:cts:greekLit:tlg0012.tlg001.perseus-grc2:2:35"). Taking the text
# after the last colon dropped the book ("35"), so the TOC and the scheme
# toggle linked to chunks that don't exist, and every card after the first
# was a 404.

from __future__ import annotations

import json

import pytest

from mvp.cts_urn import passage_components, passage_of, split_passage, version_urn_of
from mvp.site import config
from mvp.site.app import create_app
from mvp.site.chunks import (
    _chunk_end_line,
    _chunk_start_line,
    _corresp_citation,
    _find_chunk_for_line,
    _qualify_citation_value,
    _work_urn_of,
)
from mvp.site.toc import _annotate_toc, _scheme_toggle_links

ILIAD = "urn:cts:greekLit:tlg0012.tlg001.perseus-grc2"


class TestSplitPassage:
    def test_dotted_passage(self):
        assert split_passage(f"{ILIAD}:2.35") == (ILIAD, "2.35")

    def test_colon_passage_keeps_every_component(self):
        assert split_passage(f"{ILIAD}:2:35") == (ILIAD, "2:35")
        assert passage_of(f"{ILIAD}:2:35") == "2:35"
        assert version_urn_of(f"{ILIAD}:2:35") == ILIAD

    def test_mixed_delimiters(self):
        assert passage_of(f"{ILIAD}:2:35.4") == "2:35.4"

    def test_no_passage(self):
        assert split_passage(ILIAD) == (ILIAD, "")
        assert passage_of(ILIAD) == ""
        assert version_urn_of(ILIAD) == ILIAD

    def test_passage_components(self):
        assert passage_components("2:35") == ["2", "35"]
        assert passage_components("2:35.4") == ["2", "35", "4"]
        assert passage_components("94") == ["94"]


class TestColonCitationKeys:
    def test_start_and_end_lines(self):
        assert _chunk_start_line(f"{ILIAD}:2:35") == (2, 35)
        assert _chunk_end_line(f"{ILIAD}:2:35-2:75") == (2, 75)

    def test_sorts_across_books(self):
        assert _chunk_start_line(f"{ILIAD}:1:568") < _chunk_start_line(f"{ILIAD}:2:1")

    def test_find_chunk_from_dotted_line(self):
        # The scheme toggle looks up a "1.40" (book.line) position in the
        # card scheme's colon-delimited chunks.
        chunks = [{"cts_urn": f"{ILIAD}:{p}"} for p in ("1:1", "1:33", "2:1")]
        found = _find_chunk_for_line(chunks, (1, 40))
        assert found == {"cts_urn": f"{ILIAD}:1:33"}

    def test_qualify_keeps_colon_delimiter(self):
        assert _qualify_citation_value("36", "2:35") == "2:36"
        assert _qualify_citation_value("36-40", "2:35") == "2:36-2:40"
        assert _qualify_citation_value("2:36", "2:35") == "2:36"
        # Dotted citations are unchanged.
        assert _qualify_citation_value("36", "2.35") == "2.36"

    def test_work_urn_of(self):
        assert _work_urn_of(f"{ILIAD}:2:35") == "urn:cts:greekLit:tlg0012.tlg001"

    def test_corresp_citation(self):
        work = "urn:cts:greekLit:tlg0012.tlg001"
        assert _corresp_citation(f"{work}:2:35", work) == "2:35"
        assert _corresp_citation(work, work) is None


def test_toc_links_keep_the_book():
    entries = [
        {
            "urn": f"{ILIAD}:2",
            "subpassages": [
                {"urn": f"{ILIAD}:2:1", "subpassages": []},
                {"urn": f"{ILIAD}:2:35", "subpassages": []},
            ],
        }
    ]
    _annotate_toc(entries, "greekLit", "tlg0012", "tlg001", "perseus-grc2", "card")
    chunks = [e["route_kwargs"]["chunk"] for e in entries[0]["subpassages"]]
    assert chunks == ["2:1", "2:35"]


def test_scheme_toggle_links_keep_the_book(tmp_path):
    def write_index(directory, passages):
        directory.mkdir(parents=True, exist_ok=True)
        chunks = [{"cts_urn": f"{ILIAD}:{p}"} for p in passages]
        (directory / "index.json").write_text(json.dumps({"chunks": chunks}))

    write_index(tmp_path, ["1.1", "1.33", "2.1", "2.35"])
    write_index(tmp_path / "card", ["1:1", "1:33", "2:1", "2:35"])

    links = _scheme_toggle_links(
        tmp_path, "greekLit", "tlg0012", "tlg001", "perseus-grc2", None, (2, 40)
    )
    urls = [link["url"] for link in links]
    assert urls == [f"/{ILIAD}/card:2:35/"]


@pytest.mark.parametrize(
    ("path", "endpoint", "version", "scheme", "chunk"),
    [
        (f"/{ILIAD}:2:35/", "reading_view", "perseus-grc2", None, "2:35"),
        (f"/{ILIAD}:2:35/_text/", "get_text_fragment", "perseus-grc2", None, "2:35"),
        (f"/{ILIAD}/card:2:35/", "reading_view_scheme", "perseus-grc2", "card", "2:35"),
        (
            f"/{ILIAD}/card:2:35/_text/",
            "get_text_fragment_scheme",
            "perseus-grc2",
            "card",
            "2:35",
        ),
        (f"/{ILIAD}:2.35/", "reading_view", "perseus-grc2", None, "2.35"),
    ],
)
def test_routes_split_at_the_first_passage_colon(
    monkeypatch, tmp_path, path, endpoint, version, scheme, chunk
):
    # Werkzeug's greedy string converter used to match "card:2:35" as
    # scheme "card:2", chunk "35" (and version "perseus-grc2:2" likewise).
    monkeypatch.setattr(config, "CORPORA_DIR", tmp_path / "empty-corpora")
    monkeypatch.setattr(config, "PROTO_DIR", tmp_path / "proto")
    adapter = create_app().url_map.bind("localhost")
    matched_endpoint, args = adapter.match(path)
    assert matched_endpoint == endpoint
    assert args["version"] == version
    assert args.get("scheme") == scheme
    assert args["chunk"] == chunk
