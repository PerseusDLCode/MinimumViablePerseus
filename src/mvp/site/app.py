import json
import os

import markdown
from flask import (
    Flask,
    abort,
    redirect,
    render_template,
    send_from_directory,
    url_for,
)
from perseus_cts.commentary import links_for_passage
from perseus_cts.models import CTSCatalog
from perseus_cts.urn import passage_of
from werkzeug.routing import BaseConverter

from mvp.site import chunks, config
from mvp.site.abbreviations import (
    _build_abbreviation_page_entries,
    _build_citation_index,
    _load_gazetteer,
)
from mvp.site.catalog_tree import (
    _build_collections,
    _build_cts_urns,
    _build_urn_index,
    _collections_display_tree,
    _curated_source,
    _discover_corpora,
    _experimental_version_ids,
    _flatten_search_index,
    _version_id,
    _work_title,
    _xml_src_url,
)
from mvp.site.chunks import (
    _chunk_citation_range,
    _chunk_corresp_range,
    _chunk_end_line,
    _chunk_start_line,
    _work_urn_of,
)
from mvp.site.commentary import _build_commentary_groups
from mvp.site.new_alexandria import build_new_alexandria_index
from mvp.site.proto_pages import generate_proto_pages
from mvp.site.siblings import _build_sibling_data, _reading_view_url
from mvp.site.toc import _scheme_toggle_links, _toc_from_metadata


class NoColonConverter(BaseConverter):
    """A URL segment without "/" or ":", for a version id or scheme slug.

    Neither contains a colon, but a passage can ("2:35", from a
    citeStructure with delim=":"). Werkzeug's string converter is greedy and
    allows colons, so "/card:2:35/" would match as scheme "card:2", chunk
    "35". Excluding ":" here makes the passage start at the first colon."""

    regex = r"[^/:]+"


def create_app(
    test_config=None,
    collections_override: list[dict] | None = None,
    urn_index_override: dict[str, list[dict]] | None = None,
):
    """Build the Flask app.

    collections_override/urn_index_override let a `--mode global-only` build
    (see mvp.site.build.build()) serve /collections/ and /urn-index.json
    from manifests merged across corpora instead of computing them from
    CORPORA_DIR/PROTO_DIR — that build has no corpus data checked out at
    all, just manifest.json files. Both are None in normal (non-split)
    operation, which is unchanged from before this parameter existed.
    """
    app = Flask(
        __name__,
        static_url_path=None,
        static_host=None,
        static_folder="static",
        host_matching=False,
        subdomain_matching=False,
        template_folder="templates",
        instance_path=None,
        instance_relative_config=True,
        root_path=None,
    )
    app.url_map.converters["nocolon"] = NoColonConverter

    app.config.from_mapping(SECRET_KEY=os.getenv("FLASK_APP_SECRET_KEY", "dev"))

    if test_config is None:
        app.config.from_pyfile("config.py", silent=True)
    else:
        app.config.from_mapping(test_config)

    try:
        os.makedirs(app.instance_path)
    except OSError:
        pass

    corpora = _discover_corpora(config.CORPORA_DIR)

    catalog = CTSCatalog([c.root for c in corpora])
    app.catalog = catalog  # ty: ignore[unresolved-attribute]
    experimental = _experimental_version_ids(config.CORPORA_DIR, catalog)
    app.experimental = experimental  # ty: ignore[unresolved-attribute]

    # A CTS URN's passage, colons included (see perseus_cts.urn).
    app.add_template_filter(passage_of, "passage")

    @app.template_global()
    def is_experimental(urn: str) -> bool:
        """Whether a version URN comes from an experimental (OCR) source."""
        return _version_id(urn) in experimental

    @app.template_global()
    def curated_source(urn: str) -> str | None:
        """A version's Perseus/First1KGreek badge label, if it has one."""
        return None if is_experimental(urn) else _curated_source(urn)

    generate_proto_pages(config.PROTO_DIR, corpora, catalog=catalog)
    app.new_alexandria = build_new_alexandria_index(  # ty: ignore[unresolved-attribute]
        config.NEW_ALEXANDRIA_DIR
    )

    @app.get("/llms.txt")
    def llms_txt():
        with open(config.LLMS_TXT, encoding="utf-8") as f:
            return f.read(), 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.get("/urn-index.json")
    def urn_index():
        data = (
            urn_index_override
            if urn_index_override is not None
            else _build_urn_index(config.PROTO_DIR, catalog)
        )
        return data, 200, {"Content-Type": "application/json"}

    @app.get("/citation-index.json")
    def citation_index():
        data = (
            urn_index_override
            if urn_index_override is not None
            else _build_urn_index(config.PROTO_DIR, catalog)
        )
        index = _build_citation_index(_load_gazetteer(), data, catalog)
        return index, 200, {"Content-Type": "application/json"}

    @app.get("/abbreviations/")
    def get_abbreviations():
        data = (
            urn_index_override
            if urn_index_override is not None
            else _build_urn_index(config.PROTO_DIR, catalog)
        )
        index = _build_citation_index(_load_gazetteer(), data, catalog)
        entries = _build_abbreviation_page_entries(index, data)
        return (
            render_template("abbreviations.html.jinja", entries=entries),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get("/")
    def index():
        with open(config.FUNDING_MARKDOWN, encoding="utf-8") as f:
            funding_markdown = markdown.markdown(f.read())

        with open(config.NEWS_MARKDOWN, encoding="utf-8") as f:
            news_markdown = markdown.markdown(f.read())

        return (
            render_template(
                "index.html.jinja",
                funding_markdown=funding_markdown,
                news_markdown=news_markdown,
            ),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get("/collections/")
    def get_collections():
        collections = (
            collections_override
            if collections_override is not None
            else _build_collections(config.PROTO_DIR, catalog, experimental)
        )
        return (
            render_template(
                "collections.html.jinja",
                collections=_collections_display_tree(collections),
            ),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    def _collections_with_hrefs() -> list[dict]:
        """The collections tree with every version's first-page ``href`` resolved.

        A global build's collections_override already carries hrefs (see
        _build_corpus_manifest); a full build resolves them here, which
        needs the request context these routes run in.
        """
        if collections_override is not None:
            return collections_override
        collections = _build_collections(config.PROTO_DIR, catalog, experimental)
        for corpus in collections:
            for textgroup in corpus["textgroups"]:
                for work in textgroup["works"]:
                    for version in work["versions"]:
                        version["href"] = url_for(
                            "reading_view", **version["first_chunk_kwargs"]
                        )
        return collections

    @app.get("/collections/search-index.json")
    def get_collections_search_index():
        return (
            _flatten_search_index(_collections_with_hrefs()),
            200,
            {"Content-Type": "application/json"},
        )

    @app.get("/cts-urns.json")
    def get_cts_urns():
        """Every deployed version URN -> its first page (see _build_cts_urns)."""
        return (
            _build_cts_urns(_collections_with_hrefs()),
            200,
            {"Content-Type": "application/json"},
        )

    def _render_markdown_page(markdown_path, page_title):
        with open(markdown_path, encoding="utf-8") as f:
            markdown_content = markdown.markdown(f.read())

        return (
            render_template(
                "markdown.html.jinja",
                markdown_content=markdown_content,
                page_title=page_title,
            ),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get("/about/")
    def get_about():
        return _render_markdown_page(config.ABOUT_MARKDOWN, "About")

    @app.get("/grants/")
    def get_grants():
        return _render_markdown_page(config.GRANTS_MARKDOWN, "Grants")

    @app.get("/help/")
    def get_help():
        return _render_markdown_page(config.HELP_MARKDOWN, "Help")

    @app.get("/history/")
    def get_history():
        return _render_markdown_page(config.HISTORY_MARKDOWN, "History")

    @app.get("/open-source/")
    def get_open_source():
        return _render_markdown_page(config.OPEN_SOURCE_MARKDOWN, "Open Source")

    @app.get("/research/")
    def get_research():
        return _render_markdown_page(config.RESEARCH_MARKDOWN, "Research")

    @app.get("/search/")
    def get_search():
        return (
            render_template(
                "search.html.jinja",
                search_config={"indexUrl": config.SEARCH_INDEX_URL},
            ),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    if config.SEARCH_INDEX_DIR is not None:
        # Dev-only stand-in for nginx's /search-index/ location. Werkzeug
        # answers Range requests for conditional responses, which is all
        # sql.js-httpvfs needs. No freezer generator yields this rule, so
        # it never ends up in a build.
        @app.get(f"{config.SEARCH_INDEX_URL}<path:filename>")
        def get_search_index_file(filename):
            return send_from_directory(
                config.SEARCH_INDEX_DIR, filename, conditional=True, max_age=0
            )

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        "/chunks.json"
    )
    def get_chunk_index(corpus, textgroup, work, version):
        # This site is frozen to static files: a passage citation only
        # resolves if some chunk's own cts_urn equals it exactly, and
        # chunking granularity varies per work (a whole scene, a single
        # line, a book.chapter.section leaf, ...). A citation typed by a
        # reader (or parsed out of an abbreviation lookup) very often
        # names a coarser passage than any single chunk -- e.g. "Thuc. 5.4"
        # names a chapter, but Thucydides is chunked at the section level
        # ("5.4.1", "5.4.2", ...). This endpoint ships just the sorted
        # list of this version's chunk passages (no titles/filenames) so a
        # client can find the right chunk to land on, the same way
        # mvp.site.toc._find_chunk_for_line does server-side for internal
        # navigation.
        index_file = (
            config.PROTO_DIR / corpus / textgroup / work / version / "index.json"
        )
        if not index_file.exists():
            abort(404)
        with open(index_file, encoding="utf-8") as f:
            chunks = json.load(f).get("chunks") or []
        passages = [passage_of(c["cts_urn"]) for c in chunks]
        return passages, 200, {"Content-Type": "application/json"}

    def _redirect_to_first_chunk(corpus, textgroup, work, version, scheme, index_file):
        if not index_file.exists():
            abort(404)

        with open(index_file, encoding="utf-8") as f:
            work_index = json.load(f)

        chunk_list = work_index.get("chunks")
        if not chunk_list:
            abort(404)

        passage = passage_of(chunk_list[0]["cts_urn"])

        route_kwargs = {
            "corpus": corpus,
            "textgroup": textgroup,
            "work": work,
            "version": version,
            "chunk": passage,
        }
        if scheme:
            route_kwargs["scheme"] = scheme
        return redirect(
            url_for("reading_view_scheme" if scheme else "reading_view", **route_kwargs)
        )

    @app.get("/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>/")
    def get_first_chunk(corpus, textgroup, work, version):
        index_file = (
            config.PROTO_DIR / corpus / textgroup / work / version / "index.json"
        )
        return _redirect_to_first_chunk(
            corpus, textgroup, work, version, None, index_file
        )

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        "/<nocolon:scheme>/"
    )
    def get_first_scheme_chunk(corpus, textgroup, work, version, scheme):
        index_file = (
            config.PROTO_DIR
            / corpus
            / textgroup
            / work
            / version
            / scheme
            / "index.json"
        )
        return _redirect_to_first_chunk(
            corpus, textgroup, work, version, scheme, index_file
        )

    def _render_nav_fragment(corpus, textgroup, work, version, scheme=None):
        version_dir = config.PROTO_DIR / corpus / textgroup / work / version
        data_dir = version_dir / scheme if scheme else version_dir

        toc = _toc_from_metadata(
            data_dir / "metadata.json", corpus, textgroup, work, version, scheme
        )

        return (
            render_template("nav_fragment.html.jinja", toc=toc),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>/_toc/"
    )
    def get_nav_fragment(corpus, textgroup, work, version):
        return _render_nav_fragment(corpus, textgroup, work, version)

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        "/<nocolon:scheme>/_toc/"
    )
    def get_nav_fragment_scheme(corpus, textgroup, work, version, scheme):
        return _render_nav_fragment(corpus, textgroup, work, version, scheme=scheme)

    def _load_chunk(corpus, textgroup, work, version, chunk, scheme=None):
        """Parse the chunk a reading-view URL names, or abort(404)."""
        version_dir = config.PROTO_DIR / corpus / textgroup / work / version
        data_dir = version_dir / scheme if scheme else version_dir

        index_file = data_dir / "index.json"
        if not index_file.exists():
            abort(404)

        with open(index_file, encoding="utf-8") as f:
            work_index = json.load(f)

        urn = f"urn:cts:{corpus}:{textgroup}.{work}.{version}:{chunk}"
        chunk_entry = next(
            (c for c in work_index["chunks"] if c["cts_urn"] == urn),
            None,
        )
        if chunk_entry is None:
            abort(404)

        chunk_file = data_dir / chunk_entry["file"]
        if not chunk_file.exists():
            abort(404)

        return chunks._parse_chunk(chunk_file)

    def _render_text_fragment(corpus, textgroup, work, version, chunk, scheme=None):
        chunk_obj, _pub_info = _load_chunk(
            corpus, textgroup, work, version, chunk, scheme
        )
        return (
            render_template("text_fragment.html.jinja", chunk=chunk_obj),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    # A chunk's rendered text alone, which reading.html.jinja fetches to
    # show this chunk as a sibling edition/translation of another version's
    # passage (see siblings._SiblingPassage) instead of inlining it there.
    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        ":<path:chunk>/_text/"
    )
    def get_text_fragment(corpus, textgroup, work, version, chunk):
        return _render_text_fragment(corpus, textgroup, work, version, chunk)

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        "/<nocolon:scheme>:<path:chunk>/_text/"
    )
    def get_text_fragment_scheme(corpus, textgroup, work, version, scheme, chunk):
        return _render_text_fragment(
            corpus, textgroup, work, version, chunk, scheme=scheme
        )

    def _render_reading_view(corpus, textgroup, work, version, chunk, scheme=None):
        version_dir = config.PROTO_DIR / corpus / textgroup / work / version
        urn = f"urn:cts:{corpus}:{textgroup}.{work}.{version}:{chunk}"
        chunk_obj, pub_info = _load_chunk(
            corpus, textgroup, work, version, chunk, scheme
        )
        nav_route_kwargs = {
            "corpus": corpus,
            "textgroup": textgroup,
            "work": work,
            "version": version,
        }
        if scheme:
            nav_route_kwargs["scheme"] = scheme
        nav_fragment_url = url_for(
            "get_nav_fragment_scheme" if scheme else "get_nav_fragment",
            **nav_route_kwargs,
        )

        prev_url = (
            _reading_view_url(
                corpus,
                textgroup,
                work,
                version,
                passage_of(chunk_obj.prev_urn),
                scheme,
            )
            if chunk_obj.prev_urn
            else None
        )
        next_url = (
            _reading_view_url(
                corpus,
                textgroup,
                work,
                version,
                passage_of(chunk_obj.next_urn),
                scheme,
            )
            if chunk_obj.next_urn
            else None
        )
        current_line = _chunk_start_line(chunk_obj.cts_urn)
        current_end = _chunk_end_line(chunk_obj.cts_urn)
        scheme_links = _scheme_toggle_links(
            version_dir,
            corpus,
            textgroup,
            work,
            version,
            scheme,
            current_line,
        )

        # e.g. urn:cts:greekLit:tlg0003.tlg001.perseus-grc2
        base_urn = chunk_obj.base_urn
        work_base_urn = base_urn.rsplit(".", 1)[0]  # drop version component

        # A commentary's own citeStructure (e.g. Roman-numeral chapters)
        # commonly diverges from the citation scheme of the work it's
        # about, so its raw cts_urn can't be range-compared against that
        # work's editions/translations for sibling alignment. Prefer each
        # element's `corresp` (already expressed in the target work's own
        # scheme) when present, falling back to the commentary's own
        # numbering only when no corresp is available for this chunk.
        sibling_line, sibling_end = current_line, current_end
        if chunk_obj.about_urn:
            about_work_urn = _work_urn_of(chunk_obj.about_urn)
            corresp_range = _chunk_corresp_range(chunk_obj, about_work_urn)
            if corresp_range is not None:
                sibling_line = _chunk_start_line(corresp_range)
                sibling_end = _chunk_end_line(corresp_range)

        sibling_data = _build_sibling_data(
            corpus,
            textgroup,
            work,
            version,
            chunk,
            sibling_line,
            sibling_end,
            catalog,
            base_urn,
            scheme=scheme,
            about_urn=chunk_obj.about_urn,
        )
        # Experimental siblings sort below curated ones (stable, so each
        # group keeps the catalog's own order).
        for key in ("edition_chunks", "translation_chunks"):
            sibling_data[key].sort(key=lambda result: is_experimental(result[0].urn))

        citation_range = _chunk_citation_range(chunk_obj)
        commentary = links_for_passage(catalog, work_base_urn, citation_range)
        commentary_groups = _build_commentary_groups(commentary, catalog)
        new_alexandria_groups = app.new_alexandria.entries_for_passage(
            work_base_urn, citation_range
        )
        work_title = _work_title(catalog, work_base_urn, fallback=f"{textgroup}.{work}")

        return (
            render_template(
                "reading.html.jinja",
                catalog_record_uri=f"http://catalog.perseus.org/catalog/{base_urn}",
                chunk=chunk_obj,
                citation_uri=f"http://catalog.perseus.org/citations/{chunk_obj.cts_urn}",
                commentary_groups=commentary_groups,
                commentary_warnings=commentary.warnings,
                current_urn=urn,
                document_id=f"{textgroup}.{work}.{version}",
                language_labels=config._LANGUAGE_LABELS,
                morph_url=config.MORPH_URL,
                nav_fragment_url=nav_fragment_url,
                new_alexandria_groups=new_alexandria_groups,
                next_url=next_url,
                prev_url=prev_url,
                pub_info=pub_info,
                scheme_links=scheme_links,
                sibling_data=sibling_data,
                text_uri=f"http://catalog.perseus.org/texts/{base_urn}",
                textgroup_urn=f"urn:cts:{corpus}:{textgroup}",
                work_title=work_title,
                work_uri=f"http://catalog.perseus.org/texts/{work_base_urn}",
                work_urn=f"urn:cts:{corpus}:{textgroup}.{work}",
                xml_src_url=_xml_src_url(pub_info),
            ),
            200,
            {"Content-Type": "text/html; charset=utf-8"},
        )

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        ":<path:chunk>/"
    )
    def reading_view(corpus, textgroup, work, version, chunk):
        return _render_reading_view(corpus, textgroup, work, version, chunk)

    @app.get(
        "/urn:cts:<path:corpus>:<path:textgroup>.<path:work>.<nocolon:version>"
        "/<nocolon:scheme>:<path:chunk>/"
    )
    def reading_view_scheme(corpus, textgroup, work, version, scheme, chunk):
        return _render_reading_view(
            corpus, textgroup, work, version, chunk, scheme=scheme
        )

    return app


def main():
    app = create_app()

    app.run(debug=True)

    return app
