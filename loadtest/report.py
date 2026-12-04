# S = 7402
"""Comparison table and plots from loadtest/results/*/summary.json.

    .venv/bin/python -m loadtest.report

Throughput over time is read back from PostgreSQL (receipt times of each run's rows), latency
over time from Locust's stats history.
"""
import csv
import json
from datetime import datetime
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import psycopg  # noqa: E402

from loadtest.run import RESULTS, database_url  # noqa: E402

PLOTS = RESULTS / "plots"
SERIES = ("#257de0", "#f47230")          # categorical slots 1 and 2
INK, INK2, GRID = "#191919", "#666666", "#e7e7e7"


def style(ax, title, ylabel, xlabel="seconds since start"):
    ax.set_title(title, loc="left", fontsize=11, color=INK)
    ax.set_ylabel(ylabel, color=INK2)
    ax.set_xlabel(xlabel, color=INK2)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2)


def latest_runs() -> dict[str, dict]:
    runs = {}
    for path in sorted(RESULTS.glob("*/summary.json")):
        s = json.loads(path.read_text())
        # Runs that record a revision come after the registry and retry changes; keep them apart.
        key = f'{s["scenario"]}@{s["revision"]}' if s.get("revision") else s["scenario"]
        runs[key] = s | {"dir": path.parent}
    return runs


def db_series(conn, run_id, t0):
    rows = conn.execute("""SELECT floor(extract(epoch FROM received_at)) s, count(*) FROM telemetry
                           WHERE cart_id LIKE %s GROUP BY 1 ORDER BY 1""", (f"{run_id}-%",)).fetchall()
    return [(float(s) - t0, n) for s, n in rows]


def rolling(points, width=60):
    """Per-second counts -> trailing 60 s average, which removes the 60 s upload quantisation."""
    if not points:
        return [], []
    start, end = int(points[0][0]), int(points[-1][0])
    counts = dict((int(t), n) for t, n in points)
    xs, ys, window = [], [], 0
    for t in range(start, end + 1):
        window += counts.get(t, 0) - counts.get(t - width, 0)
        if t - start >= width:
            xs.append(t)
            ys.append(window / width)
    return xs, ys


def latency_history(run, name="Aggregated"):
    t0 = datetime.fromisoformat(run["started_at"]).timestamp()
    xs, p50, p95 = [], [], []
    for r in csv.DictReader(open(run["dir"] / "locust_stats_history.csv")):
        if r["Name"] != name or r["95%"] in ("N/A", "0"):
            continue
        xs.append(int(r["Timestamp"]) - t0)
        p50.append(float(r["50%"]))
        p95.append(float(r["95%"]))
    return xs, p50, p95

ORDER = ("A", "A1x", "R", "A4w", "A1x4w", "R4w", "A4s", "A1x4s", "R4s")
CONFIG = {"": "1 uvicorn worker", "4w": "4 uvicorn workers (failed attempt)", "4s": "4 gunicorn workers + load shedding"}


def throughput_plot(conn, runs, label, title, filename):
    if label not in runs:
        return
    r = runs[label]
    fig, ax = plt.subplots(figsize=(9, 4))
    t0 = datetime.fromisoformat(r["started_at"]).timestamp()
    xs, ys = rolling(db_series(conn, r["run_id"], t0))
    ax.plot(xs, ys, color=SERIES[0], linewidth=2, label=f"{r['config']['carts']:,} carts")
    ax.axhline(r["expected_records_per_s"], color=INK2, linestyle="--", linewidth=1)
    ax.annotate(f"expected {r['expected_records_per_s']:.0f}/s", (xs[-1] if xs else 0, r["expected_records_per_s"]),
                textcoords="offset points", xytext=(-4, 4), ha="right", fontsize=9, color=INK2)
    style(ax, f"Records stored per second, trailing 60 s mean (PostgreSQL) — {title}", "records/s")
    ax.legend(frameon=False, loc="lower right")
    fig.tight_layout()
    fig.savefig(PLOTS / filename, dpi=130)
    plt.close(fig)


def latency_plot(runs, label, title, filename):
    if label not in runs:
        return
    fig, ax = plt.subplots(figsize=(9, 4))
    xs, _, p95 = latency_history(runs[label])
    ax.plot(xs, p95, color=SERIES[0], linewidth=2, label=f"{runs[label]['config']['carts']:,} carts, p95")
    style(ax, f"Request latency p95, 10 s windows (Locust) — {title}", "ms")
    ax.set_yscale("log")
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(PLOTS / filename, dpi=130)
    plt.close(fig)


def latency_by_scenario(runs):
    groups = [g for g in ("A", "A1x", "R") if g in runs or f"{g}4s" in runs]
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.8))
    width = 0.38
    for ax, pct in zip(axes, ("p50_ms", "p95_ms", "p99_ms")):
        for i, (suffix, label) in enumerate((("", "1 worker"), ("4s", "4 workers + shedding"))):
            xs = [j + (i - 0.5) * width for j in range(len(groups))]
            vals = [runs[g + suffix]["locust"]["Aggregated"][pct] if g + suffix in runs else 0 for g in groups]
            bars = ax.bar(xs, vals, width=width - 0.04, color=SERIES[i], label=label)
            ax.bar_label(bars, labels=[f"{v / 1000:.1f}s" if v >= 1000 else f"{v:.0f}" for v in vals], fontsize=7, color=INK)
        ax.set_xticks(range(len(groups)), groups)
        ax.set_yscale("log")
        style(ax, pct.replace("_ms", ""), "ms (log scale)", "scenario")
    axes[0].legend(frameon=False, fontsize=8)
    fig.suptitle("Request latency by scenario, steady state: baseline vs 4 workers + load shedding", x=0.01, ha="left", fontsize=11)
    fig.tight_layout()
    fig.savefig(PLOTS / "latency_by_scenario.png", dpi=130)
    plt.close(fig)


def burst_stats(conn, r):
    backlog, n = r["config"]["burst_backlog_records"], r["config"]["burst_carts"]
    ids = [f"{r['run_id']}-{i:04d}" for i in range(1, n + 1)]
    t0 = datetime.fromisoformat(r["started_at"]).timestamp()
    done, rows = conn.execute("SELECT extract(epoch FROM max(received_at)), count(*) FROM telemetry "
                              "WHERE cart_id = ANY(%s) AND seq <= %s", (ids, backlog)).fetchone()
    series = rolling(db_series(conn, r["run_id"], t0), width=10)[1]
    return {"backlog_records": rows, "drained_after_s": round(float(done) - t0) if done else None,
            "peak_records_per_s": round(max(series)) if series else None}


def burst_plot(conn, r, title, filename):
    t0 = datetime.fromisoformat(r["started_at"]).timestamp()
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9, 6), sharex=True)
    xs, ys = rolling(db_series(conn, r["run_id"], t0), width=10)
    ax1.plot(xs, ys, color=SERIES[0], linewidth=2)
    style(ax1, f"Reconnection burst: records stored per second, trailing 10 s mean — {title}", "records/s", "")
    for name, color in (("/v1/telemetry", SERIES[0]), ("/v1/telemetry backlog", SERIES[1])):
        lx, _, p95 = latency_history(r, name)
        ax2.plot(lx, p95, color=color, linewidth=2, label=f"{'backlog' if 'backlog' in name else 'normal'} uploads, p95")
    style(ax2, "Request latency p95, 10 s windows", "ms")
    ax2.set_yscale("log")
    ax2.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(PLOTS / filename, dpi=130)
    plt.close(fig)


def main():
    PLOTS.mkdir(parents=True, exist_ok=True)
    runs = latest_runs()
    conn = psycopg.connect(database_url())

    for suffix, title in (("", "1 API worker (baseline)"), ("4w", "4 uvicorn workers (failed attempt)"),
                          ("4s", "4 workers + load shedding")):
        throughput_plot(conn, runs, f"A{suffix}", title, f"throughput_A{suffix or '_baseline'}.png")
        latency_plot(runs, f"A{suffix}", title, f"latency_A{suffix or '_baseline'}.png")
        if f"R{suffix}" in runs:
            burst_plot(conn, runs[f"R{suffix}"], title, f"reconnection_burst{suffix or '_baseline'}.png")
    latency_by_scenario(runs)

    table = ["| Run | API configuration | Carts (started) | Upload every | Expected rec/s | Achieved rec/s (steady) | HTTP req/s | p50 / p95 / p99 ms | Failed / total requests | Acked records | Rows in PostgreSQL | Duplicates absorbed | Gaps | API CPU avg / max % | DB CPU avg / max % | Locust CPU max % |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k in [*ORDER, *sorted(k for k in runs if "@" in k)]:
        if k not in runs:
            continue
        r, agg = runs[k], runs[k]["locust"]["Aggregated"]
        res, c = r["resources"], r["client_counters"]
        table.append(
            f"| {r['run_id']} | {CONFIG[k[-2:] if k[-2:] in CONFIG else ''] if '@' not in k else 'final code (rev ' + r['revision'] + '): 4 gunicorn workers + shedding + event registry + jittered retries'} | {r['config']['carts']:,} ({c.get('carts_started', 0):,}){' + burst' if r['config']['burst_carts'] else ''} "
            f"| {r['config']['upload_interval_s']:.0f} s | {r['expected_records_per_s']:.0f} | {r['achieved_records_per_s_steady']} "
            f"| {agg['requests'] / r['config']['steady_s']:.1f} | {agg['p50_ms']:.0f} / {agg['p95_ms']:.0f} / {agg['p99_ms']:.0f} "
            f"| {agg['failures']:.0f} / {agg['requests']:.0f} | {c.get('acknowledged', 0):,} | {r['postgres']['rows']:,} "
            f"| {c.get('duplicate', 0):,} | {r['postgres']['streams_with_gaps']} "
            f"| {res['api_cpu_pct']['avg']} / {res['api_cpu_pct']['max']} | {res['db_cpu_pct']['avg']} / {res['db_cpu_pct']['max']} "
            f"| {res['locust_cpu_pct']['max']} |")
    bursts = ["| Run | Backlog records stored (of 200 × 1,800 = 360,000) | Last backlog record stored at (s after test start; burst carts reconnect at 0–72 s) | Peak records/s (10 s mean) |", "|---|---|---|---|"]
    for k in ("R", "R4w", "R4s"):
        if k in runs:
            b = burst_stats(conn, runs[k])
            bursts.append(f"| {runs[k]['run_id']} | {b['backlog_records']:,} | {b['drained_after_s']} | {b['peak_records_per_s']} |")
    text = "S = 7402\n\n" + "\n".join(table) + "\n\n" + "\n".join(bursts) + "\n"
    (RESULTS / "comparison.md").write_text(text)
    print(text)

if __name__ == "__main__":
    main()
