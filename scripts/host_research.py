"""Owner-only console for the isolated research.v4 dispatcher. No plan submission."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import tempfile
import time

from host_config import check, decode, fields, private_dir, read, write, sync, Refused
from host_drive import profile
from production_policy import _rclone_section_folders
from production_status import read_research_dispatcher_status
from production_research_dispatcher import (
    PLAN_BLOCKS,
    DispatcherIsolationError,
    validate_rclone_remotes,
)
from research_admission import cu
from runtime_root import read_settings

UNIT = "fertile-finance-research-dispatcher.service"
ACTIONS = (
    "research-enable",
    "research-disable",
    "research-save",
    "research-status",
    "research-preflight",
)
ROLES = ("research-dev", "research-in", "research-out")


def remotes(raw):
    check(type(raw) is str and len(raw) <= 49152, "drive_config")
    # Strictly rebuild each remote. Never forward arbitrary rclone directives.
    sections = re.split(r"(?m)^\[([a-z-]+)\]\s*$", raw)
    check(
        not sections[0].strip() and len(sections) == 7 and set(sections[1::2]) == set(ROLES),
        "drive_config",
    )
    cleaned = []
    for name, body in zip(sections[1::2], sections[2::2], strict=True):
        part = profile("[source]\n" + body, "setup").replace(
            b"[setup]", b"[" + name.encode() + b"]", 1
        )
        scope = b"drive.file" if name == "research-out" else b"drive.readonly"
        check(b"scope = " + scope in part.splitlines(), "drive_config")
        cleaned.append(part)
    return b"".join(cleaned)


def directories(config, path):
    try:
        roots = validate_rclone_remotes(path)
    except DispatcherIsolationError:
        raise Refused("drive_folder") from None
    reserved = set()
    for name in ("setup-rclone.conf", "paper-strategies.conf", "research-exchange.conf"):
        candidate = config.directory / name
        if os.path.lexists(candidate):
            reserved.update(
                val.decode().partition(" = ")[2]
                for val in _rclone_section_folders(read(candidate)).values()
            )
    if os.path.lexists(config.production):
        cfg = decode(read(config.production))
        reserved.update(
            cfg.get(k)
            for k in (
                "primary",
                "backup",
                "research_in",
                "research_data",
                "research_out",
                "research_holdout",
            )
        )
        if cfg.get("research_dev"):
            check(cfg["research_dev"] == roots["research-dev"], "drive_folder")
    check(not reserved.intersection(roots.values()), "drive_folder")


def counters(state: Path):
    """Report open obligations, never infer release from a vanished process."""
    result = {}
    for key, filename, sql in (
        (
            "sessions",
            "colab_sessions.sqlite",
            "SELECT count(*) FROM colab_sessions WHERE stopped_at IS NULL",
        ),
        (
            "unsettled",
            "admission-v1/research-admission-v1.sqlite3",
            "SELECT count(*) FROM attempts WHERE state IN ('started','leased','released')",
        ),
        (
            "meter_pending",
            "admission-v1/research-admission-v1.sqlite3",
            "SELECT count(*) FROM attempts WHERE state='released'",
        ),
    ):
        path = state / filename
        if not os.path.lexists(path):
            result[key] = None
            continue
        check(path.resolve() == path and path.is_file(), "unsafe")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            if key == "unsettled" and "deadline" in {
                c[1] for c in db.execute("PRAGMA table_info(attempts)")
            }:
                now = int(time.time())
                result[key] = db.execute(
                    """SELECT count(*) FROM attempts WHERE state IN ('started','released')
                    OR (state='leased' AND (deadline IS NULL OR deadline>? OR
                    EXISTS(SELECT 1 FROM account WHERE watermark>?)))""",
                    (now, now),
                ).fetchone()[0]
            else:
                result[key] = db.execute(sql).fetchone()[0]
    return result


def start_service():
    """Only the existing sandboxed system unit can run the dispatcher."""
    try:
        status = subprocess.run(
            ["/usr/bin/systemctl", "--no-ask-password", "--no-block", "restart", UNIT],
            env={"PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return status.returncode == 0
    except (subprocess.SubprocessError, OSError):
        return False


class Manager:
    def __init__(self, config, release):
        self.config = config
        self.release = release
        self.directory = config.directory
        self.root = config.root
        self.state = self.root / "data/research-dispatcher"
        self.run = self.root / "run/research-dispatcher"
        self.path = self.directory / "research-dispatcher.json"
        self.drive = self.directory / "research-dispatcher-rclone.conf"
        self.pause = self.state / "paused"
        self.enabled = self.state / "console-enabled"
        self.grants = self.directory / "research-dispatcher-grants"
        self.directories_path = self.directory / "research-directories.json"

    def profile(self):
        if not os.path.lexists(self.path):
            return {}
        return decode(read(self.path))

    def load_directories(self) -> dict[str, str]:
        plain_map = {
            "development": "research/development",
            "inbox": "research/inbox",
            "results": "research/results",
            "holdout": "research/holdout",
        }
        for candidate in (self.directory / "plain-migration-config.json", self.directories_path):
            if not os.path.lexists(candidate):
                continue
            try:
                loaded = decode(read(candidate, 256 * 1024))
                mapping = (
                    loaded.get("research_directories")
                    if candidate.name == "plain-migration-config.json"
                    else loaded.get("directories", loaded)
                )
                if isinstance(mapping, dict):
                    for k, v in mapping.items():
                        if k in plain_map and isinstance(v, str) and v.strip():
                            plain_map[k] = v.strip()
            except (OSError, ValueError, Refused):
                pass
        return plain_map

    def save_directories(self, mapping: dict[str, str]) -> dict[str, str]:
        current = self.load_directories()
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if k in current and isinstance(v, str) and v.strip():
                    current[k] = v.strip()
        write(
            self.directories_path,
            json.dumps(
                {"schema": "fertile-research-directories.v1", "directories": current},
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8"),
        )
        return current

    def status(self) -> dict:
        try:
            cfg = self.profile()
            selected = cfg.get("console_revision")
            saved = bool(cfg) and self.drive.is_file()
            desired = bool(
                selected
                and self.enabled.exists()
                and read(self.enabled).decode() == selected
                and not os.path.lexists(self.pause)
            )
            remote = read_research_dispatcher_status(self.run / "dispatcher-status.json")
            receipt = self.run / "console-status.json"
            applied = decode(read(receipt)) if receipt.exists() else {}
            effective = bool(
                remote
                and selected
                and applied.get("revision") == selected
                and applied.get("at") == remote.get("last_orphan_reap_at")
            )
            actual = bool(effective and applied.get("accepting") is True)
            pending = counters(self.state)
            reasons = []
            if not saved:
                reasons.append("unconfigured")
            elif not desired:
                reasons.append("paused")
            elif not effective:
                reasons.append("awaiting_restart" if remote else "missing_or_stale")
            elif not actual:
                reasons.append("paused")
            if saved:
                if not (
                    self.release
                    / "finance/python/fertile_finance/runtime/research/shard_compute.py"
                ).is_file() or not any(self.grants.glob("*.program")):
                    reasons.append("program_required")
                if not (self.directory / "research-dispatcher-policy.json").is_file() and not any(
                    self.grants.glob("*.json")
                ):
                    reasons.append("grant_required")
            if remote and remote["status"] in ("attention", "waiting", "recovering", "retrying"):
                reasons.append("health_or_budget")
            if (
                pending["sessions"]
                or pending["unsettled"]
                or (remote and remote["active_colab_sessions"])
            ):
                reasons.append("reconcile")
            if pending["meter_pending"]:
                reasons.append("meter_pending")
            verified = blocked = None
            if effective and "blocked" in applied:
                verified = applied["verified"]
                counts = applied["blocked"]
                check(type(verified) is int and 0 <= verified <= 1_000_000, "unreadable")
                check(isinstance(counts, dict), "unreadable")
                blocked = 0
                for key, count in counts.items():
                    check(key in PLAN_BLOCKS, "unreadable")
                    check(type(count) is int and 0 < count <= 1_000_000, "unreadable")
                    blocked += count
                    if key not in reasons:
                        reasons.append(key)
            if saved and (not remote or None in pending.values()):
                reasons.append("release_unknown")
            restricted_drive_ready = self.drive.is_file()
            missing_scopes: list[str] = []
            if not restricted_drive_ready:
                missing_scopes = [
                    "research-dev (drive.readonly)",
                    "research-in (drive.readonly)",
                    "research-out (drive.file)",
                ]
            plain_map = self.load_directories()
            return dict(
                saved=saved,
                enabled=desired,
                effective=effective,
                accepting=actual,
                verified=verified,
                blocked=blocked,
                status=remote["status"] if remote else "unknown",
                at=remote.get("last_orphan_reap_at") if remote else None,
                active=remote["active_colab_sessions"] if remote else None,
                **pending,
                reasons=reasons,
                cuBudgetLimit=cfg.get("cu_budget_limit", ""),
                lowCuThreshold=cfg.get("low_cu_threshold", ""),
                maxConcurrentSessions=cfg.get("max_concurrent_sessions"),
                desiredDispatchChoice=cfg.get("desired_dispatch_choice", "paused"),
                colabEmailConfigured=bool(cfg.get("colab_account_email")),
                restrictedDriveReady=restricted_drive_ready,
                driveMapping=plain_map
                if (self.directory / "setup-rclone.conf").exists() or restricted_drive_ready
                else None,
                missingScopes=missing_scopes,
            )
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, AttributeError):
            return dict(reasons=["unreadable"], status="unknown")

    def disable(self):
        private_dir(self.state)
        write(self.pause, b"paused\n")

    def save(self, args):
        fields(args, "email", "drive", "budget", "threshold", "sessions", "authorization", "policy")
        check(args["authorization"] is True, "research_grant")
        email = args["email"]
        check(
            isinstance(email, str)
            and len(email) <= 254
            and re.fullmatch(r"[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", email),
            "colab_identity",
        )
        check(type(args["sessions"]) is int and 1 <= args["sessions"] <= 8, "research_budget")
        try:
            check(cu(args["budget"]) > cu(args["threshold"]), "research_budget")
        except ValueError:
            raise Refused("research_budget") from None
        # Reuse existing restricted 3-role Drive config when updating CU/budget without re-uploading,
        # never reusing setup-rclone.conf's full-drive read/write authorization!
        drive_text = args["drive"]
        if drive_text == "" and self.drive.is_file():
            raw = remotes(read(self.drive, 49152).decode())
        else:
            raw = remotes(drive_text)
        previous = self.profile()
        if previous:
            prior = self.status()
            check(
                prior.get("enabled") is False
                and not prior.get("accepting")
                and not prior.get("sessions")
                and not prior.get("active")
                and not prior.get("unsettled"),
                "reconcile_research",
            )
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            path = Path(tmp) / "remotes"
            write(path, raw)
            directories(self.config, path)
        grant = self.directory / "research-dispatcher-policy.json"
        private_dir(self.grants)
        profile_value = dict(
            previous,
            schema="production-research-dispatcher.v1",
            colab_account_email=email.lower(),
            cu_budget_limit=args["budget"],
            low_cu_threshold=args["threshold"],
            max_concurrent_sessions=args["sessions"],
            manual_grants_dir=str(self.grants),
            console_revision=secrets.token_hex(16),
        )
        check(type(args["policy"]) is str and len(args["policy"]) <= 32768, "research_grant")
        policy = args["policy"].encode() or (read(grant) if grant.is_file() else None)
        if policy:
            check(decode(policy).get("schema") == "study-policy-grant.v1", "research_grant")
            profile_value["policy_grant_file"] = str(grant)
        profile_value["console_remotes_sha256"] = sha256(raw).hexdigest()
        # Validate an isolated copy first. Never replace a live grant with an
        # invalid or unbounded document from the console.
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            staging = Path(tmp)
            private = private_dir(staging / "secrets")
            pending = dict(profile_value, manual_grants_dir=str(private / self.grants.name))
            if policy:
                write(private / grant.name, policy)
                pending["policy_grant_file"] = str(private / grant.name)
            write(private / self.drive.name, raw)
            write(private / self.path.name, json.dumps(pending).encode())
            self.validate(staging)
        self.disable()
        if args["policy"]:
            write(grant, policy)
        # A crash during rotation leaves the durable pause in place. A profile
        # is only usable with its matching remote configuration.
        write(self.drive, raw)
        write(self.path, json.dumps(profile_value, separators=(",", ":")).encode())

    def preflight(self):
        directories(self.config, self.drive)
        cfg = self.profile()
        check(cfg and cfg.get("console_revision"), "research_preflight")
        self.validate(self.root)
        return cfg

    def validate(self, root):
        # Use the installed interpreter and its pinned Finance, without invoking
        # login, whoami, session discovery or resource allocation.
        interpreter = self.release / "runtime/venv/bin/python"
        script = self.release / "fertile/scripts/production_research_dispatcher.py"
        try:
            subprocess.run(
                [
                    interpreter,
                    "-I",
                    "-B",
                    script,
                    "preflight",
                    "--config",
                    root / "secrets" / self.path.name,
                ],
                env={"FERTILE_ROOT": str(root), "PATH": os.defpath},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=12,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise Refused("research_preflight") from None

    def apply(self, action, args):
        if action == "research-save":
            self.save(args)
            return {}
        fields(args)
        if action == "research-disable":
            self.disable()
        elif action == "research-preflight":
            self.preflight()
            return {"preflight": "local_only"}
        elif action == "research-enable":
            cfg = self.preflight()
            settings = read_settings(self.root / "config/runtime.env")
            check(
                settings.get("FERTILE_ENABLE_RESEARCH_DISPATCHER", "1") == "1", "research_service"
            )
            prior = self.status()
            check(
                not prior.get("enabled")
                and not prior.get("sessions")
                and not prior.get("active")
                and not prior.get("unsettled")
                and prior["status"] != "attention"
                and "unreadable" not in prior["reasons"],
                "reconcile_research",
            )
            private_dir(self.state)
            write(self.enabled, cfg["console_revision"].encode())
            if not start_service():
                self.disable()
                raise Refused("research_service")
            self.pause.unlink(missing_ok=True)
            sync(self.state)
        else:
            check(action == "research-status")
        return {}
