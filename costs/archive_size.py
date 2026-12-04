# S = 7402
"""Measure the S3 archive cost per record: telemetry written as zstd Parquet, one file per day.

    .venv/bin/python -m costs.archive_size

v1: the real dataset (40 carts, deduplicated as the gateway sends it).
v2: synthetic production records for the same 40 carts and duration (simulator.sources).
Rows are sorted by cart then time, as the nightly export would write them.
"""
import io
import json
import random
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from simulator.gateway import DEFAULT_DATASET
from simulator.sources import DatasetSource, SyntheticSource

OUT = Path(__file__).resolve().parents[1] / "docs" / "measurements" / "archive_size.json"
BASE_MS = 1_764_900_000_000


def rows(version: int) -> list[dict]:
    # received_at is the batch's upload time (60 s cadence, own phase per cart) plus network and
    # server jitter in microseconds: realistic entropy, not a constant offset from device time.
    rng = random.Random(version)
    out = []
    for cart in range(1, 41):
        phase = rng.randrange(60_000)
        src = DatasetSource(DEFAULT_DATASET, cart, BASE_MS) if version == 1 else \
            SyntheticSource(7402 + cart, BASE_MS, cart_index=cart, limit=4320)
        for seq, (_, e) in enumerate(src.samples(), 1):
            out.append({"cart_id": f"cart-{cart:03d}", "stream_id": f"00000000-0000-0000-0000-{cart:012d}",
                        "seq": seq, "boot": 1, "flags": [],
                        "received_us": ((e["ts"] - phase) // 60_000 + 1) * 60_000_000 + phase * 1000
                        + rng.randrange(200_000, 3_000_000)} | e)
    return out


def parquet_bytes(records: list[dict], compression: str) -> int:
    table = pa.Table.from_pylist(records)
    buf = io.BytesIO()
    pq.write_table(table, buf, compression=compression)
    return buf.tell()


def main():
    result = {"S": 7402}
    for version in (1, 2):
        recs = rows(version)
        json_bytes = sum(len(json.dumps(r, separators=(",", ":"))) for r in recs)
        result[f"v{version}"] = {"records": len(recs), "json_bytes_per_record": round(json_bytes / len(recs), 1)} | {
            f"parquet_{c}_bytes_per_record": round(parquet_bytes(recs, c) / len(recs), 2) for c in ("snappy", "zstd")}
    OUT.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
