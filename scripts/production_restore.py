"""Import identities only. Never run an uploaded rclone file or reuse its local paths."""

from configparser import ConfigParser, Error as ConfigError
import re

from host_config import Refused, check, decode, fields
from host_drive import Drive

REMOTES = ("history", "history-backup")
PASSWORD = re.compile(r"[a-zA-Z0-9_-]{23,512}")
REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,159}")
SYMBOL = re.compile(r"(?=.{1,129}\Z)[A-Z0-9][A-Z0-9_-]*(?:\.[A-Z0-9][A-Z0-9_-]*)*")


def empty_folders(config, cfg):
    # A new key cannot recover existing ciphertext. Check the two bare Drive
    # roots, before generating keys or opening any append-only catalog.
    drive = Drive(config)
    for name in ("primary", "backup"):
        if not cfg.get(name):
            continue
        check(
            not drive.run(
                "lsf",
                "setup:",
                "--max-depth",
                "1",
                "--drive-root-folder-id",
                cfg[name],
            ),
            "archive_exists",
        )


def validate(binding, aliases):
    fields(binding, "remotes", "series", "protected", "watermarks")
    fields(binding["remotes"], *REMOTES)
    for crypt in binding["remotes"].values():
        check(
            type(crypt) is dict
            and set(crypt) <= {"password", "password2", "directory_name_encryption"},
            "snapshot",
        )
        password = crypt.get("password")
        check(
            isinstance(password, str) and PASSWORD.fullmatch(password),
            "snapshot",
        )
        if "password2" in crypt:
            value = crypt["password2"]
            check(isinstance(value, str) and PASSWORD.fullmatch(value), "snapshot")
        check(crypt.get("directory_name_encryption", "true") in ("true", "false"), "snapshot")
    protected = binding["protected"]
    check(
        type(protected) is list
        and all(isinstance(item, str) and SYMBOL.fullmatch(item) for item in protected),
        "snapshot",
    )
    thresholds = binding["watermarks"]
    check(
        type(thresholds) is list
        and len(thresholds) == 4
        and all(type(n) is int and 0 < n <= 100 for n in thresholds)
        and thresholds == sorted(set(thresholds)),
        "snapshot",
    )
    entries = binding["series"]
    check(type(entries) is dict and entries and set(entries) <= aliases, "snapshot")
    for item in entries.values():
        check(type(item) is dict and set(item) <= {"version", "hot_sessions"}, "snapshot")
        check(REVISION.fullmatch(item.get("version", "")), "snapshot")
        days = item.get("hot_sessions")
        check(days is None or type(days) is int and days >= 0, "snapshot")


def import_history(cfg, uploaded, channels, rights, product):
    """Restore the two crypt identities and series versions without changing entitlements."""
    fields(uploaded, "history", "remotes")
    check(not cfg["key"] and (cfg["archive_ib"] or cfg["archive_theta"]), "snapshot")
    try:
        parser = ConfigParser(interpolation=None)
        parser.read_string(uploaded["remotes"])
        check(not parser.defaults() and len(parser.sections()) == 4, "snapshot")
        profiles = {}
        for remote, key in zip(REMOTES, ("primary", "backup"), strict=True):
            crypt, drive = parser[remote], parser[remote + "-drive"]
            check(
                crypt["type"] == "crypt"
                and crypt["remote"] == remote + "-drive:"
                and crypt.get("filename_encryption", "standard") == "standard"
                and crypt.get("no_data_encryption", "false") == "false"
                and drive["type"] == "drive",
                "snapshot",
            )
            # Ignore credentials and every executable or path option. The caller
            # reconstructs both OAuth profiles using the current host's Drive.
            folder = drive["root_folder_id"]
            check(not cfg[key] or cfg[key] == folder, "drive_folder")
            cfg[key] = folder
            profiles[remote] = {
                k: crypt[k]
                for k in ("password", "password2", "directory_name_encryption")
                if k in crypt
            }
        source = decode(uploaded["history"])
        check(source["version"] == 1 and not source.get("held_file"), "snapshot")
        selected = {}
        for original in source["series"].values():
            for name, mapping in channels.items():
                provider = product(cfg, name)
                if (
                    original["source"] != provider["source"]
                    or original["channel"] not in mapping.values()
                ):
                    continue
                check(all(original[k] is True for k in rights), "license")
                check(original["product"] == provider["product"], "license")
                license_key = name + "_license"
                if any(alias in selected for alias in mapping):
                    check(cfg[license_key] == original["license"], "license")
                cfg[license_key] = original["license"]
                alias = next(a for a, c in mapping.items() if c == original["channel"])
                expected = "split_adjusted" if alias == "ib-bars" else "native"
                check(
                    alias not in selected and original.get("basis", "native") == expected,
                    "snapshot",
                )
                selected[alias] = {
                    key: original[key] for key in ("version", "hot_sessions") if key in original
                }
        cfg["key"] = source["catalog_key"]
        cfg["password"] = profiles["history"]["password"]
        cfg["legacy"] = dict(
            remotes=profiles,
            series=selected,
            protected=source.get("protected", []),
            watermarks=source.get("watermarks", [70, 80, 90, 95]),
        )
        validate(cfg["legacy"], {a for m in channels.values() for a in m})
    except (ConfigError, KeyError, TypeError, AttributeError) as exc:
        raise Refused("snapshot") from exc
