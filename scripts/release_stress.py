"""Paced Nautilus quote replay. Only the backtest engine sees accelerated time."""

from contextlib import contextmanager
import hashlib
from importlib import import_module
import json
from pathlib import Path
import select
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from release_identity import fingerprint, require

SECONDS = 4 * 3600
SPEEDUP = 60
BATCH_MS = 60_000 // SPEEDUP
# Launch near the start of each second. A late batch cannot borrow the next window.
LAUNCH_MS = 100
EVENTS = SECONDS * SPEEDUP
NANO = 10**9
EPOCH = 1_638_370_800_000_000_000  # The locked Finance ALPHA fixture's epoch.


def prices(index):
    bid = 9900 + index * 17 % 201
    return bid, bid + 2


def encoded(stamp, bid, ask):
    return f"{stamp},{bid},{ask}\n".encode("ascii")


def initial(candidate):
    return fingerprint(["fertile-quote-replay-v2", candidate, SECONDS, SPEEDUP, LAUNCH_MS])


def checkpoint(events, digest):
    return {
        "events": events,
        "simulated_seconds": events,
        "minutes": events // 60,
        "speedup": SPEEDUP,
        "digest": digest,
    }


def projected(sequence, previous, candidate):
    """Recompute the exact ordered quotes due by a given real minute."""
    last = min(sequence * SPEEDUP * 60, EVENTS)
    first = previous["events"] if previous else 0
    seed = previous["digest"] if previous else initial(candidate)
    if first == last:
        return checkpoint(last, seed)
    digest = hashlib.sha256(bytes.fromhex(seed))
    for i in range(first + 1, last + 1):
        digest.update(encoded(EPOCH + i * NANO, *prices(i)))
    return checkpoint(last, digest.hexdigest())


def validate(row, previous, candidate):
    number = row["sequence"]
    old = previous["stress"] if previous else None
    expected = projected(number, old, candidate)
    require(
        fingerprint(row["stress"]) == fingerprint(expected),
        "missing, duplicated or changed replay events",
    )
    first = old["minutes"] if old else 0
    times = row["batch_ms"]
    require(
        isinstance(times, list)
        and len(times) == expected["minutes"] - first
        and all(
            type(ms) is int
            and i * BATCH_MS + LAUNCH_MS <= ms < (i + 1) * BATCH_MS
            and ms <= row["seconds"] * 1000
            for i, ms in enumerate(times, first)
        ),
        "accelerated replay missed its real-time batch window",
    )


def stream(fixture, candidate):
    """One persistent strategy and engine. Check callbacks, not submitted input lengths."""

    class Quotes(fixture.Strategy):
        def __init__(self):
            super().__init__()
            self.count = 0
            self.digest = hashlib.sha256(bytes.fromhex(initial(candidate)))

        def on_start(self):
            self.subscribe_quote_ticks(fixture.ALPHA.id)

        def on_quote_tick(self, quote):
            self.count += 1
            stamp = EPOCH + self.count * NANO
            bid, ask = prices(self.count)
            require(
                quote.instrument_id == fixture.ALPHA.id
                and quote.ts_init == quote.ts_event == self.clock.timestamp_ns() == stamp
                and quote.bid_price.as_decimal() * 100 == bid
                and quote.ask_price.as_decimal() * 100 == ask
                and quote.bid_size.as_decimal() == quote.ask_size.as_decimal() == 20,
                "altered or out-of-order simulated quote",
            )
            self.digest.update(encoded(quote.ts_event, bid, ask))

    def price(cents):
        return f"{cents // 100}.{cents % 100:02d}"

    engine = fixture.engine_for([fixture.ALPHA])
    try:
        quotes = Quotes()
        engine.add_strategy(quotes)
        print("ready", flush=True)
        start = int(sys.stdin.readline())
        times = []
        for minute in range(EVENTS // 60):
            offset = minute * BATCH_MS + LAUNCH_MS
            time.sleep(max(0, (start + offset * 10**6 - time.monotonic_ns()) / NANO))
            ticks = []
            for index in range(minute * 60 + 1, (minute + 1) * 60 + 1):
                bid, ask = prices(index)
                ticks.append(fixture.tick(fixture.ALPHA, index, price(bid), price(ask)))
            engine.add_data(ticks)
            engine.run(streaming=True)
            engine.clear_data()
            elapsed = (time.monotonic_ns() - start) // 10**6
            require(quotes.count == (minute + 1) * 60, "missing quote callbacks")
            require(offset <= elapsed < (minute + 1) * BATCH_MS, "replay fell behind")
            times.append(elapsed)
            if len(times) == SPEEDUP:
                proof = checkpoint(quotes.count, quotes.digest.hexdigest())
                print(json.dumps([proof, times]), flush=True)
                quotes.digest = hashlib.sha256(quotes.digest.digest())
                times = []
        engine.end()
    finally:
        engine.dispose()


def receive(pipe, timeout):
    require(select.select([pipe], [], [], timeout)[0], "stalled quote replay")
    line = pipe.readline(4096)
    require(line.endswith(b"\n"), "missing replay checkpoint")
    return line


@contextmanager
def worker(release, candidate):
    """Import native dependencies only in the installed candidate's Python."""
    python = release / "runtime/venv/bin/python"
    script = release / "fertile/scripts/release_stress.py"
    with subprocess.Popen(
        [python, "-IB", script, candidate], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        try:
            if process.stdout is None or process.stdin is None:
                raise ValueError("missing replay pipes")
            require(receive(process.stdout, 90) == b"ready\n", "replay not ready")
            start = time.monotonic_ns()
            process.stdin.write(f"{start}\n".encode())
            process.stdin.close()

            def read(number, previous):
                if not number:
                    return checkpoint(0, initial(candidate)), []
                if number > SECONDS // 60:
                    return previous["stress"], []
                return json.loads(receive(process.stdout, 5))

            yield start, read
            require(process.wait(timeout=30) == 0, "quote replay exited unsuccessfully")
            require(not process.stdout.read(1), "unexpected extra replay data")
        finally:
            if process.poll() is None:
                process.kill()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "finance/scripts"))
    stream(import_module("nautilus_replay"), sys.argv[1])
