"""Context compaction on a cheap model (SEC-30, SEC-37).

deepagents compacts with the agent's own model at about 170k tokens, far above what a run
reaches. Here a cheap model writes the summary at a lower threshold, with three guarantees the
stock middleware does not give:

- Its usage counts against the run budget: the call happens outside the agent loop, so
  `LimitsMiddleware` never sees the answer.
- The conversation holds external content, so the summary comes back as untrusted data.
- If the cheap provider fails, the agent's own model writes the summary: the run goes on.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.backends import StateBackend
from deepagents.middleware.summarization import (
    SummarizationMiddleware,
    compute_summarization_defaults,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AnyMessage, get_buffer_string
from langchain_core.runnables import RunnableConfig
from langgraph.constants import TAG_NOSTREAM

from atalaya_agent.core.limits import RunBudget
from atalaya_agent.core.prompts import SUMMARY_PROMPT
from atalaya_agent.core.settings import Settings
from atalaya_agent.security.untrusted import wrap_untrusted

log = logging.getLogger("atalaya.compaction")

Summarizer = Callable[[list[AnyMessage], RunnableConfig], Awaitable[str]]


def make_summarizer(
    model: BaseChatModel,
    model_name: str,
    fallback: BaseChatModel,
    fallback_name: str,
    budget: RunBudget,
) -> Summarizer:
    async def summarize(messages: list[AnyMessage], config: RunnableConfig) -> str:
        prompt = SUMMARY_PROMPT.format(messages=get_buffer_string(messages, format="xml"))
        # Not an agent turn: kept out of the event stream, as the reasoning of the X-ray view.
        call: RunnableConfig = {**config, "tags": [*(config.get("tags") or []), TAG_NOSTREAM]}
        name = model_name
        try:
            response = await model.ainvoke(prompt, config=call)
        except Exception as exc:  # noqa: BLE001 - any provider failure; logged without detail
            log.warning("summary model failed: %s", type(exc).__name__)
            name = fallback_name
            response = await fallback.ainvoke(prompt, config=call)
        usage: Any = response.usage_metadata or {}
        budget.add_auxiliary(
            name,
            int(usage.get("input_tokens", 0)),
            int(usage.get("output_tokens", 0)),
            int(usage.get("total_tokens", 0)),
        )
        return wrap_untrusted(response.text.strip(), source="summary")

    return summarize


def compaction_middleware(
    agent_model: BaseChatModel, summarizer: Summarizer, settings: Settings
) -> SummarizationMiddleware:
    """Same class as deepagents' default, so it replaces it in the stack instead of stacking."""
    defaults: Any = compute_summarization_defaults(agent_model)
    return SummarizationMiddleware(
        model=agent_model,
        backend=StateBackend(),
        trigger=("tokens", settings.summary_trigger_tokens),
        keep=("messages", settings.summary_keep_messages),
        truncate_args_settings=defaults["truncate_args_settings"],
        # Accepted at runtime: the middleware coerces it to a Runnable, which passes `config`.
        summarizer=summarizer,  # type: ignore[arg-type]
    )
