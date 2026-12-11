"""Closed-loop HTTP benchmark. Run from the repository root."""

import argparse
import asyncio
from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import gzip
import httpx
import json
import math
import os
from pathlib import Path
import platform
import statistics
import sys
import time

from fixture import (
    BODY, COMPOSE, LOCAL, MODEL, SERVICES, TEXT, base, command, compose, initialize,
    session, verify_request, write_config,
)
from observe import Observer, budget_metrics, database, database_counters, statements, task_totals


SCENARIOS = {
    "original": (("original",), "ordinary"),
    "source_ordinary": (("gateway_a",), "ordinary"),
    "agent_routing": (("gateway_a",), "route"),
    "full_single_independent": (("gateway_a",), "independent"),
    "full_single_hot": (("gateway_a",), "hot"),
    "full_dual_independent": (("gateway_a", "gateway_b"), "independent"),
    "full_dual_hot": (("gateway_a", "gateway_b"), "hot"),
}
LEVELS = (1, 10, 25, 50, 100, 200)
TIME_ZONE = timezone(timedelta(hours=8))


def json_dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def mock_count(text=TEXT):
    with session() as client:
        response = client.get("http://127.0.0.1:13833/stats", timeout=8)
        response.raise_for_status()
        return response.json()["calls"].get(text, 0)


def task_for(mode, worker):
    if mode == "independent":
        return f"requester-{worker}"
    return {"hot": "hot", "route": "route-only"}.get(mode)


def active_services(services):
    compose("stop", *(service for service in SERVICES if service not in services))
    compose("up", "-d", "--wait", "--wait-timeout", "90", *services)


async def load_window(services, mode, token, concurrency, seconds, *, body=BODY, once=False, identity=None):
    records = []
    limits = httpx.Limits(max_connections=max(1, concurrency), max_keepalive_connections=max(1, concurrency))
    async with httpx.AsyncClient(timeout=18, limits=limits, trust_env=False) as client:
        start = time.perf_counter()
        cpu_start = time.process_time()
        deadline = start + seconds
        ready = asyncio.Event()

        async def worker(i):
            service = services[i % len(services)]
            task = task_for(mode, i) if mode != "contest" else "contest"
            key, task = identity(i) if identity else (token, task)
            headers = {"Authorization": "Bearer " + key}
            if task:
                headers["X-Agent-Task-ID"] = task
            await ready.wait()
            while time.perf_counter() < deadline:
                sent = time.perf_counter()
                status = 0
                outcome = "ok"
                budget_status = ""
                try:
                    response = await client.post(base(service) + "/v1/chat/completions", headers=headers, json=body)
                    status = response.status_code
                    budget_status = response.headers.get("X-Agent-Budget-Status", "")
                    if status != 200:
                        try:
                            outcome = response.json().get("error", {}).get("code") or f"http_{status}"
                        except (ValueError, AttributeError):
                            outcome = f"http_{status}"
                    else:
                        data = response.json()
                        expected = 100_000 if mode == "contest" else 10
                        if (data["choices"][0]["message"]["content"] != "mock-ok"
                                or data["usage"]["total_tokens"] != expected or data["model"] != MODEL):
                            outcome = "unexpected_response"
                except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError) as error:
                    outcome = type(error).__name__
                ended = time.perf_counter()
                records.append((round((sent - start) * 1_000_000), round((ended - sent) * 1_000_000),
                                status, service, i, outcome, budget_status))
                if once:
                    break

        workers = [asyncio.create_task(worker(i)) for i in range(concurrency)]
        ready.set()
        await asyncio.gather(*workers)
        wall = time.perf_counter() - start
        cpu = (time.process_time() - cpu_start) / max(wall, 0.001) * 100
    return records, wall, cpu


def percentiles(values):
    values = sorted(values)
    return {f"p{q}_ms": values[math.ceil(len(values) * q / 100) - 1] / 1000 if values else None
            for q in (50, 95, 99)}


def summarize(records, seconds, wall, cpu):
    good = [row for row in records if row[5] == "ok"]
    within = [row for row in good if row[0] + row[1] <= seconds * 1_000_000]
    return {
        "started": len(records), "valid_completed": len(good), "completed_inside_window": len(within),
        "qps": len(within) / seconds, "wall_including_drain_sec": wall, "client_cpu_percent_one_core": cpu,
        "errors": len(records) - len(good), "error_rate": (len(records) - len(good)) / max(1, len(records)),
        "outcomes": dict(Counter(row[5] for row in records)), "http_status": dict(Counter(row[2] for row in records)),
        "budget_response_status": dict(Counter(row[6] for row in records if row[6])),
        "valid_by_gateway": dict(Counter(row[3] for row in good)),
        **percentiles(row[1] for row in good),
    }


def verify_ledger(before, after, summary, budgeted):
    seen = {row["id"]: row for row in before}
    result = {
        "task_count": len(after),
        "used_delta": sum(row["used_tokens"] - seen[row["id"]]["used_tokens"] for row in after),
        "attempt_delta": sum(row["attempts"] - seen[row["id"]]["attempts"] for row in after),
        "settled_delta": sum(row["settled"] - seen[row["id"]]["settled"] for row in after),
        "held_delta": sum(row["held_tokens"] - seen[row["id"]]["held_tokens"] for row in after),
        "unknown_delta": sum(row["unknown"] - seen[row["id"]]["unknown"] for row in after),
        "consistent": all(row["held_tokens"] == row["calculated_held"] and row["used_tokens"] == row["calculated_used"]
                          and not row["over_budget"] for row in after),
    }
    expected = summary["valid_completed"] if budgeted else 0
    result["normal_usage_matches"] = (result["used_delta"], result["attempt_delta"], result["settled_delta"],
                                      result["held_delta"], result["unknown_delta"]) == (expected * 10, expected, expected, 0, 0)
    return result


def run_round(output, db, token, name, services, mode, concurrency, seconds, repeat, warmup, *,
              recovery=None, seed=None, identity=None, pool_probe=False, allow_pending=False):
    round_id = f"{name}-c{concurrency:03}-r{repeat}"
    if warmup and concurrency:
        warm, _, _ = asyncio.run(load_window(services, mode, token, concurrency, warmup, identity=identity))
        if not any(row[5] == "ok" for row in warm):
            raise RuntimeError(f"{round_id}: no valid response during warmup")
    ids = sorted({identity(i)[1] if identity else task_for(mode, i) for i in range(concurrency)} - {None})
    budgeted = mode in ("independent", "hot")
    tracked_ids = ids if budgeted else ["hot", "requester-0"]
    before = task_totals(db, tracked_ids)
    metrics_before = budget_metrics(services)
    mock_before = mock_count()
    db.execute("SELECT pg_stat_statements_reset()")
    counters_before = database_counters(db)
    if seed:
        seed()
    observer = Observer(services, recovery or [], pool_probe=pool_probe)
    start_stamp = datetime.now(TIME_ZONE).isoformat(timespec="milliseconds")
    observer.start()
    try:
        records, wall, cpu = (
            asyncio.run(load_window(services, mode, token, concurrency, seconds, identity=identity))
            if concurrency else ([], sleep_wall(seconds), 0)
        )
    finally:
        observer.finish()
    pg_statements = statements(db)
    counters_after = database_counters(db)
    monitor_delta = mock_count() - mock_before
    after = task_totals(db, tracked_ids)
    metrics_after = budget_metrics(services)
    summary = summarize(records, seconds, wall, cpu)
    ledger = verify_ledger(before, after, summary, budgeted)
    result = {
        "id": round_id, "scenario": name, "services": services, "mode": mode, "concurrency": concurrency,
        "repeat": repeat, "formal_seconds": seconds, "warmup_seconds": warmup, "started_at": start_stamp,
        "summary": summary, "ledger": ledger, "mock_call_delta": monitor_delta,
        "database_before": counters_before, "database_after": counters_after, "observer_errors": observer.errors,
        "pg_sample_count": len(observer.pg), "container_sample_count": len(observer.resources),
    }
    with gzip.open(output / f"{round_id}.csv.gz", "wt", encoding="utf-8", newline="") as raw:
        writer = csv.writer(raw)
        writer.writerow(("start_offset_us", "latency_us", "status", "gateway", "worker", "outcome", "budget_status"))
        writer.writerows(records)
    with gzip.open(output / f"{round_id}.json.gz", "wt", encoding="utf-8") as raw:
        json.dump({"result": result, "pg_samples": observer.pg, "docker_samples": observer.resources,
                   "statements": pg_statements, "ledger_before": before, "ledger_after": after,
                   "metrics_before": metrics_before, "metrics_after": metrics_after,
                   "pool_samples": observer.pool}, raw, default=str, separators=(",", ":"))
    json_dump(output / f"{round_id}.summary.json", result)
    print(f"{round_id} {summary['qps']:.2f} QPS p95={summary['p95_ms']} ms "
          f"errors={summary['errors']} ledger_consistent={ledger['consistent']} "
          f"clean_path_usage_match={ledger['normal_usage_matches']}", flush=True)
    if summary["outcomes"].get("agent_budget_exhausted") or summary["http_status"].get(429):
        raise RuntimeError(f"{round_id}: saw HTTP 429; excluded from performance interpretation")
    delayed = allow_pending and (
        any(row["pending_settlement"] for row in before + after)
        or any(summary["budget_response_status"].get(status) for status in
               ("pending_settlement", "unknown", "receipt_unconfirmed"))
    )
    if not ledger["consistent"] or (not summary["errors"] and not delayed and not ledger["normal_usage_matches"]):
        raise RuntimeError(f"{round_id}: ledger or usage delta mismatch")
    return result


def sleep_wall(seconds):
    started = time.perf_counter()
    time.sleep(seconds)
    return time.perf_counter() - started


def saturation(current, previous):
    if sum(row["summary"]["error_rate"] >= 0.01 for row in current) >= 2:
        return "At least two repeats reached 1% non-budget errors."
    if sum(row["summary"]["client_cpu_percent_one_core"] >= 90 for row in current) >= 2:
        return "The load generator reached 90% of one core in at least two repeats."
    if previous and current[0]["concurrency"] >= 25:
        latest_qps = statistics.median(row["summary"]["qps"] for row in current)
        old_qps = statistics.median(row["summary"]["qps"] for row in previous)
        latest_p95 = statistics.median(row["summary"]["p95_ms"] or 0 for row in current)
        old_p95 = statistics.median(row["summary"]["p95_ms"] or 0 for row in previous)
        if latest_qps < 1.10 * old_qps and latest_p95 >= max(100, 2 * old_p95):
            return "Throughput grew less than 10% while P95 at least doubled and reached 100 ms."
    return None


def metadata(output, db, stage, seconds, repeats, levels):
    config = write_config()
    pg = db.execute("""
        SELECT name, setting, unit FROM pg_settings WHERE name = ANY(ARRAY[
            'server_version','max_connections','shared_buffers','shared_preload_libraries',
            'track_io_timing','log_lock_waits','deadlock_timeout','synchronous_commit'])
        ORDER BY name
    """).fetchall()
    details = {
        "stage": stage, "created_at": datetime.now(TIME_ZONE).isoformat(), "source_commit": "377b2b4d4",
        "filesystem_host": platform.platform(), "processor": platform.processor(),
        "host_logical_cpus": os.cpu_count(), "python": platform.python_version(), "httpx": httpx.__version__,
        "docker": json.loads(command(["docker", "info", "--format",
                                      '{"cpus":{{.NCPU}},"memory":{{.MemTotal}},"server":"{{.ServerVersion}}"}'])),
        "postgres": pg, "seconds": seconds, "repeats": repeats, "levels": levels,
        "model": MODEL, "payload": BODY, "config": config, "mock_delay_ms": 50,
        "images": {image: command(["docker", "image", "inspect", "--format", "{{.Id}}", image])
                   for image in ("llmgateway-phase3:377b2b4", "calciumion/new-api:v0.13.2")},
        "connection_limits": {"open_per_gateway": 64, "idle_per_gateway": 32, "lifetime_seconds": 300},
        "scenarios": SCENARIOS, "clock": "Asia/Shanghai", "observer": "PostgreSQL approx. 1 s, Docker stats approx. 4 s",
    }
    json_dump(output / "environment.json", details)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=["pilot", "main"], default="main")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--scenarios", nargs="+", choices=SCENARIOS, default=list(SCENARIOS))
    parser.add_argument("--levels", nargs="+", type=int, choices=LEVELS)
    args = parser.parse_args()
    pilot = args.stage == "pilot"
    output = args.output or LOCAL / args.stage
    output.mkdir(parents=True, exist_ok=True)
    seconds, repeats, levels, warmup = (8, 1, (1, 10), 2) if pilot else (60, 3, LEVELS, 5)
    if args.levels:
        levels = tuple(sorted(set(args.levels)))
    token = initialize()
    with database() as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        if not (output / "environment.json").exists():
            metadata(output, db, args.stage, seconds, repeats, levels)
        journal = output / "journal.jsonl"
        previous = {}
        stopped = set()
        running = None
        for concurrency in levels:
            for name in args.scenarios:
                if name in stopped:
                    continue
                services, mode = SCENARIOS[name]
                if services != running:
                    active_services(services)
                    running = services
                if concurrency == levels[0]:
                    smoke = [verify_request(service, token, task_for(mode, i)) for i, service in enumerate(services)]
                    json_dump(output / f"{name}.smoke.json", smoke)
                    if mode in ("independent", "hot") and any(row["budget_status"] != "settled" for row in smoke):
                        raise RuntimeError(f"{name}: budget smoke request did not settle")
                current = []
                for repeat in range(1, repeats + 1):
                    path = output / f"{name}-c{concurrency:03}-r{repeat}.summary.json"
                    if path.exists():
                        result = json.loads(path.read_text(encoding="utf-8"))
                        if not result["ledger"]["consistent"] or (not result["summary"]["errors"] and not result["ledger"]["normal_usage_matches"]):
                            raise RuntimeError(f"Cannot resume after inconsistent round {path.name}")
                        if result["summary"]["http_status"].get("429"):
                            raise RuntimeError(f"Cannot resume after round with budget rejection: {path.name}")
                    else:
                        result = run_round(output, db, token, name, services, mode, concurrency, seconds, repeat, warmup)
                    current.append(result)
                reason = saturation(current, previous.get(name)) if not pilot else None
                with journal.open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"scenario": name, "concurrency": concurrency, "stop_reason": reason,
                                          "rounds": [row["id"] for row in current]}) + "\n")
                if reason:
                    print(f"{name}: stop escalation after {concurrency}. {reason}", flush=True)
                    stopped.add(name)
                previous[name] = current


if __name__ == "__main__":
    main()
