"""Exercise the T3c gateway contract with a locked release and synthetic state."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from e2e_smoke import HTTP, require
from t3b_integration import ROOT, gateway, local_env, postgres, verify_release
from t3b_market import AS_OF, LOOPBACK_ORIGIN, build_owner, running_owner
from t3c_radar import run_radar


FINANCE_BUDGET = "/api/v1/market/subscriptions"
DEMAND = f"{FINANCE_BUDGET}/demand"
BASE = "/api/v1/options/flow"
SSE = f"{BASE}/sse?con_id=42"
SNAPSHOT = f"{BASE}/snapshot?con_id=42&start=2025-03-07T16:00:00Z&end=2025-03-07T16:00:10Z"


@contextmanager
def response(http, method, path, *, expected=200, headers=None, payload=None):
    require(http.local and LOOPBACK_ORIGIN.fullmatch(http.origin) and
            path.startswith("/") and not path.startswith("//"), "T3c requires a loopback path")
    headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    request = Request(http.origin + path, data=data, headers=headers, method=method)
    try:
        reply = http.opener.open(request, timeout=10)
    except HTTPError as error:
        reply = error
    with reply:
        require(reply.status == expected,
                f"{method} {path.split('?')[0]} returned HTTP {reply.status}, expected {expected}")
        yield reply


def read_json(http, method, path, **kwargs):
    with response(http, method, path, **kwargs) as reply:
        require(reply.headers.get_content_type() == "application/json", "expected a JSON response")
        body = reply.read(1_048_577)
        require(len(body) <= 1_048_576, "T3c JSON response exceeded one MiB")
        return json.loads(body), reply.headers


def check_budget(web, finance, auth):
    path = f"{FINANCE_BUDGET}/budget"
    web.read(path, expected=401)
    web.read(FINANCE_BUDGET, expected=401)
    require(web.read(FINANCE_BUDGET, headers=auth) == {
        "web": {"limit": 8, "active": 0, "available": 8}, "finance_lines": "finance_contract_pending",
    }, "web did not preserve its independent process-local quota")
    budget = web.read(path, headers=auth)
    require(budget == finance.read(FINANCE_BUDGET) and budget == {
        "as_of": AS_OF, "phase": "online", "account_lines": 100, "reserve_lines": 30,
        "stock_lines": 9, "hot_lines": 1, "rotation_lines": 2, "confirmed_options": 3,
        "observed_options": 1, "discovery_complete": False, "access": {
            "source": "ibkr", "product": "opra", "license": "fixture.synthetic",
            "display_live": True, "record_local": False, "derive_non_display": False,
            "backup_personal_drive": False,
        },
    }, "web did not preserve the private synthetic line budget and display policy")
    print("PASS subscription_budget_through_web", flush=True)


def check_silence(web, auth):
    rule = "/api/v1/notification-rules/00000000-0000-4000-8000-000000000060"
    silence = f"{rule}/silence"
    read_json(web, "PUT", rule, expected=201, headers={**auth, "If-Match": '"0"'}, payload={
        "condition": "source_unavailable", "severity": "important", "enabled": True, "email_enabled": False,
    })
    web.read(silence, expected=401)
    require(web.read(silence, headers=auth) == {"active": False, "silence": None},
            "new synthetic notification rule must start unsilenced")
    until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
    reason = "synthetic maintenance drill"
    payload = {"reason": reason, "until": until}
    read_json(web, "PUT", silence, expected=401, payload=payload)
    muted, headers = read_json(web, "PUT", silence, headers=auth, payload=payload)
    require(headers.get("Cache-Control") == "no-store" and muted["active"] is True
            and muted["silence"]["reason"] == reason and muted["silence"]["started_by"] == "admin"
            and datetime.fromisoformat(muted["silence"]["until"]) == datetime.fromisoformat(until)
            and web.read(silence, headers=auth) == muted, "web did not persist its active rule silence")
    released, _ = read_json(web, "DELETE", silence, headers=auth)
    require(released["active"] is False and released["silence"]["end_action"] == "released"
            and released["silence"]["ended_by"] == "admin" and released["silence"]["reason"] == reason
            and web.read(silence, headers=auth) == released and web.read(rule, headers=auth)["enabled"] is True,
            "releasing the silence lost the audit entry or changed the rule")
    print("PASS notification_rule_silence_through_web", flush=True)


def check_demand(web, finance, auth):
    watchlist = "/api/v1/watchlists/fertile-t3c"
    focus = "/api/v1/market/depth-focus"
    ids = ["SPY.ARCA", "AAPL.NASDAQ"]  # Registry identifiers only, with no quote or broker session.

    def demand(watchlist, depth_focus):
        state = finance.read(DEMAND)
        require(state["state"] == "enabled" and state["demand"] == {
            "watchlist": watchlist, "depth_focus": depth_focus,
        }, "finance did not receive the complete canonical demand")

    def put(path, payload, expected):
        value, headers = read_json(web, "PUT", path, headers=auth, payload=payload)
        require(value == expected and headers.get("X-Finance-Subscription-State") == "enabled",
                "web did not acknowledge the stored preference and finance demand state")

    demand([], None)
    settings = {"revision": 0, "instrument_ids": ids}
    read_json(web, "PUT", watchlist, expected=401, payload=settings)
    demand([], None)
    put(watchlist, settings, {"id": "fertile-t3c", "revision": 1, "instrument_ids": ids})
    demand(sorted(ids), None)
    put(focus, {"action": "set", "instrument_id": "NVDA.NASDAQ"}, {"instrument_id": "NVDA.NASDAQ"})
    demand(sorted(ids), "NVDA.NASDAQ")
    put(watchlist, {"revision": 1, "instrument_ids": []},
        {"id": "fertile-t3c", "revision": 2, "instrument_ids": []})
    demand([], "NVDA.NASDAQ")
    put(focus, {"action": "clear"}, {"instrument_id": None})
    demand([], None)
    print("PASS subscription_demand_through_web", flush=True)


def sse_event(reply):
    require(reply.headers.get_content_type() == "text/event-stream", "expected an SSE response")
    fields = {}
    for _ in range(12):
        line = reply.readline(262_145)
        require(line and len(line) <= 262_144, "option flow ended or exceeded its frame limit")
        if line in (b"\n", b"\r\n"):
            if fields:
                return fields
            continue
        if line.startswith(b":"):
            continue
        field, _, value = line.decode().rstrip("\r\n").partition(": ")
        require(field in ("event", "id", "data") and field not in fields,
                "unexpected or duplicate option-flow SSE field")
        fields[field] = json.loads(value) if field == "data" else value
    raise RuntimeError("option flow did not delimit an SSE event")


def check_flow(web, finance, auth):
    def publish(sample):
        # The dedicated loopback-only test route can publish only the fixed fixture samples.
        with response(finance, "POST", f"/fertile-fixture/observation/{sample}", expected=204):
            pass

    def observation(frame, sequence, second):
        require(frame["event"] == "observation" and frame["id"], "expected an observation with a cursor")
        data = frame["data"]
        clue = data["observation"]["clue"]
        evidence = clue["observation"]["evidence"]
        require(data["schema_version"] == "1.0" and data["seq"] == sequence and clue["con_id"] == 42
                and clue["observed_at"] == f"2025-03-07T16:00:{second}Z"
                and clue["generation"] == "18446744073709551615"
                and evidence["bid"]["value"] == "1.000000000000000001"
                and evidence["bid_size"]["value"] == "9007199254740993",
                "option-flow stream skipped, reordered or changed exact observation fields")

    read_json(web, "GET", SSE, expected=401)
    with response(web, "GET", SSE, headers=auth) as stream:
        status = sse_event(stream)
        require(status["event"] == "status" and status["data"]["state"] == "live" and status["id"],
                "fresh SSE stream did not establish a live checkpoint")
        publish(1)  # A different contract must never reach this subscriber.
        publish(2)
        first = sse_event(stream)
        observation(first, "2", "05")
    publish(3)  # Replay follows publication order even when receipt time goes backwards.
    read_json(web, "GET", SSE, expected=401, headers={"Last-Event-ID": first["id"]})
    with response(web, "GET", SSE + "&cursor=unavailable", headers={**auth, "Last-Event-ID": first["id"]}) as stream:
        resumed = sse_event(stream)
        require(resumed["event"] == "status" and resumed["id"] == first["id"],
                "reconnect did not resume after the acknowledged Last-Event-ID")
        replayed = sse_event(stream)
        require(replayed["id"] != first["id"], "reconnect resent the last applied observation")
        observation(replayed, "3", "03")
    with response(web, "GET", SSE + "&cursor=unavailable", headers=auth) as stream:
        reset = sse_event(stream)
        require(reset["event"] == "reset_required" and reset["data"]["snapshot"] == f"{BASE}/snapshot"
                and stream.read(1) == b"", "expired cursor did not terminate with snapshot recovery")
    snapshot = web.read(SNAPSHOT, headers=auth)
    require(snapshot["cursor"] == replayed["id"] and snapshot["snapshot"]["items"] == [
        first["data"]["observation"], replayed["data"]["observation"],
    ], "recovery snapshot did not preserve the fixture records and replay checkpoint")
    publish(4)
    recovery = f"{SSE}&{urlencode({'cursor': snapshot['cursor']})}"
    with response(web, "GET", recovery, headers=auth) as stream:
        resumed = sse_event(stream)
        require(resumed["event"] == "status" and resumed["id"] == snapshot["cursor"],
                "snapshot cursor did not establish a recovery checkpoint")
        observation(sse_event(stream), "4", "08")
    print("PASS option_flow_push_resume_through_web", flush=True)


def run(release, work):
    data_root, research_root = work / "replay", work / "research"
    for directory in (data_root, research_root):
        directory.mkdir()
    target = os.environ.get("CARGO_TARGET_DIR") or work / "target"
    owner = build_owner(ROOT / "finance", work, target)
    subprocess.run([owner, "--exact", "synthetic_router_attaches_demand_and_stream"],
                   cwd=work, env=local_env(work), timeout=15, check=True)
    with (postgres(work) as database,
          running_owner(owner, work, data_root, research_root) as finance_origin,
          gateway(release, work, database, finance_origin) as (web, token)):
        finance = HTTP(finance_origin, local=True)
        auth = {"Authorization": f"Bearer {token}"}
        check_budget(web, finance, auth)
        check_silence(web, auth)
        check_demand(web, finance, auth)
        check_flow(web, finance, auth)
    run_radar(release, work / "radar")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path, required=True)
    release = parser.parse_args().release.resolve(strict=True)
    verify_release(release)
    with tempfile.TemporaryDirectory(prefix="fertile-t3c.", dir="/tmp") as directory:
        run(release, Path(directory))


if __name__ == "__main__":
    main()
