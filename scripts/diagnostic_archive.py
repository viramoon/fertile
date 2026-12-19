"""Encrypted, append-only diagnostic segments. No account files or general backups."""

from contextlib import suppress
import gzip
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile

from backup_crypt import (
    AgeCipher,
    BackupRemote,
    CryptError,
    backup_credentials,
    private_file,
    private_identity,
)
from diagnostic_events import (
    CAP,
    DIGEST,
    HOUR,
    TRACE,
    EvidenceError,
    bounded,
    encoded,
    records,
    require,
    secure_dir,
    secure_open,
    strict_json,
)

NAMESPACE = "diagnostics-v1"
OBJECT = re.compile(r"([0-9a-f]{32})/([1-9][0-9]{0,7})/([0-9a-f]{64})")
MAX_CIPHER = CAP + 2 * 1024 * 1024
AGE_HEADER = b"age-encryption.org/v1\n"
ROOTS = Path(__file__).resolve().parent.parent


def durable(path, obj):
    """Authenticated state is not implied: receipts require trusted local storage."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(encoded(obj))
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.replace(tmp.name, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp.name)


def local(path):
    try:
        with secure_open(path, maximum=4096) as stream:
            return strict_json(stream.read())
    except FileNotFoundError:
        return None


def separate(conf, path):
    require(
        path.is_absolute()
        and path.resolve() == path
        and all(not path.is_relative_to(root.resolve()) for root in (conf.root, conf.data, ROOTS)),
        "private_location",
    )


def transport(conf, identity=None):
    """Read only the independent diagnostics profile. The writer never loads a private key."""
    require(conf.remote, "remote_disabled")
    directory = secure_dir(conf.root / "secrets")
    public = directory / "diagnostics.env"
    config = directory / "diagnostics-rclone.conf"
    for file in (public, config):
        require(private_file(file, "diagnostic settings").st_nlink == 1, "unsafe_file")
    for binary in (conf.age, conf.rclone):
        require(
            Path(binary).is_absolute() and Path(binary).is_file() and os.access(binary, os.X_OK),
            "tool_missing",
        )
    recipient, account = backup_credentials(public)
    if identity is not None:
        separate(conf, identity)
        private_identity(identity)
    remote = BackupRemote(
        conf.rclone, config, conf.remote, account, AgeCipher(conf.age, recipient, identity)
    )
    if remote.local_root is not None:
        separate(conf, remote.local_root)
        require(
            not any(
                root.is_relative_to(remote.local_root) for root in (conf.root, conf.data, ROOTS)
            ),
            "private_location",
        )
    return remote


def scope(remote):
    # Pin both the destination and recipient, never mutable OAuth tokens.
    return hashlib.sha256(
        encoded(
            [
                remote.target,
                remote.storage_profile["type"],
                remote.storage_profile.get("root_folder_id"),
                remote.account,
                remote.cipher.recipient,
            ]
        )
    ).hexdigest()


def bind(directory, remote):
    binding = directory / "binding.json"
    current = local(binding)
    if current is None:
        current = {"scope": scope(remote), "sender": secrets.token_hex(16)}
        durable(binding, current)
    require(
        isinstance(current, dict)
        and current.get("scope") == scope(remote)
        and isinstance(current.get("sender"), str)
        and TRACE.fullmatch(current["sender"]),
        "destination_changed",
    )
    return current["sender"]


def fingerprint(path):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o600
        and 0 < info.st_size <= CAP,
        "unsafe_file",
    )
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size]


def object_name(sender, hour, digest):
    value = f"{sender}/{hour}/{digest}"
    require(OBJECT.fullmatch(value), "invalid_receipt")
    return value


def verified(remote, key, expected, *, missing=False):
    folder, file = key.rsplit("/", 1)
    prefix = f"{NAMESPACE}/{folder}"
    listing = remote.list_files(prefix)
    if file not in listing and missing:
        return False
    require(listing.get(file) == expected and 0 < expected <= MAX_CIPHER, "remote_integrity")
    require(
        all(DIGEST.fullmatch(k) and 0 < v <= MAX_CIPHER for k, v in listing.items())
        and sum(listing.values()) <= MAX_CIPHER * 6,
        "remote_integrity",
    )
    require(remote.object_hashes(prefix).get(file) == file, "remote_integrity")
    return True


def sha(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def encrypt_segment(remote, path, stage, sender, source, hour):
    compressed = stage / "events.gz"
    encrypted = stage / "segment.age"
    count = 0
    header = dict(v=1, source=source, hour=hour, sender=sender)
    with secure_open(path) as stream, compressed.open("xb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as out:
            out.write(encoded(header))
            for row in records(stream, source, hour):
                count += 1
                out.write(encoded(row))
    require(count > 0, "invalid_record")
    remote.cipher.encrypt(compressed, encrypted)
    with encrypted.open("rb") as stream:
        require(
            stream.read(len(AGE_HEADER)) == AGE_HEADER
            and 0 < encrypted.stat().st_size <= MAX_CIPHER,
            "encryption",
        )
    return encrypted, count


def receipt(directory, hour, source):
    return directory / f"{source}-{hour}.receipt"


def valid_receipt(row, sender, remote, hour, source):
    require(
        isinstance(row, dict)
        and row.get("scope") == scope(remote)
        and row.get("source") == source
        and row.get("hour") == hour
        and row.get("sender") == sender
        and isinstance(row.get("sha256"), str)
        and DIGEST.fullmatch(row["sha256"])
        and bounded(row.get("size"), MAX_CIPHER)
        and bounded(row.get("confirmed_ms"), 10**15)
        and bounded(row.get("count"), CAP),
        "invalid_receipt",
    )
    return object_name(sender, hour, row["sha256"])


def pending(directory, hour, source):
    return directory / f"{source}-{hour}.pending"


def confirm(directory, row, now):
    row.update(confirmed_ms=now, verified_ms=now)
    durable(receipt(directory, row["hour"], row["source"]), row)
    pending(directory, row["hour"], row["source"]).unlink(missing_ok=True)


def recover(remote, directory, sender, hour, source, now):
    """Recover an ambiguous write even after loss of the source file."""
    row = local(pending(directory, hour, source))
    if row is None or "sha256" not in row:
        return False
    key = valid_receipt(row, sender, remote, hour, source)
    if verified(remote, key, row["size"], missing=True):
        confirm(directory, row, now)
        return True
    return False


def audit(remote, directory, sender, hour, source, now):
    target = receipt(directory, hour, source)
    row = local(target)
    if row is None:
        raise EvidenceError("invalid_receipt")
    key = valid_receipt(row, sender, remote, hour, source)
    require(row["confirmed_ms"], "invalid_receipt")
    if now - row.get("verified_ms", row["confirmed_ms"]) < HOUR:
        return False
    verified(remote, key, row["size"])
    row["verified_ms"] = now
    durable(target, row)
    return True


def publish(remote, directory, sender, path, source, hour, now, *, retire=False):
    """Pin a pending digest before any upload, then require a full readback.

    A lost reply can be recovered by checking that digest. A missing object is
    re-encrypted with fresh randomness. A conflicting object is never replaced.
    """
    stamp = fingerprint(path)
    target = receipt(directory, hour, source)
    work = pending(directory, hour, source)
    prior = local(work)
    recovered = prior is not None and recover(remote, directory, sender, hour, source, now)
    row = local(target)
    if row is not None:
        key = valid_receipt(row, sender, remote, hour, source)
        if row["file"] == stamp and (prior is None or recovered):
            require(row["confirmed_ms"], "invalid_receipt")
            if retire and not recovered:
                verified(remote, key, row["size"])
                row["verified_ms"] = now
                durable(target, row)
            return row, recovered
    # Pin an obligation before encryption too. A corrupt input or local
    # failure must not erase an earlier confirmed receipt.
    if prior is None or recovered:
        durable(
            work, dict(source=source, hour=hour, sender=sender, scope=scope(remote), file=stamp)
        )
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        cipher, count = encrypt_segment(remote, path, Path(folder), sender, source, hour)
        require(stamp == fingerprint(path), "segment_changed")
        size = cipher.stat().st_size
        digest = sha(cipher)
        key = object_name(sender, hour, digest)
        row = dict(
            source=source,
            hour=hour,
            sender=sender,
            scope=scope(remote),
            sha256=digest,
            size=size,
            file=stamp,
            count=count,
            confirmed_ms=0,
        )
        durable(work, row)
        if not verified(remote, key, size, missing=True):
            remote.upload(cipher, f"{NAMESPACE}/{key}")
            verified(remote, key, size)
        require(stamp == fingerprint(path), "segment_changed")
        confirm(directory, row, now)
        return row, True


def restore(conf, key, identity, destination):
    """Use a key from a trusted receipt. Do not trust a listing as proof of origin."""
    match = OBJECT.fullmatch(key)
    if not match:
        raise EvidenceError("invalid_object")
    sender, hour_raw, digest = match.groups()
    hour = int(hour_raw)
    separate(conf, destination)
    require(not os.path.lexists(destination), "destination_exists")
    secure_dir(destination.parent)
    remote = transport(conf, identity)
    if remote.local_root is not None:
        require(
            not destination.is_relative_to(remote.local_root)
            and not identity.is_relative_to(remote.local_root),
            "private_location",
        )
    with tempfile.TemporaryDirectory(dir=destination.parent) as folder:
        stage = Path(folder)
        cipher, compressed, result = (
            stage / "archive.age",
            stage / "archive.gz",
            stage / "events.jsonl",
        )
        size = remote.list_files(f"{NAMESPACE}/{sender}/{hour}").get(digest)
        require(size is not None and 0 < size <= MAX_CIPHER, "remote_integrity")
        remote.download(f"{NAMESPACE}/{key}", cipher)
        require(cipher.stat().st_size == size and sha(cipher) == digest, "remote_integrity")
        if remote.cipher is None:
            raise EvidenceError("key_missing")
        remote.cipher.decrypt(cipher, compressed)
        count = 0
        with gzip.open(compressed, "rb") as stream:
            meta = strict_json(stream.readline(1025))
            source = meta["source"]
            require(
                source in ("finance", "system")
                and meta == dict(v=1, source=source, hour=hour, sender=sender),
                "invalid_record",
            )
            with secure_open(result, os.O_CREAT | os.O_WRONLY | os.O_EXCL) as out:
                for row in records(stream, source, hour):
                    line = encoded(row)
                    require(out.write(line) == len(line), "short_write")
                    count += 1
                require(count > 0)
                os.fsync(out.fileno())
        # Atomic no-clobber publication only after full age + gzip + schema checks.
        os.link(result, destination)
    return dict(source=source, hour=hour, events=count)
