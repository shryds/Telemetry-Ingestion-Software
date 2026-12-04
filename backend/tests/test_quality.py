# S = 7402
from datetime import datetime, timedelta, timezone

from app.quality import Reading, delivery_verdict, excursions, excursions_in_window, flatlines

T0 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)


def series(temps, flags=None):
    flags = flags or {}
    return [Reading(T0 + timedelta(seconds=10 * i), t, flags.get(i, [])) for i, t in enumerate(temps)]


def test_credible_excursion_with_duration_and_extremes():
    eps = excursions(series([7.9, 8.2, 8.6, 8.1, 7.8]), 2, 8)
    assert len(eps) == 1
    e = eps[0]
    assert (e["kind"], e["samples"], e["duration_s"], e["min_c"], e["max_c"], e["classification"]) == \
        ("above", 3, 30, 8.1, 8.6, "credible")


def test_excursion_entered_by_suspect_step_is_suspect():
    # Cart 30: 3.64 -> 38.51 in one sample; the entry reading carries suspect_step.
    eps = excursions(series([3.64, 38.51, 38.6, 5.2], {1: ["suspect_step"], 3: ["suspect_step"]}), 2, 8)
    assert eps[0]["classification"] == "suspect"


def test_excursion_left_by_suspect_step_is_suspect():
    # Entry step not seen (e.g. it happened before the queried window) but the exit was flagged.
    eps = excursions(series([38.51, 38.6, 5.2], {2: ["suspect_step"]}), 2, 8)
    assert eps[0]["classification"] == "suspect"


def test_missing_reading_and_direction_change_split_episodes():
    eps = excursions(series([9, 9, None, 9, 1.5, 1.2, 5]), 2, 8)
    assert [(e["kind"], e["samples"]) for e in eps] == [("above", 2), ("above", 1), ("below", 2)]


def test_open_episode_at_end_of_data():
    eps = excursions(series([5, 9, 9.5]), 2, 8)
    assert eps[0]["samples"] == 2 and eps[0]["end"] == T0 + timedelta(seconds=20)


def test_flatline_threshold():
    assert flatlines(series([5.0] * 29 + [5.1])) == []
    runs = flatlines(series([4.9] + [5.0] * 30 + [5.1]))
    assert [(r["samples"], r["value_c"]) for r in runs] == [(30, 5.0)]


def test_flatline_broken_by_missing_reading():
    assert flatlines(series([5.0] * 20 + [None] + [5.0] * 20)) == []


def _verdict(temps, flags=None):
    r = series(temps, flags)
    return delivery_verdict(r, T0, T0 + timedelta(seconds=10 * len(temps)), 2, 8)


def test_verdict_in_range():
    v = _verdict([4.0 + (i % 5) * 0.1 for i in range(60)])
    assert v["verdict"] == "readings_in_range" and v["coverage"] == 1.0 and v["reasons"] == []


def test_verdict_excursion_takes_priority():
    v = _verdict([5] * 20 + [9] * 5 + [5] * 5 + [5.0] * 30)
    assert v["verdict"] == "excursion"
    assert v["seconds_out_of_range"] == 50
    assert any("stuck" in r for r in v["reasons"]), "other problems are still reported"


def test_verdict_suspect_only_is_quality_suspect_not_excursion():
    v = _verdict([4.1, 4.2, 38.5, 38.6, 4.3, 4.4], {2: ["suspect_step"], 4: ["suspect_step"]})
    assert v["verdict"] == "quality_suspect" and v["seconds_out_of_range"] == 0


def test_verdict_low_coverage_and_stuck_sensor():
    r = series([4.0 + i * 0.01 for i in range(10)])
    v = delivery_verdict(r, T0, T0 + timedelta(seconds=200), 2, 8)
    assert v["verdict"] == "insufficient_data" and v["coverage"] == 0.5
    assert _verdict([5.0] * 40)["verdict"] == "quality_suspect"


def test_one_long_gap_is_insufficient_even_with_high_coverage():
    # 10 h delivery, 92 % coverage, but one 48-minute hole: an excursion could hide in it.
    temps = [4.0 + (i % 5) * 0.1 for i in range(3600)]
    r = [x for i, x in enumerate(series(temps)) if not 1000 <= i < 1288]
    v = delivery_verdict(r, T0, T0 + timedelta(seconds=36_000), 2, 8)
    assert v["coverage"] > 0.9 and v["max_gap_s"] == 2890
    assert v["verdict"] == "insufficient_data" and any("gap" in x for x in v["reasons"])


def test_gap_at_the_end_of_the_window_counts():
    r = series([4.0 + (i % 5) * 0.1 for i in range(60)])
    v = delivery_verdict(r, T0, T0 + timedelta(seconds=10 * 60 + 400), 2, 8)
    assert v["verdict"] == "insufficient_data" and v["max_gap_s"] == 410


def test_unreliable_timestamps_are_quality_suspect():
    v = _verdict([4.0 + (i % 5) * 0.1 for i in range(60)], {30: ["clock_ahead"]})
    assert v["verdict"] == "quality_suspect" and any("timestamps" in x for x in v["reasons"])


def test_verdict_no_data():
    assert delivery_verdict([], T0, T0 + timedelta(hours=1), 2, 8)["verdict"] == "no_data"


def test_window_inside_a_sensor_fault_is_still_suspect():
    # Regression from the real dataset: delivery SYN-030-2 lay entirely inside cart 30's 3 h step
    # fault and was reported as a credible 90 min excursion.
    temps = [4.0] * 10 + [38.5] * 100 + [4.1] * 10
    ctx = series(temps, {10: ["suspect_step"], 110: ["suspect_step"]})
    start, end = T0 + timedelta(seconds=400), T0 + timedelta(seconds=900)
    eps = excursions_in_window(ctx, start, end, 2, 8)
    assert [(e["classification"], e["samples"], e["duration_s"]) for e in eps] == [("suspect", 50, 500)]
    v = delivery_verdict(ctx, start, end, 2, 8)
    assert v["verdict"] == "quality_suspect" and v["samples"] == 50 and v["seconds_out_of_range"] == 0


def test_window_clips_credible_excursion_to_its_bounds():
    ctx = series([5] * 10 + [9] * 20 + [5] * 10)
    eps = excursions_in_window(ctx, T0 + timedelta(seconds=200), T0 + timedelta(seconds=400), 2, 8)
    assert [(e["classification"], e["samples"]) for e in eps] == [("credible", 10)]
    assert eps[0]["start"] == T0 + timedelta(seconds=200)
