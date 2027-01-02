"""Two-step host migration: plain Drive config sync, age X25519 encrypted bundles,
adjacent-version schema migration (reusable by #311), local generate-and-sync with
mandatory remote readback verification, and takeover verification.
"""

from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
from typing import Any, Callable

from host_config import (
    drive_write_blocked,
    Refused,
    check,
    databento_value,
    decode,
    ibkr_values,
    private_dir,
    read,
    sync,
    theta_value,
    write,
)
from ibkr_config import CHANNEL_SECRETS, load_ibkr
import production_market as market
import production_policy as policy

# Independent 3-axis versioning (Section 2: "升级时怎样转换加密配置")
LAYOUT_VERSION = 2
ENVELOPE_VERSION = 1
PAYLOAD_VERSION = 2

PLAIN_SCHEMA = "fertile-plain-config.v2"
AGE_ENVELOPE_SCHEMA = "fertile-age-envelope.v1"
AGE_PAYLOAD_SCHEMA = "fertile-migration-payload.v2"
CANDIDATE_INDEX_SCHEMA = "fertile-candidate-batch.v1"
COMMIT_SCHEMA = "fertile-migration-commit.v1"

REMOTE_COMMIT_LATEST = "config/migration/commit.json"
REMOTE_BATCHES_PREFIX = "config/migration/batches"
# Legacy dual-pointer paths (read-only fallback with strict batch_id consistency check; never written by atomic publisher)
REMOTE_PLAIN_LATEST = "config/plain/latest.json"
REMOTE_PLAIN_REV_PREFIX = "config/plain/revisions"
REMOTE_AGE_LATEST = "config/age/latest.json"
REMOTE_AGE_REV_PREFIX = "config/age/revisions"
REMOTE_CANDIDATES_PREFIX = "config/candidates"

MAX_PLAIN_BYTES = 256 * 1024
MAX_AGE_BYTES = 512 * 1024
STREAM_CHUNK_SIZE = 64 * 1024

# Bech32 constants (BIP-173) used by native age X25519 keys
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_BECH32_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
AGE_RECIPIENT_RE = re.compile(r"age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}")
AGE_SECRET_KEY_RE = re.compile(r"age-secret-key-1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}", re.I)

# Patterns and key names that must NEVER appear in plaintext Drive config, metadata, previews, or logs
_SENSITIVE_KEY_NAMES = frozenset(
    {
        "password",
        "client_secret",
        "refresh_token",
        "access_token",
        "api_key",
        "databento_key",
        "theta_key",
        "web_admin_token",
        "age_identity",
        "age_secret",
        "private_key",
        "secret_key",
        "ibkr_password",
        "ibkr_username",
        "smtp_password",
        "smtp_username",
        "publisher_secret",
    }
)
_RAW_IBKR_ACCOUNT_RE = re.compile(r"^(?:DU[A-Za-z0-9]{2,}|U[0-9]{4,})$")
_PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----", re.I)
_FORBIDDEN_MIGRATION_KEYS = frozenset(
    {
        "web_admin_token",
        "admin_token",
        "age_identity",
        "age_secret_key",
        "otp",
        "two_factor",
        "sessions",
        "device_id",
        "device_identity",
        "runtime_locks",
        "rclone",
        "setup_rclone",
        "rclone_token",
        "refresh_token",
        "access_token",
    }
)

# Plaintext config default structure (zero credentials, neutral account refs)
DEFAULT_PLAIN_CONFIG: dict[str, Any] = {
    "risk_rules": {},
    "risk_limits": {},
    "strategy_bindings": [],
    "storage_budget": {"budget_gib": 32, "cache": "", "history_encryption": "plaintext"},
    "research_directories": {
        "development": "research/development",
        "inbox": "research/inbox",
        "results": "research/results",
        "holdout": "research/holdout",
    },
    "notification_rules": {"enabled": False, "channels": []},
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _encode_json(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode(
        "utf-8"
    )


def local_config_proof(payload: dict, plain: dict, meta: dict) -> str:
    """Local only. Bind the exact staged field inventory and values to one verified commit."""
    # The revision timestamp is regenerated at extraction. Only stable business fields
    # are compared. Missing credentials, budget files and deliberate revocations differ.
    evidence = {
        "binding": {
            k: str(meta.get(k) or "")
            for k in (
                "revision",
                "batch_id",
                "recipient_fingerprint",
                "ciphertext_sha256",
                "plain_sha256",
            )
        },
        "protected": {k: payload.get(k) for k in ("credentials", "collection", "research_v4")},
        "ordinary": {k: plain.get(k, default) for k, default in DEFAULT_PLAIN_CONFIG.items()},
    }
    return _sha256_hex(_encode_json(evidence))


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Bech32 & native age-encryption.org/v1 X25519 cryptography
# ---------------------------------------------------------------------------


def _bech32_polymod(values: list[int]) -> int:
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= _BECH32_GEN[i] if ((b >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _bech32_encode(hrp: str, data: list[int]) -> str:
    combined = data + [0, 0, 0, 0, 0, 0]
    polymod = _bech32_polymod(_bech32_hrp_expand(hrp) + combined) ^ 1
    checksum = [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]
    return hrp + "1" + "".join(_BECH32_CHARSET[d] for d in (data + checksum))


def _bech32_decode(bech: str) -> tuple[str, list[int]] | None:
    if any(ord(x) < 33 or ord(x) > 126 for x in bech):
        return None
    if bech.lower() != bech and bech.upper() != bech:
        return None
    lower = bech.lower()
    pos = lower.rfind("1")
    if pos < 1 or pos + 7 > len(lower) or len(lower) > 90:
        return None
    hrp = lower[:pos]
    data: list[int] = []
    for ch in lower[pos + 1 :]:
        idx = _BECH32_CHARSET.find(ch)
        if idx < 0:
            return None
        data.append(idx)
    if _bech32_polymod(_bech32_hrp_expand(hrp) + data) != 1:
        return None
    return hrp, data[:-6]


def _convertbits(
    data: list[int] | bytes, frombits: int, tobits: int, pad: bool = True
) -> list[int]:
    acc = 0
    bits = 0
    ret: list[int] = []
    maxv = (1 << tobits) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            raise ValueError("invalid bit conversion")
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        raise ValueError("invalid padding")
    return ret


def validate_age_recipient(recipient: Any) -> str:
    """Validate native age X25519 public key. Actively rejects age secret keys."""
    check(isinstance(recipient, str), "age_recipient")
    cleaned = recipient.strip()
    if AGE_SECRET_KEY_RE.search(cleaned):
        raise Refused(
            "age_secret_key_rejected",
            details=[
                {
                    "field": "recipient",
                    "label": "age 公钥",
                    "reason": "检测到 age 私钥，已拒绝。生产机自动备份仅需以 age1 开头的公钥，私钥必须离线保管。",
                    "suggestion": "请删除私钥内容，仅填入以 age1 开头的原生 X25519 公钥。",
                }
            ],
        )
    check(bool(AGE_RECIPIENT_RE.fullmatch(cleaned)), "age_recipient")
    decoded = _bech32_decode(cleaned)
    check(decoded is not None and decoded[0] == "age", "age_recipient")
    assert decoded is not None
    try:
        raw = bytes(_convertbits(decoded[1], 5, 8, pad=False))
    except ValueError:
        raise Refused("age_recipient") from None
    check(len(raw) == 32, "age_recipient")
    return cleaned


def parse_age_identity(identity_text: Any) -> str:
    """Parse native age X25519 secret key (with or without # public key comment lines)."""
    check(isinstance(identity_text, str) and 0 < len(identity_text) <= 8192, "age_identity")
    found: str | None = None
    for raw_line in identity_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        check(found is None, "age_identity")
        found = line
    check(found is not None and bool(AGE_SECRET_KEY_RE.fullmatch(found)), "age_identity")
    assert found is not None
    normalized = found.upper()
    decoded = _bech32_decode(normalized)
    check(decoded is not None and decoded[0] == "age-secret-key-", "age_identity")
    assert decoded is not None
    try:
        raw = bytes(_convertbits(decoded[1], 5, 8, pad=False))
    except ValueError:
        raise Refused("age_identity") from None
    check(len(raw) == 32, "age_identity")
    return normalized


def _identity_bytes(identity: str) -> bytes:
    decoded = _bech32_decode(identity)
    check(decoded is not None and decoded[0] == "age-secret-key-", "age_identity")
    assert decoded is not None
    return bytes(_convertbits(decoded[1], 5, 8, pad=False))


def _recipient_bytes(recipient: str) -> bytes:
    decoded = _bech32_decode(recipient)
    check(decoded is not None and decoded[0] == "age", "age_recipient")
    assert decoded is not None
    return bytes(_convertbits(decoded[1], 5, 8, pad=False))


def recipient_fingerprint(recipient: str) -> str:
    """Domain-separated SHA-256 fingerprint of a validated native age X25519 public key."""
    clean = validate_age_recipient(recipient)
    return hashlib.sha256(b"fertile-age-recipient-v1\0" + clean.encode("ascii")).hexdigest()


class _AgeBackend:
    """Keep the optional Python provider out of setup and the isolated strategy runtime."""

    def __init__(self) -> None:
        try:
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric.x25519 import (
                X25519PrivateKey,
                X25519PublicKey,
            )
            from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
            from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        except (ImportError, OSError):
            raise Refused("age_backend_unavailable") from None
        self.InvalidTag = InvalidTag
        self.hashes = hashes
        self.serialization = serialization
        self.X25519PrivateKey = X25519PrivateKey
        self.X25519PublicKey = X25519PublicKey
        self.ChaCha20Poly1305 = ChaCha20Poly1305
        self.HKDF = HKDF


def generate_ephemeral_keypair(*, prefer_cli: bool = False) -> tuple[str, str]:
    """Generate a disposable (identity, recipient) age X25519 pair at runtime (never static)."""
    if prefer_cli:
        keygen = shutil.which("age-keygen")
        if keygen:
            proc = subprocess.run(
                [keygen],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=10,
                env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"},
            )
            text = proc.stdout.decode("utf-8")
            ident = parse_age_identity(text)
            recip = derive_recipient_from_identity(ident)
            return ident, recip
    backend = _AgeBackend()
    priv = backend.X25519PrivateKey.generate()
    priv_bytes = priv.private_bytes(
        backend.serialization.Encoding.Raw,
        backend.serialization.PrivateFormat.Raw,
        backend.serialization.NoEncryption(),
    )
    pub_bytes = priv.public_key().public_bytes(
        backend.serialization.Encoding.Raw, backend.serialization.PublicFormat.Raw
    )
    identity = _bech32_encode("age-secret-key-", _convertbits(priv_bytes, 8, 5, pad=True)).upper()
    recipient = _bech32_encode("age", _convertbits(pub_bytes, 8, 5, pad=True)).lower()
    return identity, recipient


def derive_recipient_from_identity(
    identity_text: str,
    *,
    age_keygen_bin: str | None = None,
    use_cli: bool = True,
) -> str:
    """Derive native age1... public key from a raw AGE-SECRET-KEY-1... (equivalent to age-keygen -y)."""
    identity = parse_age_identity(identity_text)
    if use_cli:
        binary = age_keygen_bin or shutil.which("age-keygen")
        if binary:
            try:
                proc = subprocess.run(
                    [binary, "-y"],
                    input=(identity + "\n").encode("ascii"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=True,
                    env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"},
                )
                return validate_age_recipient(proc.stdout.decode("ascii").strip())
            except (OSError, subprocess.SubprocessError, UnicodeError, Refused):
                pass
    backend = _AgeBackend()
    priv = backend.X25519PrivateKey.from_private_bytes(_identity_bytes(identity))
    pub_bytes = priv.public_key().public_bytes(
        backend.serialization.Encoding.Raw, backend.serialization.PublicFormat.Raw
    )
    return _bech32_encode("age", _convertbits(pub_bytes, 8, 5, pad=True)).lower()


def _b64_nopad_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _b64_nopad_decode(text: str) -> bytes:
    if not text or "=" in text:
        raise ValueError("invalid unpadded base64")
    pad = (-len(text)) % 4
    return base64.b64decode(text + ("=" * pad), validate=True)


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    backend = _AgeBackend()
    return backend.HKDF(
        algorithm=backend.hashes.SHA256(), length=length, salt=salt, info=info
    ).derive(ikm)


def _age_encrypt_python(plaintext: bytes, recipient: str) -> bytes:
    recip_pub_bytes = _recipient_bytes(recipient)
    backend = _AgeBackend()
    recip_pub = backend.X25519PublicKey.from_public_bytes(recip_pub_bytes)
    eph_priv = backend.X25519PrivateKey.generate()
    eph_pub_bytes = eph_priv.public_key().public_bytes(
        backend.serialization.Encoding.Raw, backend.serialization.PublicFormat.Raw
    )
    shared = eph_priv.exchange(recip_pub)
    if all(b == 0 for b in shared):
        raise Refused("age_encrypt_failed")
    wrap_key = _hkdf_sha256(
        shared, eph_pub_bytes + recip_pub_bytes, b"age-encryption.org/v1/X25519"
    )
    file_key = os.urandom(16)
    wrapped = backend.ChaCha20Poly1305(wrap_key).encrypt(b"\x00" * 12, file_key, b"")

    header_body = (
        f"age-encryption.org/v1\n"
        f"-> X25519 {_b64_nopad_encode(eph_pub_bytes)}\n"
        f"{_b64_nopad_encode(wrapped)}\n"
        f"---"
    ).encode("ascii")
    hmac_key = _hkdf_sha256(file_key, b"", b"header")
    mac = hmac.new(hmac_key, header_body, hashlib.sha256).digest()
    header = header_body + b" " + _b64_nopad_encode(mac).encode("ascii") + b"\n"

    nonce16 = os.urandom(16)
    payload_key = _hkdf_sha256(file_key, nonce16, b"payload")
    aead = backend.ChaCha20Poly1305(payload_key)

    chunks = [header, nonce16]
    if not plaintext:
        chunks.append(aead.encrypt((0).to_bytes(11, "big") + b"\x01", b"", b""))
    else:
        offset = 0
        counter = 0
        total = len(plaintext)
        while offset < total:
            end = min(offset + STREAM_CHUNK_SIZE, total)
            is_final = end == total
            nonce = counter.to_bytes(11, "big") + (b"\x01" if is_final else b"\x00")
            chunks.append(aead.encrypt(nonce, plaintext[offset:end], b""))
            offset = end
            counter += 1
    return b"".join(chunks)


def _age_decrypt_python(ciphertext: bytes, identity: str) -> bytes:
    if not ciphertext.startswith(b"age-encryption.org/v1\n"):
        raise Refused("age_decrypt_failed")
    # Parse header lines until "--- <mac>\n"
    idx = len(b"age-encryption.org/v1\n")
    stanzas: list[tuple[list[str], bytes]] = []
    mac_line_start = -1
    mac_b64 = ""
    body_start = -1
    while idx < len(ciphertext):
        nl = ciphertext.find(b"\n", idx)
        if nl < 0:
            raise Refused("age_decrypt_failed")
        line = ciphertext[idx:nl].decode("ascii", errors="strict")
        if line.startswith("--- "):
            mac_line_start = idx
            mac_b64 = line[4:]
            body_start = nl + 1
            break
        if not line.startswith("-> "):
            raise Refused("age_decrypt_failed")
        args = line[3:].split(" ")
        idx = nl + 1
        body_lines: list[str] = []
        while idx < len(ciphertext):
            nl2 = ciphertext.find(b"\n", idx)
            if nl2 < 0:
                raise Refused("age_decrypt_failed")
            bline = ciphertext[idx:nl2].decode("ascii", errors="strict")
            idx = nl2 + 1
            body_lines.append(bline)
            if len(bline) < 64:
                break
        try:
            stanza_body = _b64_nopad_decode("".join(body_lines)) if "".join(body_lines) else b""
        except ValueError:
            raise Refused("age_decrypt_failed") from None
        stanzas.append((args, stanza_body))
    if mac_line_start < 0 or body_start < 0 or not stanzas:
        raise Refused("age_decrypt_failed")
    header_without_mac = ciphertext[: mac_line_start + 3]
    try:
        expected_mac = _b64_nopad_decode(mac_b64)
    except ValueError:
        raise Refused("age_decrypt_failed") from None

    backend = _AgeBackend()
    priv = backend.X25519PrivateKey.from_private_bytes(_identity_bytes(identity))
    own_pub_bytes = priv.public_key().public_bytes(
        backend.serialization.Encoding.Raw, backend.serialization.PublicFormat.Raw
    )
    file_key: bytes | None = None
    for args, wrapped in stanzas:
        if len(args) != 2 or args[0] != "X25519":
            continue
        try:
            eph_pub_bytes = _b64_nopad_decode(args[1])
            if len(eph_pub_bytes) != 32:
                continue
            eph_pub = backend.X25519PublicKey.from_public_bytes(eph_pub_bytes)
            shared = priv.exchange(eph_pub)
            if all(b == 0 for b in shared):
                continue
            wrap_key = _hkdf_sha256(
                shared, eph_pub_bytes + own_pub_bytes, b"age-encryption.org/v1/X25519"
            )
            candidate = backend.ChaCha20Poly1305(wrap_key).decrypt(b"\x00" * 12, wrapped, b"")
            if len(candidate) == 16:
                file_key = candidate
                break
        except (ValueError, backend.InvalidTag):
            continue
    if file_key is None:
        raise Refused("age_decrypt_failed")

    hmac_key = _hkdf_sha256(file_key, b"", b"header")
    actual_mac = hmac.new(hmac_key, header_without_mac, hashlib.sha256).digest()
    if not hmac.compare_digest(actual_mac, expected_mac):
        raise Refused("age_decrypt_failed")

    payload = ciphertext[body_start:]
    if len(payload) < 16 + 16:
        raise Refused("age_decrypt_failed")
    nonce16 = payload[:16]
    stream = payload[16:]
    payload_key = _hkdf_sha256(file_key, nonce16, b"payload")
    aead = backend.ChaCha20Poly1305(payload_key)

    out: list[bytes] = []
    pos = 0
    counter = 0
    enc_chunk = STREAM_CHUNK_SIZE + 16
    while pos < len(stream):
        remaining = len(stream) - pos
        take = min(enc_chunk, remaining)
        chunk = stream[pos : pos + take]
        pos += take
        is_last = pos == len(stream)
        nonce = counter.to_bytes(11, "big") + (b"\x01" if is_last else b"\x00")
        try:
            plain = aead.decrypt(nonce, chunk, b"")
        except backend.InvalidTag:
            if not is_last:
                raise Refused("age_decrypt_failed") from None
            raise Refused("age_decrypt_failed") from None
        if counter > 0 and is_last and len(plain) == 0:
            raise Refused("age_decrypt_failed")
        out.append(plain)
        counter += 1
    return b"".join(out)


def age_encrypt(
    plaintext: bytes,
    recipient: str,
    *,
    age_bin: str | None = None,
    use_cli: bool = True,
) -> bytes:
    """Encrypt bytes to a single native age X25519 recipient public key."""
    clean = validate_age_recipient(recipient)
    if use_cli:
        binary = age_bin or shutil.which("age")
        if binary:
            try:
                proc = subprocess.run(
                    [binary, "--encrypt", "--recipient", clean],
                    input=plaintext,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=True,
                    env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"},
                )
                return proc.stdout
            except (OSError, subprocess.SubprocessError):
                raise Refused("age_encrypt_failed") from None
    return _age_encrypt_python(plaintext, clean)


def age_decrypt(
    ciphertext: bytes,
    identity_text: str,
    *,
    age_bin: str | None = None,
    use_cli: bool = True,
    temp_dir: Path | None = None,
) -> bytes:
    """Decrypt age ciphertext with an in-memory identity. Never logs or persists the private key."""
    identity = parse_age_identity(identity_text)
    check(
        isinstance(ciphertext, bytes)
        and 0 < len(ciphertext) <= MAX_AGE_BYTES
        and ciphertext.startswith(b"age-encryption.org/v1\n"),
        "age_decrypt_failed",
    )
    if use_cli:
        binary = age_bin or shutil.which("age")
        if binary:
            base = str(temp_dir) if temp_dir is not None else None
            with tempfile.TemporaryDirectory(prefix="fertile-age-", dir=base) as tmp:
                os.chmod(tmp, 0o700)
                id_path = Path(tmp) / "id.key"
                fd = os.open(id_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write((identity + "\n").encode("ascii"))
                        handle.flush()
                    proc = subprocess.run(
                        [binary, "--decrypt", "--identity", str(id_path)],
                        input=ciphertext,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        check=False,
                        env={"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"},
                    )
                    if proc.returncode != 0:
                        raise Refused("age_decrypt_failed")
                    return proc.stdout
                finally:
                    try:
                        if id_path.exists():
                            id_path.write_bytes(b"\x00" * max(64, id_path.stat().st_size))
                            id_path.unlink(missing_ok=True)
                    except OSError:
                        pass
    return _age_decrypt_python(ciphertext, identity)


# ---------------------------------------------------------------------------
# Sensitive-data leak guard (plaintext config, metadata, previews, logs)
# ---------------------------------------------------------------------------


def assert_no_sensitive_leaks(obj: Any, *, path: str = "") -> None:
    """Recursively ensure no credentials, raw IBKR accounts, OAuth tokens, or age secret keys leak."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).lower()
            child = f"{path}.{k}" if path else str(k)
            if key_lower in _SENSITIVE_KEY_NAMES or key_lower in _FORBIDDEN_MIGRATION_KEYS:
                raise Refused(
                    "sensitive_leak_blocked",
                    details=[{"field": child, "reason": f"敏感字段 {k} 禁止写入明文配置或元数据"}],
                )
            assert_no_sensitive_leaks(v, path=child)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_no_sensitive_leaks(item, path=f"{path}[{idx}]")
    elif isinstance(obj, str):
        if AGE_SECRET_KEY_RE.search(obj) or _PRIVATE_KEY_HEADER_RE.search(obj):
            raise Refused(
                "sensitive_leak_blocked",
                details=[
                    {"field": path or "value", "reason": "检测到私钥内容，禁止写入明文或元数据"}
                ],
            )
        if _RAW_IBKR_ACCOUNT_RE.fullmatch(obj.strip()):
            raise Refused(
                "sensitive_leak_blocked",
                details=[
                    {
                        "field": path or "value",
                        "reason": "检测到明文 IBKR 账号，明文配置仅允许中性引用",
                    }
                ],
            )
        if '"refresh_token"' in obj or '"access_token"' in obj:
            raise Refused(
                "sensitive_leak_blocked",
                details=[
                    {"field": path or "value", "reason": "检测到 OAuth 令牌，禁止写入明文配置"}
                ],
            )


# ---------------------------------------------------------------------------
# Adjacent-version pure migration functions (shared by hot upgrade #311 & empty-host restore)
# ---------------------------------------------------------------------------


def _strip_forbidden_fields(data: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in data.items():
        if str(k).lower() in _FORBIDDEN_MIGRATION_KEYS:
            continue
        cleaned[k] = v
    return cleaned


def _migrate_collection_v1_to_v2(raw_prod: Any) -> dict[str, Any]:
    """Upgrade v1.1.1 production settings to v2 without inventing user end dates or overwriting disabled fields."""
    if not isinstance(raw_prod, dict):
        return {}
    # Preserve explicit keys present in v1 without letting latest ingested day masquerade as user end date.
    had_mini_end = "eq_mini_end" in raw_prod and bool(raw_prod.get("eq_mini_end"))
    had_daily_end = "eq_daily_end" in raw_prod and bool(raw_prod.get("eq_daily_end"))
    had_theta_end = "theta_history_end" in raw_prod and bool(raw_prod.get("theta_history_end"))

    upgraded = policy.persisted(deepcopy(raw_prod))
    upgraded = policy.upgrade(upgraded)

    # Critical #313 invariant: when v1 lacked independent end dates, keep continuous mode & empty end date;
    # NEVER fabricate an end date from any ingested watermark or runtime clock!
    if not had_mini_end:
        upgraded["eq_mini_end"] = ""
        upgraded["eq_mini_end_mode"] = "continuous"
    if not had_daily_end:
        upgraded["eq_daily_end"] = ""
        upgraded["eq_daily_end_mode"] = "continuous"
    if not had_theta_end:
        upgraded["theta_history_end"] = ""
        upgraded["theta_history_end_mode"] = "continuous"

    # Populate canonical 4-class asset_sources & source_profiles preserving disabled/saved values
    sources = policy.effective_asset_sources(upgraded)
    upgraded["asset_sources"] = sources
    profiles = deepcopy(upgraded.get("source_profiles") or {})
    for cls, src in sources.items():
        if src:
            profiles.setdefault(cls, {})[src] = policy._extract_profile_snapshot(upgraded, cls, src)
    upgraded["source_profiles"] = profiles

    # Preserve history storage binding key inside the age-encrypted bundle (never in plain config).
    # In plaintext history mode (v2), password stays empty unless legacy_crypt is explicitly preserved.
    for drop in ("latest_ingested_day", "latest_ingested_at"):
        upgraded.pop(drop, None)
    if (
        policy.remote_enabled(upgraded)
        or upgraded.get("archive_ib")
        or upgraded.get("archive_theta")
    ):
        if not upgraded.get("key"):
            upgraded["key"] = secrets.token_hex(32)
        if (
            upgraded.get("history_encryption", "plaintext") == "plaintext"
            and "legacy" not in upgraded
        ):
            upgraded["password"] = ""
    else:
        upgraded["key"] = ""
        upgraded["password"] = ""
    return upgraded


def _migrate_payload_v1_to_v2(payload: dict[str, Any]) -> dict[str, Any]:
    """Pure adjacent-version transform: payload v1 (v1.1.1 flat snapshot) -> v2 (unified two-step bundle)."""
    check(isinstance(payload, dict), "version_incompatible")
    src = _strip_forbidden_fields(deepcopy(payload))

    # v1 could have either top-level flat keys (from fertile-v1-*.bin) or nested credentials/collection
    raw_creds = src.get("credentials")
    creds_in: dict[str, Any] = raw_creds if isinstance(raw_creds, dict) else {}
    ibkr_channels: dict[str, Any] = {}
    raw_channels = creds_in.get("ibkr_channels")
    if isinstance(raw_channels, dict):
        for ch in ("paper", "live"):
            if ch in raw_channels and raw_channels[ch] is not None:
                ibkr_channels[ch] = deepcopy(raw_channels[ch])
    ibkr_legacy = creds_in.get("ibkr_legacy") if "ibkr_legacy" in creds_in else src.get("ibkr")
    databento = creds_in.get("databento") if "databento" in creds_in else src.get("databento")
    theta = creds_in.get("theta") if "theta" in creds_in else src.get("theta")
    smtp = creds_in.get("smtp") if "smtp" in creds_in else src.get("smtp")
    market_channel = creds_in.get("ibkr_market_channel", src.get("ibkr_market_channel"))

    raw_col_val = src.get("collection")
    raw_prod_val = src.get("production")
    raw_collection: dict[str, Any] = (
        raw_col_val
        if isinstance(raw_col_val, dict)
        else (raw_prod_val if isinstance(raw_prod_val, dict) else {})
    )
    collection = _migrate_collection_v1_to_v2(raw_collection) if raw_collection else {}

    raw_res_val = src.get("research_v4")
    raw_research: dict[str, Any] = raw_res_val if isinstance(raw_res_val, dict) else {}
    research_v4: dict[str, Any] = {}
    if raw_research:
        for k in (
            "colab_account_email",
            "cu_budget_limit",
            "low_cu_threshold",
            "max_concurrent_sessions",
            "dispatch_choice",
            "policy_grant",
        ):
            if k in raw_research:
                research_v4[k] = deepcopy(raw_research[k])
        # Never carry over consumed/in-flight CU balances; those must be reconciled from server/ledger
        for runtime_only in ("consumed_cu", "remaining_cu", "in_flight_cu", "active_sessions"):
            research_v4.pop(runtime_only, None)

    revoked_src = creds_in.get("revoked") or src.get("revoked_credentials") or []
    revoked = sorted({str(x) for x in revoked_src if isinstance(x, str) and x})

    return {
        "schema": AGE_PAYLOAD_SCHEMA,
        "payload_version": 2,
        "revision": str(src.get("revision") or ""),
        "batch_id": str(src.get("batch_id") or ""),
        "created_at": str(src.get("created_at") or _utc_now()),
        "credentials": {
            "ibkr_channels": ibkr_channels,
            "ibkr_legacy": deepcopy(ibkr_legacy) if ibkr_legacy is not None else None,
            "ibkr_market_channel": market_channel if market_channel in ("paper", "live") else None,
            "databento": databento,
            "theta": theta,
            "smtp": deepcopy(smtp) if smtp is not None else None,
            "revoked": revoked,
        },
        "collection": collection,
        "research_v4": research_v4,
    }


MIGRATION_STEPS: dict[tuple[int, int], Callable[[dict[str, Any]], dict[str, Any]]] = {
    (1, 2): _migrate_payload_v1_to_v2,
}


def migrate_bundle_step(
    payload: dict[str, Any], from_version: int, to_version: int
) -> dict[str, Any]:
    """Pure adjacent-version migration function (v -> v+1). Shared by #311 hot upgrade & empty-host restore."""
    check(
        type(from_version) is int
        and type(to_version) is int
        and to_version == from_version + 1
        and (from_version, to_version) in MIGRATION_STEPS,
        "version_incompatible",
    )
    return MIGRATION_STEPS[(from_version, to_version)](payload)


def migrate_bundle_to_current(
    payload: dict[str, Any],
    from_version: int,
    *,
    target_version: int = PAYLOAD_VERSION,
) -> dict[str, Any]:
    """Step-by-step adjacent migration from from_version up to target_version. Rejects downgrade/unknown."""
    check(
        type(from_version) is int
        and type(target_version) is int
        and 1 <= from_version <= target_version <= PAYLOAD_VERSION,
        "version_incompatible",
    )
    current = deepcopy(payload)
    ver = from_version
    while ver < target_version:
        current = migrate_bundle_step(current, ver, ver + 1)
        ver += 1
    validate_age_payload_v2(current)
    return current


def validate_age_payload_v2(payload: Any) -> dict[str, Any]:
    """Strictly validate a v2 decrypted age migration payload before encryption or application."""
    check(isinstance(payload, dict), "snapshot")
    check(
        payload.get("schema") == AGE_PAYLOAD_SCHEMA and payload.get("payload_version") == 2,
        "version_incompatible",
    )
    for forbidden in _FORBIDDEN_MIGRATION_KEYS:
        check(forbidden not in payload, "snapshot")
    creds = payload.get("credentials")
    check(isinstance(creds, dict), "snapshot")
    assert isinstance(creds, dict)
    for forbidden in _FORBIDDEN_MIGRATION_KEYS:
        check(forbidden not in creds, "snapshot")

    channels = creds.get("ibkr_channels")
    check(isinstance(channels, dict) and set(channels) <= {"paper", "live"}, "snapshot")
    assert isinstance(channels, dict)
    for ch, val in channels.items():
        if val is not None:
            ibkr_values(val)
            check(val["mode"] == ch, "account")
    if creds.get("ibkr_legacy") is not None:
        ibkr_values(creds["ibkr_legacy"])
    if creds.get("ibkr_market_channel") is not None:
        check(creds["ibkr_market_channel"] in ("paper", "live"), "account")
    if creds.get("databento") is not None:
        databento_value(creds["databento"])
    if creds.get("theta") is not None:
        theta_value(creds["theta"])
    if creds.get("smtp") is not None:
        from host_smtp import serialize as smtp_serialize

        smtp_serialize(creds["smtp"])

    collection = payload.get("collection")
    check(isinstance(collection, dict), "snapshot")
    assert isinstance(collection, dict)
    if collection:
        # Validate via production_policy without mutating user end dates or disabled switches
        candidate = dict(collection)
        candidate.setdefault("key", "")
        candidate.setdefault("password", "")
        policy.validate(candidate)

    research_v4 = payload.get("research_v4")
    check(isinstance(research_v4, dict), "snapshot")
    assert isinstance(research_v4, dict)
    if research_v4:
        if research_v4.get("colab_account_email"):
            email = research_v4["colab_account_email"]
            check(
                isinstance(email, str)
                and len(email) <= 254
                and bool(re.fullmatch(r"[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", email)),
                "colab_identity",
            )
        if "max_concurrent_sessions" in research_v4:
            sess = research_v4["max_concurrent_sessions"]
            check(type(sess) is int and 1 <= sess <= 8, "research_budget")
        if "cu_budget_limit" in research_v4 or "low_cu_threshold" in research_v4:
            from research_admission import cu

            try:
                budget_cu = cu(research_v4["cu_budget_limit"])
                threshold_cu = cu(research_v4["low_cu_threshold"])
                check(budget_cu > threshold_cu, "research_budget")
            except (KeyError, ValueError, TypeError):
                raise Refused("research_budget") from None
        if "dispatch_choice" in research_v4:
            check(research_v4["dispatch_choice"] in ("enabled", "paused"), "snapshot")
    return payload


def plan_upgrade_encryption_action(
    *,
    from_layout_version: int,
    to_layout_version: int,
    from_payload_version: int,
    to_payload_version: int,
    committed_recipient_fingerprint: str,
    target_recipient_fingerprint: str,
    local_config_complete: bool,
    local_revision: str,
    committed_revision: str,
) -> dict[str, Any]:
    """Decide whether hot upgrade can reuse ciphertext, re-encrypt with pubkey only, or requires holder unlock."""
    if not committed_recipient_fingerprint or not target_recipient_fingerprint:
        return {
            "action": "require_holder_unlock",
            "reason": "recipient_unbound",
            "preserve_old_service": True,
            "preserve_remote_original": True,
        }
    if (
        from_payload_version == to_payload_version
        and committed_recipient_fingerprint == target_recipient_fingerprint
    ):
        return {
            "action": "reuse_ciphertext",
            "reason": "layout_or_index_only_change"
            if from_layout_version != to_layout_version
            else "unchanged",
            "verification_state": "ciphertext_verified",
            "requires_private_key": False,
        }
    if (
        local_config_complete
        and local_revision
        and local_revision == committed_revision
        and committed_recipient_fingerprint == target_recipient_fingerprint
    ):
        return {
            "action": "reencrypt_from_local_with_pubkey",
            "reason": "payload_schema_upgrade_from_local",
            "verification_state": "ciphertext_verified",
            "requires_private_key": False,
        }
    reason = (
        "recipient_changed"
        if committed_recipient_fingerprint != target_recipient_fingerprint
        else ("local_fields_missing" if not local_config_complete else "revision_conflict")
    )
    return {
        "action": "require_holder_unlock",
        "reason": reason,
        "preserve_old_service": True,
        "preserve_remote_original": True,
        "requires_private_key": True,
    }


# ---------------------------------------------------------------------------
# Stateful Migration Manager (used by Console & #311 upgrade orchestrator)
# ---------------------------------------------------------------------------


class MigrationManager:
    """Coordinates plain Drive config, age snapshots, generate-and-sync, and two-step restore."""

    def __init__(self, console: Any):
        self.console = console
        self.config = console.config
        self.root = console.root
        self.directory = console.config.directory
        self.state_path = self.directory / "migration-state.json"
        self.publisher_key_path = self.directory / "migration-publisher.key"
        self.plain_path = self.directory / "plain-migration-config.json"
        self.notification_rules_path = self.directory / "notification-rules.json"
        self.pending_sync_path = self.directory / "migration-pending-sync.json"
        self.candidates_dir = self.directory / "migration-candidates"
        self.unlock_ticket: tuple[tuple[str, str, str], str, float, dict[str, Any]] | None = None

    def _publisher_secret(self) -> bytes:
        if os.path.lexists(self.publisher_key_path):
            return read(self.publisher_key_path, 256)
        raw = secrets.token_bytes(32)
        write(self.publisher_key_path, raw)
        return raw

    def _sign_publisher_record(
        self,
        *,
        publisher_id: str,
        batch_id: str,
        revision: str,
        ciphertext_sha256: str,
        recip_fp: str,
        generation: int,
    ) -> str:
        msg = (
            f"fertile-publisher-v1|{publisher_id}|{batch_id}|{revision}|"
            f"{ciphertext_sha256}|{recip_fp}|{generation}"
        ).encode("ascii")
        return hmac.new(self._publisher_secret(), msg, hashlib.sha256).hexdigest()

    def _sign_commit_record(
        self,
        *,
        publisher_id: str,
        batch_id: str,
        revision: str,
        plain_sha256: str,
        ciphertext_sha256: str,
        meta_sha256: str,
        recip_fp: str,
        generation: int,
    ) -> str:
        msg = (
            f"fertile-commit-v1|{publisher_id}|{batch_id}|{revision}|"
            f"{plain_sha256}|{ciphertext_sha256}|{meta_sha256}|{recip_fp}|{generation}"
        ).encode("ascii")
        return hmac.new(self._publisher_secret(), msg, hashlib.sha256).hexdigest()

    def verify_publisher_record(self, meta: dict[str, Any]) -> bool:
        """Verify independent trusted publisher record when publisher matches this host."""
        pub = meta.get("publisher")
        if not isinstance(pub, dict):
            return False
        state = self.load_state()
        if pub.get("publisher_id") != state.get("publisher_id"):
            # Cross-machine restore verifies trusted recipient fingerprint + structure
            return bool(pub.get("publisher_id")) and bool(pub.get("signature"))
        expected = self._sign_publisher_record(
            publisher_id=str(pub.get("publisher_id", "")),
            batch_id=str(meta.get("batch_id", "")),
            revision=str(meta.get("revision", "")),
            ciphertext_sha256=str(meta.get("ciphertext_sha256", "")),
            recip_fp=str(meta.get("recipient_fingerprint", "")),
            generation=int(meta.get("generation", 0)),
        )
        return hmac.compare_digest(expected, str(pub.get("signature", "")))

    def verify_commit_record(self, commit: dict[str, Any]) -> bool:
        """Verify atomic commit pointer publisher signature when publisher matches this host."""
        pub = commit.get("publisher")
        plain = commit.get("plain")
        age = commit.get("age")
        if not (isinstance(pub, dict) and isinstance(plain, dict) and isinstance(age, dict)):
            return False
        state = self.load_state()
        if pub.get("publisher_id") != state.get("publisher_id"):
            return bool(pub.get("publisher_id")) and bool(pub.get("signature"))
        expected = self._sign_commit_record(
            publisher_id=str(pub.get("publisher_id", "")),
            batch_id=str(commit.get("batch_id", "")),
            revision=str(commit.get("revision", "")),
            plain_sha256=str(plain.get("sha256", "")),
            ciphertext_sha256=str(age.get("sha256", "")),
            meta_sha256=str(age.get("meta_sha256", "")),
            recip_fp=str(commit.get("recipient_fingerprint", "")),
            generation=int(commit.get("generation", 0)),
        )
        return hmac.compare_digest(expected, str(pub.get("signature", "")))

    def load_state(self) -> dict[str, Any]:
        default: dict[str, Any] = {
            "schema": "fertile-migration-state.v1",
            "publisher_id": "",
            "recipient": "",
            "recipient_fingerprint": "",
            "generation": 0,
            "last_queued_sequence": 0,
            "last_committed_revision": "",
            "last_committed_batch_id": "",
            "last_committed_plain_sha256": "",
            "last_committed_ciphertext_sha256": "",
            "last_committed_ciphertext_bytes": 0,
            "last_synced_at": "",
            "sync_state": "idle",
            "verification_state": "unverified",
            "remote_probed": False,
            "remote_has_snapshot": False,
            "remote_latest_meta": None,
            "remote_plain_restored": None,
            "legacy_bin_snapshots": [],
            "missing_snapshot_report": None,
            "revoked_credentials": [],
            "candidate_batches": {},
            "takeover_report": None,
            "root_confirmation_required": False,
            "root_notice": None,
            "oauth_status": "ok",
            "last_sync_error": "",
        }
        if not os.path.lexists(self.state_path):
            return default
        loaded = decode(read(self.state_path, 256 * 1024))
        return {**default, **loaded}

    def save_state(self, state: dict[str, Any]) -> None:
        if not state.get("publisher_id"):
            state["publisher_id"] = "pub-" + secrets.token_hex(12)
        assert_no_sensitive_leaks(state)
        write(self.state_path, _encode_json(state))

    def load_pending_sync(self) -> dict[str, Any] | None:
        if not os.path.lexists(self.pending_sync_path):
            return None
        return decode(read(self.pending_sync_path, 256 * 1024))

    def save_pending_sync(self, record: dict[str, Any] | None) -> None:
        if record is None:
            self.pending_sync_path.unlink(missing_ok=True)
            sync(self.directory)
            return
        assert_no_sensitive_leaks(record)
        write(self.pending_sync_path, _encode_json(record))

    def _load_notification_rules_store(self) -> dict[str, Any]:
        base = deepcopy(DEFAULT_PLAIN_CONFIG["notification_rules"])
        if os.path.lexists(self.notification_rules_path):
            loaded = decode(read(self.notification_rules_path, MAX_PLAIN_BYTES))
            if isinstance(loaded, dict):
                base.update({k: v for k, v in loaded.items() if k != "schema"})
        if os.path.lexists(self.config.smtp):
            base["smtp_draft_present"] = True
        return base

    def load_plain_config(self) -> dict[str, Any]:
        """Collect authoritative plain config directly from real host business stores."""
        if os.path.lexists(self.plain_path):
            loaded = decode(read(self.plain_path, MAX_PLAIN_BYTES))
            merged = {**deepcopy(DEFAULT_PLAIN_CONFIG), **loaded}
        else:
            merged = deepcopy(DEFAULT_PLAIN_CONFIG)

        # 1. Real risk policies & strategy bindings from DualChannelSubAccountSupervisor
        subaccounts = self.console.strategy.subaccounts
        biz = subaccounts.export_business_risk_and_bindings()
        if biz["risk_store_present"]:
            merged["risk_rules"] = deepcopy(biz["risk_rules"])
            merged["risk_limits"] = deepcopy(biz["risk_limits"])
        if (
            (biz["subaccounts_db_present"] and biz["ledger_healthy"])
            or biz["pending_bindings_store_present"]
        ) and biz["strategy_bindings"]:
            merged["strategy_bindings"] = deepcopy(biz["strategy_bindings"])

        # 2. Real storage budget from production.json
        if self.config.production.exists():
            prod = policy.current(self.config)
            merged["storage_budget"] = {
                "budget_gib": prod["budget_gib"],
                "cache": prod["cache"],
                "history_encryption": policy.effective_history_encryption(self.config, prod),
            }

        # 3. Real research directory mapping from host_research.Manager
        rm = self.console.research_manager
        if os.path.lexists(rm.directories_path):
            merged["research_directories"] = rm.load_directories()

        # 4. Real notification rules store + non-sensitive SMTP draft metadata
        if os.path.lexists(self.notification_rules_path) or os.path.lexists(self.config.smtp):
            merged["notification_rules"] = self._load_notification_rules_store()

        assert_no_sensitive_leaks(merged)
        return merged

    def save_plain_config(
        self,
        plain_update: dict[str, Any],
        *,
        apply_business_stores: bool = True,
    ) -> dict[str, Any]:
        """Validate plain config and persist bidirectionally into real host business stores."""
        check(isinstance(plain_update, dict), "invalid")
        assert_no_sensitive_leaks(plain_update)
        current_plain = self.load_plain_config()
        allowed = set(DEFAULT_PLAIN_CONFIG)
        check(set(plain_update) <= allowed, "invalid")
        merged = {**current_plain, **plain_update}
        assert_no_sensitive_leaks(merged)

        if apply_business_stores:
            # 1. Persist risk_rules, risk_limits, and strategy_bindings into real business stores
            if any(k in plain_update for k in ("risk_rules", "risk_limits", "strategy_bindings")):
                self.console.strategy.subaccounts.apply_business_risk_and_bindings(
                    risk_rules=merged["risk_rules"]
                    if isinstance(merged.get("risk_rules"), dict)
                    else {},
                    risk_limits=merged["risk_limits"]
                    if isinstance(merged.get("risk_limits"), dict)
                    else {},
                    strategy_bindings=merged["strategy_bindings"]
                    if "strategy_bindings" in plain_update
                    and isinstance(merged.get("strategy_bindings"), list)
                    else None,
                )
            # 2. Persist research directory mapping into host_research business store
            if "research_directories" in plain_update and isinstance(
                merged.get("research_directories"), dict
            ):
                self.console.research_manager.save_directories(merged["research_directories"])
            # 3. Persist notification rules into real notification rules store (never enabling SMTP primary!)
            if "notification_rules" in plain_update and isinstance(
                merged.get("notification_rules"), dict
            ):
                notif_doc = {
                    "schema": "fertile-notification-rules.v1",
                    **deepcopy(merged["notification_rules"]),
                }
                assert_no_sensitive_leaks(notif_doc)
                write(self.notification_rules_path, _encode_json(notif_doc))
            # 4. Keep storage_budget aligned when production.json already exists
            if (
                "storage_budget" in plain_update
                and isinstance(merged.get("storage_budget"), dict)
                and self.config.production.exists()
            ):
                budget_val = merged["storage_budget"].get("budget_gib")
                if isinstance(budget_val, int) and budget_val > 0:
                    prod = policy.current(self.config)
                    if prod.get("budget_gib") != budget_val:
                        prod["budget_gib"] = budget_val
                        self.config.save({"production": prod})

        write(self.plain_path, _encode_json(merged))
        return merged

    def is_blank_host(self) -> bool:
        """True when host has no local credentials/collection/research configured and no committed generation."""
        state = self.load_state()
        if state.get("generation", 0) > 0 or state.get("last_committed_revision"):
            return False
        has_any_secret = any(
            os.path.lexists(p)
            for p in (
                self.config.ib,
                self.config.databento,
                self.config.theta,
                self.config.smtp,
                self.config.production,
                self.directory / CHANNEL_SECRETS["paper"],
                self.directory / CHANNEL_SECRETS["live"],
                self.directory / "research-dispatcher.json",
            )
        )
        return not has_any_secret

    def has_existing_local_config(self) -> bool:
        return not self.is_blank_host()

    # ------------------------------------------------------------------
    # Payload extraction from current local host state
    # ------------------------------------------------------------------

    def extract_local_payload(
        self,
        *,
        revision: str,
        batch_id: str,
        revoked: list[str] | None = None,
    ) -> dict[str, Any]:
        """Collect all migratable sensitive credentials, per-product collection params, and Colab CU params."""
        ibkr_channels: dict[str, Any] = {}
        for ch in ("paper", "live"):
            p = self.directory / CHANNEL_SECRETS[ch]
            if os.path.lexists(p):
                read(p, 8192)
                cfg = load_ibkr(self.root, channel=ch)
                ibkr_channels[ch] = {
                    "mode": cfg.mode,
                    "account": cfg.allowed_account,
                    "username": cfg.values["IBKR_USERNAME"],
                    "password": cfg.values["IBKR_PASSWORD"],
                }
        ibkr_legacy = None
        if os.path.lexists(self.config.ib):
            read(self.config.ib, 8192)
            lcfg = load_ibkr(self.root)
            ibkr_legacy = {
                "mode": lcfg.mode,
                "account": lcfg.allowed_account,
                "username": lcfg.values["IBKR_USERNAME"],
                "password": lcfg.values["IBKR_PASSWORD"],
            }
        databento_key = (
            read(self.config.databento, 4096).decode()
            if os.path.lexists(self.config.databento)
            else None
        )
        theta_key = None
        if os.path.lexists(self.config.theta):
            raw = read(self.config.theta, 4096)
            theta_key = raw.decode().removeprefix("THETADATA_API_KEY=").rstrip("\n")
        smtp_draft = (
            decode(read(self.config.smtp, 8192)) if os.path.lexists(self.config.smtp) else None
        )

        collection: dict[str, Any] = {}
        if self.config.production.exists():
            prod = policy.current(self.config)
            collection = {k: deepcopy(v) for k, v in prod.items()}

        research_v4: dict[str, Any] = {}
        rm = self.console.research_manager
        rprof = rm.profile()
        if rprof:
            desired_enabled = bool(
                rprof.get("console_revision")
                and rm.enabled.exists()
                and read(rm.enabled).decode() == rprof.get("console_revision")
                and not os.path.lexists(rm.pause)
            )
            research_v4 = {
                "colab_account_email": rprof.get("colab_account_email", ""),
                "cu_budget_limit": rprof.get("cu_budget_limit", ""),
                "low_cu_threshold": rprof.get("low_cu_threshold", ""),
                "max_concurrent_sessions": rprof.get("max_concurrent_sessions", 1),
                "dispatch_choice": "enabled" if desired_enabled else "paused",
            }
            grant_path = self.directory / "research-dispatcher-policy.json"
            if grant_path.is_file():
                research_v4["policy_grant"] = decode(read(grant_path, 32768))

        state = self.load_state()
        revoked_list = sorted(set(state.get("revoked_credentials", [])) | set(revoked or ()))
        payload: dict[str, Any] = {
            "schema": AGE_PAYLOAD_SCHEMA,
            "payload_version": PAYLOAD_VERSION,
            "revision": revision,
            "batch_id": batch_id,
            "created_at": _utc_now(),
            "credentials": {
                "ibkr_channels": ibkr_channels,
                "ibkr_legacy": ibkr_legacy,
                "ibkr_market_channel": self.config.market_channel,
                "databento": databento_key,
                "theta": theta_key,
                "smtp": smtp_draft,
                "revoked": revoked_list,
            },
            "collection": collection,
            "research_v4": research_v4,
        }
        validate_age_payload_v2(payload)
        return payload

    def build_plain_document(
        self, *, revision: str, batch_id: str, generation: int
    ) -> dict[str, Any]:
        state = self.load_state()
        plain = self.load_plain_config()
        doc = {
            "schema": PLAIN_SCHEMA,
            "layout_version": LAYOUT_VERSION,
            "revision": revision,
            "batch_id": batch_id,
            "generation": generation,
            "publisher_id": state.get("publisher_id", ""),
            "committed_at": _utc_now(),
            **plain,
        }
        assert_no_sensitive_leaks(doc)
        return doc

    # ------------------------------------------------------------------
    # Drive I/O with mandatory remote readback verification
    # ------------------------------------------------------------------

    def _drive_cat_optional(self, remote_rel: str, *, limit: int = MAX_AGE_BYTES) -> bytes | None:
        try:
            raw = self.console.drive.run("cat", "setup:" + remote_rel, "--count", str(limit + 1))
        except Refused as exc:
            if str(exc) in ("oauth_revoked", "drive_permission_denied"):
                raise
            return None
        check(len(raw) <= limit, "snapshot_size")
        return raw

    def _upload_and_verify(
        self,
        remote_rel: str,
        data: bytes,
        *,
        expected_revision: str | None = None,
        expected_batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Upload via rclone and unconditionally read back to verify length, SHA-256, revision, and batch_id."""
        expected_sha = _sha256_hex(data)
        expected_len = len(data)
        check(not drive_write_blocked(self.directory), "migration_unlock_required")
        self.console.drive.run("rcat", "setup:" + remote_rel, body=data)
        readback = self.console.drive.run(
            "cat", "setup:" + remote_rel, "--count", str(max(MAX_AGE_BYTES, expected_len) + 1)
        )
        check(
            len(readback) == expected_len and _sha256_hex(readback) == expected_sha,
            "drive_readback_mismatch",
        )
        if (expected_revision is not None or expected_batch_id is not None) and remote_rel.endswith(
            ".json"
        ):
            parsed = decode(readback)
            if expected_revision is not None:
                check(parsed.get("revision") == expected_revision, "drive_readback_mismatch")
            if expected_batch_id is not None:
                check(parsed.get("batch_id") == expected_batch_id, "drive_readback_mismatch")
        return {"path": remote_rel, "bytes": expected_len, "sha256": expected_sha}

    @staticmethod
    def _validate_batch_object_path(path: Any, batch_id: str, expected_name: str) -> str:
        expected = f"{REMOTE_BATCHES_PREFIX}/{batch_id}/{expected_name}"
        check(isinstance(path, str) and path == expected, "batch_inconsistent")
        return expected

    def _read_remote_commit(self) -> dict[str, Any] | None:
        """Read and validate the single atomic commit pointer if present."""
        raw = self._drive_cat_optional(REMOTE_COMMIT_LATEST, limit=MAX_PLAIN_BYTES)
        if raw is None:
            return None
        commit = decode(raw)
        check(commit.get("schema") == COMMIT_SCHEMA, "version_incompatible")
        check(commit.get("envelope_version") == ENVELOPE_VERSION, "version_incompatible")
        payload_ver = commit.get("payload_version")
        check(
            type(payload_ver) is int and 1 <= payload_ver <= PAYLOAD_VERSION,
            "version_incompatible",
        )
        batch_id = commit.get("batch_id")
        revision = commit.get("revision")
        check(
            isinstance(batch_id, str)
            and bool(re.fullmatch(r"[A-Za-z0-9._-]{3,80}", batch_id))
            and isinstance(revision, str)
            and bool(revision),
            "batch_inconsistent",
        )
        assert isinstance(batch_id, str)
        plain_ref = commit.get("plain")
        age_ref = commit.get("age")
        check(isinstance(plain_ref, dict) and isinstance(age_ref, dict), "batch_inconsistent")
        assert isinstance(plain_ref, dict) and isinstance(age_ref, dict)
        self._validate_batch_object_path(plain_ref.get("path"), batch_id, "plain.json")
        self._validate_batch_object_path(age_ref.get("path"), batch_id, "age.bin")
        self._validate_batch_object_path(age_ref.get("meta_path"), batch_id, "age-meta.json")
        check(
            isinstance(plain_ref.get("sha256"), str)
            and type(plain_ref.get("bytes")) is int
            and plain_ref["bytes"] > 0
            and isinstance(age_ref.get("sha256"), str)
            and type(age_ref.get("bytes")) is int
            and age_ref["bytes"] > 0
            and isinstance(age_ref.get("meta_sha256"), str)
            and type(age_ref.get("meta_bytes")) is int
            and age_ref["meta_bytes"] > 0,
            "batch_inconsistent",
        )
        assert_no_sensitive_leaks(commit)
        check(self.verify_commit_record(commit), "publisher_untrusted")
        return commit

    def _read_remote_latest_age_meta(self) -> dict[str, Any] | None:
        raw = self._drive_cat_optional(REMOTE_AGE_LATEST, limit=MAX_PLAIN_BYTES)
        if raw is None:
            return None
        meta = decode(raw)
        check(meta.get("schema") == AGE_ENVELOPE_SCHEMA, "version_incompatible")
        assert_no_sensitive_leaks(meta)
        return meta

    def _read_remote_latest_plain_raw(self) -> tuple[bytes, dict[str, Any]] | None:
        raw = self._drive_cat_optional(REMOTE_PLAIN_LATEST, limit=MAX_PLAIN_BYTES)
        if raw is None:
            return None
        doc = decode(raw)
        check(doc.get("schema") == PLAIN_SCHEMA, "version_incompatible")
        assert_no_sensitive_leaks(doc)
        return raw, doc

    def _read_remote_head_summary(self) -> dict[str, Any] | None:
        """Read current remote head metadata (atomic commit pointer first, legacy fallback second)."""
        commit = self._read_remote_commit()
        if commit is not None:
            return {
                "source": "commit",
                "batch_id": str(commit["batch_id"]),
                "revision": str(commit["revision"]),
                "generation": int(commit.get("generation", 0)),
                "plain_sha256": str(commit["plain"]["sha256"]),
                "ciphertext_sha256": str(commit["age"]["sha256"]),
                "ciphertext_bytes": int(commit["age"]["bytes"]),
                "recipient_fingerprint": str(commit.get("recipient_fingerprint", "")),
                "commit": commit,
            }
        legacy_meta = self._read_remote_latest_age_meta()
        if legacy_meta is not None:
            return {
                "source": "legacy",
                "batch_id": str(legacy_meta.get("batch_id", "")),
                "revision": str(legacy_meta.get("revision", "")),
                "generation": int(legacy_meta.get("generation", 0)),
                "plain_sha256": str(legacy_meta.get("plain_sha256", "")),
                "ciphertext_sha256": str(legacy_meta.get("ciphertext_sha256", "")),
                "ciphertext_bytes": int(legacy_meta.get("ciphertext_bytes", 0)),
                "recipient_fingerprint": str(legacy_meta.get("recipient_fingerprint", "")),
                "meta": legacy_meta,
            }
        return None

    def _load_consistent_remote_batch(self) -> dict[str, Any] | None:
        """Load a guaranteed-consistent (plain + age meta + age path) batch from remote Drive.
        Primary path trusts ONLY a single config/migration/commit.json with exact batch_id & SHA-256 matches.
        Legacy drives without commit.json must still pass strict batch_id/revision/plain_sha256 consistency
        or are explicitly rejected with Refused('cross_batch_inconsistent').
        """
        commit = self._read_remote_commit()
        if commit is not None:
            batch_id = str(commit["batch_id"])
            revision = str(commit["revision"])
            plain_ref = commit["plain"]
            age_ref = commit["age"]

            plain_raw = self._drive_cat_optional(plain_ref["path"], limit=MAX_PLAIN_BYTES)
            check(plain_raw is not None, "batch_inconsistent")
            assert plain_raw is not None
            check(
                len(plain_raw) == plain_ref["bytes"]
                and _sha256_hex(plain_raw) == plain_ref["sha256"],
                "batch_inconsistent",
            )
            plain_doc = decode(plain_raw)
            check(plain_doc.get("schema") == PLAIN_SCHEMA, "version_incompatible")
            check(
                plain_doc.get("batch_id") == batch_id and plain_doc.get("revision") == revision,
                "batch_inconsistent",
            )
            assert_no_sensitive_leaks(plain_doc)

            meta_raw = self._drive_cat_optional(age_ref["meta_path"], limit=MAX_PLAIN_BYTES)
            check(meta_raw is not None, "batch_inconsistent")
            assert meta_raw is not None
            check(
                len(meta_raw) == age_ref["meta_bytes"]
                and _sha256_hex(meta_raw) == age_ref["meta_sha256"],
                "batch_inconsistent",
            )
            meta = decode(meta_raw)
            check(meta.get("schema") == AGE_ENVELOPE_SCHEMA, "version_incompatible")
            check(meta.get("envelope_version") == ENVELOPE_VERSION, "version_incompatible")
            payload_ver = meta.get("payload_version")
            check(
                type(payload_ver) is int and 1 <= payload_ver <= PAYLOAD_VERSION,
                "version_incompatible",
            )
            check(
                meta.get("batch_id") == batch_id
                and meta.get("revision") == revision
                and meta.get("plain_sha256") == plain_ref["sha256"]
                and meta.get("ciphertext_sha256") == age_ref["sha256"]
                and meta.get("ciphertext_bytes") == age_ref["bytes"]
                and meta.get("recipient_fingerprint") == commit.get("recipient_fingerprint"),
                "batch_inconsistent",
            )
            assert_no_sensitive_leaks(meta)
            check(self.verify_publisher_record(meta), "publisher_untrusted")
            return {
                "source": "commit",
                "commit": commit,
                "plain": plain_doc,
                "meta": meta,
                "age_path": str(age_ref["path"]),
            }

        # Legacy fallback (drives written before single commit.json existed):
        # STRICT consistency verification between plain/latest.json and age/latest.json!
        plain_pair = self._read_remote_latest_plain_raw()
        legacy_meta = self._read_remote_latest_age_meta()
        if plain_pair is None and legacy_meta is None:
            return None
        if plain_pair is not None and legacy_meta is not None:
            plain_raw, plain_doc = plain_pair
            check(
                plain_doc.get("batch_id") == legacy_meta.get("batch_id")
                and plain_doc.get("revision") == legacy_meta.get("revision")
                and (
                    not legacy_meta.get("plain_sha256")
                    or _sha256_hex(plain_raw) == legacy_meta.get("plain_sha256")
                ),
                "cross_batch_inconsistent",
                details=[
                    {
                        "field": "batch_id",
                        "label": "远端配置批次一致性",
                        "reason": (
                            f"远端普通配置批次（{plain_doc.get('batch_id')}）与加密快照批次"
                            f"（{legacy_meta.get('batch_id')}）不一致，已拒绝跨批次拼装恢复。"
                        ),
                        "suggestion": "请先在旧机完成待同步重试发布完整批次后再在目标机重试。",
                    }
                ],
            )
            return {
                "source": "legacy",
                "commit": None,
                "plain": plain_doc,
                "meta": legacy_meta,
                "age_path": f"{REMOTE_AGE_REV_PREFIX}/{legacy_meta['revision']}.age",
            }
        if plain_pair is not None:
            return {
                "source": "legacy",
                "commit": None,
                "plain": plain_pair[1],
                "meta": None,
                "age_path": None,
            }
        assert legacy_meta is not None
        return {
            "source": "legacy",
            "commit": None,
            "plain": None,
            "meta": legacy_meta,
            "age_path": f"{REMOTE_AGE_REV_PREFIX}/{legacy_meta['revision']}.age",
        }

    def _publish_atomic_batch(
        self,
        *,
        batch_id: str,
        revision: str,
        generation: int,
        plain_bytes: bytes,
        ciphertext: bytes,
        meta_bytes: bytes,
        meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Upload immutable batch objects with mandatory readback, then atomically publish commit.json LAST."""
        plain_rel = f"{REMOTE_BATCHES_PREFIX}/{batch_id}/plain.json"
        age_rel = f"{REMOTE_BATCHES_PREFIX}/{batch_id}/age.bin"
        meta_rel = f"{REMOTE_BATCHES_PREFIX}/{batch_id}/age-meta.json"

        plain_info = self._upload_and_verify(
            plain_rel, plain_bytes, expected_revision=revision, expected_batch_id=batch_id
        )
        age_info = self._upload_and_verify(age_rel, ciphertext)
        meta_info = self._upload_and_verify(
            meta_rel, meta_bytes, expected_revision=revision, expected_batch_id=batch_id
        )

        pub = meta.get("publisher") or {}
        pub_id = str(pub.get("publisher_id", ""))
        commit_sig = self._sign_commit_record(
            publisher_id=pub_id,
            batch_id=batch_id,
            revision=revision,
            plain_sha256=plain_info["sha256"],
            ciphertext_sha256=age_info["sha256"],
            meta_sha256=meta_info["sha256"],
            recip_fp=str(meta["recipient_fingerprint"]),
            generation=generation,
        )
        commit_doc: dict[str, Any] = {
            "schema": COMMIT_SCHEMA,
            "layout_version": int(meta.get("layout_version", LAYOUT_VERSION)),
            "envelope_version": int(meta.get("envelope_version", ENVELOPE_VERSION)),
            "payload_version": int(meta.get("payload_version", PAYLOAD_VERSION)),
            "batch_id": batch_id,
            "revision": revision,
            "parent_revision": str(meta.get("parent_revision", "")),
            "generation": generation,
            "recipient_fingerprint": str(meta["recipient_fingerprint"]),
            "verification_state": str(meta.get("verification_state", "ciphertext_verified")),
            "committed_at": _utc_now(),
            "plain": {
                "path": plain_rel,
                "sha256": plain_info["sha256"],
                "bytes": plain_info["bytes"],
            },
            "age": {
                "path": age_rel,
                "sha256": age_info["sha256"],
                "bytes": age_info["bytes"],
                "meta_path": meta_rel,
                "meta_sha256": meta_info["sha256"],
                "meta_bytes": meta_info["bytes"],
            },
            "publisher": {
                "publisher_id": pub_id,
                "signature": commit_sig,
            },
        }
        assert_no_sensitive_leaks(commit_doc)
        # Single atomic commit pointer write & readback verification (ONLY mutable pointer!)
        self._upload_and_verify(
            REMOTE_COMMIT_LATEST,
            _encode_json(commit_doc),
            expected_revision=revision,
            expected_batch_id=batch_id,
        )
        # Defense-in-depth (#311 Recheck #5): if an upgraded root manifest.json with
        # previous_committed exists, record this post-switch config/revocation commit too.
        try:
            manifest_raw = self._drive_cat_optional("manifest.json", limit=MAX_AGE_BYTES)
            if manifest_raw is not None:
                manifest_doc = decode(manifest_raw)
                if (
                    isinstance(manifest_doc, dict)
                    and manifest_doc.get("schema") == "fertile-drive-manifest.v1"
                    and isinstance(manifest_doc.get("previous_committed"), dict)
                ):
                    writes = list(manifest_doc.get("post_switch_writes") or [])
                    writes.append(
                        {
                            "kind": "config_or_revocation_commit",
                            "path": REMOTE_COMMIT_LATEST,
                            "batch_id": batch_id,
                            "revision": revision,
                            "revoked_credentials": list(meta.get("revoked_credentials") or []),
                            "recorded_at": _utc_now(),
                        }
                    )
                    manifest_doc["post_switch_writes"] = writes
                    self._upload_and_verify("manifest.json", _encode_json(manifest_doc))
        except Exception:
            pass
        return commit_doc

    # ------------------------------------------------------------------
    # Recipient binding & rotation (Section 1: "备份与恢复页面状态")
    # ------------------------------------------------------------------

    def bind_recipient(
        self,
        recipient: str,
        *,
        rotate: bool = False,
        confirm_rotate: bool = False,
    ) -> dict[str, Any]:
        """Bind or rotate the host's pinned age public key. Never overwrites from untrusted remote."""
        clean = validate_age_recipient(recipient)
        fp = recipient_fingerprint(clean)
        state = self.load_state()
        if state.get("recipient") and state["recipient"] != clean:
            check(rotate and confirm_rotate, "recipient_rotate_confirm")
        if self.is_blank_host() and state.get("remote_has_snapshot"):
            raise Refused("remote_snapshot_pending_unlock")
        state["recipient"] = clean
        state["recipient_fingerprint"] = fp
        if not state.get("publisher_id"):
            state["publisher_id"] = "pub-" + secrets.token_hex(12)
        self.save_state(state)
        sync_result = None
        if self.console.drive.path.exists() and not self.is_blank_host():
            sync_result = self.sync_after_mutation("bind_recipient")
        return {
            "recipient": clean,
            "recipient_fingerprint": fp,
            "sync": sync_result,
        }

    # ------------------------------------------------------------------
    # Automatic incremental sync on mutation + pending_sync durability
    # ------------------------------------------------------------------

    def _prepare_sync_artifacts(
        self,
        *,
        batch_id: str,
        revision: str,
        generation: int,
        payload: dict[str, Any],
        plain_doc: dict[str, Any],
        recipient: str,
        reuse_ciphertext: tuple[bytes, str] | None = None,
        verification_state: str = "ciphertext_verified",
    ) -> tuple[bytes, bytes, dict[str, Any]]:
        plain_bytes = _encode_json(plain_doc)
        check(len(plain_bytes) <= MAX_PLAIN_BYTES, "snapshot_size")
        validate_age_payload_v2(payload)
        if reuse_ciphertext is not None:
            ciphertext, expected_sha = reuse_ciphertext
            check(_sha256_hex(ciphertext) == expected_sha, "ciphertext_corrupted")
        else:
            ciphertext = age_encrypt(_encode_json(payload), recipient)
        check(len(ciphertext) <= MAX_AGE_BYTES, "snapshot_size")
        ct_sha = _sha256_hex(ciphertext)
        ct_len = len(ciphertext)
        fp = recipient_fingerprint(recipient)
        state = self.load_state()
        pub_id = state.get("publisher_id") or ("pub-" + secrets.token_hex(12))
        if not state.get("publisher_id"):
            state["publisher_id"] = pub_id
            self.save_state(state)
        sig = self._sign_publisher_record(
            publisher_id=pub_id,
            batch_id=batch_id,
            revision=revision,
            ciphertext_sha256=ct_sha,
            recip_fp=fp,
            generation=generation,
        )
        # Detached metadata: ONLY non-sensitive version, revision, digest, fingerprint & trusted publisher record!
        meta = {
            "schema": AGE_ENVELOPE_SCHEMA,
            "layout_version": LAYOUT_VERSION,
            "envelope_version": ENVELOPE_VERSION,
            "payload_version": payload["payload_version"],
            "batch_id": batch_id,
            "revision": revision,
            "parent_revision": state.get("last_committed_revision", ""),
            "generation": generation,
            "ciphertext_sha256": ct_sha,
            "ciphertext_bytes": ct_len,
            "plain_sha256": _sha256_hex(plain_bytes),
            "recipient_fingerprint": fp,
            "verification_state": verification_state,
            "revoked_credentials": list(payload["credentials"].get("revoked", [])),
            "publisher": {
                "publisher_id": pub_id,
                "signature": sig,
            },
            "created_at": _utc_now(),
        }
        assert_no_sensitive_leaks(meta)
        return plain_bytes, ciphertext, meta

    def sync_after_mutation(
        self,
        reason: str,
        *,
        revoked: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Generate & sync plain + age bundle immediately on any credential/collection/Colab change."""
        state = self.load_state()
        if revoked:
            merged_revoked = sorted(set(state.get("revoked_credentials", [])) | set(revoked))
            state["revoked_credentials"] = merged_revoked
            if not dry_run:
                self.save_state(state)

        # Blank host must NEVER push default config to Drive!
        if self.is_blank_host():
            return {
                "synced": False,
                "state": "blocked_blank_host",
                "reason": "blank_host_write_blocked",
            }
        if not self.console.drive.path.exists():
            return {"synced": False, "state": "no_drive", "reason": "drive_not_connected"}
        if not state.get("recipient"):
            return {"synced": False, "state": "recipient_unbound", "reason": "recipient_unbound"}

        revision = (
            f"rev-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"
        )
        batch_id = f"batch-{secrets.token_hex(8)}"
        next_gen = int(state.get("generation", 0)) + 1
        next_seq = int(state.get("last_queued_sequence", 0)) + 1

        payload = self.extract_local_payload(
            revision=revision,
            batch_id=batch_id,
            revoked=state.get("revoked_credentials", []),
        )
        plain_doc = self.build_plain_document(
            revision=revision, batch_id=batch_id, generation=next_gen
        )
        plain_bytes, ciphertext, meta = self._prepare_sync_artifacts(
            batch_id=batch_id,
            revision=revision,
            generation=next_gen,
            payload=payload,
            plain_doc=plain_doc,
            recipient=state["recipient"],
        )
        if dry_run:
            return {
                "synced": False,
                "dry_run": True,
                "revision": revision,
                "batch_id": batch_id,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "plain_sha256": meta["plain_sha256"],
            }

        # Save the exact ordinary projection used by the offline upgrade reader.
        # Keep the proof with the staged bytes. Rebuilding on retry could bless a
        # credential lost between staging and successful upload.
        write(self.plain_path, _encode_json({k: plain_doc[k] for k in DEFAULT_PLAIN_CONFIG}))
        # Persist pending_sync atomically BEFORE network I/O so crash/offline never drops a revision
        staged_dir = private_dir(self.candidates_dir)
        plain_stage = staged_dir / f"{revision}.plain.json"
        age_stage = staged_dir / f"{revision}.age"
        meta_stage = staged_dir / f"{revision}.meta.json"
        write(plain_stage, plain_bytes)
        write(age_stage, ciphertext)
        write(meta_stage, _encode_json(meta))
        pending_record = {
            "schema": "fertile-pending-sync.v1",
            "reason": reason,
            "is_candidate": False,
            "local_config_proof": local_config_proof(payload, plain_doc, meta),
            "batch_id": batch_id,
            "revision": revision,
            "generation": next_gen,
            "sequence": next_seq,
            "state": "pending_sync",
            "plain_stage": plain_stage.name,
            "age_stage": age_stage.name,
            "meta_stage": meta_stage.name,
            "plain_sha256": meta["plain_sha256"],
            "ciphertext_sha256": meta["ciphertext_sha256"],
            "ciphertext_bytes": meta["ciphertext_bytes"],
            "created_at": meta["created_at"],
        }
        state["last_queued_sequence"] = next_seq
        state["sync_state"] = "pending_sync"
        state["last_sync_error"] = ""
        self.save_state(state)
        self.save_pending_sync(pending_record)

        return self._execute_pending_sync(pending_record)

    def _execute_pending_sync(self, pending: dict[str, Any]) -> dict[str, Any]:
        """Execute upload + mandatory remote readback verification for a pending sync record."""
        if self.is_blank_host():
            return {
                "synced": False,
                "state": "blocked_blank_host",
                "reason": "blank_host_write_blocked",
            }
        state = self.load_state()
        staged_dir = private_dir(self.candidates_dir)
        plain_bytes = read(staged_dir / pending["plain_stage"], MAX_PLAIN_BYTES)
        ciphertext = read(staged_dir / pending["age_stage"], MAX_AGE_BYTES)
        meta_bytes = read(staged_dir / pending["meta_stage"], MAX_PLAIN_BYTES)
        meta = decode(meta_bytes)

        # Protect against stale retry overwriting a newer queued or committed revision!
        pending_seq = int(pending.get("sequence", 0))
        latest_seq = int(state.get("last_queued_sequence", 0))
        stale_by_sequence = (
            not pending.get("is_candidate") and pending_seq > 0 and pending_seq < latest_seq
        )
        stale_by_generation = (
            not pending.get("is_candidate")
            and int(pending["generation"]) <= int(state.get("generation", 0))
            and bool(state.get("last_committed_revision"))
            and state["last_committed_revision"] != pending["revision"]
        )
        if stale_by_sequence or stale_by_generation:
            current_pending = self.load_pending_sync()
            if current_pending and current_pending.get("revision") == pending.get("revision"):
                self.save_pending_sync(None)
            return {
                "synced": False,
                "state": "superseded",
                "revision": pending["revision"],
                "active_revision": state.get("last_committed_revision", ""),
            }

        try:
            # Dual-host concurrent conflict check before committing single commit pointer
            if not pending.get("is_candidate"):
                remote_head = self._read_remote_head_summary()
                if remote_head is not None:
                    remote_rev = remote_head.get("revision", "")
                    remote_gen = int(remote_head.get("generation", 0))
                    local_rev = state.get("last_committed_revision", "")
                    local_gen = int(state.get("generation", 0))
                    if remote_rev and (
                        (local_rev and remote_rev != local_rev)
                        or (not local_rev and remote_gen >= local_gen)
                    ):
                        state["sync_state"] = "conflict"
                        state["last_sync_error"] = "remote_conflict"
                        if remote_head.get("meta"):
                            state["remote_latest_meta"] = remote_head["meta"]
                        self.save_state(state)
                        raise Refused("remote_conflict")

            rev = pending["revision"]
            batch_id = pending["batch_id"]
            if pending.get("is_candidate"):
                base = f"{REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
                self._upload_and_verify(
                    f"{base}/plain.json",
                    plain_bytes,
                    expected_revision=rev,
                    expected_batch_id=batch_id,
                )
                self._upload_and_verify(f"{base}/bundle.age", ciphertext)
                self._upload_and_verify(
                    f"{base}/bundle.meta.json",
                    meta_bytes,
                    expected_revision=rev,
                    expected_batch_id=batch_id,
                )
                pending["state"] = "uploaded_verified"
                pending["verified_at"] = _utc_now()
                self.save_pending_sync(None)
                batches = dict(state.get("candidate_batches") or {})
                batches[batch_id] = {
                    "schema": CANDIDATE_INDEX_SCHEMA,
                    "batch_id": batch_id,
                    "revision": rev,
                    "generation": pending["generation"],
                    "state": "uploaded_verified",
                    "remote_base": base,
                    "local_config_proof": pending.get("local_config_proof", ""),
                    "plain_sha256": pending["plain_sha256"],
                    "ciphertext_sha256": pending["ciphertext_sha256"],
                    "ciphertext_bytes": pending["ciphertext_bytes"],
                    "verification_state": meta.get("verification_state", "ciphertext_verified"),
                    "verified_at": pending["verified_at"],
                }
                state["candidate_batches"] = batches
                state["sync_state"] = "uploaded_verified"
                state["last_sync_error"] = ""
                self.save_state(state)
                return {
                    "synced": True,
                    "state": "uploaded_verified",
                    "is_candidate": True,
                    "batch_id": batch_id,
                    "revision": rev,
                    "ciphertext_sha256": pending["ciphertext_sha256"],
                    "plain_sha256": pending["plain_sha256"],
                }

            # Atomic release: write & readback-verify immutable batch objects, then commit.json LAST!
            self._publish_atomic_batch(
                batch_id=batch_id,
                revision=rev,
                generation=int(pending["generation"]),
                plain_bytes=plain_bytes,
                ciphertext=ciphertext,
                meta_bytes=meta_bytes,
                meta=meta,
            )

            state["generation"] = int(pending["generation"])
            state["last_committed_revision"] = rev
            state["local_config_proof"] = pending.get("local_config_proof", "")
            state["last_committed_batch_id"] = batch_id
            state["last_committed_plain_sha256"] = pending["plain_sha256"]
            state["last_committed_ciphertext_sha256"] = pending["ciphertext_sha256"]
            state["last_committed_ciphertext_bytes"] = pending["ciphertext_bytes"]
            state["last_synced_at"] = _utc_now()
            state["sync_state"] = "active"
            state["verification_state"] = meta.get("verification_state", "ciphertext_verified")
            state["remote_probed"] = True
            state["remote_has_snapshot"] = True
            state["remote_latest_meta"] = meta
            state["last_sync_error"] = ""
            state["oauth_status"] = "ok"
            self.save_state(state)
            self.save_pending_sync(None)
            # Clean staged files after verified commit
            for fname in (pending["plain_stage"], pending["age_stage"], pending["meta_stage"]):
                (staged_dir / fname).unlink(missing_ok=True)
            return {
                "synced": True,
                "state": "active",
                "batch_id": batch_id,
                "revision": rev,
                "generation": state["generation"],
                "ciphertext_sha256": pending["ciphertext_sha256"],
                "plain_sha256": pending["plain_sha256"],
            }
        except Refused as exc:
            err = str(exc)
            if err == "oauth_revoked":
                state["oauth_status"] = "revoked"
            state["sync_state"] = "conflict" if err == "remote_conflict" else "pending_sync"
            state["last_sync_error"] = err
            self.save_state(state)
            if err == "remote_conflict":
                raise
            return {
                "synced": False,
                "state": "pending_sync",
                "error": err,
                "batch_id": pending["batch_id"],
                "revision": pending["revision"],
            }

    def retry_pending_sync(self) -> dict[str, Any]:
        """Idempotently resume an interrupted or offline pending sync without overwriting newer revisions."""
        if self.is_blank_host():
            return {
                "synced": False,
                "state": "blocked_blank_host",
                "reason": "blank_host_write_blocked",
            }
        pending = self.load_pending_sync()
        if pending is None:
            state = self.load_state()
            return {
                "synced": state.get("sync_state") == "active",
                "state": state.get("sync_state", "idle"),
                "revision": state.get("last_committed_revision", ""),
            }
        return self._execute_pending_sync(pending)

    def _drive_format_write_blocked(self) -> bool:
        return drive_write_blocked(self.directory)

    def auto_retry_pending_sync(self) -> dict[str, Any] | None:
        """Background/startup automatic idempotent resume when network returns. Never writes from blank host, pending takeover, or over conflicts."""
        if (
            self.is_blank_host()
            or self._drive_format_write_blocked()
            or not self.console.drive.path.exists()
        ):
            return None
        pending = self.load_pending_sync()
        if pending is None:
            return None
        state = self.load_state()
        if state.get("sync_state") == "conflict":
            return None
        try:
            return self._execute_pending_sync(pending)
        except Refused:
            return None

    # ------------------------------------------------------------------
    # #311 Reusable Candidate Local-Generate-and-Sync & Batch Commit API
    # ------------------------------------------------------------------

    def sync_candidate_config(
        self,
        *,
        batch_id: str,
        payload: dict[str, Any],
        plain_config: dict[str, Any] | None = None,
        from_version: int = PAYLOAD_VERSION,
        dry_run: bool = False,
        reuse_ciphertext: tuple[bytes, str] | None = None,
    ) -> dict[str, Any]:
        """Validate, persist candidate + pending_sync, upload to candidate path, and verify readback.
        Candidate is NEVER promoted to latest recovery point until commit_candidate_batch().
        """
        check(
            isinstance(batch_id, str) and bool(re.fullmatch(r"[A-Za-z0-9._-]{3,80}", batch_id)),
            "invalid",
        )
        state = self.load_state()
        check(bool(state.get("recipient")), "age_recipient")
        check(not self.is_blank_host(), "blank_host_write_blocked")

        migrated = (
            migrate_bundle_to_current(payload, from_version, target_version=PAYLOAD_VERSION)
            if from_version != PAYLOAD_VERSION
            else validate_age_payload_v2(deepcopy(payload))
        )
        revision = (
            str(migrated.get("revision"))
            if migrated.get("revision")
            else f"cand-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(6)}"
        )
        migrated["revision"] = revision
        migrated["batch_id"] = batch_id
        next_gen = int(state.get("generation", 0)) + 1

        plain_base = plain_config if plain_config is not None else self.load_plain_config()
        assert_no_sensitive_leaks(plain_base)
        plain_doc = {
            "schema": PLAIN_SCHEMA,
            "layout_version": LAYOUT_VERSION,
            "revision": revision,
            "batch_id": batch_id,
            "generation": next_gen,
            "publisher_id": state.get("publisher_id", ""),
            "committed_at": _utc_now(),
            **plain_base,
        }
        plain_bytes, ciphertext, meta = self._prepare_sync_artifacts(
            batch_id=batch_id,
            revision=revision,
            generation=next_gen,
            payload=migrated,
            plain_doc=plain_doc,
            recipient=state["recipient"],
            reuse_ciphertext=reuse_ciphertext,
            verification_state="ciphertext_verified",
        )
        if dry_run:
            return {
                "dry_run": True,
                "state": "dry_run_valid",
                "batch_id": batch_id,
                "revision": revision,
                "ciphertext_sha256": meta["ciphertext_sha256"],
                "plain_sha256": meta["plain_sha256"],
                "reused_ciphertext": reuse_ciphertext is not None,
            }

        staged_dir = private_dir(self.candidates_dir)
        plain_stage = staged_dir / f"{batch_id}-{revision}.plain.json"
        age_stage = staged_dir / f"{batch_id}-{revision}.age"
        meta_stage = staged_dir / f"{batch_id}-{revision}.meta.json"
        write(plain_stage, plain_bytes)
        write(age_stage, ciphertext)
        write(meta_stage, _encode_json(meta))
        pending_record = {
            "schema": "fertile-pending-sync.v1",
            "reason": "upgrade_candidate",
            "local_config_proof": local_config_proof(migrated, plain_doc, meta),
            "is_candidate": True,
            "batch_id": batch_id,
            "revision": revision,
            "generation": next_gen,
            "state": "pending_sync",
            "plain_stage": plain_stage.name,
            "age_stage": age_stage.name,
            "meta_stage": meta_stage.name,
            "plain_sha256": meta["plain_sha256"],
            "ciphertext_sha256": meta["ciphertext_sha256"],
            "ciphertext_bytes": meta["ciphertext_bytes"],
            "created_at": meta["created_at"],
        }
        self.save_pending_sync(pending_record)
        state["sync_state"] = "pending_sync"
        self.save_state(state)
        return self._execute_pending_sync(pending_record)

    def commit_candidate_batch(self, batch_id: str, expected_revision: str) -> dict[str, Any]:
        """Promote a verified #311 candidate batch atomically via the single commit pointer."""
        state = self.load_state()
        batches = dict(state.get("candidate_batches") or {})
        batch = batches.get(batch_id)
        check(
            isinstance(batch, dict)
            and batch.get("state") == "uploaded_verified"
            and batch.get("revision") == expected_revision,
            "changed",
        )
        assert isinstance(batch, dict)
        base = str(batch["remote_base"])
        plain_bytes = self.console.drive.run(
            "cat", f"setup:{base}/plain.json", "--count", str(MAX_PLAIN_BYTES + 1)
        )
        ciphertext = self.console.drive.run(
            "cat", f"setup:{base}/bundle.age", "--count", str(MAX_AGE_BYTES + 1)
        )
        meta_bytes = self.console.drive.run(
            "cat", f"setup:{base}/bundle.meta.json", "--count", str(MAX_PLAIN_BYTES + 1)
        )
        check(_sha256_hex(plain_bytes) == batch["plain_sha256"], "drive_readback_mismatch")
        check(_sha256_hex(ciphertext) == batch["ciphertext_sha256"], "drive_readback_mismatch")
        meta = decode(meta_bytes)
        check(
            meta.get("batch_id") == batch_id and meta.get("revision") == expected_revision,
            "drive_readback_mismatch",
        )
        # Publish atomically via immutable batch objects + single commit.json pointer LAST!
        self._publish_atomic_batch(
            batch_id=batch_id,
            revision=expected_revision,
            generation=int(batch["generation"]),
            plain_bytes=plain_bytes,
            ciphertext=ciphertext,
            meta_bytes=meta_bytes,
            meta=meta,
        )

        batch["state"] = "active"
        batch["committed_at"] = _utc_now()
        batches[batch_id] = batch
        state["candidate_batches"] = batches
        state["generation"] = int(batch["generation"])
        state["last_committed_revision"] = expected_revision
        state["local_config_proof"] = batch.get("local_config_proof", "")
        state["last_committed_batch_id"] = batch_id
        state["last_committed_plain_sha256"] = batch["plain_sha256"]
        state["last_committed_ciphertext_sha256"] = batch["ciphertext_sha256"]
        state["last_committed_ciphertext_bytes"] = batch["ciphertext_bytes"]
        state["last_synced_at"] = batch["committed_at"]
        state["sync_state"] = "active"
        state["verification_state"] = meta.get("verification_state", "ciphertext_verified")
        state["remote_latest_meta"] = meta
        self.save_state(state)
        return {
            "committed": True,
            "state": "active",
            "batch_id": batch_id,
            "revision": expected_revision,
            "generation": state["generation"],
            "verification_state": state["verification_state"],
        }

    def upgrade_local_with_pubkey(
        self,
        *,
        batch_id: str,
        from_version: int,
        to_version: int = PAYLOAD_VERSION,
        dry_run: bool = False,
        local_payload_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Hot-upgrade encrypted bundle using ONLY the pinned age public key (no private key needed!)."""
        state = self.load_state()
        committed_fp = state.get("recipient_fingerprint", "")
        local_rev = state.get("last_committed_revision", "")
        remote_meta = state.get("remote_latest_meta") or {}
        committed_rev = str(remote_meta.get("revision") or local_rev)
        local_complete = local_payload_override is not None
        if not local_complete and not self.is_blank_host():
            from drive_migration import HostDriveAdapter, inspect_local_host_config_state

            local_complete = inspect_local_host_config_state(
                self.root, backend=HostDriveAdapter(self.console.drive, readonly=True)
            )["local_config_complete"]
        decision = plan_upgrade_encryption_action(
            from_layout_version=int(remote_meta.get("layout_version", LAYOUT_VERSION)),
            to_layout_version=LAYOUT_VERSION,
            from_payload_version=from_version,
            to_payload_version=to_version,
            committed_recipient_fingerprint=committed_fp,
            target_recipient_fingerprint=committed_fp,
            local_config_complete=local_complete,
            local_revision=local_rev,
            committed_revision=committed_rev,
        )
        if decision["action"] == "require_holder_unlock":
            raise Refused(
                "require_holder_unlock",
                details=[{"field": "identity", "reason": decision["reason"]}],
            )
        base_payload = (
            deepcopy(local_payload_override)
            if local_payload_override is not None
            else self.extract_local_payload(
                revision="",
                batch_id=batch_id,
                revoked=state.get("revoked_credentials", []),
            )
        )
        migrated = migrate_bundle_to_current(base_payload, from_version, target_version=to_version)
        result = self.sync_candidate_config(
            batch_id=batch_id,
            payload=migrated,
            from_version=to_version,
            dry_run=dry_run,
        )
        return {**result, "decision": decision}

    # ------------------------------------------------------------------
    # Step 1: Remote probe & automatic plain-config restore
    # ------------------------------------------------------------------

    def probe_and_restore_plain(self, layout: dict[str, Any] | None = None) -> dict[str, Any]:
        """Probe remote Drive after rclone import; auto-restore consistent plain config into real business stores."""
        state = self.load_state()
        state["remote_probed"] = True
        state["oauth_status"] = "ok"

        root_notice = (layout or {}).get("root_notice")
        layout_mode = (layout or {}).get("layout_mode", "standard")
        state["root_notice"] = root_notice
        state["root_confirmation_required"] = layout_mode in (
            "legacy_config",
            "legacy_data",
            "ambiguous",
        )

        # Probe legacy .bin snapshots safely
        legacy_bins: list[str] = []
        try:
            legacy_bins = self.console.drive.listing()
        except Refused as exc:
            if str(exc) in ("oauth_revoked", "drive_permission_denied"):
                state["oauth_status"] = "revoked" if str(exc) == "oauth_revoked" else "denied"
                self.save_state(state)
                raise
            legacy_bins = []
        state["legacy_bin_snapshots"] = legacy_bins

        dirs_map = (layout or {}).get("directories")
        config_absent = (
            layout_mode == "standard"
            and isinstance(dirs_map, dict)
            and bool(dirs_map)
            and (
                not isinstance(dirs_map.get("config"), dict)
                or dirs_map["config"].get("status") in ("missing", "empty")
            )
        )
        batch = None if config_absent else self._load_consistent_remote_batch()
        remote_plain = batch["plain"] if batch is not None else None
        remote_meta = batch["meta"] if batch is not None else None

        plain_restored: dict[str, Any] | None = None
        if remote_plain is not None:
            # Auto-restore non-sensitive plain config immediately into real business stores in Step 1!
            plain_fields = {k: remote_plain[k] for k in DEFAULT_PLAIN_CONFIG if k in remote_plain}
            assert_no_sensitive_leaks(plain_fields)
            self.save_plain_config(plain_fields, apply_business_stores=True)
            bindings_count = len(plain_fields.get("strategy_bindings") or [])
            plain_restored = {
                "revision": remote_plain.get("revision", ""),
                "batch_id": remote_plain.get("batch_id", ""),
                "risk_rules_count": len(plain_fields.get("risk_rules") or {}),
                "risk_limits_count": len(plain_fields.get("risk_limits") or {}),
                "strategy_bindings_count": bindings_count,
                "strategy_bindings_status": (
                    "pending_broker_association" if bindings_count > 0 else "none"
                ),
                "storage_budget": plain_fields.get("storage_budget"),
                "research_directories": plain_fields.get("research_directories"),
                "notification_rules": plain_fields.get("notification_rules"),
            }

        state["remote_has_snapshot"] = remote_meta is not None
        state["remote_latest_meta"] = remote_meta
        state["remote_plain_restored"] = plain_restored

        pending_unlock: list[str] = []
        missing_snapshot_report: dict[str, Any] | None = None
        if remote_meta is not None:
            pending_unlock = [
                "IBKR Paper / Live 双通道凭据与只读行情通道",
                "Databento / ThetaData API Key 与 SMTP 邮件草稿",
                "四类资产采集参数（Option / Indi / Equity / Futures，含固定截止日、持续更新与关闭项）",
                "Colab v4 调度参数（CU 预算上限、低余额阈值、最大并发与派单选择）",
            ]
        else:
            missing_snapshot_report = {
                "has_legacy_bin": bool(legacy_bins),
                "unrestorable_items": [
                    "IBKR Paper / Live 登录凭据",
                    "Databento / ThetaData API Key",
                    "SMTP 邮件草稿",
                    "逐产品采集运行参数与 Colab CU 设置",
                ],
                "note": (
                    "远端仅发现旧版口令快照（fertile-v1-*.bin），请使用原恢复口令读取一次后绑定 age 公钥迁移。"
                    if legacy_bins
                    else "远端尚未发现 age 加密快照；已保留普通数据与目录，不会用安装默认值冒充原凭据或参数。"
                ),
            }
        state["missing_snapshot_report"] = missing_snapshot_report
        self.save_state(state)
        return {
            "remote_probed": True,
            "layout_mode": layout_mode,
            "root_confirmation_required": state["root_confirmation_required"],
            "root_notice": root_notice,
            "plain_restored": plain_restored,
            "has_age_snapshot": remote_meta is not None,
            "remote_meta": remote_meta,
            "pending_unlock": pending_unlock,
            "legacy_bin_snapshots": legacy_bins,
            "missing_snapshot_report": missing_snapshot_report,
        }

    # ------------------------------------------------------------------
    # Step 2: Trusted local age unlock (preview + diff + apply + takeover verification)
    # ------------------------------------------------------------------

    def _decrypt_and_upgrade_remote(
        self,
        identity_text: str,
        *,
        revision: str | None = None,
    ) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        """Decrypt remote age snapshot locally in memory from a single consistent commit batch."""
        derived_recipient = derive_recipient_from_identity(identity_text)
        derived_fp = recipient_fingerprint(derived_recipient)

        plain_doc: dict[str, Any] | None = None
        age_path: str | None = None
        if revision:
            batch = self._load_consistent_remote_batch()
            if (
                batch is not None
                and batch["meta"] is not None
                and batch["meta"].get("revision") == revision
            ):
                meta = batch["meta"]
                plain_doc = batch["plain"]
                age_path = batch["age_path"]
            else:
                meta_raw = self._drive_cat_optional(
                    f"{REMOTE_AGE_REV_PREFIX}/{revision}.meta.json", limit=MAX_PLAIN_BYTES
                )
                check(meta_raw is not None, "snapshot")
                assert meta_raw is not None
                meta = decode(meta_raw)
                age_path = f"{REMOTE_AGE_REV_PREFIX}/{revision}.age"
        else:
            batch = self._load_consistent_remote_batch()
            check(batch is not None and batch["meta"] is not None, "snapshot")
            assert batch is not None and batch["meta"] is not None
            meta = batch["meta"]
            plain_doc = batch["plain"]
            age_path = batch["age_path"]

        check(meta.get("schema") == AGE_ENVELOPE_SCHEMA, "version_incompatible")
        check(meta.get("envelope_version") == ENVELOPE_VERSION, "version_incompatible")
        payload_ver = meta.get("payload_version")
        check(
            type(payload_ver) is int and 1 <= payload_ver <= PAYLOAD_VERSION,
            "version_incompatible",
        )
        assert isinstance(payload_ver, int)
        # Verify recipient fingerprint BEFORE decryption attempt
        check(meta.get("recipient_fingerprint") == derived_fp, "recipient_mismatch")
        check(self.verify_publisher_record(meta), "publisher_untrusted")

        check(isinstance(age_path, str) and bool(age_path), "ciphertext_corrupted")
        assert isinstance(age_path, str)
        ciphertext = self._drive_cat_optional(age_path, limit=MAX_AGE_BYTES)
        check(ciphertext is not None, "ciphertext_corrupted")
        assert ciphertext is not None
        check(
            len(ciphertext) == meta["ciphertext_bytes"]
            and _sha256_hex(ciphertext) == meta["ciphertext_sha256"],
            "ciphertext_corrupted",
        )

        # Decrypt in trusted local component; private key never passed to migration scripts
        plain_bytes = age_decrypt(ciphertext, identity_text, temp_dir=self.directory)
        raw_payload = decode(plain_bytes)
        if payload_ver < PAYLOAD_VERSION:
            payload = migrate_bundle_to_current(
                raw_payload, payload_ver, target_version=PAYLOAD_VERSION
            )
        else:
            payload = validate_age_payload_v2(raw_payload)
            check(
                payload.get("batch_id") == meta.get("batch_id")
                and payload.get("revision") == meta.get("revision"),
                "batch_inconsistent",
            )
        return derived_recipient, derived_fp, meta, payload, plain_doc

    def _compute_existing_diff(self, incoming: dict[str, Any]) -> list[dict[str, Any]]:
        """Build safe field-level diff between existing local config and incoming snapshot (zero secrets!)."""
        diffs: list[dict[str, Any]] = []
        if not self.has_existing_local_config():
            return diffs

        inc_creds = incoming["credentials"]
        for ch in ("paper", "live"):
            local_exists = os.path.lexists(self.directory / CHANNEL_SECRETS[ch])
            inc_exists = ch in (inc_creds.get("ibkr_channels") or {})
            if local_exists != inc_exists or (local_exists and inc_exists):
                diffs.append(
                    {
                        "field": f"ibkr_channels.{ch}",
                        "local": "已配置" if local_exists else "未配置",
                        "incoming": "已配置（密文已验证）" if inc_exists else "未配置",
                    }
                )
        for name, path in (
            ("databento", self.config.databento),
            ("theta", self.config.theta),
            ("smtp", self.config.smtp),
        ):
            local_exists = os.path.lexists(path)
            inc_exists = inc_creds.get(name) is not None
            if local_exists or inc_exists:
                diffs.append(
                    {
                        "field": f"credentials.{name}",
                        "local": "已配置" if local_exists else "未配置",
                        "incoming": "已配置" if inc_exists else "未配置",
                    }
                )

        local_prod = policy.current(self.config) if self.config.production.exists() else {}
        inc_prod = incoming.get("collection") or {}
        tracked_collection = (
            "asset_sources",
            "databento",
            "eq_mini_mode",
            "eq_mini_start",
            "eq_mini_end",
            "eq_mini_end_mode",
            "eq_daily",
            "eq_daily_start",
            "eq_daily_end",
            "eq_daily_end_mode",
            "eq_tick_trades_mode",
            "eq_tick_mbp1_mode",
            "theta",
            "theta_items",
            "ib",
            "ib_lines",
            "ib_reserve",
            "ib_indi_enabled",
            "ib_futures_enabled",
            "budget_gib",
        )
        for k in tracked_collection:
            lv = local_prod.get(k)
            iv = inc_prod.get(k)
            if lv != iv:
                diffs.append({"field": f"collection.{k}", "local": lv, "incoming": iv})

        local_res = self.console.research_manager.profile()
        inc_res = incoming.get("research_v4") or {}
        for k in (
            "cu_budget_limit",
            "low_cu_threshold",
            "max_concurrent_sessions",
        ):
            lv = local_res.get(k)
            iv = inc_res.get(k)
            if lv != iv:
                diffs.append({"field": f"research_v4.{k}", "local": lv, "incoming": iv})
        if bool(local_res.get("colab_account_email")) != bool(inc_res.get("colab_account_email")):
            diffs.append(
                {
                    "field": "research_v4.colab_account_email",
                    "local": "已配置" if local_res.get("colab_account_email") else "未配置",
                    "incoming": "已配置" if inc_res.get("colab_account_email") else "未配置",
                }
            )
        assert_no_sensitive_leaks(diffs)
        return diffs

    def preview_age_unlock(
        self,
        identity_text: str,
        *,
        session_digest: str,
        revision: str | None = None,
    ) -> dict[str, Any]:
        """Step 2 preview: unlock once in memory, verify fingerprint & version, return safe summary & diff."""
        derived_recipient, derived_fp, meta, payload, plain_doc = self._decrypt_and_upgrade_remote(
            identity_text, revision=revision
        )
        existing = self.has_existing_local_config()
        diff = self._compute_existing_diff(payload)
        ticket = secrets.token_urlsafe(24)
        binding = (session_digest, self.config.revision(), str(meta["ciphertext_sha256"]))
        self.unlock_ticket = (
            binding,
            ticket,
            self.console._now() + 180,
            {
                "derived_recipient": derived_recipient,
                "derived_fp": derived_fp,
                "meta": meta,
                "payload": payload,
                "plain_doc": plain_doc,
                "explicit_revision": revision is not None,
                "identity_text": identity_text,
            },
        )
        creds = payload["credentials"]
        col = payload.get("collection") or {}
        res = payload.get("research_v4") or {}
        preview = {
            "ticket": ticket,
            "revision": meta["revision"],
            "batch_id": meta["batch_id"],
            "payload_version": meta["payload_version"],
            "derived_recipient": derived_recipient,
            "recipient_fingerprint": derived_fp,
            "existing_config_present": existing,
            "diff": diff,
            "items": {
                "ibkr_paper": "paper" in (creds.get("ibkr_channels") or {}),
                "ibkr_live": "live" in (creds.get("ibkr_channels") or {}),
                "ibkr_legacy": creds.get("ibkr_legacy") is not None,
                "ibkr_market_channel": creds.get("ibkr_market_channel"),
                "databento": creds.get("databento") is not None,
                "theta": creds.get("theta") is not None,
                "smtp": creds.get("smtp") is not None,
                "collection": bool(col),
                "research_v4": bool(res),
            },
            "collection_summary": {
                "asset_sources": col.get("asset_sources", {}),
                "eq_mini_mode": col.get("eq_mini_mode"),
                "eq_mini_end_mode": col.get("eq_mini_end_mode"),
                "eq_mini_end": col.get("eq_mini_end"),
                "eq_daily": col.get("eq_daily"),
                "eq_daily_end_mode": col.get("eq_daily_end_mode"),
                "eq_tick_trades_mode": col.get("eq_tick_trades_mode"),
                "eq_tick_mbp1_mode": col.get("eq_tick_mbp1_mode"),
                "theta": col.get("theta"),
                "ib_lines": col.get("ib_lines"),
                "ib_reserve": col.get("ib_reserve"),
            }
            if col
            else {},
            "research_summary": {
                "colab_email_configured": bool(res.get("colab_account_email")),
                "cu_budget_limit": res.get("cu_budget_limit", ""),
                "low_cu_threshold": res.get("low_cu_threshold", ""),
                "max_concurrent_sessions": res.get("max_concurrent_sessions"),
                "dispatch_choice": res.get("dispatch_choice", "paused"),
            }
            if res
            else {},
            "revoked_credentials": list(creds.get("revoked", [])),
        }
        assert_no_sensitive_leaks(preview)
        return preview

    def validate_age_unlock(
        self,
        *,
        ticket: str,
        session_digest: str,
        confirm_overwrite: bool = False,
        identity_text: str | None = None,
    ) -> dict[str, Any]:
        """Validate unlock ticket, overwrite confirmation, and remote commit.json consistency without mutating local files."""
        # Never overwrite while any trade channel is armed/executing!
        check(not any(self.console.strategy.subaccounts.armed_channels.values()), "busy")
        old = self.unlock_ticket
        self.unlock_ticket = None
        if old is None and identity_text is not None:
            # Allow direct single-call unlock on a blank host when no overwrite confirmation needed
            check(
                not self.has_existing_local_config() or confirm_overwrite,
                "overwrite_confirmation_required",
            )
            derived_recipient, derived_fp, meta, payload, plain_doc = (
                self._decrypt_and_upgrade_remote(identity_text)
            )
            return {
                "derived_recipient": derived_recipient,
                "derived_fp": derived_fp,
                "meta": meta,
                "payload": payload,
                "plain_doc": plain_doc,
                "explicit_revision": False,
                "identity_text": identity_text,
            }

        check(old is not None, "changed")
        assert old is not None
        binding, saved_ticket, expires_at, bundle = old
        meta = bundle["meta"]
        expected_binding = (
            session_digest,
            self.config.revision(),
            str(meta["ciphertext_sha256"]),
        )
        check(
            binding == expected_binding
            and hmac.compare_digest(saved_ticket, ticket)
            and self.console._now() < expires_at,
            "changed",
        )
        if self.has_existing_local_config():
            check(confirm_overwrite is True, "overwrite_confirmation_required")

        # MANDATORY remote commit re-verification before applying preview!
        if not bundle.get("explicit_revision"):
            current_batch = self._load_consistent_remote_batch()
            current_meta = current_batch["meta"] if current_batch is not None else None
            if current_meta is None or (
                current_meta.get("batch_id") != meta.get("batch_id")
                or current_meta.get("revision") != meta.get("revision")
                or current_meta.get("ciphertext_sha256") != meta.get("ciphertext_sha256")
                or current_meta.get("plain_sha256") != meta.get("plain_sha256")
            ):
                remote_bid = (
                    str(current_meta.get("batch_id", "")) if current_meta is not None else ""
                )
                remote_rev = (
                    str(current_meta.get("revision", "")) if current_meta is not None else ""
                )
                raise Refused(
                    "remote_changed_refresh_preview",
                    details=[
                        {
                            "field": "batch_id",
                            "label": "远端提交批次",
                            "reason": (
                                f"预览后远端提交已变更为批次 {remote_bid or '缺失'}（修订 {remote_rev or '无'}），"
                                f"已拒绝应用过期预览（批次 {meta.get('batch_id')} / 修订 {meta.get('revision')}）。"
                            ),
                            "suggestion": "请刷新远端备份并重新预览最新批次后再确认恢复。",
                        }
                    ],
                    current_state={
                        "remote_batch_id": remote_bid,
                        "remote_revision": remote_rev,
                        "preview_batch_id": str(meta.get("batch_id", "")),
                        "preview_revision": str(meta.get("revision", "")),
                    },
                )
            if current_batch is not None and current_batch.get("plain") is not None:
                bundle["plain_doc"] = current_batch["plain"]
        if identity_text is not None:
            bundle["identity_text"] = identity_text
        return bundle

    def apply_age_unlock(
        self,
        *,
        ticket: str,
        session_digest: str,
        confirm_overwrite: bool = False,
        identity_text: str | None = None,
    ) -> dict[str, Any]:
        """Re-check remote commit, apply unlocked bundle to real business stores, materialize consumer plans, and run 3-layer takeover checks."""
        bundle = self.validate_age_unlock(
            ticket=ticket,
            session_digest=session_digest,
            confirm_overwrite=confirm_overwrite,
            identity_text=identity_text,
        )
        return self.apply_unlocked_bundle(bundle)

    def apply_unlocked_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        """Apply a validated (and optionally #311 format-migrated) bundle to real business stores."""
        payload = bundle["payload"]
        meta = bundle["meta"]
        plain_doc = bundle.get("plain_doc")
        derived_recipient = bundle["derived_recipient"]
        derived_fp = bundle["derived_fp"]
        creds = payload["credentials"]
        revoked = set(creds.get("revoked") or [])

        # Prevent historical snapshot from resurrecting credentials explicitly revoked on this host
        local_state = self.load_state()
        local_revoked = set(local_state.get("revoked_credentials") or [])
        all_revoked = revoked | local_revoked

        # 0. Apply the exact same committed batch's plain config to real business stores
        if isinstance(plain_doc, dict):
            plain_fields = {k: plain_doc[k] for k in DEFAULT_PLAIN_CONFIG if k in plain_doc}
            assert_no_sensitive_leaks(plain_fields)
            self.save_plain_config(plain_fields, apply_business_stores=True)
            local_state["remote_plain_restored"] = {
                "revision": plain_doc.get("revision", ""),
                "batch_id": plain_doc.get("batch_id", ""),
                "risk_rules_count": len(plain_fields.get("risk_rules") or {}),
                "risk_limits_count": len(plain_fields.get("risk_limits") or {}),
                "strategy_bindings_count": len(plain_fields.get("strategy_bindings") or []),
                "storage_budget": plain_fields.get("storage_budget"),
                "research_directories": plain_fields.get("research_directories"),
                "notification_rules": plain_fields.get("notification_rules"),
            }

        # 1. Restore dual-channel IBKR credentials (never auto-enables trade authorization!)
        ibkr_channels = creds.get("ibkr_channels") or {}
        subaccounts = self.console.strategy.subaccounts
        for ch in ("paper", "live"):
            if ch in all_revoked:
                continue
            if ch in ibkr_channels and ibkr_channels[ch] is not None:
                subaccounts.save_channel_profile(ch, ibkr_channels[ch])
                # Always disable/suspend persistent authorization on restored host until #308 reconciliation
                subaccounts.disable_channel_authorization(
                    ch, operator="migration_restore", reason="restore_requires_reconciliation"
                )
        if creds.get("ibkr_market_channel") in ("paper", "live"):
            write(
                self.config.market_selection,
                (creds["ibkr_market_channel"] + "\n").encode("ascii"),
            )

        # 2. Restore Databento, ThetaData, SMTP draft, legacy IBKR, and full collection settings
        config_updates: dict[str, Any] = {}
        if creds.get("ibkr_legacy") is not None and "ibkr" not in all_revoked:
            config_updates["ibkr"] = creds["ibkr_legacy"]
        if creds.get("databento") is not None and "databento" not in all_revoked:
            config_updates["databento"] = creds["databento"]
        if creds.get("theta") is not None and "theta" not in all_revoked:
            config_updates["theta"] = creds["theta"]
        if creds.get("smtp") is not None and "smtp" not in all_revoked:
            config_updates["smtp"] = creds["smtp"]

        col = payload.get("collection") or {}
        if col:
            prod_to_save = deepcopy(col)
            # Restore transfers bindings & collection params, NEVER legacy v1 colab execution grants
            if prod_to_save.get("drive_colab_enabled"):
                prod_to_save["drive_colab_enabled"] = False
                prod_to_save["approved_research_data"] = False
            prod_to_save.setdefault("key", "")
            prod_to_save.setdefault("password", "")
            config_updates["production"] = prod_to_save

        materialize_error = ""
        if config_updates:
            self.config.save(config_updates)
            if col:
                try:
                    effective_prod = policy.current(self.config)
                    policy.materialize(self.config, effective_prod, with_research=False)
                except Refused as exc:
                    materialize_error = str(exc)
            if self.console.production:
                self.console.production.changed()

        # 3. Restore Colab v4 CU settings (ALWAYS keep dispatcher paused until reconciled!)
        res_v4 = payload.get("research_v4") or {}
        if res_v4:
            rm = self.console.research_manager
            rm.disable()
            private_dir(rm.grants)
            existing_prof = rm.profile()
            restored_prof = {
                **existing_prof,
                "schema": "production-research-dispatcher.v1",
                "colab_account_email": str(res_v4.get("colab_account_email", "")).lower(),
                "cu_budget_limit": str(res_v4.get("cu_budget_limit", "")),
                "low_cu_threshold": str(res_v4.get("low_cu_threshold", "")),
                "max_concurrent_sessions": int(res_v4.get("max_concurrent_sessions", 1)),
                "desired_dispatch_choice": res_v4.get("dispatch_choice", "paused"),
                "manual_grants_dir": str(rm.grants),
                "console_revision": secrets.token_hex(16),
            }
            if isinstance(res_v4.get("policy_grant"), dict):
                grant_path = self.directory / "research-dispatcher-policy.json"
                write(grant_path, _encode_json(res_v4["policy_grant"]))
                restored_prof["policy_grant_file"] = str(grant_path)
            if rm.drive.is_file():
                restored_prof["console_remotes_sha256"] = _sha256_hex(read(rm.drive, 49152))
            write(rm.path, _encode_json(restored_prof))

        # 4. Auto-bind derived age public key & record verified committed revision BEFORE takeover verify
        local_state["recipient"] = derived_recipient
        local_state["recipient_fingerprint"] = derived_fp
        local_state["generation"] = max(
            int(local_state.get("generation", 0)), int(meta.get("generation", 1))
        )
        local_state["last_committed_revision"] = str(meta["revision"])
        local_state["local_config_proof"] = local_config_proof(payload, plain_doc or {}, meta)
        local_state["last_committed_batch_id"] = str(meta["batch_id"])
        local_state["last_committed_plain_sha256"] = str(meta.get("plain_sha256", ""))
        local_state["last_committed_ciphertext_sha256"] = str(meta["ciphertext_sha256"])
        local_state["last_committed_ciphertext_bytes"] = int(meta["ciphertext_bytes"])
        local_state["last_synced_at"] = _utc_now()
        local_state["sync_state"] = "active"
        local_state["verification_state"] = "decrypt_restore_verified"
        local_state["remote_probed"] = True
        local_state["remote_has_snapshot"] = True
        local_state["remote_latest_meta"] = meta
        local_state["revoked_credentials"] = sorted(all_revoked)
        self.save_state(local_state)

        takeover = self.verify_takeover(
            payload=payload,
            meta=meta,
            materialize_error=materialize_error,
        )
        local_state["takeover_report"] = takeover
        self.save_state(local_state)
        return {
            "restored": True,
            "derived_recipient": derived_recipient,
            "recipient_fingerprint": derived_fp,
            "revision": meta["revision"],
            "batch_id": meta["batch_id"],
            "verification_state": "decrypt_restore_verified",
            "takeover": takeover,
        }

    # ------------------------------------------------------------------
    # Takeover Verification Report (3 Layers: files_restored / format_migration / business_effective)
    # ------------------------------------------------------------------

    def verify_takeover(
        self,
        *,
        payload: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        materialize_error: str = "",
    ) -> dict[str, Any]:
        """Strictly separate file restore, format migration, and actual business-consumer effectiveness."""
        from host_research import counters as research_counters

        restored: list[str] = []
        pending_verification: list[str] = []
        blocked_reasons: list[str] = []

        state = self.load_state()
        effective_meta = meta if meta is not None else state.get("remote_latest_meta")
        creds = (payload or {}).get("credentials") or {}
        has_prod = self.config.production.exists()
        col = policy.current(self.config) if has_prod else ((payload or {}).get("collection") or {})
        rm = self.console.research_manager
        res_profile = rm.profile()
        res = res_profile if res_profile else ((payload or {}).get("research_v4") or {})

        # ------------------------------------------------------------------
        # Layer 1: files_restored (file read / decryption / digests / credentials on disk)
        # ------------------------------------------------------------------
        credentials_present = {
            "ibkr_paper": os.path.lexists(self.directory / CHANNEL_SECRETS["paper"]),
            "ibkr_live": os.path.lexists(self.directory / CHANNEL_SECRETS["live"]),
            "databento": os.path.lexists(self.config.databento),
            "theta": os.path.lexists(self.config.theta),
            "smtp_draft": os.path.lexists(self.config.smtp),
        }
        plain_restored_info = state.get("remote_plain_restored")
        age_decrypted = state.get("verification_state") == "decrypt_restore_verified"
        files_restored = {
            "verified": bool(plain_restored_info or age_decrypted),
            "plain_restored": bool(plain_restored_info),
            "age_decrypted": age_decrypted,
            "batch_id": str(
                state.get("last_committed_batch_id")
                or (effective_meta or {}).get("batch_id", "")
                or (plain_restored_info or {}).get("batch_id", "")
            ),
            "revision": str(
                state.get("last_committed_revision")
                or (effective_meta or {}).get("revision", "")
                or (plain_restored_info or {}).get("revision", "")
            ),
            "plain_sha256": str(state.get("last_committed_plain_sha256", "")),
            "ciphertext_sha256": str(state.get("last_committed_ciphertext_sha256", "")),
            "verification_state": str(state.get("verification_state", "unverified")),
            "credentials_present": credentials_present,
        }

        if plain_restored_info:
            restored.append("普通配置（风控规则、策略绑定、存储预算、研究目录映射与通知规则）")
        if state.get("oauth_status") == "revoked":
            blocked_reasons.append("Google Drive OAuth 已过期或被撤销，请重新导入有效连接修复")
        elif state.get("oauth_status") == "denied":
            blocked_reasons.append("Google Drive 缺少子目录访问权限，请补齐目录权限后重试")
        if state.get("root_confirmation_required"):
            pending_verification.append("旧版 Drive 目录根需要确认一次共同根（未自动扩大权限）")

        if effective_meta is not None:
            restored.append(
                f"加密配置快照（布局 v{effective_meta.get('layout_version', LAYOUT_VERSION)} / 封装 v{effective_meta.get('envelope_version', ENVELOPE_VERSION)} / 结构 v{effective_meta.get('payload_version', PAYLOAD_VERSION)}）"
            )
        if state.get("sync_state") == "conflict":
            blocked_reasons.append("检测到双机并发写入冲突，请先确认旧机已停机并核对可信版本")

        # ------------------------------------------------------------------
        # Layer 2: format_migration (#311 handoff boundary)
        # ------------------------------------------------------------------
        hist_enc = (
            policy.effective_history_encryption(self.config, col) if has_prod else "plaintext"
        )
        legacy_bin_only = bool(state.get("legacy_bin_snapshots")) and not bool(
            state.get("remote_has_snapshot")
        )
        mig_state_doc: dict[str, Any] | None = None
        mig_state_path = self.directory / "fresh-host-migration.json"
        if mig_state_path.is_file():
            try:
                loaded_mig = decode(read(mig_state_path, MAX_PLAIN_BYTES))
                if isinstance(loaded_mig, dict):
                    mig_state_doc = loaded_mig
            except Exception:
                mig_state_doc = {"state": "blocked", "business_writes_allowed": False}
        drive_fmt_state = str((mig_state_doc or {}).get("state", ""))
        manifest_summary = (mig_state_doc or {}).get("manifest_summary")
        manifest_published = bool((mig_state_doc or {}).get("manifest_published", False))
        steps_executed = list((mig_state_doc or {}).get("steps_executed") or [])
        config_converted = bool((mig_state_doc or {}).get("config_conversion_executed", False))

        mig_status = "not_required"
        mig_note = "远端配置与历史库均为当前格式，无需格式转换。"
        if drive_fmt_state in (
            "pending_unlock",
            "pending_unlock_direct_restore",
            "pending_unlock_no_snapshot",
            "preview_only_old_writer_active",
            "stale_plan_re_preflight_required",
            "pending_recovery",
            "migrating",
            "blocked",
        ):
            mig_status = "pending_unlock"
            mig_note = f"远端格式转换尚未完成（当前状态：{drive_fmt_state}），业务写入保持封锁。"
            pending_verification.append(mig_note)
        elif hist_enc == "legacy_crypt":
            mig_status = "required"
            mig_note = "检测到旧版加密历史主盘，需经 #311 逐分区校验迁移至明文格式后才算完成转换。"
            pending_verification.append(mig_note)
        elif state.get("root_confirmation_required"):
            mig_status = "required"
            mig_note = "旧版单子目录 Drive 绑定尚需确认共同根后完成目录格式接管。"
        elif legacy_bin_only:
            mig_status = "required"
            mig_note = "远端仅存在旧版口令快照（fertile-v1-*.bin），需先解锁并迁移至 age 快照格式。"
        elif config_converted or (
            effective_meta is not None
            and int(effective_meta.get("payload_version", PAYLOAD_VERSION)) < PAYLOAD_VERSION
        ):
            mig_status = "completed"
            mig_note = f"配置结构与远端清单已逐版转换并发布（当前 v{PAYLOAD_VERSION}）。"
        format_migration = {
            "status": mig_status,
            "drive_format_state": drive_fmt_state or "not_initialized",
            "manifest_published": manifest_published,
            "manifest_summary": manifest_summary,
            "steps_executed": steps_executed,
            "history_encryption": hist_enc,
            "layout_version": int((effective_meta or {}).get("layout_version", LAYOUT_VERSION)),
            "payload_version": int((effective_meta or {}).get("payload_version", PAYLOAD_VERSION)),
            "root_confirmation_required": bool(state.get("root_confirmation_required")),
            "legacy_bin_only": legacy_bin_only,
            "note": mig_note,
        }

        # ------------------------------------------------------------------
        # Layer 3: business_effective (real consumer files, request plans, business stores, Colab ledger, #308 gate)
        # ------------------------------------------------------------------
        for ch in ("paper", "live"):
            if credentials_present[f"ibkr_{ch}"]:
                restored.append(f"IBKR {ch.upper()} 通道凭据")
                pending_verification.append(
                    f"IBKR {ch.upper()} 需核验外部身份（手机 2FA）、账户、风控、持仓、账本与未结订单后才允许恢复执行"
                )
        if credentials_present["databento"]:
            restored.append("Databento API Key")
        if credentials_present["theta"]:
            restored.append("ThetaData API Key")
        if credentials_present["smtp_draft"]:
            restored.append("SMTP 邮件草稿（未设为通知主账号）")
            pending_verification.append("SMTP 草稿须重新发送测试邮件后才可设为通知主账号")

        # 3A. Collection consumer plans read back directly from secrets/production/*
        prod_dir = self.directory / "production"
        eq_path = prod_dir / "equities.json"
        opt_path = prod_dir / "options.json"
        hist_conf_path = prod_dir / "history.conf"
        hist_json_path = prod_dir / "history.json"
        intent_path = prod_dir / "intent.json"

        col_mismatches: list[str] = []
        if materialize_error:
            col_mismatches.append(f"materialize_failed:{materialize_error}")

        databento_plan: dict[str, Any] = {
            "enabled": bool(col.get("databento")),
            "equities_json_present": eq_path.is_file(),
        }
        if col.get("databento"):
            if eq_path.is_file():
                eq_doc = decode(read(eq_path, 1024 * 1024))
                expected_mini_mode = market.effective_mini_mode(col)
                expected_ranges = market.history_ranges(col)
                expected_trades = col.get("eq_tick_trades_mode", "off")
                expected_mbp1 = col.get("eq_tick_mbp1_mode", "live" if col.get("eq_l1") else "off")
                actual_hist_end = eq_doc.get("history_end") or {}
                actual_hist_end_mode = eq_doc.get("history_end_mode") or {}
                actual_live_schemas = (eq_doc.get("live") or {}).get("schemas", [])
                actual_ticks = eq_doc.get("ticks") or {
                    "trades": "off",
                    "mbp1": "live" if "mbp-1" in actual_live_schemas else "off",
                }
                mini_end_expected = (expected_ranges.get("mini") or {}).get("effective_end")
                daily_end_expected = (expected_ranges.get("daily") or {}).get("effective_end")
                if mini_end_expected != actual_hist_end.get("mini"):
                    col_mismatches.append("databento.mini_history_end")
                if (
                    "mini" in expected_ranges
                    and mini_end_expected is not None
                    and actual_hist_end_mode.get("mini") != "fixed"
                ):
                    col_mismatches.append("databento.mini_history_end_mode")
                if (
                    "daily" in expected_ranges
                    and daily_end_expected is None
                    and actual_hist_end.get("daily") is not None
                ):
                    col_mismatches.append("databento.daily_history_end")
                if actual_ticks.get("trades") != expected_trades:
                    col_mismatches.append("databento.ticks.trades")
                if actual_ticks.get("mbp1") != expected_mbp1:
                    col_mismatches.append("databento.ticks.mbp1")
                if expected_mbp1 == "off" and "mbp-1" in actual_live_schemas:
                    col_mismatches.append("databento.live_schemas.mbp1_should_be_off")
                databento_plan.update(
                    {
                        "series": list(eq_doc.get("series") or []),
                        "mini_mode": eq_doc.get("mini_mode", expected_mini_mode),
                        "mini_history_end_mode": (
                            actual_hist_end_mode.get("mini")
                            or ("fixed" if actual_hist_end.get("mini") else "continuous")
                        )
                        if "mini" in expected_ranges
                        else "off",
                        "mini_history_end": actual_hist_end.get("mini"),
                        "daily_enabled": bool(col.get("eq_daily")),
                        "daily_history_end_mode": (
                            actual_hist_end_mode.get("daily")
                            or ("fixed" if actual_hist_end.get("daily") else "continuous")
                        )
                        if "daily" in expected_ranges
                        else "off",
                        "daily_history_end": actual_hist_end.get("daily"),
                        "live_schemas": list(actual_live_schemas),
                        "ticks": dict(actual_ticks),
                    }
                )
            else:
                col_mismatches.append("databento.equities_json_missing")

        theta_enabled = col.get("theta", "off") != "off"
        thetadata_plan: dict[str, Any] = {
            "enabled": theta_enabled,
            "options_json_present": opt_path.is_file(),
        }
        if theta_enabled:
            if opt_path.is_file():
                opt_doc = decode(read(opt_path, 512 * 1024))
                expected_scope = policy.option_history_scope(col["theta"], col)
                if opt_doc.get("tier") != col["theta"]:
                    col_mismatches.append("thetadata.tier")
                if opt_doc.get("history_end") != expected_scope.get("history_end"):
                    col_mismatches.append("thetadata.history_end")
                if opt_doc.get("history_end_mode") != expected_scope.get("history_end_mode"):
                    col_mismatches.append("thetadata.history_end_mode")
                if opt_doc.get("items") != expected_scope.get("items"):
                    col_mismatches.append("thetadata.items")
                thetadata_plan.update(
                    {
                        "tier": opt_doc.get("tier"),
                        "history_start": opt_doc.get("history_start"),
                        "history_end": opt_doc.get("history_end"),
                        "history_end_mode": opt_doc.get("history_end_mode"),
                        "items": deepcopy(opt_doc.get("items") or {}),
                    }
                )
            else:
                col_mismatches.append("thetadata.options_json_missing")

        indi_on, futures_on = policy.effective_ib_classes(col) if col else (False, False)
        ibkr_plan: dict[str, Any] = {
            "enabled": bool(col.get("ib")),
            "market_channel": self.config.market_channel,
            "indi_enabled": indi_on,
            "futures_enabled": futures_on,
            "ib_lines": col.get("ib_lines"),
            "ib_reserve": col.get("ib_reserve"),
            "intent_json_present": intent_path.is_file(),
        }
        if col.get("ib") and intent_path.is_file():
            intent_doc = decode(read(intent_path, 256 * 1024))
            intent_ok = intent_doc.get("lines") == col.get("ib_lines") and intent_doc.get(
                "reserve"
            ) == col.get("ib_reserve")
            ibkr_plan["intent_matches"] = intent_ok
            if not intent_ok:
                col_mismatches.append("ibkr.intent_budget_mismatch")

        history_storage = {
            "history_conf_present": hist_conf_path.is_file(),
            "history_json_present": hist_json_path.is_file(),
            "encryption": hist_enc,
            "budget_gib": col.get("budget_gib") if col else None,
        }
        if col and policy.remote_enabled(col) and not hist_conf_path.is_file():
            col_mismatches.append("history.conf_missing")

        collection_effective = {
            "configured": bool(col),
            "materialized": bool(
                not col
                or (
                    (not col.get("databento") or eq_path.is_file())
                    and (not theta_enabled or opt_path.is_file())
                    and (not policy.remote_enabled(col) or hist_conf_path.is_file())
                )
            ),
            "materialize_error": materialize_error,
            "plan_matches_config": bool(col) and not col_mismatches,
            "mismatches": col_mismatches,
            "databento_plan": databento_plan,
            "thetadata_plan": thetadata_plan,
            "ibkr_plan": ibkr_plan,
            "history_storage": history_storage,
        }
        if col:
            sources = policy.effective_asset_sources(col)
            enabled_classes = [cls for cls, src in sources.items() if src]
            disabled_classes = [cls for cls, src in sources.items() if not src]
            restored.append(
                f"四类采集参数（已启用：{', '.join(enabled_classes) or '无'}；保持关闭：{', '.join(disabled_classes) or '无'}；仅补缺口，不扩大订阅）"
            )
            if col_mismatches:
                blocked_reasons.append(
                    f"采集消费者计划尚未完全落盘或存在偏差：{', '.join(col_mismatches)}"
                )
            else:
                pending_verification.append(
                    "数据覆盖与历史缺口将在后台按原启停状态自动核验，不重复订阅"
                )

        # 3B. Risk limits & strategy bindings read back from REAL business stores
        subaccounts = self.console.strategy.subaccounts
        biz = subaccounts.export_business_risk_and_bindings()
        plain_current = self.load_plain_config()
        rb_mismatches: list[str] = []
        ledger_unhealthy = bool(biz["subaccounts_db_present"]) and not bool(biz["ledger_healthy"])
        if ledger_unhealthy:
            rb_mismatches.append(str(biz["ledger_status"]))
            blocked_reasons.append(
                f"业务账本 subaccounts.sqlite3 不可用或结构不兼容（{biz['ledger_status']}: "
                f"{biz['ledger_error']}），无法确认账户与策略绑定已生效"
            )
        unsafe_exec_rows = list(biz["ledger_unsafe_execution_rows"])
        if unsafe_exec_rows:
            rb_mismatches.append("ledger_execution_not_disabled")
            blocked_reasons.append(f"业务账本检测到未关闭的执行开关：{', '.join(unsafe_exec_rows)}")
        if plain_current.get("risk_limits") and biz["risk_limits"] != plain_current["risk_limits"]:
            rb_mismatches.append("risk_limits_drift")
        if plain_current.get("risk_rules") and biz["risk_rules"] != plain_current["risk_rules"]:
            rb_mismatches.append("risk_rules_drift")
        if plain_current.get("strategy_bindings"):
            expected_keys = [
                (
                    str(b.get("account_ref") or b.get("account_id") or ""),
                    str(b.get("sub_account_id") or "sub_default"),
                    str(b.get("strategy_id") or b.get("strategy") or ""),
                    str(b.get("strategy_version") or b.get("version") or "v1"),
                )
                for b in plain_current["strategy_bindings"]
                if isinstance(b, dict)
                and (b.get("account_ref") or b.get("account_id"))
                and (b.get("strategy_id") or b.get("strategy"))
            ]
            actual_keys = [
                (
                    str(b.get("account_ref") or ""),
                    str(b.get("sub_account_id") or "sub_default"),
                    str(b.get("strategy_id") or ""),
                    str(b.get("strategy_version") or "v1"),
                )
                for b in biz["strategy_bindings"]
            ]
            if expected_keys and sorted(expected_keys) != sorted(actual_keys):
                rb_mismatches.append("strategy_bindings_drift")

        pending_assoc_count = int(biz["pending_association_count"])
        if biz["risk_rules"] or biz["risk_limits"]:
            restored.append(
                f"风控规则与限额（规则 {len(biz['risk_rules'])} 项、限额 {len(biz['risk_limits'])} 项）"
            )
        if biz["strategy_bindings"]:
            if pending_assoc_count > 0:
                restored.append(
                    f"待关联策略绑定配置（{pending_assoc_count} 条，保持 signal_only 且执行关闭）"
                )
                pending_verification.append(
                    "策略绑定待券商建账与初始资金核验关联（未伪造 verified_capital，交易授权保持关闭）"
                )
            else:
                restored.append(f"策略绑定配置（{len(biz['strategy_bindings'])} 条，执行保持关闭）")
                pending_verification.append(
                    "策略绑定须在券商对账与初始资金核验完成后确认，交易授权保持关闭"
                )

        if ledger_unhealthy:
            assoc_status = "ledger_unavailable"
        elif pending_assoc_count > 0:
            assoc_status = "pending_broker_association"
        elif biz["strategy_bindings"]:
            assoc_status = "associated_execution_disabled"
        else:
            assoc_status = "none"

        risk_and_bindings_effective = {
            "risk_store_present": bool(biz["risk_store_present"]),
            "risk_rules_count": len(biz["risk_rules"]),
            "risk_limits_count": len(biz["risk_limits"]),
            "risk_limits": deepcopy(biz["risk_limits"]),
            "pending_bindings_store_present": bool(biz["pending_bindings_store_present"]),
            "pending_association_count": pending_assoc_count,
            "association_status": assoc_status,
            "capital_verification_pending": bool(
                pending_assoc_count > 0 or biz["strategy_bindings"]
            ),
            "subaccounts_db_present": bool(biz["subaccounts_db_present"]),
            "ledger_healthy": bool(biz["ledger_healthy"]),
            "ledger_status": str(biz["ledger_status"]),
            "ledger_error": biz["ledger_error"],
            "ledger_execution_disabled": not bool(unsafe_exec_rows),
            "strategy_bindings_count": len(biz["strategy_bindings"]),
            "matches_plain_config": not rb_mismatches,
            "mismatches": rb_mismatches,
        }
        other_rb_mismatches = [
            m
            for m in rb_mismatches
            if m
            not in (
                "business_ledger_unavailable",
                "ledger_schema_incompatible",
                "ledger_execution_not_disabled",
            )
        ]
        if other_rb_mismatches:
            blocked_reasons.append(
                f"风控或策略绑定业务存储核验不一致：{', '.join(other_rb_mismatches)}"
            )

        # 3C. Execution safety (#308): NEVER auto-enable live/paper orders on restore!
        live_armed = bool(subaccounts.armed_channels.get("live"))
        paper_armed = bool(subaccounts.armed_channels.get("paper"))
        paper_persistent = bool(subaccounts.is_persistent_enabled("paper"))
        live_persistent = bool(subaccounts.is_persistent_enabled("live"))
        all_exec_blocked = not (live_armed or paper_armed or paper_persistent or live_persistent)
        if not all_exec_blocked:
            blocked_reasons.append("检测到执行通道处于开启状态，恢复接管已阻断自动交易")
        else:
            blocked_reasons.append(
                "实盘与模拟委托默认保持阻断（遵循 #308：须核对账户、风控、持仓、账本与未结订单并手动开启授权）"
            )
        trading_auth_effective = {
            "paper_armed": paper_armed,
            "live_armed": live_armed,
            "paper_persistent_enabled": paper_persistent,
            "live_persistent_enabled": live_persistent,
            "all_execution_blocked": all_exec_blocked,
            "resume_gate_active": True,
        }

        # 3D. Colab v4 dispatch safety: read back actual profile + ledger counters!
        rm_status = rm.status()
        ledger_counts = research_counters(rm.state)
        dispatcher_paused = not bool(rm_status.get("enabled")) and not bool(
            rm_status.get("accepting")
        )
        restricted_drive_ready = bool(rm.drive.is_file())
        has_open_obligations = any(
            ledger_counts.get(k) not in (0,) for k in ("sessions", "unsettled", "meter_pending")
        )
        res_pending_reasons: list[str] = []
        if res and (res.get("cu_budget_limit") or res.get("colab_account_email")):
            restored.append(
                f"Colab v4 调度参数（CU 上限 {res.get('cu_budget_limit')}、低余额阈值 {res.get('low_cu_threshold')}、并发 {res.get('max_concurrent_sessions')}）"
            )
            pending_verification.append(
                "Colab 实际 CU 余额、已消耗、在途任务与外部身份须与服务端及账本核对后才可恢复派单（当前保持停派，避免重复派单或重置消耗）"
            )
            if not restricted_drive_ready:
                res_pending_reasons.append("restricted_drive_missing")
                blocked_reasons.append(
                    "研究调度缺少独立的受限 Drive 权限（research-dev/research-in 只读、research-out drive.file），未将整盘权限交给研究任务"
                )
            if has_open_obligations:
                res_pending_reasons.append("in_flight_or_ledger_unreconciled")
            if not dispatcher_paused:
                res_pending_reasons.append("dispatcher_not_paused")
                blocked_reasons.append("检测到研究调度器未处于停派状态，已阻断接管")
        ledger_counters_safe = {
            "active_colab_sessions": ledger_counts.get("sessions"),
            "unsettled": ledger_counts.get("unsettled"),
            "meter_pending": ledger_counts.get("meter_pending"),
        }
        research_effective = {
            "configured": bool(
                res and (res.get("cu_budget_limit") or res.get("colab_account_email"))
            ),
            "profile_present": bool(res_profile),
            "cu_budget_limit": str(res_profile.get("cu_budget_limit", "")),
            "low_cu_threshold": str(res_profile.get("low_cu_threshold", "")),
            "max_concurrent_sessions": res_profile.get("max_concurrent_sessions"),
            "desired_dispatch_choice": str(res_profile.get("desired_dispatch_choice", "paused")),
            "dispatcher_paused": dispatcher_paused,
            "restricted_drive_ready": restricted_drive_ready,
            "ledger_reconciled": bool(
                restricted_drive_ready and not has_open_obligations and dispatcher_paused
            ),
            "ledger_counters": ledger_counters_safe,
            "pending_reasons": res_pending_reasons,
        }

        if creds.get("revoked"):
            restored.append(f"已保留撤销记录（不复活旧密钥）：{', '.join(creds['revoked'])}")

        if (
            col_mismatches
            or rb_mismatches
            or not all_exec_blocked
            or state.get("sync_state") == "conflict"
            or state.get("oauth_status") in ("revoked", "denied")
        ):
            biz_overall = "not_ready"
        elif pending_verification or blocked_reasons or mig_status in ("required", "in_progress"):
            biz_overall = "partial_pending_verification"
        else:
            biz_overall = "verified"

        report = {
            "schema": "fertile-takeover-report.v1",
            "checked_at": _utc_now(),
            "live_trading_auto_enabled": False,
            "dispatch_auto_enabled": False,
            "files_restored": files_restored,
            "format_migration": format_migration,
            "business_effective": {
                "overall": biz_overall,
                "collection": collection_effective,
                "risk_and_bindings": risk_and_bindings_effective,
                "research_v4": research_effective,
                "trading_authorization": trading_auth_effective,
            },
            "restored": restored,
            "pending_verification": pending_verification,
            "blocked_reasons": blocked_reasons,
        }
        assert_no_sensitive_leaks(report)
        return report

    def status_summary(self) -> dict[str, Any]:
        """Return safe UI status for Backup & Restore / Two-Step Migration panels (zero secrets)."""
        state = self.load_state()
        pending = self.load_pending_sync()
        bound = bool(state.get("recipient"))
        remote_has = bool(state.get("remote_has_snapshot"))
        if remote_has and (self.is_blank_host() or not bound):
            page_mode = "unlock_restore"
        elif bound:
            page_mode = "bound_auto_backup"
        else:
            page_mode = "first_bind"

        summary = {
            "pageMode": page_mode,
            "bound": bound,
            "recipientFingerprint": state.get("recipient_fingerprint", ""),
            "generation": state.get("generation", 0),
            "lastCommittedRevision": state.get("last_committed_revision", ""),
            "lastCommittedBatchId": state.get("last_committed_batch_id", ""),
            "lastSyncedAt": state.get("last_synced_at", ""),
            "syncState": state.get("sync_state", "idle"),
            "verificationState": state.get("verification_state", "unverified"),
            "hasPendingSync": pending is not None,
            "pendingSyncState": pending.get("state") if pending else None,
            "pendingSyncRevision": pending.get("revision") if pending else None,
            "remoteProbed": bool(state.get("remote_probed")),
            "remoteHasSnapshot": remote_has,
            "remoteMeta": state.get("remote_latest_meta"),
            "plainRestored": state.get("remote_plain_restored"),
            "legacyBinSnapshots": list(state.get("legacy_bin_snapshots") or []),
            "missingSnapshotReport": state.get("missing_snapshot_report"),
            "rootConfirmationRequired": bool(state.get("root_confirmation_required")),
            "rootNotice": state.get("root_notice"),
            "oauthStatus": state.get("oauth_status", "ok"),
            "lastSyncError": state.get("last_sync_error", ""),
            "takeoverReport": state.get("takeover_report"),
            "layoutVersion": LAYOUT_VERSION,
            "envelopeVersion": ENVELOPE_VERSION,
            "payloadVersion": PAYLOAD_VERSION,
            "plainConfig": self.load_plain_config(),
            "revokedCredentials": list(state.get("revoked_credentials") or []),
            "candidateBatches": state.get("candidate_batches") or {},
        }
        assert_no_sensitive_leaks(summary)
        return summary
