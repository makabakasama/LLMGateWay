"""Summarize one set of matched raw A/B windows and optionally render a figure."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "phase3"))
from analyze import read_rounds, summarize_round, write_csv, plt


OPERATIONS = ("reserve", "dispatch", "authorize", "receipt", "settle")
PROFILES = {"single_account": "Independent tasks / one wallet", "multi_account": "Independent tasks / many wallets",
            "hot_task": "One hot task"}


def sql_family(sql):
    query = sql.strip().lower()
    if "/* agent_authorize */" in query or query.startswith("with owned as ("):
        return "atomic_authorize"
    if query.startswith('insert into "agent_attempts"'):
        return "legacy_attempt_insert"
    if query.startswith('select * from "agent_tasks"') and "user_id" in query:
        return "legacy_owner_select"
    if query.startswith('select * from "agent_tasks"') and "for update" in query:
        return "legacy_task_lock"
    if query.startswith('update "agent_tasks"') and "held_tokens +" in query:
        return "legacy_reserve_update"
    if query.startswith('update "agent_attempts"') and '"dispatched_at"' in query:
        return "legacy_dispatch_update"
    if query.startswith('select * from "agent_attempts"') and "for update" in query and "skip locked" not in query:
        return "attempt_lock_shared"
    return query if query in ("begin", "commit", "rollback") else "other"


def budget_operation_delta(raw, op):
    totals = Counter()
    instrumented = False
    paired = 0
    for gateway, stats in raw["metrics_after"].items():
        before = raw["metrics_before"].get(gateway, {})
        if "transactions" not in before or "transactions" not in stats:
            continue
        paired += 1
        after_row = stats["transactions"].get(op, {})
        prior_row = before["transactions"].get(op, {})
        instrumented |= "commit_total_ms" in after_row
        for metric, amount in after_row.items():
            if metric != "max_ms":
                totals[metric] += amount - prior_row.get(metric, 0)
    return totals, instrumented, paired


def row(raw):
    r = summarize_round(raw)
    r["version"], r["profile"] = r["scenario"].split("_", 1)
    counts = Counter()
    for query in raw["statements"]:
        counts[sql_family(query["query"])] += query["calls"]
    for name in ("atomic_authorize", "legacy_attempt_insert", "legacy_owner_select", "legacy_task_lock",
                 "legacy_reserve_update", "legacy_dispatch_update", "attempt_lock_shared", "begin", "commit", "rollback"):
        r["sql_" + name] = counts[name]
    wait_count, wait_ns, pool_pairs = 0, 0, 0
    sampled_in_use = []
    for service, fields in raw["metrics_after"].items():
        before = raw["metrics_before"].get(service, {}).get("database_pool")
        after = fields.get("database_pool")
        if before is not None and after is not None:
            pool_pairs += 1
            wait_count += after["WaitCount"] - before["WaitCount"]
            wait_ns += after["WaitDuration"] - before["WaitDuration"]
    for sample in raw.get("pool_samples", []):
        if sample["second"] <= r["seconds"]:
            pools = sample["gateways"]
            if pools and all(pool is not None for pool in pools.values()):
                sampled_in_use.append(sum(pool["InUse"] for pool in pools.values()))
    r.update(pool_pairs=pool_pairs, pool_wait_count=wait_count if pool_pairs else None,
             pool_wait_ms=wait_ns / 1e6 if pool_pairs else None,
             pool_peak_in_use=max(sampled_in_use, default=None))
    for op in OPERATIONS:
        totals, split, paired = budget_operation_delta(raw, op)
        r[f"{op}_tx_count"] = totals["count"] if paired else None
        r[f"{op}_tx_ms"] = totals["total_ms"] / totals["count"] if totals["count"] else None
        r[f"{op}_body_ms"] = totals["work_total_ms"] / totals["count"] if split and totals["count"] else None
        r[f"{op}_begin_ms"] = totals["begin_total_ms"] / totals["count"] if split and totals["count"] else None
        r[f"{op}_commit_ms"] = totals["commit_total_ms"] / totals["commit_count"] if split and totals["commit_count"] else None
    for flag in ("unknown", "released", "pending_settlement"):
        ended = sum(task[flag] for task in raw["ledger_after"])
        r[flag + "_ending"] = ended
        r[flag + "_delta"] = ended - sum(task[flag] for task in raw["ledger_before"])
    return r


def grouped(rows):
    bands = defaultdict(list)
    for item in rows:
        bands[item["version"], item["profile"], item["concurrency"]].append(item)
    summary = []
    for (version, profile, concurrency), samples in sorted(bands.items()):
        entry = dict(version=version, profile=profile, concurrency=concurrency, repeats=len(samples))
        fields = ["qps", "p50_ms", "p95_ms", "p99_ms", "peak_connections", "wallet_waiter_samples",
                  "agent_task_waiter_samples", "pool_wait_count", "pool_wait_ms", "pool_peak_in_use"]
        fields += [f"{operation}_{metric}" for operation in OPERATIONS
                   for metric in ("tx_count", "tx_ms", "begin_ms", "body_ms", "commit_ms")]
        for field in fields:
            values = [r[field] for r in samples if r[field] is not None]
            entry[field] = statistics.median(values) if values else None
        entry["error_rate"] = sum(r["errors"] for r in samples) / sum(r["valid"] + r["errors"] for r in samples)
        summary.append(entry)
    return summary


def plot(summary, output):
    fig, axes = plt.subplots(1, 2, figsize=(11, 4.6), layout="constrained")
    for (profile, title), color in zip(PROFILES.items(), ("#136c85", "#087c4e", "#ad5422")):
        for version, style, marker in (("a", "--", "o"), ("b", "-", "s")):
            rows = [r for r in summary if r["profile"] == profile and r["version"] == version]
            for ax, key in zip(axes, ("qps", "p95_ms")):
                ax.plot([r["concurrency"] for r in rows], [r[key] for r in rows], ls=style, marker=marker,
                        color=color, label=f"{title} · {version.upper()}")
    for ax, title, ylabel in zip(axes, ("Successful throughput", "P95 success latency"), ("requests / s", "milliseconds")):
        ax.set(title=title, xlabel="Concurrent requests", ylabel=ylabel, xscale="log")
        levels = sorted({r["concurrency"] for r in summary})
        ax.set_xticks(levels, [str(i) for i in levels])
        ax.grid(alpha=0.22)
    axes[1].set_yscale("log")
    axes[0].legend(fontsize=7)
    fig.savefig(output / "ab-performance.png", dpi=180)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    rows = [row(raw) for raw in read_rounds(args.input)]
    summary = grouped(rows)
    write_csv(args.output / "rounds.csv", rows)
    write_csv(args.output / "summary.csv", summary)
    plot(summary, args.output)


if __name__ == "__main__":
    main()
