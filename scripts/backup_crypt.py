"""age file encryption and transport through a dedicated rclone profile."""

from configparser import ConfigParser, Error as ConfigError
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess


NAMED_REMOTE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_-]*):(.*)")
SHA256_ROW = re.compile(rb"([0-9a-f]{64})  ([0-9a-f]{64})")
AGE_RECIPIENT = re.compile(r"age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}")
DRIVE_ACCOUNT_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")
DRIVE_OPTIONS = {
    "type", "token", "scope", "client_id", "client_secret", "root_folder_id", "use_trash",
    "team_drive", "description",
}


class CryptError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def named_remote(value):
    match = NAMED_REMOTE.fullmatch(value)
    if not match:
        raise CryptError("configuration", "Set a named rclone remote.")
    return match.groups()


def relative_path(value):
    if (not isinstance(value, str) or not value or any(part in {"", ".", ".."} for part in value.split("/"))
            or any(character in value for character in ":\\\r\n\0")):
        raise CryptError("configuration", "Invalid relative backup path.")
    return value


def private_file(path, label):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise CryptError("key_missing", f"The {label} is missing.") from None
    except OSError:
        raise CryptError("configuration", f"Cannot access the {label}.") from None
    if (not path.is_absolute() or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}):
        raise CryptError("configuration", f"The {label} needs an owner-only regular file.")
    return info


def private_identity(path):
    if private_file(path, "temporary age identity file").st_nlink != 1:
        raise CryptError("configuration", "The temporary age identity file needs a single filesystem link.")


def backup_credentials(path):
    private_file(path, "backup environment file")
    values = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            if not sep or key not in {"AGE_RECIPIENT", "DRIVE_ACCOUNT"} or key in values:
                raise ValueError("invalid backup environment")
            values[key] = value.strip()
    except (OSError, ValueError):
        raise CryptError("configuration", "Invalid backup environment file.") from None
    recipient = values.get("AGE_RECIPIENT")
    if not recipient:
        raise CryptError("key_missing", "The local age recipient is missing.")
    if not AGE_RECIPIENT.fullmatch(recipient):
        raise CryptError("configuration", "A native age X25519 recipient is required.")
    return recipient, values.get("DRIVE_ACCOUNT", "")


def subprocess_env():
    return {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"}


class AgeCipher:
    def __init__(self, binary, recipient, identity=None):
        self.binary = binary
        self.recipient = recipient
        self.identity = identity

    def encrypt(self, source, destination):
        self._run(("--encrypt", "--recipient", self.recipient), source, destination, "encryption")

    def decrypt(self, source, destination):
        if self.identity is None:
            raise CryptError("key_missing", "Restore requires a temporary age identity file.")
        private_identity(self.identity)
        self._run(("--decrypt", "--identity", self.identity), source, destination, "remote_integrity")

    def _run(self, mode, source, destination, code):
        try:
            result = subprocess.run(
                [self.binary, *mode, "--output", destination, "--", source],
                env=subprocess_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=False,
            )
        except OSError:
            raise CryptError("age_error", "Cannot start the configured age executable.") from None
        if result.returncode:
            raise CryptError(code, "age could not encrypt the backup file." if code == "encryption"
                             else "The age identity cannot decrypt this backup or the ciphertext is damaged.")


def load_config(path):
    private_file(path, "local rclone configuration")
    parser = ConfigParser(interpolation=None, delimiters=("=",), empty_lines_in_values=False)
    parser.optionxform = str
    try:
        contents = path.read_text(encoding="utf-8")
        if any(line[:1].isspace() and line.strip() and not line.lstrip().startswith(("#", ";"))
               for line in contents.splitlines()):
            raise ValueError("multiline configuration")
        parser.read_string(contents)
        if parser.defaults():
            raise ValueError("default configuration")
    except (OSError, ValueError, ConfigError):
        raise CryptError("configuration", "Invalid local rclone configuration.") from None
    return parser


class BackupRemote:
    def __init__(self, binary: str, config: Path, remote: str, account: str, cipher=None):
        self.binary = binary
        self.config = config
        self.target = remote
        self.account = account
        self.cipher = cipher
        self.name, self.prefix = named_remote(remote)
        storage = self._profile()
        self.storage_profile = {key: value for key, value in storage.items() if key != "token"}
        self.local_root = None
        if storage["type"] == "local":
            path = Path(self.prefix)
            if (not path.is_absolute() or path == Path("/") or path != path.resolve()
                    or any(c in self.prefix for c in ":\\\r\n\0")):
                raise CryptError("configuration", "A local test remote needs a dedicated absolute directory.")
            self.local_root = path
        elif self.prefix:
            relative_path(self.prefix)

    def _profile(self):
        profile = load_config(self.config)
        if profile.sections() != [self.name]:
            raise CryptError("configuration", "The rclone configuration must contain only the named backup profile.")
        storage = profile[self.name]
        if storage.get("type") == "local" and storage.keys() <= {"type", "description"}:
            if self.account:
                raise CryptError("configuration", "A local test remote requires an empty Drive account setting.")
            return storage
        if (storage.get("type") != "drive" or not storage.keys() <= DRIVE_OPTIONS
                or storage.get("team_drive") or storage.get("scope", "drive") not in {"drive", "drive.file"}
                or not storage.get("root_folder_id")):
            raise CryptError("configuration", "The backup remote requires a dedicated private Drive or local test profile.")
        if not DRIVE_ACCOUNT_EMAIL.fullmatch(self.account):
            raise CryptError("configuration", "Set the private Drive account in the backup environment file.")
        if not storage.get("token"):
            raise CryptError("key_missing", "The local Google Drive OAuth token is missing.")
        return storage

    def _remote(self, relative=""):
        if relative:
            relative_path(relative)
        path = "/".join(part for part in (self.prefix, relative) if part)
        return f"{self.name}:{path}"

    def _run(self, command, *paths, flags=(), missing=(), reading=False):
        storage = self._profile()
        if {key: value for key, value in storage.items() if key != "token"} != self.storage_profile:
            raise CryptError("configuration", "The backup remote configuration changed during the operation.")
        # Ignore inherited rclone options, credentials and logging settings.
        try:
            result = subprocess.run(
                [self.binary, command, "--config", self.config,
                 "--contimeout", "15s", "--timeout", "2m", "--low-level-retries", "3", "--retries", "2",
                 *flags, "--", *paths],
                env=subprocess_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except OSError:
            raise CryptError("remote_error", "Cannot start the configured rclone executable.") from None
        if result.returncode in missing:
            return None
        if result.returncode:
            if reading and result.returncode in (3, 4):
                raise CryptError("remote_missing", "Encrypted remote file or directory is missing.")
            raise CryptError("remote_error", f"Encrypted remote operation failed ({command}).")
        return result.stdout

    def _list(self, relative, *flags):
        data = self._run("lsjson", self._remote(relative), flags=("--no-modtime", "--no-mimetype", *flags),
                         missing=(3,))
        try:
            rows = [] if data is None else json.loads(data)
            if not isinstance(rows, list):
                raise ValueError("invalid listing")
            names = set()
            for row in rows:
                name = row["Path"]
                relative_path(name)
                if name in names:
                    raise ValueError("duplicate remote entry")
                names.add(name)
            return rows
        except (ValueError, TypeError, KeyError, CryptError):
            raise CryptError("remote_listing", "Invalid or duplicate encrypted remote entries.") from None

    def list_dirs(self, relative=""):
        return sorted(row["Path"] for row in self._list(relative, "--dirs-only"))

    def mkdir(self, relative):
        self._run("mkdir", self._remote(relative_path(relative)))

    def list_files(self, relative):
        files = {}
        for row in self._list(relative, "--recursive", "--files-only"):
            size = row.get("Size")
            if type(size) is not int or size < 0:
                raise CryptError("remote_listing", "An encrypted remote object has an invalid size.")
            files[row["Path"]] = size
        return files

    def upload(self, local: Path, relative: str):
        self._run("copyto", local.absolute(), self._remote(relative_path(relative)), flags=("--immutable",))

    def upload_tree(self, local: Path, relative: str):
        self._run("copy", local.absolute(), self._remote(relative_path(relative)), flags=("--immutable",))

    def download(self, relative: str, local: Path):
        self._run("copyto", self._remote(relative_path(relative)), local.absolute(), reading=True)

    def download_tree(self, relative: str, local: Path):
        self._run("copy", self._remote(relative_path(relative)), local.absolute(), reading=True)

    def object_hashes(self, relative: str):
        # Read the ciphertext bytes instead of trusting backend metadata.
        data = self._run("hashsum", "SHA256", self._remote(relative_path(relative)),
                         flags=("--download",), reading=True)
        actual = {}
        for line in data.splitlines():
            row = SHA256_ROW.fullmatch(line)
            if not row:
                raise CryptError("remote_integrity", "Invalid encrypted object hash entry.")
            sha256, name = (field.decode("ascii") for field in row.groups())
            if name in actual:
                raise CryptError("remote_integrity", "Duplicate encrypted object hash entry.")
            actual[name] = sha256
        return actual

    def delete(self, relative: str):
        self._run("deletefile", self._remote(relative_path(relative)), missing=(4,))

    def purge(self, relative: str):
        path = self._remote(relative_path(relative))
        # Local rclone purge can return a generic error for a missing directory.
        # Check its type and existence before asking the backend to purge it.
        data = self._run("lsjson", path, flags=("--stat",), missing=(3, 4))
        if data is None:
            return
        try:
            is_directory = json.loads(data).get("IsDir") is True
        except (ValueError, AttributeError):
            is_directory = False
        if not is_directory:
            raise CryptError("remote_listing", "The encrypted purge target must be a directory.")
        self._run("purge", path, missing=(3,))

    def capacity(self, required_bytes: int):
        try:
            if self.local_root is not None:
                directory = self.local_root
                while not directory.exists():
                    directory = directory.parent
                free = shutil.disk_usage(directory).free
            else:
                data = self._run("about", self._remote(), flags=("--json",))
                free = json.loads(data).get("free")
        except (OSError, ValueError, AttributeError):
            raise CryptError("capacity", "Cannot check encrypted remote capacity.") from None
        if type(free) is not int or free < required_bytes:
            raise CryptError("capacity", "Insufficient or unknown encrypted remote capacity.")
