"""Offline diagnostic evidence scan with distinct incomplete traces."""

from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import process_time
from timeit import repeat
import tracemalloc

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from diagnostic_events import HOUR, encoded, finance_evidence, load, secure_dir


def benchmark():
    with TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        (root / "data").mkdir()
        conf = load(root, {"FERTILE_RUN_MODE": "observation"})
        path = secure_dir(conf.directory, create=True) / "finance-500000.jsonl"
        now = 500000 * HOUR + 1
        with path.open("xb") as output:
            path.chmod(0o600)
            for n in range(3600):
                output.write(
                    encoded(
                        dict(
                            v=1,
                            at_ms=now,
                            mode=conf.mode,
                            phase="indicator",
                            code="warmup",
                            trace=f"{n:032x}",
                        )
                    )
                )
        assert path.stat().st_size <= 512 * 1024

        def scan():
            return finance_evidence(conf, now, decision_start=now)

        assert scan()["complete"] is False
        seconds = median(repeat(scan, timer=process_time, number=1, repeat=7))
        tracemalloc.start()
        try:
            scan()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        print(f"3,600 traces, CPU median={seconds * 1000:.3f} ms peak={peak:,} B")


if __name__ == "__main__":
    benchmark()
