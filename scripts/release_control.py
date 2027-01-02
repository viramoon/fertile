"""Shared allowlists and verification for the release archive and trusted controller."""

import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

from release_identity import COMMIT, DIGEST, digest, fingerprint, require

NODE_CONTROL = ("scripts/admin_research.py", "scripts/node_runtime.py", "scripts/node_source.sh")
HANDOFF_CONTROL = (
    "scripts/controller_handoff.py",
    "scripts/controller-protocol.json",
    "scripts/admin_upgrade.py",
)
DRIVE_MIGRATION_CONTROL = ("scripts/drive_migration.py",)
CONTROL = (
    *HANDOFF_CONTROL,
    *NODE_CONTROL,
    *DRIVE_MIGRATION_CONTROL,
    "scripts/admin_access.py",
    "scripts/fertile_admin.py",
    "scripts/admin_host.py",
    "scripts/admin_transaction.py",
    "scripts/source_install.sh",
    "scripts/install_runtime.py",
    "scripts/release_control.py",
    "scripts/release-manifest.py",
    "scripts/release_identity.py",
    "scripts/runtime_root.py",
    "scripts/systemd_units.py",
    "deploy/services.yaml",
    "deploy/systemd/service.tmpl",
    "deploy/systemd/target.tmpl",
)
VERSION = re.compile(r"v(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){2}")
ASSET = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,160}")
EMBED = re.compile(rb"^embedded='([A-Za-z0-9+/=]+)'$", re.M)
SUPPORTED = {("debian", "12"), ("ubuntu", "24.04")}
MAX_BYTES = 2_000_000_000
COSIGN = "v3.1.7"
COSIGN_SHA = "51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe"
REPOSITORY = "viramoon/fertile"


def controller_id(directory):
    # Receipts from before the two-role installer pin the old controller set.
    # A partially missing controller is never compatible.
    files = CONTROL
    if not any(os.path.lexists(directory / name) for name in HANDOFF_CONTROL):
        files = tuple(name for name in files if name not in HANDOFF_CONTROL)
    if not any(os.path.lexists(directory / name) for name in NODE_CONTROL):
        files = tuple(name for name in files if name not in NODE_CONTROL)
    if not any(os.path.lexists(directory / name) for name in DRIVE_MIGRATION_CONTROL):
        files = tuple(name for name in files if name not in DRIVE_MIGRATION_CONTROL)
    if not os.path.lexists(directory / "scripts/admin_access.py"):
        files = tuple(name for name in files if name != "scripts/admin_access.py")
    return fingerprint({name: digest(directory / name) for name in files})


def require_source_controller(checkout, expected):
    require(
        all(
            (checkout / name).is_file() and (checkout / name).resolve() == checkout / name
            for name in CONTROL
        )
        and controller_id(checkout) == expected,
        "源码控制器与可信入口不符，请先独立批准该提交的控制器摘要或迁移控制器",
    )


def add(stream, name, path):
    require(path.is_file() and not path.is_symlink(), f"not a regular file: {name}")
    member = tarfile.TarInfo(name)
    member.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
    member.size = path.stat().st_size
    with path.open("rb") as file:
        stream.addfile(member, file)


def installer(repo):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name in CONTROL:
            add(archive, name, repo / name)
    base = (repo / "install.sh").read_bytes()
    require(base.count(b"embedded=''") == 1, "invalid installer template")
    payload = base64.b64encode(gzip.compress(output.getvalue(), mtime=0))
    return base.replace(b"embedded=''", b"embedded='" + payload + b"'")


def write_control(source, destination):
    """Extract only named regular files from a verified installer in a private directory."""
    (blob,) = EMBED.findall(source.read_bytes())
    pending: set[str] = set(CONTROL)
    with tarfile.open(
        fileobj=io.BytesIO(base64.b64decode(blob, validate=True)), mode="r:gz"
    ) as arc:
        for member in arc:
            require(
                member.isfile() and member.name in pending and member.size < 1024**2,
                "invalid control member",
            )
            pending.remove(member.name)
            output = destination / member.name
            output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            data = arc.extractfile(member)
            if data is None:
                raise ValueError("missing control file")
            with output.open("xb") as stream:
                shutil.copyfileobj(data, stream)
            output.chmod(0o644)
    require(not pending, "incomplete controller")


def checksums(path):
    lines = path.read_text(encoding="ascii").splitlines()
    result = {}
    for line in lines:
        sha, space, name = line.partition("  ")
        require(
            DIGEST.fullmatch(sha) and space and ASSET.fullmatch(name) and name not in result,
            "malformed SHA256SUMS",
        )
        result[name] = sha
    require(
        {"manifest.json", "install.sh", "RELEASE-NOTES.md"} <= result.keys(),
        "missing release assets",
    )
    return result


def fetch(url, path, checksum=None):
    require(url.startswith("https://github.com/"), "downloads require a GitHub HTTPS URL")
    _download_https(url, path, checksum)


def _download_https(url, path, checksum):
    """Replace only a completed, verified transfer. Never inherit ~/.curlrc."""
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        part = Path(temp) / "download"
        subprocess.run(
            [
                "/usr/bin/curl",
                "--disable",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--retry",
                "5",
                "--retry-all-errors",
                "--connect-timeout",
                "20",
                "--max-time",
                "1800",
                "--max-filesize",
                str(MAX_BYTES),
                "-o",
                part,
                url,
            ],
            check=True,
        )
        if checksum is not None:
            require(digest(part) == checksum, f"checksum mismatch: {path.name}")
        part.replace(path)


def verifier_env(folder):
    # A private HOME keeps the trust cache independent of the caller. The
    # public Sigstore TUF repository may require the same HTTPS egress as GitHub.
    env = {"HOME": str(folder), "PATH": os.defpath}
    for key in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def release_assets(version):
    return {
        archive_name(version),
        "manifest.json",
        "install.sh",
        "RELEASE-NOTES.md",
        "nautilus-source.tar.zst",
    }


def protected_file(path):
    require(path.is_absolute() and path.resolve() == path, "需要无符号链接的绝对路径")
    for component in [*reversed(path.parents), path]:
        info = component.lstat()
        require(
            (
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                if component == path
                else stat.S_ISDIR(info.st_mode)
            )
            and info.st_uid == 0
            and not info.st_mode & 0o022,
            f"需要 root 保护的文件与目录 {component}",
        )


def authenticate(folder, version, local_key=None, *, offline=False):
    require(not offline or local_key is None, "离线正式包不能使用演练公钥")
    sums = folder / "SHA256SUMS"
    if local_key is not None:
        require(
            local_key.is_absolute()
            and local_key.resolve() == local_key
            and not local_key.is_symlink()
            and local_key.is_file()
            and local_key.stat().st_uid == os.getuid()
            and not local_key.stat().st_mode & 0o022,
            "use a protected, separately provisioned public key",
        )
        # A root-owned file in a directory writable by another UID is replaceable.
        # Check all ancestors for a local rehearsal performed with privileges.
        if os.geteuid() == 0:
            for directory in local_key.parents:
                info = directory.stat()
                require(
                    info.st_uid == 0 and not info.st_mode & 0o022,
                    "store the independent public key under a protected root-owned directory",
                )
        subprocess.run(
            [
                "openssl",
                "pkeyutl",
                "-verify",
                "-rawin",
                "-pubin",
                "-inkey",
                local_key,
                "-sigfile",
                folder / "SHA256SUMS.sig",
                "-in",
                sums,
            ],
            check=True,
        )
    else:
        require(VERSION.fullmatch(version), "invalid tagged release")
        cosign = folder / "cosign"
        extra = []
        if offline:
            # Trust data is provisioned separately from the untrusted release.
            root = Path("/etc/fertile/sigstore-trusted-root.json")
            verifier = Path("/etc/fertile/cosign-linux-amd64")
            protected_file(root)
            protected_file(verifier)
            shutil.copyfile(verifier, cosign)
            require(digest(cosign) == COSIGN_SHA, "离线 cosign 摘要错误")
            extra = ["--offline", "--trusted-root", str(root)]
        else:
            fetch(
                f"https://github.com/sigstore/cosign/releases/download/{COSIGN}/cosign-linux-amd64",
                cosign,
                COSIGN_SHA,
            )
        cosign.chmod(0o700)
        identity = (
            f"https://github.com/{REPOSITORY}/.github/workflows/release.yml@refs/tags/{version}"
        )
        subprocess.run(
            [
                cosign,
                "verify-blob",
                *extra,
                "--bundle",
                folder / "SHA256SUMS.sigstore.json",
                "--certificate-identity",
                identity,
                "--certificate-oidc-issuer",
                "https://token.actions.githubusercontent.com",
                sums,
            ],
            check=True,
            env=verifier_env(folder),
        )
    return checksums(sums)


def archive_name(version):
    require(VERSION.fullmatch(version), "invalid version")
    return f"fertile-{version}-linux-amd64.tar.zst"


def verify_release(folder, sums, version, commit=None):
    name = archive_name(version)
    for asset in ("manifest.json", "install.sh", name):
        path = folder / asset
        require(
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_size < MAX_BYTES
            and digest(path) == sums[asset],
            f"corrupt or missing {asset}",
        )
    manifest = json.loads((folder / "manifest.json").read_bytes())
    identity = manifest["release"]
    build = dict(identity)
    seal = build.pop("release_id")
    require(
        manifest["schema"] == 1
        and manifest["asset"] == name
        and manifest["sha256"] == sums[name]
        and identity["format"] == 2
        and seal == fingerprint(build)
        and identity["build_mode"] == "release"
        and identity["high_precision"] is True
        and identity["target_os"] == "Linux"
        and identity["target_arch"] == "x86_64"
        and "v" + identity["fertile_version"] == version
        and COMMIT.fullmatch(identity["fertile"])
        and identity["fertile_commit"] == identity["fertile"]
        and (commit is None or commit == identity["fertile"]),
        "wrong version, platform, profile or commit",
    )
    report = manifest["acceptance"]
    wheel = identity["nautilus"]
    require(
        report["exact_match"] is True
        and report["golden_match"] is True
        and report["finance"] == identity["finance_commit"]
        and report["fertile"] == identity["fertile"]
        and report["modes"]["release"]["sha256"] == wheel["sha256"]
        and report["modes"]["release"]["manifest_sha256"] == wheel["manifest_sha256"]
        and report["modes"]["ci-pr"]["sha256"] != wheel["sha256"],
        "missing matching dual-build acceptance",
    )
    return manifest


def safe_member(name):
    rel = PurePosixPath(name)
    require(
        name == rel.as_posix()
        and not rel.is_absolute()
        and ".." not in rel.parts
        and len(rel.parts) >= 2
        and rel.parts[0] in {"release", "platform", "wheelhouse", "notices"}
        and all(c.isprintable() for c in name)
        and not set(rel.parts).intersection(
            {".git", "__pycache__", "node_modules", "secrets", ".ssh"}
        ),
        f"unsafe member {name}",
    )
    require(
        not rel.name.lower().endswith(
            (
                ".pem",
                ".key",
                ".sqlite",
                ".sqlite3",
                ".db",
                ".pyc",
                ".parquet",
                ".dbn",
                ".log",
                ".env",
                ".map",
            )
        )
        or rel.name == "toolchain.env",
        f"forbidden member {name}",
    )
    if rel.suffix == ".csv":
        require(
            name
            in {
                "release/finance/config/collector/replay.csv",
                "release/finance/vendor/nautilus_trader/examples/backtest/"
                "example_01_load_bars_from_custom_csv/6EH4.XCME_1min_bars.csv",
            },
            "unexpected market data",
        )
    return rel


def unpack(source, destination, expected, *, select=None):
    """No archive paths, executable bits or contents outside the signed file index."""
    pending = set(expected)
    with subprocess.Popen(["zstd", "-qdc"], stdin=source, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        with process.stdout, tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                rel = safe_member(member.name)
                require(
                    member.name in pending and member.isreg(), "duplicate or non-regular member"
                )
                pending.remove(member.name)
                item = expected[member.name]
                require(
                    member.size == item["size"]
                    and member.mode == item["mode"]
                    and member.mode in (0o644, 0o755),
                    "incorrect file size or mode",
                )
                # Even skipped members must match the signed index.
                keep = select is None or select(rel)
                path = destination / rel
                if keep:
                    path.parent.mkdir(parents=True, exist_ok=True)
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError("missing payload file")
                actual = hashlib.sha256()
                with path.open("xb") if keep else open(os.devnull, "wb") as target:
                    while block := stream.read(1024 * 1024):
                        actual.update(block)
                        target.write(block)
                    if keep:
                        os.fchmod(target.fileno(), member.mode & 0o750)
                require(
                    actual.hexdigest() == item["sha256"], f"file checksum mismatch {member.name}"
                )
            require(not process.stdout.read().strip(b"\0"), "data after end of archive")
        require(process.wait() == 0 and not pending, "corrupt or incomplete archive")
