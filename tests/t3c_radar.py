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


def scanner_preflight(binary, work, env, grant):
    """Use the production parser only. No account or broker session is opened."""
    settings = work / "scanner.yaml"
    settings.touch(mode=0o600, exist_ok=False)
    policy = {**grant, "source": "ibkr", "product": "underlying"}
    stock = dict(access=policy, client_id=96, scanner={})
    preflight = {**env, "FINANCE_MARKET_RADAR_FILE": str(settings), "IB_ACCOUNT_MODE": "paper"}

    def verify(config, *, source="ib", rejected=None):
        settings.write_text(json.dumps(config), encoding="utf-8")
        check = subprocess.run(
            [binary, "check-market-radar"], cwd=work, timeout=15, stdin=subprocess.DEVNULL,
            env={**preflight, "FERTILE_MARKET_SOURCE": source}, capture_output=True, text=True,
        )
        if rejected is None:
            require(check.returncode == 0, "valid scanner preflight failed")
        else:
            require(check.returncode == 1 and rejected in check.stderr,
                    "invalid scanner configuration did not fail for the expected reason")

    verify(dict(ib=stock))
    alternatives = ["HIGH_OPEN_GAP", "LOW_OPEN_GAP", "MOST_ACTIVE_USD", "HIGH_VS_52W_HL",
                    "TOP_OPT_IMP_VOLAT_LOSE", "HIGH_OPT_VOLUME_PUT_CALL_RATIO",
                    "LOW_OPT_VOLUME_PUT_CALL_RATIO", "HIGH_STVOLUME_5MIN",
                    "HIGH_OPT_IMP_VOLAT_OVER_HIST", "TOP_VOLUME_RATE"]
    verify(dict(ib=dict(stock, scanner=dict(rows=50, codes=alternatives)),
                budget=dict(scanner=20, premarket=15, flow=15)))
    for invalid in [dict(rows=0), dict(rows=51), dict(codes=[]),
                    dict(codes=alternatives + ["MOST_ACTIVE"]), dict(codes=["MOST_ACTIVE"] * 2)]:
        verify(dict(ib=dict(stock, scanner=invalid)), rejected="radar scanner requires")
    verify(dict(ib=stock), source="replay", rejected="network radar feeds")
    verify(dict(ib=dict(stock, client_id=92)), rejected="dedicated IB client ID")
    verify(dict(ib=dict(stock, access=dict(policy, derive_non_display=False))),
           rejected="invalid private IB underlying grant")
    verify(dict(local=grant, budget=dict(scanner=1)), rejected="scanner quota requires")
    verify(dict(ib=stock, budget=dict(lines=100, reserve=5, scanner=96)),
           rejected="invalid radar capacity")
    print("PASS offline_scanner_preflight", flush=True)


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

    scanner_preflight(binary, work, env, grant)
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
        evidence = subprocess.run(
            [binary, "radar-evidence", "2024-11-27", "2024-11-29"],
            env=env, cwd=work, check=True, timeout=15, stdin=subprocess.DEVNULL,
            capture_output=True, text=True,
        )
        month = json.loads(evidence.stdout)
        require(month["version"] == 1 and month["ib"] is False and "SYNTH" not in evidence.stdout
                and [(day["day"], day["close_minute"], day["evidence"])
                     for day in month["sessions"]] == [
                         ("2024-11-27", 960, None), ("2024-11-29", 780, None)
                     ], "invalid local holiday or missing-session evidence")
        auth = {"Authorization": f"Bearer {token}"}
        web.read(RADAR, expected=401)
        web.read(RADAR + "?scope=invalid", headers=auth, expected=400)
        web.read(RADAR + "?board=TOP_PERC_GAIN&focus=scanned", expected=401)
        for invalid in ["board=UNKNOWN", "focus=fast", "focus=multiple&focus=scanned",
                        "board=TOP_PERC_GAIN&board=TOP_PERC_LOSE"]:
            web.read(RADAR + "?" + invalid, headers=auth, expected=400)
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
        require(page.get("scanner") is None and page.get("motion") is None and
                page["budget"].get("scanner") is None, "IB summaries leaked into offline radar")
        for filters in ["board=TOP_PERC_GAIN", "focus=scanned&scope=selected",
                        "focus=multiple&board=HOT_BY_VOLUME&symbol=SYNTH",
                        "focus=rapid_up", "focus=rapid_down&scope=live"]:
            empty = web.read(RADAR + "?" + filters, headers=auth)
            require(empty["matched"] == 0 and not empty["rows"] and
                    empty["totals"]["candidates"] >= 1,
                    "offline scanner filter discarded local candidates or claimed a live match")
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
