"""Demo mode (development only, `ATALAYA_DEMO_MODE=true`): a rule-based chat model and a
fictitious search provider, so the whole service (API, events, database, approval) can be
exercised end to end without keys or cost. Never enabled in production (settings validator).

The model decides from the conversation alone, so parallel subagents can share it:
- coordinator: plan -> two subagents -> outline for approval -> report -> done;
- subagent: one search -> answer with citations.
Reasoning is streamed as thinking blocks so the X-ray view has something to show.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from atalaya_agent.tools.provider import PageContent, SearchHit, SearchTopic
from atalaya_agent.tools.registry import REQUIRED_SECTIONS
from atalaya_agent.tools.sources import source_id_for

DEMO_MODEL_NAME = "demo-guionizado"
DEMO_URLS = (
    "https://demo.atalaya.example/empresa",
    "https://demo.atalaya.example/noticias/2026",
    "https://demo.atalaya.example/cuentas-anuales",
)
DEMO_IDS = tuple(source_id_for(url) for url in DEMO_URLS)
_ids = itertools.count(1)


class DemoSearchProvider:
    """Fictitious results for any query (no network)."""

    async def search(
        self,
        *,
        query: str,
        max_results: int,
        topic: SearchTopic,
        start_date: str | None,
        include_domains: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        await asyncio.sleep(0.2)
        return [
            SearchHit(
                url=DEMO_URLS[0],
                title="Web corporativa (demostración)",
                snippet=f"Resultado ficticio para «{query[:80]}»: actividad y sedes.",
            ),
            SearchHit(
                url=DEMO_URLS[1],
                title="Noticias 2026 (demostración)",
                snippet="Ficticio: nuevo contrato y apertura de oficina.",
                published_date="2026-09-15",
            ),
            SearchHit(
                url=DEMO_URLS[2],
                title="Cuentas anuales (demostración)",
                snippet="Ficticio: ingresos de 12 M EUR en 2025.",
            ),
        ][:max_results]

    async def extract(self, url: str, query: str | None = None) -> PageContent:
        return PageContent(url=url, text="# Página de demostración\nContenido ficticio.")

    async def aclose(self) -> None:
        return None


def _report(skill: str) -> str:
    cites = [f"[{sid}]" for sid in DEMO_IDS]
    sections = "\n\n".join(
        f"## {title}\nTexto de demostración con datos ficticios {cites[i % 3]}."
        for i, title in enumerate(REQUIRED_SECTIONS[skill])
    )
    return f"# Ficha de cuenta (demostración)\n\n{sections}\n"


def _call(name: str, **args: Any) -> dict[str, Any]:
    return {"name": name, "args": args, "id": f"demo_call_{next(_ids)}", "type": "tool_call"}


class DemoChatModel(BaseChatModel):
    role: str = "coordinator"  # coordinator | worker
    skill: str = "inteligencia-comercial"
    delay_s: float = 0.15

    @property
    def _llm_type(self) -> str:
        return "atalaya-demo"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> DemoChatModel:
        return self

    # ------------------------------------------------------------------ decisions
    def _decide(self, messages: list[BaseMessage]) -> tuple[str, str, list[dict[str, Any]]]:
        """(reasoning, text, tool_calls) from the conversation so far."""
        tool_results = [m for m in messages if isinstance(m, ToolMessage)]
        last = tool_results[-1] if tool_results and isinstance(messages[-1], ToolMessage) else None
        if self.role == "worker":
            if last is None:
                task = next((m for m in messages if isinstance(m, HumanMessage)), None)
                query = str(task.content)[:120] if task else "empresa"
                return (
                    "Busco fuentes públicas para el encargo.",
                    "",
                    [_call("web_search", query=query)],
                )
            return (
                "Tengo resultados; resumo con citas.",
                f"Hallazgos (demostración): actividad [{DEMO_IDS[0]}], "
                f"noticias [{DEMO_IDS[1]}] y cifras [{DEMO_IDS[2]}].",
                [],
            )
        names = [m.name for m in tool_results]
        if not any(isinstance(m, AIMessage) for m in messages):
            return (
                "Primero planifico el análisis.",
                "",
                [
                    _call(
                        "write_todos",
                        todos=[
                            {"content": "Investigar la empresa y su web", "status": "in_progress"},
                            {"content": "Revisar noticias recientes", "status": "pending"},
                            {"content": "Presentar el índice para aprobación", "status": "pending"},
                            {"content": "Redactar el informe final", "status": "pending"},
                        ],
                    )
                ],
            )
        if last is not None and last.name == "write_todos":
            return (
                "Lanzo dos subagentes en paralelo.",
                "",
                [
                    _call(
                        "task",
                        subagent_type="investigador-web",
                        description="Identifica la empresa, su web y su actividad (demostración).",
                    ),
                    _call(
                        "task",
                        subagent_type="analista-noticias",
                        description="Resume las noticias de los últimos 12 meses (demostración).",
                    ),
                ],
            )
        if last is not None and last.name == "submit_report_outline":
            if last.status == "error":
                return (
                    "La persona usuaria pide cambios; propongo otro índice.",
                    "",
                    [
                        _call(
                            "submit_report_outline",
                            outline=["Resumen", "Cifras", "Noticias"],
                            key_findings=["Índice revisado (demostración)"],
                        )
                    ],
                )
            return (
                "Índice aprobado; redacto el informe.",
                "",
                [
                    _call(
                        "save_report",
                        title="Ficha de cuenta (demostración)",
                        markdown=_report(self.skill),
                    )
                ],
            )
        if last is not None and last.name == "save_report":
            return ("Informe guardado.", "Informe listo.", [])
        if "task" in names and "submit_report_outline" not in names:
            return (
                "Consolido las notas y pido aprobación.",
                "",
                [
                    _call(
                        "submit_report_outline",
                        outline=["Resumen ejecutivo", "Cifras clave", "Noticias recientes"],
                        key_findings=["Empresa ficticia con 12 M EUR de ingresos"],
                        open_questions=["¿Interesa más el área comercial o la técnica?"],
                    )
                ],
            )
        return ("Nada más que hacer.", "Fin.", [])

    def _message(self, messages: list[BaseMessage]) -> AIMessage:
        reasoning, text, calls = self._decide(messages)
        content: list[str | dict[str, Any]] = [{"type": "thinking", "thinking": reasoning}]
        if text:
            content.append({"type": "text", "text": text})
        return AIMessage(
            content=content,
            tool_calls=calls,
            id=f"demo_msg_{next(_ids)}",
            usage_metadata={"input_tokens": 1200, "output_tokens": 80, "total_tokens": 1280},
            response_metadata={"model_name": DEMO_MODEL_NAME},
        )

    def _chunks(self, message: AIMessage) -> Iterator[AIMessageChunk]:
        for block in message.content:
            if not isinstance(block, dict):
                continue
            key = "thinking" if block["type"] == "thinking" else "text"
            words = str(block[key]).split(" ")
            for i, word in enumerate(words):
                piece = word if i == len(words) - 1 else word + " "
                yield AIMessageChunk(content=[{"type": block["type"], key: piece}], id=message.id)
        yield AIMessageChunk(
            content=[],
            id=message.id,
            tool_call_chunks=[
                {"name": c["name"], "args": json.dumps(c["args"]), "id": c["id"], "index": i}
                for i, c in enumerate(message.tool_calls)
            ],
            usage_metadata=message.usage_metadata,
            response_metadata=message.response_metadata,
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._message(messages))])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        for chunk in self._chunks(self._message(messages)):
            await asyncio.sleep(self.delay_s / 4)
            yield ChatGenerationChunk(message=chunk)
