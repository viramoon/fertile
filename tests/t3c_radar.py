"""Exercise the released market radar offline with artificial daily bars only."""

import csv
from datetime import datetime, timedelta, timezone
import json
import os
import stat
import subprocess
import time

from e2e_smoke import require
from published_queue_readback import ephemeral_port
from t3b_integration import child, gateway, local_env, postgres


RADAR = "/api/v1/market/radar"


def run_radar(release, work):
    # Never copy the operator's profile, grants, credentials or history. A replay
    # root forbids the IBKR and Theta network sources in the production parser.
    work.mkdir(mode=0o700)
    data = work / "data"
    data.mkdir()
    port = ephemeral_port()
    private = work / "radar.yaml"
    grant = dict(source="local", product="ohlcv", license="synthetic", display_live=True,
                 derive_non_display=True, record_local=True, backup_personal_drive=False)
    with os.fdopen(os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        json.dump(dict(core=["SYNTH"], local=grant), output)
    env = {
        **local_env(work),
        "FERTILE_MARKET_SOURCE": "replay",
        "FERTILE_PROFILE": "stable",
        "FERTILE_DATA_ROOT": str(data),
        "FERTILE_RESEARCH_ROOT": str(work / "research"),
        "FINANCE_CONFIG_DIR": str(release / "finance/config"),
        "FINANCE_API_BIND_HOST": "127.0.0.1",
        "FINANCE_API_PORT": str(port),
        "FINANCE_MARKET_RADAR_FILE": str(private),
        "TOKIO_WORKER_THREADS": "2",
    }
    binary = release / "bin/finance-api"
    folder = data / "market-radar"

    def check():
        subprocess.run([binary, "check-market-radar"], env=env, cwd=work, check=True, timeout=15,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    check()
    require(not folder.exists(), "radar preflight created state")
    folder.mkdir(mode=0o700)
    today = datetime.now(timezone.utc).date()
    with (folder / "daily.csv").open("x", newline="") as stream:
        rows = csv.writer(stream)
        rows.writerow(["symbol", "ts_event", "open", "high", "low", "close", "volume"])
        for i in range(90):
            stamp = (today - timedelta(days=i)).isoformat() + "T00:00:00Z"
            value = 100 + i
            rows.writerow(["SYNTH", stamp, value, value + 1, value - 1, value, 1000 + i])
    origin = f"http://127.0.0.1:{port}"
    bound = f"finance-api listening on 127.0.0.1:{port}".encode()
    with (postgres(work) as database,
          child([binary], work, env, "finance-radar", lambda log: bound in log.splitlines()),
          gateway(release, work, database, origin) as (web, token)):
        check()
        auth = {"Authorization": f"Bearer {token}"}
        web.read(RADAR, expected=401)
        web.read(RADAR + "?scope=invalid", headers=auth, expected=400)
        deadline = time.monotonic() + 12
        while True:
            page = web.read(RADAR + "?symbol=SYNTH&scope=all&limit=1", headers=auth)
            if page["totals"]["daily_ready"] == 1:
                break
            require(time.monotonic() < deadline, "synthetic radar history did not become ready")
            time.sleep(0.15)
        require(page["ib"] == page["theta"] == "disabled" and page["totals"]["live"] == 0,
                "replay claimed a network subscription")
        require(page["history"] == "connected" and len(page["rows"]) == 1, "missing radar row")
        row = page["rows"][0]
        reference = row["premarket"]
        require(row["symbol"] == "SYNTH" and reference["as_of"] < page["session"] and
                isinstance(reference["close"], str) and reference["rsi"] is not None,
                "reference uses a future session or lost precision")
        web.read(RADAR + "/alerts?session_date=" + page["session"], headers=auth, expected=503)
        web.read(RADAR + "/interest?root=SYNTH&expiry=" + page["session"], headers=auth, expected=503)
        require(web.read(RADAR, headers=auth)["totals"]["daily_ready"] == 1,
                "disabled options feed interrupted local candidates")
        require(stat.S_IMODE(folder.stat().st_mode) == 0o700, "radar directory is not private")
    print("PASS local_only_market_radar_through_web", flush=True)
