"""Create the isolated Compose configuration and identical HTTP fixtures."""

import json
from pathlib import Path
import secrets
import subprocess
import sys
import time

import requests


ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / "baseline/.phase3"
COMPOSE = ["docker", "compose", "-f", "baseline/phase3/compose.yml"]
SERVICES = ("original", "gateway_a", "gateway_b")
PORTS = dict(zip(SERVICES, (13830, 13831, 13832)))
MODEL = "gpt-4o-mini"
TEXT = "phase3-benchmark"
BODY = {"model": MODEL, "messages": [{"role": "user", "content": TEXT}],
        "max_completion_tokens": 32, "stream": False}


def command(args):
    return subprocess.check_output(args, cwd=ROOT, encoding="utf-8", errors="replace").strip()


def compose(*args):
    subprocess.run(COMPOSE + list(args), cwd=ROOT, check=True)


def write_config():
    LOCAL.mkdir(parents=True, exist_ok=True)
    task = {"user_id": 1, "token_id": 1, "candidates": [MODEL], "reserved_output_tokens": 32}
    tasks = {"route-only": task, "hot": dict(task, budget_tokens=1_000_000_000_000),
             "contest": dict(task, budget_tokens=300_000)}
    for i in range(200):
        tasks[f"requester-{i}"] = dict(task, budget_tokens=1_000_000_000_000)
    config = {"models": [{"model": MODEL, "context_window": 200_000, "supports_tool_calls": True}], "tasks": tasks}
    (LOCAL / "benchmark.env").write_text("AGENT_ROUTING_CONFIG=" + json.dumps(config, separators=(",", ":")) + "\n",
                                         encoding="utf-8")
    return config


def base(service):
    return f"http://127.0.0.1:{PORTS[service]}"


def session():
    client = requests.Session()
    client.trust_env = False
    return client


def api(client, service, method, path, **payload):
    response = client.request(method, base(service) + "/api/" + path, json=payload or None, timeout=10)
    response.raise_for_status()
    data = response.json()
    if not data["success"]:
        raise RuntimeError(data["message"])
    return data.get("data")


def root_login(client, service):
    info = api(client, service, "POST", "user/login", username="benchmark",
               password=(LOCAL / ".local-password").read_text())
    client.headers["New-Api-User"] = str(info["id"])
    return info["id"]


def initialize():
    write_config()
    compose("up", "-d", "--wait", "--wait-timeout", "90", "gateway_a")
    password_file = LOCAL / ".local-password"
    if not password_file.exists():
        password_file.write_text(secrets.token_urlsafe(24))
    password = password_file.read_text()
    with session() as client:
        if not api(client, "gateway_a", "GET", "setup")["status"]:
            api(client, "gateway_a", "POST", "setup", username="benchmark", password=password, confirmPassword=password)
        assert root_login(client, "gateway_a") == 1
        channels = api(client, "gateway_a", "GET", "channel/")["items"]
        if not channels:
            api(client, "gateway_a", "POST", "channel/", mode="single", channel={
                "type": 1, "key": "mock-only", "models": MODEL, "group": "default", "name": "phase3-mock",
                "base_url": "http://mock:8080", "status": 1, "auto_ban": 0,
            })
        else:
            assert len(channels) == 1 and channels[0]["base_url"] == "http://mock:8080"
        tokens = api(client, "gateway_a", "GET", "token/")["items"]
        if not tokens:
            api(client, "gateway_a", "POST", "token/", name="benchmark", unlimited_quota=True, expired_time=-1)
            tokens = api(client, "gateway_a", "GET", "token/")["items"]
        assert len(tokens) == 1 and tokens[0]["id"] == 1 and tokens[0]["name"] == "benchmark"
        monitor_token = LOCAL / ".monitor-key"
        if not monitor_token.exists():
            monitor_token.write_text(api(client, "gateway_a", "GET", "user/token"), encoding="utf-8")
        return api(client, "gateway_a", "POST", "token/1/key")["key"]


def verify_request(service, token, task=None):
    headers = {"Authorization": "Bearer " + token}
    if task:
        headers["X-Agent-Task-ID"] = task
    with session() as client:
        for attempt in range(25):
            response = client.post(base(service) + "/v1/chat/completions", headers=headers, json=BODY, timeout=15)
            if response.ok:
                data = response.json()
                assert data["choices"][0]["message"]["content"] == "mock-ok" and data["usage"]["total_tokens"] == 10
                return {"service": service, "task": task, "status": response.status_code,
                        "budget_status": response.headers.get("X-Agent-Budget-Status"), "usage": data["usage"]}
            if attempt == 24 or response.json()["error"]["code"] != "model_not_found":
                raise RuntimeError(response.text)
            time.sleep(1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--config-only":
        write_config()
    else:
        token = initialize()
        print(verify_request("gateway_a", token), flush=True)
        print(verify_request("gateway_a", token, "route-only"), flush=True)
        print(verify_request("gateway_a", token, "hot"), flush=True)
