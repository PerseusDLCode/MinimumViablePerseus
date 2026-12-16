# tests/test_chunking.py
#
# Tests for the chunk-alignment logic in mvp.site.chunks: given a passage
# citation from one chunking scheme (e.g. Perseus "card" numbers), find the
# corresponding chunk in a sibling version that may be chunked at a
# different granularity (e.g. scene-based line ranges).
#
# _chunk_start_line and _find_chunk_for_line are private but are the core
# logic fixed by the card/translation-alignment bug: card chunking used to
# fall back to raw positional indexing across chunk lists of very different
# density, landing on unrelated passages (see mvp.site.siblings._build_sibling_data).

from __future__ import annotations

from perseus_cts.urn import passage_of, version_urn_of

from mvp.site.chunks import (
    _Chunk,
    _chunk_citation_range,
    _chunk_corresp_range,
    _chunk_distance,
    _chunk_start_line,
    _corresp_citation,
    _find_chunk_for_line,
    _find_nearest_chunk,
    _work_urn_of,
)

# ---------------------------------------------------------------------------
# _chunk_start_line
# ---------------------------------------------------------------------------


class TestChunkStartLine:
    """Parsing a chunk's passage citation into a sortable key."""

    def test_card_level_single_line_number(self):
        urn = "urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:94"
        assert _chunk_start_line(urn) == (94,)

    def test_scene_level_line_range_uses_start(self):
        """A range citation ("94-140") contributes only its start line."""
        urn = "urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:94-140"
        assert _chunk_start_line(urn) == (94,)

    def test_dotted_book_and_line_citation(self):
        """Each dot-separated component contributes its own leading integer,
        so book/line citations sort correctly across book rollovers."""
        urn = "urn:cts:latinLit:phi0448.phi001.perseus-lat1:2.1"
        assert _chunk_start_line(urn) == (2, 1)

    def test_letter_suffix_is_ignored(self):
        urn = "urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1a"
        assert _chunk_start_line(urn) == (1,)

    def test_non_integer_citation_does_not_raise(self):
        """Unexpected input (no leading digits) contributes 0 rather than
        raising, per the _chunk_start_line docstring."""
        urn = "urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:pr"
        assert _chunk_start_line(urn) == (0,)

    def test_book_rollover_sorts_correctly(self):
        """ "2.1" must sort after "1.93", unlike naive whole-string parsing."""
        end_of_book_one = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1.93")
        start_of_book_two = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:2.1")
        assert end_of_book_one < start_of_book_two


# ---------------------------------------------------------------------------
# _chunk_citation_range
# ---------------------------------------------------------------------------


def _el(
    n: str | None = None,
    children: list[dict] | None = None,
    tagname: str | None = None,
    type: str | None = None,
) -> dict:
    """Build a TEIParser-shaped element dict (see kodon_py.tei_parser).

    Only elements carrying their own ``n`` (e.g. a bare ``<l n="49">``, with
    no ``type`` attribute) are citable leaves; wrapper elements like ``div``
    or ``sp`` have no ``n`` of their own here, matching real parsed output.
    ``tagname``/``type`` let a test build a ``<div type="strophe" n="...">``
    lyric-subdivision wrapper, which does carry its own (unrelated) ``n``.
    """
    el = {"children": children or []}
    if n is not None:
        el["n"] = n
    if tagname is not None:
        el["tagname"] = tagname
    if type is not None:
        el["type"] = type
    return el


def _card_chunk(cts_urn: str, elements: list[dict]) -> _Chunk:
    return _Chunk(
        cts_urn=cts_urn,
        prev_urn=None,
        next_urn=None,
        title="",
        base_urn=version_urn_of(cts_urn),
        language="grc",
        elements=elements,
    )


class TestChunkCitationRange:
    """A card's cts_urn only carries its first milestone's citation (see
    perseus_cts.cts_resolver._milestone_chunks); this recovers the true span
    from the chunk's own rendered elements, which is what commentary lookup
    (links_for_passage) must be given instead of the raw cts_urn/chunk to
    surface commentary for every line in a multi-line card."""

    BASE = "urn:cts:greekLit:tlg0011.tlg001.perseus-grc2"

    def test_single_line_card_returns_that_line(self):
        chunk = _card_chunk(
            f"{self.BASE}:49",
            [_el(children=[_el("49", [_el(children=[])])])],
        )
        assert _chunk_citation_range(chunk) == "49"

    def test_multi_line_card_spans_every_rendered_line(self):
        """Regression test: a card whose cts_urn is stamped "49" but whose
        elements actually include lines 49-51 (e.g. split dialogue across a
        speaker change) must report the full range, not just "49" — mirrors
        Trachiniae card 1, whose <milestone unit="card" n="1"/> is followed
        by <l n="1">..<l n="48"> before the next card milestone."""
        chunk = _card_chunk(
            f"{self.BASE}:49",
            [
                _el(
                    children=[  # e.g. a <div>/<sp> wrapper with no n of its own
                        _el("49"),
                        _el("50"),
                        _el("51"),
                    ]
                ),
            ],
        )
        assert _chunk_citation_range(chunk) == "49-51"

    def test_strophe_div_n_is_not_read_as_a_line_number(self):
        """Regression test: a choral scene's <div type="strophe" n="1">
        restarts its own local counter per metrical unit, independent of the
        play's continuous line numbering (see Sophocles' Electra, whose
        <div n="1" type="strophe"> immediately follows <milestone unit="card"
        n="121">). That "1" must not be read as a citable line — it used to
        win the min() comparison against the real lines (121, 122, ...),
        corrupting the range to "1-122" and pulling in every commentary note
        from the start of the play instead of just this scene's."""
        chunk = _card_chunk(
            f"{self.BASE}:121",
            [
                _el(
                    tagname="div",
                    type="strophe",
                    n="1",
                    children=[
                        _el("121", tagname="l"),
                        _el("122", tagname="l"),
                    ],
                ),
            ],
        )
        assert _chunk_citation_range(chunk) == "121-122"

    def test_no_citable_elements_falls_back_to_cts_urn(self):
        chunk = _card_chunk(f"{self.BASE}:49", [_el(children=[_el()])])
        assert _chunk_citation_range(chunk) == "49"


# ---------------------------------------------------------------------------
# _work_urn_of / _corresp_citation / _chunk_corresp_range
# ---------------------------------------------------------------------------


class TestWorkUrnOf:
    def test_strips_version_component(self):
        urn = "urn:cts:latinLit:phi0474.phi016.perseus-lat2"
        assert _work_urn_of(urn) == "urn:cts:latinLit:phi0474.phi016"

    def test_bare_work_urn_is_unchanged(self):
        urn = "urn:cts:latinLit:phi0474.phi016"
        assert _work_urn_of(urn) == "urn:cts:latinLit:phi0474.phi016"

    def test_strips_trailing_citation_range(self):
        urn = "urn:cts:latinLit:phi0474.phi013:2"
        assert _work_urn_of(urn) == "urn:cts:latinLit:phi0474.phi013"


class TestCorrespCitation:
    ABOUT = "urn:cts:latinLit:phi0474.phi016"

    def test_matching_work_returns_citation(self):
        value = f"{self.ABOUT}:1"
        assert _corresp_citation(value, self.ABOUT) == "1"

    def test_subrange_about_matches_whole_work_corresp(self):
        """A commentary whose <ti:about> names a specific subrange (e.g.
        "phi0474.phi013:2", one actio of a multi-part speech) still matches
        a corresp naming the work more broadly, and vice versa -- mirrors
        perseus_cts.commentary._urns_overlap's prefix-in-either-direction
        matching."""
        about = "urn:cts:latinLit:phi0474.phi013:2"
        value = "urn:cts:latinLit:phi0474.phi013:45"
        assert _corresp_citation(value, _work_urn_of(about)) == "45"

    def test_non_cts_value_returns_none(self):
        assert _corresp_citation("1.51", self.ABOUT) is None

    def test_unrelated_work_returns_none(self):
        value = "urn:cts:greekLit:tlg0003.tlg001:1"
        assert _corresp_citation(value, self.ABOUT) is None


class TestChunkCorrespRange:
    """A commentary's own citeStructure often doesn't share the citation
    scheme of the work it comments on (e.g. Roman-numeral chapters vs. a
    flat arabic section count), so aligning its sibling editions/
    translations must use each element's `corresp` -- already expressed in
    the target work's own scheme -- rather than the commentary's own
    cts_urn (see _build_sibling_data / app._render_reading_view)."""

    ABOUT_WORK = "urn:cts:latinLit:phi0474.phi016"
    BASE = "urn:cts:latinLit:sec00009.sec006.perseus-eng1"

    def test_single_corresp_value(self):
        chunk = _card_chunk(
            f"{self.BASE}:I.1",
            [_el(children=[{"corresp": f"{self.ABOUT_WORK}:1", "children": []}])],
        )
        assert _chunk_corresp_range(chunk, self.ABOUT_WORK) == "1"

    def test_spans_multiple_corresp_values(self):
        chunk = _card_chunk(
            f"{self.BASE}:I.1-4",
            [
                _el(
                    children=[
                        {"corresp": f"{self.ABOUT_WORK}:1", "children": []},
                        {"corresp": f"{self.ABOUT_WORK}:4", "children": []},
                    ]
                )
            ],
        )
        assert _chunk_corresp_range(chunk, self.ABOUT_WORK) == "1-4"

    def test_no_corresp_returns_none(self):
        """No element carries a matching corresp -- callers fall back to
        the commentary's own (possibly mismatched) citation numbering."""
        chunk = _card_chunk(f"{self.BASE}:I.1", [_el(children=[_el("1")])])
        assert _chunk_corresp_range(chunk, self.ABOUT_WORK) is None


# ---------------------------------------------------------------------------
# _find_chunk_for_line
# ---------------------------------------------------------------------------


def _chunk(urn: str) -> dict:
    return {"cts_urn": urn, "file": f"{passage_of(urn)}.html"}


class TestFindChunkForLine:
    """Finding the chunk with the greatest start line at or before a target."""

    SCENE_CHUNKS = [
        _chunk("urn:cts:greekLit:tlg0011.tlg001.perseus-eng3:1-93"),
        _chunk("urn:cts:greekLit:tlg0011.tlg001.perseus-eng3:94-140"),
        _chunk("urn:cts:greekLit:tlg0011.tlg001.perseus-eng3:141-495"),
        _chunk("urn:cts:greekLit:tlg0011.tlg001.perseus-eng3:497-530"),
    ]

    CARD_CHUNKS = [
        _chunk(f"urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:{n}")
        for n in (1, 90, 94, 95, 100)
    ]

    def test_card_number_lands_in_containing_scene(self):
        """The bug this guards against: a card-94 citation must resolve to
        the scene chunk starting at line 94, not one far downstream."""
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:94")
        result = _find_chunk_for_line(self.SCENE_CHUNKS, target)
        assert result["cts_urn"].endswith(":94-140")

    def test_line_mid_scene_lands_in_containing_scene(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:200")
        result = _find_chunk_for_line(self.SCENE_CHUNKS, target)
        assert result["cts_urn"].endswith(":141-495")

    def test_exact_start_line_match(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:497")
        result = _find_chunk_for_line(self.SCENE_CHUNKS, target)
        assert result["cts_urn"].endswith(":497-530")

    def test_line_before_first_chunk_returns_none(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:0")
        assert _find_chunk_for_line(self.SCENE_CHUNKS, target) is None

    def test_card_level_chunks_match_by_exact_line(self):
        """Card chunks are dense (one line per chunk), so the nearest
        at-or-before match should be exact when the line itself is a chunk."""
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:94")
        result = _find_chunk_for_line(self.CARD_CHUNKS, target)
        assert result["cts_urn"].endswith(":94")

    def test_card_level_chunk_between_cards_falls_back(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:92")
        result = _find_chunk_for_line(self.CARD_CHUNKS, target)
        assert result["cts_urn"].endswith(":90")

    def test_empty_chunk_list_returns_none(self):
        assert _find_chunk_for_line([], _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1")) is None


# ---------------------------------------------------------------------------
# _find_nearest_chunk
# ---------------------------------------------------------------------------


class TestFindNearestChunk:
    """Finding the chunk whose start is closest to a target, before or after.

    Used to align sibling editions/translations by citation value rather
    than raw chunk position (see _build_sibling_data): the aligned passage
    is whichever sibling chunk is nearest overall, not merely the nearest
    preceding one.
    """

    SCENE_CHUNKS = TestFindChunkForLine.SCENE_CHUNKS
    CARD_CHUNKS = TestFindChunkForLine.CARD_CHUNKS

    def test_target_closer_to_following_chunk(self):
        """93 is 3 lines after the 90-card but only 1 before the 94-card."""
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:93")
        result = _find_nearest_chunk(self.CARD_CHUNKS, target)
        assert result["cts_urn"].endswith(":94")

    def test_target_closer_to_preceding_chunk(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:91")
        result = _find_nearest_chunk(self.CARD_CHUNKS, target)
        assert result["cts_urn"].endswith(":90")

    def test_tie_prefers_earlier_chunk(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:92")
        result = _find_nearest_chunk(self.CARD_CHUNKS, target)
        assert result["cts_urn"].endswith(":90")

    def test_target_before_first_chunk_lands_on_first(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:0")
        result = _find_nearest_chunk(self.SCENE_CHUNKS, target)
        assert result["cts_urn"].endswith(":1-93")

    def test_target_after_last_chunk_lands_on_last(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:9999")
        result = _find_nearest_chunk(self.SCENE_CHUNKS, target)
        assert result["cts_urn"].endswith(":497-530")

    def test_empty_chunk_list_returns_none(self):
        assert _find_nearest_chunk([], _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1")) is None

    # Book.chapter.section works (e.g. Thucydides) mix chunk granularities
    # across sibling versions: some are chunked per-chapter ("1.50"), others
    # per-section ("1.50.3"). Modeled on real proto-page data.
    CHAPTER_CHUNKS = [
        _chunk(f"urn:cts:greekLit:tlg0003.tlg001.1st1K-fre1:1.{n}")
        for n in (49, 50, 51)
    ]

    def test_mid_chapter_section_aligns_to_containing_chapter(self):
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1.50.3")
        result = _find_nearest_chunk(self.CHAPTER_CHUNKS, target)
        assert result["cts_urn"].endswith(":1.50")

    def test_last_section_of_chapter_stays_in_that_chapter(self):
        """A high section number must not tip the match into the next
        chapter: the book/chapter components dominate distance (see
        _chunk_distance), so within-chapter section offset never outweighs
        a chapter-level difference."""
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1.50.9")
        result = _find_nearest_chunk(self.CHAPTER_CHUNKS, target)
        assert result["cts_urn"].endswith(":1.50")

    def test_coarser_chunk_aligns_into_first_section_of_finer_sibling(self):
        """The reverse direction: a chapter-level citation (e.g. from a
        French translation) aligning into a section-chunked sibling (e.g.
        the Greek text) should land on that chapter's first section."""
        section_chunks = [
            _chunk(f"urn:cts:greekLit:tlg0003.tlg001.perseus-grc2:1.50.{n}")
            for n in (1, 2, 3)
        ] + [_chunk("urn:cts:greekLit:tlg0003.tlg001.perseus-grc2:1.51.1")]
        target = _chunk_start_line("urn:cts:greekLit:tlg0011.tlg001.perseus-grc2:1.50")
        result = _find_nearest_chunk(section_chunks, target)
        assert result["cts_urn"].endswith(":1.50.1")


# ---------------------------------------------------------------------------
# _chunk_distance
# ---------------------------------------------------------------------------


class TestChunkDistance:
    def test_higher_order_component_outweighs_lower(self):
        """Being off by one book always outranks any within-book line
        difference, matching how hierarchical citations are ordered."""
        same_book_far_line = _chunk_distance((1, 1), (1, 93))
        next_book_same_line = _chunk_distance((1, 1), (2, 1))
        assert same_book_far_line < next_book_same_line

    def test_pads_mismatched_depth(self):
        assert _chunk_distance((1,), (1, 5)) == (0, 5)
