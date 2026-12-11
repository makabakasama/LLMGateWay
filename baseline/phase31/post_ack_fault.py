"""Reproduce a process exit after the gateway has acknowledged commit and before client.Do."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_phase2 import (
    BASES, COMPOSE, OUT, api, command, counters, expect_status, ledger,
    reserve_payload, send, session, wait_until,
)


MARKER = "phase31: dispatch authorization acknowledged before client.Do"
TASK = "2.1-reserved-crash"


def patch_test_context(source):
    path = source / "relay/channel/api_request.go"
    go = path.read_text(encoding="utf-8")
    target = "\tresp, err := client.Do(req)\n"
    assert go.count(target) == 1
    injected = f'''\tif c.GetHeader("X-Phase31-Test-Crash-After-Commit") == "1" && c.Writer.Header().Get("X-Agent-Attempt-ID") != "" {{
\t\tfmt.Println("{MARKER}")
\t\t<-c.Request.Context().Done()
\t\treturn nil, c.Request.Context().Err()
\t}}
'''
    assert MARKER not in go
    path.write_text(go.replace(target, injected + target), encoding="utf-8")


def send_to_fault_image(key, request_id):
    with session() as client:
        try:
            client.post(BASES[1] + "/v1/chat/completions", json=reserve_payload("ping"), timeout=10, headers={
                "Authorization": "Bearer " + key, "X-Agent-Request-ID": request_id,
                "X-Agent-Task-ID": TASK, "X-Phase31-Test-Crash-After-Commit": "1",
            })
        except requests.ConnectionError as error:
            return type(error).__name__
        else:
            raise AssertionError("Gateway returned instead of exiting")


def reached_dispatch_boundary():
    logs = subprocess.check_output(COMPOSE + ["logs", "--no-color", "gateway2"], encoding="utf-8", errors="replace")
    return MARKER in logs


def check():
    with session() as client:
        root = api(client, "POST", "user/login", username="baseline", password=(OUT / ".local-password").read_text())
        client.headers["New-Api-User"] = str(root["id"])
        token_id = next(row["id"] for row in api(client, "GET", "token/")["items"] if row["name"] == "phase1")
        key = api(client, "POST", f"token/{token_id}/key")["key"]
    request_id = str(uuid4())
    before = counters()
    assert not ledger(TASK)["attempts"]
    with ThreadPoolExecutor(max_workers=1) as client:
        request = client.submit(send_to_fault_image, key, request_id)
        wait_until(reached_dispatch_boundary, seconds=7)
        committed = ledger(TASK)
        assert committed["task"]["held_tokens"] == 100_000
        assert len(committed["attempts"]) == 1 and committed["attempts"][0]["state"] == "DISPATCHED"
        command(COMPOSE + ["kill", "-s", "SIGKILL", "gateway2"])
        transport_error = request.result(timeout=12)
    container = command(COMPOSE + ["ps", "-a", "-q", "gateway2"])
    wait_until(lambda: command(["docker", "inspect", "--format", "{{.State.Status}}", container]) == "exited")
    exit_code = int(command(["docker", "inspect", "--format", "{{.State.ExitCode}}", container]))
    assert exit_code == 137
    replay = send(TASK, key, "ping", 0, request_id)
    expect_status(replay, 409, "agent_attempt_conflict")
    denied = send(TASK, key, "ping")
    expect_status(denied, 429, "agent_budget_exhausted")
    wait_until(lambda: ledger(TASK)["attempts"][0]["state"] == "UNKNOWN")
    final = ledger(TASK)
    assert final["task"]["held_tokens"] == 100_000 and final["task"]["used_tokens"] == 0
    assert counters() == before
    result = {"transport_error": transport_error, "process_exit_code": exit_code,
              "marker": MARKER, "image": command(["docker", "inspect", "--format", "{{.Image}}", container]),
              "committed": committed, "after_recovery": final, "replay": replay,
              "independent_request": denied, "upstream_call_delta": 0}
    (OUT / "post-ack-crash.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print("Verified process exit after acknowledged commit, before client.Do, with zero Mock calls and retained UNKNOWN.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--patch-test-context", type=Path)
    args = parser.parse_args()
    if args.patch_test_context:
        patch_test_context(args.patch_test_context)
    else:
        check()
