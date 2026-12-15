"""Generate synthetic ReplaySource and DemoStrategy inputs for local CI."""

import argparse
import csv
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import re
import time


EQUITIES = (
    "QQQ.XNAS", "SPY.ARCA", "AAPL.XNAS", "MSFT.XNAS", "NVDA.XNAS",
    "AMZN.XNAS", "GOOGL.XNAS", "META.XNAS", "TSLA.XNAS",
)
BAR_SPEC = "1-MINUTE-LAST"
INTERVAL_MS = 15_000
CANDLE_COUNT = 3
CANDLE_FIELDS = ("open", "high", "low", "close", "volume")
DEMO_EXAMPLE = Path("finance/vendor/nautilus_trader/examples/backtest") / (
    "example_01_load_bars_from_custom_csv/6EH4.XCME_1min_bars.csv"
)


def fixture_candles():
    # Three deterministic bars, shared by all nine instruments. Price offsets
    # are integers in billionths of a unit, starting at 100.123456789.
    for step in range(CANDLE_COUNT):
        price = 123_456_789 + step * 20
        yield (f"100.{price:09d}", f"100.{price + 11:09d}",
               f"100.{price - 7:09d}", f"100.{price + 5:09d}", 100 + step)


def write_replay_fixture(directory):
    directory = directory.resolve(strict=True)
    candles = directory / "replay-nine.csv"
    config = directory / "replay-nine.yaml"
    with candles.open("x", newline="", encoding="utf-8") as file:
        rows = csv.writer(file)
        rows.writerow(CANDLE_FIELDS)
        rows.writerows(fixture_candles())
    # JSON is valid YAML and keeps the absolute path escaped for the collector.
    with config.open("x", encoding="utf-8") as file:
        json.dump({
            "bind": "127.0.0.1:0",
            "source": "replay",
            "instruments": EQUITIES,
            "bar_spec": BAR_SPEC,
            "max_age_seconds": 120,
            "flush_ms": 750,
            "shutdown_seconds": 20,
            "history_chunk_seconds": 3600,
            "catalog": "catalog",
            "replay": {"fixture": str(candles), "interval_ms": INTERVAL_MS},
        }, file, indent=2)
        file.write("\n")
    return config


def prepare_demo_backtest(root, runner_temp):
    """Write a new synthetic CSV beside the CI state and return its overlay target."""
    root = root.resolve(strict=True)
    if root != runner_temp.resolve(strict=True) / "box/fertile":
        raise ValueError("DemoStrategy fixture requires the disposable integration root")
    current = root / "current"
    release = current.resolve(strict=True)
    if (not current.is_symlink() or release.parent != root / "releases"
            or not re.fullmatch(r"[0-9a-f]{40}", release.name)):
        raise ValueError("DemoStrategy fixture requires the CI candidate release")
    target = release / DEMO_EXAMPLE
    if target.resolve(strict=True) != target or not target.is_file():
        raise ValueError("DemoStrategy overlay target must be a regular file in the CI release")
    directory = root / "run"
    if directory.resolve(strict=True) != directory or not directory.is_dir():
        raise ValueError("DemoStrategy fixture requires the CI runtime directory")

    # Fixed one-minute bars around the existing 23:02–23:06 smoke interval.
    start = datetime(2024, 1, 1, 23)
    tick = Decimal("0.00005")
    with (directory / "demo-backtest.csv").open("x", newline="", encoding="utf-8") as file:
        rows = csv.writer(file, delimiter=";")
        rows.writerow(("timestamp_utc", *CANDLE_FIELDS))
        for minute in range(9):
            stamp = start + timedelta(minutes=minute)
            price = Decimal("1.10000") + minute * tick
            rows.writerow((stamp.isoformat(sep=" "), price, price + tick, price - tick, price, 100 + minute))
    return target


def check_persisted_bars(bars, origin):
    interval_ns = INTERVAL_MS * 1_000_000
    expected = {
        (f"{instrument}-{BAR_SPEC}-EXTERNAL", origin + slot * interval_ns):
        tuple(map(Decimal, candle))
        for slot, candle in enumerate(fixture_candles())
        for instrument in EQUITIES
    }
    for bar in bars:
        key = (str(bar.bar_type), bar.ts_event)
        if key not in expected:
            raise ValueError(f"unexpected or duplicate replay bar for {key[0]} at {key[1]}")
        for field, value in zip(CANDLE_FIELDS, expected.pop(key), strict=True):
            if getattr(bar, field).as_decimal() != value:
                raise ValueError(f"wrong replay {field} for {key[0]} at {key[1]}")
    if expected:
        raise ValueError(f"missing {len(expected)} persisted replay bars")


def check_replay_shutdown(status, watermarks, bars, origin):
    pending = status.get("buffered")
    if (status.get("source") != "replay" or status.get("state") != "stopped"
            or type(pending) is not int or pending != 0):
        raise ValueError("replay collector did not confirm a drained shutdown")
    if set(watermarks) != set(EQUITIES) or any(type(t) is not int for t in watermarks.values()):
        raise ValueError("expected exact watermarks for all replay instruments")
    # The first three candles are checked while live. After the writer exits
    # every slot through the final acknowledged batch must exist exactly once.
    step = INTERVAL_MS * 1_000_000
    next_ts = {f"{instrument}-{BAR_SPEC}-EXTERNAL": origin for instrument in EQUITIES}
    for bar in sorted(bars, key=lambda row: row.ts_event):
        name = str(bar.bar_type)
        if name not in next_ts or bar.ts_event != next_ts[name]:
            raise ValueError(f"unexpected, missing or duplicate replay bar for {name}")
        next_ts[name] += step
    for instrument, mark in watermarks.items():
        name = f"{instrument}-{BAR_SPEC}-EXTERNAL"
        if mark < origin + (CANDLE_COUNT - 1) * step or next_ts[name] != mark + step:
            raise ValueError(f"catalog and final watermark disagree for {instrument}")


def verify_replay_catalog(data_root, *, stopped=False):
    from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

    data_root = data_root.resolve(strict=True)
    catalog = data_root / "catalog"
    provenance = json.loads((catalog / ".finance-collector/source.json").read_text(encoding="utf-8"))
    if (provenance["source"], provenance["spec"]) != ("replay", BAR_SPEC):
        raise ValueError("expected an isolated replay catalog")
    state = data_root / "finance-state/collector"
    origin = json.loads((state / "replay-origin.json").read_text(encoding="utf-8"))
    bar_types = [f"{instrument}-{BAR_SPEC}-EXTERNAL" for instrument in EQUITIES]
    if stopped:
        status = json.loads((state / "status.json").read_text(encoding="utf-8"))
        durable = json.loads((state / "watermarks.json").read_text(encoding="utf-8"))
        bars = ParquetDataCatalog(catalog).bars(bar_types=bar_types)
        check_replay_shutdown(status, durable, bars, origin)
        return len(bars)
    last = origin + (CANDLE_COUNT - 1) * INTERVAL_MS * 1_000_000
    deadline = time.monotonic() + 45
    while True:
        durable = json.loads((state / "watermarks.json").read_text(encoding="utf-8"))
        if all(durable.get(instrument, 0) >= last for instrument in EQUITIES):
            break
        if time.monotonic() >= deadline:
            raise ValueError("replay did not commit three bars for all nine equities before the deadline")
        time.sleep(0.2)
    bars = ParquetDataCatalog(catalog).bars(bar_types=bar_types, start=origin, end=last)
    check_persisted_bars(bars, origin)
    return len(bars)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="existing disposable fixture directory or replay data root")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-catalog", action="store_true", help="read persisted bars from the replay data root")
    mode.add_argument("--verify-stopped", action="store_true", help="check the final supervised replay batch")
    mode.add_argument("--prepare-demo-backtest", type=Path, metavar="RUNNER_TEMP",
                      help="write the DemoStrategy fixture in the disposable integration root")
    args = parser.parse_args()
    if args.verify_catalog:
        print(f"Verified exact prices and volume for {verify_replay_catalog(args.directory)} persisted replay bars")
    elif args.verify_stopped:
        count = verify_replay_catalog(args.directory, stopped=True)
        print(f"Verified drained replay shutdown and {count} contiguous bars through the final watermarks")
    elif args.prepare_demo_backtest:
        print(prepare_demo_backtest(args.directory, args.prepare_demo_backtest))
    else:
        print(write_replay_fixture(args.directory))
