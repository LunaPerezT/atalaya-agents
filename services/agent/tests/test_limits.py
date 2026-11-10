"""Run budget (SEC-37): per-agent quotas, run caps, grace and fail-safe abort."""

from __future__ import annotations

import json
from types import MappingProxyType

import pytest

from atalaya_agent.core.limits import LimitExceededError, RunBudget, RunLimits
from atalaya_agent.core.prompts import coordinator_prompt, subagent_prompt


def limits(**overrides: object) -> RunLimits:
    base: dict[str, object] = {
        "recursion_limit": 100,
        "max_model_calls": 50,
        "max_tool_calls": MappingProxyType({"web_search": 5}),
        "max_total_tokens": 1_000_000,
        "max_seconds": 600,
        "agent_tool_calls": MappingProxyType(
            {"*": MappingProxyType({"web_search": 2}), "verificador": MappingProxyType({})}
        ),
        "grace_tool_refusals": 4,
    }
    base.update(overrides)
    return RunLimits(**base)  # type: ignore[arg-type]


def test_agent_quota_refuses_only_that_agent() -> None:
    budget = RunBudget(limits())
    assert budget.check_tool("web_search", "investigador-web") == "ok"
    assert budget.check_tool("web_search", "investigador-web") == "ok"
    assert budget.check_tool("web_search", "investigador-web") == "agent_quota"
    # Others keep working and the run is not put into wrap-up mode.
    assert budget.check_tool("web_search", "analista-noticias") == "ok"
    assert not budget.notice_sent


def test_run_cap_puts_everyone_in_wrap_up() -> None:
    budget = RunBudget(limits(agent_tool_calls=MappingProxyType({})))
    for _ in range(5):
        assert budget.check_tool("web_search", "a") == "ok"
    assert budget.check_tool("web_search", "b") == "run_limit"
    assert budget.notice_sent


def test_refusals_abort_only_when_they_pile_up() -> None:
    budget = RunBudget(limits())
    budget.check_tool("web_search", "x")
    budget.check_tool("web_search", "x")
    for _ in range(4):
        assert budget.check_tool("web_search", "x") == "agent_quota"
    with pytest.raises(LimitExceededError):
        budget.check_tool("web_search", "x")


def test_coordinator_has_no_subagent_quota() -> None:
    lim = limits()
    assert lim.quota("coordinador", "web_search") is None
    assert lim.quota("investigador-web", "web_search") == 2
    assert lim.quota("verificador", "web_search") is None


def test_owner_and_guest_quotas_fit_within_run_caps() -> None:
    for lim in (RunLimits.owner(), RunLimits.guest()):
        workers = 4
        searches = workers * (lim.quota("investigador-web", "web_search") or 0)
        pages = workers * (lim.quota("investigador-web", "fetch_page") or 0) + (
            lim.quota("verificador", "fetch_page") or 0
        )
        assert searches <= lim.max_tool_calls["web_search"]
        assert pages <= lim.max_tool_calls["fetch_page"]


def test_quota_is_stated_in_the_subagent_prompt() -> None:
    text = subagent_prompt("analista-noticias", "Misión", {"web_search": 8, "fetch_page": 5})
    assert "8 llamadas a `web_search`" in text
    assert "no más de 3 herramientas por turno" in text


def test_official_records_have_quotas_in_both_profiles() -> None:
    for lim in (RunLimits.owner(), RunLimits.guest()):
        assert lim.quota("analista-financiero", "search_official_records") == 5
        assert lim.max_tool_calls["search_official_records"] == 10


def test_coordinator_prompt_states_the_task_budget() -> None:
    text = coordinator_prompt(RunLimits.guest().max_tool_calls["task"])
    assert "como máximo 6 llamadas a `task`" in text
    assert "Reserva siempre una para el `verificador`" in text


def test_gap_round_notes_do_not_overwrite_the_first_ones() -> None:
    text = subagent_prompt("analista-noticias", "Misión")
    assert "`/notas/analista-noticias-lagunas.md`" in text


def test_paused_time_does_not_count() -> None:
    now = [0.0]
    budget = RunBudget(RunLimits.owner(), clock=lambda: now[0])
    now[0] = 100.0
    budget.pause()
    now[0] = 1900.0  # 30 minutes waiting for the human approval
    assert budget.elapsed() == 100.0
    budget.resume()
    now[0] = 1950.0
    assert budget.elapsed() == 150.0
    assert budget.before_model_call() == ("ok", None)


def test_snapshot_and_restore_keep_counters_and_active_time() -> None:
    now = [0.0]
    budget = RunBudget(RunLimits.owner(), clock=lambda: now[0])
    budget.before_model_call()
    budget.add_tokens(1234)
    budget.check_tool("web_search", "analista-noticias")
    now[0] = 42.0
    data = budget.snapshot()
    assert "vault" not in json.dumps(data)

    later = [5000.0]
    restored = RunBudget.restore(RunLimits.owner(), data, clock=lambda: later[0])
    assert restored.elapsed() == 42.0
    assert restored.model_calls == 1 and restored.total_tokens == 1234
    assert restored.tool_calls["web_search"] == 1
    assert restored.agent_tool_calls["analista-noticias:web_search"] == 1


# ---------------------------------------------------------------- cost cap and time share


def test_cost_cap_sends_the_notice_and_aborts_past_one_and_a_quarter() -> None:
    def price(model: str, tokens_in: int, tokens_out: int) -> float:
        assert model == "kimi-k3"
        return (tokens_in * 1.0 + tokens_out * 4.0) / 1e6

    budget = RunBudget(limits(max_cost_usd=1.0, grace_model_calls=50), price=price)
    assert budget.before_model_call() == ("ok", None)
    budget.add_usage("kimi-k3", 600_000, 100_000, 700_000)  # 0.60 + 0.40 = 1.00 USD
    assert budget.cost_usd == pytest.approx(1.0)
    assert budget.total_tokens == 700_000
    assert budget.before_model_call() == ("notice", "cost")
    budget.add_usage("kimi-k3", 300_000, 0, 300_000)  # 1.30 USD > 1.25
    with pytest.raises(LimitExceededError, match="cost"):
        budget.before_model_call()


def test_no_cost_cap_without_prices() -> None:
    budget = RunBudget(limits(max_cost_usd=1.0))
    budget.add_usage("kimi-k3", 10_000_000, 10_000_000, 20_000)
    assert budget.cost_usd == 0.0
    assert budget.before_model_call() == ("ok", None)


def test_research_subagents_close_at_their_share_and_the_coordinator_keeps_the_rest() -> None:
    now = [0.0]
    budget = RunBudget(limits(max_seconds=600, worker_time_share=0.5), clock=lambda: now[0])
    assert budget.check_tool("web_search", "analista-noticias") == "ok"
    now[0] = 301.0
    # Once per subagent: a notice, then its tools are refused so it answers with what it has.
    assert budget.before_model_call("analista-noticias") == (
        "notice",
        "tiempo de investigación agotado",
    )
    assert budget.before_model_call("analista-noticias") == ("ok", None)
    assert budget.check_tool("web_search", "analista-noticias") == "run_limit"
    assert budget.check_tool("web_search", "investigador-web") == "run_limit"
    # The coordinator and the verifier still work, and nothing global was triggered.
    assert budget.before_model_call("coordinador") == ("ok", None)
    assert budget.check_tool("web_search", "verificador") == "ok"
    assert not budget.notice_sent
    now[0] = 601.0
    assert budget.before_model_call("coordinador") == ("notice", "time")


def test_snapshot_keeps_cost_and_closing_agents() -> None:
    now = [0.0]
    budget = RunBudget(
        limits(max_cost_usd=2.0), clock=lambda: now[0], price=lambda m, i, o: (i + o) / 1e6
    )
    budget.add_usage("x", 250_000, 250_000, 500_000)
    now[0] = 400.0
    budget.before_model_call("analista-financiero")
    restored = RunBudget.restore(limits(max_cost_usd=2.0), budget.snapshot())
    assert restored.cost_usd == pytest.approx(0.5)
    assert restored.agents_closing == {"analista-financiero"}


def test_owner_runs_get_the_cost_cap_only_with_known_prices() -> None:
    from langgraph.checkpoint.memory import InMemorySaver

    from atalaya_agent.core.runner import RunManager
    from atalaya_agent.core.settings import Settings

    def spec(settings: Settings, mode: str) -> RunLimits:
        manager = RunManager(settings, store=None, checkpointer_factory=lambda _: InMemorySaver())
        return manager.spec_for(
            run_id="00000000-0000-4000-8000-0000000000c2",
            user_id="u",
            skill="inteligencia-comercial",
            target={"name": "Alcor Ingeniería SL"},
            mode=mode,  # type: ignore[arg-type]
            limits=None,
            coordinator=None,
            workers=None,
        ).limits

    priced = Settings(
        environment="development",
        coordinator_model="kimi-k3",
        worker_model="kimi-k2.6",
        llm_prices={"kimi-k3": (0.6, 2.5), "kimi-k2.6": (0.3, 1.2)},
        max_cost_per_run_usd=0.5,
    )
    assert spec(priced, "owner").max_cost_usd == 0.5
    assert spec(priced, "guest").max_cost_usd is None
    assert spec(Settings(environment="development"), "owner").max_cost_usd is None

    timed = Settings(environment="development", max_seconds_per_run=1500)
    assert spec(timed, "owner").max_seconds == 1500
    assert spec(timed, "guest").max_seconds == RunLimits.guest().max_seconds
    assert spec(Settings(environment="development"), "owner").max_seconds == 1200


def test_the_verifier_keeps_its_sources_while_the_run_closes() -> None:
    budget = RunBudget(RunLimits.owner())
    budget.notice_sent = True
    assert budget.check_tool("fetch_page", "verificador") == "ok"
    assert budget.check_tool("fetch_page", "investigador-web") == "run_limit"
