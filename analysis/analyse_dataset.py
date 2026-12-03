# S = 7402
"""Reproducible analysis of dataset/telemetry_7402.csv.

Writes analysis/output/{summary.json, cart_summary.csv, report.md, *.png}.
The raw file is read-only; its SHA-256 is checked before anything else runs.
Detection rules are generic (thresholds below), not tuned to specific cart IDs.
"""
import hashlib
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "dataset" / "telemetry_7402.csv"
OUT = ROOT / "analysis" / "output"
RAW_SHA256 = "bf64246b701176d479d22447c41f85f18ac29a26f5af670f8e7500b99e351ce1"

INTERVAL_S = 10
SPEC_LO, SPEC_HI = 2.0, 8.0
PLAUSIBLE_TEMP = (-30.0, 60.0)
STEP_FAULT_C = 5.0          # a closed insulated cabin cannot move this far in 10 s
FLATLINE_MIN_SAMPLES = 30   # 5 min of bit-identical readings; normal noise never repeats this long
SHORT_CYCLE_FACTOR = 3      # compressor starts vs fleet median
BAND_SHIFT_C = 0.25         # thermostat switching point vs fleet median

INK, MUTED, GRID = "#0b0b0b", "#898781", "#e4e3df"
BLUE, ORANGE, AQUA, RED = "#2a78d6", "#eb6834", "#1baf7a", "#d03b3b"
plt.rcParams.update({
    "figure.facecolor": "#fcfcfb", "axes.facecolor": "#fcfcfb", "axes.edgecolor": MUTED,
    "axes.labelcolor": INK, "xtick.color": MUTED, "ytick.color": MUTED, "axes.grid": True,
    "grid.color": GRID, "grid.linewidth": 0.6, "axes.spines.top": False, "axes.spines.right": False,
    "font.size": 9, "lines.linewidth": 1.2,
})


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def runs(mask):
    """Yield (start_idx, end_idx) of consecutive True runs in a boolean array."""
    m = np.concatenate([[False], np.asarray(mask, bool), [False]])
    d = np.diff(m.astype(int))
    return list(zip(np.where(d == 1)[0], np.where(d == -1)[0] - 1))


def load():
    raw = pd.read_csv(RAW, dtype=str, keep_default_na=False)
    cols = ["cart_id", "ts_s", "cabin_temp", "door", "compressor", "soc_pct"]
    assert list(raw.columns) == cols, raw.columns
    num = raw.apply(pd.to_numeric, errors="coerce")
    return raw, num


def check_values(raw, num):
    invalid = {c: int(num[c].isna().sum()) for c in num.columns}
    empty = {c: int((raw[c].str.strip() == "").sum()) for c in raw.columns}
    domain = {
        "door_not_binary": int((~num.door.isin([0, 1])).sum()),
        "compressor_not_binary": int((~num.compressor.isin([0, 1])).sum()),
        "soc_out_of_0_100": int((~num.soc_pct.between(0, 100)).sum()),
        "temp_physically_implausible": int((~num.cabin_temp.between(*PLAUSIBLE_TEMP)).sum()),
        "ts_not_multiple_of_interval": int((num.ts_s % INTERVAL_S != 0).sum()),
    }
    return {"non_numeric": invalid, "empty": empty, "domain": domain}


def check_duplicates(num):
    key = ["cart_id", "ts_s"]
    exact = num.duplicated(keep="first")
    keydup = num.duplicated(key, keep="first")
    conflicting = num[num.duplicated(key, keep=False)].groupby(key).nunique().gt(1).any(axis=1).sum()
    pos = np.arange(len(num))
    first_pos = pd.Series(pos[~keydup], index=pd.MultiIndex.from_frame(num.loc[~keydup, key]))
    dup_pos = pos[keydup]
    distance = dup_pos - first_pos.loc[pd.MultiIndex.from_frame(num.loc[keydup, key])].to_numpy()
    return {
        "rows_total": len(num),
        "exact_duplicate_rows": int(exact.sum()),
        "key_duplicate_rows": int(keydup.sum()),
        "keys_with_conflicting_values": int(conflicting),
        "duplicate_row_distance_from_original": {"min": int(distance.min()), "max": int(distance.max())} if len(distance) else None,
        "duplicates_per_cart": num[keydup].groupby("cart_id").size().describe()[["min", "50%", "max"]].to_dict(),
        "carts_with_duplicates": int(num[keydup].cart_id.nunique()),
    }


def check_ordering(num):
    backwards = num.groupby("cart_id").ts_s.diff().lt(0).sum()
    return {"rows_with_ts_lower_than_previous_row_same_cart": int(backwards),
            "carts_contiguous_in_file": bool((num.cart_id.diff().fillna(0) != 0).sum() == num.cart_id.nunique() - 1)}


def check_intervals(df, rates, expected_samples):
    gaps = []
    for cid, c in df.groupby("cart_id"):
        c = c.reset_index(drop=True)
        dt = c.ts_s.diff()
        for i in c.index[dt.fillna(INTERVAL_S) != INTERVAL_S]:
            before, after = c.loc[i - 1], c.loc[i]
            missing = int(dt[i] // INTERVAL_S - 1)
            # If samples were truly lost, the compressor would have moved temperature by roughly
            # rate * missing_samples. A near-zero change across the gap means no time actually passed.
            rate = rates.loc[cid, int(before.compressor)]
            gaps.append({
                "cart_id": int(cid), "ts_before": int(before.ts_s), "ts_after": int(after.ts_s),
                "gap_s": int(dt[i]), "implied_missing_samples": missing,
                "temp_before": before.cabin_temp, "temp_after": after.cabin_temp,
                "soc_before": before.soc_pct, "soc_after": after.soc_pct,
                "compressor_before_after": [int(before.compressor), int(after.compressor)],
                "expected_temp_change_if_time_passed": round(float(rate * missing), 2),
                "observed_temp_change": round(float(after.cabin_temp - before.cabin_temp), 2),
                "cart_sample_count": len(c), "cart_last_ts": int(c.ts_s.iloc[-1]),
            })
    counts = df.groupby("cart_id").size()
    return {
        "expected_samples_per_cart": expected_samples,
        "carts_with_sample_count_mismatch": {int(k): int(v) for k, v in counts[counts != expected_samples].items()},
        "carts_ending_after_window": {int(k): int(v) for k, v in df.groupby("cart_id").ts_s.max().items() if v > (expected_samples - 1) * INTERVAL_S},
        "irregular_intervals": gaps,
    }


def temp_rates(df, exclude):
    """Median per-sample temperature change with door closed, by compressor state, per cart."""
    d = df.assign(dT=df.groupby("cart_id").cabin_temp.diff())
    d = d[(d.door == 0) & ~exclude & d.dT.abs().lt(STEP_FAULT_C)]
    return d.groupby(["cart_id", "compressor"]).dT.mean().unstack()


def check_temperature(df):
    dT = df.groupby("cart_id").cabin_temp.diff()
    episodes = []
    for cid, c in df.groupby("cart_id"):
        c = c.reset_index(drop=True)
        out = (c.cabin_temp > SPEC_HI) | (c.cabin_temp < SPEC_LO)
        for s, e in runs(out):
            entry = c.cabin_temp[s] - c.cabin_temp[s - 1] if s > 0 else np.nan
            exit_ = c.cabin_temp[e + 1] - c.cabin_temp[e] if e + 1 < len(c) else np.nan
            seg = c.loc[s:e]
            episodes.append({
                "cart_id": int(cid), "start_ts": int(c.ts_s[s]), "end_ts": int(c.ts_s[e]),
                "samples": int(e - s + 1), "duration_min": round((e - s + 1) * INTERVAL_S / 60, 1),
                "kind": "above_8C" if seg.cabin_temp.mean() > SPEC_HI else "below_2C",
                "min": seg.cabin_temp.min(), "max": seg.cabin_temp.max(),
                "entry_step_c": round(float(entry), 2), "exit_step_c": round(float(exit_), 2),
                "door_open_samples": int(seg.door.sum()), "compressor_duty": round(float(seg.compressor.mean()), 3),
                "classification": "sensor_fault_suspected"
                if abs(entry) > STEP_FAULT_C or abs(exit_) > STEP_FAULT_C else "possible_real_excursion",
            })
    flat = []
    for cid, c in df.groupby("cart_id"):
        c = c.reset_index(drop=True)
        same = c.cabin_temp.diff().eq(0).to_numpy()
        for s, e in runs(same):
            n = e - s + 2
            if n >= FLATLINE_MIN_SAMPLES:
                seg = c.loc[s - 1:e]
                flat.append({"cart_id": int(cid), "start_ts": int(c.ts_s[s - 1]), "end_ts": int(c.ts_s[e]),
                             "samples": int(n), "hours": round(n * INTERVAL_S / 3600, 2),
                             "value": float(c.cabin_temp[s]), "compressor_duty_during": round(float(seg.compressor.mean()), 3),
                             "compressor_starts_during": int((seg.compressor.diff() == 1).sum())})
    max_run_other = int(max(
        (e - s + 2 for cid, c in df.groupby("cart_id") for s, e in runs(c.cabin_temp.diff().eq(0).to_numpy())
         if cid not in {f["cart_id"] for f in flat}), default=0))
    return {
        "rows_above_8C": int((df.cabin_temp > SPEC_HI).sum()),
        "rows_below_2C": int((df.cabin_temp < SPEC_LO).sum()),
        "abs_step_p99_9": round(float(dT.abs().quantile(0.999)), 3),
        "abs_step_max": round(float(dT.abs().max()), 2),
        "steps_over_threshold": int((dT.abs() > STEP_FAULT_C).sum()),
        "excursion_episodes": episodes,
        "flatlines": flat,
        "longest_identical_run_on_unaffected_carts": max_run_other,
    }


def check_thermostat(df, exclude):
    d = df[~exclude].copy()
    prev = d.groupby("cart_id").compressor.shift()
    on, off = d[(d.compressor == 1) & (prev == 0)], d[(d.compressor == 0) & (prev == 1)]
    t = pd.DataFrame({
        "compressor_starts": on.groupby("cart_id").size(),
        "t_on_median": on.groupby("cart_id").cabin_temp.median(),
        "t_off_median": off.groupby("cart_id").cabin_temp.median(),
    }).reindex(df.cart_id.unique()).fillna({"compressor_starts": 0})
    med = t.median()
    short = t.index[t.compressor_starts > SHORT_CYCLE_FACTOR * med.compressor_starts].tolist()
    normal = t.drop(short)
    shifted = normal.index[((normal.t_on_median - med.t_on_median).abs() > BAND_SHIFT_C)
                           | ((normal.t_off_median - med.t_off_median).abs() > BAND_SHIFT_C)].tolist()
    switching = {int(cid): {
        "on": on[on.cart_id == cid][["ts_s", "cabin_temp"]].values.tolist(),
        "off": off[off.cart_id == cid][["ts_s", "cabin_temp"]].values.tolist()} for cid in shifted}
    return t, {
        "fleet_median": {k: round(float(v), 2) for k, v in med.items()},
        "fleet_band_typical": {"t_on_range": [float(normal.drop(shifted).t_on_median.min()), float(normal.drop(shifted).t_on_median.max())],
                               "t_off_range": [float(normal.drop(shifted).t_off_median.min()), float(normal.drop(shifted).t_off_median.max())]},
        "short_cycling_carts": {int(c): t.loc[c].round(2).to_dict() for c in short},
        "shifted_band_carts": {int(c): t.loc[c].round(2).to_dict() for c in shifted},
        "shifted_band_switching_points": switching,
    }


def check_door(df, rates):
    events = []
    for cid, c in df.groupby("cart_id"):
        c = c.reset_index(drop=True)
        for s, e in runs(c.door.eq(1).to_numpy()):
            seg = c.loc[s:e]
            rate = seg.cabin_temp.diff().mean() if len(seg) > 1 else np.nan
            events.append({"cart_id": int(cid), "start_ts": int(c.ts_s[s]), "samples": int(e - s + 1),
                           "duration_min": round((e - s + 1) * INTERVAL_S / 60, 1),
                           "temp_start": c.cabin_temp[s], "temp_max": seg.cabin_temp.max(),
                           "compressor_duty": round(float(seg.compressor.mean()), 2),
                           "warming_rate_c_per_10s": None if np.isnan(rate) else round(float(rate), 4)})
    ev = pd.DataFrame(events)
    long_ = ev[ev.samples > 1]
    closed_off = float(rates[0].median())
    return {
        "events": len(ev), "carts_with_door_events": int(ev.cart_id.nunique()),
        "single_sample_events": int((ev.samples == 1).sum()),
        "multi_sample_events": long_.to_dict("records"),
        "closed_compressor_off_rate_c_per_10s": round(closed_off, 4),
        "open_compressor_off_rate_c_per_10s": round(float(long_[long_.compressor_duty == 0].warming_rate_c_per_10s.mean()), 4),
    }


def check_soc(df):
    d = df.groupby("cart_id").soc_pct.diff()
    g = df.groupby("cart_id")
    per = g.agg(soc_start=("soc_pct", "first"), soc_end=("soc_pct", "last"), duty=("compressor", "mean"))
    used = per.soc_start - per.soc_end
    # Elapsed time two ways: by device clock, and by sample count x 10 s. They differ only if the clock jumped.
    per["drain_pct_per_h_device_clock"] = used / (g.ts_s.agg(lambda s: s.iloc[-1] - s.iloc[0]) / 3600)
    per["drain_pct_per_h"] = used / ((g.size() - 1) * INTERVAL_S / 3600)

    def residuals(col):
        fit = np.polyfit(per.duty, per[col], 1)
        r = per[col] - np.polyval(fit, per.duty)
        return r.abs().max().round(4), int(r.abs().idxmax())

    return per, {
        "rows_with_soc_increase": int((d > 0).sum()),
        "max_single_step_drop": round(float(-d.min()), 3),
        "soc_end_range": [float(per.soc_end.min()), float(per.soc_end.max())],
        "drain_pct_per_h_range": [round(float(per.drain_pct_per_h.min()), 3), round(float(per.drain_pct_per_h.max()), 3)],
        "corr_drain_vs_compressor_duty": round(float(per.drain_pct_per_h.corr(per.duty)), 3),
        "corr_drain_vs_duty_using_device_clock": round(float(per.drain_pct_per_h_device_clock.corr(per.duty)), 3),
        "max_fit_residual_device_clock": dict(zip(("pct_per_h", "cart_id"), residuals("drain_pct_per_h_device_clock"))),
        "max_fit_residual_sample_count": dict(zip(("pct_per_h", "cart_id"), residuals("drain_pct_per_h"))),
    }


def footer(fig):
    fig.text(0.995, 0.005, "S = 7402", ha="right", va="bottom", color=MUTED, fontsize=7)


def shade_compressor(ax, c, hours):
    for s, e in runs(c.compressor.eq(1).to_numpy()):
        ax.axvspan(hours.iloc[s], hours.iloc[e], color=AQUA, alpha=0.12, lw=0)


def spec_lines(ax):
    for y in (SPEC_LO, SPEC_HI):
        ax.axhline(y, color=RED, ls="--", lw=1)


def plot_fleet(df, sensor_faults, window_end):
    fig, ax = plt.subplots(figsize=(9, 3.6))
    keep = ~df.cart_id.isin(sensor_faults) & (df.ts_s <= window_end)
    q = df[keep].groupby("ts_s").cabin_temp.quantile([0.05, 0.5, 0.95]).unstack()
    h = q.index / 3600
    ax.fill_between(h, q[0.05], q[0.95], color=BLUE, alpha=0.18, lw=0, label="Fleet p5–p95")
    ax.plot(h, q[0.5], color=BLUE, label="Fleet median")
    for i, cid in enumerate(sensor_faults):
        c = df[df.cart_id == cid]
        ax.plot(c.ts_s / 3600, c.cabin_temp, color=ORANGE, lw=1, label=f"Cart {cid}" if i == 0 else None)
    spec_lines(ax)
    ax.text(0.1, SPEC_HI + 0.6, "8 °C limit", color=RED, fontsize=8)
    ax.text(0.1, SPEC_LO - 1.8, "2 °C limit", color=RED, fontsize=8)
    ax.set(xlabel="Hours since start", ylabel="Cabin temperature (°C)",
           title=f"Cabin temperature: fleet band vs carts with out-of-range readings")
    ax.legend(loc="upper right", frameon=False)
    footer(fig); fig.tight_layout(); fig.savefig(OUT / "01_fleet_temperature.png", dpi=150); plt.close(fig)


def plot_episode(df, ep):
    c = df[df.cart_id == ep["cart_id"]].reset_index(drop=True)
    w = c[c.ts_s.between(ep["start_ts"] - 3600, ep["end_ts"] + 3600)].reset_index(drop=True)
    h = w.ts_s / 3600
    fig, ax = plt.subplots(figsize=(9, 3.4))
    shade_compressor(ax, w, h)
    ax.plot(h, w.cabin_temp, color=BLUE)
    spec_lines(ax)
    ax.set(xlabel="Hours since start", ylabel="Cabin temperature (°C)",
           title=f"Cart {ep['cart_id']}: {ep['entry_step_c']:+.1f} °C step in 10 s, held {ep['duration_min']:.0f} min, "
                 f"door closed (green = compressor on)")
    footer(fig); fig.tight_layout(); fig.savefig(OUT / f"02_cart{ep['cart_id']}_step_fault.png", dpi=150); plt.close(fig)


def plot_flatlines(df, flats, reference):
    ids = sorted({f["cart_id"] for f in flats})
    fig, axes = plt.subplots(len(ids) + 1, 1, figsize=(9, 1.9 * (len(ids) + 1)), sharex=True)
    for ax, cid in zip(axes, ids + [reference]):
        c = df[df.cart_id == cid].reset_index(drop=True)
        shade_compressor(ax, c, c.ts_s / 3600)
        ax.plot(c.ts_s / 3600, c.cabin_temp, color=BLUE if cid != reference else MUTED)
        ax.set_ylabel(f"Cart {cid}\n(°C)")
        ax.set_ylim(3, 7)
    axes[0].set_title("Temperature flatlines while the compressor keeps cycling (green = compressor on); last panel is a normal cart")
    axes[-1].set_xlabel("Hours since start")
    footer(fig); fig.tight_layout(); fig.savefig(OUT / "03_flatline_sensors.png", dpi=150); plt.close(fig)


def plot_clock(df, gaps):
    for g in gaps:
        c = df[df.cart_id == g["cart_id"]].reset_index(drop=True)
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(9, 3.2))
        a1.plot(c.index, c.ts_s / 3600, color=BLUE)
        a1.plot(c.index, c.index * INTERVAL_S / 3600, color=MUTED, ls=":", label="Ideal 10 s clock")
        a1.set(xlabel="Sample number", ylabel="Device timestamp (h)", title=f"Cart {g['cart_id']}: timestamp vs sample count")
        a1.legend(frameon=False)
        i = c.index[c.ts_s == g["ts_after"]][0]
        w = c.loc[i - 60:i + 60]
        a2.plot(w.index - i, w.cabin_temp, color=BLUE, marker="o", ms=2)
        a2.axvline(-0.5, color=ORANGE, ls="--", lw=1)
        a2.set(xlabel="Samples relative to jump", ylabel="Cabin temperature (°C)",
               title=f"+{g['gap_s']} s jump; temperature continuous")
        footer(fig); fig.tight_layout(); fig.savefig(OUT / f"04_cart{g['cart_id']}_clock_jump.png", dpi=150); plt.close(fig)


def plot_thermostat(df, therm, reference):
    picks = [(reference, "Typical")] + [(c, "Short-cycling") for c in therm["short_cycling_carts"]][:1] \
        + [(c, "Shifted band") for c in therm["shifted_band_carts"]][:1]
    fig, axes = plt.subplots(len(picks), 1, figsize=(9, 2.1 * len(picks)), sharex=True)
    for ax, (cid, label) in zip(np.atleast_1d(axes), picks):
        c = df[df.cart_id == cid].reset_index(drop=True)
        shade_compressor(ax, c, c.ts_s / 3600)
        ax.plot(c.ts_s / 3600, c.cabin_temp, color=BLUE)
        spec_lines(ax)
        ax.set_ylim(1, 9)
        ax.set_ylabel(f"Cart {cid}\n{label}\n(°C)")
    np.atleast_1d(axes)[0].set_title("Thermostat behaviour (green = compressor on, red = 2/8 °C limits)")
    np.atleast_1d(axes)[-1].set_xlabel("Hours since start")
    footer(fig); fig.tight_layout(); fig.savefig(OUT / "05_thermostat_behaviour.png", dpi=150); plt.close(fig)


def plot_soc(per):
    fig, ax = plt.subplots(figsize=(5.5, 3.6))
    ax.scatter(per.duty * 100, per.drain_pct_per_h, s=28, color=BLUE, edgecolor="#fcfcfb", lw=1)
    ax.set(xlabel="Compressor duty (%)", ylabel="SOC drain (% per hour)", title="Battery drain vs compressor duty, per cart")
    footer(fig); fig.tight_layout(); fig.savefig(OUT / "06_soc_vs_duty.png", dpi=150); plt.close(fig)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    digest = sha256(RAW)
    if digest != RAW_SHA256:
        raise SystemExit(f"raw dataset hash mismatch: {digest}")

    raw, num = load()
    values = check_values(raw, num)
    dups = check_duplicates(num)
    ordering = check_ordering(num)

    df = num.drop_duplicates(["cart_id", "ts_s"]).sort_values(["cart_id", "ts_s"]).reset_index(drop=True)
    cart_ids = sorted(df.cart_id.unique())
    expected = int(df.groupby("cart_id").size().mode()[0])

    temp = check_temperature(df)
    sensor_fault = pd.Series(False, index=df.index)
    for ep in temp["excursion_episodes"]:
        if ep["classification"] == "sensor_fault_suspected":
            sensor_fault |= (df.cart_id == ep["cart_id"]) & df.ts_s.between(ep["start_ts"], ep["end_ts"])
    for f in temp["flatlines"]:
        sensor_fault |= (df.cart_id == f["cart_id"]) & df.ts_s.between(f["start_ts"], f["end_ts"])

    rates = temp_rates(df, sensor_fault)
    intervals = check_intervals(df, rates, expected)
    therm_table, therm = check_thermostat(df, sensor_fault)
    door = check_door(df, rates)
    soc_table, soc = check_soc(df)

    affected = {e["cart_id"] for e in temp["excursion_episodes"]} | {f["cart_id"] for f in temp["flatlines"]} \
        | set(therm["short_cycling_carts"]) | set(therm["shifted_band_carts"]) | {g["cart_id"] for g in intervals["irregular_intervals"]}
    reference = next(c for c in cart_ids if c not in affected and c not in {e["cart_id"] for e in door["multi_sample_events"]})

    summary = {
        "S": 7402, "dataset": str(RAW.relative_to(ROOT)), "sha256": digest,
        "rows": len(num), "carts": len(cart_ids), "unique_cart_ts": len(df),
        "time_window_s": [int(df.ts_s.min()), int(df.ts_s.max())],
        "values": values, "duplicates": dups, "ordering": ordering, "intervals": intervals,
        "temperature": temp, "thermostat": therm, "door": door, "soc": soc,
        "temp_rate_c_per_10s_fleet_median": {"compressor_off": round(float(rates[0].median()), 4),
                                             "compressor_on": round(float(rates[1].median()), 4)},
        "reference_cart_for_plots": int(reference),
    }
    (OUT / "summary.json").write_text(json.dumps(summary, indent=2, default=float) + "\n")

    table = df.groupby("cart_id").agg(samples=("ts_s", "size"), ts_last=("ts_s", "max"),
                                      temp_mean=("cabin_temp", "mean"), temp_std=("cabin_temp", "std"),
                                      temp_min=("cabin_temp", "min"), temp_max=("cabin_temp", "max"),
                                      door_open_samples=("door", "sum"))
    table = table.join(num[num.duplicated(["cart_id", "ts_s"])].groupby("cart_id").size().rename("duplicate_rows")) \
        .join(therm_table).join(soc_table[["soc_end", "duty", "drain_pct_per_h"]]).fillna({"duplicate_rows": 0})
    with open(OUT / "cart_summary.csv", "w") as f:
        f.write("# S = 7402\n")
        table.round(4).to_csv(f)

    plot_fleet(df, sorted({e["cart_id"] for e in temp["excursion_episodes"]}), (expected - 1) * INTERVAL_S)
    for ep in temp["excursion_episodes"]:
        if ep["classification"] == "sensor_fault_suspected":
            plot_episode(df, ep)
    if temp["flatlines"]:
        plot_flatlines(df, temp["flatlines"], reference)
    plot_clock(df, intervals["irregular_intervals"])
    plot_thermostat(df, therm, reference)
    plot_soc(soc_table)

    print(json.dumps({k: summary[k] for k in ("rows", "carts", "unique_cart_ts", "time_window_s")}))
    print(f"wrote {OUT.relative_to(ROOT)}/")


if __name__ == "__main__":
    main()
