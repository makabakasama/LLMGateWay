"""Run recovery contention and the separate budget-admission experiment."""

import argparse
import asyncio
from collections import Counter
from datetime import datetime
import json
import time

from benchmark import TIME_ZONE, active_services, json_dump, load_window, mock_count, run_round
from fixture import BODY, LOCAL, initialize
from observe import database, task_totals


SERVICES = ("gateway_a", "gateway_b")
BACKLOG = 2_400
TASK_SHARDS = 96


def seed_backlog(db, ids):
    with db.transaction():
        db.execute("""
            INSERT INTO agent_tasks (id, user_id, token_id, budget_tokens, held_tokens, used_tokens, over_budget)
            SELECT id, 1, 1, 1000000000000, %s, 0, false FROM unnest(%s::text[]) id
        """, (128 * (BACKLOG // len(ids)), ids))
        db.execute("""
            INSERT INTO agent_attempts (id, task_id, model_name, channel_id, state, reserved_tokens,
                                        actual_tokens, usage_source, provider_usage, created_at, dispatched_at, updated_at)
            SELECT md5(tasks.id || '/' || g), tasks.id, 'gpt-4o-mini', 1, 'DISPATCHED', 128, 10,
                   'provider', '{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10}',
                   NOW() - INTERVAL '1 minute', NOW() - INTERVAL '1 minute', NOW()
            FROM unnest(%s::text[]) tasks(id) CROSS JOIN generate_series(1, %s) g
        """, (ids, BACKLOG // len(ids)))


def wait_drain(db, ids):
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        measures = task_totals(db, ids)
        if sum(row["held_tokens"] for row in measures) == 0:
            expected = BACKLOG // len(ids)
            assert all(row["settled"] == expected and row["used_tokens"] == row["calculated_used"] == 10 * expected
                       and row["calculated_held"] == 0 for row in measures)
            return measures
        time.sleep(2)
    raise RuntimeError("Recovery backlog did not drain within 300 seconds after the sampled window.")


def wait_for_prior_backlog(db):
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        remaining = db.execute("""
            SELECT COALESCE(SUM(held_tokens), 0) AS held FROM agent_tasks
            WHERE id LIKE 'phase3-recovery%'
        """).fetchone()["held"]
        if not remaining:
            return
        time.sleep(5)
    raise RuntimeError("A backlog from an earlier run is still present. Finish its drain before collecting another window.")


def contest_body():
    text = "phase3-budget-contest"
    request = {"messages": [{"role": "user", "content": text}], "stream": False, "max_completion_tokens": 100_000}
    for _ in range(3):
        request["max_completion_tokens"] = 100_000 - len(json.dumps(request, separators=(",", ":"))) - 64
    return dict(request, model=BODY["model"])


def contest(output, db, token):
    before = mock_count("phase3-budget-contest")
    records, wall, _ = asyncio.run(load_window(SERVICES, "contest", token, 10, 60, body=contest_body(), once=True))
    after = task_totals(db, ["contest"])
    count = Counter(row[2] for row in records)
    assert count == {200: 3, 429: 7}, records
    calls = mock_count("phase3-budget-contest") - before
    assert calls == 3 and after[0]["used_tokens"] == 300_000 and after[0]["attempts"] == 3 and not after[0]["held_tokens"]
    json_dump(output / "budget_contest.json", {
        "seconds_including_drain": wall, "records": records,
        "record_fields": ["start_offset_us", "latency_us", "status", "gateway", "worker", "outcome", "budget_status"],
        "ledger": after, "upstream_calls": calls, "payload": contest_body(),
    })
    print("Standalone budget admission contest: 3 HTTP 200 / 7 HTTP 429, 3 upstream calls", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--concurrency", type=int, default=25)
    parser.add_argument("--output", default=LOCAL / "recovery", type=type(LOCAL))
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    token = initialize()
    active_services(SERVICES)
    with database() as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        wait_for_prior_backlog(db)
        for repeat in range(1, 4):
            for name, online, backlog in (("recovery_idle", 0, True),
                                           ("recovery_online_control", args.concurrency, False),
                                           ("recovery_online_backlog", args.concurrency, True)):
                stem = f"{name}-c{online:03}-r{repeat}"
                if (output / f"{stem}.drain.json").exists() or (not backlog and (output / f"{stem}.summary.json").exists()):
                    continue
                ids = [f"phase3-{name}-{repeat}-n{BACKLOG}-{i}" for i in range(TASK_SHARDS)] if backlog else []
                seed_time = None

                def seed():
                    nonlocal seed_time
                    seed_backlog(db, ids)
                    seed_time = time.perf_counter()

                run_round(output, db, token, name, SERVICES, "independent", online, 60, repeat, 5 if online else 0,
                          recovery=ids, seed=seed if backlog else None)
                if backlog:
                    pending_at_sample_end = task_totals(db, ids)
                    drained = wait_drain(db, ids)
                    json_dump(output / f"{stem}.drain.json", {
                        "time": datetime.now(TIME_ZONE).isoformat(), "seeded": BACKLOG,
                        "total_seconds_to_drain": time.perf_counter() - seed_time,
                        "settled_at_sample_end": sum(row["settled"] for row in pending_at_sample_end),
                        "ledger_after_drain": drained,
                    })
        if not (output / "budget_contest.json").exists():
            contest(output, db, token)


if __name__ == "__main__":
    main()
