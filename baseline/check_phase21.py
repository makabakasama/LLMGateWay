"""Reliability tests using the same two Gateways as the Phase 2 regression."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
import subprocess
from threading import Barrier
import time
from uuid import uuid4

from check_phase2 import (
    BASES, COMPOSE, MODEL, OUT, api, command, counters, expect_status, ledger,
    send, session, sql, wait_secondary, wait_until,
)


RESULTS = {}


def root_login(client, instance):
    response = client.post(BASES[instance] + "/api/user/login", timeout=8, json={
        "username": "baseline", "password": (OUT / ".local-password").read_text(),
    })
    response.raise_for_status()
    result = response.json()
    assert result["success"], result
    client.headers["New-Api-User"] = str(result["data"]["id"])


def metrics(client, instance):
    response = client.get(BASES[instance] + "/api/performance/stats", timeout=8)
    response.raise_for_status()
    return response.json()["data"]["agent_budget"]


def started():
    return {service: command(["docker", "inspect", "--format", "{{.State.StartedAt}}",
                              command(COMPOSE + ["ps", "-q", service])])
            for service in ("gateway", "gateway2")}


def upstream():
    return counters().get(MODEL, 0)


def wait_state(task, state):
    wait_until(lambda: [row["state"] for row in ledger(task)["attempts"]] == [state])
    return ledger(task)


def install_faults():
    sql("""
        CREATE TABLE phase21_recovery_trace (
          attempt_id text PRIMARY KEY, final_state text, gateway text, changed_at timestamptz);
        CREATE OR REPLACE FUNCTION phase21_test_attempt_fault() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.state = 'DISPATCHED' AND OLD.state = 'RESERVED' THEN
            IF NEW.task_id = '2.1-reserved-crash' THEN
              RAISE LOG 'phase21 injection: pausing RESERVED before dispatch commit';
              PERFORM pg_sleep(10);
            ELSIF NEW.task_id = '2.1-dispatch-race' THEN
              RAISE LOG 'phase21 injection: holding dispatch transaction through expiry';
              PERFORM pg_sleep(3.5);
            END IF;
          END IF;
          IF NEW.task_id = '2.1-receipt-error' AND NEW.usage_source = 'provider' THEN
            RAISE EXCEPTION 'phase21 injection: refusing first provider receipt';
          END IF;
          IF NEW.task_id = '2.1-recovery-batch' AND NEW.state IN ('SETTLED','RELEASED') THEN
            INSERT INTO phase21_recovery_trace VALUES (
              NEW.id, NEW.state, current_setting('application_name'), clock_timestamp());
          END IF;
          RETURN NEW;
        END $$;
        CREATE OR REPLACE FUNCTION phase21_test_settle_fault() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.id = '2.1-live-settle' AND NEW.used_tokens > OLD.used_tokens THEN
            RAISE EXCEPTION 'phase21 injection: refusing settlement update';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER phase21_test_attempt_fault BEFORE UPDATE ON agent_attempts
          FOR EACH ROW EXECUTE FUNCTION phase21_test_attempt_fault();
        CREATE TRIGGER phase21_test_settle_fault BEFORE UPDATE ON agent_tasks
          FOR EACH ROW EXECUTE FUNCTION phase21_test_settle_fault();
    """)


def wait_for_dispatch_lock(application):
    query = f"""
        SELECT pid FROM pg_stat_activity WHERE application_name = '{application}'
          AND wait_event = 'PgSleep' AND query LIKE 'UPDATE "agent_attempts"%'
    """
    wait_until(lambda: bool(sql(query)), seconds=6)
    pid = sql(query)
    assert pid.isdecimal(), pid
    return int(pid)


def crash_after_reservation(owner):
    task = "2.1-reserved-crash"
    key = str(uuid4())
    before = upstream()
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(send, task, owner, "ping", 1, key)
        blocked_pid = wait_for_dispatch_lock("agent21-gateway2")
        reserved = wait_state(task, "RESERVED")
        assert reserved["task"]["held_tokens"] == 100_000
        command(COMPOSE + ["kill", "-s", "SIGKILL", "gateway2"])
        outcome = request.result(timeout=15)
        assert outcome["status"] is None, outcome
        cancelled = sql(f"SELECT pg_cancel_backend({blocked_pid}) FROM pg_stat_activity WHERE pid = {blocked_pid}")
    released = wait_state(task, "RELEASED")
    assert released["task"]["held_tokens"] == 0 and released["task"]["used_tokens"] == 0
    replay = send(task, owner, "ping", key=key)
    expect_status(replay, 409, "agent_attempt_conflict")
    assert upstream() == before
    RESULTS["crash_before_dispatch_commit"] = {
        "reserved": reserved, "released": released, "outcome": outcome, "replay": replay,
        "postgres_blocked_pid": blocked_pid, "postgres_cancel_after_kill": cancelled, "upstream_delta": 0,
    }
    command(COMPOSE + ["up", "-d", "gateway2"])
    wait_secondary()


def dispatch_wins(owner, root):
    task = "2.1-dispatch-race"
    before = upstream()
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(send, task, owner, "ping", 1)
        blocked_pid = wait_for_dispatch_lock("agent21-gateway2")
        locked = wait_state(task, "RESERVED")
        # Age past the recovery threshold while the dispatch transaction still holds the row lock.
        recovery_before = metrics(root, 0)["transactions"]["recover"]["count"]
        wait_until(lambda: sql("""
            SELECT created_at < CURRENT_TIMESTAMP - INTERVAL '2 seconds'
            FROM agent_attempts WHERE task_id = '2.1-dispatch-race'
        """) == "t", seconds=5)
        assert metrics(root, 0)["transactions"]["recover"]["count"] > recovery_before
        response = request.result(timeout=12)
    expect_status(response, 200)
    assert response["budget_status"] == "settled"
    settled = wait_state(task, "SETTLED")
    assert upstream() - before == 1 and settled["task"]["used_tokens"] == 10 and settled["task"]["held_tokens"] == 0
    RESULTS["dispatch_races_recovery"] = {
        "locked": locked, "postgres_blocked_pid": blocked_pid, "response": response, "settled": settled, "upstream_delta": 1,
    }


def resume_settlement(owner, roots):
    task = "2.1-live-settle"
    before = upstream()
    starts = started()
    response = send(task, owner, "ping")
    expect_status(response, 200)
    assert response["budget_status"] == "pending_settlement"
    pending = wait_state(task, "DISPATCHED")
    assert pending["attempts"][0]["actual_tokens"] == 10 and pending["task"]["held_tokens"] == 100_000
    wait_until(lambda: sum(metrics(root, i)["recovery_failed"] for i, root in enumerate(roots)) > 0)
    snapshot_pending = [metrics(root, i) for i, root in enumerate(roots)]
    assert all(stats["pending_settlement"] >= 1 for stats in snapshot_pending)
    sql("DROP TRIGGER phase21_test_settle_fault ON agent_tasks")
    settled = wait_state(task, "SETTLED")
    assert started() == starts and upstream() - before == 1
    assert settled["task"]["held_tokens"] == 0 and settled["task"]["used_tokens"] == 10
    RESULTS["settlement_recovers_without_restart"] = {
        "pending": pending, "settled": settled, "response": response, "started_before_and_after": starts,
        "monitoring_while_pending": snapshot_pending, "upstream_delta": 1,
    }


def reconcile_failed_receipt(owner, roots):
    task = "2.1-receipt-error"
    before = upstream()
    key = str(uuid4())
    response = send(task, owner, "phase21-fake-headers", key=key)
    expect_status(response, 200)
    unknown = wait_state(task, "UNKNOWN")
    assert response["budget_status"] == "receipt_unconfirmed"
    assert response["attempt_id"] == unknown["attempts"][0]["id"] != "mock-spoof"
    assert unknown["task"]["held_tokens"] == 100_000 and unknown["attempts"][0]["actual_tokens"] is None
    duplicate = send(task, owner, instance=1, key=key)
    expect_status(duplicate, 409, "agent_attempt_conflict")
    denied = send(task, owner, instance=1)
    expect_status(denied, 429, "agent_budget_exhausted")
    policy = {"attempt_id": response["attempt_id"], "actual_tokens": 10,
              "evidence": "mock-usage/export/confirmed-001", "reason": "confirmed from the Mock provider usage export"}

    def reconcile(client, instance, **fields):
        result = client.post(BASES[instance] + "/api/agent_budget/reconcile", json=fields, timeout=8)
        return {"status": result.status_code, "body": result.json(), "instance": instance + 1}

    with session() as anonymous:
        unauthenticated = reconcile(anonymous, 0, **policy)
    assert unauthenticated["status"] == 401
    no_evidence = reconcile(roots[0], 0, **{**policy, "evidence": "", "actual_tokens": 0})
    assert no_evidence["status"] == 400
    assert ledger(task) == unknown
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(reconcile, root, i, **policy) for i, root in enumerate(roots)]
        results = [request.result(timeout=10) for request in requests]
    assert all(item["status"] == 200 for item in results), results
    assert sorted(item["body"]["data"]["applied"] for item in results) == [False, True]
    conflict = reconcile(roots[0], 0, **{**policy, "actual_tokens": 0})
    assert conflict["status"] == 409
    settled = wait_state(task, "SETTLED")
    audit = json.loads(sql(f"""
        SELECT json_agg(r) FROM agent_budget_reconciliations r WHERE attempt_id = '{response['attempt_id']}'
    """))
    assert len(audit) == 1 and audit[0]["operator_id"] == 1 and audit[0]["actual_tokens"] == 10
    assert settled["task"]["used_tokens"] == 10 and settled["task"]["held_tokens"] == 0
    assert settled["attempts"][0]["usage_source"] == "reconciled" and upstream() - before == 1
    RESULTS["receipt_failure_and_controlled_reconciliation"] = {
        "response": response, "duplicate": duplicate, "denied": denied, "unknown": unknown,
        "unauthenticated": unauthenticated, "missing_evidence": no_evidence, "reconciliation": results,
        "conflict": conflict, "audit": audit, "settled": settled, "upstream_delta": 1,
    }


def concurrent_recovery():
    task = "2.1-recovery-batch"
    before = upstream()
    sql("""
        BEGIN;
        UPDATE agent_tasks SET held_tokens = 1200000 WHERE id = '2.1-recovery-batch';
        INSERT INTO agent_attempts (id, task_id, model_name, channel_id, state, reserved_tokens,
                                    actual_tokens, usage_source, created_at, dispatched_at, updated_at)
        SELECT lpad(to_hex(i),64,'0'), '2.1-recovery-batch', 'gpt-4o-mini', 1,
               CASE WHEN i <= 12 THEN 'RESERVED' ELSE 'DISPATCHED' END, 50000,
               CASE WHEN i <= 12 THEN NULL ELSE 10 END,
               CASE WHEN i <= 12 THEN '' ELSE 'provider' END,
               NOW() - INTERVAL '1 minute', CASE WHEN i > 12 THEN NOW() - INTERVAL '1 minute' END,
               NOW() - INTERVAL '1 minute'
        FROM generate_series(1, 24) i;
        COMMIT;
    """)
    wait_until(lambda: ledger(task)["task"]["held_tokens"] == 0, seconds=30)
    state = ledger(task)
    trace = json.loads(sql("SELECT json_agg(t ORDER BY changed_at) FROM phase21_recovery_trace t"))
    assert len(trace) == 24 and len({row["attempt_id"] for row in trace}) == 24
    assert {row["gateway"] for row in trace} == {"agent21-gateway1", "agent21-gateway2"}, trace
    assert [row["state"] for row in state["attempts"]].count("SETTLED") == 12
    assert [row["state"] for row in state["attempts"]].count("RELEASED") == 12
    assert state["task"]["used_tokens"] == 120 and upstream() == before
    RESULTS["concurrent_recovery"] = {"database": state, "transition_trace": trace, "upstream_delta": 0}


def balanced_admission(owner):
    task = "2.1-balanced"
    gate = Barrier(10)
    before = upstream()

    def request(index):
        gate.wait(timeout=10)
        # Give one request from each Gateway admission before submitting the other eight.
        # Both initial upstream responses are still in flight during the other admissions.
        if index >= 2:
            wait_until(lambda: upstream() >= before + 2, seconds=6)
        return send(task, owner, "phase21-balanced", index % 2)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(request, range(10)))
    assert sorted(row["status"] for row in results) == [200] * 3 + [429] * 7, results
    assert {row["instance"] for row in results if row["status"] == 200} == {1, 2}, results
    assert results[0]["status"] == results[1]["status"] == 200
    settled = ledger(task)
    assert upstream() - before == 3 and settled["task"]["used_tokens"] == 300_000
    assert settled["task"]["held_tokens"] == 0
    assert len(settled["attempts"]) == 3 and all(row["reserved_tokens"] == 100_000 for row in settled["attempts"])
    RESULTS["balanced_budget_admission"] = {"responses": results, "database": settled, "upstream_delta": 3}


def main():
    install_faults()
    try:
        with session() as primary, session() as secondary:
            root_login(primary, 0)
            tokens = {row["name"]: row["id"] for row in api(primary, "GET", "token/")["items"]}
            owner = api(primary, "POST", f"token/{tokens['phase1']}/key")["key"]
            atomic_dispatch = os.environ.get("AGENT_ATOMIC_DISPATCH") == "1"
            if not atomic_dispatch:
                crash_after_reservation(owner)
            root_login(secondary, 1)
            if not atomic_dispatch:
                dispatch_wins(owner, primary)
            roots = (primary, secondary)
            resume_settlement(owner, roots)
            reconcile_failed_receipt(owner, roots)
            concurrent_recovery()
            balanced_admission(owner)
            RESULTS["monitoring"] = [metrics(root, i) for i, root in enumerate(roots)]
            assert all(stats["pending_settlement"] == 0 and stats["recovery_succeeded"] > 0 for stats in RESULTS["monitoring"])
            assert all(stats["transactions"]["recover"]["count"] > 0 for stats in RESULTS["monitoring"])
            for name in RESULTS:
                print(f"Phase 2.1 verified: {name}", flush=True)
    finally:
        sql("DROP TRIGGER IF EXISTS phase21_test_attempt_fault ON agent_attempts; "
            "DROP TRIGGER IF EXISTS phase21_test_settle_fault ON agent_tasks")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    start = datetime.now(timezone.utc).isoformat()
    try:
        main()
    finally:
        (OUT / "reliability-results.json").write_text(json.dumps(RESULTS, indent=2) + "\n", encoding="utf-8")
        raw_log = subprocess.check_output(
            COMPOSE + ["logs", "--no-color", "--since", start, "gateway", "gateway2", "db"],
            encoding="utf-8", errors="replace",
        )
        markers = ("phase21 injection:", "receipt could not be stored", "settlement pending", "Agent budget recovery:")
        faults = [line for line in raw_log.splitlines() if any(marker in line for marker in markers)]
        (OUT / "faults.log").write_text("\n".join(faults) + "\n", encoding="utf-8")
