"""Inspect the production recovery predicates after the measured windows."""

import argparse
from pathlib import Path

from benchmark import json_dump
from fixture import LOCAL
from observe import database


PROBES = {
    "stored_receipts": ("updated_at", "(state = 'DISPATCHED' OR state = 'UNKNOWN') AND actual_tokens IS NOT NULL"),
    "expired_reservations": ("created_at", "state = 'RESERVED' AND created_at < CURRENT_TIMESTAMP - INTERVAL '60 seconds'"),
    "stale_dispatches": ("dispatched_at", "state = 'DISPATCHED' AND actual_tokens IS NULL AND "
                         "dispatched_at < CURRENT_TIMESTAMP - INTERVAL '300 seconds'"),
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, nargs="?", default=LOCAL / "recovery" / "postgres-plans.json")
    args = parser.parse_args()
    with database() as db:
        indexes = db.execute("""
            SELECT ui.indexrelname AS name, ui.idx_scan, ui.idx_tup_read, ui.idx_tup_fetch,
                   pg_relation_size(ui.indexrelid) AS bytes, pg_get_indexdef(ui.indexrelid) AS definition
            FROM pg_stat_user_indexes ui WHERE ui.relname = 'agent_attempts' ORDER BY ui.indexrelname
        """).fetchall()
        table = db.execute("""
            SELECT reltuples::bigint AS estimated_rows, pg_total_relation_size(oid) AS total_bytes
            FROM pg_class WHERE oid = 'agent_attempts'::regclass
        """).fetchone()
        with db.transaction(force_rollback=True):
            db.execute("""
                INSERT INTO agent_attempts (id, task_id, model_name, channel_id, state, reserved_tokens,
                                            created_at, dispatched_at, updated_at)
                VALUES ('phase3-plan-reserved', 'phase3-plan', 'gpt-4o-mini', 1, 'RESERVED', 100,
                        NOW() - INTERVAL '10 minutes', NULL, NOW()),
                       ('phase3-plan-dispatch', 'phase3-plan', 'gpt-4o-mini', 1, 'DISPATCHED', 100,
                        NOW() - INTERVAL '10 minutes', NOW() - INTERVAL '10 minutes', NOW())
            """)
            db.execute("""
                INSERT INTO agent_attempts (id, task_id, model_name, channel_id, state, reserved_tokens,
                                            actual_tokens, created_at, dispatched_at, updated_at)
                SELECT 'phase3-plan-receipt-' || i, 'phase3-plan', 'gpt-4o-mini', 1, 'DISPATCHED', 100, 10,
                       NOW(), NOW(), NOW()
                FROM generate_series(1, 1000) i
            """)
            db.execute("ANALYZE agent_attempts")
            explain = {}
            for name, (column, predicate) in PROBES.items():
                result = db.execute(f"""
                    EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
                    SELECT * FROM agent_attempts WHERE {predicate}
                    ORDER BY {column}, id LIMIT 1 FOR UPDATE SKIP LOCKED
                """).fetchone()
                explain[name] = next(iter(result.values()))
    json_dump(args.output, {"table_before_seed": table, "indexes_before_seed": indexes,
                           "plans_with_transaction_local_fixture": explain})


if __name__ == "__main__":
    main()
