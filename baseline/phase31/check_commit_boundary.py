"""Fault-injection checks with a real PostgreSQL COMMIT reply held by the test proxy."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_phase2 import (
    COMPOSE, MODEL, OUT, api, command, counters, expect_status, ledger, send,
    session, wait_secondary, wait_until,
)


CONTROL = "http://127.0.0.1:13816"


def proxy(method="GET", path="/state"):
    with session() as client:
        response = client.request(method, CONTROL + path, timeout=4)
        response.raise_for_status()
        return response.json()


def fault(owner, mode, task):
    key = str(uuid4())
    before = counters().get(MODEL, 0)
    observations = len(proxy()["observed"])
    proxy("POST", "/" + mode)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(send, task, owner, "ping", 1, key)
        wait_until(lambda: len(proxy()["observed"]) > observations, seconds=10)
        committed = ledger(task)
        assert committed["task"]["held_tokens"] == 100_000
        assert len(committed["attempts"]) == 1 and committed["attempts"][0]["state"] == "DISPATCHED"
        if mode == "hold":
            command(COMPOSE + ["kill", "-s", "SIGKILL", "gateway2"])
        response = future.result(timeout=15)
    if mode == "drop":
        expect_status(response, 503, "agent_budget_unavailable")
    else:
        assert response["status"] is None, response
    replay = send(task, owner, "ping", 0, key)
    expect_status(replay, 409, "agent_attempt_conflict")
    denial = send(task, owner, "ping", 0)
    expect_status(denial, 429, "agent_budget_exhausted")
    wait_until(lambda: ledger(task)["attempts"][0]["state"] == "UNKNOWN")
    final = ledger(task)
    assert final["task"]["held_tokens"] == 100_000 and final["task"]["used_tokens"] == 0
    assert counters().get(MODEL, 0) == before
    if mode == "hold":
        command(COMPOSE + ["up", "-d", "gateway2"])
        wait_secondary()
    return {"committed_before_delivery": committed, "response": response, "replay": replay,
            "independent_request": denial, "after_recovery": final, "upstream_delta": 0,
            "proxy_observation": proxy()["observed"][observations]}


def main():
    with session() as client:
        user = api(client, "POST", "user/login", username="baseline", password=(OUT / ".local-password").read_text())
        client.headers["New-Api-User"] = str(user["id"])
        tokens = {row["name"]: row["id"] for row in api(client, "GET", "token/")["items"]}
        key = api(client, "POST", f"token/{tokens['phase1']}/key")["key"]
        results = {
            "committed_but_reply_lost": fault(key, "drop", "2.1-reserved-crash"),
            "gateway_killed_after_commit_before_http": fault(key, "hold", "2.1-dispatch-race"),
        }
    (OUT / "commit-boundary.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print("Confirmed both PostgreSQL commits, zero upstream calls, replay rejection and retained UNKNOWN holds.")


if __name__ == "__main__":
    main()
