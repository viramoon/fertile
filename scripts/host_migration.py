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

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from host_config import (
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
    priv = X25519PrivateKey.generate()
    priv_bytes = priv.private_bytes_raw()
    pub_bytes = priv.public_key().public_bytes_raw()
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
    priv = X25519PrivateKey.from_private_bytes(_identity_bytes(identity))
    pub_bytes = priv.public_key().public_bytes_raw()
    return _bech32_encode("age", _convertbits(pub_bytes, 8, 5, pad=True)).lower()


def _b64_nopad_encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").rstrip("=")


def _b64_nopad_decode(text: str) -> bytes:
    if not text or "=" in text:
        raise ValueError("invalid unpadded base64")
    pad = (-len(text)) % 4
    return base64.b64decode(text + ("=" * pad), validate=True)


def _hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(ikm)


def _age_encrypt_python(plaintext: bytes, recipient: str) -> bytes:
    recip_pub_bytes = _recipient_bytes(recipient)
    recip_pub = X25519PublicKey.from_public_bytes(recip_pub_bytes)
    eph_priv = X25519PrivateKey.generate()
    eph_pub_bytes = eph_priv.public_key().public_bytes_raw()
    shared = eph_priv.exchange(recip_pub)
    if all(b == 0 for b in shared):
        raise Refused("age_encrypt_failed")
    wrap_key = _hkdf_sha256(
        shared, eph_pub_bytes + recip_pub_bytes, b"age-encryption.org/v1/X25519"
    )
    file_key = os.urandom(16)
    wrapped = ChaCha20Poly1305(wrap_key).encrypt(b"\x00" * 12, file_key, b"")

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
    aead = ChaCha20Poly1305(payload_key)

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

    priv = X25519PrivateKey.from_private_bytes(_identity_bytes(identity))
    own_pub_bytes = priv.public_key().public_bytes_raw()
    file_key: bytes | None = None
    for args, wrapped in stanzas:
        if len(args) != 2 or args[0] != "X25519":
            continue
        try:
            eph_pub_bytes = _b64_nopad_decode(args[1])
            if len(eph_pub_bytes) != 32:
                continue
            eph_pub = X25519PublicKey.from_public_bytes(eph_pub_bytes)
            shared = priv.exchange(eph_pub)
            if all(b == 0 for b in shared):
                continue
            wrap_key = _hkdf_sha256(
                shared, eph_pub_bytes + own_pub_bytes, b"age-encryption.org/v1/X25519"
            )
            candidate = ChaCha20Poly1305(wrap_key).decrypt(b"\x00" * 12, wrapped, b"")
            if len(candidate) == 16:
                file_key = candidate
                break
        except (ValueError, InvalidTag):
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
    aead = ChaCha20Poly1305(payload_key)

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
        except InvalidTag:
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

    def load_state(self) -> dict[str, Any]:
        default: dict[str, Any] = {
            "schema": "fertile-migration-state.v1",
            "publisher_id": "",
            "recipient": "",
            "recipient_fingerprint": "",
            "generation": 0,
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

    def load_plain_config(self) -> dict[str, Any]:
        if os.path.lexists(self.plain_path):
            loaded = decode(read(self.plain_path, MAX_PLAIN_BYTES))
            merged = {**deepcopy(DEFAULT_PLAIN_CONFIG), **loaded}
        else:
            merged = deepcopy(DEFAULT_PLAIN_CONFIG)
        # Keep storage_budget aligned with production.json if present
        if self.config.production.exists():
            prod = policy.current(self.config)
            merged["storage_budget"] = {
                "budget_gib": prod["budget_gib"],
                "cache": prod["cache"],
                "history_encryption": prod.get("history_encryption", "plaintext"),
            }
        return merged

    def save_plain_config(self, plain_update: dict[str, Any]) -> dict[str, Any]:
        check(isinstance(plain_update, dict), "invalid")
        assert_no_sensitive_leaks(plain_update)
        current_plain = self.load_plain_config()
        allowed = set(DEFAULT_PLAIN_CONFIG)
        check(set(plain_update) <= allowed, "invalid")
        merged = {**current_plain, **plain_update}
        assert_no_sensitive_leaks(merged)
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
    ) -> dict[str, Any]:
        """Upload via rclone and unconditionally read back to verify length, SHA-256, and revision."""
        expected_sha = _sha256_hex(data)
        expected_len = len(data)
        self.console.drive.run("rcat", "setup:" + remote_rel, body=data)
        readback = self.console.drive.run(
            "cat", "setup:" + remote_rel, "--count", str(max(MAX_AGE_BYTES, expected_len) + 1)
        )
        check(
            len(readback) == expected_len and _sha256_hex(readback) == expected_sha,
            "drive_readback_mismatch",
        )
        if expected_revision is not None and remote_rel.endswith(".json"):
            parsed = decode(readback)
            check(parsed.get("revision") == expected_revision, "drive_readback_mismatch")
        return {"path": remote_rel, "bytes": expected_len, "sha256": expected_sha}

    def _read_remote_latest_age_meta(self) -> dict[str, Any] | None:
        raw = self._drive_cat_optional(REMOTE_AGE_LATEST, limit=MAX_PLAIN_BYTES)
        if raw is None:
            return None
        meta = decode(raw)
        check(meta.get("schema") == AGE_ENVELOPE_SCHEMA, "version_incompatible")
        assert_no_sensitive_leaks(meta)
        return meta

    def _read_remote_latest_plain(self) -> dict[str, Any] | None:
        raw = self._drive_cat_optional(REMOTE_PLAIN_LATEST, limit=MAX_PLAIN_BYTES)
        if raw is None:
            return None
        doc = decode(raw)
        check(doc.get("schema") == PLAIN_SCHEMA, "version_incompatible")
        assert_no_sensitive_leaks(doc)
        return doc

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
        state["last_sync_error"] = ""
        self.save_state(state)

        return self._execute_pending_sync(pending_record)

    def _execute_pending_sync(self, pending: dict[str, Any]) -> dict[str, Any]:
        """Execute upload + mandatory remote readback verification for a pending sync record."""
        state = self.load_state()
        staged_dir = private_dir(self.candidates_dir)
        plain_bytes = read(staged_dir / pending["plain_stage"], MAX_PLAIN_BYTES)
        ciphertext = read(staged_dir / pending["age_stage"], MAX_AGE_BYTES)
        meta_bytes = read(staged_dir / pending["meta_stage"], MAX_PLAIN_BYTES)
        meta = decode(meta_bytes)

        # Protect against stale retry overwriting a newer committed revision
        if (
            not pending.get("is_candidate")
            and int(pending["generation"]) <= int(state.get("generation", 0))
            and state.get("last_committed_revision")
            and state["last_committed_revision"] != pending["revision"]
        ):
            self.save_pending_sync(None)
            return {
                "synced": False,
                "state": "superseded",
                "revision": pending["revision"],
                "active_revision": state["last_committed_revision"],
            }

        try:
            # Dual-host concurrent conflict check before committing latest pointers
            if not pending.get("is_candidate"):
                remote_latest = self._read_remote_latest_age_meta()
                if remote_latest is not None:
                    remote_rev = remote_latest.get("revision", "")
                    remote_gen = int(remote_latest.get("generation", 0))
                    local_rev = state.get("last_committed_revision", "")
                    local_gen = int(state.get("generation", 0))
                    if remote_rev and (
                        (local_rev and remote_rev != local_rev)
                        or (not local_rev and remote_gen >= local_gen)
                    ):
                        state["sync_state"] = "conflict"
                        state["last_sync_error"] = "remote_conflict"
                        state["remote_latest_meta"] = remote_latest
                        self.save_state(state)
                        raise Refused("remote_conflict")

            rev = pending["revision"]
            batch_id = pending["batch_id"]
            if pending.get("is_candidate"):
                base = f"{REMOTE_CANDIDATES_PREFIX}/{batch_id}/{rev}"
                self._upload_and_verify(f"{base}/plain.json", plain_bytes, expected_revision=rev)
                self._upload_and_verify(f"{base}/bundle.age", ciphertext)
                self._upload_and_verify(
                    f"{base}/bundle.meta.json", meta_bytes, expected_revision=rev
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

            # Normal committed release: upload immutable revisions & readback verify BEFORE updating latest!
            self._upload_and_verify(
                f"{REMOTE_PLAIN_REV_PREFIX}/{rev}.json", plain_bytes, expected_revision=rev
            )
            self._upload_and_verify(f"{REMOTE_AGE_REV_PREFIX}/{rev}.age", ciphertext)
            self._upload_and_verify(
                f"{REMOTE_AGE_REV_PREFIX}/{rev}.meta.json", meta_bytes, expected_revision=rev
            )
            # Commit latest pointers & readback verify both
            self._upload_and_verify(REMOTE_PLAIN_LATEST, plain_bytes, expected_revision=rev)
            self._upload_and_verify(REMOTE_AGE_LATEST, meta_bytes, expected_revision=rev)

            state["generation"] = int(pending["generation"])
            state["last_committed_revision"] = rev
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
        pending = self.load_pending_sync()
        if pending is None:
            state = self.load_state()
            return {
                "synced": state.get("sync_state") == "active",
                "state": state.get("sync_state", "idle"),
                "revision": state.get("last_committed_revision", ""),
            }
        return self._execute_pending_sync(pending)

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
        """Promote a verified #311 candidate batch to the active latest recovery point."""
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
        # Publish to active revision + latest paths with mandatory readback verification
        self._upload_and_verify(
            f"{REMOTE_PLAIN_REV_PREFIX}/{expected_revision}.json",
            plain_bytes,
            expected_revision=expected_revision,
        )
        self._upload_and_verify(f"{REMOTE_AGE_REV_PREFIX}/{expected_revision}.age", ciphertext)
        self._upload_and_verify(
            f"{REMOTE_AGE_REV_PREFIX}/{expected_revision}.meta.json",
            meta_bytes,
            expected_revision=expected_revision,
        )
        self._upload_and_verify(
            REMOTE_PLAIN_LATEST, plain_bytes, expected_revision=expected_revision
        )
        self._upload_and_verify(REMOTE_AGE_LATEST, meta_bytes, expected_revision=expected_revision)

        batch["state"] = "active"
        batch["committed_at"] = _utc_now()
        batches[batch_id] = batch
        state["candidate_batches"] = batches
        state["generation"] = int(batch["generation"])
        state["last_committed_revision"] = expected_revision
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
        local_complete = local_payload_override is not None or not self.is_blank_host()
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
        """Probe remote Drive after rclone import; auto-restore plain config & list pending age unlock items."""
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

        remote_plain = self._read_remote_latest_plain()
        remote_meta = self._read_remote_latest_age_meta()

        plain_restored: dict[str, Any] | None = None
        if remote_plain is not None:
            # Auto-restore non-sensitive plain config immediately in Step 1!
            plain_fields = {k: remote_plain[k] for k in DEFAULT_PLAIN_CONFIG if k in remote_plain}
            assert_no_sensitive_leaks(plain_fields)
            self.save_plain_config(plain_fields)
            plain_restored = {
                "revision": remote_plain.get("revision", ""),
                "batch_id": remote_plain.get("batch_id", ""),
                "risk_rules_count": len(plain_fields.get("risk_rules") or {}),
                "risk_limits_count": len(plain_fields.get("risk_limits") or {}),
                "strategy_bindings_count": len(plain_fields.get("strategy_bindings") or []),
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
    ) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
        """Decrypt remote age snapshot locally in memory; validate fingerprint, digest, and version."""
        derived_recipient = derive_recipient_from_identity(identity_text)
        derived_fp = recipient_fingerprint(derived_recipient)

        if revision:
            meta_raw = self._drive_cat_optional(
                f"{REMOTE_AGE_REV_PREFIX}/{revision}.meta.json", limit=MAX_PLAIN_BYTES
            )
            check(meta_raw is not None, "snapshot")
            assert meta_raw is not None
            meta = decode(meta_raw)
        else:
            meta = self._read_remote_latest_age_meta()
            check(meta is not None, "snapshot")
            assert meta is not None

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

        rev = str(meta["revision"])
        ciphertext = self._drive_cat_optional(
            f"{REMOTE_AGE_REV_PREFIX}/{rev}.age", limit=MAX_AGE_BYTES
        )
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
        return derived_recipient, derived_fp, meta, payload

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
        derived_recipient, derived_fp, meta, payload = self._decrypt_and_upgrade_remote(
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

    def apply_age_unlock(
        self,
        *,
        ticket: str,
        session_digest: str,
        confirm_overwrite: bool = False,
        identity_text: str | None = None,
    ) -> dict[str, Any]:
        """Apply the unlocked age bundle atomically, auto-bind verified public key, and run takeover checks."""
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
            derived_recipient, derived_fp, meta, payload = self._decrypt_and_upgrade_remote(
                identity_text
            )
            bundle = {
                "derived_recipient": derived_recipient,
                "derived_fp": derived_fp,
                "meta": meta,
                "payload": payload,
            }
        else:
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

        payload = bundle["payload"]
        meta = bundle["meta"]
        derived_recipient = bundle["derived_recipient"]
        derived_fp = bundle["derived_fp"]
        creds = payload["credentials"]
        revoked = set(creds.get("revoked") or [])

        # Prevent historical snapshot from resurrecting credentials explicitly revoked on this host
        local_state = self.load_state()
        local_revoked = set(local_state.get("revoked_credentials") or [])
        all_revoked = revoked | local_revoked

        # 1. Restore dual-channel IBKR credentials (never auto-enables trade authorization!)
        ibkr_channels = creds.get("ibkr_channels") or {}
        for ch in ("paper", "live"):
            if ch in all_revoked:
                continue
            if ch in ibkr_channels and ibkr_channels[ch] is not None:
                self.console.strategy.subaccounts.save_channel_profile(ch, ibkr_channels[ch])
                # Force persistent authorization disabled/suspended on restored host until #308 reconciliation
                if os.path.lexists(self.console.strategy.subaccounts.auth_state_path):
                    self.console.strategy.subaccounts.disable_channel_authorization(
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

        if config_updates:
            self.config.save(config_updates)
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

        # 4. Auto-bind derived age public key & record verified committed revision
        local_state["recipient"] = derived_recipient
        local_state["recipient_fingerprint"] = derived_fp
        local_state["generation"] = max(
            int(local_state.get("generation", 0)), int(meta.get("generation", 1))
        )
        local_state["last_committed_revision"] = str(meta["revision"])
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

        takeover = self.verify_takeover(payload=payload, meta=meta)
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
    # Takeover Verification Report (Section 4: 已恢复 / 待验证 / 阻断原因)
    # ------------------------------------------------------------------

    def verify_takeover(
        self,
        *,
        payload: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Verify permissions, versions, coverage, single-host takeover, #308 execution & Colab safety."""
        restored: list[str] = []
        pending_verification: list[str] = []
        blocked_reasons: list[str] = []

        state = self.load_state()
        creds = (payload or {}).get("credentials") or {}
        col = (payload or {}).get("collection") or (
            policy.current(self.config) if self.config.production.exists() else {}
        )
        res = (payload or {}).get("research_v4") or self.console.research_manager.profile()

        # 1. Plain config & Drive permissions
        if state.get("remote_plain_restored"):
            restored.append("普通配置（风控规则、策略绑定、存储预算、研究目录映射与通知规则）")
        if state.get("oauth_status") == "revoked":
            blocked_reasons.append("Google Drive OAuth 已过期或被撤销，请重新导入有效连接修复")
        elif state.get("oauth_status") == "denied":
            blocked_reasons.append("Google Drive 缺少子目录访问权限，请补齐目录权限后重试")
        if state.get("root_confirmation_required"):
            pending_verification.append("旧版 Drive 目录根需要确认一次共同根（未自动扩大权限）")

        # 2. Version & single-host takeover check
        if meta is not None:
            restored.append(
                f"加密配置快照（布局 v{meta.get('layout_version', LAYOUT_VERSION)} / 封装 v{meta.get('envelope_version', ENVELOPE_VERSION)} / 结构 v{meta.get('payload_version', PAYLOAD_VERSION)}）"
            )
        if state.get("sync_state") == "conflict":
            blocked_reasons.append("检测到双机并发写入冲突，请先确认旧机已停机并核对可信版本")

        # 3. Credentials & external identities
        for ch in ("paper", "live"):
            if os.path.lexists(self.directory / CHANNEL_SECRETS[ch]):
                restored.append(f"IBKR {ch.upper()} 通道凭据")
                pending_verification.append(
                    f"IBKR {ch.upper()} 需核验外部身份（手机 2FA）、账户、风控、持仓、账本与未结订单后才允许恢复执行"
                )
        if os.path.lexists(self.config.databento):
            restored.append("Databento API Key")
        if os.path.lexists(self.config.theta):
            restored.append("ThetaData API Key")
        if os.path.lexists(self.config.smtp):
            restored.append("SMTP 邮件草稿（未设为通知主账号）")
            pending_verification.append("SMTP 草稿须重新发送测试邮件后才可设为通知主账号")

        # 4. Collection scope (restore per original enabled/disabled states, gaps only, no extra paid scope)
        if col:
            sources = policy.effective_asset_sources(col)
            enabled_classes = [cls for cls, src in sources.items() if src]
            disabled_classes = [cls for cls, src in sources.items() if not src]
            restored.append(
                f"四类采集参数（已启用：{', '.join(enabled_classes) or '无'}；保持关闭：{', '.join(disabled_classes) or '无'}；仅补缺口，不扩大订阅）"
            )
            pending_verification.append(
                "数据覆盖与历史缺口将在后台按原启停状态自动核验，不重复订阅"
            )

        # 5. Execution safety (#308): NEVER auto-enable live/paper orders on restore!
        subaccounts = self.console.strategy.subaccounts
        live_armed = bool(subaccounts.armed_channels.get("live"))
        paper_armed = bool(subaccounts.armed_channels.get("paper"))
        if live_armed or paper_armed:
            blocked_reasons.append("检测到执行通道处于开启状态，恢复接管已阻断自动交易")
        else:
            blocked_reasons.append(
                "实盘与模拟委托默认保持阻断（遵循 #308：须核对账户、风控、持仓、账本与未结订单并手动开启授权）"
            )

        # 6. Colab v4 dispatch safety: reconcile in-flight sessions & CU usage before dispatch
        if res and (res.get("cu_budget_limit") or res.get("colab_account_email")):
            restored.append(
                f"Colab v4 调度参数（CU 上限 {res.get('cu_budget_limit')}、低余额阈值 {res.get('low_cu_threshold')}、并发 {res.get('max_concurrent_sessions')}）"
            )
            pending_verification.append(
                "Colab 实际 CU 余额、已消耗、在途任务与外部身份须与服务端及账本核对后才可恢复派单（当前保持停派，避免重复派单或重置消耗）"
            )
            if not self.console.research_manager.drive.is_file():
                blocked_reasons.append(
                    "研究调度缺少独立的受限 Drive 权限（research-dev/research-in 只读、research-out drive.file），未将整盘权限交给研究任务"
                )

        if creds.get("revoked"):
            restored.append(f"已保留撤销记录（不复活旧密钥）：{', '.join(creds['revoked'])}")

        report = {
            "schema": "fertile-takeover-report.v1",
            "checked_at": _utc_now(),
            "live_trading_auto_enabled": False,
            "dispatch_auto_enabled": False,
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
