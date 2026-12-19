"""Run with the selected finance Python in isolated mode, before opening any feeds."""

from importlib import import_module
import json
import os
from pathlib import Path
import sys


def check():
    release, config, data = map(Path, sys.argv[1:])
    sys.path.insert(0, str(release / "finance/python"))
    runtime = import_module("fertile_finance.runtime.options")
    store = import_module("fertile_finance.data_layer.option_history.store")

    cfg = runtime.Settings.load(config)
    # Receive only the two grant fields over the private pipe. Never put the
    # license in the service plan, process arguments, environment or logs.
    if [cfg.license, cfg.http_port] != json.load(sys.stdin) or not store.SCHEMA.is_file():
        raise ValueError("option history configuration mismatch")
    if not data.is_dir() or data.resolve() != data or not os.access(data, os.X_OK):
        raise ValueError("invalid option data root")
    if not os.path.lexists(store.external(data / "market-radar")):
        if not os.access(data, os.W_OK):
            raise ValueError("cannot create private option directory")
        return
    base = runtime.radar_root(data)
    store.check_writer(base)
    if store.study_present(base):
        with runtime.research(base, cfg, write=False):
            pass
    elif os.path.lexists(base / store.OPTIONS):
        with store.ledger(base, store.OPTIONS) as tape:
            store.verify_tape(tape, cfg)


if __name__ == "__main__":
    check()
