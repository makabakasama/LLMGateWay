"""Run against a fresh Phase 2 Compose project after check.py and check_phase1.py."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from threading import Barrier
import time
from uuid import uuid4

import requests


BASES = ("http://127.0.0.1:13812", "http://127.0.0.1:13814")
MOCK = "http://127.0.0.1:13813"
MODEL = "gpt-4o-mini"
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "agent-gateway-phase2")
COMPOSE = ["docker", "compose", "-p", PROJECT, "-f", "baseline/compose.yml", "-f", "baseline/phase2.compose.yml"]
for extra_compose in filter(None, os.environ.get("AGENT_EXTRA_COMPOSE", "").split(",")):
    COMPOSE.extend(["-f", extra_compose])
OUT = Path(os.environ.get("BASELINE_OUTPUT_DIR", "baseline/.phase2"))
REPORT = {"environment": {}, "cases": {}}


def command(args, *, env=None):
    return subprocess.check_output(args, text=True, env=env).strip()


def sql(query):
    return command(COMPOSE + ["exec", "-T", "db", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                              "-U", "gateway", "-d", "gateway", "-c", query])


def ledger(task):
    return json.loads(sql(f"""
        SELECT json_build_object(
            'task', row_to_json(t),
            'attempts', COALESCE((SELECT json_agg(a ORDER BY a.created_at)
                                 FROM agent_attempts a WHERE a.task_id = t.id), '[]'::json))
        FROM agent_tasks t WHERE t.id = '{task}'
    """))


def counters():
    with session() as client:
        result = client.get(MOCK + "/counts", timeout=5)
        result.raise_for_status()
        return result.json()


def session():
    client = requests.Session()
    client.trust_env = False
    return client


def reserve_payload(text, reserve=100_000):
    body = {"messages": [{"role": "user", "content": text}], "max_completion_tokens": reserve}
    # Mirror the measured input for these ASCII fixtures. Confirm the exact reservation in PostgreSQL.
    for _ in range(3):
        bound = len(json.dumps(body, separators=(",", ":"))) + 64
        body["max_completion_tokens"] = reserve - bound
    return {"model": MODEL, **body}


def send(task, token, text="phase2-100k", instance=0, key=None):
    headers = {"Authorization": "Bearer " + token, "X-Agent-Task-ID": task,
               "X-Agent-Request-ID": key or str(uuid4())}
    start = time.monotonic()
    try:
        with session() as client:
            response = client.post(BASES[instance] + "/v1/chat/completions", headers=headers,
                                   json=reserve_payload(text), timeout=18)
            return {"instance": instance + 1, "elapsed_ms": round((time.monotonic() - start) * 1000, 1),
                    "status": response.status_code, "body": response.json(),
                    "attempt_id": response.headers.get("X-Agent-Attempt-ID"),
                    "budget_status": response.headers.get("X-Agent-Budget-Status")}
    except requests.ConnectionError as exc:
        return {"instance": instance + 1, "status": None, "connection_error": type(exc).__name__}


def api(client, method, path, **fields):
    response = client.request(method, BASES[0] + "/api/" + path, json=fields or None, timeout=8)
    response.raise_for_status()
    result = response.json()
    assert result["success"], result
    return result.get("data")


def expect_status(response, status, code=None):
    assert response["status"] == status, response
    if code:
        assert response["body"]["error"]["code"] == code, response


def verify(name, task, responses, before, *, used, held, states, calls, check_reserve=True):
    after = counters()
    delta = {model: after.get(model, 0) - before.get(model, 0) for model in before.keys() | after.keys()}
    delta = {model: count for model, count in delta.items() if count}
    state = ledger(task)
    REPORT["cases"][name] = {"http": responses, "upstream_delta": delta, "database": state}
    assert delta == ({MODEL: calls} if calls else {}), (name, delta)
    assert (state["task"]["used_tokens"], state["task"]["held_tokens"]) == (used, held), (name, state)
    assert [row["state"] for row in state["attempts"]] == states, (name, state)
    if check_reserve:
        assert all(row["reserved_tokens"] == 100_000 for row in state["attempts"]), (name, state)
    print(f"{name}: {len(responses)} responses, upstream {delta}, used {used}, held {held}", flush=True)
    return state


def wait_until(predicate, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except requests.RequestException:
            pass
        time.sleep(0.2)
    raise AssertionError("Timed out waiting for test condition")


def wait_secondary():
    with session() as client:
        wait_until(lambda: client.get(BASES[1] + "/api/status", timeout=2).ok)


def install_database_faults():
    sql("""
        CREATE OR REPLACE FUNCTION phase2_test_task_fault() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF (NEW.id = 'db-reserve' AND NEW.held_tokens > OLD.held_tokens)
             OR (NEW.id = 'db-settle' AND NEW.used_tokens > OLD.used_tokens) THEN
            RAISE EXCEPTION 'injected Phase 2 task transaction failure';
          END IF;
          RETURN NEW;
        END $$;
        CREATE OR REPLACE FUNCTION phase2_test_dispatch_fault() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.task_id = 'db-dispatch' AND NEW.state = 'DISPATCHED' THEN
            RAISE EXCEPTION 'injected Phase 2 dispatch transaction failure';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER phase2_test_task_fault BEFORE UPDATE ON agent_tasks
          FOR EACH ROW EXECUTE FUNCTION phase2_test_task_fault();
        CREATE TRIGGER phase2_test_dispatch_fault BEFORE INSERT OR UPDATE ON agent_attempts
          FOR EACH ROW EXECUTE FUNCTION phase2_test_dispatch_fault();
    """)


def main():
    wait_secondary()
    REPORT["environment"] = {
        "time": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "project": PROJECT, "go": "go1.25.1 linux/amd64", "gateway_ports": [13812, 13814],
        "postgres_version": sql("SHOW server_version"),
        "docker_server": command(["docker", "version", "--format", "{{.Server.Version}}"]),
        "compose_version": command(["docker", "compose", "version", "--short"]),
        "gateway_images": {
            service: command(["docker", "inspect", "--format", "{{.Image}}", command(COMPOSE + ["ps", "-q", service])])
            for service in ("gateway", "gateway2")
        },
    }
    assert len(set(REPORT["environment"]["gateway_images"].values())) == 1
    assert not sql("SELECT id FROM agent_attempts LIMIT 1"), "Use a fresh Phase 2 Compose database"
    model_dsn = f"postgres://gateway:{os.environ['AGENT_LAB_DB_PASSWORD']}@db:5432/gateway?sslmode=disable"
    REPORT["cases"]["postgres_model_idempotency"] = command([
        "docker", "run", "--rm", "--network", PROJECT + "_default",
        "-e", "TEST_AGENT_POSTGRES_DSN",
        os.environ.get("AGENT_MODEL_TEST_IMAGE", "llmgateway-phase2-model-test:local"),
        "-test.v", "-test.run", "^TestAgentBudgetPostgreSQL$",
    ], env={**os.environ, "TEST_AGENT_POSTGRES_DSN": model_dsn})
    print("PostgreSQL model idempotency passed", flush=True)
    with session() as admin:
        password = (OUT / ".local-password").read_text()
        user = api(admin, "POST", "user/login", username="baseline", password=password)
        admin.headers["New-Api-User"] = str(user["id"])
        tokens = {row["name"]: row["id"] for row in api(admin, "GET", "token/")["items"]}
        owner = api(admin, "POST", f"token/{tokens['phase1']}/key")["key"]
        unauthorized = api(admin, "POST", f"token/{tokens['phase1-limited']}/key")["key"]

        before = counters()
        gate = Barrier(10)

        def concurrent_call(index):
            gate.wait(timeout=10)
            return send("parallel", owner, instance=index % 2)

        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(concurrent_call, range(10)))
        assert sorted(item["status"] for item in outcomes) == [200] * 3 + [429] * 7, outcomes
        assert {item["instance"] for item in outcomes} == {1, 2}
        verify("parallel", "parallel", outcomes, before, used=300_000, held=0,
               states=["SETTLED"] * 3, calls=3)

        before = counters()
        request_id = str(uuid4())
        first = send("duplicate", owner, "ping", key=request_id)
        replay = send("duplicate", owner, "ping", instance=1, key=request_id)
        expect_status(first, 200)
        expect_status(replay, 409, "agent_attempt_conflict")
        verify("duplicate_and_surplus", "duplicate", [first, replay], before, used=10, held=0,
               states=["SETTLED"], calls=1)

        for task, text, status, source in (
            ("missing-usage", "phase2-missing-usage", 200, "estimated"),
            ("timeout", "phase2-timeout", 500, "unknown"),
        ):
            before = counters()
            response = send(task, owner, text)
            expect_status(response, status)
            denial = send(task, owner, instance=1)
            expect_status(denial, 429, "agent_budget_exhausted")
            record = verify(task, task, [response, denial], before, used=0, held=100_000,
                            states=["UNKNOWN"], calls=1)["attempts"][0]
            assert record["usage_source"] == source and record["actual_tokens"] is None, record
            if source == "estimated":
                assert record["estimated_tokens"] > 0 and "usage" in response["body"]

        before = counters()
        unauthorized_call = send("overage", unauthorized)
        expect_status(unauthorized_call, 403, "agent_task_forbidden")
        verify("forbidden", "overage", [unauthorized_call], before, used=0, held=0, states=[], calls=0)
        before = counters()
        response = send("overage", owner, "phase2-overage")
        expect_status(response, 200)
        denial = send("overage", owner, instance=1)
        expect_status(denial, 429, "agent_budget_exhausted")
        state = verify("overage", "overage", [response, denial], before, used=350_000, held=0,
                       states=["SETTLED"], calls=1)
        record = state["attempts"][0]
        assert state["task"]["over_budget"] and record["overage_tokens"] == 250_000
        assert json.loads(record["provider_usage"])["total_tokens"] == 350_000

        api(admin, "PUT", "option/", key="RetryTimes", value="1")
        try:
            for task, status, attempts in (("retry", 500, 2), ("retry-blocked", 429, 1)):
                before = counters()
                response = send(task, owner, "phase2-retry")
                expect_status(response, status, "agent_budget_exhausted" if status == 429 else None)
                verify(task, task, [response], before, used=0, held=100_000 * attempts,
                       states=["UNKNOWN"] * attempts, calls=attempts)
        finally:
            api(admin, "PUT", "option/", key="RetryTimes", value="0")

        install_database_faults()
        try:
            dispatch_states = [] if os.environ.get("AGENT_ATOMIC_DISPATCH") == "1" else ["RELEASED"]
            for task, states in (("db-reserve", []), ("db-dispatch", dispatch_states)):
                before = counters()
                response = send(task, owner, "ping")
                expect_status(response, 503, "agent_budget_unavailable")
                verify(task, task, [response], before, used=0, held=0, states=states, calls=0)
            before = counters()
            response = send("db-settle", owner, "ping")
            expect_status(response, 200)
            state = verify("db-settle-pending", "db-settle", [response], before, used=0, held=100_000,
                           states=["DISPATCHED"], calls=1)
            assert state["attempts"][0]["actual_tokens"] == 10
        finally:
            sql("DROP TRIGGER phase2_test_task_fault ON agent_tasks; DROP TRIGGER phase2_test_dispatch_fault ON agent_attempts;")

        before = counters()
        with ThreadPoolExecutor(max_workers=1) as pool:
            crash = pool.submit(send, "crash", owner, "phase2-crash", 1)
            wait_until(lambda: counters().get(MODEL, 0) > before.get(MODEL, 0))
            interrupted = ledger("crash")
            assert interrupted["attempts"][0]["state"] == "DISPATCHED"
            command(COMPOSE + ["kill", "-s", "SIGKILL", "gateway2"])
            outcome = crash.result(timeout=20)
        assert outcome["status"] is None, outcome
        REPORT["cases"]["crash_before_restart"] = interrupted
        time.sleep(1.1)
        command(COMPOSE + ["up", "-d", "gateway2"])
        wait_secondary()
        wait_until(lambda: ledger("crash")["attempts"][0]["state"] == "UNKNOWN")
        wait_until(lambda: ledger("db-settle")["attempts"][0]["state"] == "SETTLED")
        denial = send("crash", owner, instance=1)
        expect_status(denial, 429, "agent_budget_exhausted")
        verify("crash_recovery", "crash", [outcome, denial], before, used=0, held=100_000,
               states=["UNKNOWN"], calls=1)
        recovered = ledger("db-settle")
        assert recovered["attempts"][0]["state"] == "SETTLED"
        assert recovered["task"]["used_tokens"] == 10 and recovered["task"]["held_tokens"] == 0
        REPORT["cases"]["db-settle-recovered"] = recovered


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        main()
    finally:
        (OUT / "budget-results.json").write_text(json.dumps(REPORT, indent=2) + "\n", encoding="utf-8")
