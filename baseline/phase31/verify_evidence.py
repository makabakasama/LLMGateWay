"""Validate archived A/B windows and summarize their stopping conditions."""
import argparse
from collections import Counter, defaultdict
import csv
import gzip
from itertools import product
import json
from pathlib import Path
from statistics import median


PROFILES = ("single_account", "multi_account", "hot_task")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def stopping_conditions(groups):
    results = {}
    for name, levels in sorted(groups.items()):
        if 25 not in levels:
            continue
        current, previous = levels[25], levels[10]
        reasons = []
        if sum(r["error_rate"] >= 0.01 for r in current) >= 2:
            reasons.append("At least two rounds reached 1% non-budget errors.")
        if sum(r["client_cpu_percent_one_core"] >= 90 for r in current) >= 2:
            reasons.append("At least two rounds reached 90% load generator CPU on one core.")
        if (median(r["qps"] for r in current) < 1.1 * median(r["qps"] for r in previous)
                and median(r["p95_ms"] or 0 for r in current) >= max(100, 2 * median(r["p95_ms"] or 0 for r in previous))):
            reasons.append("Throughput grew less than 10% while P95 at least doubled and reached 100 ms.")
        results[name] = reasons
    return results


def check_windows(path):
    env = read_json(path / "environment.json")
    complete = read_json(path / "complete.json")
    expected = {
        f"{version}_{profile}-c{concurrency:03}-r{repeat}"
        for version, profile, concurrency, repeat in product(
            ("a", "b"), PROFILES, env["levels"], range(1, env["repeats"] + 1)
        )
    }
    assert complete == {"rounds": len(expected), "seconds": env["seconds"]}
    assert {f.name.removesuffix(".json.gz") for f in path.glob("*.json.gz")} == expected
    assert {f.name.removesuffix(".csv.gz") for f in path.glob("*.csv.gz")} == expected
    journal = [json.loads(line) for line in (path / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert Counter(entry["round"] for entry in journal) == Counter(expected)
    totals = Counter()
    outcomes = Counter()
    statuses = Counter()
    groups = defaultdict(lambda: defaultdict(list))
    for stem in sorted(expected):
        with gzip.open(path / f"{stem}.json.gz", "rt", encoding="utf-8") as stream:
            raw = json.load(stream)
        with gzip.open(path / f"{stem}.csv.gz", "rt", encoding="utf-8", newline="") as stream:
            requests = list(csv.DictReader(stream))
        result = raw["result"]
        summary = result["summary"]
        assert result["id"] == stem and result["formal_seconds"] == env["seconds"], stem
        assert len(requests) == summary["started"], stem
        assert Counter(row["outcome"] for row in requests) == summary["outcomes"], stem
        assert all(row["status"] != "429" for row in requests), stem
        assert result["ledger"]["consistent"], stem
        assert raw["pg_samples"] and raw["docker_samples"], stem
        for sample in (raw["metrics_before"], raw["metrics_after"]):
            assert set(sample) == set(env["gateways"]), stem
            assert all("transactions" in node for node in sample.values()), stem
            if stem.startswith("b_"):
                assert all(isinstance(node.get("database_pool"), dict)
                           and {"InUse", "WaitCount", "WaitDuration"} <= node["database_pool"].keys()
                           for node in sample.values()), stem
        outcomes.update(summary["outcomes"])
        statuses.update(summary["budget_response_status"])
        totals["requests"] += summary["started"]
        totals["observer_errors"] += len(result["observer_errors"])
        totals["rounds_exact_success_accounting"] += result["ledger"]["normal_usage_matches"]
        totals["rounds_matching_mock_usage"] += result["ledger"]["used_delta"] == result["mock_call_delta"] * 10
        totals["rounds_with_pending_receipts_at_snapshot"] += any(
            task["pending_settlement"] for task in raw["ledger_after"]
        )
        groups[result["scenario"]][result["concurrency"]].append(summary)
    return {"windows": len(expected), **totals, "outcomes": dict(outcomes),
            "budget_response_statuses": dict(statuses), "stopping_conditions_at_25": stopping_conditions(groups)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    print(json.dumps(check_windows(args.path), indent=2))
