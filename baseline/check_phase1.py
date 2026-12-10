"""Exercise Agent routing and inspect the actual requests sent upstream."""
import os
import time
from pathlib import Path

import requests


BASE = os.environ.get("BASELINE_GATEWAY_URL", "http://127.0.0.1:13802")
MOCK = os.environ.get("BASELINE_MOCK_URL", "http://127.0.0.1:13803")
SMALL, LARGE = "gpt-4.1-mini", "gpt-4.1"
MODELS = (SMALL, LARGE)
client = requests.Session()
client.trust_env = False


def api(method, path, *, params=None, **fields):
    response = client.request(method, BASE + "/api/" + path, params=params,
                              json=fields or None, timeout=10)
    response.raise_for_status()
    result = response.json()
    assert result["success"], result["message"]
    return result.get("data")


def send(task, token, text="ping", **fields):
    headers = {}
    if task is not None:
        headers["X-Agent-Task-ID"] = task
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    return client.post(BASE + "/v1/chat/completions", headers=headers, timeout=15, json={
        "model": SMALL, "messages": [{"role": "user", "content": text}], **fields,
    })


def upstream_snapshot():
    response = client.get(MOCK + "/requests", timeout=5)
    response.raise_for_status()
    return response.json()


def check(label, task, token, *, selected=None, error=None, attempts=1, expected=None, **fields):
    before = upstream_snapshot()["counts"]
    response = send(task, token, **fields)
    snapshot = upstream_snapshot()
    after = snapshot["counts"]
    delta = {name: after.get(name, 0) - before.get(name, 0) for name in before.keys() | after.keys()}
    delta = {name: count for name, count in delta.items() if count}
    assert delta == ({selected: attempts} if selected else {}), delta
    if selected:
        previous = before.get(selected, 0)
        records = [record for record in snapshot["recent_requests"][selected] if record["call"] > previous]
        assert len(records) == attempts, records
        expected_body = {"model": selected, "messages": [{"role": "user", "content": fields.get("text", "ping")}]}
        expected_body.update(expected or {})
        for record in records:
            for field, value in expected_body.items():
                assert field in record["body"] and record["body"][field] == value, (field, record)
        assert all(record["body"] == records[0]["body"] for record in records), records
    if error:
        status, code = error
        assert response.status_code == status, response.text
        if code:
            assert response.json()["error"]["code"] == code, response.text
    else:
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["model"] == selected and data["usage"]["total_tokens"] == 10, data
        logs = api("GET", "log/", params={"type": 2, "request_id": response.headers["X-Oneapi-Request-Id"]})
        assert len(logs["items"]) == 1 and logs["items"][0]["model_name"] == selected, logs
    print(f"{label}: HTTP {response.status_code}, upstream {delta}", flush=True)


def main():
    # Run check.py against this stack first so the ordinary route and token are exercised.
    output = Path(os.environ.get("BASELINE_OUTPUT_DIR", Path(__file__).parent / ".phase1"))
    user = api("POST", "user/login", username="baseline", password=(output / ".local-password").read_text())
    assert user["id"] == 1, "Phase 1 fixture expects a fresh database with user ID 1"
    client.headers["New-Api-User"] = str(user["id"])
    channels = api("GET", "channel/")["items"]
    assert all(channel["base_url"] == "http://mock:8080" for channel in channels)
    for name in MODELS:
        if not any(channel["name"] == name for channel in channels):
            api("POST", "channel/", mode="single", channel={
                "type": 1, "key": "mock-only", "models": name, "group": "default",
                "name": name, "base_url": "http://mock:8080", "status": 1, "auto_ban": 0,
            })
    tokens = {token["name"]: token["id"] for token in api("GET", "token/")["items"]}
    for name, limits in (("phase1", ""), ("phase1-limited", SMALL)):
        if name not in tokens:
            api("POST", "token/", name=name, unlimited_quota=True, expired_time=-1,
                model_limits_enabled=bool(limits), model_limits=limits)
    tokens = {token["name"]: token["id"] for token in api("GET", "token/")["items"]}
    assert (tokens["phase1"], tokens["phase1-limited"]) == (2, 3), tokens
    owner, limited, ordinary = [api("POST", f"token/{tokens[name]}/key")["key"]
                                for name in ("phase1", "phase1-limited", "local-mock")]

    for attempt in range(30):
        probe = send("phase1", owner)
        if probe.ok:
            break
        assert probe.status_code == 503 and attempt < 29, probe.text
        time.sleep(1)
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    no_model = (422, "agent_no_eligible_model")
    forbidden = (403, "agent_task_forbidden")
    check("preferred model", "phase1", owner, selected=SMALL, model=LARGE,
          expected={"max_completion_tokens": 32})
    check("tools in request", "phase1", owner, selected=LARGE, tools=tools, tool_choice="auto",
          expected={"tools": tools, "tool_choice": "auto", "max_completion_tokens": 32})
    check("tools in task", "tools", owner, selected=LARGE)
    check("context with reserved output", "phase1", owner, selected=LARGE, max_completion_tokens=500,
          expected={"max_completion_tokens": 500})
    check("long input", "phase1", owner, selected=LARGE, text="word " * 160)
    check("no context fit", "phase1", owner, error=no_model, text="word " * 900)
    check("allowed by token", "limited", limited, selected=SMALL)
    check("tool model denied by token", "limited", limited, error=no_model, tools=tools)
    check("wrong token for same owner", "phase1", ordinary, error=forbidden)
    check("wrong owner for registered token", "wrong-owner", owner, error=forbidden)
    check("unknown task", "missing", owner, error=forbidden)
    check("unauthenticated request", "phase1", None, error=(401, None))
    check("streaming rejected", "phase1", owner, error=(400, "invalid_agent_request"), stream=True)
    check("ordinary request", None, ordinary, selected="gpt-4o-mini", model="gpt-4o-mini", max_tokens=8,
          expected={"max_tokens": 8})
    api("PUT", "option/", key="RetryTimes", value="1")
    try:
        check("same model and body on retry", "phase1", owner, selected=SMALL, attempts=2,
              error=(500, None), text="phase1-mock-error", max_tokens=12, temperature=0, stream=False,
              expected={"max_tokens": 12, "temperature": 0, "stream": False})
    finally:
        api("PUT", "option/", key="RetryTimes", value="0")


if __name__ == "__main__":
    main()
