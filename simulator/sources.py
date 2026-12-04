# S = 7402
"""Telemetry sources. Each yields (position, event) and can resume from a position after a restart."""
import csv
import random
from collections.abc import Iterator
from pathlib import Path

INTERVAL_S = 10


class DatasetSource:
    """Replays one cart of the supplied CSV as schema v1 events.

    Only the six recorded signals are sent; nothing is invented. Rows identical to the row before
    them are retransmissions in the original data (docs/dataset_findings.md, D1) and are replayed
    once. Faults that are real readings, such as cart 30's step and cart 36's clock jump, are kept.
    """

    def __init__(self, path: str | Path, dataset_cart: int, base_ms: int):
        self.base_ms = base_ms
        self.rows, self.skipped_duplicates = [], 0
        previous = None
        with open(path, newline="") as f:
            for row in csv.DictReader(f):
                if int(row["cart_id"]) != dataset_cart:
                    continue
                if row == previous:
                    self.skipped_duplicates += 1
                    continue
                self.rows.append(row)
                previous = row
        if not self.rows:
            raise ValueError(f"cart {dataset_cart} not found in {path}")

    def __len__(self) -> int:
        return len(self.rows)

    def event(self, pos: int) -> dict:
        row = self.rows[pos]
        return {"schema_version": 1, "ts": self.base_ms + int(row["ts_s"]) * 1000,
                "cabin_temp_c": float(row["cabin_temp"]), "door_open": row["door"] == "1",
                "compressor_on": row["compressor"] == "1", "soc_pct": float(row["soc_pct"])}

    def samples(self, start: int = 0) -> Iterator[tuple[int, dict]]:
        for pos in range(start, len(self.rows)):
            yield pos, self.event(pos)


class SyntheticSource:
    """Schema v2 (default) or v3 events from a simple thermostat model, deterministic for a given seed.

    Rates come from the supplied dataset (fleet median per 10 s): +0.0037 °C compressor off,
    -0.0067 °C on, about +0.0067 °C with the door open. Optional injected faults:
      step=(pos, samples, delta_c)   sensor reads delta_c too high for `samples` samples
      stuck_at=pos                   sensor repeats one value from pos onwards
      clock_jump=(pos, seconds)      device clock jumps forward at pos
    v3 values are synthetic: compressor and fan states use 0 and 1 only, sensor 2 reads the true
    model temperature + 0.3 °C (injected faults affect sensor 1), and the pack voltage is scaled
    to fit the CAN range (0-25.5 V).
    """

    def __init__(self, seed: int, start_ms: int, cart_index: int = 0, limit: int | None = None,
                 schema_version: int = 2, **faults):
        self.seed, self.start_ms, self.limit, self.faults = seed, start_ms, limit, faults
        self.schema_version = schema_version
        self.lat, self.lon = 12.9716 + cart_index * 0.003, 77.5946 + cart_index * 0.003

    def samples(self, start: int = 0) -> Iterator[tuple[int, dict]]:
        # Regenerate from 0 and skip: the model is cheap and this keeps resume exactly deterministic.
        rng = random.Random(self.seed)
        temp, compressor, door_left, soc, clock_offset_ms, stuck_value = 5.0, False, 0, 100.0, 0, None
        step = self.faults.get("step")
        pos = 0
        while self.limit is None or pos < self.limit:
            if door_left == 0 and rng.random() < 1 / 1500:
                door_left = rng.randint(1, 150)
            door = door_left > 0
            door_left = max(0, door_left - 1)
            if temp >= 6.5:
                compressor = True
            elif temp <= 3.5:
                compressor = False
            temp += (-0.0067 if compressor else 0.0037) + (0.003 if door else 0) + rng.gauss(0, 0.05) * 0.2
            soc = max(0.0, soc - (0.0017 if compressor else 0.0001))

            if self.faults.get("clock_jump") and pos == self.faults["clock_jump"][0]:
                clock_offset_ms += self.faults["clock_jump"][1] * 1000
            reading = round(temp, 2)
            if step and step[0] <= pos < step[0] + step[1]:
                reading = round(temp + step[2], 2)
            if self.faults.get("stuck_at") is not None and pos >= self.faults["stuck_at"]:
                stuck_value = reading if stuck_value is None else stuck_value
                reading = stuck_value
            # Drawn for every position, emitted or not, so resuming at `start` gives identical values.
            ambient, rssi = round(32 + rng.gauss(0, 0.5), 1), max(-150, min(0, int(-85 + rng.gauss(0, 6))))

            if pos >= start and self.schema_version == 3:
                yield pos, {
                    "schema_version": 3, "ts": self.start_ms + pos * INTERVAL_S * 1000 + clock_offset_ms,
                    "cabin_temp_1_c": reading, "cabin_temp_2_c": round(temp + 0.3, 1), "door_open": door,
                    "compressor_state": int(compressor), "fan_state": int(compressor), "soc_pct": round(soc * 2) / 2,
                    "battery_v": round(21 + soc * 0.04, 1), "battery_a": round(-12.0 if compressor else -1.5, 1),
                    "fault_bits": 0, "gps_speed_kmh": 0.0 if door else 18.5,
                    "lat": round(self.lat + pos * 2e-6, 6), "lon": round(self.lon + pos * 2e-6, 6), "rssi_dbm": rssi,
                }
            elif pos >= start:
                yield pos, {
                    "schema_version": 2, "ts": self.start_ms + pos * INTERVAL_S * 1000 + clock_offset_ms,
                    "cabin_temp_c": reading, "door_open": door, "compressor_on": compressor,
                    "soc_pct": round(soc, 2), "ambient_temp_c": ambient, "battery_v": round(44 + soc * 0.08, 2),
                    "lat": round(self.lat + pos * 2e-6, 6), "lon": round(self.lon + pos * 2e-6, 6), "rssi_dbm": rssi,
                }
            pos += 1
