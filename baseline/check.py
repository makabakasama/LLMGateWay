import json
import math
import os
import secrets
import time
from pathlib import Path

import requests

folder = Path(__file__).resolve().parent
base = os.environ.get("BASELINE_GATEWAY_URL", "http://127.0.0.1:13801")
output = Path(os.environ.get("BASELINE_OUTPUT_DIR", folder))
output.mkdir(parents=True, exist_ok=True)
client = requests.Session()
client.trust_env = False


def api(method, path, **fields):
    response = client.request(method, base + "/api/" + path, json=fields or None, timeout=10)
    response.raise_for_status()
    result = response.json()
    if not result["success"]:
        raise RuntimeError(result["message"])
    return result.get("data")


for attempt in range(90):
    try:
        api("GET", "setup")
        break
    except requests.RequestException:
        if attempt == 89:
            raise
        time.sleep(2)

password_file = output / ".local-password"
if not password_file.exists():
    password_file.write_text(secrets.token_urlsafe(24))
password = password_file.read_text()
login = {"username": "baseline", "password": password}
if not api("GET", "setup")["status"]:
    api("POST", "setup", **login, confirmPassword=password)
user = api("POST", "user/login", **login)
client.headers["New-Api-User"] = str(user["id"])
channels = api("GET", "channel/")["items"]
if not channels:
    api("POST", "channel/", mode="single", channel={
        "type": 1, "key": "mock-only", "models": "gpt-4o-mini", "group": "default",
        "name": "local-mock", "base_url": "http://mock:8080", "status": 1})
elif any(c["base_url"] != "http://mock:8080" for c in channels):
    raise RuntimeError("Expected only the baseline mock channel")
tokens = api("GET", "token/")["items"]
if not any(token["name"] == "local-mock" for token in tokens):
    api("POST", "token/", name="local-mock", unlimited_quota=True, expired_time=-1)
    tokens = api("GET", "token/")["items"]
token_id = next(token["id"] for token in tokens if token["name"] == "local-mock")
key = api("POST", f"token/{token_id}/key")["key"]
payload = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "ping"}],
           "max_tokens": 8}
# New channels become routable after the upstream channel cache refreshes.
for attempt in range(40):
    probe = client.post(base + "/v1/chat/completions", json=payload,
                        headers={"Authorization": "Bearer " + key}, timeout=15)
    if probe.ok:
        break
    if probe.json().get("error", {}).get("code") != "model_not_found" or attempt == 39:
        raise RuntimeError(probe.text)
    time.sleep(2)
samples = []
for index in range(105):
    start = time.perf_counter()
    response = client.post(base + "/v1/chat/completions", json=payload,
                           headers={"Authorization": "Bearer " + key}, timeout=15)
    elapsed = (time.perf_counter() - start) * 1000
    if response.status_code != 200:
        raise RuntimeError(response.text)
    data = response.json()
    assert data["choices"][0]["message"]["content"] == "mock-ok"
    assert data["usage"]["total_tokens"] == 10
    if index >= 5:
        samples.append(elapsed)
ordered = sorted(samples)
report = {"warmup": 5, "success": len(samples), "concurrency": 1, "latency_ms": samples,
          "qps": 1000 * len(samples) / sum(samples),
          "percentiles_ms": {p: ordered[math.ceil(p * len(samples) / 100) - 1]
                             for p in (50, 95, 99)}}
(output / "result.json").write_text(json.dumps(report, indent=2))
print(report["qps"], report["percentiles_ms"])


