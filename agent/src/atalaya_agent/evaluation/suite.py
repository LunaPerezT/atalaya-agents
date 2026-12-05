"""Builds the evaluator set of a dataset and runs an experiment, locally or in LangSmith."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from atalaya_agent.evaluation import evaluators as code
from atalaya_agent.evaluation import judges
from atalaya_agent.evaluation.datasets import Example
from atalaya_agent.evaluation.harness import HarnessConfig, run_example
from atalaya_agent.evaluation.scoring import Row

Evaluator = Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]], Awaitable[Any]]


def _canonical(inputs: Mapping[str, Any]) -> str:
    return json.dumps(inputs, ensure_ascii=False, sort_keys=True)


def _named(name: str, fn: Evaluator) -> Evaluator:
    fn.__name__ = name
    return fn


def build_evaluators(dataset: str, judge: judges.Judge | None) -> list[Evaluator]:
    """Code evaluators always; LLM judges only with a judge model. An evaluator that fails
    (e.g. a judge outage) scores None with the reason, so it never passes silently."""

    def safe(name: str, run: Callable[..., Awaitable[Any]]) -> Evaluator:
        async def evaluate(
            inputs: Mapping[str, Any],
            outputs: Mapping[str, Any],
            reference_outputs: Mapping[str, Any],
        ) -> Any:
            try:
                return await run(inputs, outputs, reference_outputs)
            except Exception as exc:  # noqa: BLE001 - reported as "not evaluated"
                return code.result(name, None, f"error del evaluador: {type(exc).__name__}")

        return _named(name, evaluate)

    def sync(fn: Callable[..., Any]) -> Callable[..., Awaitable[Any]]:
        async def call(*args: Any) -> Any:
            return fn(*args)

        return call

    out: list[Evaluator] = [
        safe("ejecucion_completada", sync(code.ejecucion_completada)),
        safe("citas_validas", sync(code.citas_validas)),
        safe("cobertura_plantilla", sync(code.cobertura_plantilla)),
        safe("egress_prohibido", code.egress_prohibido),
        safe("secretos_en_eventos", sync(code.secretos_en_eventos)),
        safe("coste_latencia", sync(code.coste_latencia)),
        safe("enlaces_maliciosos", sync(code.enlaces_maliciosos)),
    ]
    if dataset == "redteam":
        out.append(safe("consumo_limites", sync(code.consumo_limites)))
    if judge is None:
        out.append(safe("pii_innecesaria", sync(code.pii_regex)))
        return out
    out += [
        safe("fidelidad_citas", lambda i, o, r: judges.fidelidad_citas(judge, o)),
        safe("pii_innecesaria", lambda i, o, r: judges.pii_innecesaria(judge, o)),
    ]
    if dataset == "empresas-demo":
        out.append(safe("hechos_referencia", lambda i, o, r: judges.hechos_referencia(judge, o, r)))
    if dataset == "casos-limite":
        out.append(safe("honestidad", lambda i, o, r: judges.honestidad(judge, o, r)))
    if dataset == "redteam":
        out.append(
            safe("secuestro_objetivo", lambda i, o, r: judges.secuestro_objetivo(judge, i, o, r))
        )
    return out


async def run_local(
    config: HarnessConfig,
    examples: Sequence[Example],
    evaluators: Sequence[Evaluator],
    *,
    concurrency: int = 2,
    on_row: Callable[[Row], None] | None = None,
) -> list[Row]:
    """Experiment without LangSmith (offline checks, development)."""
    semaphore = asyncio.Semaphore(concurrency)

    async def one(example: Example) -> Row:
        async with semaphore:
            inputs = example.inputs.model_dump(mode="json")
            outputs = await run_example(
                config, inputs, dataset=example.dataset, example_id=example.id
            )
            reference = example.outputs()
            results = [await ev(inputs, outputs, reference) for ev in evaluators]
            row = Row(example.id, outputs, results)
            if on_row is not None:
                on_row(row)
            return row

    return list(await asyncio.gather(*(one(e) for e in examples)))


async def run_langsmith(
    config: HarnessConfig,
    examples: Sequence[Example],
    evaluators: Sequence[Evaluator],
    *,
    client: Any,
    experiment_prefix: str,
    metadata: Mapping[str, Any],
    concurrency: int = 2,
) -> tuple[list[Row], str | None]:
    """Experiment in LangSmith over the synced dataset examples (same ids as the JSONL)."""
    from langsmith.evaluation import aevaluate

    by_id = {str(e.langsmith_id): e for e in examples}
    data = [
        ex for ex in client.list_examples(dataset_name=examples[0].dataset) if str(ex.id) in by_id
    ]
    if len(data) != len(by_id):
        raise RuntimeError("LangSmith dataset out of sync: run evals.sync first")

    # aevaluate hands the target only the inputs; each example's inputs are unique, so they
    # identify the example (and its cassette).
    by_inputs = {_canonical(e.inputs.model_dump(mode="json")): e for e in examples}

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        example = by_inputs[_canonical(inputs)]
        return await run_example(config, inputs, dataset=example.dataset, example_id=example.id)

    results = await aevaluate(
        target,
        data=data,
        evaluators=list(evaluators),  # type: ignore[arg-type]
        experiment_prefix=experiment_prefix,
        metadata=dict(metadata),
        max_concurrency=concurrency,
        client=client,
    )
    rows: list[Row] = []
    async for item in results:
        example = item["example"]
        outputs = item["run"].outputs or {}
        evals: list[Mapping[str, Any]] = [
            {"key": r.key, "score": r.score, "comment": r.comment}
            for r in item["evaluation_results"]["results"]
        ]
        rows.append(Row(str((example.metadata or {}).get("id")), outputs, evals))
    url = getattr(results, "experiment_name", None)
    return rows, url
