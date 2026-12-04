# S = 7402
"""Interpretation of stored readings: excursions, stuck sensors, delivery verdicts.

Pure functions over readings ordered by device time, shared by the fleet API and delivery records
so both always classify the same data the same way. Stored readings are never modified.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

INTERVAL = timedelta(seconds=10)
# Readings fetched either side of a query window, so an episode cut by the window is still
# classified by its real entry and exit steps.
CONTEXT = timedelta(hours=12)
FLATLINE_MIN_SAMPLES = 30      # 5 min of identical values; healthy carts never exceed 5 (A11)
MIN_COVERAGE = 0.9
# An excursion shorter than this could fall entirely inside a gap (A54).
MAX_GAP = timedelta(minutes=5)
CLOCK_FLAGS = {"clock_unset", "clock_ahead", "clock_skew", "ts_regression", "ts_gap"}


@dataclass
class Reading:
    device_ts: datetime
    cabin_temp_c: float | None
    flags: list[str] = field(default_factory=list)


def excursions(readings: list[Reading], lo: float, hi: float) -> list[dict]:
    """Group consecutive out-of-range readings into episodes.

    An episode is "suspect" when the step into it, or the step out of it, was flagged
    suspect_step: a > 5 °C jump in 10 s is a sensor fault, not air temperature (cart 30).
    Otherwise it is "credible". A missing reading (null) ends an episode.
    """
    episodes, cur = [], None

    def close(next_reading: Reading | None):
        if next_reading is not None and "suspect_step" in next_reading.flags:
            cur["suspect"] = True
        cur["duration_s"] = int((cur["end"] - cur["start"] + INTERVAL).total_seconds())
        cur["classification"] = "suspect" if cur.pop("suspect") else "credible"
        episodes.append(cur)

    for r in readings:
        t = r.cabin_temp_c
        kind = None if t is None else "above" if t > hi else "below" if t < lo else None
        if cur and kind != cur["kind"]:
            close(r)
            cur = None
        if kind and cur is None:
            cur = {"kind": kind, "start": r.device_ts, "end": r.device_ts, "samples": 0, "min_c": t, "max_c": t,
                   "suspect": "suspect_step" in r.flags}
        if cur:
            cur["end"] = r.device_ts
            cur["samples"] += 1
            cur["min_c"], cur["max_c"] = min(cur["min_c"], t), max(cur["max_c"], t)
    if cur:
        close(None)
    return episodes


def excursions_in_window(context: list[Reading], start: datetime, end: datetime, lo: float, hi: float) -> list[dict]:
    """Episodes overlapping [start, end), classified on the full context and clipped to the window.

    Without the context, a window inside cart 30's 3-hour sensor fault sees only 40 °C readings
    and no suspect step, and reports a credible cold-chain breach.
    """
    clipped = []
    for e in excursions(context, lo, hi):
        if e["end"] < start or e["start"] >= end:
            continue
        inside = [r for r in context if start <= r.device_ts < end and e["start"] <= r.device_ts <= e["end"]]
        temps = [r.cabin_temp_c for r in inside]
        clipped.append(e | {"start": inside[0].device_ts, "end": inside[-1].device_ts, "samples": len(inside),
                            "min_c": min(temps), "max_c": max(temps),
                            "duration_s": int((inside[-1].device_ts - inside[0].device_ts + INTERVAL).total_seconds())})
    return clipped


def flatlines(readings: list[Reading], min_samples: int = FLATLINE_MIN_SAMPLES) -> list[dict]:
    """Runs of at least `min_samples` bit-identical readings: a stuck sensor (carts 1 and 37)."""
    runs, start, n = [], 0, 0
    for i, r in enumerate(readings + [Reading(datetime.max, None)]):
        if i and r.cabin_temp_c is not None and r.cabin_temp_c == readings[start].cabin_temp_c:
            n += 1
            continue
        if n >= min_samples:
            runs.append({"start": readings[start].device_ts, "end": readings[start + n - 1].device_ts,
                         "samples": n, "value_c": readings[start].cabin_temp_c})
        start, n = i, 1
    return runs


def delivery_verdict(context: list[Reading], start: datetime, end: datetime, lo: float, hi: float) -> dict:
    """Summarise a delivery window; `context` may extend beyond it (see excursions_in_window).

    Verdicts, in priority order. Only `excursion` is a finding about the goods; the absence of an
    excursion is never reported as proof that they stayed in range.

    excursion          a credible out-of-range episode occurred
    quality_suspect    stuck sensor, suspect-only excursions, or unreliable timestamps
    insufficient_data  coverage below 90 %, a gap longer than MAX_GAP, or readings without temperature
    readings_in_range  every available reading is credible and in range, with no long gap
    no_data            no readings at all
    """
    readings = [r for r in context if start <= r.device_ts < end]
    expected = max(1, int((end - start) / INTERVAL))
    temps = [r.cabin_temp_c for r in readings if r.cabin_temp_c is not None]
    eps, flats = excursions_in_window(context, start, end, lo, hi), flatlines(readings)
    credible = [e for e in eps if e["classification"] == "credible"]
    times = [start] + [r.device_ts for r in readings] + [end]
    max_gap = max((b - a for a, b in zip(times, times[1:])), default=end - start)
    coverage = len(readings) / expected
    clock = sorted({f for r in readings for f in r.flags if f in CLOCK_FLAGS})

    findings, quality, missing = [], [], []
    if credible:
        findings.append(f"{len(credible)} credible excursion(s), {sum(e['duration_s'] for e in credible)} s out of range")
    if flats:
        quality.append(f"stuck sensor for {sum(f['samples'] for f in flats)} samples")
    if any(e["classification"] == "suspect" for e in eps):
        quality.append("suspected sensor fault produced out-of-range readings")
    if clock:
        quality.append(f"unreliable timestamps ({', '.join(clock)})")
    if coverage < MIN_COVERAGE:
        missing.append(f"coverage {coverage:.0%} below {MIN_COVERAGE:.0%}")
    if max_gap > MAX_GAP:
        missing.append(f"longest gap without a reading {int(max_gap.total_seconds())} s (limit {int(MAX_GAP.total_seconds())} s)")
    if len(temps) < len(readings):
        missing.append(f"{len(readings) - len(temps)} readings without temperature")

    if not readings:
        verdict = "no_data"
    elif credible:
        verdict = "excursion"
    elif quality:
        verdict = "quality_suspect"
    elif missing:
        verdict = "insufficient_data"
    else:
        verdict = "readings_in_range"
    reasons = findings + quality + missing
    return {
        "verdict": verdict, "reasons": reasons,
        "samples": len(readings), "expected_samples": expected, "coverage": round(min(coverage, 1.0), 4),
        "max_gap_s": int(max_gap.total_seconds()),
        "min_c": min(temps, default=None), "max_c": max(temps, default=None),
        "mean_c": round(sum(temps) / len(temps), 2) if temps else None,
        "seconds_out_of_range": sum(e["duration_s"] for e in credible),
        "excursions": eps, "flatlines": flats,
    }
