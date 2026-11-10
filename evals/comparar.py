"""Compare model pairs on the same companies, unattended, under a total spending cap.

    uv run --project services/agent python -m evals.comparar \
        --modelos anthropic/claude-haiku-5-5,moonshot/kimi-k3+moonshot/kimi-k2.6 --tope-usd 3

Models and prices: evals/modelos.json. Keys: GEMINI_API_KEY (Google AI Studio, paid tier only:
ADR-013), KIMI_API_KEY, ANTHROPIC_API_KEY, GROQ_API_KEY, OPENAI_API_KEY, DEEPSEEK_API_KEY and
TAVILY_API_KEY, from the environment or ATALAYA_ENV_FILE.
A model without its key is left out, with a notice. Results: evals/resultados/comparacion-*.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atalaya_agent.core.models import build_provider_model
from atalaya_agent.core.providers import ModelRef, vault_key
from atalaya_agent.core.settings import Settings, env_file_path
from atalaya_agent.credentials.vault import CredentialVault
from atalaya_agent.evaluation.compare import (
    Candidate,
    Outcome,
    load_catalog,
    missing_indices,
    parse_candidates,
    run_matrix,
    summarize,
    table,
)
from atalaya_agent.evaluation.datasets import DATASETS, load_dataset
from atalaya_agent.evaluation.harness import HarnessConfig, run_example
from atalaya_agent.evaluation.judges import ModelJudge
from atalaya_agent.evaluation.suite import build_evaluators
from atalaya_agent.mcp.toolbox import McpToolbox
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from evals import common

EVALS_DIR = Path(__file__).resolve().parent
RESULTS_DIR = EVALS_DIR / "resultados"


class ProviderKeys(BaseSettings):
    """Direct provider keys: only this command uses them, the agent's settings never hold them."""

    model_config = SettingsConfigDict(extra="ignore", env_file_encoding="utf-8-sig")

    google: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")
    moonshot: SecretStr | None = Field(default=None, validation_alias="KIMI_API_KEY")
    anthropic: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    groq: SecretStr | None = Field(default=None, validation_alias="GROQ_API_KEY")
    openai: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    deepseek: SecretStr | None = Field(default=None, validation_alias="DEEPSEEK_API_KEY")


def provider_keys() -> dict[str, SecretStr]:
    loaded = ProviderKeys(_env_file=env_file_path())  # type: ignore[call-arg]
    return {
        name: key
        for name in ProviderKeys.model_fields
        if (key := getattr(loaded, name)) is not None
    }


def build_judge(ref: ModelRef, cfg: Settings, keys: dict[str, SecretStr]) -> ModelJudge:
    vault = CredentialVault(run_id=f"judge-{ref.model}")
    vault.put(vault_key(ref.provider), keys[ref.provider])
    return ModelJudge(build_provider_model(ref, settings=cfg, vault=vault, mode="guest"))


def read_events(path: Path, outputs: dict[str, Any]) -> list[dict[str, Any]]:
    """What the panel may show: nothing at all if a key was found in the run."""
    if (outputs.get("leaks") or {}).get("where") or not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines() if line]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--modelos", required=True, help="a,b+c: a en ambos roles; b coordina a c")
    p.add_argument("--tope-usd", type=float, required=True)
    p.add_argument("--dataset", choices=DATASETS, default="empresas-demo")
    p.add_argument("--subset", choices=["smoke", "full"], default="smoke")
    p.add_argument("--ids", default="")
    p.add_argument("--cassette", choices=["complete", "replay", "none"], default="complete")
    p.add_argument("--juez", default="", help="modelo del catálogo; sin él, solo código")
    return p.parse_args()


async def main_async(args: argparse.Namespace) -> int:
    cfg = common.settings()
    keys = provider_keys()
    catalog = load_catalog(EVALS_DIR / "modelos.json")
    candidates: list[Candidate] = []
    for candidate in parse_candidates(args.modelos, catalog):
        if missing := candidate.providers - keys.keys():
            print(f"Sin clave de {', '.join(sorted(missing))}: omito {candidate.name}.")
        else:
            candidates.append(candidate)
    ids = [i.strip() for i in args.ids.split(",") if i.strip()]
    examples = load_dataset(args.dataset, args.subset, ids=ids)
    if not candidates or not examples:
        print("No hay nada que ejecutar: revisa claves y ejemplos.")
        return 2
    data_dirs = {"placsp": cfg.placsp_data, "sanciones": cfg.sanciones_data}
    skills = {example.inputs.skill for example in examples}
    if args.cassette != "replay" and (missing := missing_indices(skills, data_dirs)):
        print(
            f"Faltan índices de {', '.join(missing)}: sin ellos los informes no tienen sus datos."
        )
        return 2

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    RESULTS_DIR.mkdir(exist_ok=True)
    log_path = RESULTS_DIR / f"comparacion-{stamp}.jsonl"
    judge_ref = catalog[args.juez] if args.juez else None
    if judge_ref is not None and judge_ref.provider not in keys:
        print(f"Sin clave de {judge_ref.provider} para el juez.")
        return 2
    judge = build_judge(judge_ref, cfg, keys) if judge_ref is not None else None
    evaluators = build_evaluators(args.dataset, judge)
    cassette_mode = None if args.cassette == "none" else args.cassette

    def record(outcome: Outcome) -> None:
        with log_path.open("a", encoding="utf-8") as fh:
            line = {"experiment": stamp, **asdict(outcome)}
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        print(
            f"  {outcome.example_id} · {outcome.candidate}: {outcome.status} "
            f"{outcome.error_code or ''} {outcome.duration_s:.0f} s "
            f"{outcome.cost_usd:.3f} USD",
            flush=True,
        )

    async with McpToolbox(data_dirs) as mcp:

        async def run_one(candidate: Candidate, example: Any) -> Outcome:
            events_dir = RESULTS_DIR / "eventos" / stamp / candidate.name.replace(" ", "_")
            config = HarnessConfig(
                settings=cfg,
                model="real",
                cassette_mode=cassette_mode,
                mcp=mcp,
                events_dir=events_dir,
                coordinator_ref=candidate.coordinator,
                worker_ref=candidate.workers,
                llm_keys={p: keys[p] for p in candidate.providers},
            )
            inputs = example.inputs.model_dump(mode="json")
            outputs = await run_example(
                config, inputs, dataset=example.dataset, example_id=example.id
            )
            results = [await ev(inputs, outputs, example.outputs()) for ev in evaluators]
            usage = outputs.get("usage") or {}
            return Outcome(
                candidate.name,
                example.id,
                str(outputs.get("status")),
                outputs.get("error_code"),
                float(outputs.get("duration_s") or 0.0),
                float(usage.get("cost_usd") or 0.0),
                int(usage.get("tokens_in") or 0) + int(usage.get("tokens_out") or 0),
                {str(r["key"]): r.get("score") for r in results},
                read_events(events_dir / f"{example.dataset}-{example.id}.jsonl", outputs),
                {str(r["key"]): str(r.get("comment") or "") for r in results},
            )

        print(f"{len(candidates)} modelos, {len(examples)} ejemplos · tope {args.tope_usd} USD")
        outcomes, skipped = await run_matrix(
            candidates, examples, run_one, budget_usd=args.tope_usd, on_outcome=record
        )

    text = table(summarize(outcomes))
    note = f"\n\nSin ejecutar por el tope de gasto: {skipped}." if skipped else ""
    summary_path = RESULTS_DIR / f"comparacion-{stamp}.md"
    summary_path.write_text(text + note + "\n", "utf-8")
    print("\n" + text + note + f"\n\nResultados: {summary_path}")
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(main_async(parse_args())))


if __name__ == "__main__":
    main()
