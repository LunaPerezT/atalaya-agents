"""Source titles come from external pages: plain text only (SEC-21, SEC-41). Cases taken from
the first real run (Indra Sistemas, 2026-10-31)."""

from __future__ import annotations

from atalaya_agent.tools.report import validate_and_render
from atalaya_agent.tools.sources import (
    TITLE_LIMIT,
    clean_title,
    make_source,
    merge_sources,
    source_id_for,
    title_from_markdown,
)

LOGO_LINE = (
    "[![Logo](/cms-content/2025/06/indra-group-logo.svg)](/es)"
    "[![Logo](/cms-content/2025/06/indra-group-logo-dark.svg)](/es)"
)


def test_logo_markdown_never_becomes_a_title() -> None:
    page = f"{LOGO_LINE}\n\n# Indra Group cierra la adquisición de Hispasat\n\nTexto…"
    assert title_from_markdown(page) == "Indra Group cierra la adquisición de Hispasat"
    assert "![" not in clean_title(LOGO_LINE)


def test_first_meaningful_line_when_there_is_no_heading() -> None:
    page = f"{LOGO_LINE}\n[Ir al contenido](#main-content)\nCronología de la guerra en Indra\n"
    assert title_from_markdown(page) == "Ir al contenido"
    assert title_from_markdown(LOGO_LINE) == ""


def test_long_pdf_first_line_drops_contacts_and_is_truncated() -> None:
    raw = (
        "1 Relaciones con Inversores +34.91.480.98.00 irindra@indra.es Comunicación y Relación "
        "con los Medios +34.91.480.97.05 indraprensa@indracompany.com Results for the financial "
        "year 2025 INDRA GROUP EXCEEDS ALL ITS TARGETS FOR 2025 AND SETS TARGETS FOR 2026"
    )
    title = clean_title(raw)
    assert "@" not in title and "+34" not in title
    assert len(title) <= TITLE_LIMIT


def test_merge_keeps_a_good_search_title_when_the_page_has_none() -> None:
    url = "https://a.example/"
    hit = make_source(url=url, title="Título del buscador", kind="search", content="s")
    page = make_source(url=url, title=LOGO_LINE, kind="page", content="p")
    merged = merge_sources({hit["id"]: hit}, {page["id"]: page})
    assert merged[source_id_for(url)]["title"] == "Título del buscador"
    assert merged[source_id_for(url)]["kind"] == "page"


def test_rendered_source_list_has_no_markdown_images() -> None:
    url = "https://a.example/"
    record = make_source(url=url, title="ok", kind="page", content="p")
    record["title"] = LOGO_LINE  # an old record stored before the fix
    sections = ("Uno",)
    md = f"# T\n\n## Uno\nDato [{record['id']}].\n" + "relleno " * 40
    final, _ = validate_and_render(
        title="T", markdown=md, sources={record["id"]: record}, required_sections=sections
    )
    fuentes = final.split("## Fuentes", 1)[1]
    assert "![" not in fuentes
    assert f"<{url}>" in fuentes  # the autolink we add ourselves is kept
