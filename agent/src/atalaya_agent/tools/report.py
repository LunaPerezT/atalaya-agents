"""Report tools of the coordinator (docs/02 §3.4, SEC-38, SEC-42).

- `submit_report_outline`: human approval point (`interrupt_on`). It only runs once a person
  approved or edited it; its result records the approved outline in the state.
- `save_report`: validates the final report (approved outline, mandatory sections, every
  citation exists in the run's source registry), renumbers citations [S1]..[Sn] and appends
  the source list.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.types import Command
from pydantic import Field

from atalaya_agent.core.prompts import PROMPT_VERSION
from atalaya_agent.tools.sources import CITATION, SourceRecord, cited_ids, clean_title

MAX_REPORT_CHARS = 60_000
_ANY_CITATION = re.compile(r"\[S[^\]\s]{0,20}\]")
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]*)[^)]*\)")
_RAW_HTML = re.compile(r"</?[A-Za-z!][^>]*>")


def neutralize_markdown(markdown: str) -> str:
    """Defense in depth for SEC-21/SEC-42 (the browser renderer is the primary control): no
    image ever auto-loads (it becomes a plain link) and raw HTML tags are dropped, also when
    the report is opened locally from out/."""
    markdown = _IMAGE.sub(
        lambda m: f"[imagen: {m.group(1) or 'sin título'}]({m.group(2)})", markdown
    )
    return _RAW_HTML.sub("", markdown)


class ReportRejectedError(ValueError):
    pass


def _clip(items: list[str]) -> list[str]:
    return [item.strip()[:400] for item in items if item.strip()]


@tool("submit_report_outline")
def submit_report_outline(
    outline: Annotated[
        list[str], Field(min_length=1, max_length=15, description="Índice: una línea por sección.")
    ],
    key_findings: Annotated[
        list[str], Field(min_length=1, max_length=8, description="Conclusiones clave.")
    ],
    runtime: ToolRuntime[Any, Any],
    open_questions: Annotated[
        list[str] | None, Field(max_length=6, description="Preguntas para la persona usuaria.")
    ] = None,
) -> Command[Any]:
    """Presenta el índice del informe, las conclusiones clave y las preguntas abiertas a la
    persona usuaria para su aprobación antes de redactar el informe final."""
    record = {
        "outline": _clip(outline),
        "key_findings": _clip(key_findings),
        "open_questions": _clip(open_questions or []),
        "status": "approved",
    }
    return Command(
        update={
            "outline": record,
            "messages": [
                ToolMessage(
                    content=(
                        "Índice aprobado por la persona usuaria (con sus posibles cambios). "
                        "Redacta ahora el informe final siguiendo la plantilla y llama a "
                        "save_report."
                    ),
                    tool_call_id=runtime.tool_call_id,
                )
            ],
        }
    )


def validate_and_render(
    *,
    title: str,
    markdown: str,
    sources: dict[str, SourceRecord],
    required_sections: tuple[str, ...],
    alternative_sections: tuple[str, ...] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """Return (final markdown, numbered sources) or raise ReportRejectedError.

    `alternative_sections` is a complete alternative template (e.g. "Análisis no procedente"
    when a companies-only skill meets a natural person): it is accepted only if the report has
    exactly those sections, and may have no citations."""
    problems: list[str] = []

    headings = [h.strip() for h in _HEADING.findall(markdown)]
    alternative = bool(alternative_sections) and headings == list(alternative_sections)
    missing = [s for s in required_sections if s not in headings]
    if alternative:
        pass
    elif missing:
        problems.append("faltan secciones obligatorias: " + "; ".join(missing))
    else:
        order = [headings.index(s) for s in required_sections]
        if order != sorted(order):
            problems.append("las secciones no siguen el orden de la plantilla")

    malformed = sorted({m for m in _ANY_CITATION.findall(markdown) if not CITATION.fullmatch(m)})
    if malformed:
        problems.append("citas con formato no válido: " + ", ".join(malformed[:10]))
    ids = cited_ids(markdown)
    if not ids and not alternative:
        problems.append("el informe no contiene ninguna cita")
    unknown = [i for i in ids if i not in sources]
    if unknown:
        problems.append("citas a fuentes inexistentes: " + ", ".join(unknown[:10]))
    if problems:
        raise ReportRejectedError("Informe rechazado: " + " | ".join(problems) + ".")

    numbering = {sid: n for n, sid in enumerate(ids, start=1)}
    body = CITATION.sub(lambda m: f"[S{numbering[m.group(1)]}]", neutralize_markdown(markdown))
    body = body.rstrip()
    numbered: list[dict[str, Any]] = []
    lines = ["", "", "## Fuentes", ""] if numbering else []
    for sid, n in numbering.items():
        record = sources[sid]
        numbered.append({"n": n, **record})
        # Titles come from external pages: plain text only (SEC-21/SEC-41).
        label = clean_title(record["title"]) or record["url"]
        lines.append(
            f"- [S{n}] {label} — <{record['url']}> (consultada {record['retrieved_at'][:10]})"
        )
    return body + "\n".join(lines) + "\n", numbered


def make_save_report(
    skill: str, required_sections: tuple[str, ...], *, alternative: tuple[str, ...] = ()
) -> Any:
    @tool("save_report")
    def save_report(
        title: Annotated[str, Field(min_length=3, max_length=200)],
        markdown: Annotated[
            str,
            Field(
                min_length=200,
                max_length=MAX_REPORT_CHARS,
                description="Informe completo en Markdown, con citas [Sxxxxxxxx].",
            ),
        ],
        runtime: ToolRuntime[Any, Any],
    ) -> Command[Any] | str:
        """Guarda el informe final. Comprueba que el índice fue aprobado, que están todas las
        secciones de la plantilla y que cada cita [Sxxxxxxxx] corresponde a una fuente real de
        esta ejecución. Si lo rechaza, corrige lo indicado y vuelve a llamarla."""
        state = runtime.state or {}
        outline = state.get("outline")
        if not outline or outline.get("status") != "approved":
            return "Informe rechazado: antes debes obtener la aprobación con submit_report_outline."
        try:
            final, numbered = validate_and_render(
                title=title,
                markdown=markdown,
                sources=state.get("sources") or {},
                required_sections=required_sections,
                alternative_sections=alternative,
            )
        except ReportRejectedError as exc:
            return str(exc)
        report = {
            "title": title.strip(),
            "markdown": final,
            "sources": numbered,
            "skill": skill,
            "prompt_version": PROMPT_VERSION,
        }
        return Command(
            update={
                "report": report,
                "messages": [
                    ToolMessage(
                        content=f"Informe guardado con {len(numbered)} fuentes citadas.",
                        tool_call_id=runtime.tool_call_id,
                    )
                ],
            }
        )

    return save_report
