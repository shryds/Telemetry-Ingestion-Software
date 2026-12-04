# S = 7402
"""Cart gateway simulator.

    python -m simulator.gateway --cart-id cart-030 --db /tmp/cart-030.sqlite --source dataset --dataset-cart 30

--speed 1 samples every 10 s of wall time; --speed 0 runs as fast as possible (accelerated
simulation). All scheduling uses simulation time, so retries, backoff and pacing behave the same.
"""
import argparse
import json
import logging
import signal
import sys
import time
from pathlib import Path

from .outbox import Outbox
from .sources import INTERVAL_S, DatasetSource, SyntheticSource
from .uplink import Link, Uploader

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "dataset" / "telemetry_7402.csv"


def build_source(args, outbox: Outbox):
    # The replay's time base is fixed on first start and kept in the outbox, so a restarted
    # gateway produces the same timestamps for the same samples.
    base_ms = outbox.get_meta("source_base_ms")
    if base_ms is None:
        # Dataset replay ends 13 h of samples ago at most, so no replayed timestamp is in the future.
        default = int(time.time() * 1000) - (13 * 3600 * 1000 if args.source == "dataset" else 0)
        base_ms = str(args.base_ms if args.base_ms is not None else default)
        outbox.set_meta("source_base_ms", base_ms)
    if args.source == "dataset":
        return DatasetSource(args.dataset, args.dataset_cart, int(base_ms))
    faults = {k: v for k, v in (("step", args.fault_step), ("stuck_at", args.fault_stuck_at),
                                ("clock_jump", args.fault_clock_jump)) if v is not None}
    return SyntheticSource(args.seed, int(base_ms), schema_version=args.schema_version, **faults)


def run(args) -> dict:
    outbox = Outbox(args.db, capacity=args.capacity)
    source = build_source(args, outbox)
    link = Link(up=not args.offline)
    uploader = Uploader(outbox, args.cart_id, args.url, link=link, batch_size=args.batch_size,
                        upload_interval_s=args.upload_interval_s, drop_ack_prob=args.drop_ack_prob)
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))

    start_pos = int(outbox.get_meta("source_next"))
    produced, now = 0, 0.0
    # sent_at lets the server estimate clock offset. In accelerated runs the device "clock" is
    # simulated and an offset would be meaningless, so it is only sent in real time.
    real_time = args.speed == 1
    log = logging.getLogger("gateway")
    log.info("start cart=%s stream=%s boot=%d resume_pos=%d pending=%d",
             args.cart_id, outbox.stream_id, outbox.boot, start_pos, outbox.depth())

    for pos, event in source.samples(start_pos):
        if stop["flag"] or (args.max_samples is not None and produced >= args.max_samples):
            break
        outbox.append(event, source_next=pos + 1)
        produced += 1
        uploader.maybe_upload(now, device_now_ms=int(time.time() * 1000) if real_time else None)
        now += INTERVAL_S
        if args.speed > 0:
            time.sleep(INTERVAL_S / args.speed)

    # Keep uploading after sampling stops, still on simulated time, until the backlog is gone.
    deadline = now + args.drain_timeout_s
    while args.until_drained and not stop["flag"] and outbox.depth() > 0 and now < deadline:
        uploader.maybe_upload(now)
        now = max(now + 1, uploader.next_attempt_at)

    result = {"cart_id": args.cart_id, "produced": produced, "sim_seconds": now,
              "uploader": uploader.counters, "outbox": outbox.stats()}
    outbox.close()
    return result


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cart-id", required=True)
    p.add_argument("--db", required=True, help="SQLite outbox path; reuse it to resume after a restart")
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--source", choices=("dataset", "synthetic"), default="dataset")
    p.add_argument("--dataset", default=str(DEFAULT_DATASET))
    p.add_argument("--dataset-cart", type=int, default=1)
    p.add_argument("--seed", type=int, default=7402)
    p.add_argument("--schema-version", type=int, choices=(2, 3), default=2, help="synthetic source only")
    p.add_argument("--base-ms", type=int, help="device time of sample 0 (epoch ms); default now (dataset: now - 13 h)")
    p.add_argument("--fault-step", type=lambda s: tuple(float(x) if "." in x else int(x) for x in s.split(",")),
                   help="pos,samples,delta_c")
    p.add_argument("--fault-stuck-at", type=int)
    p.add_argument("--fault-clock-jump", type=lambda s: tuple(int(x) for x in s.split(",")), help="pos,seconds")
    p.add_argument("--speed", type=float, default=0, help="1 = real time, 0 = as fast as possible")
    p.add_argument("--max-samples", type=int)
    p.add_argument("--offline", action="store_true", help="start with the cellular link down")
    p.add_argument("--until-drained", action="store_true")
    p.add_argument("--drain-timeout-s", type=float, default=3600, help="simulated seconds")
    p.add_argument("--batch-size", type=int, default=500)
    p.add_argument("--upload-interval-s", type=float, default=60, help="simulated seconds between normal uploads")
    p.add_argument("--capacity", type=int, default=8_640)
    p.add_argument("--drop-ack-prob", type=float, default=0.0, help="simulate lost acknowledgements")
    p.add_argument("--log-level", default="WARNING")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    print(json.dumps(run(args)))


if __name__ == "__main__":
    main()
