"""Select the external web database for automatic backups without staging credentials."""

import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from runtime_root import read_settings

WEB_FILES = {"web-database.env", "web-rollback-database.env"}
PG_KEYS = {
    "PGHOST",
    "PGPORT",
    "PGDATABASE",
    "PGUSER",
    "PGPASSWORD",
    "PGPASSFILE",
    "PGSSLMODE",
    "PGSSLROOTCERT",
    "PGSSLCERT",
    "PGSSLKEY",
}


def endpoint(uri, default_port, default_sslmode):
    """Accept one unambiguous PostgreSQL endpoint. Never log the parsed URI."""
    try:
        url = urlsplit(uri)
        options = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
        params = dict(options)
        if (
            url.scheme not in {"postgresql", "postgres"}
            or url.fragment
            or len(options) != len(params)
            or params.keys() - {"host", "port", "sslmode", "ssl-mode", "application_name"}
            or ("ssl-mode" in params and "sslmode" in params)
        ):
            raise ValueError
        authority = unquote(url.hostname or "", errors="strict")
        # SQLx keeps an authority socket even if a later host query selects TCP.
        if authority.startswith("/") and "host" in params:
            raise ValueError
        host = params.get("host", authority)
        # SQLx uses PGPORT when both URL fields are absent. Refuse malformed
        # defaults rather than silently switching to the standard cluster.
        if url.port == 0:
            raise ValueError
        raw_port = params.get("port", str(url.port) if url.port is not None else default_port)
        if not raw_port.isascii() or not raw_port.isdecimal():
            raise ValueError
        port = int(raw_port)
        database = unquote(url.path.removeprefix("/"))
        if not host or "," in host or not 1 <= port <= 65535 or not database or "/" in database:
            raise ValueError
        return (
            host,
            str(port),
            database,
            params.get("sslmode", params.get("ssl-mode", default_sslmode)),
        )
    except (ValueError, UnicodeError):
        raise ValueError("ambiguous external PostgreSQL backup target") from None


def endpoint_id(uri, default_port="5432", default_sslmode=""):
    try:
        return hashlib.sha256(
            json.dumps(endpoint(uri, default_port, default_sslmode)).encode()
        ).hexdigest()
    except ValueError:
        # Do not prevent web from starting. The scheduler must surface the failure.
        return "invalid"


def external_settings(root, web_file, expected_id, default_port="5432"):
    if web_file not in WEB_FILES:
        raise ValueError("unknown web database configuration for automatic backup")
    secrets = root / "secrets"
    web = read_settings(secrets / web_file, private=True)
    url = web.get("DATABASE_URL", "")
    fallback = web.get("PGPORT", default_port), web.get("PGSSLMODE", "")
    host, port, database, sslmode = endpoint(url, *fallback)
    if endpoint_id(url, *fallback) != expected_id:
        raise ValueError("external PostgreSQL target changed since service configuration")
    values = read_settings(secrets / "backup-postgres.env", private=True)
    if (
        values.keys() - PG_KEYS
        or not values.get("PGUSER")
        or (values.get("PGHOST"), values.get("PGPORT"), values.get("PGDATABASE"))
        != (host, port, database)
        or sslmode
        and values.get("PGSSLMODE") != sslmode
    ):
        raise ValueError("external PostgreSQL backup configuration differs from web")
    if passfile := values.get("PGPASSFILE"):
        path = Path(passfile)
        if (
            not path.is_absolute()
            or path.resolve() != path
            or not path.is_file()
            or path.stat().st_mode & 0o077
        ):
            raise ValueError("invalid external PostgreSQL password file")
    if not host.startswith("/") and not (
        values.get("PGPASSWORD") or passfile or values.get("PGSSLKEY")
    ):
        raise ValueError("external PostgreSQL backup credentials missing")
    return values
