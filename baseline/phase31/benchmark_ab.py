"""Alternate frozen A and optimized B on the same PostgreSQL/Mock project."""
import argparse
from datetime import datetime
from importlib.metadata import version as package_version
import json
import os
from pathlib import Path
import platform
import secrets
import sys


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "phase3"))
sys.path.insert(0, str(HERE.parent / ".phase3/deps"))
import fixture

LOCAL = HERE.parent / ".phase31"
fixture.LOCAL = LOCAL
fixture.COMPOSE = ["docker", "compose", "-f", "baseline/phase3/compose.yml", "-f", "baseline/phase31/compose.yml"]

import benchmark as bench
from observe import database


GATEWAYS = ("gateway_a", "gateway_b")
PROFILES = ("single_account", "multi_account", "hot_task")
IMAGES = {"a": "llmgateway-phase31:a", "b": "llmgateway-phase31:b"}
SOLO = 900
SLOTS = 200


def config():
    LOCAL.mkdir(parents=True, exist_ok=True)
    def task(user, key):
        return {"user_id": user, "token_id": key, "candidates": [fixture.MODEL],
                "reserved_output_tokens": 32, "budget_tokens": 10**12}
    tasks = {"hot31": task(SOLO, SOLO)}
    tasks.update({f"single31-{i}": task(SOLO, 1000+i) for i in range(SLOTS)})
    tasks.update({f"multi31-{i}": task(1000+i, 2000+i) for i in range(SLOTS)})
    data = {"models": [{"model": fixture.MODEL, "context_window": 200_000, "supports_tool_calls": True}], "tasks": tasks}
    (LOCAL / "benchmark.env").write_text("AGENT_ROUTING_CONFIG=" + json.dumps(data, separators=(",", ":")) + "\n",
                                         encoding="utf-8")
    return data


def prepare_accounts(db):
    users = [SOLO, *range(1000, 1000+SLOTS)]
    with db.transaction():
        db.cursor().executemany("""
            INSERT INTO users (id,username,password,display_name,role,status,quota,"group",aff_code,setting)
            VALUES (%s,%s,'',%s,1,1,100000000,'default',%s,'{}') ON CONFLICT (id) DO NOTHING
        """, [(i, f"ab-user-{i}", f"ab-user-{i}", f"ab{i}") for i in users])
        keys = [(SOLO, SOLO), *[(1000+i, SOLO) for i in range(SLOTS)],
                *[(2000+i, 1000+i) for i in range(SLOTS)]]
        db.cursor().executemany("""
            INSERT INTO tokens (id,user_id,"key",status,name,expired_time,remain_quota,unlimited_quota,
                                model_limits_enabled,model_limits,allow_ips,"group",cross_group_retry)
            VALUES (%s,%s,%s,1,%s,-1,0,true,false,'','','',false) ON CONFLICT (id) DO NOTHING
        """, [(i, owner, secrets.token_hex(24), f"ab-token-{i}") for i, owner in keys])
    rows = db.execute('SELECT id,user_id,"key" FROM tokens WHERE id = ANY(%s)', ([i for i, _ in keys],)).fetchall()
    assert len(rows) == len(keys) and {r["id"]: r["user_id"] for r in rows} == dict(keys)
    return {r["id"]: r["key"] for r in rows}


def identity(profile, tokens):
    if profile == "hot_task":
        return lambda _: (tokens[SOLO], "hot31")
    if profile == "single_account":
        return lambda i: (tokens[1000+i], f"single31-{i}")
    return lambda i: (tokens[2000+i], f"multi31-{i}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    output = LOCAL / ("pilot" if args.pilot else "formal")
    output.mkdir(parents=True, exist_ok=True)
    settings = config()
    fixture.write_config = config
    os.environ["PHASE31_IMAGE"] = IMAGES["a"]
    fixture.initialize()
    with database() as db:
        db.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        tokens = prepare_accounts(db)
        levels, reps, seconds = ((1, 10), 1, 8) if args.pilot else ((1, 10, 25), 3, 60)
        if not (output / "environment.json").exists():
            bench.json_dump(output / "environment.json", {
                "started": datetime.now(bench.TIME_ZONE).isoformat(), "source_a": "b34ecdd25",
                "python": platform.python_version(), "host": platform.platform(), "processor": platform.processor(),
                "packages": {name: package_version(name) for name in ("requests", "httpx", "psycopg", "matplotlib")},
                "compose": fixture.command(["docker", "compose", "version", "--short"]),
                "docker": json.loads(fixture.command(["docker","info","--format",
                                                     '{"cpus":{{.NCPU}},"memory":{{.MemTotal}},"server":"{{.ServerVersion}}"}'])),
                "pg_settings": db.execute("""
                    SELECT name,setting,unit FROM pg_settings WHERE name IN
                    ('server_version','max_connections','shared_buffers','shared_preload_libraries',
                     'synchronous_commit','fsync','full_page_writes','log_lock_waits')
                """).fetchall(),
                "images": {key: fixture.command(["docker","image","inspect","--format","{{.Id}}",tag])
                           for key,tag in IMAGES.items()},
                "levels": levels, "repeats": reps, "seconds": seconds, "mock_ms": 50,
                "gateway_pool_open_limit": 64, "gateway_pool_idle_limit": 32,
                "gateways": GATEWAYS, "payload": fixture.BODY, "task_config": settings,
                "profiles": {"hot_task": "one task, one token and one account",
                            "single_account": "one task and token per client, one shared account",
                            "multi_account": "one task, token and account per client"},
            })
        active = None
        journal = output / "journal.jsonl"
        for concurrency in levels:
            for profile in PROFILES:
                account = identity(profile, tokens)
                for repeat in range(1, reps + 1):
                    versions = ("a", "b") if repeat % 2 else ("b", "a")
                    for version in versions:
                        name = f"{version}_{profile}"
                        stem = f"{name}-c{concurrency:03}-r{repeat}"
                        if (output / f"{stem}.summary.json").exists():
                            continue
                        if active != version:
                            os.environ["PHASE31_IMAGE"] = IMAGES[version]
                            fixture.compose("up", "-d", "--wait", "--wait-timeout", "90", *GATEWAYS)
                            active = version
                        key, task = account(0)
                        for gateway in GATEWAYS:
                            assert fixture.verify_request(gateway, key, task)["budget_status"] == "settled"
                        result = bench.run_round(output, db, "", name, GATEWAYS, "independent", concurrency,
                                                 seconds, repeat, 3 if args.pilot else 5,
                                                 identity=account, pool_probe=True, allow_pending=True)
                        with journal.open("a", encoding="utf-8") as stream:
                            stream.write(json.dumps({"round": stem, "started_at": result["started_at"]}) + "\n")
        bench.json_dump(output / "complete.json", {"rounds": len(list(output.glob("*.summary.json"))), "seconds": seconds})


if __name__ == "__main__":
    main()
