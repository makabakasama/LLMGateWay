"""Create CSVs and engineering figures from the saved round files."""

import argparse
from collections import Counter, defaultdict
import csv
import gzip
import json
from pathlib import Path
import statistics

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter, LogLocator, NullFormatter


LABELS = {
    "original": "Upstream release",
    "source_ordinary": "Source / ordinary",
    "agent_routing": "Source / Agent Routing",
    "full_single_independent": "Budget / 1 GW / independent",
    "full_single_hot": "Budget / 1 GW / hot task",
    "full_dual_independent": "Budget / 2 GW / independent",
    "full_dual_hot": "Budget / 2 GW / hot task",
}
STYLE = {
    "original": ("#394654", "-"), "source_ordinary": ("#09677e", "-"), "agent_routing": ("#93479e", "-"),
    "full_single_independent": ("#28683e", "-"), "full_dual_independent": ("#28683e", "--"),
    "full_single_hot": ("#a95014", "-"), "full_dual_hot": ("#a95014", "--"),
}


def read_rounds(folder):
    for path in sorted(folder.glob("*.json.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            yield json.load(stream)


def write_csv(path, rows):
    with path.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def query_class(query):
    upper = query.upper()
    if upper.startswith('UPDATE "USERS"') and '"QUOTA"=' in upper:
        return "commercial_wallet"
    if upper.startswith('UPDATE "USERS"'):
        return "commercial_user_counters"
    if upper.startswith('UPDATE "TOKENS"'):
        return "commercial_token_usage"
    if upper.startswith('UPDATE "CHANNELS"'):
        return "commercial_channel_usage"
    if "AGENT_TASKS" in upper:
        return "agent_task_ledger"
    if "AGENT_ATTEMPTS" in upper:
        return "agent_attempt"
    return "other"


def mib(value):
    amount = value.split("/", 1)[0].strip()
    for unit, multiplier in (("GiB", 1024), ("MiB", 1), ("KiB", 1 / 1024), ("B", 1 / 1048576)):
        if amount.endswith(unit):
            return float(amount[:-len(unit)].strip()) * multiplier
    raise ValueError(value)


def summarize_round(raw):
    info = raw["result"]
    samples = [row for row in raw["pg_samples"] if row["second"] <= info["formal_seconds"]]
    docker = [row for row in raw["docker_samples"] if row["second"] <= info["formal_seconds"]]
    locks = Counter()
    locking_samples = 0
    connection_peak = 0
    active_peak = 0
    for snap in samples:
        found = False
        rows = [row for row in snap["activity"] if row["application_name"].startswith("benchmark-")]
        connection_peak = max(connection_peak, sum(row["connections"] for row in rows))
        active_peak = max(active_peak, sum(row["connections"] for row in rows if row["state"] == "active"))
        for row in rows:
            if row["wait_event_type"] == "Lock":
                found = True
                locks[query_class(row["waiting_query"] or "")] += row["connections"]
        locking_samples += int(found)
    cpu = defaultdict(list)
    memory = defaultdict(list)
    for snap in docker:
        for container in snap["containers"]:
            role = container["Name"].split("-phase3-", 1)[-1].rsplit("-", 1)[0]
            cpu[role].append(float(container["CPUPerc"].rstrip("%")))
            memory[role].append(mib(container["MemUsage"]))
    transactions = Counter()
    tx_ms = Counter()
    paired_gateway_metrics = 0
    for service, current in raw["metrics_after"].items():
        before = raw["metrics_before"].get(service, {}).get("transactions")
        if before is None or "transactions" not in current:
            continue
        paired_gateway_metrics += 1
        for op, values in current.get("transactions", {}).items():
            transactions[op] += values["count"] - before.get(op, {}).get("count", 0)
            tx_ms[op] += values["total_ms"] - before.get(op, {}).get("total_ms", 0)
    sql_ms = Counter()
    sql_calls = Counter()
    for statement in raw["statements"]:
        cls = query_class(statement["query"])
        sql_ms[cls] += statement["total_exec_time"]
        sql_calls[cls] += statement["calls"]
    summary = info["summary"]
    return {
        "scenario": info["scenario"], "concurrency": info["concurrency"], "repeat": info["repeat"],
        "seconds": info["formal_seconds"], "qps": summary["qps"], "p50_ms": summary["p50_ms"],
        "p95_ms": summary["p95_ms"], "p99_ms": summary["p99_ms"], "error_rate": summary["error_rate"],
        "valid": summary["valid_completed"], "errors": summary["errors"],
        "client_cpu_1core_pct": summary["client_cpu_percent_one_core"], "pg_samples": len(samples),
        "docker_samples": len(docker), "lock_sample_pct": 100 * locking_samples / len(samples) if samples else None,
        "peak_connections": connection_peak, "peak_active_connections": active_peak,
        "db_cpu_median_pct": statistics.median(cpu["db"]) if cpu["db"] else None,
        "db_memory_peak_mib": max(memory["db"], default=None),
        "mock_cpu_median_pct": statistics.median(cpu["mock"]) if cpu["mock"] else None,
        "mock_memory_peak_mib": max(memory["mock"], default=None),
        "gateway_cpu_median_pct": sum(statistics.median(cpu[k]) for k in info["services"] if cpu[k]),
        "gateway_memory_peak_mib": sum(max(memory[k], default=0) for k in info["services"]),
        "wallet_waiter_samples": locks["commercial_wallet"] + locks["commercial_user_counters"],
        "agent_task_waiter_samples": locks["agent_task_ledger"],
        "agent_attempt_waiter_samples": locks["agent_attempt"],
        "wallet_statement_avg_ms": ((sql_ms["commercial_wallet"] + sql_ms["commercial_user_counters"])
                                    / max(1, sql_calls["commercial_wallet"] + sql_calls["commercial_user_counters"])),
        "agent_task_statement_avg_ms": sql_ms["agent_task_ledger"] / max(1, sql_calls["agent_task_ledger"]),
        "paired_gateway_metrics": paired_gateway_metrics,
        **{f"{op}_tx_calls": transactions[op] for op in ("reserve", "dispatch", "receipt", "settle", "recover")},
        **{f"{op}_tx_mean_ms": tx_ms[op] / transactions[op] if transactions[op] else None
           for op in ("reserve", "dispatch", "receipt", "settle", "recover")},
        "used_delta": info["ledger"]["used_delta"],
        "held_delta": info["ledger"]["held_delta"], "ledger_consistent": info["ledger"]["consistent"],
        "usage_matches": info["ledger"]["normal_usage_matches"],
    }


def aggregate(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["scenario"], row["concurrency"]].append(row)
    result = []
    for (name, concurrency), group in sorted(grouped.items()):
        entry = {"scenario": name, "concurrency": concurrency, "repeats": len(group)}
        for key in ("qps", "p50_ms", "p95_ms", "p99_ms", "lock_sample_pct", "peak_connections",
                    "peak_active_connections", "db_cpu_median_pct", "db_memory_peak_mib", "gateway_cpu_median_pct",
                    "gateway_memory_peak_mib", "wallet_statement_avg_ms", "agent_task_statement_avg_ms",
                    "reserve_tx_mean_ms", "dispatch_tx_mean_ms", "receipt_tx_mean_ms", "settle_tx_mean_ms",
                    "recover_tx_mean_ms", "client_cpu_1core_pct"):
            values = [row[key] for row in group if row[key] is not None]
            entry[key] = statistics.median(values) if values else None
        entry["qps_min"] = min(row["qps"] for row in group)
        entry["qps_max"] = max(row["qps"] for row in group)
        entry["error_rate"] = sum(row["errors"] for row in group) / max(1, sum(row["valid"] + row["errors"] for row in group))
        for key in ("wallet_waiter_samples", "agent_task_waiter_samples", "agent_attempt_waiter_samples"):
            entry[key] = sum(row[key] for row in group)
        result.append(entry)
    return result


def main_figures(output, rows):
    fig, axes = plt.subplots(2, 2, figsize=(12, 7), layout="constrained")
    measured = sorted({row["concurrency"] for row in rows if row["repeats"] == 3})
    for name, label in LABELS.items():
        select = [row for row in rows if row["scenario"] == name and row["repeats"] == 3]
        if not select:
            continue
        color, linestyle = STYLE[name]
        for ax, field in zip(axes.flat, ("qps", "p50_ms", "p95_ms", "p99_ms")):
            x = [row["concurrency"] for row in select]
            y = [row[field] for row in select]
            ax.plot(x, y, color=color, linestyle=linestyle, marker="s" if linestyle == "--" else "o", ms=4, label=label)
            if field == "qps":
                ax.fill_between(x, [row["qps_min"] for row in select], [row["qps_max"] for row in select],
                                color=color, alpha=0.09)
    for ax, title, ylabel in zip(axes.flat, ("Successful throughput", "P50", "P95", "P99"),
                                ("requests / s", "milliseconds", "milliseconds", "milliseconds")):
        ax.set(title=title, xlabel="Concurrent clients", ylabel=ylabel)
        ax.set_xscale("log")
        ax.set_xticks(measured, [str(value) for value in measured])
        ax.grid(alpha=0.25)
        if title != "Successful throughput":
            ax.set_yscale("log")
            ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1, 2, 5)))
            ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}"))
            ax.yaxis.set_minor_formatter(NullFormatter())
    fig.suptitle("Gateway benchmark · Median of three 60-second repeats", x=0.05, ha="left", fontsize=15)
    axes[0, 0].legend(fontsize=8)
    fig.savefig(output / "throughput-latency.png", dpi=180, bbox_inches="tight")
    plt.close(fig)


def recovery_figure(output, raw):
    fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4), layout="constrained")
    qps = defaultdict(dict)
    plotted = set()
    for round_data in raw:
        result = round_data["result"]
        name = result["scenario"]
        if name != "recovery_idle":
            qps[name][result["repeat"]] = result["summary"]["qps"]
        samples = [(row["second"], row["recovery"]["settled"]) for row in round_data["pg_samples"]
                   if "recovery" in row and row["second"] <= result["formal_seconds"]]
        if samples:
            label = "Workers with online traffic" if name == "recovery_online_backlog" else "Workers without traffic"
            color = "#a95014" if name == "recovery_online_backlog" else "#09677e"
            left.plot(*zip(*samples), color=color, alpha=0.65, label=label if label not in plotted else None)
            plotted.add(label)
    left.set(xlabel="Seconds from observation start", ylabel="Receipts settled", title="Recovery progress by repeat")
    left.legend()
    names = ("recovery_online_control", "recovery_online_backlog")
    for repeat in sorted(qps[names[0]].keys() & qps[names[1]].keys()):
        right.plot([0, 1], [qps[name][repeat] for name in names], marker="o", color="#09677e", alpha=0.7)
    right.set_xticks([0, 1], ["No backlog", "Seeded backlog"])
    right.set(ylabel="Successful requests / s", title="Online throughput")
    for ax in (left, right):
        ax.grid(alpha=0.25)
    fig.savefig(output / "recovery-contention.png", dpi=180, bbox_inches="tight")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("main", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--recovery", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    raw = list(read_rounds(args.main))
    rows = [summarize_round(item) for item in raw]
    summary = aggregate(rows)
    write_csv(args.output / "rounds.csv", rows)
    write_csv(args.output / "summary.csv", summary)
    main_figures(args.output, summary)
    if args.recovery:
        recovery = list(read_rounds(args.recovery))
        write_csv(args.output / "recovery-rounds.csv", [summarize_round(item) for item in recovery])
        recovery_figure(args.output, recovery)


if __name__ == "__main__":
    main()
