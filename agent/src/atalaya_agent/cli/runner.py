"""Runs one analysis end to end and narrates it on the terminal (phase 03 CLI).

Shows the plan, the subagents with their start/end times (to see the parallelism), the
approval point and the final report; records the whole stream as JSONL. Every printed line
goes through the redactor.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command

from atalaya_agent.core.factory import AgentBundle
from atalaya_agent.core.limits import LimitExceededError
from atalaya_agent.events.recorder import StreamRecorder
from atalaya_agent.security.redact import Redactor, truncate

StreamMode = Literal["updates", "messages", "custom"]
STREAM_MODES: list[StreamMode] = ["updates", "messages", "custom"]

# Decision for the HITL request: {"type": "approve"} or {"type": "reject", "message": ...}
Approver = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
Printer = Callable[[str], None]


@dataclass
class SubagentTiming:
    name: str
    description: str
    started: float
    finished: float | None = None
    tool_calls: int = 0


@dataclass
class RunOutcome:
    status: str  # completed | limit_exceeded | failed
    report: dict[str, Any] | None
    timings: list[SubagentTiming]
    elapsed_s: float
    reason: str | None = None
    budget: dict[str, Any] = field(default_factory=dict)


class AnalysisRunner:
    def __init__(
        self,
        bundle: AgentBundle,
        *,
        out_dir: Path,
        approver: Approver,
        printer: Printer,
        redactor: Redactor,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.bundle = bundle
        self.out_dir = out_dir
        self.approver = approver
        self.redactor = redactor
        # Effective, non-secret configuration recorded with the run (models, RPM, limits).
        self.config = config or {}
        self._raw_print = printer
        self._t0 = time.monotonic()
        self.tasks: dict[str, SubagentTiming] = {}
        self._ns_owner: dict[str, str] = {}

    # ------------------------------------------------------------------ output
    def say(self, text: str) -> None:
        self._raw_print(self.redactor.redact_text(text))

    def now(self) -> float:
        return time.monotonic() - self._t0

    def stamp(self) -> str:
        return f"[{self.now():6.1f}s]"

    # ------------------------------------------------------------------ stream handling
    def _on_coordinator_message(self, msg: Any) -> None:
        if isinstance(msg, AIMessage):
            for tc in msg.tool_calls:
                name, args = tc["name"], tc.get("args") or {}
                if name == "write_todos":
                    self.say(f"{self.stamp()} Plan:")
                    for todo in args.get("todos") or []:
                        mark = {"completed": "x", "in_progress": ">"}.get(todo.get("status"), " ")
                        self.say(f"           [{mark}] {todo.get('content', '')}")
                elif name == "task":
                    sub = str(args.get("subagent_type", "?"))
                    desc = str(args.get("description", ""))
                    self.tasks[str(tc["id"])] = SubagentTiming(sub, desc, started=self.now())
                    self.say(f"{self.stamp()} → lanza {sub}: {truncate(desc, 120)}")
                elif name in {"submit_report_outline", "save_report"}:
                    self.say(f"{self.stamp()} Coordinador llama a {name}")
        elif isinstance(msg, ToolMessage) and msg.tool_call_id in self.tasks:
            timing = self.tasks[msg.tool_call_id]
            timing.finished = self.now()
            took = timing.finished - timing.started
            self.say(f"{self.stamp()} ✓ {timing.name} terminado en {took:.1f}s")
        elif isinstance(msg, ToolMessage) and msg.name == "save_report":
            self.say(f"{self.stamp()} save_report: {truncate(str(msg.content), 300)}")

    def _owner_of(self, namespace: tuple[str, ...], messages: list[Any]) -> str:
        key = namespace[0]
        if key not in self._ns_owner:
            for msg in messages:
                if isinstance(msg, HumanMessage):
                    for timing in self.tasks.values():
                        if timing.description and timing.description == msg.content:
                            self._ns_owner[key] = timing.name
        return self._ns_owner.get(key, key.split(":")[0])

    def _on_subagent_update(self, namespace: tuple[str, ...], messages: list[Any]) -> None:
        owner = self._owner_of(namespace, messages)
        for msg in messages:
            if isinstance(msg, AIMessage):
                for tc in msg.tool_calls:
                    for timing in self.tasks.values():
                        if timing.name == owner and timing.finished is None:
                            timing.tool_calls += 1
                    arg = tc.get("args") or {}
                    detail = arg.get("query") or arg.get("url") or arg.get("file_path") or ""
                    self.say(
                        f"{self.stamp()}     {owner} · {tc['name']} {truncate(str(detail), 100)}"
                    )

    def _learn_owner(self, namespace: tuple[str, ...], data: Any) -> None:
        # messages-mode metadata carries the subagent name (create_agent(name=...)).
        if namespace and isinstance(data, (tuple, list)) and len(data) == 2:
            name = data[1].get("lc_agent_name") if isinstance(data[1], dict) else None
            if isinstance(name, str):
                self._ns_owner.setdefault(namespace[0], name)

    def _handle(self, namespace: tuple[str, ...], mode: str, data: Any) -> dict[str, Any] | None:
        if mode == "messages":
            self._learn_owner(namespace, data)
        if mode != "updates" or not isinstance(data, dict):
            return None
        interrupt = None
        for node, update in data.items():
            if node == "__interrupt__":
                interrupt = {"interrupts": update}
                continue
            if not isinstance(update, dict):
                continue
            messages = update.get("messages") or []
            if not isinstance(messages, list):
                continue
            if namespace:
                self._on_subagent_update(namespace, messages)
            else:
                for msg in messages:
                    self._on_coordinator_message(msg)
        return interrupt

    # ------------------------------------------------------------------ run
    async def _stream(self, payload: Any, recorder: StreamRecorder) -> dict[str, Any] | None:
        pending: dict[str, Any] | None = None
        async for chunk in self.bundle.graph.astream(
            payload,
            config=cast(RunnableConfig, self.bundle.run_config()),
            context=self.bundle.context,
            stream_mode=STREAM_MODES,
            subgraphs=True,
        ):
            # subgraphs=True with several modes yields (namespace, mode, data) tuples.
            namespace, mode, data = cast(tuple[tuple[str, ...], str, Any], chunk)
            recorder.write(namespace, mode, data)
            found = self._handle(namespace, mode, data)
            if found:
                pending = found
        return pending

    async def run(self, initial: dict[str, Any]) -> RunOutcome:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        status, reason = "completed", None
        with StreamRecorder(self.out_dir / "stream.jsonl", self.redactor) as recorder:
            recorder.write((), "atalaya.start", self.config)
            try:
                pending = await self._stream(initial, recorder)
                while pending:
                    (interrupt, *_) = pending["interrupts"]
                    request = getattr(interrupt, "value", interrupt)
                    decision = await self.approver(request)
                    recorder.write((), "atalaya.decision", decision)
                    pending = await self._stream(
                        Command(resume={"decisions": [decision]}), recorder
                    )
            except LimitExceededError as exc:
                status, reason = "limit_exceeded", exc.reason
                self.say(f"{self.stamp()} Ejecución cortada por límite: {exc.reason}")
            except Exception as exc:  # noqa: BLE001 - CLI reports any failure, redacted
                status, reason = "failed", type(exc).__name__
                self.say(f"{self.stamp()} Error: {type(exc).__name__}: {truncate(str(exc), 400)}")
            recorder.write((), "atalaya.end", {"status": status, "reason": reason})

        snapshot = await self.bundle.graph.aget_state(
            cast(RunnableConfig, self.bundle.run_config())
        )
        report = snapshot.values.get("report")
        budget = self.bundle.context.budget
        outcome = RunOutcome(
            status=status if report or status != "completed" else "failed",
            report=report,
            timings=list(self.tasks.values()),
            elapsed_s=round(self.now(), 1),
            reason=reason if report or status != "completed" else "no_report",
            budget={
                "model_calls": budget.model_calls,
                "total_tokens": budget.total_tokens,
                "tool_calls": dict(budget.tool_calls),
                "notice_sent": budget.notice_sent,
            },
        )
        self._write_outputs(outcome, snapshot.values)
        return outcome

    def _write_outputs(self, outcome: RunOutcome, state: dict[str, Any]) -> None:
        if outcome.report:
            (self.out_dir / "informe.md").write_text(
                self.redactor.redact_text(outcome.report["markdown"]), encoding="utf-8"
            )
        notes = {
            path: data.get("content", "")
            for path, data in (state.get("files") or {}).items()
            if not path.startswith("/skills/")
        }
        summary = {
            "run_id": self.bundle.context.run_id,
            "skill": self.bundle.skill,
            "status": outcome.status,
            "reason": outcome.reason,
            "config": self.config,
            "elapsed_s": outcome.elapsed_s,
            "budget": outcome.budget,
            "subagents": [
                {
                    "name": t.name,
                    "started_s": round(t.started, 1),
                    "finished_s": None if t.finished is None else round(t.finished, 1),
                    "duration_s": None if t.finished is None else round(t.finished - t.started, 1),
                    "tool_calls": t.tool_calls,
                }
                for t in outcome.timings
            ],
            "sources_registered": len(state.get("sources") or {}),
            "sources_cited": len((outcome.report or {}).get("sources") or []),
            "files": sorted(notes),
        }
        (self.out_dir / "resumen.json").write_text(
            json.dumps(self.redactor.redact(summary), ensure_ascii=False, indent=2), "utf-8"
        )
        (self.out_dir / "archivos-agente.json").write_text(
            json.dumps(self.redactor.redact(notes), ensure_ascii=False, indent=2), "utf-8"
        )
