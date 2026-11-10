"""Development client that plays the Worker against a local agent service (phase 04 demo).

    ATALAYA_INTERNAL_TOKEN_SECRET=... uv run python -m atalaya_agent.cli.demo_client "Acme S.A."

1. Creates a fictitious anonymous user and a `queued` run in local Supabase (superuser URL in
   ATALAYA_DEV_ADMIN_URL, default: local Supabase's public default; local only).
2. Mints 60 s internal tokens (HS256, same secret as the service) and calls the API.
3. Prints the SSE stream, approves the outline when asked, and finally prints the rows in
   runs / run_events / reports. Guest keys are never needed: run the service in demo mode.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any

import httpx
import jwt
import psycopg
from psycopg.rows import dict_row

from atalaya_agent.api.auth import INTERNAL_AUDIENCE, INTERNAL_ISSUER

LOCAL_ADMIN_URL = "postgresql://postgres:postgres@127.0.0.1:54322/postgres"


def mint(secret: str, run_id: str, user_id: str, mode: str) -> str:
    now = int(time.time())
    claims = {
        "iss": INTERNAL_ISSUER,
        "aud": INTERNAL_AUDIENCE,
        "iat": now,
        "exp": now + 60,
        "run_id": run_id,
        "user_id": user_id,
        "mode": mode,
    }
    return jwt.encode(claims, secret, algorithm="HS256")


def admin(url: str, query: str, *params: Any) -> list[dict[str, Any]]:
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        cur = conn.execute(query, params)
        return cur.fetchall() if cur.description else []


def create_run(url: str, company: str, mode: str) -> tuple[str, str]:
    user_id, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    admin(
        url,
        "insert into auth.users (id, instance_id, aud, role, raw_app_meta_data, "
        "raw_user_meta_data, is_anonymous, created_at, updated_at) values (%s, "
        "'00000000-0000-0000-0000-000000000000', 'authenticated', 'authenticated', '{}', '{}', "
        "true, now(), now())",
        user_id,
    )
    admin(
        url,
        "insert into public.runs (id, user_id, mode, skill, target) "
        "values (%s, %s, %s, 'inteligencia-comercial', %s)",
        run_id,
        user_id,
        mode,
        json.dumps({"name": company}),
    )
    return run_id, user_id


def describe(event: dict[str, Any]) -> str:
    p = event["payload"]
    who = (event.get("agent") or {}).get("name", "")
    detail = {
        "progress.note": p.get("text"),
        "agent.spawned": f"{p.get('name')}: {p.get('task_summary', '')[:60]}",
        "agent.status": f"{p.get('agent_id')} {p.get('status')}",
        "tool.called": f"{p.get('tool')} {json.dumps(p.get('args'), ensure_ascii=False)[:70]}",
        "tool.result": f"{p.get('status')} {p.get('summary', '')[:70]}",
        "llm.reasoning.delta": repr(p.get("text", "")[:60]),
        "llm.text.delta": repr(p.get("text", "")[:60]),
        "hitl.requested": f"índice {[o['title'] for o in p.get('outline', [])]}",
        "hitl.resolved": f"{p.get('decision')} ({p.get('by')})",
        "report.ready": f"{p.get('title')} · {len(p.get('sections', []))} secciones",
        "run.completed": f"{p.get('duration_ms')} ms · {p.get('totals')}",
        "run.failed": f"{p.get('code')}: {p.get('message')}",
    }.get(event["type"], "")
    return f"#{event['seq']:>4} {event['type']:<22} {who:<18} {detail or ''}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Atalaya: cliente de demostración (fase 04)")
    parser.add_argument("company", nargs="?", default="Acme Demostración S.A.")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--mode", choices=["owner", "guest"], default="owner")
    parser.add_argument("--reject-first", action="store_true", help="Rechaza el primer índice")
    args = parser.parse_args(argv)

    secret = os.environ.get("ATALAYA_INTERNAL_TOKEN_SECRET")
    if not secret:
        print("Define ATALAYA_INTERNAL_TOKEN_SECRET (el mismo que el servicio).")
        return 2
    admin_url = os.environ.get("ATALAYA_DEV_ADMIN_URL", LOCAL_ADMIN_URL)
    run_id, user_id = create_run(admin_url, args.company, args.mode)
    print(f"Ejecución {run_id} creada en Supabase local (usuario ficticio {user_id[:8]}…)")

    def headers() -> dict[str, str]:
        return {"X-Internal-Token": mint(secret, run_id, user_id, args.mode)}

    with httpx.Client(base_url=args.url, timeout=httpx.Timeout(10, read=120)) as client:
        body = {
            "run_id": run_id,
            "skill": "inteligencia-comercial",
            "target": {"name": args.company, "country": "ES"},
            "mode": args.mode,
        }
        resp = client.post("/internal/runs", json=body, headers=headers())
        print(f"POST /internal/runs -> {resp.status_code} {resp.text}")
        if resp.status_code != 202:
            return 1
        last_seq, rejected, done = 0, False, False
        while not done:
            with client.stream(
                "GET",
                f"/internal/runs/{run_id}/stream",
                params={"after_seq": last_seq},
                headers=headers(),
            ) as stream:
                for line in stream.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    event = json.loads(line[6:])
                    last_seq = event["seq"]
                    if event["type"] != "heartbeat":
                        print(describe(event))
                    if event["type"] == "hitl.requested":
                        decision: dict[str, Any] = {"decision": "approve"}
                        if args.reject_first and not rejected:
                            rejected = True
                            decision = {"decision": "reject", "comment": "Añade riesgos"}
                        r = client.post(
                            f"/internal/runs/{run_id}/resume", json=decision, headers=headers()
                        )
                        print(f"     -> POST /resume {decision['decision']} -> {r.status_code}")
                    if event["type"] in {
                        "run.completed",
                        "run.failed",
                        "run.cancelled",
                        "run.expired",
                    }:
                        done = True
                        break

    print("\n---------------- Supabase local ----------------")
    time.sleep(1)
    (run,) = admin(
        admin_url,
        "select status, started_at, finished_at, tokens_in, tokens_out, error_code, "
        "runtime_state -> 'last_seq' as last_seq from public.runs where id = %s",
        run_id,
    )
    print("runs:", {k: str(v) for k, v in run.items()})
    counts = admin(
        admin_url,
        "select type, count(*) as n from public.run_events where run_id = %s group by type "
        "order by min(seq)",
        run_id,
    )
    print("run_events:", ", ".join(f"{c['type']}={c['n']}" for c in counts))
    reports = admin(
        admin_url,
        "select id, title, octet_length(content_md) as bytes, jsonb_array_length(sources) as "
        "sources, decision ->> 'decision' as decision from public.reports where run_id = %s",
        run_id,
    )
    print("reports:", [{k: str(v) for k, v in r.items()} for r in reports])
    checkpoints = admin(
        admin_url, "select count(*) as n from langgraph.checkpoints where thread_id = %s", run_id
    )
    print("langgraph.checkpoints:", checkpoints[0]["n"])
    return 0 if run["status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
