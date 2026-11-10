"""Upload the JSONL datasets to LangSmith (idempotent: stable example ids, docs/06 §3)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from atalaya_agent.evaluation.datasets import Example

DESCRIPTIONS = {
    "empresas-demo": "Regresión de calidad por skill: empresas variadas con referencias "
    "verificadas a mano (evals/datasets/empresas-demo.jsonl).",
    "casos-limite": "Robustez y honestidad: homónimas, sin información, entradas mal formadas, "
    "otros idiomas, disueltas (evals/datasets/casos-limite.jsonl).",
}


def example_payload(example: Example) -> dict[str, Any]:
    return {
        "id": example.langsmith_id,
        "inputs": example.inputs.model_dump(mode="json"),
        "outputs": example.outputs(),
        "metadata": {**example.metadata, "id": example.id, "subsets": list(example.subsets)},
    }


def sync_dataset(client: Any, name: str, examples: Sequence[Example]) -> dict[str, int]:
    """Create the dataset if needed, then create new examples, update changed ones and delete
    the ones no longer in the JSONL. Returns the counts."""
    if client.has_dataset(dataset_name=name):
        dataset = client.read_dataset(dataset_name=name)
    else:
        dataset = client.create_dataset(name, description=DESCRIPTIONS.get(name))
    remote = {str(ex.id): ex for ex in client.list_examples(dataset_id=dataset.id)}
    local = {str(e.langsmith_id): example_payload(e) for e in examples}

    new = [p for key, p in local.items() if key not in remote]
    changed = [
        p
        for key, p in local.items()
        if key in remote
        and (
            remote[key].inputs != p["inputs"]
            or remote[key].outputs != p["outputs"]
            or (remote[key].metadata or {}) != p["metadata"]
        )
    ]
    gone = [key for key in remote if key not in local]
    if new:
        client.create_examples(dataset_id=dataset.id, examples=new)
    for payload in changed:
        client.update_example(
            payload["id"],
            inputs=payload["inputs"],
            outputs=payload["outputs"],
            metadata=payload["metadata"],
        )
    if gone:
        client.delete_examples(gone)
    return {"nuevos": len(new), "actualizados": len(changed), "borrados": len(gone)}
