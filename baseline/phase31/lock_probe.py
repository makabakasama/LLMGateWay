"""Sample the interval from a row-lock-held trigger to confirmed commit visibility."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os

from benchmark_ab import GATEWAYS, IMAGES, LOCAL, bench, config, database, fixture, identity, prepare_accounts


def install(db):
    db.execute("""
        CREATE OR REPLACE FUNCTION phase31_lock_probe() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE phase text;
        BEGIN
          IF TG_TABLE_NAME = 'agent_tasks' THEN
            IF NEW.id = 'hot31' AND NEW.held_tokens > OLD.held_tokens THEN
              phase := 'reserve_or_authorize';
            END IF;
          ELSIF NEW.task_id = 'hot31' AND OLD.state = 'RESERVED' AND NEW.state = 'DISPATCHED' THEN
            phase := 'legacy_dispatch';
          END IF;
          IF phase IS NOT NULL THEN
            PERFORM pg_notify('phase31_row_lock',
                json_build_object('phase', phase, 'row_lock_held_at', clock_timestamp(), 'pid', pg_backend_pid())::text);
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER phase31_lock_task AFTER UPDATE ON agent_tasks
          FOR EACH ROW EXECUTE FUNCTION phase31_lock_probe();
        CREATE TRIGGER phase31_lock_attempt AFTER UPDATE ON agent_attempts
          FOR EACH ROW EXECUTE FUNCTION phase31_lock_probe();
    """)


def sample(listener, clock, expected):
    rows = []
    for message in listener.notifies(timeout=15, stop_after=expected):
        sample = json.loads(message.payload)
        seen = clock.execute("SELECT clock_timestamp() AS observed").fetchone()["observed"]
        held = datetime.fromisoformat(sample["row_lock_held_at"])
        sample["after_commit_seen_at"] = seen.isoformat()
        sample["trigger_to_observation_ms"] = (seen - held).total_seconds() * 1000
        rows.append(sample)
    assert len(rows) == expected, rows
    return rows


def main():
    config()
    fixture.write_config = config
    os.environ["PHASE31_IMAGE"] = IMAGES["a"]
    fixture.initialize()
    records = []
    with database() as db, database() as clock:
        tokens = prepare_accounts(db)
        key, task = identity("hot_task", tokens)(0)
        install(db)
        try:
            with ThreadPoolExecutor(max_workers=1) as client:
                for version in ("a", "b"):
                    os.environ["PHASE31_IMAGE"] = IMAGES[version]
                    fixture.compose("up", "-d", "--wait", "--wait-timeout", "90", *GATEWAYS)
                    fixture.verify_request("gateway_a", key, task)
                    with database() as listener:
                        listener.execute("LISTEN phase31_row_lock")
                        for _ in range(12):
                            request = client.submit(asyncio.run, bench.load_window(
                                ("gateway_a",), "hot", key, 1, 18, once=True,
                                identity=identity("hot_task", tokens),
                            ))
                            observations = sample(listener, clock, expected=2 if version == "a" else 1)
                            values, _, _ = request.result(timeout=20)
                            assert len(values) == 1 and values[0][5:] == ("ok", "settled"), values
                            records.extend({"version": version, **row} for row in observations)
        finally:
            db.execute("DROP TRIGGER phase31_lock_task ON agent_tasks; DROP TRIGGER phase31_lock_attempt ON agent_attempts; "
                       "DROP FUNCTION phase31_lock_probe()")
    bench.json_dump(LOCAL / "lock-probe.json", {"scope": "isolated serial probe, outside formal windows", "observations": records})
    print(f"Recorded {len(records)} lock-held trigger to commit-visibility observations.")


if __name__ == "__main__":
    main()
