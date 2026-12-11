"""Collect PostgreSQL and container counters during a benchmark window."""

import json
import os
import subprocess
import sys
import threading
import time

from fixture import COMPOSE, LOCAL, ROOT, command, session, base


sys.path.insert(0, str(LOCAL / "deps"))
import psycopg
from psycopg.rows import dict_row


def database():
    return psycopg.connect(host="127.0.0.1", port=13834, dbname="gateway", user="gateway",
                           password=os.environ["AGENT_LAB_DB_PASSWORD"], autocommit=True,
                           application_name="phase3-observer",
                           row_factory=dict_row, connect_timeout=5)


ACTIVITY = """
SELECT application_name, state, wait_event_type, wait_event, count(*) AS connections,
       LEFT(CASE WHEN wait_event_type = 'Lock' THEN query ELSE NULL END, 220) AS waiting_query,
       max(EXTRACT(EPOCH FROM clock_timestamp() - xact_start) * 1000)::float AS max_open_tx_ms
FROM pg_stat_activity
WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()
GROUP BY application_name, state, wait_event_type, wait_event, waiting_query
ORDER BY application_name, state, wait_event_type, wait_event
"""

BLOCKERS = """
SELECT waiter.application_name AS waiter, waiter.wait_event,
       LEFT(waiter.query, 220) AS waiting_query, LEFT(blocker.query, 220) AS blocking_query,
       blocker.application_name AS blocker, count(*) AS sampled_edges
FROM pg_stat_activity waiter
CROSS JOIN LATERAL unnest(pg_blocking_pids(waiter.pid)) b(pid)
JOIN pg_stat_activity blocker ON blocker.pid = b.pid
WHERE waiter.datname = current_database() AND waiter.wait_event_type = 'Lock'
GROUP BY 1, 2, 3, 4, 5
"""


def statements(db):
    return db.execute("""
        SELECT queryid, query, calls, total_exec_time, mean_exec_time, max_exec_time, rows,
               shared_blks_hit, shared_blks_read, shared_blks_dirtied, blk_read_time, blk_write_time
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
        ORDER BY total_exec_time DESC LIMIT 100
    """).fetchall()


def database_counters(db):
    return db.execute("""
        SELECT xact_commit, xact_rollback, blks_read, blks_hit, temp_files, temp_bytes, deadlocks,
               blk_read_time, blk_write_time
        FROM pg_stat_database WHERE datname = current_database()
    """).fetchone()


def budget_metrics(services):
    result = {}
    for service in services:
        if service == "original":
            continue
        try:
            with session() as client:
                client.headers.update({"New-Api-User": "1",
                                       "Authorization": "Bearer " + (LOCAL / ".monitor-key").read_text(encoding="utf-8")})
                res = client.get(base(service) + "/api/performance/stats", timeout=8)
                res.raise_for_status()
                data = res.json()["data"]
                result[service] = {**data["agent_budget"], "database_pool": data.get("database_pool")}
        except (KeyError, RuntimeError, OSError) as error:
            response = getattr(error, "response", None)
            result[service] = {"sampling_error": type(error).__name__,
                               "http_status": response.status_code if response is not None else None}
    return result


def task_totals(db, task_ids):
    return db.execute("""
        SELECT t.id, t.budget_tokens, t.held_tokens, t.used_tokens, t.over_budget,
               COUNT(a.id) AS attempts,
               COALESCE(SUM(a.reserved_tokens) FILTER (WHERE a.state IN ('RESERVED','DISPATCHED','UNKNOWN')), 0)::bigint AS calculated_held,
               COALESCE(SUM(a.actual_tokens) FILTER (WHERE a.state = 'SETTLED'), 0)::bigint AS calculated_used,
               COUNT(a.id) FILTER (WHERE a.state = 'SETTLED') AS settled,
               COUNT(a.id) FILTER (WHERE a.state = 'UNKNOWN') AS unknown,
               COUNT(a.id) FILTER (WHERE a.state = 'RELEASED') AS released,
               COUNT(a.id) FILTER (WHERE a.state IN ('DISPATCHED','UNKNOWN') AND a.actual_tokens IS NOT NULL) AS pending_settlement
        FROM agent_tasks t LEFT JOIN agent_attempts a ON a.task_id = t.id
        WHERE t.id = ANY(%s) GROUP BY t.id ORDER BY t.id
    """, (task_ids,)).fetchall()


def database_snapshot(db, recovery_ids):
    data = {"activity": db.execute(ACTIVITY).fetchall(), "counters": database_counters(db)}
    if any(row["wait_event_type"] == "Lock" for row in data["activity"]):
        data["blockers"] = db.execute(BLOCKERS).fetchall()
    if recovery_ids:
        data["recovery"] = db.execute("""
            SELECT COUNT(*) FILTER (WHERE state = 'SETTLED') AS settled,
                   COUNT(*) FILTER (WHERE state = 'DISPATCHED') AS pending
            FROM agent_attempts WHERE task_id = ANY(%s)
        """, (recovery_ids,)).fetchone()
    return data


class Observer:
    def __init__(self, services, recovery_ids, *, pool_probe=False):
        self.services = services
        self.container_ids = command(COMPOSE + ["ps", "-q", *services, "db", "cache", "mock"]).splitlines()
        self.recovery_ids = recovery_ids
        self.pg = []
        self.resources = []
        self.errors = []
        self.pool = []
        self.pool_probe = pool_probe
        self.stopping = threading.Event()
        self.started = 0

    def start(self):
        self.started = time.perf_counter()
        self.pg_thread = threading.Thread(target=self.pg_loop, daemon=True)
        self.stats_thread = threading.Thread(target=self.stats_loop, daemon=True)
        self.pg_thread.start()
        self.stats_thread.start()
        if self.pool_probe:
            self.pool_thread = threading.Thread(target=self.pool_loop, daemon=True)
            self.pool_thread.start()

    def finish(self):
        self.stopping.set()
        self.pg_thread.join(8)
        self.stats_thread.join(8)
        if self.pool_probe:
            self.pool_thread.join(10)

    def pool_loop(self):
        while not self.stopping.wait(8):
            snapshots = budget_metrics(self.services)
            self.pool.append({"second": round(time.perf_counter() - self.started, 3),
                              "gateways": {name: fields.get("database_pool") for name, fields in snapshots.items()}})

    def pg_loop(self):
        try:
            with database() as db:
                db.execute("SET statement_timeout = '1500ms'")
                while not self.stopping.is_set():
                    snap = database_snapshot(db, self.recovery_ids)
                    self.pg.append({"second": round(time.perf_counter() - self.started, 3), **snap})
                    self.stopping.wait(1)
        except (psycopg.Error, OSError) as error:
            self.errors.append({"probe": "postgres", "error": str(error)})

    def stats_loop(self):
        while not self.stopping.is_set():
            try:
                sample = subprocess.check_output(
                    ["docker", "stats", "--no-stream", "--format", "{{json .}}", *self.container_ids],
                    cwd=ROOT, encoding="utf-8", errors="replace", timeout=8,
                )
                self.resources.append({"second": round(time.perf_counter() - self.started, 3),
                                       "containers": [json.loads(line) for line in sample.splitlines()]})
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                self.errors.append({"probe": "docker", "error": str(error)})
            self.stopping.wait(3)
