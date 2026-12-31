"""Loopback holder exercise with synthetic evidence and no provider clients."""

import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import production_test
from market_intent_test import MockDrive
from host_setup import Server
from host_holder import holder_service
from production_intent import Intent
from production_data_only import COUNTS
from host_config import write


def exercise(release):
    fixture = production_test.Production()
    fixture.setUp()
    try:
        app = fixture.app
        owner = app.production
        fixture.update(**fixture.setup_exchange())
        status = dict.fromkeys(COUNTS, 0)
        status.update(state="unavailable", checked_at=int(time.time()), imported=1)
        write(owner.run / "data-only-status.json", json.dumps(status).encode())
        drive = MockDrive(app.config)
        owner.release = release
        owner.intent = Intent(app.config, release, drive)
        manager = owner.intent
        assert manager.synchronize() == "intent_preview"
        manager.command("activate", manager.status()["preview"])
        assert manager.synchronize() == "ok"
        drive.objects["futures"] += b"6J\nXX\n"
        assert manager.synchronize() == "intent_quarantine"
        drive.objects["futures"] = b"root\nES\n"
        assert manager.synchronize() == "intent_removed"
        with (
            Server(app, 0) as server,
            holder_service(app),
            patch.object(app.drive, "listing", return_value=[]),
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                subprocess.run(
                    ["node", Path(__file__).with_name("market-intent-browser.mjs")],
                    input=json.dumps(
                        dict(
                            key=fixture.key,
                            port=server.server_port,
                            holder=str(app.root / "run/production/holder.sock"),
                        )
                    ),
                    text=True,
                    timeout=70,
                    check=True,
                )
            finally:
                server.shutdown()
                thread.join(timeout=5)
        assert manager.status()["mode"] == "disabled"
        assert not (app.config.directory / "universe-policy.json").exists()
        assert set(drive.calls) == {"lsjson", "cat"}
        assert not app.strategy.children and not app.gateway.processes
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    exercise(Path(sys.argv[1]).resolve())
